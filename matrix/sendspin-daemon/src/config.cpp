#include "config.h"

#include <fstream>
#include <cctype>

namespace {
std::string trim(const std::string& s) {
    size_t b = 0, e = s.size();
    while (b < e && std::isspace((unsigned char)s[b])) b++;
    while (e > b && std::isspace((unsigned char)s[e - 1])) e--;
    return s.substr(b, e - b);
}
} // namespace

bool load_config(const std::string& path, DaemonConfig& out, std::string& err) {
    std::ifstream f(path);
    if (!f) {
        err = "config " + path + " nelze otevrit";
        return false;
    }
    std::string line;
    while (std::getline(f, line)) {
        const size_t hash = line.find('#');
        if (hash != std::string::npos) line = line.substr(0, hash);
        const size_t eq = line.find('=');
        if (eq == std::string::npos) continue;
        const std::string key = trim(line.substr(0, eq));
        const std::string val = trim(line.substr(eq + 1));
        if (key == "server_url") out.server_url = val;
        else if (key == "name") out.name = val;
        else if (key == "device") out.device = val;
        else if (key == "output_delay_ms") out.output_delay_ms = std::atoi(val.c_str());
        else if (key == "kodi_url") out.kodi_url = val;
        else if (key == "kodi_user") out.kodi_user = val;
        else if (key == "kodi_pass") out.kodi_pass = val;
        else if (key == "kodi_stub") out.kodi_stub = val;
        else if (key == "kodi_playlist") out.kodi_playlist = val;
        else if (key == "kodi_device_dummy") out.kodi_device_dummy = val;
        else if (key == "kodi_device_normal") out.kodi_device_normal = val;
        else if (key == "stream_start_cmd") out.stream_start_cmd = val;
        else if (key == "stream_end_cmd") out.stream_end_cmd = val;
        else if (key == "volume_supported") out.volume_supported = (val == "true");
    }
    if (out.server_url.empty()) {
        err = "server_url chybi v " + path;
        return false;
    }
    // state_dir = adresar configu (identity.json + perzistence knihovny)
    const size_t slash = path.find_last_of('/');
    out.state_dir = (slash == std::string::npos) ? "." : path.substr(0, slash);
    return true;
}
