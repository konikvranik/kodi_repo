// audiodecoder.sendspin - kodi PAPlayer kodek cte Sendspin ring primo ze
// sdilene pameti. PAPlayer si od nas PULLUJE hotove PCM (CInstanceAudioDecoder)
// - CodecFactory Step A (mimetype audio/wav claim) vybere nas PRED
// VideoPlayerCodec/ffmpeg, takze zadna probe, zadny fake WAV header.
//
// Pozicni prostor: byte offsety v generaci ringu (0 = anchor), song cas
// = anchor_song_us + byte_pos / BYTES_PER_US. Seek = PosTime(ms) primo v ms.
// SupportsFile strazi stub soubor, aby realne .wav soubory zustaly nativni.

#include <kodi/AddonBase.h>
#include <kodi/addon-instance/AudioDecoder.h>

#include <chrono>
#include <cstdint>
#include <cstring>
#include <fcntl.h>
#include <mutex>
#include <sys/mman.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>

#include "ring.h"

namespace {

// stub filename ktery PAPlayer otevre (nastavuje daemon pres JSON-RPC)
constexpr const char* STUB_SUFFIX = "sendspin-stub.wav";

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

    // skutecny format streamu (producer aktualizuje per stream; 44100 vs 48000)
    bool ReadFormat(uint32_t& rate, uint32_t& channels, uint32_t& bits) const {
        if (!m_map) return false;
        std::memcpy(&rate, (const uint8_t*)m_map + sendspin::H_RATE, 4);
        std::memcpy(&channels, (const uint8_t*)m_map + sendspin::H_CHANNELS, 4);
        std::memcpy(&bits, (const uint8_t*)m_map + sendspin::H_BIT_DEPTH, 4);
        return rate > 8000 && rate <= 192000 && channels >= 1 && channels <= 8 &&
               (bits == 16 || bits == 24 || bits == 32);
    }

    const uint8_t* Payload() const { return (const uint8_t*)m_map + sendspin::HEADER_SIZE; }
    uint64_t ring_bytes() const { return m_ring_bytes; }

private:
    int m_fd = -1;
    void* m_map = nullptr;
    size_t m_map_size = 0;
    uint64_t m_ring_bytes = 0;
};

// c-api AUDIODECODER_READ_RETURN
enum { READ_EOF = -1, READ_SUCCESS = 0, READ_ERROR = 1 };

class CSendspinDecoder final : public kodi::addon::CInstanceAudioDecoder {
public:
    explicit CSendspinDecoder(const kodi::addon::IInstanceInfo& instance)
        : CInstanceAudioDecoder(instance) {}
    ~CSendspinDecoder() override { Destroy(); }

    bool SupportsFile(const std::string& filename) override {
        // jen nase stub - realne wav nech nativnim kodekem
        return filename.size() > 0 &&
               filename.rfind(STUB_SUFFIX) == filename.size() - std::strlen(STUB_SUFFIX);
    }

    bool Init(const std::string& filename, unsigned int filecache, int& channels,
              int& samplerate, int& bitspersample, int64_t& totaltime, int& bitrate,
              AudioEngineDataFormat& format,
              std::vector<AudioEngineChannel>& channellist) override {
        (void)filecache;
        std::lock_guard<std::mutex> lock(m_mutex);
        if (!m_ring.Attach()) {
            kodi::Log(ADDON_LOG_ERROR, "ring attach fail");
            return false;
        }
        if (!m_ring.ReadHeader(m_wp, m_anchor, m_generation, m_active)) return false;
        m_read_pos = m_wp; // live tail (PAPlayer stejne zacne cit cca okamzite)

        // format z headeru (producer aktualizuje per stream)
        uint32_t rate = 0, ch = 0, bits = 0;
        if (!m_ring.ReadFormat(rate, ch, bits)) return false;
        m_rate = (int)rate;
        m_bytes_per_frame = (int)ch * (int)(bits / 8);
        if (bits != 16) {
            kodi::Log(ADDON_LOG_ERROR, "nepodporovana bitova hloubka %u", bits);
            return false;
        }

        channels = (int)ch;
        samplerate = m_rate;
        bitspersample = (int)bits;
        totaltime = 0; // live stream
        bitrate = m_rate * m_bytes_per_frame * 8;
        format = AUDIOENGINE_FMT_S16LE;
        channellist.assign((size_t)ch, AUDIOENGINE_CH_FR);
        if (ch >= 1) channellist[0] = AUDIOENGINE_CH_FL;
        kodi::Log(ADDON_LOG_INFO, "sendspin ring open (gen=%llu wp=%llu rate=%u ch=%u)",
                  (unsigned long long)m_generation, (unsigned long long)m_wp, rate, ch);
        return true;
    }

    int ReadPCM(uint8_t* buffer, size_t size, size_t& actualsize) override {
        std::lock_guard<std::mutex> lock(m_mutex);
        if (!m_ring.Payload()) return READ_ERROR;

        int waited_ms = 0;
        while (true) {
            uint64_t wp;
            int64_t anchor;
            uint64_t gen;
            uint32_t act;
            if (!m_ring.ReadHeader(wp, anchor, gen, act)) return READ_ERROR;
            if (gen != m_generation) {
                // nova skladba - skoc na live tail
                m_generation = gen;
                m_anchor = anchor;
                m_wp = wp;
                m_read_pos = wp;
            }
            m_wp = wp;
            uint64_t oldest = wp > m_ring.ring_bytes() ? wp - m_ring.ring_bytes() : 0;
            if (m_read_pos < oldest) m_read_pos = oldest;
            if (wp > m_read_pos) break;

            // realtime pull - PAPlayer drzi 1x rychlost; cekani je OK
            if (waited_ms > 35000) {
                kodi::Log(ADDON_LOG_INFO, "ring read stall >35s - EOF");
                return READ_EOF;
            }
            if (waited_ms == 5000) {
                kodi::Log(ADDON_LOG_INFO, "ring read stall (MA stall?) - cekam");
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            waited_ms += 10;
        }

        uint64_t available = m_wp - m_read_pos;
        size_t n = (size_t)std::min<uint64_t>(size, available);
        const uint8_t* payload = m_ring.Payload();
        for (size_t copied = 0; copied < n;) {
            uint64_t off = m_read_pos % m_ring.ring_bytes();
            uint64_t to_wrap = m_ring.ring_bytes() - off;
            size_t chunk = (size_t)std::min<uint64_t>(to_wrap, n - copied);
            std::memcpy(buffer + copied, payload + off, chunk);
            m_read_pos += chunk;
            copied += chunk;
        }
        actualsize = n;
        return READ_SUCCESS;
    }

    bool ReadTag(const std::string& file, kodi::addon::AudioDecoderInfoTag& tag) override {
        // tagy pise daemon do /dev/shm/sendspin_tags.json (metadata role)
        FILE* f = std::fopen("/dev/shm/sendspin_tags.json", "r");
        if (!f) return false;
        char buf[1024] = {};
        size_t n = std::fread(buf, 1, sizeof(buf) - 1, f);
        std::fclose(f);
        std::string s(buf, n);
        auto grab = [&s](const char* key) {
            std::string pat = "\"" + std::string(key) + "\":\"";
            size_t p = s.find(pat);
            if (p == std::string::npos) return std::string();
            p += pat.size();
            std::string out;
            while (p < s.size() && s[p] != '"') {
                if (s[p] == '\\' && p + 1 < s.size()) p++;
                out += s[p++];
            }
            return out;
        };
        std::string title = grab("title");
        std::string artist = grab("artist");
        if (title.empty() && artist.empty()) return false;
        if (!title.empty()) tag.SetTitle(title);
        if (!artist.empty()) tag.SetArtist(artist);
        std::string album = grab("album");
        if (!album.empty()) tag.SetAlbum(album);
        kodi::Log(ADDON_LOG_INFO, "ReadTag: %s - %s", artist.c_str(), title.c_str());
        return true;
    }

    int64_t Seek(int64_t time) override {
        std::lock_guard<std::mutex> lock(m_mutex);
        uint64_t wp;
        int64_t anchor;
        uint64_t gen;
        uint32_t act;
        if (!m_ring.ReadHeader(wp, anchor, gen, act) || anchor < 0) return time;
        // bytes/us ze skutecneho formatu v headeru (rate se meni per stream)
        uint32_t rate = 0, ch = 0, bits = 0;
        m_ring.ReadFormat(rate, ch, bits);
        const double bytes_per_us = (double)(rate * (int)ch * ((int)bits / 8)) / 1e6;
        if (bytes_per_us <= 0) return time;
        int64_t target_us = (int64_t)time * 1000;
        int64_t byte = (int64_t)((target_us - anchor) / bytes_per_us);
        uint64_t oldest = wp > m_ring.ring_bytes() ? wp - m_ring.ring_bytes() : 0;
        if (byte < (int64_t)oldest) byte = (int64_t)oldest;
        if (byte > (int64_t)wp) byte = (int64_t)wp;
        m_read_pos = (uint64_t)byte;
        return (int64_t)((anchor + (double)m_read_pos / bytes_per_us) / 1000.0);
    }

private:
    void Destroy() { std::lock_guard<std::mutex> lock(m_mutex); m_ring.Detach(); }

    ShmRing m_ring;
    std::mutex m_mutex;
    uint64_t m_wp = 0;
    int64_t m_anchor = -1;
    uint64_t m_generation = 0;
    uint32_t m_active = 0;
    uint64_t m_read_pos = 0;
    int m_rate = sendspin::RATE;
    int m_bytes_per_frame = sendspin::BYTES_PER_FRAME;
};

} // namespace

class CSendspinAddon : public kodi::addon::CAddonBase {
public:
    ADDON_STATUS CreateInstance(const kodi::addon::IInstanceInfo& instance,
                                KODI_ADDON_INSTANCE_HDL& hdl) override {
        if (!instance.IsType(ADDON_INSTANCE_AUDIODECODER)) return ADDON_STATUS_UNKNOWN;
        hdl = new CSendspinDecoder(instance);
        return ADDON_STATUS_OK;
    }
};

ADDONCREATOR(CSendspinAddon)
