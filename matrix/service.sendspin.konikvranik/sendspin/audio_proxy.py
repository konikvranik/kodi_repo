# SPDX-License-Identifier: GPL-3.0-or-later
#
# Proxy k audio_proc.py (audio engine v samostatnem procesu - viz
# audio_proc hlavicka proc GIL Kodi vadi). API kompatibilni s AlsaOutput
# tam, kde ho bridge/service pouzivaji. Vsechny prikazy NEBLOKUJI (UDP),
# ackeba close_sync ceka na potvrzeni uvolneni device (bind 8380).

from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys
import threading
import time

UDP_PORT = 8379
ACK_PORT = 8380


class AudioProxy:
    """Ridi audio proces po UDP; API kompatibilni s AlsaOutput."""

    def __init__(self, device: str, initial_volume: int = 100,
                 initial_muted: bool = False, log=None):
        self._log = log or (lambda msg: None)
        self._device = device
        self._seq = 0
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setblocking(False)
        self._sock.connect(("127.0.0.1", UDP_PORT))
        self._ack = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._ack.bind(("127.0.0.1", ACK_PORT))
        self._ack.settimeout(0.1)
        addon_dir = os.path.dirname(os.path.abspath(__file__))
        # pocatecni gain pres argv (UDP 'V' hned po spawnu se ztrati -
        # proces jeste nebinduje port; 4. 11. 2026 hralo naplno)
        self._proc = subprocess.Popen(
            [sys.executable, os.path.join(addon_dir, "audio_proc.py"),
             "--volume", str(max(0, min(100, int(initial_volume)))),
             "--muted", "1" if initial_muted else "0"],
            cwd=addon_dir, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self._log("audio proces spusten (pid %d, volume %d)"
                  % (self._proc.pid, initial_volume))

    def _send(self, dg: bytes) -> None:
        # KAZDY datagram ma sekvencni cislo: kernel bufferuje ~20-28 s
        # feedu (SO_RCVBUF 4 MB proti GIL hladoveti) - bez seq by flush
        # odcestoval az za stary obsah a engine hral po seeku DESITKY
        # sekund pre-seek dat (4. 11. 17:25: flush 3 s po prikazu v logu
        # klienta, efektivne az +28.8 s). Lock: feed vola reader thread,
        # volume/flush bridge tick - seq musi rust priznacive.
        with self._lock:
            self._seq += 1
            try:
                self._sock.send(struct.pack("<Q", self._seq) + dg)
            except (OSError, BlockingIOError):
                pass

    # --- API kompatibilni s AlsaOutput ---------------------------------

    def apply_volume(self, volume: int, muted: bool) -> None:
        self._send(b"V" + bytes([max(0, min(100, int(volume))),
                                 1 if muted else 0]))

    def stream_started(self, fmt: dict, reset_anchor: bool = True) -> None:
        if fmt.get("codec") != "pcm" or fmt.get("sample_rate") != 48000:
            self._log("audio proces: neocekavany format %s" % fmt)
        # b'O' + <B reset> + device (device open; reset resi b'N' z readeru)
        self._send(b"O" + bytes([1 if reset_anchor else 0])
                   + self._device.encode())

    def reset_anchor(self) -> None:
        """Stream/start boundary z reader vlakna (v poradi feedu!):
        zahodit starou frontu + kotvit na prvnim novem chunku."""
        self._send(b"N")

    def stream_ended(self) -> None:
        self._send(b"C" + struct.pack("<Q", 0))

    def close_sync(self, timeout: float = 3.0) -> None:
        """Cekat, az proces SKUTECNE uvolni ALSA device (ack na 8380) -
        az pak smi bridge vratit audiodevice v guisettings (jinak Kodi
        AE narazi na EBUSY)."""
        self._ack.settimeout(max(0.1, timeout))
        self._send(b"C" + struct.pack("<Q", ACK_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self._ack.recvfrom(16)[0] == b"K":
                    return
            except socket.timeout:
                break
            except OSError:
                break
        self._log("audio ack timeout - device mizi uvolnit proces sam")

    def stop(self) -> None:
        try:
            self._send(b"S")
        except Exception:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=3)
        except Exception:
            pass

    # --- audio-specific API pro client ----------------------------------

    def feed(self, server_ts_us: int, pcm: bytes) -> None:
        self._send(b"F" + struct.pack("<Q", server_ts_us) + pcm)

    def time_update(self, measurement: int, max_error: int, t4: int) -> None:
        self._send(b"T" + struct.pack("<qqQ", int(measurement),
                                      int(max_error), int(t4)))

    def shift(self, delta_us: int) -> None:
        self._send(b"R" + struct.pack("<q", int(delta_us)))

    def flush(self, from_ts: int | None = None) -> None:
        # b'X' [<Q from_ts>] - from_ts = stream/clear s from_timestamp
        # (spec: zahodit jen chunky ts >= from_timestamp)
        if from_ts:
            self._send(b"X" + struct.pack("<Q", int(from_ts)))
        else:
            self._send(b"X")

    def set_delay(self, delay_ms: int) -> None:
        self._send(b"D" + bytes([max(0, min(5000, int(delay_ms)))]))
