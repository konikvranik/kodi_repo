// Shared layout of the Sendspin PCM ring (/dev/shm/sendspin_ring0).
// Producer: service.sendspin.konikvranik Python addon (shm_ring.py).
// Consumer: this inputstream addon (in Kodi process).
//
// Header (256 B, little-endian) followed by the byte ring:
//   0  magic[12]      "SPINRING01"
//   16 generation u64 (bumped on stream boundary; reader re-attaches)
//   24 write_pos  u64 absolute bytes written in THIS generation
//   32 anchor_song_us i64 song position (us) of absolute byte 0
//   40 ring_bytes u64 payload capacity
//   48 rate u32, 52 channels u32, 56 bit_depth u32 (48000/2/16)
//   64 active u32 (producer alive)
// All other header bytes reserved (zero). PCM: S16LE interleaved 2ch.
#pragma once
#include <cstdint>

namespace sendspin {
constexpr char RING_MAGIC[12] = "SPINRING01";
constexpr const char* RING_PATH = "/dev/shm/sendspin_ring0";
constexpr unsigned HEADER_SIZE = 256;
constexpr int RATE = 48000;
constexpr int CHANNELS = 2;
constexpr int BIT_DEPTH = 16;
constexpr int BYTES_PER_FRAME = CHANNELS * 2;
constexpr double BYTES_PER_US = double(RATE * BYTES_PER_FRAME) / 1e6; // 0.192
constexpr double US_PER_BYTE = 1e6 / double(RATE * BYTES_PER_FRAME);  // ~5.2083

// Header field offsets
constexpr unsigned H_MAGIC = 0;
constexpr unsigned H_GENERATION = 16;
constexpr unsigned H_WRITE_POS = 24;
constexpr unsigned H_ANCHOR_SONG_US = 32;
constexpr unsigned H_RING_BYTES = 40;
constexpr unsigned H_RATE = 48;
constexpr unsigned H_CHANNELS = 52;
constexpr unsigned H_BIT_DEPTH = 56;
constexpr unsigned H_ACTIVE = 64;
constexpr unsigned H_DURATION_MS = 68; // u32 (0 = neznamy; pro CU LRC TimeRemaining)
} // namespace sendspin
