"""
On-demand Chromecast media status listener.

Runs as a background daemon thread. Takes over the connection each cast was
sent on (adopt(), so the Stonies receiver is never left with no connection,
which shuts it down), or connects when a cast starts (on_play()). When a cast moves
to another speaker, the old one is left playing: its connection is kept open,
untracked, until it stops (see CastMonitor._park). Receives push
notifications from the Chromecast while connected — no polling.

Responsibilities:
  - Log "finished" and "stopped" events to activity.log
  - Save audiobook position every 60 s during playback (push-driven)
  - Detect end-of-audiobook (last chapter FINISHED) and clear saved progress
  - Podcasts: save the place in the episode, and on FINISHED remember the
    episode as heard (so "next unplayed" moves on) and clear the place
  - Update NFCState when playback ends (naturally, cancelled, or speaker lost)
"""
import json
import time
import threading
from datetime import datetime
from urllib.parse import unquote, urlparse

from storage import save_json


class _MediaListener:
    """Thin adapter — forwards pychromecast callbacks into CastMonitor."""

    def __init__(self, on_status):
        self._on_status = on_status

    def new_media_status(self, status):
        try:
            self._on_status(status)
        except Exception as e:
            print(f"[Monitor] Callback error: {e}")


class _ConnectionListener:
    """Notifies CastMonitor when the socket to the speaker drops unexpectedly."""

    def __init__(self, on_lost):
        self._on_lost = on_lost

    def new_connection_status(self, status):
        if getattr(status, "status", None) in ("DISCONNECTED", "FAILED", "LOST"):
            try:
                self._on_lost()
            except Exception:
                pass


class _CastStatusListener:
    """Forwards a speaker's app changes (a receiver opening or closing)."""

    def __init__(self, on_status):
        self._on_status = on_status

    def new_cast_status(self, status):
        try:
            self._on_status(status)
        except Exception as e:
            print(f"[Monitor] Cast status callback error: {e}")


# A speaker the box has moved away from is kept connected until it stops, at
# most this many at once. Closing the last connection to the Stonies receiver
# shuts it down, so disconnecting straight away would stop the old speaker.
_MAX_PARKED = 3
# How long a parked speaker must stay idle before it counts as finished. Long
# enough to ride over the idle moment between an audiobook's chapters.
_PARKED_IDLE_GRACE = 60


class CastMonitor:

    def __init__(self, state, songs_path, songs_lock,
                 config_path, config_lock, log_path):
        self._state = state
        self._songs_path = songs_path
        self._songs_lock = songs_lock
        self._config_path = config_path
        self._config_lock = config_lock
        self._log_path = log_path
        self._cast = None
        self._connected_speaker = None
        self._last_player_state = None
        self._last_position_save = 0
        self._play_event = threading.Event()
        self._pending_speaker = ""
        self._dead_casts = []          # casts whose connection dropped, awaiting cleanup
        self._dead_lock = threading.Lock()
        self._parked = []              # old speakers left playing, see _park
        self._handoffs = []            # connections a play passed over, see adopt
        self._play_requested = False

    def start(self):
        t = threading.Thread(target=self._run, daemon=True, name="cast-monitor")
        t.start()

    def adopt(self, cast, speaker_name):
        """Take over the connection a play was just sent on. Any thread.

        Pass as start_playback's keep. The Stonies receiver shuts down when
        its last connection closes, so the play's connection must not be
        closed before the monitor holds one; taking over that same
        connection leaves no gap (and saves a second speaker search).
        """
        with self._dead_lock:
            self._handoffs.append((cast, speaker_name))
        self._play_event.set()

    def on_play(self):
        """Signal that a cast has just started. Called from nfc_daemon or api."""
        self._pending_speaker = self._get_speaker()
        self._play_requested = True
        self._play_event.set()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _run(self):
        try:
            import ctypes, ctypes.util
            libc = ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)
            libc.prctl(15, b"cast-monitor", 0, 0, 0)
        except Exception:
            pass
        while True:
            # Block until on_play() fires; clear immediately so the loop
            # only runs once per signal, never spins.
            self._play_event.wait()
            self._play_event.clear()

            self._reap_dead_casts()

            with self._dead_lock:
                handoffs, self._handoffs = self._handoffs, []
            for cast, speaker in handoffs:
                try:
                    self._take_over(cast, speaker)
                except Exception as e:
                    print(f"[Monitor] Couldn't take over '{speaker}': {e}")

            # Woken only to clean up (a dropped or finished speaker)
            if not self._play_requested:
                continue
            self._play_requested = False

            try:
                speaker = self._pending_speaker
                if not speaker:
                    continue

                # Speaker changed: leave the old one playing rather than
                # disconnecting, which would stop the Stonies receiver.
                if self._connected_speaker != speaker:
                    self._park()

                # Connect if we don't have a live connection yet.
                # If still connected from the previous play (same speaker),
                # the existing socket is reused — no reconnect needed.
                if self._cast is None:
                    self._connect(speaker)

            except Exception as e:
                print(f"[Monitor] Unexpected error: {e}")
                self._disconnect()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def _get_speaker(self):
        try:
            with self._config_lock:
                with open(self._config_path, "r") as f:
                    config = json.load(f)
            return config.get("speaker", "").strip()
        except Exception:
            return ""

    def _connect(self, speaker_name):
        from nfc_daemon import find_cast
        print(f"[Monitor] Connecting to '{speaker_name}'...")
        try:
            self._attach(find_cast(speaker_name), speaker_name)
            print(f"[Monitor] Connected to '{speaker_name}'")
        except Exception as e:
            print(f"[Monitor] Connect failed: {e}")

    def _attach(self, cast, speaker_name):
        """Start tracking playback on cast, a connected speaker."""
        cast.media_controller.register_status_listener(
            _MediaListener(lambda status: self._on_media_status(status, cast))
        )
        cast.register_connection_listener(
            _ConnectionListener(lambda: self._on_connection_lost(cast))
        )
        self._cast = cast
        self._connected_speaker = speaker_name

    def _take_over(self, cast, speaker_name):
        """Track playback on a connection handed over by adopt()."""
        old = self._cast
        if old is not None and self._connected_speaker == speaker_name:
            # Same speaker: the new connection keeps its player alive, so
            # the old one can close without stopping anything
            self._disconnect()
        elif old is not None:
            self._park()
        # Older connections to this speaker, left over from moving away from
        # it earlier, aren't needed any more
        with self._dead_lock:
            stale = [e["cast"] for e in self._parked
                     if getattr(e["cast"], "name", None) == speaker_name]
        for c in stale:
            self._retire(c)
        self._attach(cast, speaker_name)
        print(f"[Monitor] Tracking '{speaker_name}'")

    def _disconnect(self):
        cast = self._cast
        self._cast = None
        self._connected_speaker = None
        self._last_player_state = None
        if cast:
            try:
                cast.disconnect()
            except Exception:
                pass

    def _park(self):
        """Stop tracking the current speaker without stopping its playback.

        The connection stays open until the speaker finishes, is stopped,
        switches app or drops (see _retire), then is disconnected on the
        monitor thread. Disconnecting an idle speaker stops nothing.
        """
        cast = self._cast
        self._cast = None
        self._connected_speaker = None
        self._last_player_state = None
        if cast is None:
            return
        app_id = getattr(cast.status, "app_id", None)
        if not app_id:
            # Nothing open on the speaker, so nothing to keep alive
            self._retire(cast, force=True)
            self._reap_dead_casts()
            return

        entry = {"cast": cast, "app_id": app_id, "idle_timer": None}

        def on_cast_status(status):
            # Receiver closed, or another app took over the speaker
            if getattr(status, "app_id", None) != app_id:
                self._retire(cast)

        def on_media_status(status):
            if status.player_state == "IDLE":
                if entry["idle_timer"] is None:
                    t = threading.Timer(_PARKED_IDLE_GRACE, self._retire, args=(cast,))
                    t.daemon = True
                    entry["idle_timer"] = t
                    t.start()
            elif entry["idle_timer"] is not None:
                entry["idle_timer"].cancel()
                entry["idle_timer"] = None

        cast.register_status_listener(_CastStatusListener(on_cast_status))
        cast.media_controller.register_status_listener(_MediaListener(on_media_status))

        with self._dead_lock:
            self._parked.append(entry)
            oldest = self._parked[0]["cast"] if len(self._parked) > _MAX_PARKED else None
        print(f"[Monitor] Left '{getattr(cast, 'name', 'speaker')}' playing")
        if oldest is not None:
            self._retire(oldest)
            self._reap_dead_casts()

    def _retire(self, cast, force=False):
        """Queue a parked speaker for disconnecting. Safe from any thread."""
        with self._dead_lock:
            entry = next((e for e in self._parked if e["cast"] is cast), None)
            if entry is None and not force:
                return
            if entry is not None:
                self._parked.remove(entry)
                if entry["idle_timer"] is not None:
                    entry["idle_timer"].cancel()
            if cast not in self._dead_casts:
                self._dead_casts.append(cast)
        self._play_event.set()   # wake the monitor thread to disconnect it

    def _reap_dead_casts(self):
        """Disconnect casts whose connection dropped (see _on_connection_lost).

        Must run on the monitor thread: pychromecast fires the lost callback
        on the socket client's own thread, and disconnect() joins that
        thread — calling it from the callback would deadlock.
        """
        with self._dead_lock:
            dead, self._dead_casts = self._dead_casts, []
        for cast in dead:
            try:
                cast.disconnect()
            except Exception:
                pass
        if dead:
            print(f"[Monitor] Cleaned up {len(dead)} dropped connection(s)")

    def _on_connection_lost(self, cast):
        """Called by _ConnectionListener when the socket to a speaker drops."""
        if cast is not self._cast:
            self._retire(cast)   # a parked speaker, or one already replaced
            return
        print("[Monitor] Speaker connection lost unexpectedly")
        self._state.set_playing(False)
        # Queue the cast for cleanup on the monitor thread. Just dropping the
        # reference is not enough: pychromecast's socket client keeps
        # retrying the connection forever until disconnect() is called, and
        # those orphaned threads used to pile up until the whole process ran
        # out of resources.
        cast = self._cast
        self._cast = None
        self._connected_speaker = None
        self._last_player_state = None
        if cast:
            with self._dead_lock:
                self._dead_casts.append(cast)
            self._play_event.set()   # wake for cleanup only, no reconnect

    # ------------------------------------------------------------------
    # Media status callback (runs on pychromecast socket thread)
    # ------------------------------------------------------------------

    def _on_media_status(self, status, cast=None):
        from activity_log import write_log

        if cast is not None and cast is not self._cast:
            return   # from a speaker the box has moved away from

        player_state = status.player_state
        idle_reason = getattr(status, "idle_reason", None) if player_state == "IDLE" else None
        current_time = round(status.current_time or 0, 1)
        content_id = status.content_id or ""

        with self._state._lock:
            stonies_playing = self._state._stonies_playing
            song_id = self._state._current_song_id
            chapter_index = self._state._current_chapter_index

        if not stonies_playing or not song_id:
            self._last_player_state = player_state
            return

        song = self._lookup_song(song_id)
        song_name = song.get("name", "Unknown") if song else "Unknown"
        prev_state = self._last_player_state
        self._last_player_state = player_state

        if player_state == "IDLE":
            if idle_reason == "FINISHED":
                # Only treat as the end of everything when the last chapter finishes.
                # Mid-queue FINISHED events (between chapters) are ignored.
                if self._is_last_chapter(song, content_id):
                    write_log(self._log_path, f'"{song_name}" finished')
                    self._state.add_log(f'"{song_name}" finished')
                    self._state.set_playing(False)
                    if song and song.get("type") == "audiobook":
                        # Clear saved progress so next play starts from the beginning
                        self._clear_progress(song_id)
                    elif song and song.get("type") == "podcast":
                        self._finish_episode(song_id, content_id)

            elif idle_reason in ("CANCELLED", "INTERRUPTED"):
                if prev_state in ("PLAYING", "PAUSED", "BUFFERING"):
                    write_log(self._log_path, f'"{song_name}" stopped')
                    self._state.set_playing(False)

        # Throttled position save for audiobooks while playing/paused.
        # 60 s keeps SD-card writes down; resume position is coarse anyway.
        if (player_state in ("PLAYING", "PAUSED")
                and song and song.get("type") in ("audiobook", "podcast")):
            now = time.time()
            if now - self._last_position_save >= 60:
                self._last_position_save = now
                if song.get("type") == "podcast":
                    self._save_episode_time(song_id, current_time, content_id)
                else:
                    self._save_progress(song_id, song, chapter_index, current_time, content_id)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _lookup_song(self, song_id):
        with self._songs_lock:
            try:
                with open(self._songs_path, "r") as f:
                    songs = json.load(f)
                return next((s for s in songs if s.get("id") == song_id), None)
            except Exception:
                return None

    def _is_last_chapter(self, song, content_id):
        """True if content_id refers to the last chapter, or if this is a track."""
        if not song or song.get("type") != "audiobook":
            return True  # tracks always count as final
        if not content_id:
            return True
        try:
            path = urlparse(content_id).path
            parts = path.split("/music/", 1)
            if len(parts) == 2:
                ch_file = unquote(parts[1]).split("/", 1)[-1]
                chapters = song.get("chapters", [])
                return bool(chapters) and chapters[-1].get("filename") == ch_file
        except Exception:
            pass
        return False

    def _clear_progress(self, song_id):
        with self._songs_lock:
            try:
                with open(self._songs_path, "r") as f:
                    songs = json.load(f)
                for s in songs:
                    if s.get("id") == song_id:
                        s.pop("progress", None)
                        break
                save_json(self._songs_path, songs)
            except Exception:
                pass

    def _update_song(self, song_id, change):
        with self._songs_lock:
            try:
                with open(self._songs_path, "r") as f:
                    songs = json.load(f)
                for s in songs:
                    if s.get("id") == song_id:
                        change(s)
                        break
                save_json(self._songs_path, songs)
            except Exception:
                pass

    def _save_episode_time(self, song_id, current_time, content_id):
        """Keep the place in the podcast episode that's on. The episode itself
        was recorded when it started (nfc_daemon.cast_podcast)."""
        def change(s):
            prog = s.get("progress") or {}
            if prog.get("episode_url") and (not content_id or content_id == prog["episode_url"]):
                prog["current_time"] = current_time
                prog["updated_at"] = datetime.now().isoformat(timespec="seconds")
                s["progress"] = prog
        self._update_song(song_id, change)

    def _finish_episode(self, song_id, content_id):
        def change(s):
            prog = s.get("progress") or {}
            if prog.get("episode_guid") and (not content_id or content_id == prog.get("episode_url")):
                s["last_finished_guid"] = prog["episode_guid"]
                s.pop("progress", None)
        self._update_song(song_id, change)

    def _save_progress(self, song_id, song, chapter_index, current_time, content_id):
        """Save audiobook position, identifying chapter from content URL if possible."""
        if content_id:
            try:
                path = urlparse(content_id).path
                parts = path.split("/music/", 1)
                if len(parts) == 2:
                    ch_file = unquote(parts[1]).split("/", 1)[-1]
                    for i, ch in enumerate(song.get("chapters", [])):
                        if ch.get("filename") == ch_file:
                            chapter_index = i
                            with self._state._lock:
                                self._state._current_chapter_index = chapter_index
                            break
            except Exception:
                pass

        with self._songs_lock:
            try:
                with open(self._songs_path, "r") as f:
                    songs = json.load(f)
                for s in songs:
                    if s.get("id") == song_id and s.get("type") == "audiobook":
                        progress = {
                            "current_time": current_time,
                            "updated_at": datetime.now().isoformat(timespec="seconds"),
                        }
                        if chapter_index is not None:
                            progress["chapter_index"] = chapter_index
                        s["progress"] = progress
                        break
                save_json(self._songs_path, songs)
            except Exception:
                pass
