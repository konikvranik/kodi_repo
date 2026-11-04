# SPDX-License-Identifier: GPL-3.0-or-later
#
# PCM mirror - HTTP WAV stream pro Kodi dummy playback.
#
# Vizualizer/lyrics v Kodi reaguiji jen na audio, ktere prehrava Kodi AE.
# Nase sync audio jde mimo Kodi, takze dummy musi hrat "tentoz zvuk":
# engine pri prijeti chunku zrcadli PCM do kruhoveho bufferu INDEXOVANEHO
# server timestampem (timeline skladby!), klient (Kodi) prehrava
# http://127.0.0.1:<port>/audio.wav jako dummy.
#
# Timeline: chunk se server timestampem T [µs server clock] mapuje na
# absolutni bajtovy offset mirror streamu:
#   byte = WAV_HEADER_SIZE + (T - base_ts_us) * BYTES_PER_SEC / 1e6
# kde base_ts nastavuje bridge podle pozice skladby pri joinu -> dummy
# pozice (MusicPlayer.Time) == pozice skladby -> CU LRC Lyrics timing
# odpovida skladbe. Range seek (Kodi seekTime) = presny skok v timeline
# (i DO BUDOUCNOSTI - data jsou jiz ve fronte engine, mirror je prijma
# pri feedu). Mezery v timeline (underrun) se doplni tichem.
#
# Rate: BYTES_PER_SEC = 48000*2*2 = 192000 B/s; produkcni tempo 1x urcuje
# realtime pacing (klient se nemuze dostat pred produkcni hranu).

from __future__ import annotations

import struct
import threading
import time as time_

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2
BYTES_PER_SEC = SAMPLE_RATE * BYTES_PER_FRAME
WAV_HEADER_SIZE = 44
DEFAULT_RING_BYTES = 48_000_000  # ~250 s PCM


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
    """Server timeline µs -> absolutni bajtovy offset (veth. 44B headeru)."""
    return WAV_HEADER_SIZE + int((ts_us - base_ts) * BYTES_PER_SEC / 1_000_000)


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
        self._base_ts: int | None = None   # server ts <-> song 0 kotva
        self._pending_base_pos_ms: int | None = None
        self._running = False
        self._server = None
        self._thread = None

    # --- timeline kotva (vola bridge pri joinu) -------------------------------

    def set_timeline_base(self, song_pos_ms: int) -> None:
        """Naplánovaná kotva: PRVNÍ chunk po tomto volání se ukotví tak,
        aby jeho server timestamp odpovídal pozici skladby song_pos_ms
        (dummy Time == pozice skladby == CU LRC Lyrics timing)."""
        with self._lock:
            self._pending_base_pos_ms = song_pos_ms
            self._base_ts = None

    # --- produkce (vola client pri prijeti chunku) ------------------------------

    def feed_timeline(self, server_ts_us: int, data: bytes) -> None:
        """Zrcadlí chunk s jeho server timestampem do timeline kruhu."""
        if not data or not self._running:
            return
        with self._lock:
            if self._base_ts is None:
                pos = self._pending_base_pos_ms or 0
                self._base_ts = server_ts_us - pos * 1000
                self._pending_base_pos_ms = None
            ts = server_ts_us
            if self._segments:
                last_ts, last_data = self._segments[-1]
                last_end_us = last_ts + len(last_data) \
                    // BYTES_PER_FRAME * 1_000_000 // BYTES_PER_SEC
                if ts < last_end_us:
                    return  # prekryv/stary chunk - zahodit
                gap_us = ts - last_end_us
                if gap_us > 1000:
                    # ticha mezera (underrun/seek skok timeline)
                    gap_bytes = gap_us * BYTES_PER_SEC // 1_000_000
                    gap_bytes -= gap_bytes % BYTES_PER_FRAME
                    if gap_bytes:
                        self._segments.append((last_end_us, b"\x00"
                                               * gap_bytes))
            self._segments.append((ts, bytes(data)))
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
            else:
                cut = cut_at - seg_start_abs
                if 0 < cut < len(data):
                    self._segments[0] = (ts, data[cut:])
                break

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
            self._lock.notify_all()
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

            def log_message(self, fmt, *args):  # ticho do kodi.log
                pass

            def do_GET(self):
                if self.path.split("?")[0] not in ("/audio.wav", "/"):
                    self.send_error(404)
                    return
                self.close_connection = True  # stream bez Content-Length
                # Range (Kodi seekTime): bytes=S- ; S = absolutni bajt
                # virtualniho streamu (44 header + timeline PCM). Bez Range
                # zacneme na aktualni production hrane (live join).
                with mirror._lock:
                    live_end = _us_to_bytes(
                        mirror._base_ts or 0, mirror._segments_end_us()) \
                        if mirror._segments else WAV_HEADER_SIZE
                rng = self.headers.get("Range")
                start = live_end
                if rng and rng.startswith("bytes="):
                    try:
                        start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    except ValueError:
                        start = live_end
                if start < WAV_HEADER_SIZE:
                    start = WAV_HEADER_SIZE
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if self.command == "HEAD":
                    return
                if start < WAV_HEADER_SIZE + 1:
                    self.wfile.write(_wav_header())
                    start = WAV_HEADER_SIZE
                # streamuj timeline; v budoucnosti ckej (produkcni tempo 1x)
                cursor = start
                while mirror._running:
                    got = mirror._segment_at(cursor)
                    if got is None:
                        time_.sleep(0.03)
                        continue
                    ts, data = got
                    seg_abs = _us_to_bytes(mirror._base_ts, ts)
                    lo = max(cursor - seg_abs, 0)
                    if lo >= len(data):
                        time_.sleep(0.03)
                        continue
                    chunk = data[lo:]
                    try:
                        self.wfile.write(chunk)
                        cursor += len(chunk)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

        return Handler

    def _segments_end_us(self) -> int:
        """Posledni timeline µs v kruhu (nebo base, kdyz prazdny)."""
        with self._lock:
            if not self._segments or self._base_ts is None:
                return self._base_ts or 0
            ts, data = self._segments[-1]
            return ts + len(data) // BYTES_PER_FRAME * 1_000_000                 // BYTES_PER_SEC

    def _segment_at(self, abs_byte: int):
        """Vrati (ts, data) tak, aby pokryl absolutni bajtovou pozici
        (vratane tichych mezer mezi segmenty), nebo None pokud je pozice
        v budoucnosti (jeste nezprodukovana)."""
        with self._lock:
            base = self._base_ts
            if base is None or not self._segments:
                return None
            ts_want = base + int((abs_byte - WAV_HEADER_SIZE)
                                 * 1_000_000 / BYTES_PER_SEC)
            for ts, data in self._segments:
                dur_us = len(data) // BYTES_PER_FRAME * 1_000_000 \
                    // BYTES_PER_SEC
                end_us = ts + dur_us
                if ts <= ts_want < end_us:
                    lo_frames = (ts_want - ts) * BYTES_PER_SEC // 1_000_000
                    lo = lo_frames * BYTES_PER_FRAME
                    return (ts, data[lo:])
                if ts > ts_want:
                    # ticha mezera pred segmentem
                    return (ts_want, bytes((ts - ts_want)
                                           * BYTES_PER_SEC // 1_000_000
                                           // BYTES_PER_FRAME
                                           * BYTES_PER_FRAME))
            # za poslednim segmentem: v ramci timeline -> ticho (bude
            # doplneno dalsim feedem), mimo -> None (cekame)
            last_end = self._segments_end_us()
            if ts_want < last_end + 2_000_000:
                return (ts_want, b"\x00" * BYTES_PER_FRAME)
            return None
