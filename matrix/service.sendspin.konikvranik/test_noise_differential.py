#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Diferencialni test Noise vrstvy proti noiseprotocol (pure-python Noise
# knihovna, kterou pouziva aiosendspin = MA server). Bezi mimo Kodi:
#   python3 test_noise_differential.py
# Vyzaduje: pip install noiseprotocol cryptography (jen na testovacim stroji!)
#
# Odhalil tri odchylky noiseprotocol 0.3.1 od Noise rev.34 (a tim i od textu
# Sendspin spec), kterym nase implementace nasloucha (viz noise_channel.py):
#  1) pre-message staticke klice se mixuji do h (initiator, pak responder)
#  2) po e tokenu v psk handshake se dela i MixKey(e.public)
#  3) psk token = HKDF 3 vystupy (ck, temp_h, temp_k); MixHash(temp_h)
#  4) EncryptAndHash mixuje ciphertext (ne plaintext) do h
#  5) nonce = 4x 0x00 prefix + LE64 citac (ne 0xffffffff prefix)

import json
import os
import sys
import threading
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))

from noise.connection import NoiseConnection, Keypair  # noqa: E402

from sendspin.noise_channel import (  # noqa: E402
    SENTINEL_PSK, Identity, NoiseChannel, b64url_encode, b64url_decode,
    psk_id_for)


class FakeWS:
    def __init__(self):
        self.c2s, self.s2c = [], []
        self.lock = threading.Condition()

    def send(self, data):
        with self.lock:
            self.c2s.append(data)
            self.lock.notify_all()

    def send_binary(self, data):
        self.send(data)

    def recv(self):
        with self.lock:
            import time
            t0 = time.monotonic()
            while not self.s2c:
                if time.monotonic() - t0 > 5:
                    raise TimeoutError("client recv timeout")
                self.lock.wait(0.2)
            return self.s2c.pop(0)

    def server_send_text(self, data):
        with self.lock:
            self.s2c.append(data)
            self.lock.notify_all()

    def server_recv(self):
        with self.lock:
            import time
            t0 = time.monotonic()
            while not self.c2s:
                if time.monotonic() - t0 > 5:
                    raise TimeoutError("server recv timeout")
                self.lock.wait(0.2)
            return self.c2s.pop(0)


def main():
    server_priv = os.urandom(32)
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    server_pub = (X25519PrivateKey.from_private_bytes(server_priv)
                  .public_key().public_bytes_raw())

    ws = FakeWS()
    identity = Identity.load_or_create("/tmp/sendspin-test-identity")
    server_err = {}

    def server_thread():
        try:
            conn = NoiseConnection.from_name(b"Noise_KKpsk2_25519_ChaChaPoly_SHA256")
            conn.set_as_initiator()
            conn.set_keypair_from_private_bytes(Keypair.STATIC, server_priv)
            conn.set_keypair_from_public_bytes(Keypair.REMOTE_STATIC, identity.public)
            conn.set_psks(psks=[SENTINEL_PSK])
            client_init_text = ws.server_recv()
            server_init_text = json.dumps(
                {"type": "server/init",
                 "payload": {"server_id": b64url_encode(server_pub), "version": 1}},
                separators=(",", ":"))
            conn.set_prologue(client_init_text.encode() + server_init_text.encode())
            conn.start_handshake()
            ws.server_send_text(server_init_text)
            msg1_pt = json.dumps({"psk_id": psk_id_for(SENTINEL_PSK),
                                  "psk_category": "sn"},
                                 separators=(",", ":")).encode()
            msg1_ct = bytes(conn.write_message(msg1_pt))
            ws.server_send_text(json.dumps(
                {"type": "noise/handshake",
                 "payload": {"data": b64url_encode(msg1_ct)}},
                separators=(",", ":")))
            msg2_env = json.loads(ws.server_recv())
            msg2_pt = bytes(conn.read_message(b64url_decode(msg2_env["payload"]["data"])))
            assert msg2_pt == b"{}", msg2_pt
            echo = bytes(conn.encrypt(b"\x00" + json.dumps(
                {"type": "server/hello", "payload": {"name": "test"}},
                separators=(",", ":")).encode()))
            with ws.lock:
                ws.s2c.append(echo)
                ws.lock.notify_all()
            inbound = ws.server_recv()
            assert b"client/hello" in bytes(conn.decrypt(bytes(inbound)))
        except Exception:
            server_err["tb"] = traceback.format_exc()

    st = threading.Thread(target=server_thread, daemon=True)
    st.start()
    ch = NoiseChannel.handshake(ws, identity, [SENTINEL_PSK])
    ch.send_json("client/hello", {"name": "test-klient"})
    mtype, body = ch.recv()
    assert mtype == 0 and b"server/hello" in body
    st.join(timeout=3)
    if server_err:
        print("SERVER ERROR:\n" + server_err["tb"])
        sys.exit(1)
    print("=== NOISE DIFFERENTIAL TEST OK ===")


if __name__ == "__main__":
    main()
