# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sendspin zpravy - sestaveni a parsovani podle spec v1 (messaging.md +
# roles/player/v1.md + roles/metadata/v1.md + roles/controller/v1.md).
# JSON obalka je vsude {"type": str, "payload": {...}}; binarni zpravy
# nesou ID v prvnim bajtu (4-7 player, 16-23 visualizer).

from __future__ import annotations

import struct

PROTOCOL_VERSION = 1

# binarni ID
BIN_JSON = 0
BIN_AUDIO_CHUNK = 4
BIN_VISUALIZER_BASE = 16

# casove konstanty klienta (us); server je bere jako hint
DEFAULT_BUFFER_CAPACITY = 16 * 1024 * 1024
DEFAULT_REQUIRED_LEAD_MS = 2000
# min_buffer 1500 ms: mirror stream servíruje i BUDOUCÍ audio (lyrics
# offset 750 ms + rezerva), takze production hrana mirroru musi bejt
# dost daleko pred playoutem
DEFAULT_MIN_BUFFER_MS = 1500


def client_hello(name: str, *, output_delay_ms: int, volume_supported: bool,
                 buffer_capacity: int = DEFAULT_BUFFER_CAPACITY) -> dict:
    """Klient s rolemi player+metadata+controller; PCM-only (48k/16bit/stereo).

    Jeden format = server za nas resampluje 44.1k zdroje (spec: hrac ktery
    neumi prepinat formaty bez pauzy ma jedno rate/channels rict).
    Stavovy objekt player (output_delay apod.) posila az client/state,
    do hello nepatri jen player@v1_support.
    """
    return {
        "type": "client/hello",
        "payload": {
            "name": name[:64],
            "device_info": {
                "product_name": "Kodi",
                "manufacturer": "konikvranik",
                "software_version": PROTOCOL_VERSION,
            },
            "supported_roles": ["player@v1", "metadata@v1", "controller@v1"],
            "player@v1_support": {
                "supported_formats": [
                    {"codec": "pcm", "channels": 2, "sample_rate": 48000,
                     "bit_depth": 16},
                ],
                "buffer_capacity": buffer_capacity,
            },
            "supported_pair_methods": {"pairing_psk": {"locations": ["operator"]}},
            "unpaired_access": {"enabled": True},
        },
    }


def client_time(client_transmitted_us: int) -> dict:
    return {"type": "client/time",
            "payload": {"client_transmitted": client_transmitted_us}}


def client_state(*, available: bool, volume: int | None = None,
                 muted: bool = False, output_delay_ms: int = 0,
                 volume_supported: bool = True) -> dict:
    player: dict = {
        "output_delay_ms": output_delay_ms,
        "required_lead_time_ms": DEFAULT_REQUIRED_LEAD_MS,
        "min_buffer_ms": DEFAULT_MIN_BUFFER_MS,
        "supported_commands": ["set_output_delay"]
        + (["volume", "mute"] if volume_supported else []),
        "format": {"codec": "pcm", "channels": 2, "sample_rate": 48000,
                   "bit_depth": 16},
    }
    if volume_supported:
        player["volume"] = int(volume)
        player["muted"] = bool(muted)
    return {"type": "client/state",
            "payload": {"available": available, "player": player}}


def controller_command(command: str, **kwargs) -> dict:
    payload = {"command": command}
    payload.update(kwargs)
    return {"type": "client/command", "payload": {"controller": payload}}


def client_goodbye(reason: str) -> dict:
    return {"type": "client/goodbye", "payload": {"reason": reason}}


def client_leave() -> dict:
    return {"type": "client/leave", "payload": {}}


class AudioChunk:
    __slots__ = ("server_ts_us", "send_ahead_us", "payload")

    def __init__(self, server_ts_us: int, send_ahead_us: int, payload: bytes):
        self.server_ts_us = server_ts_us
        self.send_ahead_us = send_ahead_us
        self.payload = payload

    @property
    def duration_us(self) -> int:
        # pcm 48k/2ch/16bit = 4 bajty na snimek
        frames = len(self.payload) // 4
        return frames * 1_000_000 // 48000

    @property
    def frames(self) -> int:
        return len(self.payload) // 4


def parse_audio_chunk(body: bytes) -> AudioChunk | None:
    """Binarni audio: [4][timestamp be i64][send_ahead be u32][pcm data]."""
    if len(body) < 12:
        return None
    # body uz BEZ typu (mtype vraci recv zvlast) - hlavicka [ts8][sa4] = 12 B
    # na indexu 0! (historicke bugy: body[1:13] = posun o byte, pak body[:13]
    # = unpack chce presne 12)
    ts, ahead = struct.unpack(">qI", body[:12])
    return AudioChunk(ts, ahead, body[12:])


class VisualizerFrame:
    __slots__ = ("vtype", "server_ts_us", "data")

    def __init__(self, vtype: int, server_ts_us: int, data: bytes):
        self.vtype = vtype
        self.server_ts_us = server_ts_us
        self.data = data


def parse_visualizer(body: bytes) -> VisualizerFrame | None:
    """[16-23][timestamp be i64][data]; data dle typu (uint16 BE poli)."""
    if len(body) < 9:
        return None
    vtype = body[0]
    (ts,) = struct.unpack(">q", body[:9][1:])
    return VisualizerFrame(vtype, ts, body[9:])
