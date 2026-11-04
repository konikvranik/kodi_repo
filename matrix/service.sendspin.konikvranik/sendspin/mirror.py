# SPDX-License-Identifier: GPL-3.0-or-later
#
# PCM mirror - HTTP WAV stream pro Kodi dummy playback.
#
# Vizualizer/lyrics v Kodi reaguiji jen na audio, ktere prehrava Kodi AE.
# Nase sync audio jde mimo Kodi, takze dummy musi hrat "tentoz zvuk":
# chunky se zrcadli do kruhoveho bufferu INDEXOVANEHO server timestampem
# (timeline skladby!) hned pri PRIJMU (client._on_audio) - produkcnou hranu
# drzi ~min_buffer pred playoutem, takze Kodi muze bufferovat s rezervou.
#
# Timeline: chunk se server timestampem T [us server clock] mapuje na
# absolutni bajtovy offset mirror streamu:
#   byte = WAV_HEADER_SIZE + (T - base_ts_us) * BYTES_PER_SEC / 1e6
# kde base_ts nastavuje bridge podle pozice skladby pri joinu -> dummy
# pozice (MusicPlayer.Time) == pozice skladby -> CU LRC Lyrics timing
# odpovida skladbe. Range seek (Kodi seekTime) = presny skok v timeline.
# Mezery v timeline (underrun/pauza) se doplni tichem.
#
# HTTP smlouva s Kodi curl (z logu kiosku 4. 11. 2026):
#  - ZADNY request NESMI cekat na zadna data. Kodi main thread (PlayFile,
#    seekTime) na nas ceka SYNCHRONNE a python binding drzi GIL -> cekani
#    = zamrzly addon (2x mereno 21 s: 10:46 i 11:48 - seek na live edge,
#    rozbito az curl timeoutem 20 s):
#     * Stat probe (seek-to-end, start ~4.3 GB) = okamzity 206 + kratke
#       ticho (cekani = curl "Timeout was reached(28)" po 20 s),
#     * prazdny ring / za produkcnou hranou = OKAMZITE 1x-paced ticho
#       (Kodi Time bezi, zadne zacykleni; vizualizeru desync nevadi).
#  - reconnect po odpojeni prijde s Range: bytes=S- -> MUSI prijit 206 s
#    Content-Range (jinak curl error 33 "range not delivered" -> PAPlayer
#    "Stream Finished" -> vizualizer zmizi).
#  - live join BEZ Range = 200 + WAV header + start na produkcnou hranu
#    (header MUSI vzdy prijit - bez nej ffmpeg "error probing input format").
#
# Rate: BYTES_PER_SEC = 48000*2*2 = 192000 B/s; produkcni tempo 1x urcuje
# realtime pacing (klient se nemuze dostat vic nez o maly margin pred
# produkcnou hranu).

from __future__ import annotations

import bisect
import struct
import threading
import time as time_

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2
BYTES_PER_SEC = SAMPLE_RATE * BYTES_PER_FRAME
WAV_HEADER_SIZE = 44
DEFAULT_RING_BYTES = 128_000_000  # ~11 min PCM (seek/poll korekce dozadu)
# Deklarovana delka streamu (~6.2 h PCM). BEZ Content-Length Kodi stream
# vede jako NESEEKOVATELNY - seekTime je mlcky no-op (dummy pozice se
# nedokaze zarovnat na skladbu -> CU LRC Lyrics trvale mimo sync, mereno
# 4. 11. 2026: konstantni drift -8.9 s). Deklarovana delka musi odpovidat
# RIFF/data velikostem v hlavicce.
CONTENT_LENGTH_HINT = 0xFFFFFFF0
SILENCE_SLICE_US = 500_000       # max ticha na jeden _segment_at vystup
EXTEND_MAX_US = 1_000_000        # extend jen kratkodobe - starsi deficit resi gap-fill
# Stat seek-to-end probe miri na posledni bajt Content-Length hintu
# (~4.3 GB) - realny seek nikdy presahuje ~3 h PCM, takze hranice 2 GB
# jednoznacne oddeli probe od legitimniho pozdniho seeku
PROBE_THRESHOLD_BYTES = 2_000_000_000


def _wav_header() -> bytes:
    """Kanonicky 44B PCM WAV header (velikosti ponechane otevrene)."""
    byte_rate = BYTES_PER_SEC
    block_align = CHANNELS * 2
    return b"".join((
        b"RIFF", struct.pack("<I", 0xFFFFFFF0), b"WAVE",
        b"fmt ", struct.pack("<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE,
                             byte_rate, block_align, 16),
        b"data", struct.pack("<I", 0xFFFFFFF0),
    ))


def _us_to_bytes(base_ts: int, ts_us: int) -> int:
    """Server timeline us -> absolutni bajtovy offset (veth. 44B headeru)."""
    return WAV_HEADER_SIZE + int((ts_us - base_ts) * BYTES_PER_SEC / 1_000_000)


def _seg_end_us(ts: int, data: bytes) -> int:
    """Konec segmentu v timeline us (frames * 1e6 / SAMPLE_RATE)."""
    return ts + len(data) // BYTES_PER_FRAME * 1_000_000 // SAMPLE_RATE


def _silence(gap_us: int) -> bytes:
    n = min(gap_us, SILENCE_SLICE_US) * BYTES_PER_SEC // 1_000_000
    n -= n % BYTES_PER_FRAME
    return b"\x00" * max(BYTES_PER_FRAME, n)


class PCMMirror:
    """Timeline-indexovany kruhovy PCM buffer + HTTP WAV stream."""

    def __init__(self, port: int = 8377, log=None,
                 ring_bytes: int = DEFAULT_RING_BYTES):
        self._port = port
        self._log = log or (lambda msg: None)
        self._ring_cap = ring_bytes
        self._lock = threading.Condition()
        # segmenty (ts_us, data) vzestupne; mezi nimi muze byt ticha mezera
        self._segments: list[tuple[int, bytes]] = []
        self._seg_starts: list[int] = []   # paralelni index ts (bisect O(log n))
        self._base_ts: int | None = None   # server ts <-> song 0 kotva
        self._pending_base_pos_ms: int | None = None
        self._running = False
        self._server = None
        self._thread = None
        # idle produkce (extend_silence): drzi produkcnou hranu v realnem
        # case, kdyz MA zpravy zrovna neteou; bridge ji vypne pri pauze dummy
        self._extend_enabled = True
        self._edge_wall: float | None = None
        # inkrement pri re-anchoru - handlery starych spojeni ukonci session
        self._stream_gen = 0

    # --- timeline kotva (vola bridge pri joinu) -------------------------------

    def set_timeline_base(self, song_pos_ms: int | None) -> None:
        """Naplanovaná kotva: PRVNÍ chunk po tomto volání se ukotví tak,
        aby jeho server timestamp odpovídal pozici skladby song_pos_ms.

        song_pos_ms=None = PROVISIONAL kotva (byte 44 = pozice prvního
        chunku, tj. pozice joinu) - bez metadat nezname skutecnou pozici.
        POZOR: Kodi seekTime(X) predpoklada byte 44 = pozice 0 - dokud
        neprijde metadata s pozici, seeky miri vedle (provisional domena).
        Kanonicka kotva (pos=metadata pozice) to po prichodu metadat
        opravi (re-anchor + gen++ zavre stara spojeni, reconnect se dosadi).

        Resetuje timeline (stary stream je mrtvy) a inkrementuje generaci -
        HTTP handlery starych spojeni ukonci, Kodi se pripoji znovu."""
        with self._lock:
            self._pending_base_pos_ms = song_pos_ms
            self._base_ts = None
            self._segments.clear()
            self._seg_starts.clear()
            self._edge_wall = None
            self._stream_gen += 1
            self._lock.notify_all()

    def set_extend_enabled(self, enabled: bool) -> None:
        """Idle produkce ticha jen dokud MA 'hraje' - po pauze dummy hrana
        zamrzne, resume ji feed gap-fillem dosahne (real audio se neztraci)."""
        with self._lock:
            self._extend_enabled = bool(enabled)

    # --- produkce (vola client pri prijeti chunku / engine pri idle) -----------

    def _append_locked(self, ts: int, data: bytes) -> None:
        """Prida segment + paralelni bisect index (VOLAT JEN POD LOCKEM)."""
        self._segments.append((ts, data))
        self._seg_starts.append(ts)

    def feed_timeline(self, server_ts_us: int, data: bytes) -> None:
        """Zrcadlí chunk s jeho server timestampem do timeline kruhu."""
        if not data or not self._running:
            return
        now = time_.monotonic()
        with self._lock:
            if self._base_ts is None:
                pos = self._pending_base_pos_ms or 0
                self._base_ts = server_ts_us - pos * 1000
                self._pending_base_pos_ms = None
            ts = server_ts_us
            if self._segments:
                last_end = _seg_end_us(*self._segments[-1])
                if ts < last_end:
                    self._edge_wall = now
                    return  # prekryv/stary chunk - zahodit
                gap_us = ts - last_end
                if gap_us > 1000:
                    # ticha mezera (underrun/pauza/seek skok timeline)
                    self._append_locked(last_end, _silence(gap_us))
            self._append_locked(ts, bytes(data))
            self._edge_wall = now
            self._trim_locked()
            self._lock.notify_all()

    def extend_silence(self) -> None:
        """Idle produkce: posun produkcnou hranu o uplynuvší reálný cas (1x),
        aby Kodi cital data, i kdyz MA zpravy zrovna netecou (pauza v
        streamu pred prvnim chunkem, zasek na serveru). Volá ticker v
        mirror_proc (0.1 s); po pauze dummy je gated (set_extend_enabled)."""
        if not self._running or not self._extend_enabled:
            return
        now = time_.monotonic()
        # levny pre-lock out (engine vola ~100x/s; cteni floatu je atomic)
        edge_wall = self._edge_wall
        if edge_wall is not None and (now - edge_wall) < 0.1:
            return
        with self._lock:
            if self._base_ts is None or not self._segments:
                self._edge_wall = now
                return
            if self._edge_wall is None:
                self._edge_wall = now
                return
            elapsed_us = int((now - self._edge_wall) * 1_000_000)
            if elapsed_us < 100_000:
                return
            if elapsed_us > EXTEND_MAX_US:
                # prilis stary deficit (pauza apod.) - jen reset; gap-fill
                # ho dosadi az s dalsim realnym chunkem
                self._edge_wall = now
                return
            self._edge_wall = now
            last_end = _seg_end_us(*self._segments[-1])
            self._append_locked(last_end, _silence(elapsed_us))
            self._trim_locked()
            self._lock.notify_all()

    def _trim_locked(self) -> None:
        """Oreze nejstarsi segmenty nad limit (podle absolutnich bajtu)."""
        if not self._segments or self._base_ts is None:
            return
        oldest_abs = _us_to_bytes(self._base_ts, self._segments[0][0])
        newest_abs = _us_to_bytes(self._base_ts, self._segments[-1][0]) \
            + len(self._segments[-1][1])
        if newest_abs - oldest_abs <= self._ring_cap:
            return
        cut_at = newest_abs - self._ring_cap  # absolutni bajt orezu
        while self._segments:
            ts, data = self._segments[0]
            seg_start_abs = _us_to_bytes(self._base_ts, ts)
            seg_end_abs = seg_start_abs + len(data)
            if seg_end_abs <= cut_at:
                self._segments.pop(0)
                self._seg_starts.pop(0)
            else:
                cut = cut_at - seg_start_abs
                if 0 < cut < len(data):
                    self._segments[0] = (ts, data[cut:])
                break

    # --- citace pro handler ----------------------------------------------------

    def _live_edge_locked(self) -> int:
        if self._base_ts is None or not self._segments:
            return WAV_HEADER_SIZE
        return _us_to_bytes(self._base_ts, _seg_end_us(*self._segments[-1]))

    def live_edge_byte(self) -> int:
        with self._lock:
            return self._live_edge_locked()

    def ring_start_byte(self) -> int:
        with self._lock:
            if self._base_ts is None or not self._segments:
                return WAV_HEADER_SIZE
            return _us_to_bytes(self._base_ts, self._segments[0][0])

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        self._running = True
        try:
            self._server = ThreadingHTTPServer(
                ("127.0.0.1", self._port), self._make_handler())
            self._server.daemon_threads = True
        except OSError as exc:
            self._log("mirror server nelze spustit na %d: %s" % (self._port, exc))
            self._running = False
            return
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="sendspin-mirror", daemon=True)
        self._thread.start()
        self._log("mirror stream: http://127.0.0.1:%d/audio.wav" % self._port)

    def stop(self) -> None:
        self._running = False
        with self._lock:
            self._lock.notify_all()   # probudi handlery cekejici na feed
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/audio.wav" % self._port

    # --- HTTP ------------------------------------------------------------------

    def _make_handler(self):
        mirror = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                # diagnosticky endpoint: pozice skladby [ms] na hrane dat
                # (bridge clampuje seek targety pod hranu, viz _clamp_seek_ms)
                if self.path.split("?")[0] == "/edge":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    body = str(max(0, (mirror.live_edge_byte()
                                       - WAV_HEADER_SIZE)
                                  * 1000 // BYTES_PER_SEC)).encode()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    self.close_connection = True
                    return
                self._serve_audio()

            def _headers(self, code, extra=(), length=None):
                self.send_response(code)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Accept-Ranges", "bytes")
                if length is not None:
                    # KLICOVE pro seekovatelnost (viz CONTENT_LENGTH_HINT)
                    self.send_header("Content-Length", str(length))
                for key, val in extra:
                    self.send_header(key, val)
                self.end_headers()

            def do_HEAD(self):
                # Kodi CCurlFile::Stat probe - odpovedet OKAMZITE, jinak
                # curl timeout(28) a PAPlayer startuje az po retry smycce
                if not self._audio_path():
                    self.send_error(404)
                    return
                self.close_connection = True
                try:
                    self.connection.settimeout(15.0)
                except OSError:
                    pass
                self._headers(200, length=CONTENT_LENGTH_HINT)

            def _serve_audio(self):
                mirror._log("GET %s gen=%d live=%d" % (
                    self.headers.get("Range") or "-", mirror._stream_gen,
                    mirror.live_edge_byte()))
                self.close_connection = True  # stream bez Content-Length
                # mrtvy/zasekly citac (Kodi pauza) uvolni handler thread -
                # jinak thread visi v write() navzdy. KLICOVE dost dlouhe:
                # Kodi cache (~4 MB) se naplni za ~20 s a pak Kodi cte
                # v burstech az si ji vyprazdni - 15 s timeout ZABIJEL
                # zcela zdrave spojeni (4. 11. 12:32:01 "timed out" po
                # 27 s stabilniho streamu -> reconnect churn -> vizu bez
                # spektra)
                try:
                    self.connection.settimeout(120.0)
                except OSError:
                    pass
                live_end = mirror.live_edge_byte()
                rng = self.headers.get("Range")
                start = live_end
                if rng and rng.startswith("bytes="):
                    try:
                        start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    except ValueError:
                        start = live_end
                gen = mirror._stream_gen
                if rng is not None and start > WAV_HEADER_SIZE:
                    # resume presne na POZADOVANY bajt (Kodi reconnect/seek).
                    # ZADNE clampovani dolu! Kodi/curl validuje start
                    # Content-Range proti zadosti - servirovani od nizsího
                    # bajtu = "range not delivered"(33) -> PAPlayer "Stream
                    # Finished" -> item end -> nase stop-logika pauznout
                    # MA skupinu -> MA odebere player roli (bug 4. 11.).
                    start = max(start, WAV_HEADER_SIZE)
                    # Content-Length i v 206: bez nej Kodi nema znamou
                    # velikost streamu pri seeku a abortne spojeni po
                    # ~20 KB ("Stream Finished" hned po tagged restartu,
                    # 4. 11. 12:15 - seek z cache fungoval, seek pres
                    # server umrel). Deklarovany konec = CONTENT_LENGTH_HINT.
                    self._headers(206,
                                  [("Content-Range",
                                    "bytes %d-%d/*"
                                    % (start, CONTENT_LENGTH_HINT - 1))],
                                  length=CONTENT_LENGTH_HINT - start)
                    # ring muze byt prazdny (re-anchor gen++ zvihl ring
                    # tesne pred seekem) - chvili pockame na realna data,
                    # at seek nedostane rovnou ticho (mirror bezi ve
                    # vlastnim procesu, cekani neblokuje GIL Kodi)
                    if live_end < start:
                        deadline = time_.monotonic() + 1.5
                        while time_.monotonic() < deadline \
                                and mirror._stream_gen == gen \
                                and mirror.live_edge_byte() < start:
                            time_.sleep(0.05)
                else:
                    # live join (zadny Range nebo bytes=0-) - WAV header
                    # MUSI vzdy prijit, jinak ffmpeg "error probing input
                    # format" a PAPlayer zahodi decoder. Start VZDY na
                    # byte 44: 200 odpoved definuje Kodi Time 0 = zacatek
                    # streamu, takze byte 44 = song 0 = kanonicka kotva.
                    # Start na zacatku RINGU by posunul nulu o join-pozici
                    # a KAZDY nasledny seek letel o tu vedle (drift -274 s
                    # ve smyci, vizu staticka - 4. 11. 12:27). Pozice pod
                    # zacatkem ringu obsluhuje _segment_at (synteticke
                    # ticho), za hranou 1x pacing.
                    start = WAV_HEADER_SIZE
                    self._headers(200, length=CONTENT_LENGTH_HINT)
                    self.wfile.write(_wav_header())
                if start > PROBE_THRESHOLD_BYTES:
                    # Stat seek-to-end probe (posledni bajt Content-Length
                    # hintu): okamzity kratky ticho a konec. CEKAT NESMIME -
                    # Kodi main thread ceka v PlayFile/seekTime na tahle
                    # data a python binding drzi GIL -> zamrzly addon
                    # (22 s bez chunku, bug 4. 11. 2026).
                    try:
                        self.wfile.write(_silence(500_000))
                    except OSError as exc:
                        mirror._log("probe write err: %s" % exc)
                    mirror._log("probe obslouzen (start=%d)" % start)
                    return
                if self.command == "HEAD":
                    return
                cursor = start
                # Pacing: PO HRANU DAT plna rychlost (data existuji, Kodi
                # cache se okamzitite naplni a seek zabere - 1x pacing tu
                # plnil cache 96 KB po 96 KB a seek nebral vubec, 4. 11.
                # 13:59 drift -222 s ve smycce). ZA hranou (synteticke
                # ticho) presne 1x dle wall-clocku - cursor nesmi utect
                # pred hranu, jinak by cache pohltila ticho pro pozice,
                # kam realna data dorazi az pozdeji (staticka vizu).
                PACE_CREDIT = 2 * BYTES_PER_SEC
                pace_wall = time_.monotonic()
                pace_base = cursor
                allowed = cursor  # prepsane pred kazdou iteraci nize
                while mirror._running:
                    if mirror._stream_gen != gen:
                        mirror._log("gen zmena (%d->%d) - zaviram spojeni"
                                    % (gen, mirror._stream_gen))
                        return  # re-anchor (novy stream) - spojeni zavrit
                    edge = mirror.live_edge_byte()
                    # 1x: pockat, az wall-clock dovoli dalsi bajty
                    # (nejsme-li pod hranou realnych dat)
                    while cursor >= edge:
                        allowed = pace_base + PACE_CREDIT + int(
                            (time_.monotonic() - pace_wall) * BYTES_PER_SEC)
                        if cursor < allowed:
                            break
                        time_.sleep(0.02)
                        if mirror._stream_gen != gen \
                                or not mirror._running:
                            return
                        edge = mirror.live_edge_byte()
                    if cursor < edge:
                        allowed = edge  # realna data: plna rychlost
                    got = mirror._segment_at(cursor)
                    if got is None:
                        # za produkcnou hranou - 1x-paced synteticke ticho
                        slice_us = min(SILENCE_SLICE_US,
                                       (allowed - cursor) * 1_000_000
                                       // BYTES_PER_SEC)
                        try:
                            self.wfile.write(_silence(slice_us))
                        except OSError as exc:
                            mirror._log("silence write err @%d: %s"
                                        % (cursor, exc))
                            return
                        cursor += slice_us * BYTES_PER_SEC // 1_000_000
                        continue
                    ts, data = got
                    seg_abs = _us_to_bytes(mirror._base_ts, ts)
                    lo = max(cursor - seg_abs, 0)
                    if lo >= len(data):
                        time_.sleep(0.02)
                        continue
                    chunk = data[lo:lo + max(BYTES_PER_FRAME,
                                             allowed - cursor)]
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError,
                            OSError) as exc:
                        mirror._log("data write err @%d: %s" % (cursor, exc))
                        return
                    cursor += len(chunk)

        return Handler

    def _segment_at(self, abs_byte: int):
        """Vrati (seg_start_ts, CELKY segment data) pokryvajici absolutni
        bajtovou pozici (ticha mezera = vygenerovany silence segment se
        startem presne na pozici), nebo None pokud je pozice za produkcnou
        hranou. POZOR: handler si offset uvnitr segmentu pocita sam
        (cursor - seg_abs) - vracet jsem zde USEKNUTY slice, handler by
        aplikoval svuj offset podruhe (double-slice = Mirror nikdy neposlal
        data - pricina zaseku vizualizace!)."""
        with self._lock:
            base = self._base_ts
            if base is None or not self._segments:
                return None
            ts_want = base + int((abs_byte - WAV_HEADER_SIZE)
                                 * 1_000_000 / BYTES_PER_SEC)
            # bisect: segments jsou vzestupne podle ts (O(log n) misto
            # linearniho scanu pres ~tisice segmentu v ringu)
            idx = bisect.bisect_right(self._seg_starts, ts_want) - 1
            if idx < 0:
                # pred prvnim segmentem (historicky orezane) - ticho presne
                # v bajtove pozici timeline (seek/resume musi dostat OD
                # POZADOVANEHO bajtu, jinak curl "range not delivered")
                return (ts_want, _silence(self._segments[0][0] - ts_want))
            ts, data = self._segments[idx]
            end_us = _seg_end_us(ts, data)
            if ts_want < end_us:
                return (ts, data)
            if idx + 1 < len(self._segments):
                # ticha mezera mezi segmenty
                return (ts_want,
                        _silence(self._seg_starts[idx + 1] - ts_want))
            # za poslednim segmentem = za produkcnou hranou
            return None
