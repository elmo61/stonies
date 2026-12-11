import json
import os
import re
import secrets
import shutil
import threading
import urllib.request
import urllib.error
from urllib.parse import quote as url_quote
from datetime import datetime

import pychromecast
from flask import Flask, jsonify, request, send_file
from flask_cors import CORS
from werkzeug.utils import secure_filename

from nfc_daemon import start_playback, cast_receiver_mode, find_cast, get_ip, lookup_song, check_and_schedule_sleep, update_play_stats
from activity_log import write_log
import streams
from storage import save_json


AUDIO_EXTS = (".mp3", ".m4a")
IMAGE_EXTS = ("jpg", "jpeg", "png", "gif", "webp")


def image_file_from_url(url):
    """The cover's file name from its saved URL, e.g.
    "http://192.168.1.102:5000/images/abc123.jpg?v=17" -> "abc123.jpg".
    None when the URL isn't one of this box's /images/ files."""
    if not url or "/images/" not in url:
        return None
    name = url.rsplit("/images/", 1)[-1].split("?", 1)[0]
    return name if name and "/" not in name and "\\" not in name and name not in (".", "..") else None

# Release channels: which git branch each channel follows
CHANNEL_BRANCHES = {"stable": "main", "beta": "beta"}


def derive_track_name(filename):
    """Derive a display name from an audio filename."""
    name = filename.rsplit(".", 1)[0]
    name = re.sub(r'^CH\d+[\s\-_]+', '', name, flags=re.IGNORECASE)
    name = name.replace("-", " ").replace("_", " ")
    name = re.sub(r'\s+', ' ', name).strip()
    name = name.title()
    name = re.sub(r"(\w)'S\b", r"\1's", name)
    return name or filename.rsplit(".", 1)[0]


def derive_book_name(folder_name):
    """Derive a display name from a folder name."""
    name = re.sub(r'^\d+[\s\-_]+', '', folder_name)
    name = name.replace("-", " ").replace("_", " ")
    name = re.sub(r'\s+', ' ', name).strip()
    name = name.title()
    name = re.sub(r"(\w)'S\b", r"\1's", name)
    return name or folder_name


def scan_audiobooks(music_folder, existing_songs):
    """Scan music_folder for subdirectories not already in existing_songs.
    Returns a list of new audiobook entries to append."""
    existing_folders = {s.get("folder") for s in existing_songs if s.get("type") == "audiobook"}
    new_entries = []

    try:
        entries = os.listdir(music_folder)
    except Exception:
        return []

    for entry in sorted(entries):
        entry_path = os.path.join(music_folder, entry)
        if not os.path.isdir(entry_path):
            continue
        if entry in existing_folders:
            continue

        try:
            files = sorted([f for f in os.listdir(entry_path) if f.lower().endswith(AUDIO_EXTS)])
        except Exception:
            continue

        if not files:
            continue

        chapters = [{"filename": f, "name": derive_track_name(f)} for f in files]
        new_entries.append({
            "id": secrets.token_hex(3),
            "type": "audiobook",
            "name": derive_book_name(entry),
            "folder": entry,
            "chapters": chapters,
            "image_url": "",
            "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        })

    return new_entries


def check_self_update(base_dir, branch="main"):
    """Return (can_self_update, reason) for the pending update on branch.

    The web process can update code and venv packages itself (it owns those
    files), but it can't rewrite the systemd unit in /etc/systemd/system —
    that needs sudo. Render the incoming branch's stonies.service the same
    way update.sh does and compare it with the installed unit: if they
    differ, the update must be applied with update.sh instead.
    """
    import getpass
    import subprocess

    try:
        show = subprocess.run(
            ["git", "show", f"origin/{branch}:stonies.service"],
            cwd=base_dir, capture_output=True, text=True, timeout=10,
        )
        if show.returncode != 0:
            return True, None  # can't tell — don't block the button

        user = getpass.getuser()
        rendered = []
        for line in show.stdout.splitlines():
            if line.startswith("User="):
                line = f"User={user}"
            elif line.startswith("WorkingDirectory="):
                line = f"WorkingDirectory={base_dir}"
            elif line.startswith("ExecStart="):
                line = f"ExecStart={base_dir}/env/bin/python main.py"
            rendered.append(line)

        try:
            with open("/etc/systemd/system/stonies.service", "r") as f:
                installed = f.read()
        except FileNotFoundError:
            return True, None  # not running under systemd (dev machine)

        if "\n".join(rendered).strip() != installed.strip():
            return False, ("This update changes the background service, which "
                           "needs admin rights — run 'bash update.sh' on the Pi instead.")
        return True, None
    except Exception:
        return True, None


def read_wifi_status(interface="wlan0"):
    """Wi-Fi link quality from /proc/net/wireless — read-only, no subprocess.

    Returns None when there's nothing to report (not Linux, Wi-Fi off, or a
    wired-only box)."""
    try:
        with open("/proc/net/wireless") as f:
            lines = f.readlines()[2:]   # skip the two header lines
    except OSError:
        return None
    for line in lines:
        name, _, rest = line.partition(":")
        if name.strip() != interface:
            continue
        try:
            parts = rest.split()
            link = float(parts[1].rstrip("."))    # link quality, out of 70
            level = float(parts[2].rstrip("."))   # signal level in dBm
        except (IndexError, ValueError):
            return None
        if link <= 0:
            return {"interface": interface, "connected": False}
        if level >= -60:
            strength = "strong"
        elif level >= -70:
            strength = "ok"
        else:
            strength = "weak"
        return {
            "interface": interface,
            "connected": True,
            "signal_dbm": int(level),
            "quality_pct": max(0, min(100, round(link / 70 * 100))),
            "strength": strength,
        }
    return None


def download_file(url, dest, timeout=60):
    """Download url to dest with a socket timeout. urlretrieve has no timeout —
    a peer disappearing mid-transfer used to hang the sync thread forever,
    leaving the job stuck on "running" until the next restart."""
    with urllib.request.urlopen(url, timeout=timeout) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def run_sync(peer_hostname, pi_ip, songs_path, songs_lock, music_folder,
             images_folder, sync_job, sync_job_lock, log_path=None):
    """Background thread: pulls missing songs from a peer Stonies device."""
    from activity_log import write_log as _write_log

    def update(**kwargs):
        with sync_job_lock:
            sync_job.update(kwargs)

    pulled, errors = [], []

    try:
        update(status="running", current="Fetching catalogue from peer...")

        # Try hostname as-is, then with .local
        candidates = [peer_hostname]
        if not peer_hostname.endswith(".local"):
            candidates.append(peer_hostname + ".local")
        peer_songs = None
        resolved_host = peer_hostname
        last_err = None
        for h in candidates:
            try:
                req = urllib.request.urlopen(f"http://{h}:5000/api/songs", timeout=15)
                peer_songs = json.loads(req.read().decode()).get("songs", [])
                resolved_host = h
                break
            except Exception as e:
                last_err = e
        if peer_songs is None:
            raise last_err
        peer_url = f"http://{resolved_host}:5000"

        with songs_lock:
            try:
                with open(songs_path) as f:
                    local_songs = json.load(f)
            except Exception:
                local_songs = []

        local_ids = {s["id"] for s in local_songs}
        missing = [s for s in peer_songs if s["id"] not in local_ids]

        if not missing:
            update(status="complete", total=0, done=0, current="",
                   pulled=[], skipped=[], errors=[])
            return

        update(total=len(missing), done=0)

        for song in missing:
            song_name = song.get("name", "Unknown")
            song_id = song["id"]
            update(current=song_name)

            try:
                song_copy = {
                    "id": song_id,
                    "type": song.get("type", "track"),
                    "name": song_name,
                    "image_url": "",
                    "uploaded_at": song.get("uploaded_at", ""),
                }

                # Download cover image
                img_filename = image_file_from_url(song.get("image_url", ""))
                if img_filename:
                    local_img = os.path.join(images_folder, img_filename)
                    download_file(
                        f"{peer_url}/images/{url_quote(img_filename)}", local_img
                    )
                    song_copy["image_url"] = f"http://{pi_ip}:5000/images/{img_filename}"

                if song.get("type") in ("radio", "podcast"):
                    for key in ("stream_url", "content_type", "feed_url", "episode_mode", "latest"):
                        if key in song:
                            song_copy[key] = song[key]
                elif song.get("type") == "audiobook":
                    folder = song.get("folder", song_id)
                    chapters = song.get("chapters", [])
                    folder_path = os.path.join(music_folder, folder)
                    os.makedirs(folder_path, exist_ok=True)
                    for ch in chapters:
                        ch_file = ch["filename"]
                        download_file(
                            f"{peer_url}/music/{url_quote(folder)}/{url_quote(ch_file)}",
                            os.path.join(folder_path, ch_file),
                        )
                    song_copy["folder"] = folder
                    song_copy["chapters"] = [
                        {"filename": ch["filename"], "name": ch["name"]}
                        for ch in chapters
                    ]
                else:
                    filename = song.get("filename", "")
                    download_file(
                        f"{peer_url}/music/{url_quote(filename)}",
                        os.path.join(music_folder, filename),
                    )
                    song_copy["filename"] = filename

                # Append to local songs.json
                with songs_lock:
                    with open(songs_path) as f:
                        songs = json.load(f)
                    # Double-check it still doesn't exist (race safety)
                    if not any(s["id"] == song_id for s in songs):
                        songs.append(song_copy)
                        save_json(songs_path, songs)

                pulled.append(song_name)

            except Exception as e:
                errors.append(f"{song_name}: {e}")

            with sync_job_lock:
                sync_job["done"] += 1
                sync_job["pulled"] = list(pulled)
                sync_job["errors"] = list(errors)

        if log_path and pulled:
            _write_log(log_path, f"Sync from {peer_hostname}: pulled {len(pulled)} song(s)")

        update(status="complete", current="", pulled=pulled, skipped=[], errors=errors)

    except Exception as e:
        update(status="error", current="", errors=[str(e)])


def create_app(state, songs_lock, config_lock, music_folder, import_folder, images_folder, songs_path, config_path, pi_ip, log_path=None, monitor=None):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    dist_dir = os.path.join(base_dir, "frontend", "dist")
    app = Flask(__name__)
    CORS(app)

    # ------------------------------------------------------------------
    # Frontend — serve Vue SPA (history mode: all unknown routes → index.html)
    # ------------------------------------------------------------------

    @app.route("/", defaults={"path": ""})
    @app.route("/<path:path>")
    def index(path):
        # API routes are handled before this catch-all
        if path.startswith("api/") or path.startswith("music/") or path.startswith("images/"):
            from flask import abort
            abort(404)
        file_path = os.path.join(dist_dir, path)
        if path and os.path.isfile(file_path):
            return send_file(file_path)
        return send_file(os.path.join(dist_dir, "index.html"))

    # ------------------------------------------------------------------
    # Audio serving
    # ------------------------------------------------------------------

    @app.route("/music/<path:filename>")
    def serve_music(filename):
        file_path = os.path.realpath(os.path.join(music_folder, filename))
        music_root = os.path.realpath(music_folder)
        if not file_path.startswith(music_root + os.sep) and file_path != music_root:
            return jsonify({"error": "Forbidden"}), 403
        if not os.path.isfile(file_path):
            return jsonify({"error": "Track not found"}), 404
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        mime = "audio/mp4" if ext == "m4a" else "audio/mpeg"
        return send_file(file_path, mimetype=mime, conditional=True)

    # ------------------------------------------------------------------
    # Image serving
    # ------------------------------------------------------------------

    @app.route("/images/<path:filename>")
    def serve_image(filename):
        file_path = os.path.realpath(os.path.join(images_folder, filename))
        images_root = os.path.realpath(images_folder)
        if not file_path.startswith(images_root + os.sep) and file_path != images_root:
            return jsonify({"error": "Forbidden"}), 403
        if not os.path.isfile(file_path):
            return jsonify({"error": "Image not found"}), 404
        return send_file(file_path, conditional=True)

    # ------------------------------------------------------------------
    # Speakers
    # ------------------------------------------------------------------

    @app.route("/api/speakers")
    def get_speakers():
        try:
            services, browser = pychromecast.discovery.discover_chromecasts()
            pychromecast.discovery.stop_discovery(browser)
            names = [s.friendly_name for s in services]
            return jsonify({"speakers": names})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    @app.route("/api/config", methods=["GET"])
    def get_config():
        with config_lock:
            try:
                with open(config_path, "r") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        # "stonies" | "default" | "own" (a custom app ID set in config.json)
        data["cast_receiver"] = cast_receiver_mode(data)
        return jsonify(data)

    @app.route("/api/config", methods=["POST"])
    def save_config():
        body = request.get_json(silent=True) or {}
        speaker = body.get("speaker", "").strip()
        sleep_timer = body.get("sleep_timer")
        update_channel = body.get("update_channel")
        cast_receiver = body.get("cast_receiver")
        if not speaker and sleep_timer is None and update_channel is None and cast_receiver is None:
            return jsonify({"error": "Nothing to save"}), 400
        if update_channel is not None and update_channel not in CHANNEL_BRANCHES:
            return jsonify({"error": "update_channel must be 'stable' or 'beta'"}), 400
        if cast_receiver is not None and cast_receiver not in ("stonies", "default"):
            return jsonify({"error": "cast_receiver must be 'stonies' or 'default'"}), 400
        with config_lock:
            try:
                with open(config_path, "r") as f:
                    existing = json.load(f)
            except Exception:
                existing = {}
            if speaker:
                existing["speaker"] = speaker
            if sleep_timer is not None:
                existing["sleep_timer"] = sleep_timer
            if update_channel is not None:
                existing["update_channel"] = update_channel
            if cast_receiver == "stonies":
                # Remove the key rather than writing the ID, so the device
                # always follows the code's current default receiver
                existing.pop("cast_app_id", None)
            elif cast_receiver == "default":
                existing["cast_app_id"] = None
            save_json(config_path, existing)
        return jsonify({"ok": True, "speaker": existing.get("speaker", ""),
                        "sleep_timer": existing.get("sleep_timer"),
                        "update_channel": existing.get("update_channel"),
                        "cast_receiver": cast_receiver_mode(existing)})

    # ------------------------------------------------------------------
    # Songs
    # ------------------------------------------------------------------

    @app.route("/api/songs", methods=["GET"])
    def get_songs():
        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except FileNotFoundError:
                songs = []
            except Exception as e:
                # A corrupt songs.json must never be treated as an empty
                # library — the rescan below would regenerate every song ID
                # and silently orphan all written NFC tags.
                state.add_log(f"songs.json unreadable: {e}")
                return jsonify({"error": f"songs.json unreadable: {e}", "songs": []}), 500
            new_audiobooks = scan_audiobooks(music_folder, songs)
            if new_audiobooks:
                songs.extend(new_audiobooks)
                save_json(songs_path, songs)
        return jsonify({"songs": songs})

    @app.route("/api/songs", methods=["POST"])
    def add_song():
        name = request.form.get("name", "").strip()
        song_type = request.form.get("type", "track")

        if not name:
            return jsonify({"error": "name is required"}), 400

        song_id = secrets.token_hex(3)

        # Handle cover image upload
        image_url = ""
        image_file = request.files.get("image")
        if image_file and image_file.filename:
            img_ext = image_file.filename.rsplit(".", 1)[-1].lower() if "." in image_file.filename else ""
            if img_ext in ("jpg", "jpeg", "png", "gif", "webp"):
                img_filename = f"{song_id}.{img_ext}"
                image_file.save(os.path.join(images_folder, img_filename))
                image_url = f"http://{pi_ip}:5000/images/{img_filename}"

        if song_type in ("audiobook", "album"):
            files = request.files.getlist("files[]")
            valid = [(secure_filename(f.filename), f) for f in files if f.filename]
            valid = sorted(valid, key=lambda x: x[0])
            valid = [(n, f) for n, f in valid if n.rsplit(".", 1)[-1].lower() in ("mp3", "m4a")]
            if not valid:
                return jsonify({"error": "At least one .mp3 or .m4a file is required"}), 400

            try:
                chapter_names = json.loads(request.form.get("chapter_names", "[]"))
            except Exception:
                chapter_names = []

            folder_name = song_id
            folder_path = os.path.join(music_folder, folder_name)
            os.makedirs(folder_path, exist_ok=True)

            chapters = []
            for i, (safe_name, file_obj) in enumerate(valid):
                file_obj.save(os.path.join(folder_path, safe_name))
                ch_name = chapter_names[i] if i < len(chapter_names) else safe_name.rsplit(".", 1)[0]
                chapters.append({"filename": safe_name, "name": ch_name})

            song = {
                "id": song_id,
                "type": "audiobook",
                "name": name,
                "folder": folder_name,
                "chapters": chapters,
                "image_url": image_url,
                "uploaded_at": datetime.now().isoformat(timespec="seconds"),
            }

        elif song_type in ("radio", "podcast"):
            # Plays from a web address; nothing is stored but the details
            try:
                if song_type == "radio":
                    checked = streams.check_radio(request.form.get("url", ""))
                    details = {"stream_url": checked["url"], "content_type": checked["content_type"]}
                    feed_image = ""
                else:
                    feed_url = request.form.get("url", "").strip()
                    feed = streams.fetch_feed(feed_url)
                    mode = request.form.get("episode_mode", "newest")
                    details = {
                        "feed_url": feed_url,
                        "episode_mode": mode if mode in streams.EPISODE_MODES else "newest",
                        "latest": streams.episode_summary(feed["episodes"]),
                    }
                    feed_image = feed["image"]
                    streams.remember_feed(song_id, feed_url, feed)
            except streams.StreamError as e:
                return jsonify({"error": f"That didn't work: {e}"}), 400
            # Cover: one chosen on the phone wins, then the directory's picture,
            # then the podcast's own artwork. A missing picture never stops the add.
            remote_image = request.form.get("image_remote", "").strip() or feed_image
            if not image_url and remote_image:
                try:
                    img_filename = streams.download_image(remote_image, images_folder, song_id)
                    image_url = f"http://{pi_ip}:5000/images/{img_filename}"
                except streams.StreamError as e:
                    state.add_log(f"Couldn't fetch the cover for \"{name}\": {e}")
            song = {
                "id": song_id,
                "type": song_type,
                "name": name,
                **details,
                "image_url": image_url,
                "uploaded_at": datetime.now().isoformat(timespec="seconds"),
            }

        else:
            file = request.files.get("file")
            if not file or file.filename == "":
                return jsonify({"error": "file is required"}), 400
            ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
            if ext not in ("mp3", "m4a"):
                return jsonify({"error": "Only .mp3 and .m4a files are supported"}), 400
            safe_name = secure_filename(file.filename)
            filename = f"{song_id}_{safe_name}"
            file.save(os.path.join(music_folder, filename))
            song = {
                "id": song_id,
                "type": "track",
                "name": name,
                "filename": filename,
                "image_url": image_url,
                "uploaded_at": datetime.now().isoformat(timespec="seconds"),
            }

        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception:
                songs = []
            songs.append(song)
            save_json(songs_path, songs)

        # Only request NFC write if the hardware is available
        if not state._hw_error:
            state.request_write(song_id)
            return jsonify({"id": song_id, "status": "pending"}), 202
        else:
            return jsonify({"id": song_id, "status": "saved"}), 200

    @app.route("/api/songs/<song_id>", methods=["PATCH"])
    def rename_song(song_id):
        """Rename a song and/or its chapters.

        Body: {"name": "..."} and/or {"chapter_names": [...]}, one entry per
        chapter in order. A blank entry keeps that chapter's current name.
        """
        body = request.get_json(silent=True) or {}
        name = (body.get("name") or "").strip()
        chapter_names = body.get("chapter_names")
        episode_mode = body.get("episode_mode")
        if not name and chapter_names is None and episode_mode is None:
            return jsonify({"error": "name, chapter_names or episode_mode is required"}), 400
        if episode_mode is not None and episode_mode not in streams.EPISODE_MODES:
            return jsonify({"error": "episode_mode must be newest or next"}), 400
        if chapter_names is not None and (
                not isinstance(chapter_names, list)
                or not all(isinstance(n, str) for n in chapter_names)):
            return jsonify({"error": "chapter_names must be a list of strings"}), 400
        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception:
                songs = []
            for s in songs:
                if s.get("id") == song_id:
                    break
            else:
                return jsonify({"error": "Song not found"}), 404
            if chapter_names is not None:
                chapters = s.get("chapters") or []
                if not chapters:
                    return jsonify({"error": "This song has no chapters"}), 400
                if len(chapter_names) != len(chapters):
                    return jsonify({"error": f"Expected {len(chapters)} chapter names"}), 400
                for ch, new_name in zip(chapters, chapter_names):
                    if new_name.strip():
                        ch["name"] = new_name.strip()
            if episode_mode is not None:
                if s.get("type") != "podcast":
                    return jsonify({"error": "Only podcasts have an episode choice"}), 400
                s["episode_mode"] = episode_mode
            if name:
                s["name"] = name
            save_json(songs_path, songs)
            result = {"ok": True, "name": s["name"]}
            if episode_mode is not None:
                result["episode_mode"] = episode_mode
            if chapter_names is not None:
                result["chapters"] = s["chapters"]
        return jsonify(result)

    @app.route("/api/songs/<song_id>/image", methods=["POST"])
    def set_song_image(song_id):
        """Add or replace a song's cover (multipart field "image")."""
        image_file = request.files.get("image")
        if not image_file or not image_file.filename:
            return jsonify({"error": "image is required"}), 400
        ext = image_file.filename.rsplit(".", 1)[-1].lower() if "." in image_file.filename else ""
        if ext not in IMAGE_EXTS:
            return jsonify({"error": "Use a .jpg, .png, .gif or .webp image"}), 400
        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception as e:
                return jsonify({"error": f"songs.json unreadable: {e}"}), 500
            song = next((s for s in songs if s.get("id") == song_id), None)
            if song is None:
                return jsonify({"error": "Song not found"}), 404
            img_filename = f"{song_id}.{ext}"
            image_file.save(os.path.join(images_folder, img_filename))
            old = image_file_from_url(song.get("image_url", ""))
            if old and old != img_filename:
                try:
                    os.remove(os.path.join(images_folder, old))
                except OSError:
                    pass
            ip = get_ip()
            if ip == "127.0.0.1":
                ip = pi_ip
            # ?v= makes phones and speakers fetch the new picture, not a cached old one
            song["image_url"] = f"http://{ip}:5000/images/{img_filename}?v={int(datetime.now().timestamp())}"
            save_json(songs_path, songs)
        return jsonify({"ok": True, "image_url": song["image_url"]})

    @app.route("/api/songs/<song_id>/episode")
    def song_episode(song_id):
        """The podcast episode a tap would play, and where in it, for playing
        on a phone. Read-only: nothing is cast and the saved place is unchanged."""
        song = lookup_song(song_id, songs_path, songs_lock)
        if not song:
            return jsonify({"error": "Song not found"}), 404
        if song.get("type") != "podcast":
            return jsonify({"error": "Only podcasts have episodes"}), 400
        try:
            episode, start = streams.choose_episode(song, streams.get_episodes(song, log_fn=state.add_log))
        except streams.StreamError as e:
            # Feed unreachable and nothing cached: the episode in progress still plays
            prog = song.get("progress") or {}
            if not prog.get("episode_url"):
                return jsonify({"error": f"Couldn't load the podcast: {e}"}), 502
            episode = {"guid": prog.get("episode_guid"), "title": prog.get("episode_title", ""),
                       "url": prog["episode_url"], "mime": prog.get("episode_mime", "audio/mpeg")}
            start = prog.get("current_time", 0)
        return jsonify({"guid": episode.get("guid"), "title": episode.get("title", ""), "url": episode["url"],
                        "mime": episode.get("mime", "audio/mpeg"), "duration": episode.get("duration"),
                        "start_time": start})

    @app.route("/api/songs/<song_id>/progress", methods=["DELETE"])
    def clear_progress(song_id):
        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception:
                songs = []
            for s in songs:
                if s.get("id") == song_id:
                    s.pop("progress", None)
                    break
            else:
                return jsonify({"error": "Song not found"}), 404
            save_json(songs_path, songs)
        return jsonify({"ok": True})

    @app.route("/api/songs/<song_id>", methods=["DELETE"])
    def delete_song(song_id):
        removed = None
        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception:
                songs = []
            updated = [s for s in songs if s.get("id") != song_id]
            for s in songs:
                if s.get("id") == song_id:
                    removed = s
                    break
            save_json(songs_path, updated)

        if removed:
            if removed.get("type") in ("radio", "podcast"):
                streams.remove_cache(removed["id"])     # nothing else stored but the cover
            elif removed.get("type") == "audiobook":
                folder_path = os.path.join(music_folder, removed.get("folder", ""))
                if os.path.isdir(folder_path):
                    shutil.rmtree(folder_path)
            else:
                file_path = os.path.join(music_folder, removed.get("filename", ""))
                if os.path.isfile(file_path):
                    os.remove(file_path)
            # Remove associated image file if it was locally hosted
            img_filename = image_file_from_url(removed.get("image_url", ""))
            if img_filename:
                img_path = os.path.join(images_folder, img_filename)
                if os.path.isfile(img_path):
                    os.remove(img_path)
            return jsonify({"ok": True})
        return jsonify({"error": "Song not found"}), 404

    # ------------------------------------------------------------------
    # Update / deploy
    # ------------------------------------------------------------------

    def _current_channel():
        """Effective release channel: config value if set, else auto-detected
        from the checked-out branch — a device deployed straight onto the
        beta branch must not default to stable and offer itself a downgrade."""
        import subprocess
        with config_lock:
            try:
                with open(config_path, "r") as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
        channel = cfg.get("update_channel")
        if channel in CHANNEL_BRANCHES:
            return channel
        try:
            head = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=base_dir, capture_output=True, text=True, timeout=5,
            ).stdout.strip()
        except Exception:
            head = ""
        return "beta" if head == "beta" else "stable"

    @app.route("/api/update/status", methods=["GET"])
    def update_status():
        import subprocess

        def _git(*args, timeout=10):
            return subprocess.run(["git", *args], cwd=base_dir,
                                  capture_output=True, text=True, timeout=timeout)

        try:
            channel = _current_channel()
            branch = CHANNEL_BRANCHES[channel]
            _git("fetch", timeout=15)
            version = _git("log", "-1", "--pretty=%h %s", timeout=5).stdout.strip()
            head = _git("rev-parse", "HEAD", timeout=5).stdout.strip()
            target_res = _git("rev-parse", f"origin/{branch}", timeout=5)
            if target_res.returncode != 0:
                return jsonify({
                    "updates_available": False, "commits_behind": 0,
                    "channel": channel, "branch": branch,
                    "current_version": version,
                    "can_self_update": True, "manual_reason": None,
                    "note": f"Branch '{branch}' not found on origin",
                })
            behind_res = _git("rev-list", f"HEAD..origin/{branch}", "--count", timeout=5)
            behind = int(behind_res.stdout.strip() or "0")
            can_self, reason = check_self_update(base_dir, branch)
            return jsonify({
                # HEAD != target also covers channel switches, where the new
                # channel's branch may be *behind* the running commit (a
                # deliberate downgrade back to stable)
                "updates_available": head != target_res.stdout.strip(),
                "commits_behind": behind,
                "channel": channel,
                "branch": branch,
                "current_version": version,
                "can_self_update": can_self,
                "manual_reason": reason,
            })
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/update/apply", methods=["POST"])
    def update_apply():
        """Self-update: sync to the channel's branch + pip install, then exit
        so systemd restarts us on the new code (Restart=always) — no sudo
        needed. Refuses when the update would change the systemd unit; that
        path needs update.sh."""
        import subprocess
        import sys

        channel = _current_channel()
        branch = CHANNEL_BRANCHES[channel]
        can_self, reason = check_self_update(base_dir, branch)
        if not can_self:
            return jsonify({"error": reason}), 409

        fetch = subprocess.run(
            ["git", "fetch", "origin"],
            cwd=base_dir, capture_output=True, text=True, timeout=120,
        )
        if fetch.returncode != 0:
            detail = (fetch.stderr or fetch.stdout).strip()
            return jsonify({"error": f"git fetch failed: {detail}"}), 500

        # checkout -B syncs the local branch to origin's, handling normal
        # updates, switching onto beta, and downgrading back to stable alike
        pull = subprocess.run(
            ["git", "checkout", "-B", branch, f"origin/{branch}"],
            cwd=base_dir, capture_output=True, text=True, timeout=60,
        )
        if pull.returncode != 0:
            detail = (pull.stderr or pull.stdout).strip()
            return jsonify({"error": f"git checkout failed: {detail}"}), 500

        pip = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "--upgrade", "-r",
             os.path.join(base_dir, "requirements.txt")],
            cwd=base_dir, capture_output=True, text=True, timeout=600,
        )
        if pip.returncode != 0:
            detail = (pip.stderr or pip.stdout).strip()
            return jsonify({"error": f"pip install failed: {detail}"}), 500

        head = subprocess.run(
            ["git", "log", "-1", "--pretty=%h %s"],
            cwd=base_dir, capture_output=True, text=True, timeout=5,
        )
        version = head.stdout.strip()
        state.add_log(f"Update applied ({channel}: {version}) — restarting")
        if log_path:
            write_log(log_path, f"Update applied ({channel}: {version}) — restarting")

        # Exit after the response has flushed; systemd restarts the service
        # with the freshly pulled code
        threading.Timer(2.0, lambda: os._exit(0)).start()
        return jsonify({"ok": True, "restarting": True, "version": version})

    # ------------------------------------------------------------------
    # Import scan
    # ------------------------------------------------------------------

    @app.route("/api/import/scan", methods=["POST"])
    def import_scan():
        imported = []
        errors = []

        try:
            entries = sorted(os.listdir(import_folder))
        except Exception as e:
            return jsonify({"error": f"Cannot read import folder: {e}"}), 500

        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception:
                songs = []

            for entry in entries:
                entry_path = os.path.join(import_folder, entry)

                # Direct audio file → track
                if os.path.isfile(entry_path) and entry.lower().endswith(AUDIO_EXTS):
                    try:
                        song_id = secrets.token_hex(3)
                        safe_name = secure_filename(entry)
                        dest_filename = f"{song_id}_{safe_name}"
                        shutil.move(entry_path, os.path.join(music_folder, dest_filename))
                        song = {
                            "id": song_id,
                            "type": "track",
                            "name": derive_track_name(entry),
                            "filename": dest_filename,
                            "image_url": "",
                            "uploaded_at": datetime.now().isoformat(timespec="seconds"),
                        }
                        songs.append(song)
                        imported.append({"type": "track", "name": song["name"]})
                    except Exception as e:
                        errors.append(f"{entry}: {e}")

                # Subdirectory → audiobook
                elif os.path.isdir(entry_path):
                    try:
                        files = sorted([
                            f for f in os.listdir(entry_path)
                            if f.lower().endswith(AUDIO_EXTS)
                        ])
                        if not files:
                            continue
                        song_id = secrets.token_hex(3)
                        dest_folder = song_id
                        shutil.move(entry_path, os.path.join(music_folder, dest_folder))
                        chapters = [{"filename": f, "name": derive_track_name(f)} for f in files]
                        song = {
                            "id": song_id,
                            "type": "audiobook",
                            "name": derive_book_name(entry),
                            "folder": dest_folder,
                            "chapters": chapters,
                            "image_url": "",
                            "uploaded_at": datetime.now().isoformat(timespec="seconds"),
                        }
                        songs.append(song)
                        imported.append({"type": "audiobook", "name": song["name"], "chapters": len(chapters)})
                    except Exception as e:
                        errors.append(f"{entry}: {e}")

            if imported:
                save_json(songs_path, songs)

        return jsonify({"imported": imported, "errors": errors, "songs": songs})

    # ------------------------------------------------------------------
    # NFC status / cancel
    # ------------------------------------------------------------------

    @app.route("/api/nfc/status")
    def nfc_status():
        return jsonify(state.get_status())

    @app.route("/api/nfc/cancel", methods=["POST"])
    def nfc_cancel():
        # Only stops write mode. The song always stays in the library — the
        # same as when a write times out. (This used to delete the pending
        # song and its audio, which also wiped existing songs when re-writing
        # a sticker was cancelled.) Unwanted songs are deleted explicitly.
        state.cancel_write()
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # Retag existing song
    # ------------------------------------------------------------------

    @app.route("/api/songs/<song_id>/retag", methods=["POST"])
    def retag_song(song_id):
        if state._hw_error:
            return jsonify({"error": "NFC reader not available"}), 400
        song = lookup_song(song_id, songs_path, songs_lock)
        if not song:
            return jsonify({"error": "Song not found"}), 404
        state.add_log(f"Tag write requested for \"{song['name']}\"")
        state.request_write(song_id)
        return jsonify({"ok": True, "status": "pending"})

    # ------------------------------------------------------------------
    # Device sync
    # ------------------------------------------------------------------

    _sync_job = {"status": "idle", "total": 0, "done": 0, "current": "",
                 "pulled": [], "skipped": [], "errors": []}
    _sync_job_lock = threading.Lock()

    def _normalise_peer(raw):
        """Strip http(s)://, port, and trailing slashes from a peer hostname."""
        h = raw.strip()
        for prefix in ("https://", "http://"):
            if h.startswith(prefix):
                h = h[len(prefix):]
        h = h.split("/")[0]   # drop any path
        h = h.rsplit(":", 1)[0]  # drop port if present
        return h.strip()

    def _fetch_peer_songs(hostname):
        """Try hostname as-is, then with .local appended. Returns (songs, resolved_hostname)."""
        candidates = [hostname]
        if not hostname.endswith(".local"):
            candidates.append(hostname + ".local")
        last_err = None
        for h in candidates:
            try:
                url = f"http://{h}:5000/api/songs"
                req = urllib.request.urlopen(url, timeout=10)
                songs = json.loads(req.read().decode()).get("songs", [])
                return songs, h
            except Exception as e:
                last_err = e
        raise last_err

    @app.route("/api/sync/preview", methods=["POST"])
    def sync_preview():
        body = request.get_json(silent=True) or {}
        raw_peer = body.get("peer", "").strip()
        if not raw_peer:
            return jsonify({"error": "peer is required"}), 400

        peer = _normalise_peer(raw_peer)
        try:
            peer_songs, resolved = _fetch_peer_songs(peer)
            peer = resolved  # use whichever hostname actually worked
        except Exception as e:
            return jsonify({"error": f"Cannot reach {peer}: {e}"}), 400

        with songs_lock:
            try:
                with open(songs_path) as f:
                    local_songs = json.load(f)
            except Exception:
                local_songs = []

        local_ids = {s["id"] for s in local_songs}
        missing = [
            {
                "id": s["id"],
                "name": s.get("name"),
                "type": s.get("type", "track"),
                "chapter_count": len(s.get("chapters", [])) if s.get("type") == "audiobook" else None,
            }
            for s in peer_songs if s["id"] not in local_ids
        ]

        # Save peer hostname to config for next time
        with config_lock:
            try:
                with open(config_path) as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
            cfg["sync_peer"] = peer
            save_json(config_path, cfg)

        return jsonify({"missing": missing, "peer": peer})

    @app.route("/api/sync/pull", methods=["POST"])
    def sync_pull():
        body = request.get_json(silent=True) or {}
        raw_peer = body.get("peer", "").strip()
        if not raw_peer:
            return jsonify({"error": "peer is required"}), 400
        peer = _normalise_peer(raw_peer)

        with _sync_job_lock:
            if _sync_job.get("status") == "running":
                return jsonify({"error": "Sync already in progress"}), 409
            _sync_job.update({"status": "running", "total": 0, "done": 0,
                               "current": "Starting...", "pulled": [], "skipped": [], "errors": []})

        t = threading.Thread(
            target=run_sync,
            args=(peer, pi_ip, songs_path, songs_lock, music_folder,
                  images_folder, _sync_job, _sync_job_lock, log_path),
            daemon=True,
        )
        t.start()
        return jsonify({"ok": True})

    @app.route("/api/sync/status")
    def sync_status():
        with _sync_job_lock:
            return jsonify(dict(_sync_job))

    # ------------------------------------------------------------------
    # Activity log
    # ------------------------------------------------------------------

    log_path = os.path.join(base_dir, "activity.log")

    @app.route("/api/log")
    def get_log():
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            lines = [l.rstrip("\n") for l in lines if l.strip()]
            return jsonify({"lines": lines[-1000:][::-1]})  # newest first
        except FileNotFoundError:
            return jsonify({"lines": []})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # ------------------------------------------------------------------
    # Offline mode toggle
    # ------------------------------------------------------------------

    @app.route("/api/offline/toggle", methods=["POST"])
    def toggle_offline():
        is_offline = state.toggle_offline()
        return jsonify({"offline": is_offline})

    # ------------------------------------------------------------------
    # Manual play (web-triggered)
    # ------------------------------------------------------------------

    @app.route("/api/play", methods=["POST"])
    def play():
        body = request.get_json(silent=True) or {}
        song_id = body.get("id", "").strip()
        chapter_index = body.get("chapter_index")  # None = use saved progress
        if not song_id:
            return jsonify({"error": "id is required"}), 400

        song = lookup_song(song_id, songs_path, songs_lock)
        if not song:
            return jsonify({"error": "Song not found"}), 404

        try:
            state.add_log(f"Web play: \"{song['name']}\"...")
            chapter = start_playback(song, songs_path, songs_lock, config_path, config_lock,
                                     pi_ip, chapter_index=chapter_index, log_fn=state.add_log,
                                     keep=monitor.adopt if monitor else None)
            state.set_now_playing(song_id, chapter_index=chapter)
            if monitor:
                monitor.on_play()
            update_play_stats(song_id, songs_path, songs_lock)
            state.add_log(f"Now playing \"{song['name']}\"")
            if log_path:
                write_log(log_path, f'"{song["name"]}" started playing (web)')
            check_and_schedule_sleep(state, config_path, config_lock, pi_ip, log_path)
            return jsonify({"ok": True, "message": f"Now playing '{song['name']}'"})
        except Exception as e:
            state.set_playing(False)
            state.add_log(f"Play failed: {e}")
            return jsonify({"error": str(e)}), 500

    @app.route("/api/playback/status")
    def playback_status():
        # Reads from state + songs.json only — no Chromecast connection.
        # Position is kept fresh by the CastMonitor's push-driven saves.
        with state._lock:
            playing = state._stonies_playing
            song_id = state._current_song_id
            chapter_index = state._current_chapter_index

        if not playing or not song_id:
            return jsonify({"playing": False})

        with songs_lock:
            try:
                with open(songs_path, "r") as f:
                    songs = json.load(f)
            except Exception:
                songs = []

        matched = next((s for s in songs if s.get("id") == song_id), None)
        if not matched:
            return jsonify({"playing": False})

        result = {
            "playing": True,
            "song_id": song_id,
            "song_name": matched.get("name"),
            "song_type": matched.get("type", "track"),
            "chapter_index": chapter_index,
        }

        if matched.get("type") == "audiobook":
            prog = matched.get("progress", {})
            result["current_time"] = prog.get("current_time", 0)
            result["progress"] = prog
        elif matched.get("type") == "podcast":
            prog = matched.get("progress", {})
            result["current_time"] = prog.get("current_time", 0)
            result["episode_title"] = prog.get("episode_title", "")
        elif matched.get("type") == "radio":
            result["live"] = True

        return jsonify(result)

    @app.route("/api/playback/stop", methods=["POST"])
    def playback_stop():
        with config_lock:
            try:
                with open(config_path, "r") as f:
                    config = json.load(f)
            except Exception:
                config = {}

        speaker_name = config.get("speaker", "").strip()
        if not speaker_name:
            return jsonify({"error": "No speaker configured"}), 400

        try:
            import time as _time
            cast = find_cast(speaker_name, timeout=5)
            try:
                mc = cast.media_controller
                mc.update_status()
                _time.sleep(1)
                mc.stop()
            finally:
                cast.disconnect()
            state.set_playing(False)
            state.cancel_sleep()
            state.add_log(f"Playback stopped on \"{speaker_name}\"")
            if log_path:
                write_log(log_path, f'Playback stopped manually on "{speaker_name}"')
            return jsonify({"ok": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    # ------------------------------------------------------------------
    # Radio and podcasts: find them, check an address works
    # ------------------------------------------------------------------

    @app.route("/api/find/<kind>")
    def find_streams(kind):
        term = request.args.get("q", "").strip()
        if kind not in ("podcasts", "radio"):
            return jsonify({"error": "Not found"}), 404
        if len(term) < 2:
            return jsonify({"results": []})
        try:
            search = streams.search_podcasts if kind == "podcasts" else streams.search_radio
            return jsonify({"results": search(term)})
        except (streams.StreamError, ValueError) as e:
            return jsonify({"error": f"Searching didn't work: {e}"}), 502

    @app.route("/api/streams/check", methods=["POST"])
    def check_stream():
        """Try an address before saving. Podcasts also return the feed's name,
        picture and newest episode so the app can show them."""
        body = request.get_json(silent=True) or {}
        kind, url = body.get("kind"), (body.get("url") or "").strip()
        try:
            if kind == "radio":
                return jsonify({"ok": True, **streams.check_radio(url)})
            if kind == "podcast":
                feed = streams.fetch_feed(url)
                return jsonify({"ok": True, "title": feed["title"], "image": feed["image"],
                                **streams.episode_summary(feed["episodes"])})
            return jsonify({"error": "kind must be radio or podcast"}), 400
        except streams.StreamError as e:
            return jsonify({"error": f"That didn't work: {e}"}), 400

    @app.route("/api/disk")
    def api_disk():
        usage = shutil.disk_usage(music_folder)
        return jsonify({
            "free_gb": round(usage.free / 1024 ** 3, 2),
            "total_gb": round(usage.total / 1024 ** 3, 2),
        })

    @app.route("/api/box")
    def api_box():
        import socket
        return jsonify({"hostname": socket.gethostname()})

    @app.route("/api/wifi")
    def api_wifi():
        info = read_wifi_status()
        if info is None:
            return jsonify({"available": False})
        return jsonify({"available": True, **info})

    return app
