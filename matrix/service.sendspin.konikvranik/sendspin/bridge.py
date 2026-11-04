# SPDX-License-Identifier: GPL-3.0-or-later
#
# Most Kodi <-> Music Assistant. Kodi si mysli, ze hraje dummy (viz dummy.py),
# takze vsechny nativni ovladani (CEC, OSD, skin) hodi eventy sem a my je
# prekladame do controller@v1 prikazu pro MA skupinu; opacnym smerem zrcadlime
# stav MA do Kodi (pause/resume dummy, retag skladby, zarovnani pozice).
#
# Volume: ovladac meni Kodi Application volume (OSD notifikace) a delta se
# preklada na group volume; aplikace se VZDY vraci zpet - master volume
# Kodi/AV zustava netknuty, ztiseni dela SW gain naseho streamu.
#
# Vlakna: callbacky z client readeru chodi mimo hlavni vlakno Kodi - GUI
# volani se todi pres akcni frontu a vykonava je tick() z hlavni smycky.
# Programovane operace s Kodi playerem se mazeji pres _internal flag +
# _ignore_stop/_ignore_seek timestampy - player eventy prijdou ASYNCHRONNE
# az po resetu flagu (zkusenost: seek cykly rozbijely sync).

from __future__ import annotations

import json
import queue
import subprocess
import time

import xbmc


class MaBridge(xbmc.Monitor):
    POSITION_SYNC_S = 5.0
    POSITION_TOLERANCE_S = 2.0
    VOLUME_TOLERANCE = 2   # mensi delta ignorujeme (zaokrouhlovani UI)
    STREAM_END_DELAY_S = 1.5  # odklad teardownu - MA dela end+start pri seeku

    def __init__(self, client, director, audio, mirror, log=None,
                 stream_start_cmd="", video_start_cmd=""):
        super().__init__()
        self._client = client
        self._director = director
        self._audio = audio
        self._mirror = mirror
        self._log = log or (lambda msg: None)
        self._actions: queue.Queue = queue.Queue()
        self._internal = False          # True pri programovanych operacich Kodi
        self._kodi_volume = None        # posledni videny Application volume
        self._metadata = None
        self._last_pos_sync = 0.0
        self._ignore_stop_until = 0.0
        self._ignore_seek_until = 0.0
        self._ignore_play_until = 0.0   # okno vlastnich dummy play() volani
        self._pending_end_at: float | None = None
        # externi hooky (viz _run_hook): prikaz se spusti fire-and-forget
        self._stream_start_cmd = (stream_start_cmd or "").strip()
        self._video_start_cmd = (video_start_cmd or "").strip()
        self._video_was_playing = False  # edge detekce pro video_start_cmd

        client.on_metadata = self._cb_metadata
        client.on_group = self._cb_group
        client.on_controller = self._cb_controller
        client.on_stream_start = self._cb_stream_start
        client.on_stream_end = self._cb_stream_end
        client.on_player_command = self._cb_player_command
        client._on_disconnect = self._cb_disconnect
        client._mirror_feed_cb = self._cb_mirror_feed

    # --- callbacky z reader vlakna - jen do fronty ----------------------------

    def _cb_metadata(self, view):
        if view is None:
            return
        self._actions.put(("metadata", view))

    def _cb_group(self, group):
        self._actions.put(("group", group))

    def _cb_controller(self, state):
        self._actions.put(("controller", state))

    def _cb_stream_start(self, fmt):
        self._actions.put(("stream_start", fmt))

    def _cb_stream_end(self):
        # naplanovat odlozeny teardown (zrusi pripadny stream start do 1.5 s)
        self._pending_end_at = time.monotonic() + self.STREAM_END_DELAY_S
        self._actions.put(("stream_end", None))

    def _cb_disconnect(self):
        self._actions.put(("disconnect", None))

    def _cb_player_command(self, command, payload):
        self._actions.put(("player_cmd", (command, payload)))

    def _cb_mirror_feed(self, server_ts_us, data):
        # reader vlakno -> mirror timeline feed (mirror ma vlastni lock)
        self._mirror.feed_timeline(server_ts_us, data)

    # --- vstupni bod - vola service.py z hlavni smycky --------------------------

    def tick(self) -> None:
        """Zpracuje frontu akci + pravidelne poller (volume, pozice)."""
        while True:
            try:
                kind, data = self._actions.get_nowait()
            except queue.Empty:
                break
            self._dispatch(kind, data)
        self._poll_volume()
        self._poll_position()
        self._client.tick_metadata()
        self._tick_video_hook()
        if self._client._available_override is False \
                and not self._kodi_playing_anything():
            # media skoncila bez event handleru (Ended/Stopped prosel mimo,
            # crash jineho addonu apod.) - vratit dostupnost
            self._log("Kodi nic neprehrava - vracim dostupnost")
            self._client.set_available(True)
        if self._pending_end_at is not None \
                and time.monotonic() >= self._pending_end_at:
            self._pending_end_at = None
            self._log("odlozeny teardown probehl (stream se nevrátil)")
            self._teardown()

    # --- externi hooky -----------------------------------------------------------

    def _run_hook(self, cmd: str, what: str) -> None:
        """Spusti uzivatelsky prikaz z nastaveni addonu - fire-and-forget
        (Popen, nove session, zadny blokujici cekani v Kodi vlakne).
        Prazdny retezec = hook vypnuty. Chyby jen logujeme."""
        if not cmd:
            return
        try:
            subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
            self._log("hook %s: '%s' spusten" % (what, cmd))
        except Exception as exc:
            self._log("hook %s selhal (%s): %s" % (what, cmd, exc))

    def _tick_video_hook(self) -> None:
        """Edge detekce prehravani VIDEA v Kodi (dummy wav je audio, vizualizer
        take). Na nabezne hranu spusti video_start_cmd - pauza videa hranu
        nedefinuje (isPlayingVideo zustava True), seek take ne. Urceno pro
        externi automatizace (napr. EQ soundbaru na MOVIE pri filmu)."""
        try:
            playing = xbmc.Player().isPlayingVideo()
        except Exception:
            playing = False
        if playing and not self._video_was_playing:
            self._run_hook(self._video_start_cmd, "video_start")
        self._video_was_playing = playing

    # --- akce -------------------------------------------------------------------

    def _dispatch(self, kind, data):
        try:
            if kind == "metadata":
                self._do_metadata(data)
            elif kind == "group":
                self._do_group(data)
            elif kind == "controller":
                self._do_controller(data)
            elif kind == "stream_start":
                self._do_stream_start(data)
            elif kind == "stream_end":
                pass  # teardown az po odkladu v ticku (viz _cb_stream_end)
            elif kind == "disconnect":
                self._do_disconnect()
            elif kind == "player_cmd":
                self._do_player_command(*data)
        except Exception as exc:
            self._log("bridge akce %s failed: %s" % (kind, exc))

    def _do_metadata(self, view):
        prev = self._metadata
        self._metadata = view
        track_change = (prev is None
                        or prev.get("title") != view.get("title")
                        or prev.get("duration_ms") != view.get("duration_ms"))
        real_tags = bool(view.get("title") or view.get("artist"))
        if real_tags and self._director._active \
                and not self._director._tagged_play:
            # prvni realna metadata po startu streamu (dummy jel s
            # placeholder tagy) - restart s tagovanym ListItemem, aby CU
            # LRC Lyrics spustila hledani (reaguje na OnPlay + tagy itemu)
            self._internal = True
            self._ignore_stop_until = time.monotonic() + 1.5
            self._ignore_play_until = time.monotonic() + 2.5
            self._director.restart_with_tags(view.get("title", ""),
                                             view.get("artist", ""),
                                             view.get("album", ""),
                                             view.get("duration_ms", 0))
            self._internal = False
        else:
            self._director.update_track(view.get("title", ""),
                                        view.get("artist", ""),
                                        view.get("album", ""),
                                        view.get("duration_ms", 0),
                                        restart=bool(track_change))
        # lyrics timing: pri zmene tracku jednorazovy sync (kontinualne
        # doladi _poll_position s async-event gurdem). Mirror timeline se
        # NERE-anchoruje (server timeline je kontinualni pres tracky; re-anchor
        # by rozbil probihajici stream - base plati pro cely stream session).
        if track_change and self._director._active:
            self._ignore_seek_until = time.monotonic() + 1.0
            self._director.sync_position(view.get("position_ms", 0))
        # pause/resume dummy dle rychlosti prehravani (spec nema pause v
        # group/update - playback_speed 0 = pauza)
        playing = view.get("playing", False)
        if self._director.is_playing_dummy():
            paused = bool(xbmc.getCondVisibility("Player.Paused"))
            if playing == paused:  # rozjezd stavu -> dosadit pauzu/resume
                self._internal = True
                xbmc.Player().pause()
                self._internal = False
                self._log("dummy %s dle MA" % ("resumed" if playing else "paused"))

    def _do_group(self, group):
        state = group.get("playback_state")
        self._log("skupina: %s (%s)" % (group.get("group_name"), state))

    def _do_controller(self, state):
        self._log("controller: vol=%s cmds=%s" % (state.get("volume"),
                                                  state.get("supported_commands")))
        # POZOR: Kodi Application volume se NESMI synchronizovat s group
        # volume - app volume je master cesta (UI + LPCM filmy); passthrough
        # ji obchazi, takze synchronizace zpusobi "Dolby hraje, zbytek mlci".

    def _do_stream_start(self, fmt):
        view = self._metadata or {}
        if self._pending_end_at is not None:
            # MA pri seeku/prepinani dela end+start behem stovek ms -
            # zachovat dummy stav (media info, pozice, lyrics)
            self._pending_end_at = None
            self._log("stream restart bez teardownu - dummy zustava")
        else:
            self._run_hook(self._stream_start_cmd, "stream_start")
        self._audio.stream_started(fmt)
        # audio engine startuje PARALELNE s handoverem - MA streamuje realtime,
        # cekani na handover by znamenalo zahodit vsechny chunky; engine umi
        # EBUSY retry, dokud Kodi AE neprepne na dummy a neuvolni device
        if not self._audio._running:
            self._audio.start()
        # okno musi pokryt i cekani begin() na AE prepnut (az 8 s) - dummy
        # play() pak spusti OnPlay notifikaci naseho vlastniho mirror streamu
        self._ignore_play_until = time.monotonic() + 15.0
        ok = self._director.begin(view.get("title", ""), view.get("artist", ""),
                                  view.get("album", ""),
                                  view.get("duration_ms", 0))
        if not ok:
            self._log("handover selhal - stream bez vizualizace")
        # timeline kotva mirroru: pozice skladby v momente stream start
        # (metadata snapshot) - dummy Time == pozice skladby
        pos_ms = (view.get("position_ms", 0) or 0)
        try:
            self._mirror.set_timeline_base(
                self._client.first_chunk_server_ts(), pos_ms)
        except Exception:
            pass

    def _do_disconnect(self):
        self._pending_end_at = None
        self._teardown()

    def _do_player_command(self, command, payload):
        if command == "volume":
            vol = int(payload.get("volume", 100))
            self._audio.apply_volume(vol, self._client.state.muted)
            self._client.set_volume(vol, self._client.state.muted)
        elif command == "mute":
            mute = bool(payload.get("mute", False))
            self._audio.apply_volume(self._client.state.volume, mute)
            self._client.set_volume(self._client.state.volume, mute)
        elif command == "set_output_delay":
            self._client._output_delay_ms = int(payload.get("output_delay_ms", 0))
            self._client.set_volume(self._client.state.volume,
                                    self._client.state.muted)

    def _teardown(self):
        """Uklid po skonceni streamu: NEJDRIV zavrit nasi ALSA device, pak
        restore guisetting (obracene by Kodi AE narazilo na EBUSY a zustalo
        rozbite do restartu - UI/LPCM mlci, passthrough funguje)."""
        self._audio.stream_ended()
        self._audio.close_sync()
        self._director.end()

    # --- Kodi player eventy (hlavni vlakno Kodi) ----------------------------------

    def _preempt_external_media(self, reason: str) -> None:
        """Realni media startuje v Kodi: pauznout MA skupinu (resumable),
        okamzite uvolnit audio cestu (Kodi AE ceka na device!), client
        nedostupny dokud media hraji."""
        if self._internal or not self._director._active:
            return
        # guard na vlastni dummy play() - OnPlay/Started eventy prijdou
        # ASYNCHRONNE az po resetu _internal (okno nastavuje bridge)
        if time.monotonic() < self._ignore_play_until:
            return
        self._log("Kodi spustil realni media (%s) - pauza MA skupiny, "
                  "uvolnuji audio, client unavailable" % reason)
        self._internal = True
        self._ignore_stop_until = time.monotonic() + 1.5
        self._client.send_controller("pause")
        self._pending_end_at = None
        self._audio.stream_ended()
        self._audio.close_sync()
        self._director.end(keep_playback=True)
        self._internal = False
        self._client.set_available(False)

    def onNotification(self, sender: str, method: str, data):
        # Player.OnPlay prichazi PRED otevrenim audio device novym media -
        # jediny bod, kde stihneme uvolnit cestudrive nez Kodi AE narazi na
        # EBUSY (jinak film visi na "nacita obsah")
        try:
            if method != "Player.OnPlay" or not self._director._active:
                return
            now = time.monotonic()
            if now < self._ignore_play_until \
                    or now < self._ignore_seek_until \
                    or now < self._ignore_stop_until:
                return  # OnPlay naseho vlastniho play()/seeku/restartu
            if self._client._available_override is False:
                return  # uz jsme preemptovani
            self._preempt_external_media("Player.OnPlay")
        except Exception:
            pass

    def onPlayBackPaused(self):
        self._kodi_play_event("pause")

    def onPlayBackResumed(self):
        self._kodi_play_event("play")

    def onPlayBackStopped(self):
        self._on_real_media_stopped()

    def onPlayBackEnded(self):
        self._on_real_media_stopped()

    def _on_real_media_stopped(self):
        if not self._internal and not self._director._active \
                and self._client._available_override is False:
            # konec realnich medií - vratit dostupnost (uzivatel muze
            # v MA znovu spustit prehravani do tohoto playeru)
            self._log("realni media skoncila - client dostupny")
            self._client.set_available(True)
            return
        self._kodi_play_event("stop")

    def onPlayBackStarted(self):
        # pojistka: preemption normalne probehne uz v onNotification
        # (Player.OnPlay - drive nez Kodi otevre audio device)
        self._preempt_external_media("onPlayBackStarted")

    def onPlayBackSeek(self, time_s, seek_offset_s):
        # event od naseho programoveho seeku prijde ASYNCHRONNE az po resetu
        # _internal - proto timestamp guard (jinak seek cykly do MA)
        if time.monotonic() < self._ignore_seek_until:
            return
        if self._internal or not self._director.is_playing_dummy():
            return
        # uzivatel seekoval v OSD - prelozit na relativni seek ve skupine
        self._log("OSD seek %+d s -> seek_relative" % seek_offset_s)
        self._client.send_controller("seek_relative",
                                     offset_ms=int(seek_offset_s * 1000))

    def _kodi_play_event(self, event):
        if self._internal or not self._director._active:
            return
        if event == "pause":
            self._client.send_controller("pause")
        elif event == "play":
            self._client.send_controller("play")
        elif event == "stop":
            if time.monotonic() < self._ignore_stop_until:
                return  # stop z naseho vlastniho restartu s tagy
            # stop dummy (OSD stop nebo start jineho media): PAUZA skupiny
            # (resumable z MA) + okamzite uvolneni audio cesty; dostupnost
            # resi onPlayBackStarted/onPlayBackStopped realniho media
            self._log("dummy stop - pauzuji MA skupinu, uvolnuji audio")
            self._ignore_stop_until = time.monotonic() + 1.5
            self._client.send_controller("pause")
            self._pending_end_at = None
            self._audio.stream_ended()
            self._audio.close_sync()
            self._director.end(keep_playback=True)
            self._client.set_available(False)

    # --- poller ---------------------------------------------------------------------

    def _poll_volume(self):
        if not self._director._active:
            self._kodi_volume = None
            return
        props = self._jsonrpc("Application.GetProperties",
                              {"properties": ["volume"]}) or {}
        vol = props.get("volume")
        if vol is None:
            return
        if self._kodi_volume is not None \
                and abs(vol - self._kodi_volume) >= self.VOLUME_TOLERANCE \
                and self._director._active \
                and "volume" in (self._client.state.controller or {}).get(
                    "supported_commands", []):
            # ovladac zmenil Kodi app volume -> prelozit RELATIVNI delta na
            # group volume a HLED app volume vratit: master Kodi/AV zustava
            # netknuty, ztiseni dela SW gain nashego streamu. Relativni delta,
            # aby fungovaly opakovane klavesy (app volume vracime zpet).
            delta = vol - self._kodi_volume
            group_now = (self._client.state.controller or {}).get("volume")
            if group_now is None:
                group_now = self._client.state.volume
            target = max(0, min(100, int(group_now) + delta))
            self._log("volume key: %+d -> group %d (app vracim na %d)"
                      % (delta, target, self._kodi_volume))
            self._client.send_controller("volume", volume=target)
            self._jsonrpc("Application.SetVolume",
                          {"volume": int(self._kodi_volume)})
        self._kodi_volume = vol

    def _poll_position(self):
        now = time.monotonic()
        if now - self._last_pos_sync < self.POSITION_SYNC_S:
            return
        self._last_pos_sync = now
        # POZOR: po teardown director._active=False; is_playing_dummy na
        # stopnutym playeru vraci POSLEDNI soubor -> bez active guardu by
        # poll seekoval mrtvy player a shazoval preemption
        if not self._director._active:
            return
        if not self._director.is_playing_dummy() \
                or not xbmc.Player().isPlaying():
            return
        # ZIVA vyextrapolovana pozice skladby (snapshot ze server/state je
        # staticky mezi zpravami -> dummy by se porad seekoval zpet)
        view = self._client.metadata_view()
        if view is None:
            return
        try:
            player = xbmc.Player()
            kodi_pos = player.getTime()
            # + lyrics offset: dummy bezi pred songem, aby texty prisly driv
            song_pos = (view.get("position_ms", 0)
                        + self._director.lyrics_offset_ms) / 1000.0
            if abs(kodi_pos - song_pos) > self.POSITION_TOLERANCE_S:
                # gurdy na async eventy (viz onPlayBackSeek/onNotification)
                now2 = time.monotonic()
                self._ignore_seek_until = now2 + 1.0
                self._ignore_play_until = now2 + 1.0
                self._internal = True
                player.seekTime(max(0.0, song_pos))
                self._internal = False
                self._log("pozice dummy dosazena na %.1f s (drift %.1f s)"
                          % (song_pos, kodi_pos - song_pos))
        except Exception:
            pass

    def _kodi_playing_anything(self) -> bool:
        try:
            return bool(xbmc.Player().isPlaying())
        except Exception:
            return False

    def _jsonrpc(self, method: str, params: dict):
        query = json.dumps({"jsonrpc": "2.0", "method": method,
                            "params": params, "id": 1})
        try:
            resp = json.loads(xbmc.executeJSONRPC(query))
            return resp.get("result")
        except Exception as exc:
            self._log("jsonrpc %s failed: %s" % (method, exc))
            return None
