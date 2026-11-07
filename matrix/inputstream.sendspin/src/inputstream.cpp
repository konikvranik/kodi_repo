// inputstream.sendspin - PAPlayer cte virtuální WAV přímo ze shm ringu.
//
// POZICOVÝ PROSTOR (virtuální soubor = song timeline):
//   v0..v43      = WAV hlavička (fmt dle ring headeru, dynamická)
//   v44+k        = ring bajt k  ->  song cas = anchor_us + k / bytes_per_us
// Tím PAPlayer hodiny = absolutní song cas (0.3.x model) a Player.Seek je
// funkční (ffmpeg seek -> nas SeekStream) - lyrics/vizu sync.
//
// Na rozdil od audiodecoder varianty: PAPlayer u PCM kodeku pocita cas
// 0-based od open a time-seek ignoruje (overeno v benchu 5. 11. 2026).

#include <kodi/AddonBase.h>
#include <kodi/addon-instance/Inputstream.h>

#include <chrono>
#include <cstdint>
#include <cmath>
#include <cstring>
#include <fcntl.h>
#include <mutex>
#include <sys/mman.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>

#include "ring.h"

namespace {

constexpr int64_t WAV_FAKE_SIZE = 0xFFFFFFF0;

void BuildWavHeader(uint8_t* out, uint32_t rate, uint32_t channels,
                    uint32_t bits, uint64_t dur_ms) {
    std::memset(out, 0, 44);
    std::memcpy(out + 0, "RIFF", 4);
    uint32_t riff = WAV_FAKE_SIZE;
    std::memcpy(out + 4, &riff, 4);
    std::memcpy(out + 8, "WAVE", 4);
    std::memcpy(out + 12, "fmt ", 4);
    uint32_t fmt_size = 16, fmt = 1;
    std::memcpy(out + 16, &fmt_size, 4);
    std::memcpy(out + 20, &fmt, 2);
    uint16_t ch = (uint16_t)channels;
    std::memcpy(out + 22, &ch, 2);
    uint32_t rt = rate;
    std::memcpy(out + 24, &rt, 4);
    uint32_t byte_rate = rate * channels * (bits / 8);
    std::memcpy(out + 28, &byte_rate, 4);
    uint16_t align = (uint16_t)(channels * (bits / 8));
    std::memcpy(out + 32, &align, 2);
    uint16_t b = (uint16_t)bits;
    std::memcpy(out + 34, &b, 2);
    std::memcpy(out + 36, "data", 4);
    // data chunk = REALNA delka: ffmpeg z nej pocita duration => Kodi
    // TotalTime/TimeRemaining => CU LRC pouziva PLAYER time (ne wall timer,
    // ktery dela lyrics "vzdy od zacatku"). dur_ms==0 -> fake fallback.
    const uint64_t byte_rate64 = (uint64_t)rate * channels * (bits / 8);
    uint64_t data64 = dur_ms ? (byte_rate64 * dur_ms / 1000) : (uint64_t)WAV_FAKE_SIZE;
    if (data64 > 0xFFFFFFF0ull) data64 = 0xFFFFFFF0ull;
    uint32_t data = (uint32_t)data64;
    std::memcpy(out + 40, &data, 4);
}

class ShmRing {
public:
    bool Attach() {
        if (m_fd >= 0) return true;
        for (int i = 0; i < 100; ++i) {
            m_fd = open(sendspin::RING_PATH, O_RDONLY);
            if (m_fd >= 0) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
        }
        if (m_fd < 0) return false;
        struct stat st {};
        if (fstat(m_fd, &st) != 0 || st.st_size < (off_t)sendspin::HEADER_SIZE + 4096)
            return false;
        m_map = mmap(nullptr, (size_t)st.st_size, PROT_READ, MAP_SHARED, m_fd, 0);
        if (m_map == MAP_FAILED) return false;
        m_map_size = (size_t)st.st_size;
        if (std::memcmp(m_map, sendspin::RING_MAGIC, sizeof(sendspin::RING_MAGIC)) != 0)
            return false;
        std::memcpy(&m_ring_bytes, (const uint8_t*)m_map + sendspin::H_RING_BYTES, 8);
        return m_ring_bytes > 0 && m_ring_bytes + sendspin::HEADER_SIZE <= m_map_size;
    }

    void Detach() {
        if (m_map) {
            munmap(m_map, m_map_size);
            m_map = nullptr;
        }
        if (m_fd >= 0) {
            close(m_fd);
            m_fd = -1;
        }
    }

    bool ReadHeader(uint64_t& write_pos, int64_t& anchor_song_us, uint64_t& generation,
                    uint32_t& active) const {
        if (!m_map) return false;
        std::memcpy(&generation, (const uint8_t*)m_map + sendspin::H_GENERATION, 8);
        std::memcpy(&write_pos, (const uint8_t*)m_map + sendspin::H_WRITE_POS, 8);
        std::memcpy(&anchor_song_us, (const uint8_t*)m_map + sendspin::H_ANCHOR_SONG_US, 8);
        std::memcpy(&active, (const uint8_t*)m_map + sendspin::H_ACTIVE, 4);
        return true;
    }

    bool ReadFormat(uint32_t& rate, uint32_t& channels, uint32_t& bits) const {
        if (!m_map) return false;
        std::memcpy(&rate, (const uint8_t*)m_map + sendspin::H_RATE, 4);
        std::memcpy(&channels, (const uint8_t*)m_map + sendspin::H_CHANNELS, 4);
        std::memcpy(&bits, (const uint8_t*)m_map + sendspin::H_BIT_DEPTH, 4);
        return rate > 8000 && rate <= 192000 && channels >= 1 && channels <= 8 &&
               (bits == 16 || bits == 24 || bits == 32);
    }

    const uint8_t* Payload() const { return (const uint8_t*)m_map + sendspin::HEADER_SIZE; }
    const uint8_t* Header() const { return (const uint8_t*)m_map; }
    uint64_t ring_bytes() const { return m_ring_bytes; }

private:
    int m_fd = -1;
    void* m_map = nullptr;
    size_t m_map_size = 0;
    uint64_t m_ring_bytes = 0;
};

class CSendspinInputStream : public kodi::addon::CInstanceInputStream {
public:
    explicit CSendspinInputStream(const kodi::addon::IInstanceInfo& instance)
        : kodi::addon::CInstanceInputStream(instance) {}
    ~CSendspinInputStream() override { Close(); }

    void GetCapabilities(kodi::addon::InputstreamCapabilities& caps) override {
        // IDISPLAYTIME = GetTime/GetTotalTime, IPOSTIME = PosTime(ms), SEEK = SeekStream, PAUSE = Pause
        caps.SetMask(INPUTSTREAM_SUPPORTS_SEEK | INPUTSTREAM_SUPPORTS_PAUSE |
                     INPUTSTREAM_SUPPORTS_IDISPLAYTIME | INPUTSTREAM_SUPPORTS_IPOSTIME);
    }

    // Anchor muze byt NEGATIVNI (kontinualni model: write_pos bezi monotonne
    // a anchor = song_us_at_byte0 < 0 po case nezbytnne) - musi zustat signed!
    int64_t AnchorBytes() const {
        unsigned frame_bytes = m_channels * (m_bits / 8);
        if (frame_bytes == 0) frame_bytes = 4;
        double bytes_per_us = (double)(m_rate * frame_bytes) / 1e6;
        if (bytes_per_us <= 0) return 0;
        double b = (double)m_anchor * bytes_per_us;
        return (int64_t)(std::floor(b / frame_bytes) * frame_bytes);
    }

    // virt pozice ZA OCASEM o VIZU_MARGIN_MS - reader nejede presne na tail
    // (tam strida data/pad-ticho a vizu cuká), ale o kousek zpet; 1x/1x
    // konzumace margin udrzi, pads tak zustavaji jen pro starty/seeky
    uint64_t margin_bytes() const {
        unsigned fb = m_channels * (m_bits / 8);
        if (fb == 0) fb = 4;
        return (uint64_t)m_rate * fb * VIZU_MARGIN_MS / 1000;
    }

    // virt pozice z (anchor, ring byte) - signed safe (anchor muze byt < 0)
    uint64_t VirtOf(int64_t a_bytes, uint64_t k) const {
        int64_t v = (int64_t)HEADER_BYTES + a_bytes + (int64_t)k;
        if (v < (int64_t)HEADER_BYTES) v = HEADER_BYTES;
        return (uint64_t)v;
    }

    bool Open(const kodi::addon::InputstreamProperty& props) override {
        std::lock_guard<std::mutex> lock(m_mutex);
        if (!m_ring.Attach()) return false;
        if (!ReadFormatAndCursor()) return false;
        // DURATION FREEZE: delka se zamrzne PRI OPEN (1x za open) - header i
        // LengthStream musi souhlasit s tim, co ffmpeg odecte pri Init, jinak
        // jeho proporcni seek-fallback (size*time/total) strieli gigabajty
        // mimo ring (45 min pad-ticha po seeku). Zmena v prubehu = zakazano.
        {
            uint64_t wpr;
            int64_t anch;
            uint64_t gn;
            uint32_t ac;
            if (m_ring.ReadHeader(wpr, anch, gn, ac))
                std::memcpy(&m_dur_ms, m_ring.Header() + sendspin::H_DURATION_MS, 4);
        }
        // live tail ve virtualnim prostoru (anchor + wp)
        m_header_pending = true;
        m_header_offset = 0;
        m_virt_pos = VirtOf(AnchorBytes(),
                            m_wp > margin_bytes() ? m_wp - margin_bytes() : 0);
        kodi::Log(ADDON_LOG_INFO,
                  "sendspin ring open [%p] virt=%llu m_wp=%llu (gen=%llu wp=%llu rate=%u ch=%u bits=%u anchor=%lld ms)", (void*)this,
                  (unsigned long long)m_virt_pos, (unsigned long long)m_wp,
                  (unsigned long long)m_gen, (unsigned long long)m_wp, m_rate, m_channels,
                  m_bits, (long long)(m_anchor < 0 ? -1 : m_anchor / 1000));
        return true;
    }

    void Close() override {
        std::lock_guard<std::mutex> lock(m_mutex);
        m_ring.Detach();
        m_dur_ms = 0; // freeze plati jen po dobu tohoto open
        m_header_pending = true;
        m_header_offset = 0;
    }

    int ReadStream(uint8_t* buffer, unsigned int bufferSize) override {
        std::lock_guard<std::mutex> lock(m_mutex);
        if (m_header_pending) {
            uint8_t wav[HEADER_BYTES];
            // durace ZMRZLENA pri Open (viz Open) - header musi odpovidat
            // tomu, co ffmpeg odecte; live zmena by rozbila jeho seek model
            BuildWavHeader(wav, m_rate, m_channels, m_bits, m_dur_ms);
            unsigned n = std::min<unsigned>(bufferSize, HEADER_BYTES - m_header_offset);
            std::memcpy(buffer, wav + m_header_offset, n);
            m_header_offset += n;
            if (m_header_offset >= HEADER_BYTES) {
                m_header_pending = false;
                // po podani hlavicky navaz na live pozici v tracku
                m_virt_pos = VirtOf(AnchorBytes(),
                                    m_wp > margin_bytes() ? m_wp - margin_bytes() : 0);
            }
            kodi::Log(ADDON_LOG_DEBUG, "ReadStream header: %u B (off=%u, virt=%llu)", n, m_header_offset, (unsigned long long)m_virt_pos);
            return (int)n;
        }
        if (m_dbg_reads < 3) {
            m_dbg_reads++;
            kodi::Log(ADDON_LOG_INFO, "ReadStream #%d [%p]: req=%u virt=%llu gen=%llu", m_dbg_reads, (void*)this,
                      bufferSize, (unsigned long long)m_virt_pos, (unsigned long long)m_gen);
        }

        uint64_t wp;
        int64_t anchor;
        uint64_t gen;
        uint32_t act;
        if (!m_ring.ReadHeader(wp, anchor, gen, act)) return 0;
        if (gen != m_gen) {
            // REANCHOR (kontinualni model): zmenilo se jen mapovani bajt->cas
            // (seek), byte proud bezi NEPRERUSENE - ctecí pozice virt se
            // NEMENI (zaden skok: PTS discontinuity = ActiveAE sync error)
            m_gen = gen;
            m_anchor = anchor;
            ReadFormatAndCursor();
            kodi::Log(ADDON_LOG_DEBUG, "virt: reanchor (bez jumpu, anchor=%lld ms, wp=%llu)",
                      (long long)(anchor / 1000), (unsigned long long)wp);
        }
        m_wp = wp;
        m_anchor = anchor;

        const uint8_t* payload = m_ring.Payload();
        const uint64_t ring_bytes = m_ring.ring_bytes();

        int64_t a_bytes = AnchorBytes();
        uint64_t song_byte = (m_virt_pos >= HEADER_BYTES) ? (m_virt_pos - HEADER_BYTES) : 0;
        int64_t ring_k = (int64_t)song_byte - (int64_t)a_bytes;
        if (ring_k < 0) {
            // cteni pred aktualnim anchorem - clamp na zacatek aktualniho streamu
            ring_k = 0;
            m_virt_pos = VirtOf(a_bytes, 0);
        }
        uint64_t k = (uint64_t)ring_k;

        // SELF-PACING: kdyz zivy tail jeste nema data (k >= wp), chvili CEKAME
        // (max READ_WAIT_MS v 10 ms krocich; zmena generace = hned ven). Bez
        // cekani AudioDecoder naplni svuj 2 s PCM buffer (90 % prefill = 1.8 s)
        // pad-tichem za par ms -> Kodi cte ~2 s PRED slysitelnym audiem a vizu
        // zatahuje sekundy za nim; korekce seek navic padem znecisti buffer
        // (hlasite cukani). Cekani je OHRANICENE - zaden 35 s stall: addon
        // mutex drzime max ~250 ms, Player.Stop/Seek RPC zustava responzivni.
        if (wp <= k) {
            const auto wait0 = std::chrono::steady_clock::now();
            while (wp <= k) {
                if (std::chrono::steady_clock::now() - wait0 >
                    std::chrono::milliseconds(READ_WAIT_MS))
                    break;
                std::this_thread::sleep_for(std::chrono::milliseconds(10));
                uint64_t wp2;
                int64_t an2;
                uint64_t gn2;
                uint32_t ac2;
                if (!m_ring.ReadHeader(wp2, an2, gn2, ac2)) break;
                if (gn2 != gen) break; // reanchor: pad ted, dalsi read reanchoruje
                wp = wp2;
                anchor = an2;
                act = ac2;
            }
            m_wp = wp;
            m_anchor = anchor;
            if (wp <= k) {
                unsigned fb = m_channels * (m_bits / 8);
                if (fb == 0) fb = 4;
                unsigned n = std::min<unsigned>(bufferSize, fb * (m_rate / 20)); // 50 ms
                n -= (n % fb);
                if (n == 0) n = fb;
                std::memset(buffer, 0, n);
                if (m_dbg_pad < 5) {
                    m_dbg_pad++;
                    kodi::Log(ADDON_LOG_INFO, "virt: pad-ticho (wp=%llu, k=%llu, %u B)",
                              (unsigned long long)wp, (unsigned long long)k, n);
                }
                return (int)n;
            }
        }

        uint64_t available = wp - k;
        // preskoc prepsany region (pomaly konzument)
        if (k + ring_bytes <= wp) {
            k = wp - ring_bytes + sendspin::BYTES_PER_FRAME;
            m_virt_pos = VirtOf(a_bytes, k);
            kodi::Log(ADDON_LOG_DEBUG, "virt: stall-skip -> k=%llu", (unsigned long long)k);
        }
        if (k >= wp) {
            unsigned fb = m_channels * (m_bits / 8);
            if (fb == 0) fb = 4;
            unsigned n = std::min<unsigned>(bufferSize, fb * (m_rate / 20));
            n -= (n % fb);
            if (n == 0) n = fb;
            std::memset(buffer, 0, n);
            return (int)n;
        }
        available = wp - k;

        unsigned frame_bytes = m_channels * (m_bits / 8);
        if (frame_bytes == 0) frame_bytes = 4;
        unsigned n = std::min<uint64_t>(bufferSize, available);
        n -= (n % frame_bytes);
        if (n == 0) return 0;
        for (unsigned copied = 0; copied < n;) {
            uint64_t offset_in_ring = k % ring_bytes;
            uint64_t to_wrap = ring_bytes - offset_in_ring;
            unsigned chunk = (unsigned)std::min<uint64_t>(to_wrap, n - copied);
            std::memcpy(buffer + copied, payload + offset_in_ring, chunk);
            k += chunk;
            copied += chunk;
        }
        m_virt_pos = VirtOf(a_bytes, k);
        if (m_dbg_adv < 5) {
            m_dbg_adv++;
            kodi::Log(ADDON_LOG_INFO, "virt: read-advance -> %llu (+%u B)", (unsigned long long)m_virt_pos, n);
        }
        return (int)n;
    }

    int64_t SeekStream(int64_t position, int whence = SEEK_SET) override {
        std::lock_guard<std::mutex> lock(m_mutex);
        // Kodi VideoPlayerCodec / DVDDemuxFFmpeg testuje whence == 0x10 (DVDSTREAM_SEEK_POSSIBLE).
        // Musi vratit 1 (true), jinak Kodi nastavi canseek=false a Player.Seek selze s -32100.
        if (whence == 0x10 /* DVDSTREAM_SEEK_POSSIBLE */ || (whence & 0x10)) {
            return 1;
        }
        uint64_t wp;
        int64_t anchor;
        uint64_t gen;
        uint32_t act;
        if (!m_ring.ReadHeader(wp, anchor, gen, act)) return -1;
        m_wp = wp;
        m_anchor = anchor; // vzdy aktualni - seek i reanchor sdili zivy header
        m_gen = gen;
        int64_t target = position;
        if (whence == SEEK_CUR) target = (int64_t)m_virt_pos + position;
        else if (whence == SEEK_END) target = (int64_t)WAV_FAKE_SIZE + position;
        if (target < 0) target = 0;
        if (target < HEADER_BYTES) {
            // hlavicka
            m_virt_pos = target;
            m_header_pending = true;
            m_header_offset = (unsigned)target;
            kodi::Log(ADDON_LOG_DEBUG, "virt: header-seek -> %llu", (unsigned long long)m_virt_pos);
            return m_virt_pos;
        }
        uint64_t k = (uint64_t)(target - HEADER_BYTES);
        unsigned frame_bytes = m_channels * (m_bits / 8);
        if (frame_bytes == 0) frame_bytes = 4;
        // CLAMP na zivy range: cokoliv ZA ocasem (korekce s REFILL biasem,
        // ffmpeg proporcni seek-fallback s gigabajtovymi targety) pristane na
        // live tail - jinak by ctecí pozice mela miliony bajtu neexistujicich
        // dat = dlouhe pad-ticho ve vizu ("vizu ticho po seeku")
        if (k > m_wp) k = m_wp > margin_bytes() ? m_wp - margin_bytes() : 0;
        k -= (k % frame_bytes);
        const int64_t a_bytes = AnchorBytes();
        m_virt_pos = VirtOf(a_bytes, k > margin_bytes() ? k - margin_bytes() : 0);
        m_header_pending = false;
        kodi::Log(ADDON_LOG_DEBUG, "SeekStream(whence=%d, pos=%lld) -> virt=%llu", whence, (long long)position, (unsigned long long)m_virt_pos);
        return m_virt_pos;
    }

    int64_t LengthStream() override {
        // MUSI souhlasit s headerem dodanym pri Open (m_dur_ms) - ffmpeg si
        // total spocital z headeru a proporcni seek-fallback deli Length/Total;
        // rozpor = gigabajtove seeky mimo ring (pad-famine ve vizu)
        if (m_dur_ms) {
            uint64_t fb = m_channels * (m_bits / 8);
            uint64_t len = (uint64_t)m_rate * fb * m_dur_ms / 1000;
            if (len > 0xFFFFFFF0ll) len = 0xFFFFFFF0ll;
            return (int64_t)len;
        }
        return WAV_FAKE_SIZE;
    }

    int GetBlockSize() override { return sendspin::BYTES_PER_FRAME * 125; } // 50 ms @48k

    bool IsRealTimeStream() override { return false; }

    int GetTime() override {
        uint32_t rate = 0, ch = 0, bits = 0;
        m_ring.ReadFormat(rate, ch, bits);
        unsigned frame_bytes = ch * (bits / 8);
        if (frame_bytes == 0) frame_bytes = 4;
        const double bytes_per_us = (double)(rate * frame_bytes) / 1e6;
        if (m_virt_pos < HEADER_BYTES || bytes_per_us <= 0) return 0;
        int64_t song_us = (int64_t)((double)(m_virt_pos - HEADER_BYTES) / bytes_per_us);
        return (int)(song_us / 1000);
    }

    int GetTotalTime() override {
        // MUSI vratit realnou delku: pri -1 je MusicPlayer.TimeRemaining
        // prazdny a CU LRC Lyrics se prepne na vlastni wall timer ->
        // lyrics jedou VZDY od zacatku bez ohledu na skutecnou pozici
        uint64_t wp;
        int64_t anchor;
        uint64_t gen;
        uint32_t act;
        uint32_t dur = 0;
        if (m_ring.ReadHeader(wp, anchor, gen, act)) {
            std::memcpy(&dur, m_ring.Header() + sendspin::H_DURATION_MS, 4);
            if (dur > 0) return (int)dur;
        }
        return -1;
    }

    bool PosTime(int ms) override {
        std::lock_guard<std::mutex> lock(m_mutex);
        uint32_t rate = 0, ch = 0, bits = 0;
        m_ring.ReadFormat(rate, ch, bits);
        unsigned frame_bytes = ch * (bits / 8);
        if (frame_bytes == 0) frame_bytes = 4;
        const double bytes_per_us = (double)(rate * frame_bytes) / 1e6;
        if (bytes_per_us <= 0) return false;
        uint64_t wp;
        int64_t anchor;
        uint64_t gen;
        uint32_t act;
        if (!m_ring.ReadHeader(wp, anchor, gen, act)) return false;
        m_wp = wp;
        m_anchor = anchor; // zivy header - race-immune vuci reanchoru
        m_gen = gen;
        int64_t target_us = (int64_t)ms * 1000;
        int64_t song_byte = (int64_t)((double)target_us * bytes_per_us);
        song_byte -= (song_byte % frame_bytes);
        if (song_byte < 0) song_byte = 0;
        const int64_t a_bytes = AnchorBytes();
        // CLAMP na zivy range (viz SeekStream): korekce s REFILL biasem miri
        // ~800 ms ZA tail (data teprve vzniknou) - pristat musi na live tail,
        // jinak decoderuv 2 s buffer napadou pads a vizu cukne/zatichne
        int64_t k = song_byte - a_bytes;
        const int64_t mb = (int64_t)margin_bytes();
        if (k > (int64_t)wp) k = (int64_t)wp - mb;
        if (k < 0) k = 0;
        k -= (k % (int64_t)frame_bytes);
        const int64_t k_eff = k > mb ? k - mb : 0;
        m_virt_pos = VirtOf(a_bytes, (uint64_t)k_eff);
        m_header_pending = false;
        kodi::Log(ADDON_LOG_DEBUG, "PosTime %d -> virt=%llu", ms, (unsigned long long)m_virt_pos);
        return true;
    }

private:
    bool ReadFormatAndCursor() {
        if (!m_ring.ReadHeader(m_wp, m_anchor, m_gen, m_active)) return false;
        uint32_t rate = 0, ch = 0, bits = 0;
        if (!m_ring.ReadFormat(rate, ch, bits)) return false;
        m_rate = rate;
        m_channels = ch;
        m_bits = bits;
        return true;
    }

    ShmRing m_ring;
    std::mutex m_mutex;
    int m_dbg_reads = 0, m_dbg_adv = 0, m_dbg_pad = 0;
    // ctecí pozice kousek ZA ocasem ringu. Se self-pacingem (cekani na data)
    // staci malý margin - cekani resi tail-riding samo. 50 ms + AE buffer
    // = vizu prakticky v realnem case, audio i lyrics nejsou ovlivneny.
    static constexpr int64_t VIZU_MARGIN_MS = 50;
    // self-pacing: max cekani na data tailu v ReadStream (ohnicene, RPC safe)
    static constexpr int64_t READ_WAIT_MS = 250;
    static constexpr unsigned HEADER_BYTES = 44;
    uint64_t m_wp = 0;
    int64_t m_anchor = -1;
    uint64_t m_gen = 0;
    uint32_t m_active = 0;
    uint32_t m_rate = sendspin::RATE;
    uint32_t m_channels = sendspin::CHANNELS;
    uint32_t m_bits = sendspin::BIT_DEPTH;
    uint64_t m_virt_pos = 0;
    bool m_header_pending = true;
    unsigned m_header_offset = 0;
    uint32_t m_dur_ms = 0; // delka ZAMRZENA pri Open (konzistence header/LengthStream)
};

} // namespace

class CSendspinAddon : public kodi::addon::CAddonBase {
public:
    ADDON_STATUS CreateInstance(const kodi::addon::IInstanceInfo& instance,
                                KODI_ADDON_INSTANCE_HDL& hdl) override {
        if (!instance.IsType(ADDON_INSTANCE_INPUTSTREAM)) return ADDON_STATUS_UNKNOWN;
        hdl = new CSendspinInputStream(instance);
        return ADDON_STATUS_OK;
    }
};

ADDONCREATOR(CSendspinAddon)
