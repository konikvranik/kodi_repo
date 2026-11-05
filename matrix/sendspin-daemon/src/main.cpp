// sendspin-daemon - Sendspin klient pro Music Assistant (v2, C++).
//
// Architektura (split zachovan z 0.3.x):
//  - sync audio: ALSA direct (master clock) pres knihovnu sendspin-cpp
//    (protokol + Noise + time sync + korekce = referencni implementace)
//  - tee: ring /dev/shm/sendspin_ring0 ve stejnem okamziku jako ALSA zapis
//    -> audiodecoder.sendspin (Kodi PAPlayer) pro vizu/lyrics/OSD
//  - Kodi glue (device dance, stub play, tagy): F3, zatim stub
//
// Wiring podle examples/basic_client (sendspin-cpp).

#include "alsa_sink.h"
#include "config.h"
#include "file_persistence_provider.h"
#include "kodi_glue.h"
#include "ring_writer.h"
#include "sendspin/client.h"
#include "sendspin/controller_role.h"
#include "sendspin/metadata_role.h"
#include "sendspin/player_role.h"

#include <atomic>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <thread>

using namespace sendspin;

static std::atomic<bool> running{true};
static std::atomic<bool> glue_pos_feedback{false};

static void signal_handler(int) { running.store(false); }

int main(int argc, char* argv[]) {
    std::signal(SIGINT, signal_handler);
    std::signal(SIGTERM, signal_handler);

    std::string config_path;
    bool verbose = false;
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "-c") && i + 1 < argc) {
            config_path = argv[++i];
        } else if (!strcmp(argv[i], "-v")) {
            verbose = true;
        } else if (!strcmp(argv[i], "-h")) {
            std::fprintf(stderr, "Usage: %s [-c config] [-v]\n", argv[0]);
            return 0;
        }
    }
    if (config_path.empty()) {
        const char* home = getenv("HOME");
        config_path = std::string(home ? home : ".") +
                      "/.config/sendspin-daemon/config.conf";
    }

    DaemonConfig conf;
    std::string err;
    if (!load_config(config_path, conf, err)) {
        std::fprintf(stderr, "config: %s\n", err.c_str());
        return 1;
    }
    std::fprintf(stderr, "config: url=%s name=%s device=%s delay=%d ms\n",
                 conf.server_url.c_str(), conf.name.c_str(), conf.device.c_str(),
                 conf.output_delay_ms);

    SendspinClient::set_log_level(verbose ? LogLevel::DEBUG : LogLevel::INFO);

    RingWriter ring;
    if (!ring.open()) {
        std::fprintf(stderr, "ring nedostupny - bezi bez vizualizacni cesty\n");
    }

    AlsaSink sink;

    KodiGlue::Config glue_cfg;
    glue_cfg.url = conf.kodi_url;
    glue_cfg.user = conf.kodi_user;
    glue_cfg.pass = conf.kodi_pass;
    glue_cfg.stub_path = conf.kodi_stub;
    glue_cfg.device_dummy = conf.kodi_device_dummy;
    glue_cfg.device_normal = conf.kodi_device_normal;
    glue_cfg.stream_start_cmd = conf.stream_start_cmd;
    glue_cfg.stream_end_cmd = conf.stream_end_cmd;
    glue_cfg.playlist_path = conf.kodi_playlist;
    glue_cfg.alsa_device = conf.device;
    KodiGlue glue(glue_cfg, ring, sink);

    SendspinClientConfig cfg;
    cfg.name = conf.name;
    cfg.product_name = "sendspin-daemon";
    cfg.manufacturer = "konikvranik";
    cfg.software_version = "0.1.0";
    cfg.server_port = 0; // netluci - jen dial na MA (connect_to)
    // auto-pairing dle MA praxe: guest access v hello + dynamic code na display
    cfg.pairing_code_out_channels = {SendspinPairingCodeChannel::DISPLAY};
    cfg.pairing_code_formats = {SendspinPairingCodeFormat::DIGITS};

    FilePersistenceProvider persist(conf.state_dir + "/identity.json");
    SendspinClient client(std::move(cfg));
    client.set_persistence_provider(&persist);
    // guest access v hello -> MA auto-approvne prehravani bez paringu
    client.set_unpaired_access_enabled(true);

    PlayerRoleConfig pc;
    pc.audio_formats = {
        {SendspinCodecFormat::FLAC, 2, 48000, 16},
        {SendspinCodecFormat::FLAC, 2, 44100, 16},
        {SendspinCodecFormat::PCM, 2, 48000, 16},
        {SendspinCodecFormat::PCM, 2, 44100, 16},
    };
    auto& player = client.add_player(std::move(pc));
    player.set_output_delay_adjustable(true);
    player.update_output_delay((uint16_t)conf.output_delay_ms);
    player.set_volume_adjustable(conf.volume_supported);
    auto& controller = client.add_controller();
    (void)controller;
    auto& metadata = client.add_metadata();

    // --- listenery -----------------------------------------------------------
    // sdileny stav mezi listenery (anchor canonicalizace dle 0.3.x know-how)
    struct StreamState {
        std::atomic<uint32_t> last_progress{0}; // posledni znama MA pozice
    };
    StreamState stream_state;

    struct PlayerListener final : PlayerRoleListener {
        AlsaSink& sink;
        PlayerRole& player;
        MetadataRole& md;
        RingWriter& ring;
        DaemonConfig& c;
        KodiGlue& glue;
        StreamState& state;

        PlayerListener(AlsaSink& s, PlayerRole& p, MetadataRole& m, RingWriter& r, DaemonConfig& c, KodiGlue& g, StreamState& st)
            : sink(s), player(p), md(m), ring(r), c(c), glue(g), state(st) {}

        size_t on_audio_write(uint8_t* data, size_t length, uint32_t timeout_ms) override {
            // tee-drive: ring dostava VSE co lib schedule-i (i behem dance,
            // kdy sink jeste nema device) - Kodi ReadStream nikdy neocekava
            // EOF jen proto, ze ALSA zrovna nebyla ready
            ring.feed(data, length);
            return sink.write(data, length, timeout_ms);
        }

        void on_stream_start() override {
            // jen atomy - startovaci sekvence (dance/seek_write/configure)
            // bezi na glue threadu; main loop zustava responzivni (MA pri
            // seeku ve skupine evictne pomale cleny)
            auto& p = player.get_current_stream_params();
            // format MUSI do headeru hned - jinak Kodi dekoduje WAV s fake
            // 48k rate (PTS bezi 8.1% rychleji nez realny 44.1k feed) a hodiny
            // zaostavaji ~0.8 s za 10 s (drift korekce pak soupeti napravo)
            ring.set_format(p.sample_rate.value_or(48000),
                            p.channels.value_or(2),
                            p.bit_depth.value_or(16));
            glue.set_stream_params(p.sample_rate.value_or(48000),
                                   p.channels.value_or(2),
                                   p.bit_depth.value_or(16));
            // seed fresh song pozice - bez ni zustava song_pos_ == -1 a glue
            // nikdy nespusti startovaci sekvenci
            glue.on_stream_start(md.get_track_progress_ms());
            glue_pos_feedback = true;
            std::fprintf(stderr,
                         ">>> stream start (%s %u Hz %u ch %u bit)\n",
                         p.codec ? (int(*p.codec) == 0 ? "pcm" : "flac") : "?",
                         p.sample_rate.value_or(0), p.channels.value_or(0),
                         p.bit_depth.value_or(0));
        }

        void on_stream_end() override {
            sink.close();
            glue_pos_feedback = false;
            glue.on_stream_end();
            std::fprintf(stderr, ">>> stream end\n");
        }

        void on_volume_changed(uint8_t v) override {
            sink.set_volume(v);
            std::fprintf(stderr, ">>> volume %u\n", v);
            // DAEMON = vlastnik hlasitosti: persist + report zpet MA (main
            // loop thread). Bez reportu si MA novou hodnotu neulozi a pri
            // stream restartu (seek) prepise hlasitost svou stale hodnotou.
            if (volume_path_ && !volume_path_->empty()) {
                if (FILE* f = std::fopen(volume_path_->c_str(), "w")) {
                    std::fprintf(f, "%u\n", (unsigned)v);
                    std::fclose(f);
                }
            }
            player.update_volume(v);
        }
        std::string* volume_path_ = nullptr;

        void on_mute_changed(bool muted) override {
            sink.set_muted(muted);
            std::fprintf(stderr, ">>> mute %d\n", (int)muted);
        }

        void on_output_delay_changed(uint16_t delay_ms) override {
            std::fprintf(stderr, ">>> output delay %u ms\n", delay_ms);
        }
    };
    std::string volume_path = conf.state_dir + "/volume";
    PlayerListener player_listener(sink, player, metadata, ring, conf, glue, stream_state);
    player_listener.volume_path_ = &volume_path;

    sink.set_played_callback([&player](uint32_t frames, int64_t finish_ts_us) {
        player.notify_audio_played(frames, finish_ts_us);
    });

    struct MetadataListener final : MetadataRoleListener {
        KodiGlue& glue;
        RingWriter& ring;
        StreamState& state;
        MetadataListener(KodiGlue& g, RingWriter& r, StreamState& st)
            : glue(g), ring(r), state(st) {}
        void on_metadata(const ServerMetadataStateObject& m) override {
            std::fprintf(stderr, ">>> metadata: %s - %s (progress=%u ms)\n",
                         m.artist.value_or("?").c_str(), m.title.value_or("?").c_str(),
                         m.progress ? m.progress->track_progress : 0u);
            glue.on_metadata(m.title.value_or(""), m.artist.value_or(""),
                             m.album.value_or(""));
            if (m.progress) {
                state.last_progress = m.progress->track_progress;
                glue.on_progress(m.progress->track_progress); // fresh-detekce v glue
                // delka do headeru - MusicPlayer.TimeRemaining pro CU LRC
                // (jinak fallback na vlastni wall timer = lyrics od zacatku)
                ring.set_duration(m.progress->track_duration);
            }
        }
        void on_metadata_clear() override {
            std::fprintf(stderr, ">>> metadata clear\n");
            glue.on_stream_end();
        }
    };
    MetadataListener metadata_listener(glue, ring, stream_state);

    struct ClientListener final : SendspinClientListener {
        void on_pairing_started(const std::string& server) override {
            std::fprintf(stderr, ">>> pairing started: %s\n", server.c_str());
        }
        void on_pairing_succeeded(const std::string& server) override {
            std::fprintf(stderr, ">>> pairing OK: %s\n", server.c_str());
        }
        void on_pairing_failed(const std::string& server, SendspinPairAbortReason) override {
            std::fprintf(stderr, ">>> pairing FAIL: %s\n", server.c_str());
        }
        void on_display_pairing_code(const std::string& code, SendspinPairingCodeFormat) override {
            std::fprintf(stderr, "\n>>> PAIRING CODE: %s (do MA jako Sendspin player)\n\n",
                         code.c_str());
        }
    };
    ClientListener client_listener;

    struct NetProvider final : SendspinNetworkProvider {
        bool is_network_ready() override { return true; }
    };
    NetProvider net;

    player.set_listener(&player_listener);
    metadata.set_listener(&metadata_listener);
    client.set_listener(&client_listener);
    client.set_network_provider(&net);

    glue.start();

    // HLASITOST - daemon je vlastnik (0.3.x model): persist v state_dir,
    // pri startu aplikujeme ulozenou hodnotu a po pripojeni ji reportujeme
    // MA (UI zobrazi daemonuv stav). Bez reportu MA pri stream restartu
    // prepise hlasitost svou stale hodnotou.
    uint8_t saved_volume = 100;
    bool volume_known = false;
    if (FILE* f = std::fopen(volume_path.c_str(), "r")) {
        int v = 0;
        if (std::fscanf(f, "%d", &v) == 1 && v >= 0 && v <= 100) {
            saved_volume = (uint8_t)v;
            volume_known = true;
        }
        std::fclose(f);
    }
    if (volume_known) {
        sink.set_volume(saved_volume);
        std::fprintf(stderr, ">>> volume %u (persist)\n", saved_volume);
    }

    if (!client.start()) {
        std::fprintf(stderr, "client start FAIL\n");
        return 1;
    }
    std::fprintf(stderr, "client_id: %s\n", client.client_id().c_str());
    if (auto token = client.pairing_token()) {
        std::fprintf(stderr, "pairing token: %s\n", token->c_str());
    }

    std::fprintf(stderr, "pripojuji na %s\n", conf.server_url.c_str());
    client.connect_to(conf.server_url);

    // reconnect: lib nedialuje sam po ztrate spojeni (MA restartuje spojeni
    // pri zmene trust levelu, site vypadavaji) - host musi znovu connect_to
    bool was_connected = false;
    auto last_attempt = std::chrono::steady_clock::now() - std::chrono::seconds(60);
    int retry_delay_s = 5;
    while (running.load()) {
        client.loop();
        bool connected_now = client.is_connected();
        if (connected_now && !was_connected) {
            std::fprintf(stderr, ">>> pripojeno k MA\n");
            retry_delay_s = 5;
            if (volume_known) {
                player.update_volume(saved_volume);
                std::fprintf(stderr, ">>> volume %u reportovano MA\n", saved_volume);
            }
        }
        if (!connected_now) {
            auto now = std::chrono::steady_clock::now();
            if (was_connected) {
                std::fprintf(stderr, ">>> spojeni ztraceno - reconnect\n");
                last_attempt = now; // prvni pokus hned, ale az po teto iteraci
            }
            auto since = std::chrono::duration_cast<std::chrono::seconds>(
                             now - last_attempt)
                             .count();
            if (since >= retry_delay_s) {
                std::fprintf(stderr, ">>> reconnect pokus\n");
                client.connect_to(conf.server_url);
                last_attempt = now;
                retry_delay_s = std::min(retry_delay_s * 2, 60);
            }
        }
        was_connected = connected_now;
        // song pozice pro glue - jen kdyz bezi stream (pos <0 = inactive drzi
        // glue sam; tick s realnou hodnotou az po stream startu)
        if (glue_pos_feedback.load()) {
            glue.tick(metadata.get_track_progress_ms());
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }

    std::fprintf(stderr, "koncim\n");
    client.stop();
    glue.stop();
    sink.close();
    ring.close();
    return 0;
}
