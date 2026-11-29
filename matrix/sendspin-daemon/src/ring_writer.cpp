#include "ring_writer.h"

#include <fcntl.h>
#include <cstdio>
#include <cstring>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {
constexpr char RING_MAGIC[12] = "SPINRING01";

void put_u64(uint8_t* p, uint64_t v) { std::memcpy(p, &v, 8); }
void put_i64(uint8_t* p, int64_t v) { std::memcpy(p, &v, 8); }
void put_u32(uint8_t* p, uint32_t v) { std::memcpy(p, &v, 4); }
} // namespace

RingWriter::RingWriter(std::string path) : path_(std::move(path)) {}

RingWriter::~RingWriter() { close(); }

bool RingWriter::open(uint64_t ring_bytes) {
    std::lock_guard<std::mutex> lock(mu_);
    fd_ = ::open(path_.c_str(), O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (fd_ >= 0) {
        // existujici inode si nechava prava z minula - vynuc (kodi user cte)
        fchmod(fd_, 0644);
    }
    if (fd_ < 0) {
        std::fprintf(stderr, "ring: open %s failed: %s\n", path_.c_str(), strerror(errno));
        return false;
    }
    map_size_ = (size_t)ring_bytes + HEADER_SIZE;
    if (ftruncate(fd_, (off_t)map_size_) != 0) {
        std::fprintf(stderr, "ring: ftruncate failed: %s\n", strerror(errno));
        return false;
    }
    map_ = (uint8_t*)mmap(nullptr, map_size_, PROT_READ | PROT_WRITE, MAP_SHARED, fd_, 0);
    if (map_ == MAP_FAILED) {
        std::fprintf(stderr, "ring: mmap failed: %s\n", strerror(errno));
        map_ = nullptr;
        return false;
    }
    ring_bytes_ = ring_bytes;
    std::memset(map_, 0, HEADER_SIZE);
    std::memcpy(map_, RING_MAGIC, sizeof(RING_MAGIC));
    put_u64(map_ + H_RING_BYTES, ring_bytes_);
    put_u32(map_ + H_RATE, 48000);
    put_u32(map_ + H_CHANNELS, 2);
    put_u32(map_ + H_BIT_DEPTH, 16);
    put_u32(map_ + H_ACTIVE, 1);
    gen_ = 0;
    write_pos_ = 0;
    put_u64(map_ + H_GENERATION, gen_);
    put_u64(map_ + H_WRITE_POS, write_pos_);
    put_i64(map_ + H_ANCHOR_SONG_US, -1);
    std::fprintf(stderr, "ring: %s (%llu MB) otevren\n", path_.c_str(),
                 (unsigned long long)(ring_bytes >> 20));
    return true;
}

void RingWriter::close() {
    std::lock_guard<std::mutex> lock(mu_);
    if (map_) {
        put_u32(map_ + H_ACTIVE, 0);
        munmap(map_, map_size_);
        map_ = nullptr;
    }
    if (fd_ >= 0) {
        ::close(fd_);
        fd_ = -1;
    }
}

void RingWriter::set_anchor(int64_t song_ms) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!map_) return;
    gen_++;
    write_pos_ = 0;
    put_u64(map_ + H_GENERATION, gen_);
    put_u64(map_ + H_WRITE_POS, write_pos_);
    put_i64(map_ + H_ANCHOR_SONG_US, song_ms < 0 ? -1 : song_ms * 1000);
}

void RingWriter::seek_write(int64_t song_ms) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!map_) return;
    uint32_t rate = 48000, ch = 2, bits = 16;
    std::memcpy(&rate, map_ + H_RATE, 4);
    std::memcpy(&ch, map_ + H_CHANNELS, 4);
    std::memcpy(&bits, map_ + H_BIT_DEPTH, 4);
    if (rate == 0) rate = 48000;
    const uint64_t bytes_per_ms = rate * ch * (bits / 8) / 1000;
    gen_++;
    write_pos_ = (uint64_t)((double)song_ms * bytes_per_ms);
    if (write_pos_ + bytes_per_ms >= ring_bytes_)  // nenech hlavu skocit za ring
        write_pos_ = ring_bytes_ - bytes_per_ms;
    put_u64(map_ + H_GENERATION, gen_);
    put_u64(map_ + H_WRITE_POS, write_pos_);
    put_i64(map_ + H_ANCHOR_SONG_US, 0);  // bajt k = song cas k/bps VZDY
}

// KONTINUALNI MODEL (seek bez byte-skosku): write_pos bezi dal, meni se jen
// mapovani bajt->song cas pres anchor. Byte stream = PTS plynuly => Kodi
// ActiveAE nikdy nevidi discontinuity (sync error -3166 s = PAPlayer zombie).
void RingWriter::reanchor(int64_t song_ms) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!map_) return;
    uint32_t rate = 48000, ch = 2, bits = 16;
    std::memcpy(&rate, map_ + H_RATE, 4);
    std::memcpy(&ch, map_ + H_CHANNELS, 4);
    std::memcpy(&bits, map_ + H_BIT_DEPTH, 4);
    if (rate == 0) rate = 48000;
    const double bytes_per_us = (double)(rate * ch * (bits / 8)) / 1e6;
    if (bytes_per_us <= 0) return;
    gen_++;
    const int64_t wp_us = (int64_t)((double)write_pos_ / bytes_per_us);
    put_u64(map_ + H_GENERATION, gen_);
    put_i64(map_ + H_ANCHOR_SONG_US, song_ms * 1000 - wp_us);
}

void RingWriter::set_format(uint32_t rate, uint8_t channels, uint8_t bits) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!map_) return;
    put_u32(map_ + H_RATE, rate);
    put_u32(map_ + H_CHANNELS, channels);
    put_u32(map_ + H_BIT_DEPTH, bits);
}

void RingWriter::set_duration(uint32_t ms) {
    std::lock_guard<std::mutex> lock(mu_);
    if (!map_) return;
    put_u32(map_ + H_DURATION_MS, ms);
}

void RingWriter::feed(const uint8_t* data, size_t len) {
    if (len == 0) return;
    std::lock_guard<std::mutex> lock(mu_);
    if (!map_) return;
    uint64_t offset = write_pos_ % ring_bytes_;
    uint64_t to_wrap = ring_bytes_ - offset;
    size_t first = (size_t)(len < to_wrap ? len : to_wrap);
    std::memcpy(map_ + HEADER_SIZE + offset, data, first);
    if (len > first) {
        std::memcpy(map_ + HEADER_SIZE, data + first, len - first);
    }
    write_pos_ += len;
    put_u64(map_ + H_WRITE_POS, write_pos_);
}
