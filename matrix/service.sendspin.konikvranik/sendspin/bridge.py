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

from .dummy import WINDOW_VISUALISATION


class MaBridge(xbmc.Monitor):
    POSITION_SYNC_S = 5.0
    POSITION_TOLERANCE_S = 2.0
    HEALTH_LOG_S = 60.0
    VOLUME_TOLERANCE = 2   # mensi delta ignorujeme (zaokrouhlovani UI)
    STREAM_END_DELAY_S = 1.5  # odklad teardownu - MA dela end+start pri seeku
    # mirror = HTTP ring (mirror_proc), ring se sam trimuje na ~11 min
    # (DEFAULT_RING_BYTES) - zadny cap neni treba (nefilesystem)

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
        self._pending_kodi_stop_at: float | None = None  # dummy stop s ceckanim
        self._last_anchor_at = 0.0      # cas posledni kotvy mirror timeline
        self._last_stall_log = 0.0      # cooldown watchdog logu
        self._last_health_log = 0.0     # cooldown health logu (1/min)
        self._stall_nudges = 0          #kolik state nudgu stall uz dostal
        self._own_play_at = 0.0         # cas posledniho VLASTNIHO play() (guard)
        # False, dokud mirror nema KANONICKOU kotvu (byte44 = song 0 dle
        # metadat). Provisional kotva (byte44 = pozice joinu) se MUSI
        # opravit hned jak prijdou metadata - i u STEJNE skladby (replay:
        # track_change=False by re-anchor nikdy nespustil; 4. 11. 12:09:
        # Kodi seekoval na byte 51 MB, ring zacinal na 44 -> jen ticho)
        self._anchor_canonical = False
        # pozice + wall-clock posledni KANONICKE kotvy - kdyz MA pozice
        # odstoji od "anchor_pos + elapsed" vic nez 3 s (seek uvnitr
        # skladby, restart streamu, korekce pozice), ring je ve spatne
        # domene -> nutny re-anchor, jinak dummy/lyrics ctou ticho
        # (4. 11. 15:33 seek -27.9 s: stejna skladba = zadny re-anchor,
        # lyrics mimo sync; 15:38: stale metadata z minule session kotvily
        # 340 s, skutecna 28.5 s -> vizu zamrzla na tichu)
        self._anchor_pos_ms: int | None = None
        self._anchor_wall = 0.0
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

    def _cb_stream_start(self, fmt, in_place=False):
        self._actions.put(("stream_start", (fmt, in_place)))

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
        self._health_log()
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
        if self._pending_kodi_stop_at is not None \
                and time.monotonic() >= self._pending_kodi_stop_at:
            self._pending_kodi_stop_at = None
            if self._kodi_playing_anything():
                # repeat-cycle dummy restart potvrdeny - jen konec itemu,
                # NE skutecny stop uzivatele
                self._log("dummy se restartoval (repeat-cycle) - stop ignorovan")
                return
            self._log("dummy stop potvrzen - pauzuji MA skupinu, uvolnuji audio")
            self._ignore_stop_until = time.monotonic() + 1.5
            self._client.send_controller("pause")
            self._pending_end_at = None
            self._audio.stream_ended()
            self._audio.close_sync()
            self._director.end(keep_playback=True)
            self._client.set_available(False)
        # WATCHDOG MA member-stall: stream aktivni, MA hlasi playing, ale
        # chunky netectou > 20 s (4. 11. 2026: 21 s bez chunku pri vstupu
        # clena do skupiny) - log + state nudge (pozadost o pokracovani)
        if self._client.state.stream_active \
                and self._client.last_chunk_at \
                and (self._metadata or {}).get("playing"):
            idle = time.monotonic() - self._client.last_chunk_at
            if idle <= 20 and self._stall_nudges:
                self._stall_nudges = 0  # chunky zase tekou
            if idle > 20 and time.monotonic() - self._last_stall_log > 60:
                self._last_stall_log = time.monotonic()
                if self._stall_nudges >= 2:
                    # ani 2 nudgy nepomohly (4. 11. 14:52: MA nerespondoval,
                    # o 200 ms pozdeji stejne resetoval WS) -> clean
                    # reconnect; audio je stejne mrtve, lepsi nez cekat
                    self._stall_nudges = 0
                    self._log("WATCHDOG: stream aktivni bez chunku %.0f s "
                              "po 2 nudgzich - vynuceny reconnect" % idle)
                    self._client.force_reconnect()
                else:
                    self._stall_nudges += 1
                    self._log("WATCHDOG: stream aktivni bez chunku %.0f s "
                              "(MA member stall?) - state nudge %d"
                              % (idle, self._stall_nudges))
                    # staticke bary = zmrzly frame na monitoru (queue-end
                    # drain / MA stall) - vizu zavrit, teardown nech MA
                    self._close_visualisation()
                    try:
                        self._client.refresh_state()
                    except Exception:
                        pass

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
                self._do_stream_start(*data)
            elif kind == "stream_end":
                self._do_stream_end()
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
        # diagnostika doménové chyby po joinu (dummy 28.5 s vs MA 253.8 s,
        # 4. 11. 15:38 - bez tehle radky nelze rict, co MA poslal kdy)
        self._log("metadata: title=%r pos=%s playing=%s change=%s "
                  "canonical=%s tagged_play=%s"
                  % (view.get("title", "")[:30],
                     view.get("position_ms"), view.get("playing"),
                     track_change, self._anchor_canonical,
                     self._director._tagged_play))
        # lyrics timing: pri zmene tracku RE-ANKOROVAT mirror timeline na
        # domenu nove skladby (byte 44 = zacatek aktualni skladby) - jinak
        # by seeky pollu/sync_position strilely do adresniho prostoru
        # PREDCHOZI skladby. MA vetsinou dela end+start (kotva uz probehla
        # v _do_stream_start - guard 8 s); pri bezsvarovem konec streamu
        # (kontinualni timeline) re-anchor tady.
        # POZOR: re-anchor MUSI byt PRED restart_with_tags/update_track -
        # gen++ po play() zabi cerstve Kodi spojeni a seek v reconnectu
        # ceka na prazdny ring -> Kodi main thread uvizne v curl timeoutech
        # a GIL drzeny python bindingem zamrzne cely addon (4. 11. 2026:
        # 22 s bez chunku + zpozdeny OnPlay spustil preempt -> MA eviktnula
        # roli -> prehravani v MA se zastavilo). Stejne pravidlo plati
        # v _do_stream_start (kotva pred begin()).
        # JEN pri PLAYING - pauzni metadata ztraci progress/duration
        # (track_change false-positive) a seek/re-anchor na pauznutem
        # dummy blokuje Kodi main thread (teardown stop() visi, viz
        # zustava - 4. 11. 11:28).
        playing = view.get("playing", False)
        # kotva odstala? (viz _anchor_pos_ms komentar) - jen pri playing,
        # pauza nechava pozici stat a elapsed by staleness vyvolal falso
        anchor_stale = False
        if playing and self._anchor_canonical \
                and self._anchor_pos_ms is not None:
            expected = self._anchor_pos_ms \
                + (time.monotonic() - self._anchor_wall) * 1000
            anchor_stale = abs(view.get("position_ms", 0) - expected) > 3000
        restarted = False
        if real_tags and self._director._active \
                and not self._director._tagged_play:
            # prvni realna metadata po startu streamu (dummy jel s
            # placeholder tagy) - restart s tagovanym ListItemem, aby CU
            # LRC Lyrics spustila hledani (reaguje na OnPlay + tagy itemu).
            # Kanonicky re-anchor TED (pred restartem) - restart hned
            # otevre nove spojeni uz na nove generaci.
            need_anchor = playing and (
                track_change
                or not self._anchor_canonical
                or anchor_stale) \
                and time.monotonic() - self._last_anchor_at > 2.0
            if need_anchor:
                try:
                    self._set_anchor(view.get("position_ms", 0) or 0)
                except Exception:
                    pass
            self._internal = True
            self._ignore_stop_until = time.monotonic() + 1.5
            self._ignore_play_until = time.monotonic() + 2.5
            self._own_play_at = time.monotonic()
            self._director.restart_with_tags(view.get("title", ""),
                                             view.get("artist", ""),
                                             view.get("album", ""),
                                             view.get("duration_ms", 0))
            self._internal = False
            restarted = True
        else:
            self._director.update_track(view.get("title", ""),
                                        view.get("artist", ""),
                                        view.get("album", ""),
                                        view.get("duration_ms", 0),
                                        restart=bool(track_change))
        # re-anchor i pro STEJNOU skladbu: replay (provisional kotva),
        # seek uvnitr skladby / restart streamu (anchor_stale) - jinak
        # ring zustava ve stare domene a dummy/lyrics ctou ticho
        if (track_change or not self._anchor_canonical or anchor_stale) \
                and self._director._active and playing:
            anchored = False
            if time.monotonic() - self._last_anchor_at > 2.0:
                try:
                    self._set_anchor(view.get("position_ms", 0) or 0)
                    anchored = True
                except Exception:
                    pass
            if anchored and not restarted:
                # gen++ zavrel aktivni dummy spojeni a tagged restart
                # neproběhl (metadata bez title) - PAPlayer uvidi EOF =
                # "Stream Finished" = item end = vizualizer zmizi (4. 11.
                # 11:42). Reopen hned po re-anchoru.
                self._internal = True
                self._ignore_stop_until = time.monotonic() + 1.5
                self._ignore_play_until = time.monotonic() + 2.5
                self._own_play_at = time.monotonic()
                self._director.reopen()
                self._internal = False
            self._director.sync_position(
                        self._clamp_seek_ms(view.get("position_ms", 0)))
        # pause/resume dummy dle rychlosti prehravani (spec nema pause v
        # group/update - playback_speed 0 = pauza). Pauza ZAVRE vizualizer
        # (frozen frame na monitoru nikdo nechce - 4. 11.), resume ho
        # vrati zpet.
        playing = view.get("playing", False)
        if self._director.is_playing_dummy():
            paused = bool(xbmc.getCondVisibility("Player.Paused"))
            if playing == paused:  # rozjezd stavu -> dosadit pauzu/resume
                self._internal = True
                xbmc.Player().pause()
                self._internal = False
                self._log("dummy %s dle MA" % ("resumed" if playing else "paused"))
                if playing:
                    # resume: pozici hned (poll by trval az 5 s + tolerance
                    # 2 s = lyrics az 7 s mimo sync po odpauzovani)
                    self._ignore_seek_until = time.monotonic() + 1.0
                    self._director.sync_position(
                        self._clamp_seek_ms(view.get("position_ms", 0) or 0))
                    self._director._open_visualisation()
                else:
                    self._close_visualisation()
        # mirror idle-produkce jen dokud MA hraje (po pauze dummy hrana
        # zamrzne - resume ji gap-fillem dosahne). Kdyz uz bezi odlozeny
        # teardown po konci streamu, toggle NE - extend musi zustat, jinak
        # Kodi ctecka uvizne a Player.stop() v teardownu zablokuje
        if self._director._active and self._pending_end_at is None:
            self._mirror.set_extend_enabled(playing)

    def _do_group(self, group):
        state = group.get("playback_state")
        self._log("skupina: %s (%s)" % (group.get("group_name"), state))

    def _do_controller(self, state):
        self._log("controller: vol=%s cmds=%s" % (state.get("volume"),
                                                  state.get("supported_commands")))
        # POZOR: Kodi Application volume se NESMI synchronizovat s group
        # volume - app volume je master cesta (UI + LPCM filmy); passthrough
        # ji obchazi, takze synchronizace zpusobi "Dolby hraje, zbytek mlci".

    def _do_stream_start(self, fmt, in_place=False):
        if in_place:
            # spec roles/player/v1.md: in-place stream/start na aktivnim
            # streamu POKRACUJE v timeline - zadny reset/flush, jen
            # potvrdit format (nas engine je single-format, MA menit
            # nemusi/nemuze bez restartu)
            self._log("stream start in-place - timeline zustava")
            self._audio.stream_started(fmt, reset_anchor=False)
            return
        if self._pending_end_at is not None:
            view = self._metadata or {}
            # MA pri seeku/prepinani dela end+start behem stovek ms -
            # zachovat dummy stav (media info, pozice, lyrics)
            self._pending_end_at = None
            self._log("stream restart bez teardownu - dummy zustava")
            # dummy bezi v PAUZE (od naseho stream_end) - obnovit + zarovnat
            self._mirror.set_extend_enabled(True)
            if self._director._active:
                self._internal = True
                self._ignore_seek_until = time.monotonic() + 1.0
                try:
                    if xbmc.getCondVisibility("Player.Paused"):
                        xbmc.Player().pause()
                        self._log("dummy resumed (stream restart)")
                except Exception:
                    pass
                self._internal = False
                try:
                    self._director.sync_position(
                        self._clamp_seek_ms(view.get("position_ms", 0) or 0))
                except Exception:
                    pass
        else:
            # CERSTVY stream: metadata z PREDCHOZI session jsou zastarala -
            # kotvit by kanonicky na stare pozici (4. 11. 15:38: kotva
            # 340 s, MA zacal od 28.5 s -> dummy cetl ticho, vizu zamrzla).
            # Zacit provisional, kanonickou kotvu udelaji cerstva metadata.
            self._metadata = None
            view = {}
            self._run_hook(self._stream_start_cmd, "stream_start")
            # cerstvy stream - idle-produkce mirroru zapla (po predchozi
            # pauze/stopu byla vypnuta)
            self._mirror.set_extend_enabled(True)
        # reset anchor NE tady: boundary dela b'N' marker z reader vlakna
        # V PORADI feedu (bridge tick zpozdil 'O' o 4 s -> sekvence zahodila
        # zacatek noveho streamu -> 29 s vynechano, 4. 11. 17:52)
        self._audio.stream_started(fmt, reset_anchor=False)
        # audio engine (audio_proc) bezi od startu procesu - 'O' prikaz
        # vyvolal open s EBUSY retry, dokud Kodi AE neprepne na dummy
        # timeline kotva mirroru MUSI byt PRED begin() (begin dela play() ->
        # Kodi hned otevre mirror stream; kotva az po begin() by gen++ zabila
        # cerstve spojeni - curl "Transferred a partial file" + reconnect).
        # view={} = provisional kotva (byte 44 = pozice joinu); kanonickou
        # (byte 44 = pozice 0 - coze Kodi seekTime predpoklada!) udelaji
        # metadata po prichodu (_do_metadata re-anchor). _last_anchor_at
        # nastavujeme JEN pri kanonicke - provisional nesmi blokovat jeji
        # opravu osmivterinovym guardem!
        pos_ms = (view.get("position_ms", 0) or 0)
        try:
            self._mirror.set_timeline_base(pos_ms if view else None)
            if view:
                self._last_anchor_at = time.monotonic()
                self._anchor_wall = self._last_anchor_at
                self._anchor_pos_ms = int(pos_ms)
            else:
                # provisional kotva: zadna pozice - staleness musi mit
                # moznost ji opravit (metadata prijdou az za chvili)
                self._anchor_pos_ms = None
            self._anchor_canonical = bool(view)
        except Exception as exc:
            self._log("timeline base failed: %s" % exc)
        # okno musi pokryt i cekani begin() na AE prepnut (az 5 s) - dummy
        # play() pak spusti OnPlay notifikaci naseho vlastniho mirror streamu
        self._ignore_play_until = time.monotonic() + 15.0
        self._own_play_at = time.monotonic()
        ok = self._director.begin(view.get("title", ""), view.get("artist", ""),
                                  view.get("album", ""),
                                  view.get("duration_ms", 0))
        if not ok:
            self._log("handover selhal - stream bez vizualizace")

    def _do_stream_end(self):
        """MA konec streamu: dummy PAUZUJEME okamzite - vizualizer se zmrazi
        spolu se ztichnutim audia (drive bezel ~2 s "do dokola" a prip.
        visel mrtvy, kdyz MA restartoval stream pred odkladem). Plny teardown
        (stop player + restore device) az po odklade - MA dela end+start
        cykly pri seeku/prepinani tracku.

        POZOR: idle-produkce mirroru (extend) se zde NESMI vypnout - po
        odmlce Kodi curl uvizi ve FillBuffer timeout retry smycce a
        Player.stop() v teardownu blokoval ~60 s (mereno 4. 11. 2026),
        takze restore device i zavreni vizualizeru priial minutu."""
        if not self._director._active:
            return
        try:
            if xbmc.Player().isPlaying() \
                    and not xbmc.getCondVisibility("Player.Paused"):
                self._internal = True
                self._ignore_play_until = time.monotonic() + 1.0
                xbmc.Player().pause()
                self._internal = False
                self._log("dummy pauza (konec streamu, teardown za %.1f s)"
                          % self.STREAM_END_DELAY_S)
        except Exception:
            pass
        # vizu zavrit HNED (ne az po teardownu): frozen fullscreen okno
        # nad pauznutym prehravacem BLOKOVALO Player.stop() v teardownu
        # na 64 s (4. 11. 14:14->14:15) - mezitim MA odpojila WS (bez
        # time pingu) a play uz neresumlo
        self._close_visualisation()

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
            # reference: zmena delay BEZ skoku v playbacku (delta + timeline
            # shift; okamzita zmena mapovani dela z fronty pozdni chunky)
            self._client.adjust_output_delay(
                int(payload.get("output_delay_ms", 0)))

    def _teardown(self):
        """Uklid po skonceni streamu: NEJDRIV zavrit nasi ALSA device, pak
        restore guisetting (obracene by Kodi AE narazilo na EBUSY a zustalo
        rozbite do restartu - UI/LPCM mlci, passthrough funguje)."""
        self._audio.stream_ended()
        self._audio.close_sync()
        self._director.end()
        # player je stopnuty - mirror nesmi produkovat ticho navzdy
        # (4. 11. 16:04: live rostl 6 -> 11 MB i po skonceni, extend
        # se nepovedlo vypnout v pending_end okne)
        self._mirror.set_extend_enabled(False)
        # metadata staré session zahodit - jinak by cerstvy stream
        # kanonicky kotvil na stare pozici (4. 11. 15:38 doménová chyba)
        self._metadata = None
        # pozadost o znovu-prijeti do skupiny (MA rusi roli bez goodbye a
        # pri dalsi skladbe nas jinak znovu neprida)
        try:
            self._client.refresh_state()
        except Exception:
            pass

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
        # Stavovy guard (nezavisly na casovych oknech): Kodi si jeste
        # hraje NASE dummy media a nedavno jsme sami delali play() =
        # zpozdeny event naseho vlastniho restartu. Casova okna nestaci -
        # OnPlay od Kodi main threadu muze prijit klidne 22 s pozdeji,
        # kdyz byl blokovany (bug 4. 11. 2026: preempt -> pauza MA skupiny
        # -> MA eviktnula roli -> prehravani v MA se zastavilo).
        # Druha varianta: gen++ (re-anchor) zavre spojeni -> "Stream
        # Finished" -> repeat-cycle restart -> OnPlay naseho dummy, ale
        # is_playing_dummy uz je False (play teprve startuje) - posuzime
        # dle isPlayingVideo: replay dummy je audio, film uzivatele ne.
        since_own_play = time.monotonic() - self._own_play_at
        playing_video = False
        try:
            playing_video = bool(xbmc.Player().isPlayingVideo())
        except Exception:
            pass
        if (self._director.is_playing_dummy() and since_own_play < 60.0) \
                or (since_own_play < 30.0 and not playing_video):
            self._log("OnPlay naseho dummy (zpozdeny event po vlastnim "
                      "play) - preempt ignorovan")
            return
        self._log("Kodi spustil realni media (%s) - pauza MA skupiny, "
                  "uvolnuji audio, client unavailable" % reason)
        self._pending_kodi_stop_at = None  # realne media, zadny dummy restart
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
        # dummy item (re)start - zrusit pripadne odlozene stop reakce
        # (repeat-cycle po Stream Finished) - NEjde o stop uzivatele
        self._pending_kodi_stop_at = None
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
            # POZOR: konec dummy itemu (Stream Finished pri seek/reconnect
            # + repeat-cycle restart) taky projde tudy. Okamzita reakce
            # (pauza MA skupiny + unavailable) zpusobila, ze MA odebral
            # nasi player roli, ackoliv grupa hrala dal (bug 4. 11. 2026).
            # Odlozit a v ticku overit, jestli se playback skutecne
            # neobnovil (restart prijde do ~1 s).
            self._pending_kodi_stop_at = time.monotonic() + 1.2
            self._log("dummy stop - cekam 1.2 s na pripadny restart")

    # --- poller ---------------------------------------------------------------------

    def _health_log(self) -> None:
        """Jedno INFO radku za minutu behem prehravani - krivka degradace
        (drift dummy vs MA, stall chunku) VIDITELNA pred ucpanim (dobry
        stav "hned po startu" nikdy neznamena stabilni; 4. 11. cely den)."""
        if not self._client.state.stream_active \
                or not self._metadata or not self._metadata.get("playing"):
            return
        now = time.monotonic()
        if now - self._last_health_log < self.HEALTH_LOG_S:
            return
        self._last_health_log = now
        drift = None
        try:
            if self._director.is_playing_dummy() and xbmc.Player().isPlaying():
                drift = xbmc.Player().getTime() \
                    - (self._client.metadata_view().get("position_ms", 0)
                       or 0) / 1000.0
        except Exception:
            pass
        idle = now - (self._client.last_chunk_at or now)
        self._log("health: drift %s s, chunk idle %.1f s" % (
            "%.1f" % drift if drift is not None else "?", idle))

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
        # behem stallu chunku nepridavat Kodi praci: poll seek = curl
        # reconnect storm + ffmpegdirect re-buffer; zaneprázdnené Kodi
        # GILem hladoví client thread (reconnect 14:53:17 zpozden na
        # 14:53:43 = 26 s). Vizu je best-effort, audio nesmi trpet.
        if self._client.state.stream_active and self._client.last_chunk_at \
                and time.monotonic() - self._client.last_chunk_at > 5:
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
            # (target clamped pod hranu dat mirroru - viz _clamp_seek_ms)
            song_pos = (self._clamp_seek_ms(view.get("position_ms", 0))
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

    def _set_anchor(self, pos_ms: int) -> None:
        """Kanonicka kotva mirror timeline (byte 44 = pozice skladby
        pos_ms). Zaznamenava pozici + wall-clock pro detekci staleness
        (seek/restart uvnitr skladby - viz _anchor_pos_ms)."""
        self._mirror.set_timeline_base(pos_ms)
        now = time.monotonic()
        self._last_anchor_at = now
        self._anchor_wall = now
        self._anchor_pos_ms = int(pos_ms or 0)
        self._anchor_canonical = True

    def _mirror_edge_song_ms(self):
        """Pozice skladby [ms] na hrane dat mirroru (GET /edge - ring
        v mirror_proc; drive velikost tmpfs souboru, ted HTTP ring)."""
        try:
            import urllib.request
            with urllib.request.urlopen(
                    "http://127.0.0.1:8377/edge", timeout=1.0) as r:
                val = int(r.read().strip())
        except Exception:
            return None
        # 0 = prázdný ring (právě po gen++/kotvě, první chunk ještě
        # nepřišel) - clamp na "limit < 0" by shodil target na 0 a dummy
        # by se seeknul na ZACATEK misto aktualni pozice (lyrics mimo
        # sync po mid-song joinu, 4. 11. 15:32+15:38)
        return val if val > 0 else None

    def _clamp_seek_ms(self, position_ms: int) -> int:
        """Seek target NESMI skoncit pred hranou dat - edge i Kodi bezi
        oba 1x, takze by hranu nikdy nedohonil a vizu by cistila ticho
        (4. 11. 13:35: seek 152.1 s vs edge 150.7 s = nahoda podle
        aktualniho leadu MA). Target <= edge - lyrics_offset - 0.5 s,
        ALE NIKDY pod skutecnou MA pozici: kdyz je edge melky (MA flood
        ~0.5 s pri zatizenem transcodu, 4. 11. 18:28), clamp na edge
        prilepil dummy 1-2 s ZA MA -> lyrics pozde. Lepsi hladovet u
        MA pozice (1x = stabilni) nez lyrics zpozdeni."""
        edge = self._mirror_edge_song_ms()
        if edge is None:
            return position_ms
        off = self._director.lyrics_offset_ms
        limit = edge - off - 500
        floor = position_ms - off  # skutecna MA pozice targetu
        limit = max(limit, floor)
        clamped = max(0, min(position_ms, limit))
        if clamped != position_ms:
            # viditelnost doménové chyby (clamp 253.8 s -> 28.5 s =
            # dummy v jiné domene než MA, 4. 11. 15:38)
            self._log("clamp seek %.1f -> %.1f s (edge %.1f s)"
                      % (position_ms / 1000.0, clamped / 1000.0, edge / 1000.0))
        return clamped

    def _kodi_playing_anything(self) -> bool:
        try:
            return bool(xbmc.Player().isPlaying())
        except Exception:
            return False

    def _close_visualisation(self) -> None:
        """Zavre fullscreen vizualizer (MA pauza - frozen frame nema na
        monitoru co delat). Back/ActivateWindow home - 12006 nema vlastni
        close builtin. OVERIT uspech: 4. 11. 16:04 okno zustalo viset
        (pauznuty player odolaval ActivateWindow(home))."""
        cond = "Window.IsVisible(%d)" % WINDOW_VISUALISATION
        for _ in range(3):
            try:
                if not xbmc.getCondVisibility(cond):
                    return
                xbmc.executebuiltin("ActivateWindow(home)")
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    if not xbmc.getCondVisibility(cond):
                        self._log("vizualizace zavrena (MA pauza)")
                        return
                    time.sleep(0.1)
            except Exception:
                pass
            xbmc.executebuiltin("Dialog.Close(all,true)")
            time.sleep(0.3)
        self._log("vizualizaci se nepodarilo zavrit (12006 viditelne)")

    def _jsonrpc(self, method: str, params: dict):
        query = json.dumps({"jsonrpc": "2.0", "method": method,
                            "params": params, "id": 1})
        try:
            resp = json.loads(xbmc.executeJSONRPC(query))
            return resp.get("result")
        except Exception as exc:
            self._log("jsonrpc %s failed: %s" % (method, exc))
            return None
