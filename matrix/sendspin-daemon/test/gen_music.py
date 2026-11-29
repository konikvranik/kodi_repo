#!/usr/bin/env python3
"""Generuje testovaci WAV soubory (sine ton) do test/music/ pro MA."""
import math
import os
import struct
import sys
import wave

RATE = 48000
CH = 2
BITS = 2  # bytes per sample

TRACKS = [
    ("track1.wav", 60, 440.0),
    ("track2.wav", 60, 880.0),
    ("track3.wav", 30, 660.0),
]

outdir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(__file__), "music")
os.makedirs(outdir, exist_ok=True)

for name, seconds, freq in TRACKS:
    path = os.path.join(outdir, name)
    frames = RATE * seconds
    with wave.open(path, "wb") as w:
        w.setnchannels(CH)
        w.setsampwidth(BITS)
        w.setframerate(RATE)
        # amplitude ~50% zamezi clippingu
        amp = 16384
        block = bytearray()
        for i in range(frames):
            v = int(amp * math.sin(2 * math.pi * freq * i / RATE))
            block += struct.pack("<hh", v, v)
            if len(block) >= RATE * CH * BITS:  # flush po 1s
                w.writeframes(bytes(block))
                block.clear()
        if block:
            w.writeframes(bytes(block))
    print("generated", path)
