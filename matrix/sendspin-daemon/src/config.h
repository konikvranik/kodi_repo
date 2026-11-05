// Konfigurace daemonu - jednoduchy key=value format (# komentar).
// Cesta: ~/.config/sendspin-daemon/config.conf (prebito -c).
#pragma once
#include <string>

struct DaemonConfig {
    std::string server_url;             // ws://host:port/sendspin (povinny)
    std::string name = "Kodi";          // friendly name v MA
    std::string device = "sysdefault:CARD=vc4hdmi0"; // ALSA PCM jmeno
    int output_delay_ms = 0;
    std::string state_dir;              // adresar configu (identity.json)
    // Kodi glue (vizualizace/lyrics pres PAPlayer) - vsechny prazdne = off
    std::string kodi_url;               // http://127.0.0.1:8080
    std::string kodi_user, kodi_pass;   // webserver basic auth
    std::string kodi_stub = "sendspin://ring.wav"; // protokol resi inputstream.sendspin
    std::string kodi_playlist; // realna cesta M3U s tagy; prazdne = open URL primo
    std::string kodi_device_dummy;      // ALSA:hw:Dummy|snd-dummy
    std::string kodi_device_normal;     // kam vratit po streamu
    // hooky (0.3.x parity - sb-eq apod.)
    std::string stream_start_cmd;
    std::string stream_end_cmd;
    bool volume_supported = true; // role volume configurable (spec)
};

bool load_config(const std::string& path, DaemonConfig& out, std::string& err);
