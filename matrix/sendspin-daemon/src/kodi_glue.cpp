#include "kodi_glue.h"

#include "alsa_sink.h"
#include "ring_writer.h"

#include <arpa/inet.h>
#include <cstdio>
#include <cstdlib>
#include <sys/stat.h>
#include <cstring>
#include <ctime>
#include <netdb.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

namespace {

std::string b64(const std::string& in) {
    static const char* T = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    int val = 0, bits = 0;
    for (unsigned char c : in) {
        val = (val << 8) | c;
        bits += 8;
        while (bits >= 6) {
            bits -= 6;
            out += T[(val >> bits) & 0x3F];
        }
    }
    if (bits > 0) out += T[(val << (6 - bits)) & 0x3F];
    while (out.size() % 4) out += '=';
    return out;
}

// drobny JSON vyber cisla podle klice ("seconds":123) - staci pro Kodi time
int json_int(const std::string& s, const char* key, int def = 0) {
    std::string pat = "\"" + std::string(key) + "\":";
    size_t p = s.find(pat);
    if (p == std::string::npos) return def;
    p += pat.size();
    return std::atoi(s.c_str() + p);
}

bool json_has_error(const std::string& s) {
    return s.find("\"error\"") != std::string::npos;
}

int64_t now_steady_ms() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::steady_clock::now().time_since_epoch())
        .count();
}

int player_id_from_active(const std::string& resp) {
    // napr. {"result":[{"playerid":1,"type":"audio"}...]}
    size_t p = resp.find("\"playerid\":");
    if (p != std::string::npos) {
        p += 11;
        while (p < resp.size() && resp[p] == ' ') p++;
        return std::atoi(resp.c_str() + p);
    }
    p = resp.find("playerid");
    if (p == std::string::npos) return -1;
    p += 8;
    while (p < resp.size() && (resp[p] == ':' || resp[p] == ' ' || resp[p] == '"')) p++;
    return std::atoi(resp.c_str() + p);
}

} // namespace

KodiGlue::KodiGlue(Config c, RingWriter& ring, AlsaSink& sink)
    : conf_(std::move(c)), ring_(ring), sink_(sink) {
    if (!conf_.user.empty()) {
        auth_header_ = "Authorization: Basic " +
                       b64(conf_.user + ":" + conf_.pass) + "\r\n";
    }
}

KodiGlue::~KodiGlue() { stop(); }

void KodiGlue::start() {
    if (conf_.url.empty()) {
        std::fprintf(stderr, "glue: kodi_url prazdny - Kodi glue off\n");
        return;
    }
    running_ = true;
    thread_ = std::thread(&KodiGlue::run, this);
}

void KodiGlue::stop() {
    running_ = false;
    if (thread_.joinable()) thread_.join();
}

void KodiGlue::on_stream_start(uint32_t start_pos_ms) {
    // seed aktualni song pozice - bez ni zustava song_pos_ == -1 a glue
    // nikdy nespusti startovaci sekvenci (tick() seeduje az od kladne hodnoty)
    song_pos_ = (int)start_pos_ms;
    start_gen_ = fresh_gen_.load();
}

void KodiGlue::on_stream_end() { song_pos_ = -1; }

void KodiGlue::on_progress(uint32_t track_progress_ms) {
    fresh_pos_ = track_progress_ms;
    fresh_gen_++;
}

// Ceka az do prijeti WS metadata zpravy pro aktualni stream - seed ze
// stream startu muze byt STARY (nova pozice leti zpravou az ~100-500 ms po
// stream startu; bez cekani seekuje B-path na starou pozici - presne to
// se stalo: ring seek na 114000 misto 30283).
bool KodiGlue::wait_fresh_metadata() {
    // metadata tohoto streamu uz došla (typicky pri rychlem restartu po
    // seeku) - hned pokracuj, jinak cekej na zpravu max 2.5 s
    if (fresh_gen_.load() != start_gen_.load()) return true;
    const int64_t wait0 = now_steady_ms();
    while (running_.load() && fresh_gen_.load() == start_gen_.load() &&
           now_steady_ms() - wait0 < 2500)
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    return fresh_gen_.load() != start_gen_.load();
}

void KodiGlue::on_metadata(const std::string& title, const std::string& artist,
                           const std::string& album) {
    {
        std::lock_guard<std::mutex> lock(tags_mu_);
        if (title_ != title || artist_ != artist || album_ != album) {
            title_ = title;
            artist_ = artist;
            album_ = album;
            if (song_pos_ >= 0) open_dirty_ = true; // novy tag = reopen s tagy
        }
    }
    write_tags_file(title, artist, album);
}

void KodiGlue::write_tags_file(const std::string& title, const std::string& artist,
                               const std::string& album) {
    // prazdne metadata (mezi tracky / po endu) NESMI prepsat posledni tagy -
    // Kodi ReadTag cte soubor pri (re)open stubu
    if (title.empty() && artist.empty() && album.empty()) return;
    auto esc = [](const std::string& s) {
        std::string o;
        for (char c : s) {
            if (c == '"' || c == '\\') o += '\\';
            o += c;
        }
        return o;
    };
    FILE* f = std::fopen("/dev/shm/sendspin_tags.json", "w");
    if (!f) return;
    std::fprintf(f, "{\"title\":\"%s\",\"artist\":\"%s\",\"album\":\"%s\"}\n",
                 esc(title).c_str(), esc(artist).c_str(), esc(album).c_str());
    std::fclose(f);
    ::chmod("/dev/shm/sendspin_tags.json", 0644);
}

void KodiGlue::set_stream_params(uint32_t rate, uint32_t channels, uint32_t bits) {
    s_rate_ = rate;
    s_ch_ = channels;
    s_bits_ = bits;
}

void KodiGlue::tick(uint32_t song_pos_ms) {
    if (song_pos_ >= 0) {
        int pos = (int)song_pos_ms - PROGRESS_LEAD_MS;
        if (pos < 0) pos = 0;
        song_pos_ = pos;
        // SONG POS pro CU LRC: kiosk Kodi (21.3 rpt) ignoruje Player.Seek pro
        // audio (hodiny 0-based od open) - lyrics z Kodi casu jdou OD ZACATKU.
        // Autenticka audible pozice jde rovnou z daemonu do /dev/shm (20x/s);
        // pri pauze se soubor neprepisuje -> pozice zamrzne korektne.
        // POZOR: dokud nedorazila fresh metadata noveho streamu, interpolace
        // bezi ze STAREHO base - psanim bysme lyrics hodili na starou pozici
        // (az za konec textu = "zmizely"). B-path zapise spravnou hodnotu
        // hned po seeku; tick pise az od fresh metadata.
        if (fresh_gen_.load() != start_gen_.load())
            write_songpos(pos);
    }
}

void KodiGlue::run_hook_(const std::string& cmd) {
    if (cmd.empty()) return;
    // fire-and-forget: shell v pozadi, neblokuje glue thread
    std::string full = cmd + " &";
    int rc = std::system(full.c_str());
    (void)rc;
}

void KodiGlue::run() {
    std::fprintf(stderr, "glue: thread start (%s)\n", conf_.url.c_str());
    while (running_.load()) {
        std::this_thread::sleep_for(std::chrono::milliseconds(250));
        int64_t now_ms = now_steady_ms();
        int pos = song_pos_.load();
        if (pos < 0) {
            if (active_) {
                // Grace period 2.5 s - stream end muze byt seek nebo prechod skladby.
                // Okamzity stop nici prehravani v Kodi a vyvolava race condition.
                if (stream_end_ms_ == 0) {
                    stream_end_ms_ = now_ms;
                } else if (now_ms - stream_end_ms_ > 2500) {
                    stop_and_restore();
                    active_ = false;
                    stream_end_ms_ = 0;
                }
            }
            continue;
        }
        stream_end_ms_ = 0;
        if (!active_) {
            // startovaci sekvence na glue threadu (main loop zustava
            // responzivni - MA pri seeku ve skupine evictne pomale cleny)
            dance_to_dummy();
            int pos = (wait_fresh_metadata() ? (int)fresh_pos_.load()
                                             : song_pos_.load()) -
                      PROGRESS_LEAD_MS;
            if (pos < 0) pos = 0;
            ring_.seek_write((int64_t)pos);
            sink_.configure(conf_.alsa_device, s_rate_.load(), (uint8_t)s_ch_.load(),
                            (uint8_t)s_bits_.load());
            open_stub();
            active_ = true;
            last_seek_ms_ = 0;
            seek_done_ = false;
            konzumace_ = false;
            post_seek_until_ = now_steady_ms() + 30000;
            open_at_ms_ = now_steady_ms();
            run_hook_(conf_.stream_start_cmd);
            continue;
        }
        // Rychly restart streamu (MA seek / prechod skladby: stream end ->
        // stream start do 2.5 s, grace tak nespusti stop_and_restore).
        // on_stream_end zavrel ALSA sink - bez reconfigure by zbyl ticho
        // (korektni pacing, MA nic nepozna). KONTINUALNI MODEL: ring se jen
        // reanchoruje (byte proud bezi NEPRERUSENE, zadny PTS skok - in-stream
        // Player.Seek je bezpecny; stary seek_write byte-jump zmrzol PAPlayer
        // pres ActiveAE sync error). Reopen stubu zbyva jen pro zmenu tagu.
        if (!sink_.configured()) {
            dance_to_dummy(); // idempotentni no-op dokud Kodi drzi dummy
            int cur = (wait_fresh_metadata() ? (int)fresh_pos_.load()
                                             : song_pos_.load()) -
                      PROGRESS_LEAD_MS;
            if (cur >= 0) {
                sink_.configure(conf_.alsa_device, s_rate_.load(),
                                (uint8_t)s_ch_.load(), (uint8_t)s_bits_.load());
                std::fprintf(stderr,
                             "glue: restart streamu - in-stream seek na %d ms + reanchor\n",
                             cur);
                // Poradi je jedno: SeekStream(cur) i reanchor(cur) mapuji cur
                // na zivy tail pres aktualni anchor (race-immune).
                // REFILL bias: seek dolezi o ~REFILL_MS, takze cilime dal.
                if (seek_kodi(cur + REFILL_MS)) {
                    seek_done_ = true;
                } else {
                    seek_done_ = false; // absol blok zopakuje s 1 s retry
                }
                ring_.reanchor((int64_t)cur);
                write_songpos(cur); // ihned spravna pozice - lyrics neskoči na starou
                konzumace_ = true;
                last_seek_ms_ = now_ms;
                post_seek_until_ = now_ms + 30000;
            }
            continue;
        }
        bool dirty = open_dirty_.exchange(false);
        if (dirty) {
            open_stub(); // reopen kvuli novym tagum
            open_at_ms_ = now_ms;
            seek_done_ = false;
            continue;
        }
        // Absolutni korekce po open: PAPlayer hodiny = absolutni song cas diky
        // inputstream virtualnimu WAV (seek pres ffmpeg funguje). RETRY dokud
        // nezabere: po open PAPlayer jeste nepousti (bufferuje) -> Player.Seek
        // je tichy no-op; probehne, jakmile zacne konzumovat (kodi time > 1 s).
        if (!seek_done_) {
            int kt = kodi_time_ms();
            if (kt > 1000) {
                if (!konzumace_) {
                    konzumace_ = true;
                    std::fprintf(stderr,
                                 "glue: PAPlayer konzumuje (kodi %d ms) - seek korekce aktivni\n",
                                 kt);
                }
                int drift = kt - pos;
                // retry az po 1 s: -32100 (Kodi refuse behem bufferovani) nesmi
                // seek_done_ zablokovat - jinak Kodi zustane na ~1 s a cooldowny
                // korekci to nedoplni vcas (lyrics by jely od zacatku)
                if (std::abs(drift) <= 2500) {
                    seek_done_ = true; // v toleranci - netreba seek
                } else if (now_ms - last_seek_ms_ > 1000) {
                    last_seek_ms_ = now_ms;
                    // REFILL bias: Player.Seek dolezi o ~REFILL_MS (AE refill),
                    // cilime o tolik dal - landing = pos deterministicky
                    int target = pos + REFILL_MS;
                    if (target < 0) target = 0;
                    if (seek_kodi(target)) {
                        seek_done_ = true;
                        std::fprintf(stderr, "glue: pocatecni seek na %d ms (kodi %d, drift %d)\n",
                                     target, kt, drift);
                    }
                }
            }
            continue;
        }
        // drift korekce (min 10 s mezi seeky, tolerance 2.5 s). 30 s po seeku
        // ostrejsi rezim (tolerance 0.5 s), ale PRVNI evaluace az po 12 s -
        // interp metadata pozice + PAPlayer refill se musi usadit, jinak
        // korekce strili na transientni hodnotu (limit cycle +-3 s po seeku).
        const bool post_seek = now_ms < post_seek_until_;
        const int64_t since_seek = now_ms - last_seek_ms_;
        if (since_seek > (post_seek ? (since_seek < 19000 ? 12000 : 7000) : 10000)) {
            int kodi = kodi_time_ms();
            if (kodi >= 0) {
                int drift = kodi - pos;
                if (std::abs(drift) > (post_seek ? 500 : 2500)) {
                    last_seek_ms_ = now_ms; // VZDY nastavit cooldown pred seekem
                    // REFILL bias deterministicky: target = pos + REFILL_MS,
                    // landing = target - REFILL_MS = pos (zadne ucebni cykly)
                    int target = pos + REFILL_MS;
                    if (target < 0) target = 0;
                    if (seek_kodi(target)) {
                        post_seek_until_ = now_ms + 30000;
                        std::fprintf(stderr, "glue: seek korekce %d ms (kodi %d)%s\n",
                                     drift, kodi, post_seek ? " [post-seek]" : "");
                    }
                }
            }
        }
    }
    if (active_) {
        stop_and_restore();
        run_hook_(conf_.stream_end_cmd);
    }
}

bool KodiGlue::rpc(const std::string& method, const std::string& params,
                   std::string* result) {
    // http://host:port rozdel
    std::string url = conf_.url.substr(7); // za "http://"
    size_t colon = url.find(':');
    if (colon == std::string::npos) return false;
    std::string host = url.substr(0, colon);
    int port = std::atoi(url.c_str() + colon + 1);

    std::string body = "{\"jsonrpc\":\"2.0\",\"method\":\"" + method +
                       "\",\"params\":" + params + ",\"id\":1}";
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo* ai = nullptr;
    if (getaddrinfo(host.c_str(), std::to_string(port).c_str(), &hints, &ai) != 0)
        return false;
    int fd = -1;
    for (addrinfo* p = ai; p; p = p->ai_next) {
        fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd < 0) continue;
        timeval tv{5, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        if (connect(fd, p->ai_addr, p->ai_addrlen) == 0) break;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(ai);
    if (fd < 0) return false;

    std::string req = "POST /jsonrpc HTTP/1.1\r\nHost: " + host + "\r\n" +
                      auth_header_ +
                      "Content-Type: application/json\r\nConnection: close\r\n"
                      "Content-Length: " + std::to_string(body.size()) + "\r\n\r\n" + body;
    bool ok = false;
    if (write(fd, req.data(), req.size()) == (ssize_t)req.size()) {
        std::string resp;
        char buf[4096];
        ssize_t n;
        while ((n = read(fd, buf, sizeof(buf))) > 0) resp.append(buf, n);
        size_t brace = resp.find("{");
        if (brace != std::string::npos) {
            std::string json_part = resp.substr(brace);
            if (result) *result = json_part;
            ok = true;
        }
    }
    close(fd);
    return ok;
}

bool KodiGlue::dance_to_dummy() {
    if (conf_.url.empty() || conf_.device_dummy.empty()) return false;
    std::string res;
    char params[256];
    snprintf(params, sizeof(params), "{\"setting\":\"audiooutput.audiodevice\"}");
    std::string cur;
    if (!rpc("Settings.GetSettingValue", params, &cur) ||
        cur.find(conf_.device_dummy) != std::string::npos)
        return false; // uz na dummy (nebo RPC fail)
    snprintf(params, sizeof(params),
             "{\"setting\":\"audiooutput.audiodevice\",\"value\":\"%s\"}",
             conf_.device_dummy.c_str());
    if (!rpc("Settings.SetSettingValue", params, &res)) return false;
    device_switched_ = true;
    std::fprintf(stderr, "glue: device na dummy\n");
    std::this_thread::sleep_for(std::chrono::milliseconds(1200));
    return true;
}

void KodiGlue::open_stub() {
    std::string title, artist, album;
    {
        std::lock_guard<std::mutex> lock(tags_mu_);
        title = title_;
        artist = artist_;
        album = album_;
    }
    dance_to_dummy(); // idempotentni (no-op pokud uz dummy)
    char params[1024];
    if (!conf_.playlist_path.empty()) {
        // M3U s tagy: EXTINF/EXTARTIST jdou do UI i CU LRC lyrics lookup;
        // KODIPROP inputstream+mimetype vybere nas inputstream + PAPlayer
        auto esc = [](const std::string& x) {
            std::string o;
            for (char c : x) {
                if (c == '\n' || c == '\r') continue;
                o += c;
            }
            return o;
        };
        std::string t = esc(title), ar = esc(artist), al = esc(album);
        FILE* f = std::fopen(conf_.playlist_path.c_str(), "w");
        if (f) {
            std::fprintf(f, "#EXTM3U\n");
            if (!t.empty() || !ar.empty())
                std::fprintf(f, "#EXTINF:0,%s%s%s\n", ar.c_str(),
                             (!ar.empty() && !t.empty()) ? " - " : "", t.c_str());
            if (!ar.empty()) std::fprintf(f, "#EXTARTIST:%s\n", ar.c_str());
            if (!al.empty()) std::fprintf(f, "#EXTALB:%s\n", al.c_str());
            std::fprintf(f, "#KODIPROP:inputstream=inputstream.sendspin\n");
            std::fprintf(f, "#KODIPROP:mimetype=audio/wav\n");
            std::fprintf(f, "%s\n", conf_.stub_path.c_str());
            std::fclose(f);
            ::chmod(conf_.playlist_path.c_str(), 0644);
        }
        std::string body = "{\"item\":{\"file\":\"" + conf_.playlist_path +
                           "\"},\"options\":{}}";
        snprintf(params, sizeof(params), "%s", body.c_str());
    } else {
        // fallback: open URL primo (bez tagu)
        std::string body = "{\"item\":{\"file\":\"" + conf_.stub_path +
                           "\"},\"options\":{}}";
        snprintf(params, sizeof(params), "%s", body.c_str());
    }
    std::string res;
    m_playerid = -1;
    if (rpc("Player.Open", params, &res) && !json_has_error(res)) {
        std::fprintf(stderr, "glue: stub open (%s - %s)\n", artist.c_str(),
                     title.c_str());
    } else {
        std::fprintf(stderr, "glue: stub open FAIL: %s\n", res.c_str());
    }
}

// Audible pozice pro CU LRC lyrics (/dev/shm, cte ji refresh() 20x/s).
// Pri pauze (tick nejede) se neprepisuje -> pozice korektne zamrza.
void KodiGlue::write_songpos(int pos_ms) {
    FILE* f = std::fopen("/dev/shm/sendspin_songpos", "w");
    if (f) {
        std::fprintf(f, "%.1f\n", (double)pos_ms / 1000.0);
        std::fclose(f);
        ::chmod("/dev/shm/sendspin_songpos", 0644);
    }
}

bool KodiGlue::seek_kodi(int pos_ms) {
    int pid = player_id();
    if (pid < 0) return false;
    int ms = pos_ms % 1000;
    int s = (pos_ms / 1000) % 60;
    int m = (pos_ms / 60000) % 60;
    int h = pos_ms / 3600000;
    char params[256];
    snprintf(params, sizeof(params),
             "{\"playerid\":%d,\"value\":{\"time\":{\"hours\":%d,"
             "\"minutes\":%d,\"seconds\":%d,\"milliseconds\":%d}}}",
             pid, h, m, s, ms);
    std::string res;
    if (rpc("Player.Seek", params, &res) && !json_has_error(res)) return true;
    std::fprintf(stderr, "glue: Player.Seek FAIL: res=%s\n", res.c_str());
    return false;
}

void KodiGlue::stop_and_restore() {
    std::string res;
    int pid = player_id();
    if (pid >= 0) {
        char params[64];
        snprintf(params, sizeof(params), "{\"playerid\":%d}", pid);
        rpc("Player.Stop", params, &res);
    }
    m_playerid = -1;
    std::fprintf(stderr, "glue: stop\n");
    if (device_switched_ && !conf_.device_normal.empty()) {
        char params[256];
        snprintf(params, sizeof(params),
                 "{\"setting\":\"audiooutput.audiodevice\",\"value\":\"%s\"}",
                 conf_.device_normal.c_str());
        if (rpc("Settings.SetSettingValue", params, &res))
            std::fprintf(stderr, "glue: device zpet na normal\n");
        device_switched_ = false;
    }
}

int KodiGlue::kodi_time_ms() {
    int pid = player_id();
    if (pid < 0) return -1;
    std::string res;
    char pid_params[64];
    snprintf(pid_params, sizeof(pid_params),
             "{\"playerid\":%d,\"properties\":[\"time\"]}", pid);
    if (!rpc("Player.GetProperties", pid_params, &res) || json_has_error(res)) {
        m_playerid = -1;
        return -1;
    }
    int h = json_int(res, "hours");
    int m = json_int(res, "minutes");
    int s = json_int(res, "seconds");
    int ms = json_int(res, "milliseconds");
    return ((h * 60 + m) * 60 + s) * 1000 + ms;
}

int KodiGlue::player_id() {
    if (m_playerid >= 0) return m_playerid;
    std::string res;
    if (rpc("Player.GetActivePlayers", "{}", &res) && !json_has_error(res)) {
        int pid = player_id_from_active(res);
        if (pid >= 0) {
            m_playerid = pid;
            std::fprintf(stderr, "glue: detekovan aktivni playerid=%d\n", m_playerid);
            return m_playerid;
        }
    }
    return -1;
}
