// Sdileny layout ringu /dev/shm/sendspin_ring0 (SPINRING01).
// Producent: sendspin-daemon (tee z ALSA zapisu). Konzument: tento addon.
// Header 256 B, little-endian; payload = PCM S16LE 2ch 48kHz.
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
constexpr double US_PER_BYTE = 1e6 / double(RATE * BYTES_PER_FRAME); // ~5.2083

constexpr unsigned H_MAGIC = 0;
constexpr unsigned H_GENERATION = 16;
constexpr unsigned H_WRITE_POS = 24;
constexpr unsigned H_ANCHOR_SONG_US = 32;
constexpr unsigned H_RING_BYTES = 40;
constexpr unsigned H_RATE = 48;
constexpr unsigned H_CHANNELS = 52;
constexpr unsigned H_BIT_DEPTH = 56;
constexpr unsigned H_ACTIVE = 64;
} // namespace sendspin
