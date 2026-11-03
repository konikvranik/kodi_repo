# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sendspin spojeni: Noise "Noise_KKpsk2_25519_ChaChaPoly_SHA256" handshake
# a transport nad sync WebSocketem (websocket-client, thread model Kodi).
#
# Implementace primo dle Noise spec rev.34 + Sendspin spec v1 (connection.md):
# server = Noise iniciator, klient = responder; staticke klice jsou
# predzname (client_id/server_id = base64url verejne klice), PSK se mixuje
# na konci zpravy 2 (psk2). Vzorek zprav (staticy predzname, 2 zpravy):
#   msg1 (server): e, es            -> payload {psk_id, psk_category}
#   msg2 (klient): e, ee, psk2      -> payload "{}"
# Potom Split: k1 = server->klient (nas recv), k2 = klient->server (nas send),
# citace zprav v 96bit nonce (0xffffffff prefix + LE64).
#
# Kryptograficke primitivy: ctypes na systemovy libcrypto (crypto_oss.py) -
# python-cryptography v procesu Kodi nefunguje (PyO3 subinterpreter konflikt:
# _rust.abi3.so lze v jednom procesu inicializovat jen jednou).
# Prologue = konkatenace presnych textu client/init a server/init
# (stejne jako aiosendspin driver.py).

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os

from .crypto_oss import (CryptoError, chacha20poly1305_decrypt,
                         chacha20poly1305_encrypt, x25519_dh,
                         x25519_public_from_private)

SENTINEL_PSK = hashlib.sha256(b"sendspin-sentinel-psk-v1").digest()
PSK_ID_LABEL = b"sendspin-psk-id-v1"
SUITES = ("25519_ChaChaPoly_SHA256", "25519_AESGCM_SHA256")
PROTOCOL_VERSION = 1

NOISE_NAME = ("Noise_KKpsk2_%s" % SUITES[0]).encode("ascii")

MSG_TYPE_JSON_BODY = 0
MSG_TYPE_FRAGMENT = 1
FRAG_FLAG_LAST = 0x01
FRAG_FLAG_FIRST = 0x02
MAX_TRANSPORT_PLAINTEXT = 65535 - 16  # noise limit minus AEAD tag
MAX_REASSEMBLED = 8 * 1024 * 1024


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * ((-len(value)) % 4))


def psk_id_for(psk: bytes) -> str:
    return b64url_encode(hashlib.sha256(PSK_ID_LABEL + psk).digest())


def _hkdf2(chaining_key: bytes, ikm: bytes) -> tuple[bytes, bytes]:
    """Noise HKDF (HMAC-SHA256, salt=chaining_key) se dvema vystupy."""
    temp = hmac.new(chaining_key, ikm, hashlib.sha256).digest()
    out1 = hmac.new(temp, b"\x01", hashlib.sha256).digest()
    out2 = hmac.new(temp, out1 + b"\x02", hashlib.sha256).digest()
    return out1, out2


def _hkdf3(chaining_key: bytes, ikm: bytes) -> tuple[bytes, bytes, bytes]:
    """Tri-vystupova variant pro psk token (noiseprotocol: ck, temp_h, temp_k)."""
    temp = hmac.new(chaining_key, ikm, hashlib.sha256).digest()
    out1 = hmac.new(temp, b"\x01", hashlib.sha256).digest()
    out2 = hmac.new(temp, out1 + b"\x02", hashlib.sha256).digest()
    out3 = hmac.new(temp, out2 + b"\x03", hashlib.sha256).digest()
    return out1, out2, out3


class NoiseError(Exception):
    """Chyba handshake nebo transportu - spojeni je nutne zahodit."""


class Identity:
    """Stala identita klienta - X25519 par, client_id = b64url verejneho klice.

    Klic se generuje jednou a persistuje v userdata addonu; po smazani
    adresare addon_data vznikne nova identita = novy player v MA.
    """

    def __init__(self, private: bytes, public: bytes):
        self.private = private
        self.public = public
        self.client_id = b64url_encode(public)

    @classmethod
    def load_or_create(cls, storage_dir: str) -> "Identity":
        os.makedirs(storage_dir, exist_ok=True)
        path = os.path.join(storage_dir, "identity.json")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return cls(b64url_decode(data["private"]),
                       b64url_decode(data["public"]))
        private = os.urandom(32)
        identity = cls(private, x25519_public_from_private(private))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"private": b64url_encode(private),
                       "public": b64url_encode(identity.public)}, f)
        return identity


class _CipherState:
    """Noise CipherState - klic + citac, AEAD chacha20poly1305."""

    def __init__(self, key: bytes):
        self.key = key
        self.nonce = 0

    def encrypt(self, ad: bytes, plaintext: bytes) -> bytes:
        ct = chacha20poly1305_encrypt(self.key, self.nonce, ad, plaintext)
        self.nonce += 1
        return ct

    def decrypt(self, ad: bytes, ciphertext: bytes) -> bytes:
        pt = chacha20poly1305_decrypt(self.key, self.nonce, ad, ciphertext)
        self.nonce += 1
        return pt


class NoiseChannel:
    """Post-handshake sifrovany kanal nad otevrenym WebSocketem.

    JSON zpravy: binarni WS zprava, plaintext[0]=0 + UTF-8 JSON
    {"type": str, "payload": {...}}. Roli-specificke binarni zpravy
    (audio typ 4, visualizer 16-23) vracime volajicimu jako (type, body).
    """

    def __init__(self, ws, recv_key: bytes, send_key: bytes):
        self._ws = ws
        # Split: k1 = initiator->responder = server->klient (recv),
        # k2 = responder->initiator = klient->server (send)
        self._recv_cs = _CipherState(recv_key)
        self._send_cs = _CipherState(send_key)
        self._reasm: bytearray | None = None
        self._reasm_type: int | None = None

    # --- handshake -------------------------------------------------------

    @classmethod
    def handshake(cls, ws, identity: Identity, psks: list[bytes]) -> "NoiseChannel":
        """Provede cely cleartext handshake; vrati transportni kanal.

        psks = kandidati na PSK; Sentinel PSK musi byt v seznamu vzdy.

        IMPLEMENTACNI POZNAMKA - dohoda s realnym serverem (aiosendspin =
        noiseprotocol 0.3.1) vyzaduje STARE Noise chovani, ktere se lisi od
        rev.34 specifikace (a proto i od textu Sendspin spec):
         - pre-message staticke klice se mixuji do h (initiator pak responder)
         - po e tokenu v psk handshake se dela i MixKey(e.public)
         - psk token = HKDF o 3 vystupech: ck, temp_h, temp_k;
           MixHash(temp_h) (ne psk!), InitializeKey(temp_k)
         - EncryptAndHash mixuje CIPHERTEXT do h (ne plaintext)
        Diferencialne overeno proti noiseprotocol initiatorovi (stejna
        knihovna jako v MA serveru) - viz testovaci skript v git historii.
        """
        h = hashlib.sha256(NOISE_NAME).digest()  # name > HASHLEN -> h = HASH(name)
        ck = h  # ck zustava = hash(name) az do prvniho MixKey; mix_hash meni jen h

        # 1) client/init - deterministicky compact JSON (text vstupuje do prologue)
        init = json.dumps({"type": "client/init",
                           "payload": {"client_id": identity.client_id,
                                       "version": PROTOCOL_VERSION,
                                       "suite": SUITES[0]}},
                          separators=(",", ":"))
        ws.send(init)

        # 2) server/init + noise/handshake msg1 (server je noise iniciator)
        def _recv_json() -> tuple[str, dict]:
            data = ws.recv()
            if not isinstance(data, str):
                raise NoiseError("cekal jsem text (JSON) v handshake")
            return data, json.loads(data)

        # PROLOGUE MUSI BYT PRESNY RAW TEXT server/init jak prisel
        server_init_text, server_init = _recv_json()
        if server_init.get("type") == "server/error":
            raise NoiseError("server odmitl init: %s" % (server_init.get("payload"),))
        if server_init.get("type") != "server/init":
            raise NoiseError("cekal jsem server/init: %s" % (server_init.get("type"),))
        init_payload = server_init.get("payload", {})
        server_id = init_payload.get("server_id", "")
        if init_payload.get("version") != PROTOCOL_VERSION:
            raise NoiseError("nepodporovana verze serveru: %s"
                             % (init_payload.get("version"),))
        _msg1_text, msg1_env = _recv_json()
        if msg1_env.get("type") != "noise/handshake":
            raise NoiseError("cekal jsem noise/handshake msg1")
        server_static_pub = b64url_decode(server_id)
        if len(server_static_pub) != 32:
            raise NoiseError("spatny server_id")

        # h = HASH(name) + prologue + pre-message statics (initiator, responder)
        h = hashlib.sha256(h + init.encode("utf-8")
                           + server_init_text.encode("utf-8")).digest()
        h = hashlib.sha256(h + server_static_pub).digest()
        h = hashlib.sha256(h + identity.public).digest()

        # msg1 [e, es, ss]: e(32) + ct(payload)
        msg1 = b64url_decode(msg1_env["payload"]["data"])
        if len(msg1) < 33:
            raise NoiseError("msg1 kratka")
        e_server, msg1_ct = msg1[:32], msg1[32:]
        h = hashlib.sha256(h + e_server).digest()          # e: MixHash
        ck, key = _hkdf2(ck, e_server)                     # e: MixKey (psk quirk)
        ck, key = _hkdf2(ck, x25519_dh(identity.private, e_server))      # es
        ck, key = _hkdf2(ck, x25519_dh(identity.private, server_static_pub))  # ss
        try:
            msg1_pt = chacha20poly1305_decrypt(key, 0, h, msg1_ct)
        except CryptoError as exc:
            raise NoiseError("msg1 AEAD fail: %s" % exc)
        h = hashlib.sha256(h + msg1_ct).digest()           # EncryptAndHash mixuje ct
        msg1_payload = json.loads(msg1_pt.decode("utf-8"))
        want_id = msg1_payload.get("psk_id", "")
        psk = next((p for p in psks if psk_id_for(p) == want_id), None)
        if psk is None:
            # lookup miss = silent failure (zavrit bez chybove hlasky)
            raise NoiseError("neznamy psk_id %s" % want_id[:8])

        # msg2 [e, ee, se, psk]: e(32) + ct("{}")
        e_client_priv = os.urandom(32)
        e_client_pub = x25519_public_from_private(e_client_priv)
        h = hashlib.sha256(h + e_client_pub).digest()      # e: MixHash
        ck, key = _hkdf2(ck, e_client_pub)                 # e: MixKey (psk quirk)
        ck, key = _hkdf2(ck, x25519_dh(e_client_priv, e_server))          # ee
        ck, key = _hkdf2(ck, x25519_dh(e_client_priv, server_static_pub))  # se
        ck, t_h, key = _hkdf3(ck, psk)                     # psk (3 vystupy!)
        h = hashlib.sha256(h + t_h).digest()
        msg2_ct = chacha20poly1305_encrypt(key, 0, h, b"{}")
        h = hashlib.sha256(h + msg2_ct).digest()
        msg2 = e_client_pub + msg2_ct
        ws.send(json.dumps({"type": "noise/handshake",
                            "payload": {"data": b64url_encode(msg2)}},
                           separators=(",", ":")))

        # Split: k1 = initiator->responder = server->klient (recv),
        # k2 = responder->initiator = klient->server (send)
        k1, k2 = _hkdf2(ck, b"")
        return cls(ws, k1, k2)

    # --- transport -------------------------------------------------------

    def send_json(self, mtype: str, payload: dict) -> None:
        body = json.dumps({"type": mtype, "payload": payload},
                          separators=(",", ":")).encode("utf-8")
        self._send_plain(b"\x00" + body)

    def recv(self) -> tuple[int, bytes]:
        """Vrati (binary_type, body) jedne dekodovane zpravy.

        JSON zprava: (0, bytes JSON). Fragmenty se reasembluji transparentne.
        """
        while True:
            raw = self._ws.recv()
            if isinstance(raw, str):
                raise NoiseError("textova zprava v transportnim modu: %r" % raw[:80])
            if not raw:
                raise NoiseError("prazdna zprava")
            try:
                plain = self._recv_cs.decrypt(b"", bytes(raw))
            except CryptoError as exc:
                raise NoiseError("transport AEAD fail: %s" % exc)
            if not plain:
                raise NoiseError("prazdny AEAD plaintext")
            mtype = plain[0]
            body = plain[1:]
            if mtype == MSG_TYPE_FRAGMENT:
                mtype, body = self._reassemble(body)
                if mtype is None:
                    continue
            return mtype, body

    def _reassemble(self, data: bytes) -> tuple[int | None, bytes]:
        flags = data[0]
        if flags & ~(FRAG_FLAG_LAST | FRAG_FLAG_FIRST):
            raise NoiseError("rezervovany fragment flag")
        first = bool(flags & FRAG_FLAG_FIRST)
        last = bool(flags & FRAG_FLAG_LAST)
        if first:
            if self._reasm is not None:
                raise NoiseError("druhy rozdelany fragment v letu")
            if len(data) < 2:
                raise NoiseError("first fragment bez orig_type")
            self._reasm = bytearray(data[2:])
            self._reasm_type = data[1]
            if self._reasm_type == MSG_TYPE_FRAGMENT:
                raise NoiseError("orig_type=1")
        else:
            if self._reasm is None:
                raise NoiseError("fragment bez zacatku")
            self._reasm.extend(data[1:])
        if len(self._reasm) > MAX_REASSEMBLED:
            raise NoiseError("pretekl reassembly buffer")
        if last:
            out_type, out = self._reasm_type, bytes(self._reasm)
            self._reasm = None
            self._reasm_type = None
            return out_type, out
        return None, b""

    def _send_plain(self, plain: bytes) -> None:
        # vetsi zprava nez noise limit -> fragmenty (jedna rozdelana v letu
        # na smer; prvni nese orig_type)
        if len(plain) <= MAX_TRANSPORT_PLAINTEXT:
            self._ws.send_binary(self._send_cs.encrypt(b"", plain))
            return
        body = plain[1:]
        orig_type = plain[0]
        chunk = MAX_TRANSPORT_PLAINTEXT - 3  # [1][flags][orig_type] + data
        total = len(body)
        offset = 0
        while offset < total:
            piece = body[offset:offset + chunk]
            offset += len(piece)
            flags = 0
            if offset - len(piece) == 0:
                flags |= FRAG_FLAG_FIRST
            if offset >= total:
                flags |= FRAG_FLAG_LAST
            if flags & FRAG_FLAG_FIRST:
                payload = bytes([MSG_TYPE_FRAGMENT, flags, orig_type]) + piece
            else:
                payload = bytes([MSG_TYPE_FRAGMENT, flags]) + piece
            self._ws.send_binary(self._send_cs.encrypt(b"", payload))

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass
