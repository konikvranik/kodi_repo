// Kodi glue - JSON-RPC ovladani PAPlayeru (analogie bridge/dummy z 0.3.x).
// Vlastni thread (HTTP nesmi blokovat lib main loop - loop() ma byt ~10ms).
//  - stream start: device dance -> Player.Open(stub, tags)
//  - tick 250 ms: drift |kodi_time - song_pos| > 1.5 s -> Player.Seek
//  - stream end: Player.Stop + restore device
// Song pozice = metadata role (server-synced interpolace) - stejna timeline
// jako audio v sync tasku.
#pragma once
#include <atomic>
#include <cstdint>
#include <mutex>
#include <string>
#include <thread>

class RingWriter;
class AlsaSink;

class KodiGlue {
public:
    // MA metadata progress VEDI pred skutecne slysitelnym audiem o ~0.9 s
    // (send-ahead/jitter buffer; bench: pos = HTTP elapsed + 1.03 s pri
    // dokonalém stavu, mereno 2x nezavisle). Bez korekce korekce rigoruji
    // k leading referenci a hodi Kodi +3 s dopredu (lyrics pozde).
    static constexpr int PROGRESS_LEAD_MS = 900;
    // Player.Seek landing lag (AE refill po seeku) - target bias
    static constexpr int REFILL_MS = 800;
    struct Config {
        std::string url;            // http://kodi:8080 (prazdny = glue off)
        std::string user, pass;     // basic auth (kodi webserver)
        std::string stub_path;      // special://userdata/sendspin-stub.wav
        std::string device_dummy;   // ALSA:hw:Dummy|snd-dummy (prazdne = bez dance)
        std::string device_normal;  // k cemu se vratit po streamu
        std::string stream_start_cmd; // hook po stream startu (sb-eq)
        std::string playlist_path;    // kam psat M3U s tagy (realna cesta)
        std::string alsa_device;      // ALSA PCM jmeno pro sink configure
        std::string stream_end_cmd;   // hook po stream endu
    };

    KodiGlue(Config c, RingWriter& ring, AlsaSink& sink);
    ~KodiGlue();

    void start();
    void stop();

    // synchronni device dance (main loop thread, ~1.3 s) - musi bezet PRED
    // otevrenim ALSA sinku, jinak EBUSY (Kodi drzi normal device)
    bool dance_to_dummy();

    // z main loop threadu (listenery) - jen atomy/fronta, zadne IO
    // (tagy si glue pamatuje z on_metadata; open po startu je s nimi)
    void set_stream_params(uint32_t rate, uint32_t channels, uint32_t bits);
    void on_stream_start(uint32_t start_pos_ms); // seed song_pos_ (spousti sekvenci)
    void on_stream_end();
    void on_metadata(const std::string& title, const std::string& artist,
                     const std::string& album);
    void on_progress(uint32_t track_progress_ms); // fresh pozice z MetadataListeneru
    void tick(uint32_t song_pos_ms); // -1 = inactive

    // tagy pro audiodecoder ReadTag (JSON v /dev/shm)
    static void write_tags_file(const std::string& title, const std::string& artist,
                                const std::string& album);

private:
    void run();
    bool rpc(const std::string& method, const std::string& params,
             std::string* result);
    void open_stub();
    void stop_and_restore();
    bool seek_kodi(int pos_ms); // absolutni Player.Seek (helper pro vsechny korekce)
    void write_songpos(int pos_ms); // audible pozice pro CU LRC (/dev/shm)
    bool wait_fresh_metadata(); // ceka na WS metadata noveho streamu (false = timeout)
    int kodi_time_ms();
    void run_hook_(const std::string& cmd);
    int player_id(); // aktivni playerid (cache; -1 kdyz nic nehraje)

    Config conf_;
    std::atomic<bool> running_{false};
    std::atomic<int> song_pos_{-1};      // <0 = stream neaktivni
    std::atomic<uint32_t> fresh_pos_{0}; // posledni progress z WS metadat
    std::atomic<uint64_t> fresh_gen_{0}; // cita metadata zpravy (fresh-detekce)
    std::atomic<uint64_t> start_gen_{0}; // gen v okamziku stream startu
    std::atomic<bool> open_dirty_{false};
    std::mutex tags_mu_;
    std::string title_, artist_, album_;
    std::thread thread_;

    // thread-only stav
    bool active_ = false;
    bool device_switched_ = false;
    bool seek_done_ = false; // jedna absolutni korekce po open (PAPlayer clock)
    bool konzumace_ = false; // log "PAPlayer konzumuje" jen jednou
    int64_t last_seek_ms_ = 0;
    int64_t post_seek_until_ = 0; // 30 s po seeku ostrejsi drift tolerance
    int64_t open_at_ms_ = 0;
    int64_t stream_end_ms_ = 0;
    int m_playerid = -1; // z GetActivePlayers (0/1 podle Kodi)
    std::string auth_header_;
    RingWriter& ring_;
    AlsaSink& sink_;
    std::atomic<uint32_t> s_rate_{48000}, s_ch_{2}, s_bits_{16};
};
