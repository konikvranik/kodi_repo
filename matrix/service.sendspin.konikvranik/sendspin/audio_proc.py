# SPDX-License-Identifier: GPL-3.0-or-later
#
# Audio engine jako SAMOSTATNY PROCESS.
#
# Proc: engine bezici v Python interpreteru Kodi addonu sdili GIL s Kodi
# - kdyz je Kodi vlakno zaneprazdnene (logging, GUI, cokoliv), engine
# vyhladovi a audio seka (drop-stormy 11:59, 14:02, 14:28 - celou dobu
# 4. 11. 2026, debug to jen zesiluje). V samostatnem procesu GIL Kodi
# nevadi. Mirror (vizu) uz v procesu je - audio je druha a posledni
# cela GIL-dira.
#
# UDP rizeni (127.0.0.1:8379) - KAZDY datagram zacinaj <Q seq>:
#   b'T' <Q seq> + <q measurement> <q max_error> <Q t4_us>  time filter
#   b'F' <Q seq> + <Q server_ts_us> + <pcm>                 chunk feed
#   b'V' <Q seq> + <B volume> <B muted>                     gain
#   b'R' <Q seq> + <q shift_us>                             timeline shift
#   b'D' <Q seq> + <B delay_ms>                             output delay
#   b'O' <Q seq> + <B reset> + <device>  stream start (reset=1 flush+kotva)
#   b'X' <Q seq> [<Q from_ts>]           flush / flush_from (stream/clear)
#   b'N' <Q seq>                         stream/start boundary (reset kotvy)
#   b'C' <Q seq> + <Q reply_port>        close + ack po uvolneni
#   b'S' <Q seq>                         shutdown
# Seq guard: datagramy se seq <= last_seq se zahazuji - kernel RCVBUF
# bufferuje ~20-28 s feedu, flush/seek musi ucinkovat OKAMZITE.

from __future__ import annotations

import ctypes
import os
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque

# vendored audioop-lts (py3.13 umistil audioop ze stdlib) v lib/ addonu
_ADDON_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ADDON_ROOT, "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import audioop  # noqa: E402

from time_filter import SendspinTimeFilter  # noqa: E402

UDP_PORT = 8379
PID_PATH = "/tmp/sendspin_audio.pid"
LOG_PATH = "/tmp/sendspin_audio.log"

RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2
DEADBAND_US = 100
CORRECT_STEP_US = 21
MAX_CORRECT_FRAC = 0.005
WRITE_SLICE_FRAMES = 960
REANCHOR_THRESHOLD_US = 3_000_000
REANCHOR_COOLDOWN_S = 5.0
# POZOR: re-anchor NESMI pridavat umely lead ani firet na PRVNI chunk po
# stream startu - prvni chunk MA prijde s LEGITIMNIM leadem (group
# send-ahead = max napric playery, spec "Server Audio Send Constraints";
# spec: "sends audio to late-joining clients with FUTURE timestamps only,
# allowing them to BUFFER AND START PLAYBACK IN SYNC"). Re-anchor na nem
# hral obsah o lead drive nez skupina ("druhy player hraje jinou cast",
# 4. 11. 16:58: lead 8.5 s -> re-anchor -> 8.5 s pred skupinou).
# SNAP threshold musi byt NAD jitterem ALSA delay citeni (DMA perioda
# ~42 snimku = ~875 us u vc4hdmi0) - jinak perpetual false snaps mazala
# obsah ~4500 ppm (pilovit "snap: drop 42" v logu 16:58)
SNAP_US = 5_000_000
QUEUE_CAP = 16 * 1024 * 1024  # = buffer_capacity v client/hello (spec)

lib = ctypes.CDLL("libasound.so.2")
lib.snd_pcm_open.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                             ctypes.c_int, ctypes.c_int)
lib.snd_pcm_set_params.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_uint, ctypes.c_uint, ctypes.c_int,
                                   ctypes.c_uint)
lib.snd_pcm_writei.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)
lib.snd_pcm_writei.restype = ctypes.c_long
lib.snd_pcm_delay.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_long))
lib.snd_pcm_recover.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int)
lib.snd_pcm_close.argtypes = (ctypes.c_void_p,)
lib.snd_pcm_drop.argtypes = (ctypes.c_void_p,)
lib.snd_pcm_prepare.argtypes = (ctypes.c_void_p,)
EPIPE, ESTRPIPE, EBUSY = -32, -86, -16


def now_us() -> int:
    return time.monotonic_ns() // 1000


class AudioEngine:
    def __init__(self, log):
        self._log = log
        self.filter = SendspinTimeFilter()
        self.shift_us = 0
        self.output_delay_ms = 0
        self._pcm = None
        self._device = ""
        self._active = False
        self._running = True
        self._queue: deque = deque()
        self._queue_bytes = 0
        self._prev_ts = None
        self._last_reanchor = 0.0
        self._expected_next: int | None = None
        """Timeline kurzor dle reference: konec posledniho prijateho chunku
        (raw server ts) - overlap/gap detekce ve feed()."""
        self._anchored = False   # True po prvnim chunku streamu - ten NESMI
        # re-anchorovat (legit lead, viz komentar u SNAP_US)
        self._late_total = 0
        self._last_backlog_log = 0.0
        self._gain = 1.0
        self._target_gain = 1.0
        threading.Thread(target=self._run, daemon=True).start()

    # --- rizeni ------------------------------------------------------

    def time_update(self, measurement: int, max_error: int, t4: int) -> None:
        self.filter.update(measurement, max_error, t4)

    def volume(self, vol: int, muted: bool) -> None:
        g = 0.0 if muted else max(0.0, min(100, vol) / 100.0) ** 1.5
        self._target_gain = g

    def flush(self) -> None:
        """Zahodit celou frontu (MA seek: stream/clear bez from_timestamp).
        MA nas zásobuje ~28 s dopředu (4. 11. 15:33: 1107 chunku ve fronte)
        - bez flushu by seek dorazil az po odahrani celého starého
        backlogu.
        POZOR: zaroven RESET KOTVY - prvni chunk po clearu prichazi s
        legit leadem dle spec ("servers MUST schedule the first audio
        timestamp far enough in the future" - max send-ahead napric
        skupinou ~8-9 s od HA Voice); bez resetu re-anchor hral obsah
        hned = predskakovani skupine + vynechavani (4. 11. vecer)."""
        n = len(self._queue)
        self._queue.clear()
        self._queue_bytes = 0
        self._prev_ts = None
        self._late_total = 0
        self._anchored = False
        self.shift_us = 0
        self._expected_next = None  # kurzor: prvni chunk po clearu = kotva
        if n:
            self._log("flush %d chunku (seek)" % n)

    def flush_from(self, from_ts: int) -> None:
        """stream/clear s from_timestamp (spec roles/player/v1.md): zahodit
        JEN chunky s ts >= from_timestamp; drivejsi buffered chunky DOHRAJT
        bez preruseni."""
        kept = deque(ts_p for ts_p in self._queue if ts_p[0] < from_ts)
        dropped = len(self._queue) - len(kept)
        self._queue = kept
        self._queue_bytes = sum(len(p) for _, p in self._queue)
        if dropped:
            self._log("flush %d chunku (from_timestamp)" % dropped)

    def shift(self, delta_us: int) -> None:
        self.shift_us += delta_us
        self._log("timeline shift %+d us (celkem %+d)" % (delta_us,
                                                          self.shift_us))

    def set_delay(self, delay_ms: int) -> None:
        delay_ms = max(0, min(5000, int(delay_ms)))
        delta = (delay_ms - self.output_delay_ms) * 1000
        self.output_delay_ms = delay_ms
        self.shift(delta)

    def stream_start(self, device: str, reset_anchor: bool = True) -> None:
        self._device = device
        self._active = True
        if reset_anchor:
            # bez reset markeru od readeru (b'N') - fallback: bridge 'O'
            # prise zpozdene (tick+GIL) a smazalo by NOVY obsah; reset
            # provena reader marker, tady jen pojistka
            self.reset_stream()
        # in-place start (reset_anchor=False) POKRACUJE v timeline dle
        # spec roles/player/v1.md - zadny flush ani reset

    def reset_stream(self) -> None:
        """Novy stream boundary (stream/start po end = seek) - vola se Z
        READER VLAKNA v poradi feedu (b'N'): zahod frontu, reset mapovani
        i kotvy; prvni chunk po tomto = kotva nove timeline. Dle reference:
        AudioPlayer.clear() + kurzor z prvniho chunku."""
        self.flush()
        self.shift_us = 0
        self._prev_ts = None
        self._anchored = False

    def stream_end(self) -> None:
        self._active = False

    def stop(self) -> None:
        self._running = False
        self._active = False

    def closed(self) -> bool:
        return self._pcm is None

    # --- ALSA ----------------------------------------------------------

    def _open(self) -> bool:
        pcm = ctypes.c_void_p()
        deadline = time.monotonic() + 20
        rc = EBUSY
        while time.monotonic() < deadline and self._running:
            rc = lib.snd_pcm_open(ctypes.byref(pcm),
                                  self._device.encode(), 0, 0)
            if rc == 0:
                break
            if rc != EBUSY:
                self._log("snd_pcm_open=%d" % rc)
                return False
            time.sleep(0.2)
        if rc != 0:
            self._log("device %s stale EBUSY" % self._device)
            return False
        rc = lib.snd_pcm_set_params(pcm, 2, 3, CHANNELS, RATE, 1, 800_000)
        if rc != 0:
            lib.snd_pcm_close(pcm)
            self._log("snd_pcm_set_params=%d" % rc)
            return False
        self._pcm = pcm
        self._log("ALSA otevreno: %s" % self._device)
        return True

    def _close(self) -> None:
        if self._pcm is not None:
            lib.snd_pcm_drop(self._pcm)
            lib.snd_pcm_close(self._pcm)
            self._pcm = None
            self._log("ALSA zavreno")

    def _delay_us(self) -> int:
        delay = ctypes.c_long(0)
        if lib.snd_pcm_delay(self._pcm, ctypes.byref(delay)) != 0:
            return 0
        return int(delay.value * 1_000_000 // RATE)

    # --- vykreslovaci smycka --------------------------------------------

    def _run(self) -> None:
        while self._running:
            if not self._active:
                if self._pcm is not None:
                    self._close()
                time.sleep(0.1)
                continue
            try:
                self._pump()
            except Exception as exc:
                self._log("pump konec: %s" % exc)
                self._close()
                time.sleep(1.0)

    def _pump(self) -> None:
        if self._pcm is None and not self._open():
            time.sleep(0.5)
            return
        idle = 0.0
        while self._running and self._active:
            if not self._queue:
                time.sleep(0.01)
                idle += 0.01
                if idle > 0.5:
                    self._write_silence(WRITE_SLICE_FRAMES)
                    idle = 0.0
                continue
            idle = 0.0
            ts, pcm = self._queue.popleft()
            self._queue_bytes -= len(pcm)
            self._play(ts, pcm)

    def feed(self, ts: int, pcm: bytes) -> None:
        if not self._active:
            return
        frames = len(pcm) // BYTES_PER_FRAME
        dur_us = frames * 1_000_000 // RATE
        # TIMELINE KURZOR dle reference (AudioPlayer.submit): overlap =
        # trim/skip (stale chunky in-flight po seeku zahodit OKAMZITE -
        # ne az po prehrani!), gap = nech _play dosilit tichem
        if self._expected_next is None:
            # prvni chunk streamu = kotva timeline
            self._expected_next = ts + dur_us
        elif ts < self._expected_next:
            overlap_us = self._expected_next - ts
            overlap_frames = overlap_us * RATE // 1_000_000
            if overlap_frames >= frames:
                self._log("stale chunk preskocen (overlap %d us)"
                          % overlap_us)
                return
            pcm = pcm[overlap_frames * BYTES_PER_FRAME:]
            ts = self._expected_next
            frames = len(pcm) // BYTES_PER_FRAME
            dur_us = frames * 1_000_000 // RATE
            self._log("overlap trim %d us" % overlap_us)
        self._expected_next = ts + dur_us
        self._queue.append((ts, pcm))
        self._queue_bytes += len(pcm)
        while self._queue_bytes > QUEUE_CAP and len(self._queue) > 1:
            _, old = self._queue.popleft()
            self._queue_bytes -= len(old)

    def _map(self, server_ts: int) -> int:
        return int(round(self.filter.compute_client_time(
            server_ts - self.output_delay_ms * 1000))) + self.shift_us

    def _play(self, ts: int, pcm: bytes) -> None:
        if not self.filter.is_synchronized:
            return
        mapped = self._map(ts)
        frames = len(pcm) // BYTES_PER_FRAME
        boundary = now_us() + self._delay_us()
        error = mapped - boundary

        if abs(error) > 500_000:
            gap = "?" if self._prev_ts is None else "%d ms" % (
                (ts - self._prev_ts) // 1000)
            self._log("odchylka %d ms (ts delta %s, q=%d)"
                      % (error // 1000, gap, len(self._queue)))
        self._prev_ts = ts

        now_m = time.monotonic()
        if not self._anchored:
            # PRVNI chunk streamu = kotva: jeho cas je LEGITIMNI lead
            # (group send-ahead) - bufferovat (silence-path nize) a zacit
            # hrat presne v naplanovany cas. ZADNY re-anchor (4. 11.:
            # lead 8.5 s -> re-anchor -> 8.5 s pred skupinou)
            self._anchored = True
        elif abs(error) > REANCHOR_THRESHOLD_US \
                and now_m - self._last_reanchor > REANCHOR_COOLDOWN_S:
            self._last_reanchor = now_m
            self._late_total = 0
            # force re-anchor dle reference: navazat na PRICHOZI stream -
            # zrusit cely bias mapovani (shift), prave prijaty chunk hrat
            # presne dle group schedule. ZADNY umely lead: +1.5 s START_LEAD
            # hral trvale 1.5 s PRED skupinou po kazdem doprednem skoku
            # (4. 11. "audio uplne mimo sync groupy"). Pri error<0 zahodit
            # stale backlog (jeho nova mapa je pod hranou).
            dropped = 0
            if error < 0:
                while self._queue:
                    if self._map(self._queue[0][0]) >= boundary - 200_000:
                        break
                    _, old = self._queue.popleft()
                    self._queue_bytes -= len(old)
                    dropped += 1
            self.shift(-error)
            mapped = boundary
            self._log("timeline skok %+.2f s -> re-anchor na prichozí "
                      "stream (zahozeno %d chunku)"
                      % (error / 1_000_000.0, dropped))
            error = mapped - boundary

        dur_us = frames * 1_000_000 // RATE
        if mapped + dur_us < boundary - SNAP_US * 4:
            self._late_total += max(0, boundary - SNAP_US * 4 - mapped)
            if time.monotonic() - self._last_backlog_log > 20:
                self._last_backlog_log = time.monotonic()
                self._log("pozde chunky (%d us) - zahazuji (backlog %d us)"
                          % (boundary - mapped, self._late_total))
            return
        self._late_total = 0

        if mapped > boundary + SNAP_US:
            silence_us = mapped - boundary
            if silence_us > 50_000:
                self._log("lead %d us - dosileni" % silence_us)
            self._write_silence(min(int(silence_us * RATE // 1_000_000),
                                    48000 * 5))
        elif mapped < boundary - SNAP_US:
            late_us = boundary - mapped
            drop = min(int(late_us * RATE // 1_000_000), frames, RATE // 2)
            self._log("snap: drop %d snimku (%d us pozde)" % (drop, late_us))
            if drop >= frames:
                return
            pcm = pcm[drop * BYTES_PER_FRAME:]
        self._write_corrected(ts, pcm)

    def _write_corrected(self, ts: int, pcm: bytes) -> None:
        frames = len(pcm) // BYTES_PER_FRAME
        boundary = now_us() + self._delay_us()
        error = self._map(ts) - boundary
        if abs(error) > 100_000:
            self._log("snap: err=%d us" % error)
            if error > 0:
                self._write_silence(min(int(error * RATE // 1_000_000),
                                        5_000_000 // 1000 * RATE // 1000))
                return
            drop = min(int(-error * RATE // 1_000_000), frames, RATE // 2)
            if drop >= frames:
                return
            pcm = pcm[drop * BYTES_PER_FRAME:]
            self._write_payload(pcm)
            return
        if abs(error) > DEADBAND_US:
            step = max(1, round(CORRECT_STEP_US * RATE / 1_000_000))
            n = min(step, max(1, int(frames * MAX_CORRECT_FRAC)))
            if error > 0:
                self._write_payload(pcm[:BYTES_PER_FRAME] * n + pcm)
                self._log("dup %d (err=%d us)" % (n, error))
                return
            self._log("drop %d (err=%d us)" % (n, error))
            pcm = pcm[n * BYTES_PER_FRAME:]
        self._write_payload(pcm)

    RAMP_FRAMES = RATE * 50 // 1000

    def _write_payload(self, pcm: bytes) -> None:
        pos = 0
        total = len(pcm) - len(pcm) % BYTES_PER_FRAME
        while pos < total and self._running and self._active:
            target, gain = self._target_gain, self._gain
            n = min(WRITE_SLICE_FRAMES * BYTES_PER_FRAME, total - pos)
            data = pcm[pos:pos + n]
            pos += n
            if gain != target:
                frames = n // BYTES_PER_FRAME
                new_gain = gain + (target - gain) * (frames / self.RAMP_FRAMES)
                if (new_gain - target) * (target - gain) >= 0:
                    new_gain = target
                self._gain = new_gain
                if new_gain != 1.0:
                    data = audioop.mul(data, CHANNELS, new_gain)
            self._write_blocking(data)

    def _write_blocking(self, data: bytes) -> None:
        view = (ctypes.c_char * len(data)).from_buffer_copy(data)
        frames = len(data) // BYTES_PER_FRAME
        offset = 0
        while frames > 0:
            if not self._running or not self._active:
                return
            rc = lib.snd_pcm_writei(self._pcm, ctypes.byref(view, offset),
                                    frames)
            if rc == -EPIPE:
                self._log("underrun - prepare + snap silenim")
                lib.snd_pcm_prepare(self._pcm)
                continue
            if rc == -ESTRPIPE:
                time.sleep(0.05)
                lib.snd_pcm_prepare(self._pcm)
                continue
            if rc < 0:
                if lib.snd_pcm_recover(self._pcm, rc, 1) < 0:
                    self._log("writei=%d - recover selhal" % rc)
                    lib.snd_pcm_drop(self._pcm)
                    lib.snd_pcm_prepare(self._pcm)
                    time.sleep(0.1)
                continue
            offset += rc * BYTES_PER_FRAME
            frames -= rc

    def _write_silence(self, frames: int) -> None:
        data = b"\x00" * (frames * BYTES_PER_FRAME)
        while frames > 0 and self._running and self._active:
            n = min(frames, WRITE_SLICE_FRAMES)
            self._write_blocking(data[:n * BYTES_PER_FRAME])
            frames -= n


def _kill_stale(log) -> None:
    try:
        with open(PID_PATH) as f:
            old = int(f.read().strip())
        os.kill(old, signal.SIGTERM)
        for _ in range(20):
            try:
                os.kill(old, 0)
            except OSError:
                break
            time.sleep(0.1)
        log("staly audio proces %d ukoncen" % old)
    except (OSError, ValueError):
        pass


LOG_CAP_BYTES = 1_000_000  # /tmp je tmpfs (RAM) - cap proti odchylka-stormum


def main() -> None:
    logf = open(LOG_PATH, "a", buffering=1)

    def log(msg: str) -> None:
        # jednoduchy cap: pri prekroceni 1 MB cely vymazat (start nove episy)
        if logf.tell() > LOG_CAP_BYTES:
            logf.seek(0)
            logf.truncate()
        logf.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))

    # pocatecni volume/mute pres argv: UDP 'V' poslany hned po spawnu se
    # ztrati (proces jeste nebinduje port 8379) - 4. 11. 2026 engine hral
    # naplno, dokud uzivatel znovu nenastavil volume v MA
    vol, muted = 100, False
    argv = sys.argv[1:]
    if "--volume" in argv:
        try:
            vol = int(argv[argv.index("--volume") + 1])
        except (IndexError, ValueError):
            pass
    if "--muted" in argv:
        muted = argv[argv.index("--muted") + 1] == "1"

    _kill_stale(log)
    engine = AudioEngine(log)
    engine.volume(vol, muted)
    log("=== audio_proc start pid %d (volume %d%s) ==="
        % (os.getpid(), vol, ", muted" if muted else ""))
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # vetsi RCVBUF: reader vlakno v Kodi muze GILem zamrzet (seekTime apod.
    # drzi GIL cele sekundy) - default ~200 KB = jen ~1 s PCM, zamrzeni
    # dele zahazuji chunky jiz v kernelu (drop-y pak resi re-anchor).
    # 4 MB ~ 21 s hudby - proxy._send je non-blocking, nic neblokuje.
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    except OSError:
        pass
    sock.bind(("127.0.0.1", UDP_PORT))
    sock.settimeout(0.2)
    ack = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def watchdog() -> None:
        while True:
            if os.getppid() == 1:
                log("rodic (Kodi) zmizel - koncim")
                os._exit(0)
            time.sleep(1.0)

    threading.Thread(target=watchdog, daemon=True).start()

    try:
        last_seq = 0
        while True:
            try:
                dg, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            if len(dg) < 9:
                continue
            # LAYOUT: [<Q seq>][<B kind>][<payload>] - seq NA ZACATKU,
            # kind az na offsetu 8 (proxy _send prepends seq pred payload)
            seq = struct.unpack_from("<Q", dg, 0)[0]
            # SEQ GUARD: kernel bufferuje desitky sekund feedu (SO_RCVBUF);
            # bez seq by flush/seek ucinkoval az po zpracovani celeho
            # stale backlogu (4. 11. 17:25: +28.8 s pre-seek obsahu).
            # Datagramy se seq <= last_seq jsou starsi nez posledni prikaz -
            # zahodit. Proxy a proces startuji spolu (seq od 1).
            if seq <= last_seq:
                continue
            last_seq = seq
            kind = dg[8:9]
            if kind == b"T" and len(dg) >= 33:
                m, e, t4 = struct.unpack_from("<qqQ", dg, 9)
                engine.time_update(m, e, t4)
            elif kind == b"F" and len(dg) > 17:
                ts = struct.unpack_from("<Q", dg, 9)[0]
                engine.feed(ts, dg[17:])
            elif kind == b"V" and len(dg) >= 11:
                engine.volume(dg[9], dg[10] != 0)
            elif kind == b"X":
                if len(dg) >= 17:
                    engine.flush_from(struct.unpack_from("<Q", dg, 9)[0])
                else:
                    engine.flush()
            elif kind == b"R" and len(dg) >= 17:
                engine.shift(struct.unpack_from("<q", dg, 9)[0])
            elif kind == b"D" and len(dg) >= 10:
                engine.set_delay(dg[9])
            elif kind == b"N":
                # stream/start boundary (seek) - z reader vlakna V PORADI
                # feedu: stara fronta ven, kotva na prvnim novem chunku
                engine.reset_stream()
            elif kind == b"O" and len(dg) > 10:
                engine.stream_start(dg[10:].decode("utf-8", "replace"),
                                    reset_anchor=dg[9] != 0)
            elif kind == b"C":
                engine.stream_end()
                engine.flush()  # stale fronta predchoziho streamu nesmi
                # prezit do dalsiho 'O' (jinak nova skladba jede po stare)
                port = struct.unpack_from("<Q", dg, 9)[0] if len(dg) >= 17 \
                    else 0
                # ack az po skutecnem uvolneni device (close dela engine
                # vlakno; max 2.5 s cekani - potom ack stejne)
                deadline = time.monotonic() + 2.5
                while not engine.closed() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if port:
                    ack.sendto(b"K", ("127.0.0.1", int(port)))
            elif kind == b"S":
                engine.stop()
                return
    finally:
        try:
            os.unlink(PID_PATH)
        except OSError:
            pass


if __name__ == "__main__":
    main()
