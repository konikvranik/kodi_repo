# SPDX-License-Identifier: GPL-3.0-or-later
#
# Proxy k mirror_proc.py (mirror HTTP server v samostatnem procesu - viz
# mirror_proc hlavicka proc GIL Kodi vadi). API kompatibilni s PCMMirror
# tam, kde ho bridge/audio/dummy pouzivaji: feed_timeline,
# set_timeline_base, set_extend_enabled, extend_silence (no-op - ticker
# bezi v procesu), stop, url. Vsechna volani NEBLOKUJI (UDP sendto).

from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys
import threading

UDP_PORT = 8378


class MirrorProxy:
    """Ridi mirror proces (HTTP ring v mirror_proc) po UDP."""

    def __init__(self, log=None):
        self._log = log or (lambda msg: None)
        self._seq = 0
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setblocking(False)
        self._sock.connect(("127.0.0.1", UDP_PORT))
        addon_dir = os.path.dirname(os.path.abspath(__file__))
        # bez -I: mirror_proc dela 'from mirror import PCMMirror' a musi
        # mit adresar skriptu na sys.path
        self._proc = subprocess.Popen(
            [sys.executable, os.path.join(addon_dir, "mirror_proc.py")],
            cwd=addon_dir, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self._log("mirror proces spusten (pid %d)" % self._proc.pid)

    def _send(self, dg: bytes) -> None:
        # SEQ GUARD (viz audio_proxy._send): kernel bufferuje feed;
        # set_timeline_base (re-anchor po seeku) musi ucinkovat okamzite
        with self._lock:
            self._seq += 1
            try:
                self._sock.send(struct.pack("<Q", self._seq) + dg)
            except (OSError, BlockingIOError):
                pass  # proces mrtev / buffer plny - vizualizer trpi, audio ne

    # --- API kompatibilni s PCMMirror -------------------------------------

    def feed_timeline(self, server_ts_us: int, data: bytes) -> None:
        self._send(b"F" + struct.pack("<Q", server_ts_us) + data)

    def set_timeline_base(self, song_pos_ms) -> None:
        pos = -1 if song_pos_ms is None else int(song_pos_ms)
        self._send(b"A" + struct.pack("<q", pos))

    def set_extend_enabled(self, enabled: bool) -> None:
        self._send(b"E" + bytes([1 if enabled else 0]))

    def extend_silence(self) -> None:
        pass  # tail udrzuje ticker v mirror procesu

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
