// Producent PCM ringu /dev/shm/sendspin_ring0 (tee z ALSA sinku pro vizu).
// Layout shodny s audiodecoder.sendspin addonem (SPINRING01): 256 B header
// + payload. Tee presne v okamziku ALSA zapisu => vizualni timeline
// == audio timeline definitoricky (v2 split minimum).
#pragma once
#include <cstdint>
#include <mutex>
#include <string>

class RingWriter {
public:
    static constexpr unsigned HEADER_SIZE = 256;
    static constexpr unsigned H_GENERATION = 16;      // u64
    static constexpr unsigned H_WRITE_POS = 24;       // u64 absolutnich bajtu v generaci
    static constexpr unsigned H_ANCHOR_SONG_US = 32;  // i64 song pozice bajtu 0 (us)
    static constexpr unsigned H_RING_BYTES = 40;      // u64 kapacita payloadu
    static constexpr unsigned H_RATE = 48;            // u32
    static constexpr unsigned H_CHANNELS = 52;        // u32
    static constexpr unsigned H_BIT_DEPTH = 56;       // u32
    static constexpr unsigned H_ACTIVE = 64;          // u32
    static constexpr unsigned H_DURATION_MS = 68;     // u32 (0 = neznamy)

    explicit RingWriter(std::string path = "/dev/shm/sendspin_ring0");
    ~RingWriter();

    bool open(uint64_t ring_bytes = 64ull << 20);
    void close();

    // Nova skladba / hranica streamu: generation++, kurzor na 0,
    // song pozice bajtu 0 = song_ms (us ponechano -1 bez anchoru).
    void set_anchor(int64_t song_ms);

    // SEEK model (bajt k = song cas k/bps, anchor vzdy 0): zapisova hlava
    // skoci na song_ms - mez [stara pozice..novy] se nikdy nezapise
    // (PAPlayer cte od live tailu, dira se nemusi plnit tichem).
    // Pouziva se jen pri FRESH startu (A-path) - behem ziveho cteni Kodi
    // je byte skok zakazany (PTS discontinuity = ActiveAE sync error).
    void seek_write(int64_t song_ms);

    // SEEK behem ziveho cteni (B-path / rychly restart streamu): generation++,
    // anchor se prepocita tak, aby aktualni write_pos odpovidal song_ms -
    // byte proud bezi NEPRERUSENE, Kodi pak normalnim Player.Seek přepočítá
    // hodiny (in-stream seek je na kiosku overena cesta).
    void reanchor(int64_t song_ms);

    // skutecny format streamu (44100 vs 48000...) - header pro konzumenta
    void set_format(uint32_t rate, uint8_t channels, uint8_t bits);

    // delka tracku (MS) - MusicPlayer.TimeRemaining pro CU LRC (jinak
    // fallback na vlastni wall timer a lyrics jedou od zacatku)
    void set_duration(uint32_t ms);

    // PCM prijate ALSA (stejny sample, stejny okamzik jako hw zapis).
    // Thread-safe (volano ze sync threadu knihovny).
    void feed(const uint8_t* data, size_t len);

private:
    std::string path_;
    int fd_ = -1;
    uint8_t* map_ = nullptr;
    size_t map_size_ = 0;
    uint64_t ring_bytes_ = 0;
    uint64_t write_pos_ = 0;
    uint64_t gen_ = 0;
    std::mutex mu_;
};
