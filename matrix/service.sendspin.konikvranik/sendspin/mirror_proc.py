# SPDX-License-Identifier: GPL-3.0-or-later
#
# Mirror HTTP server jako SAMOSTATNY PROCESS (ring PCM v RAM, timeline
# domena byte44 = song 0 - viz mirror.py). Proc proces: xbmc python
# binding (seekTime apod.) drzi GIL addonu, dokud Kodi ceka na mirror
# data - mirror ve stejnem Pythonu by se zablokoval sam se sebou
# (3x 21 s, 4. 11. 2026).
#
# UDP rizeni (127.0.0.1:8378):
#   b'F' + <Q ts_us> + <pcm>   feed chunku (mirror timeline)
#   b'A' + <q pos_ms (-1 prov.)> set_timeline_base
#   b'E' + <B 0/1>             set_extend_enabled
#   b'S'                       shutdown
# GET /edge vraci pozici skladby [ms] na hrane dat (bridge seek clamp).

from __future__ import annotations

import os
import signal
import socket
import struct
import threading
import time

from mirror import PCMMirror

UDP_PORT = 8378
HTTP_PORT = 8377
PID_PATH = "/tmp/sendspin_mirror.pid"


def _kill_stale(log) -> None:
    """Zabi predchozi mirror proces (pidfile) - preziva restart Kodi
    (start_new_session) a drzel by porty (stalo se 4. 11. 12:07)."""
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
        log("staly mirror proces %d ukoncen" % old)
    except (OSError, ValueError):
        pass


LOG_CAP_BYTES = 1_000_000  # /tmp je tmpfs (RAM) - cap proti odchylka-stormum


def main() -> None:
    logf = open("/tmp/sendspin_mirror.log", "a", buffering=1)

    def log(msg: str) -> None:
        # jednoduchy cap: pri prekroceni 1 MB cely vymazat (start nove episy)
        if logf.tell() > LOG_CAP_BYTES:
            logf.seek(0)
            logf.truncate()
        logf.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))

    _kill_stale(log)
    mirror = PCMMirror(port=HTTP_PORT, log=log)
    mirror.start()
    if not mirror._running:
        log("FATAL: HTTP 8377 se nepodarilo otevrit - koncim")
        return
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    log("=== mirror_proc (http ring) start pid %d ===" % os.getpid())

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # vetsi RCVBUF: reader vlakno v Kodi muze GILem zamrzet - bez nej se
    # mirror feed ztraci jiz v kernelu (vizualizer trpi, audio ne)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    except OSError:
        pass
    sock.bind(("127.0.0.1", UDP_PORT))
    sock.settimeout(0.2)

    def ticker() -> None:
        # POZOR na rodice: kdyz Kodi umre bez stop() (systemctl), self-
        # terminate, at nedorazi porty
        while True:
            if os.getppid() == 1:
                log("rodic (Kodi) zmizel - koncim")
                os._exit(0)
            mirror.extend_silence()
            time.sleep(0.1)

    threading.Thread(target=ticker, daemon=True).start()

    try:
        last_seq = 0
        while True:
            try:
                dg, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            if len(dg) < 9:
                continue
            # LAYOUT: [<Q seq>][<B kind>][<payload>] - seq NA ZACATKU
            seq = struct.unpack_from("<Q", dg, 0)[0]
            # SEQ GUARD (viz audio_proc): stale feed neodcestuje re-anchor
            if seq <= last_seq:
                continue
            last_seq = seq
            kind = dg[8:9]
            if kind == b"F" and len(dg) > 17:
                ts = struct.unpack_from("<Q", dg, 9)[0]
                mirror.feed_timeline(ts, dg[17:])
            elif kind == b"A" and len(dg) >= 17:
                pos = struct.unpack_from("<q", dg, 9)[0]
                mirror.set_timeline_base(None if pos < 0 else pos)
            elif kind == b"E" and len(dg) >= 10:
                mirror.set_extend_enabled(dg[9] != 0)
            elif kind == b"S":
                return
    finally:
        try:
            os.unlink(PID_PATH)
        except OSError:
            pass


if __name__ == "__main__":
    main()
