# SPDX-License-Identifier: GPL-3.0-or-later
#
# ALSA vystup syncnuteho streamu - jadro reseni. Audio jde direct na device
# prevzaty z guisettings Kodi (mimo Kodi AE - tam by buffering rozbit sync),
# zatimco Kodi "hraje" dummy do snd-dummy kvuli vizualizeru/OSD.
#
# Playout dle spec (roles/player/v1.md - Suggested correction strategy):
# timestamp chunku se mapuje Kalmanovym filtrem na lokalni cas, zarizeni
# se drzi hladove napucene (blocking writei = prirozene tempo 1.0x) a
# odchylky se koriguji:
#  - deadband 100 us: neco do 100 us se nekoriguje
#  - mkkorekce N = max(1, round(21 us * rate)) snimku drop/dup, cap 0.5 % chunku
#  - one-shot snap (>800 us): drop prefixu / insert silence (vyjimecne)
#  - pozdejsi chunky se zahazuji cele
# Volume je SW gain (vol/100)^1.5 s rampou ~50 ms, mute = rampa do 0.

from __future__ import annotations

import ctypes
import threading
import time

import audioop  # vendored lib/audioop (audioop-lts, stdlib API)

RATE = 48000
CHANNELS = 2
BYTES_PER_FRAME = CHANNELS * 2
SND_PCM_FORMAT_S16_LE = 2
SND_PCM_RW_INTERLEAVED = 3
EPIPE = -32
ESTRPIPE = -86
EBUSY = -16

DEADBAND_US = 100
SNAP_US = 800
CORRECT_STEP_US = 21
MAX_CORRECT_FRAC = 0.005
RAMP_MS = 50
WRITE_SLICE_FRAMES = 960  # 20 ms

lib = ctypes.CDLL("libasound.so.2")


def _init_prototypes():
    lib.snd_pcm_open.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                                 ctypes.c_int, ctypes.c_int)
    lib.snd_pcm_set_params.argtypes = (ctypes.c_void_p, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
                                       ctypes.c_int, ctypes.c_uint)
    lib.snd_pcm_writei.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)
    lib.snd_pcm_writei.restype = ctypes.c_long
    lib.snd_pcm_delay.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_long))
    lib.snd_pcm_recover.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int)
    lib.snd_pcm_close.argtypes = (ctypes.c_void_p,)
    lib.snd_pcm_drop.argtypes = (ctypes.c_void_p,)
    lib.snd_pcm_prepare.argtypes = (ctypes.c_void_p,)


_init_prototypes()


class AlsaError(Exception):
    pass


def device_from_kodi_setting(value: str) -> str:
    """'ALSA:sysdefault:CARD=vc4hdmi0|vc4-hdmi-0 (vc4hdmi0)' -> 'sysdefault:CARD=vc4hdmi0'."""
    if not value or not value.startswith("ALSA:"):
        return value or "default"
    dev = value[5:]
    if "|" in dev:
        dev = dev.split("|", 1)[0]
    return dev.strip()


class AlsaOutput:
    """Vykresluje frontu chunku z SendspinClientu na ALSA device v presnem case."""

    def __init__(self, device: str, client, log=None):
        self._device = device
        self._client = client
        self._log = log or (lambda msg: None)
        self._pcm = None
        self._thread = None
        self._running = False
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._mirror = None  # PCMMirror - zrcadleni audia pro Kodi dummy
        # cilova amplituda dle volume/mute; gain se rampuje od current
        self._target_gain = 1.0
        self._gain = 1.0
        self._active = False
        self._out_of_band = threading.Event()

    # --- rizeni ------------------------------------------------------------

    def apply_volume(self, volume: int, muted: bool) -> None:
        gain = 0.0 if muted else max(0.0, min(100, volume) / 100.0) ** 1.5
        with self._lock:
            self._target_gain = gain

    def stream_started(self, fmt: dict) -> None:
        if fmt.get("codec") != "pcm" or fmt.get("sample_rate") != RATE:
            raise AlsaError("necekany format: %s" % fmt)
        self._active = True

    def stream_ended(self) -> None:
        self._active = False

    def attach_mirror(self, mirror) -> None:
        self._mirror = mirror

    def close_sync(self, timeout: float = 2.0) -> None:
        """Signal stop + CEKANI, az engine thread SAM zavre device.

        Z tohoto vlakna NESMIME volat snd_pcm_close, pokud engine muze byt
        uvnitr snd_pcm_writei (blokovany v kernelu) - koncurrentni close na
        stejnem handle = ALSA kernel race = segfault celeho Kodi (crash
        3. 11. 2026 pri preemption filmu). Engine zavira sam do ~300 ms
        (period bufferu), cekame s bounded timeoutem. MUSI probihat PRED
        restore audiodevice v guisettings - jinak Kodi AE pri obnove narazi
        na stale-drzeny device."""
        self._active = False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._pcm is None:
                return
            time.sleep(0.05)
        # engine neuzavrel (visi ve writei) - close z cudzieho vlakna je
        # zakazany; engine to dokonci sam, az vylezie z kernelu
        self._log("ALSA close timeout - engine uzavrie sam")

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, name="sendspin-alsa",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._active = False
        if self._thread is not None:
            self._thread.join(timeout=5)

    # --- device ------------------------------------------------------------

    def _open(self) -> None:
        """Otevre device; EBUSY pri prechodu z handoveru resi retry smyckou."""
        pcm = ctypes.c_void_p()
        deadline = time.monotonic() + 20
        rc = EBUSY
        while time.monotonic() < deadline and self._running:
            rc = lib.snd_pcm_open(ctypes.byref(pcm), self._device.encode(), 0, 0)
            if rc == 0:
                break
            if rc != EBUSY:
                raise AlsaError("snd_pcm_open(%s)=%d" % (self._device, rc))
            time.sleep(0.2)
        if rc != 0:
            raise AlsaError("device %s stale EBUSY" % self._device)
        rc = lib.snd_pcm_set_params(pcm, SND_PCM_FORMAT_S16_LE,
                                    SND_PCM_RW_INTERLEAVED, CHANNELS, RATE,
                                    1, 280_000)  # ~280 ms buffer (PI5 UI
        # spiky - 4K GUI + visualizer muze starvat python thread)
        if rc != 0:
            lib.snd_pcm_close(pcm)
            raise AlsaError("snd_pcm_set_params=%d" % rc)
        self._pcm = pcm
        self._log("ALSA otevreno: %s" % self._device)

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

    # --- vykreslovaci smycka -------------------------------------------------

    def _run(self) -> None:
        while self._running:
            if not self._active:
                with self._close_lock:
                    self._close()
                time.sleep(0.2)
                continue
            try:
                self._pump()
            except AlsaError as exc:
                self._log("alsa: %s" % exc)
                self._close()
                time.sleep(1.0)
            except Exception as exc:  # client pad apod.
                self._log("pump konec: %s" % exc)
                time.sleep(1.0)

    def _pump(self) -> None:
        """Jeden pruchod: vezme chunk z fronty a vystrihat ho do device.

        Blocking writei blokuje az dokud si device nevezme data - tim se
        buffer drzi plny a tempo vystupu je presne 1.0x (kmitocet device).
        """
        if self._pcm is None:
            self._open()
        idle = 0.0
        while self._running and self._active:
            # pred konzumaci cekame na mereni chunk domain delta (initial
            # burst chunky maji obri send_ahead - nejsou ciselnym vzorem);
            # fronta mezitim muze rust az do buffer_capacity
            chunk = self._client.pop_audio()
            if chunk is None:
                time.sleep(0.01)
                idle += 0.01
                if idle > 0.5:
                    # server nic neposi - udrzime device napucene silenim,
                    # aby start dalsiho chunku byl bez underrunu
                    self._write_silence(WRITE_SLICE_FRAMES)
                    idle = 0.0
                continue
            idle = 0.0
            self._play_chunk(chunk)

    def _play_chunk(self, chunk) -> None:
        if not self._client.filter_synchronized():
            return
        mapped = self._client.map_playout_local(chunk.server_ts_us)
        chunk_frames = chunk.frames
        boundary = time.monotonic_ns() // 1000 + self._delay_us()

        # zahodit cely pozde chunk - sync je dulezitejsi nez uplnost
        if mapped + chunk.duration_us < boundary - SNAP_US * 4:
            self._log("pozde chunk (%d us) - zahazuji" % (boundary - mapped))
            return

        if mapped > boundary + SNAP_US:
            # zacina v budoucnu - dosileni az na jeho cas (one-shot)
            silence_us = mapped - boundary
            if silence_us > 60_000_000:
                # nesmyslne lead = rozbity casovy filtr - zahodit chunk
                # a pockat na konvergenci (diagnostika)
                self._log("ABNORMALNI lead %d us (mapped=%d boundary=%d "
                          "server_ts=%d offset=%s) - chunk zahazen"
                          % (silence_us, mapped, boundary, chunk.server_ts_us,
                             self._client._filter.offset))
                return
            if silence_us > 50_000:
                self._log("lead %d us - dosileni" % silence_us)
            frames = min(int(silence_us * RATE // 1_000_000), 48000 * 5)
            self._write_silence(frames)
        elif mapped < boundary - SNAP_US:
            # pozde - osekame prefix (one-shot), max 0.5 s
            late_us = boundary - mapped
            drop = min(int(late_us * RATE // 1_000_000), chunk_frames,
                       RATE // 2)
            self._log("snap: drop %d snimku (%d us pozde)" % (drop, late_us))
            if drop >= chunk_frames:
                return
            chunk = self._slice(chunk, drop)
        self._write_corrected(chunk)

    def _write_corrected(self, chunk) -> None:
        """Mkkorekce dle spec: drop/dup N snimku, deadband 100 us, cap 0.5 %."""
        frames = chunk.frames
        boundary = time.monotonic_ns() // 1000 + self._delay_us()
        mapped = self._client.map_playout_local(chunk.server_ts_us)
        error_us = mapped - boundary
        if abs(error_us) > 100_000:
            # velka odchylka - one-shot snap (spec: vzacna snap korekce)
            self._log("snap: err=%d us" % error_us)
            if error_us > 0:
                silence_us = min(error_us, 5_000_000)
                self._write_silence(int(silence_us * RATE // 1_000_000))
                return
            drop = min(int(-error_us * RATE // 1_000_000), frames, RATE // 2)
            if drop >= frames:
                return
            chunk = self._slice(chunk, drop)
            self._write_payload(chunk.payload)
            return
        if abs(error_us) > DEADBAND_US:
            step = max(1, round(CORRECT_STEP_US * RATE / 1_000_000))
            cap = max(1, int(frames * MAX_CORRECT_FRAC))
            n = min(step, cap)
            if error_us > 0:
                # timeline bezi pred zarizenim -> zarizeni by hralo prilis brzy,
                # zpomtime duplikaci hranicniho snimku
                payload = chunk.payload[:BYTES_PER_FRAME] * n + chunk.payload
                self._log("dup %d (err=%d us)" % (n, error_us))
                self._write_payload(payload)
                return
            # zarizeni zatecilo - drop N snimku
            self._log("drop %d (err=%d us)" % (n, error_us))
            chunk = self._slice(chunk, n)
        self._write_payload(chunk.payload)

    # --- nizkourovenne pomocniky -----------------------------------------------

    @staticmethod
    def _slice(chunk, frames: int):
        from . import protocol  # noqa: PLC0415
        skip_bytes = frames * BYTES_PER_FRAME
        return protocol.AudioChunk(chunk.server_ts_us + frames * 1_000_000 // RATE,
                                   chunk.send_ahead_us, chunk.payload[skip_bytes:])

    RAMP_FRAMES = RATE * RAMP_MS // 1000  # delka rampy gainu ve snemcich

    def _write_payload(self, payload: bytes) -> None:
        """Zapise payload s rampou gainu (cilym k target gainu za RAMP_MS)."""
        pos = 0
        total = len(payload)
        if total % BYTES_PER_FRAME:
            # server musi posilat cela snimky; korunek zahodime a zalogujeme
            self._log("payload %d B neni cela snimka - orezavam" % total)
            total -= total % BYTES_PER_FRAME
        while pos < total and self._running and self._active:
            with self._lock:
                target, gain = self._target_gain, self._gain
            n = min(WRITE_SLICE_FRAMES * BYTES_PER_FRAME, total - pos)
            slice_bytes = payload[pos:pos + n]
            pos += n
            slice_frames = n // BYTES_PER_FRAME
            if self._mirror is not None:
                self._mirror.feed_timeline(
                    self._client.map_local_to_server(time.monotonic_ns()
                                                     // 1000), slice_bytes)
            if gain != target:
                new_gain = gain + (target - gain) * (slice_frames / self.RAMP_FRAMES)
                # presahlo cil -> dosazeno
                if (new_gain - target) * (target - gain) >= 0:
                    new_gain = target
                gain = new_gain
                self._gain = gain
                slice_bytes = audioop.mul(slice_bytes, CHANNELS, gain)
            self._write_blocking(slice_bytes)

    def _write_blocking(self, data: bytes) -> None:
        view = (ctypes.c_char * len(data)).from_buffer_copy(data)
        frames = len(data) // BYTES_PER_FRAME
        offset = 0
        while frames > 0:
            if not self._running or not self._active:
                # stop signal - nevratime se do writei; close dela engine
                # vlakno (koncurrentni close/write = ALSA kernel race)
                return
            rc = lib.snd_pcm_writei(self._pcm, ctypes.byref(view, offset), frames)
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
                    raise AlsaError("writei=%d" % rc)
                continue
            offset += rc * BYTES_PER_FRAME
            frames -= rc

    def _write_silence(self, frames: int) -> None:
        silence = b"\x00" * (frames * BYTES_PER_FRAME)
        while frames > 0 and self._running and self._active:
            n = min(frames, WRITE_SLICE_FRAMES)
            self._write_blocking(silence[:n * BYTES_PER_FRAME])
            if self._mirror is not None:
                self._mirror.feed_timeline(
                    self._client.map_local_to_server(time.monotonic_ns()
                                                     // 1000),
                    silence[:n * BYTES_PER_FRAME])
            frames -= n
