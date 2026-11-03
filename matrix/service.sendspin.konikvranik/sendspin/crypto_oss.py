# SPDX-License-Identifier: GPL-3.0-or-later
#
# Kryptograficke primitivy pro Noise KKpsk2 pres ctypes na systemovy
# libcrypto (OpenSSL 3). Proc ne python-cryptography: jeji _rust PyO3
# modul nejde inicializovat v procesu Kodi podruhe (jiny addon ho uz
# nacetl; "may only be initialized once per interpreter process").
# libcrypto.so.3 je vsude a je nativne rychly (transport ~190 kB/s).
#
# - X25519: raw privatni klic -> raw verejny klic, DH (EVP_PKEY_derive)
# - ChaCha20-Poly1305 AEAD: one-shot sifrovani/dekodovani s 96bit nonce
#   ve tvaru noiseprotocol (4x 0x00 prefix + LE64 citac), AAD optional

from __future__ import annotations

import ctypes

NID_X25519 = 1034
EVP_CTRL_AEAD_SET_IVLEN = 0x9
EVP_CTRL_AEAD_GET_TAG = 0x10
EVP_CTRL_AEAD_SET_TAG = 0x11
TAG_LEN = 16
NONCE_LEN = 12

lib = ctypes.CDLL("libcrypto.so.3")
_c = ctypes.c_char_p
_i = ctypes.c_int
_ull = ctypes.c_ulonglong

lib.EVP_PKEY_new_raw_private_key.restype = ctypes.c_void_p
lib.EVP_PKEY_new_raw_private_key.argtypes = (_i, ctypes.c_void_p, _c, _i)
lib.EVP_PKEY_new_raw_public_key.restype = ctypes.c_void_p
lib.EVP_PKEY_new_raw_public_key.argtypes = (_i, ctypes.c_void_p, _c, _i)
lib.EVP_PKEY_get_raw_public_key.restype = _i
lib.EVP_PKEY_get_raw_public_key.argtypes = (ctypes.c_void_p, _c, ctypes.POINTER(_i))
lib.EVP_PKEY_free.argtypes = (ctypes.c_void_p,)
lib.EVP_PKEY_CTX_new.restype = ctypes.c_void_p
lib.EVP_PKEY_CTX_new.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
lib.EVP_PKEY_CTX_free.argtypes = (ctypes.c_void_p,)
lib.EVP_PKEY_derive_init.argtypes = (ctypes.c_void_p,)
lib.EVP_PKEY_derive_set_peer.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
lib.EVP_PKEY_derive.argtypes = (ctypes.c_void_p, _c, ctypes.POINTER(ctypes.c_size_t))
lib.EVP_chacha20_poly1305.restype = ctypes.c_void_p
lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
lib.EVP_CIPHER_CTX_free.argtypes = (ctypes.c_void_p,)
lib.EVP_EncryptInit_ex.restype = _i
lib.EVP_EncryptInit_ex.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                   _c, _c)
lib.EVP_EncryptUpdate.restype = _i
lib.EVP_EncryptUpdate.argtypes = (ctypes.c_void_p, _c, ctypes.POINTER(_i), _c, _i)
lib.EVP_EncryptFinal_ex.restype = _i
lib.EVP_EncryptFinal_ex.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_i))
lib.EVP_CIPHER_CTX_ctrl.restype = _i
lib.EVP_CIPHER_CTX_ctrl.argtypes = (ctypes.c_void_p, _i, _i, ctypes.c_void_p)
lib.EVP_DecryptInit_ex.restype = _i
lib.EVP_DecryptInit_ex.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                   _c, _c)
lib.EVP_DecryptUpdate.restype = _i
lib.EVP_DecryptUpdate.argtypes = (ctypes.c_void_p, _c, ctypes.POINTER(_i), _c, _i)
lib.EVP_DecryptFinal_ex.restype = _i
lib.EVP_DecryptFinal_ex.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_i))


class CryptoError(Exception):
    pass


def x25519_public_from_private(private: bytes) -> bytes:
    """Raw privatni X25519 klic (32 B) -> raw verejny klic (32 B)."""
    pkey = lib.EVP_PKEY_new_raw_private_key(NID_X25519, None, private, 32)
    if not pkey:
        raise CryptoError("EVP_PKEY_new_raw_private_key failed")
    try:
        buf = ctypes.create_string_buffer(32)
        outlen = _i(32)
        if lib.EVP_PKEY_get_raw_public_key(pkey, buf, ctypes.byref(outlen)) != 1:
            raise CryptoError("EVP_PKEY_get_raw_public_key failed")
        return buf.raw[:outlen.value]
    finally:
        lib.EVP_PKEY_free(pkey)


def x25519_dh(private: bytes, peer_public: bytes) -> bytes:
    """Diffie-Hellman: privatni klic + peer verejny -> sdileny secret (32 B)."""
    pkey = lib.EVP_PKEY_new_raw_private_key(NID_X25519, None, private, 32)
    if not pkey:
        raise CryptoError("new_raw_private_key failed")
    peer = lib.EVP_PKEY_new_raw_public_key(NID_X25519, None, peer_public, 32)
    if not peer:
        lib.EVP_PKEY_free(pkey)
        raise CryptoError("new_raw_public_key failed")
    try:
        ctx = lib.EVP_PKEY_CTX_new(pkey, None)
        if not ctx:
            raise CryptoError("EVP_PKEY_CTX_new failed")
        try:
            if lib.EVP_PKEY_derive_init(ctx) != 1:
                raise CryptoError("derive_init failed")
            if lib.EVP_PKEY_derive_set_peer(ctx, peer) != 1:
                raise CryptoError("derive_set_peer failed")
            out = ctypes.create_string_buffer(32)
            outlen = ctypes.c_size_t(32)
            if lib.EVP_PKEY_derive(ctx, out, ctypes.byref(outlen)) != 1:
                raise CryptoError("derive failed")
            return out.raw[:outlen.value]
        finally:
            lib.EVP_PKEY_CTX_free(ctx)
    finally:
        lib.EVP_PKEY_free(pkey)
        lib.EVP_PKEY_free(peer)


def _nonce(counter: int) -> bytes:
    """Nonce 96-bit: prefix + LE64 citac zpravy.

    POZOR: prefix je 0x00000000 (ne 0xffffffff dle Noise rev.34) - musi
    sedet s noiseprotocol 0.3.1, kterou pouziva aiosendspin/MA server.
    """
    return b"\x00\x00\x00\x00" + counter.to_bytes(8, "little")


def chacha20poly1305_encrypt(key: bytes, nonce_counter: int, ad: bytes,
                             plaintext: bytes) -> bytes:
    """AEAD sifrovani; vraci ct||tag."""
    cipher = lib.EVP_chacha20_poly1305()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise CryptoError("ctx_new failed")
    try:
        if lib.EVP_EncryptInit_ex(ctx, cipher, None, None, None) != 1:
            raise CryptoError("init1 failed")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_AEAD_SET_IVLEN, NONCE_LEN,
                                   None) != 1:
            raise CryptoError("ivlen failed")
        n = _nonce(nonce_counter)
        if lib.EVP_EncryptInit_ex(ctx, None, None, key, n) != 1:
            raise CryptoError("init2 failed")
        # AAD (muze byt prazdny - jeden pruchod, i pro len=0 je update OK)
        adlen = _i(0)
        if lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(adlen), ad,
                                 len(ad)) != 1:
            raise CryptoError("aad update failed")
        out = ctypes.create_string_buffer(len(plaintext) + TAG_LEN)
        outlen = _i(0)
        if plaintext:
            if lib.EVP_EncryptUpdate(ctx, out, ctypes.byref(outlen), plaintext,
                                     len(plaintext)) != 1:
                raise CryptoError("encrypt update failed")
        finlen = _i(0)
        if lib.EVP_EncryptFinal_ex(ctx, ctypes.byref(out, outlen.value),
                                   ctypes.byref(finlen)) != 1:
            raise CryptoError("encrypt final failed")
        total = outlen.value + finlen.value
        tag = ctypes.create_string_buffer(TAG_LEN)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_AEAD_GET_TAG, TAG_LEN,
                                   tag) != 1:
            raise CryptoError("get tag failed")
        return out.raw[:total] + tag.raw[:TAG_LEN]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def chacha20poly1305_decrypt(key: bytes, nonce_counter: int, ad: bytes,
                             ciphertext: bytes) -> bytes:
    """AEAD dekodovani ct||tag; InvalidTag -> CryptoError."""
    if len(ciphertext) < TAG_LEN:
        raise CryptoError("ct kratke")
    ct, tag = ciphertext[:-TAG_LEN], ciphertext[-TAG_LEN:]
    cipher = lib.EVP_chacha20_poly1305()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise CryptoError("ctx_new failed")
    try:
        if lib.EVP_DecryptInit_ex(ctx, cipher, None, None, None) != 1:
            raise CryptoError("init1 failed")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_AEAD_SET_IVLEN, NONCE_LEN,
                                   None) != 1:
            raise CryptoError("ivlen failed")
        n = _nonce(nonce_counter)
        if lib.EVP_DecryptInit_ex(ctx, None, None, key, n) != 1:
            raise CryptoError("init2 failed")
        adlen = _i(0)
        if lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(adlen), ad, len(ad)) != 1:
            raise CryptoError("aad update failed")
        out = ctypes.create_string_buffer(len(ct) + 16)
        outlen = _i(0)
        if ct:
            if lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(outlen), ct,
                                     len(ct)) != 1:
                raise CryptoError("decrypt update failed")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_AEAD_SET_TAG, TAG_LEN, tag) != 1:
            raise CryptoError("set tag failed")
        finlen = _i(0)
        if lib.EVP_DecryptFinal_ex(ctx, ctypes.byref(out, outlen.value),
                                   ctypes.byref(finlen)) != 1:
            raise CryptoError("AEAD tag mismatch")
        total = outlen.value + finlen.value
        return out.raw[:total]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)
