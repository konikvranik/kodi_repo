# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sendspin klient - spojovaci smycka, cteci vlakno, casove bursty (client/time
# dle spec: davky >= 8 zprav odpoved-zprava, max 10 s mezi davkami), streamy
# a fronta audio chunku. Je zamerne bez Kodi API - Kodi vrstva (dummy, bridge)
# se zapojuje pres callbacky, takze se da testovat mimo Kodi.

from __future__ import annotations

import json
import threading
import time
from collections import deque

from . import protocol
from .protocol import BIN_AUDIO_CHUNK, BIN_JSON
from .noise_channel import SENTINEL_PSK, Identity, NoiseChannel, NoiseError
from .time_filter import SendspinTimeFilter

TIME_BURST_SIZE = 8
TIME_BURST_INTERVAL_S = 7.0
TIME_BURST_TIMEOUT_S = 2.0
RECONNECT_MIN_S = 1.0
RECONNECT_MAX_S = 60.0
# Mirror edge vede playout o tolik (vizu stall protection: MA member
# stall 6-26 s - audio preziva diky 28 s lead bufferu, vizu vyzaduje
# stejne hluboky cache margin; Kodi Time jde i tak 1x -> lyrics nezmena).
# Zaroven post-seek resume: lead <= margin se uvolni OKAMZITE (vizu
# navazuje hned). Poll clamp target (MA pos + lyrics_offset 0.75 s)
# se pod edge = MA pos + margin vejde vzdy - viz bridge _clamp_seek_ms.
# Feed drzi chunk, dokud neni plan (mirror pacing).
MIRROR_LEAD_MARGIN_US = 30_000_000


def now_us() -> int:
    return time.monotonic_ns() // 1000


class ClientState:
    """Stav session sdileny mezi vlakny (chrany jednim zamkem)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active_roles: list[str] = []
        self.group = None            # dict z group/update
        self.metadata = None         # dict z server/state metadata
        self.metadata_pending = None
        self.controller = None       # dict z server/state controller
        self.stream_format = None    # dict ze stream/start player
        self.stream_active = False
        self.volume = 100
        self.muted = False
        self.available_sent = False
        self.time_results = 0


class SendspinClient:
    def __init__(self, server_url: str, identity_dir: str, name: str,
                 psk: bytes | None, *, output_delay_ms: int = 0,
                 volume_supported: bool = True, initial_volume: int = 100,
                 log=None):
        self._url = server_url
        self._name = name
        self._psks = [psk] if psk else []
        self._psks.append(SENTINEL_PSK)
        self._persist_volume_cb = None  # fn(volume, muted) - perzistence
        self._mirror_feed_cb = None     # fn(server_ts_us, data) - mirror timeline
        # audio engine bezi v SAMOSTATNEM PROCESU (audio_proc - GIL Kodi
        # nesmi moct audio): chunky + time mereni + shifty posilame UDP
        self._audio_feed_cb = None      # fn(server_ts_us, payload)
        self._audio_time_cb = None      # fn(measurement, max_error, t4)
        self._audio_shift_cb = None     # fn(delta_us)
        self._audio_delay_cb = None     # fn(delay_ms)
        self._audio_flush_cb = None     # fn(from_ts) - zahodit frontu
        self._audio_reset_cb = None     # fn() - stream/start boundary
        # mirror feed BEZI VE VLASTNIM VLAKNE (bounded fronta + pacing v
        # _mirror_feeder): reader nesmi nikdy cekat na mirror (lock/GIL) -
        # zpozdeni chunku by pozadlo MA TCP backpressure a stall celeho
        # membera. Fronta musi pojmout MA flood (~28-56 s; 25 ms chunky):
        # 4096 = ~102 s, drop-oldest az nad to.
        self._mirror_feed_q: deque = deque(maxlen=4096)
        self._available_override: bool | None = None  # external media preemption
        self._identity = Identity.load_or_create(identity_dir)
        self._output_delay_ms = output_delay_ms
        self._volume_supported = volume_supported
        self._log = log or (lambda msg: None)

        self._filter = SendspinTimeFilter()
        self.state = ClientState()
        self.state.volume = max(0, min(100, int(initial_volume)))
        self._queue: list[protocol.AudioChunk] = []
        self._queue_lock = threading.Lock()
        self._queue_bytes = 0
        self._send_lock = threading.Lock()
        # watchdog: cas posledniho prijateho chunku (stall detekce v bridge)
        self.last_chunk_at = 0.0
        # re-anchor playout mapovani (us) - referencni klient dela pri
        # upstream skoku clear()+re-anchor na prichozi stream; my posunujeme
        # mapped cas, aby chunky po skoku hraly od "tez" (skupina bezi dal)
        self._timeline_shift_us = 0


        self._channel: NoiseChannel | None = None
        self._ws = None
        self._stop = threading.Event()        # globalni ukonceni addonu
        self._session_dead = threading.Event()  # pad jedne session -> reconnect
        self._time_reply = threading.Event()
        self._on_ready = None          # callback po available:true
        self._on_disconnect = None
        # callbacky z Kodi vrstvy
        self.on_metadata = None        # fn(dict title/artist/duration_ms/...)
        self.on_group = None           # fn(dict playback_state/group_id/group_name)
        self.on_controller = None      # fn(dict supported_commands/volume/muted/...)
        self.on_stream_start = None    # fn(format dict)
        self.on_stream_end = None      # fn()
        self.on_player_command = None  # fn(command, value)

    # --- rizeni behu ------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._run_loop, name="sendspin-run",
                         daemon=True).start()
        threading.Thread(target=self._mirror_feeder, name="sendspin-mirror",
                         daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._session_dead.set()
        ch = self._channel
        if ch is not None:
            try:
                with self._send_lock:
                    ch.send_json("client/goodbye", {"reason": "shutdown"})
            except Exception:
                pass
            ch.close()

    # --- API pro Kodi vrstvu ----------------------------------------------

    def send_controller(self, command: str, **kwargs) -> None:
        ch = self._channel
        if ch is None:
            return
        msg = protocol.controller_command(command, **kwargs)
        try:
            with self._send_lock:
                ch.send_json(msg["type"], msg["payload"])
        except Exception as exc:  # spojeni spadne, run_loop se postara
            self._log("controller send failed: %s" % exc)

    def set_available(self, available: bool) -> None:
        """External media preemption: False = Kodi hraje lokalne (film),
        klient se nevzdava jen docasne; True = zase ochoten prijmout stream."""
        self._available_override = bool(available)
        self._send_state()

    def set_volume(self, volume: int, muted: bool) -> None:
        """Lokalni zmena volume (z MA) -> aplikuje, perzistuje, oznami serveru."""
        vol = max(0, min(100, int(volume)))
        with self.state.lock:
            self.state.volume = vol
            self.state.muted = bool(muted)
        if self._persist_volume_cb is not None:
            try:
                self._persist_volume_cb(vol, bool(muted))
            except Exception:
                pass
        self._send_state()

    def refresh_state(self) -> None:
        """Znovu odesle client/state (available:true) - pozadost o
        znovu-prijeti do skupiny po rorelu bez goodbye."""
        self._send_state()

    def force_reconnect(self) -> None:
        """Vynuceny clean reconnect (watchdog po neuspesnych nudgzich):
        zavre kanal, _run_loop pade normalne na teardown + reconnect."""
        self._session_dead.set()
        if self._channel is not None:
            try:
                self._channel.close()
            except Exception:
                pass

    def adjust_output_delay(self, delay_ms: int) -> None:
        """set_output_delay od serveru BEZ skoku v playbacku (reference:
        gradual; delta -> timeline shift, playout zachovan). Clamp 0-5000."""
        delay_ms = max(0, min(5000, int(delay_ms)))
        delta_us = int(round((delay_ms - self._output_delay_ms) * 1000))
        self._output_delay_ms = delay_ms
        self._timeline_shift_us += delta_us
        if self._audio_delay_cb is not None:
            self._audio_delay_cb(delay_ms)
        self._log("output delay: %d ms (delta %+d us -> timeline shift, "
                  "playout zachovan)" % (delay_ms, delta_us))
        self._send_state()



    def map_playout_local(self, server_ts_us: int) -> int:
        """Lokalni cas (monotonic µs), kdy ma zaznit prvni snimek chunku.

        Server timestamp je ve stejni domene jako time-sync (spec) - prime
        mapovani Kalmanovym filtrem; odcita se output_delay (spec) a pricita
        timeline shift (re-anchor po upstream skoku / output-delay zmena).
        """
        return int(round(self._filter.compute_client_time(
            server_ts_us - self._output_delay_ms * 1000))) \
            + self._timeline_shift_us

    # --- spojovaci smycka --------------------------------------------------

    def _run_loop(self) -> None:
        backoff = RECONNECT_MIN_S
        while not self._stop.is_set():
            try:
                self._session()
                backoff = RECONNECT_MIN_S
            except (NoiseError, OSError, ValueError) as exc:
                self._log("spojeni padlo: %s" % exc)
            self._teardown()
            if self._stop.wait(backoff):
                return
            backoff = min(backoff * 2, RECONNECT_MAX_S)

    def _teardown(self) -> None:
        with self.state.lock:
            self.state.available_sent = False
            self.state.stream_active = False
            self.state.stream_format = None
            self.state.active_roles = []
            self.state.group = None
            self.state.metadata = None
            self.state.metadata_pending = None
            self.state.controller = None
        with self._queue_lock:
            self._queue.clear()
            self._queue_bytes = 0
        self._filter.reset()
        if self._channel is not None:
            self._channel.close()
            self._channel = None
        if self._on_disconnect is not None:
            self._on_disconnect()

    def _session(self) -> None:
        import websocket  # vendored lib/websocket

        self._session_dead.clear()
        self._log("pripojuji na %s" % self._url)
        # 30 s recv timeout - pri ztemneni spojeni nas probudi timekeeper
        # (2 s timeout na odpoved), reader timeouty jen odhazi
        ws = websocket.create_connection(self._url, timeout=30)
        self._ws = ws
        channel = NoiseChannel.handshake(ws, self._identity, self._psks)
        self._channel = channel
        self._log("noise handshake OK (client_id=%s)" % self._identity.client_id)

        hello = protocol.client_hello(self._name,
                                      output_delay_ms=self._output_delay_ms,
                                      volume_supported=self._volume_supported)
        with self._send_lock:
            channel.send_json(hello["type"], hello["payload"])

        reader = threading.Thread(target=self._reader, args=(channel,),
                                  name="sendspin-read", daemon=True)
        reader.start()
        self._timekeeper(channel)
        reader.join(timeout=5)

    # --- casova synchronizace ----------------------------------------------

    def _timekeeper(self, channel: NoiseChannel) -> None:
        """Davky client/time; ukoncene stopem, padem session nebo chybe."""
        while not self._stop.is_set() and not self._session_dead.is_set():
            for _ in range(TIME_BURST_SIZE):
                if self._stop.is_set() or self._session_dead.is_set():
                    return
                self._time_reply.clear()
                t1 = now_us()
                try:
                    with self._send_lock:
                        msg = protocol.client_time(t1)
                        channel.send_json(msg["type"], msg["payload"])
                except Exception as exc:
                    self._log("time send failed: %s" % exc)
                    self._session_dead.set()
                    return
                if not self._time_reply.wait(TIME_BURST_TIMEOUT_S):
                    self._log("time reply timeout")
                    self._session_dead.set()
                    return
                time.sleep(0.02)
            self._stop.wait(TIME_BURST_INTERVAL_S)

    # --- cteci smycka --------------------------------------------------------

    def _reader(self, channel: NoiseChannel) -> None:
        try:
            while not self._stop.is_set() and not self._session_dead.is_set():
                mtype, body = channel.recv()
                if mtype == BIN_JSON:
                    self._on_json(json.loads(body.decode("utf-8")))
                elif mtype == BIN_AUDIO_CHUNK:
                    self._on_audio(body)
                elif protocol.BIN_VISUALIZER_BASE <= mtype <= 23:
                    pass  # nerolujeme visualizer roli; ticho
                # ostatni ID (artwork 8-11 ...) ignorujeme
        except Exception as exc:
            if not self._stop.is_set():
                import traceback  # noqa: PLC0415
                self._log("reader konec: %s\n%s"
                          % (exc, traceback.format_exc()))
            self._session_dead.set()

    def _on_json(self, msg: dict) -> None:
        mtype = msg.get("type", "")
        payload = msg.get("payload", {}) or {}
        st = self.state

        if mtype == "server/time":
            t4 = now_us()
            t1 = payload["client_transmitted"]
            t2 = payload["server_received"]
            t3 = payload["server_transmitted"]
            measurement = ((t2 - t1) + (t3 - t4)) // 2
            max_error = ((t4 - t1) - (t3 - t2)) // 2
            if self._filter.count < 2:
                self._log("time mereni: T1=%d T2=%d T3=%d T4=%d "
                          "(max_error=%d)" % (t1, t2, t3, t4, max_error))
            self._filter.update(measurement, max_error, t4)
            if self._audio_time_cb is not None:
                # audio proces ma VLASTNI kopii filtru (mapovani playout)
                try:
                    self._audio_time_cb(measurement, max_error, t4)
                except Exception:
                    pass
            with st.lock:
                st.time_results += 1
            self._maybe_become_available()
            self._time_reply.set()
            return

        if mtype == "server/activate":
            roles = payload.get("active_roles", [])
            with st.lock:
                player_removed = st.stream_active and "player@v1" not in roles
                st.active_roles = roles
                if player_removed:
                    st.stream_active = False
            self._log("active roles: %s" % roles)
            if player_removed:
                # MA spec-violace: rusi roli bez stream/end (pozorovano
                # 3. 11. 2026) - implicitni konec streamu
                self._log("player role odstranen - implicitni stream end")
                with self._queue_lock:
                    self._queue.clear()
                    self._queue_bytes = 0
                if self.on_stream_end is not None:
                    self.on_stream_end()
            self._send_state()
            return

        if mtype == "server/hello":
            self._log("server: %s" % payload.get("name", "?"))
            return

        if mtype == "group/update":
            with st.lock:
                st.group = payload
            if self.on_group is not None:
                self.on_group(payload)
            return

        if mtype == "server/state":
            if "metadata" in payload:
                self._on_metadata_state(payload["metadata"])
            if "controller" in payload:
                with st.lock:
                    st.controller = payload["controller"]
                if self.on_controller is not None:
                    self.on_controller(payload["controller"])
            return

        if mtype == "server/command":
            player = payload.get("player")
            if player:
                self._log("server command: %s" % json.dumps(player)[:160])
                if self.on_player_command is not None:
                    self.on_player_command(player.get("command"), player)
            return

        if mtype == "stream/start":
            fmt = payload.get("player")
            if fmt:
                with st.lock:
                    # in-place start (format update bez end/clear) POKRAČUJE
                    # v timeline - spec roles/player/v1.md; reset anchoru jen
                    # u cerstveho/restart streamu
                    in_place = st.stream_active
                    st.stream_format = fmt
                    st.stream_active = True
                self._log("stream start%s"
                          % (" (in-place)" if in_place else ""))
                if not in_place and self._audio_reset_cb is not None:
                    # boundary marker Z READER VLAKNA - musi jit V PORADI
                    # feedu (bridge tick by zpozil reset o sekundy a sekvence
                    # by zahodila zacatek noveho streamu -> 29 s vynechano,
                    # 4. 11. 17:52)
                    try:
                        self._audio_reset_cb()
                    except Exception:
                        pass
                if self.on_stream_start is not None:
                    self.on_stream_start(fmt, in_place)
            return

        if mtype == "stream/clear":
            from_ts = payload.get("from_timestamp")
            self._log("stream clear%s (seek/re-sync serveru)"
                      % (" from=%s" % from_ts if from_ts else ""))
            with self._queue_lock:
                if from_ts:
                    # spec: discard JEN chunky s ts >= from_timestamp,
                    # drivejsi buffered chunky DOHRAJT bez preruseni
                    self._queue = [c for c in self._queue
                                   if c.server_ts_us < from_ts]
                else:
                    self._queue = []
                self._queue_bytes = sum(13 + len(c.payload)
                                        for c in self._queue)
            # MA zásobuje player desítky sekund dopředu (mereno 28 s /
            # 1107 chunku) - bez flushu by seek dorazil az po odahrani
            # celého starého backlogu ("pořád hraje původní", 4. 11.)
            if self._audio_flush_cb is not None:
                try:
                    self._audio_flush_cb(from_ts)
                except Exception:
                    pass
            # stream zustava aktivni (seek/skok na dalsi track)
            return

        if mtype == "stream/end":
            self._log("stream end")
            with self._queue_lock:
                self._queue.clear()
                self._queue_bytes = 0
            with st.lock:
                st.stream_active = False
            if self.on_stream_end is not None:
                self.on_stream_end()
            return

        if mtype == "server/unpair":
            with self._send_lock:
                self._channel.send_json("client/goodbye", {"reason": "unpaired"})
            raise NoiseError("server odparoval spojeni")

    def _on_metadata_state(self, metadata: dict) -> None:
        """metadata state + scheduled update (timestamp v budoucnosti)."""
        st = self.state
        with st.lock:
            ts = metadata.get("timestamp", 0)
            local_ts = round(self._map_server_to_local(ts)) if ts else 0
            if local_ts > now_us():
                st.metadata_pending = metadata
                return
            st.metadata = metadata
        if self.on_metadata is not None:
            self.on_metadata(self.metadata_view())

    def metadata_view(self) -> dict:
        """Aktualni metadata vcetne extrapolovane pozice v ms."""
        st = self.state
        with st.lock:
            md = st.metadata
            if md is None:
                return None
            now_local = now_us()
            ts = md.get("timestamp", 0)
            offset_local = round(self._map_server_to_local(ts)) if ts else now_local
            progress = md.get("progress") or {}
            pos_ms = progress.get("track_progress", 0)
            dur_ms = progress.get("track_duration", 0)
            speed = progress.get("playback_speed", 1000) / 1000.0
            delta_us = now_local - offset_local
            pos_ms += delta_us * speed / 1000.0
            if dur_ms:
                pos_ms = max(0.0, min(pos_ms, float(dur_ms)))
            return {
                "title": md.get("title") or "",
                "artist": md.get("artist") or "",
                "album": md.get("album") or "",
                "album_artist": md.get("album_artist") or "",
                "year": md.get("year"),
                "duration_ms": dur_ms,
                "position_ms": int(pos_ms),
                "playing": progress.get("playback_speed", 0) != 0,
            }

    def tick_metadata(self) -> None:
        """Aplikuje pending scheduled metadata, kdyz prijde jejich cas."""
        st = self.state
        with st.lock:
            pending = st.metadata_pending
            if pending is None:
                return
            ts = pending.get("timestamp", 0)
            if ts and self._map_server_to_local(ts) <= now_us():
                st.metadata = pending
                st.metadata_pending = None
                apply = True
            else:
                apply = False
        if apply and self.on_metadata is not None:
            self.on_metadata(self.metadata_view())

    def _map_server_to_local(self, server_us: int) -> float:
        return self._filter.compute_client_time(server_us)

    # --- audio fronta ---------------------------------------------------------

    def _on_audio(self, body: bytes) -> None:
        chunk = protocol.parse_audio_chunk(body)
        if chunk is None:
            raise NoiseError("zkraceny audio chunk")
        self.last_chunk_at = time.monotonic()
        # audio feed: NEBLOKUJICI UDP do audio procesu (engine mimo GIL
        # Kodi); mirror feed do fronty (vlastni vlakno, drop-oldest).
        # Legacy lokalni queue JEN kdyz proces neni (fallback) - jinak
        # nikdo nekonzumuje => "buffer plny" spam + zbytecna prace (GIL)
        if self.state.stream_active:
            if self._audio_feed_cb is not None:
                try:
                    self._audio_feed_cb(chunk.server_ts_us, chunk.payload)
                except Exception:
                    pass
            else:
                with self._queue_lock:
                    self._queue.append(chunk)
                    self._queue_bytes += 13 + len(chunk.payload)
            self._mirror_feed_q.append((chunk.server_ts_us, chunk.payload))
            return

        capacity = protocol.DEFAULT_BUFFER_CAPACITY
        with self._queue_lock:
            self._queue.append(chunk)
            self._queue_bytes += 13 + len(chunk.payload)
            while self._queue_bytes > capacity and len(self._queue) > 1:
                old = self._queue.pop(0)
                self._queue_bytes -= 13 + len(old.payload)
                self._log("buffer plny, zahazuji stary chunk")

    def _mirror_feeder(self) -> None:
        """Konzuje mirror frontu ve vlastnim vlakne - z pomaleho/zaseknuteho
        mirroru trpi jen vizualizer (drop-oldest), nikdy reader ani audio.

        PACING: chunk do ringu az MIRROR_LEAD_MARGIN_US pred jeho playoutem
        (map_playout_local) - MA zaplavuje ~28 s dopredu a bez pacingu by
        dummy hral flooded obsah OKAMZITE, zatimco audio ceka lead -> lyrics
        o desitky sekund dopredu + poll seek churn (vizu vypadavala, 4. 11.).
        Edge mirroru tak vede playout o margin (Kodi cache headroom + poll
        clamp)."""
        hold = None  # (ts, data) cekajici na svuj plan
        while not self._stop.is_set():
            if hold is None:
                try:
                    hold = self._mirror_feed_q.popleft()
                except IndexError:
                    time.sleep(0.02)
                    continue
            due = self.map_playout_local(hold[0]) - MIRROR_LEAD_MARGIN_US
            wait_us = due - time.monotonic_ns() // 1000
            if wait_us > 0:
                time.sleep(min(wait_us, 50_000) / 1_000_000)
                continue  # drz chunk, dokud neni cas ho do ringu pustit
            cb = self._mirror_feed_cb
            if cb is not None:
                try:
                    cb(hold[0], hold[1])
                except Exception:
                    pass
            hold = None

    # --- dostupnost ----------------------------------------------------------

    def _maybe_become_available(self) -> None:
        if not self._filter.is_synchronized:
            return
        with self.state.lock:
            if self.state.available_sent:
                return
            self.state.available_sent = True
        self._send_state()
        self._log("cas synchronizovany (sigma=%d us, offset=%d us, count=%d)"
                  % (self._filter.error, self._filter.offset, self._filter.count))
        if self._on_ready is not None:
            self._on_ready()

    def _send_state(self) -> None:
        ch = self._channel
        if ch is None:
            return
        # player smi reportovat available:true az po konvergi casoveho filtru
        # (spec) - available_sent se postavi az v _maybe_become_available
        with self.state.lock:
            available = self.state.available_sent
            volume = self.state.volume
            muted = self.state.muted
        if self._available_override is not None:
            available = self._available_override
        msg = protocol.client_state(
            available=bool(available),
            volume=volume if self._volume_supported else None,
            muted=muted,
            output_delay_ms=self._output_delay_ms,
            volume_supported=self._volume_supported)
        try:
            with self._send_lock:
                ch.send_json(msg["type"], msg["payload"])
        except Exception as exc:
            self._log("state send failed: %s" % exc)
