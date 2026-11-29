# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sendspin klient v2 pro Music Assistant - supervizor C++ enginu.
#
# Architektura (python wrapper + C++ daemon):
#  - tento service.py = tenky supervizor (0.3.x vzor audio_proc/mirror_proc):
#    cte settings + guisettings (webserver creds, ALSA device), napise
#    config.conf a spawnuje resources/bin/<machine>/sendspin-daemon jako
#    child proces. Zadna realtime logika v Pythonu - GIL neskodi.
#  - C++ daemon = WS klient (sendspin-cpp referencni knihovna: Noise,
#    time sync, korekce, decode), ALSA direct (master clock), ring tee.
#  - inputstream.sendspin (C++ Kodi addon) cte ring -> PAPlayer
#    (vizualizace/lyrics/OSD).
#
# Párování s MA: identity.json (X25519) v addon_data; pri prvnim pripojeni
# daemon vypise pairing token do logu - vlozit do MA (Players -> Sendspin).

import os
import platform
import subprocess
import time

import xbmc
import xbmcaddon
import xbmcvfs

ADDON_ID = "service.sendspin.konikvranik"
_addon = xbmcaddon.Addon(id=ADDON_ID)
_monitor = xbmc.Monitor()

LOG_MAX_BYTES = 1024 * 1024


def log(msg):
    xbmc.log("[%s] %s" % (ADDON_ID, msg), level=xbmc.LOGINFO)


def sget(name, default=""):
    try:
        v = _addon.getSetting(name)
        return v if v else default
    except Exception:
        return default


def iget(name, default=0):
    try:
        return int(sget(name, str(default)))
    except ValueError:
        return default


def _jsonrpc_value(method, params):
    import json
    try:
        query = json.dumps({"jsonrpc": "2.0", "method": method,
                            "params": params, "id": 1})
        resp = json.loads(xbmc.executeJSONRPC(query))
        return (resp.get("result") or {}).get("value")
    except Exception as exc:
        log("jsonrpc %s failed: %s" % (method, exc))
        return None


def _jsonrpc(method, params):
    import json
    try:
        query = json.dumps({"jsonrpc": "2.0", "method": method,
                            "params": params, "id": 1})
        json.loads(xbmc.executeJSONRPC(query))
    except Exception as exc:
        log("jsonrpc %s failed: %s" % (method, exc))


def _resolve_normal_device(raw, normal_file):
    """Vrati (raw_kodi_device, pcm_jmeno); stale dummy self-heal (0.3.x)."""
    if "hw:Dummy" in raw:
        try:
            with open(normal_file, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            pass
        if not raw or "hw:Dummy" in raw:
            raw = "ALSA:sysdefault:CARD=vc4hdmi0|vc4-hdmi-0 (vc4hdmi0)"
        log("stale dummy device - self-heal na %s" % raw)
        _jsonrpc("Settings.SetSettingValue",
                 {"setting": "audiooutput.audiodevice", "value": raw})
    else:
        try:
            with open(normal_file, "w", encoding="utf-8") as f:
                f.write(raw)
        except OSError:
            pass
    pcm = raw.split("|")[0].replace("ALSA:", "") if raw else \
        "sysdefault:CARD=vc4hdmi0"
    return raw, pcm


def main():
    url = sget("server_url").strip()
    if not url:
        log("server_url prazdny - addon spi")
        while not _monitor.waitForAbort(10):
            pass
        return

    profile = xbmcvfs.translatePath("special://profile")
    data_dir = os.path.join(profile, "addon_data", ADDON_ID)
    os.makedirs(data_dir, exist_ok=True)
    log_path = os.path.join(data_dir, "daemon.log")

    addon_dir = _addon.getAddonInfo("path")
    # (v2: PAPlayer cte ring pres inputstream.sendspin - zadny stub soubor)

    # ALSA device: setting -> guisettings -> default + self-heal
    raw = sget("audio_device").strip()
    if not raw:
        raw = _jsonrpc_value("Settings.GetSettingValue",
                             {"setting": "audiooutput.audiodevice"}) or ""
    normal_file = os.path.join(data_dir, "normal_device.txt")
    raw, pcm = _resolve_normal_device(raw, normal_file)

    # webserver pro Kodi glue (daemon dela device dance + stub pres HTTP
    # JSON-RPC; xbmc bindingy z child procesu nejsou)
    port = _jsonrpc_value("Settings.GetSettingValue",
                          {"setting": "services.webserverport"}) or 8080
    web_on = _jsonrpc_value("Settings.GetSettingValue",
                            {"setting": "services.webserver"})
    if not web_on:
        _jsonrpc("Settings.SetSettingValue",
                 {"setting": "services.webserver", "value": True})
        log("webserver zapnut (Kodi glue potrebuje HTTP JSON-RPC)")
    kodi_user = _jsonrpc_value("Settings.GetSettingValue",
                               {"setting": "services.webserverusername"}) or "kodi"
    kodi_pass = _jsonrpc_value("Settings.GetSettingValue",
                               {"setting": "services.webserverpassword"}) or ""

    # binarka dle platformy
    machine = platform.machine() or "aarch64"
    bin_path = os.path.join(addon_dir, "resources", "bin", machine,
                            "sendspin-daemon")
    if not os.path.exists(bin_path):
        log("daemon binary chybi: %s - addon nemuze bezet" % bin_path)
        return

    # inputstream musi byt enabled (PAPlayer cte ring pres nas virtualni WAV).
    # Kodi je_startup pomaly - retry s cekanim, dokud se to nechytne (jinak
    # pri prvni prehravce visi dialog o povoleni doplnku)
    for _ in range(30):
        st = _jsonrpc_value("Addons.GetAddonDetails",
                            {"addonid": "inputstream.sendspin",
                             "properties": ["enabled"]})
        if st is not None and st.get("enabled"):
            break
        _jsonrpc("Addons.SetAddonEnabled",
                 {"addonid": "inputstream.sendspin", "enabled": True})
        time.sleep(2)

    # zabit osirele daemony z minuleho behu (tvrdy restart Kodi nechava
    # childy zit - pak bezi dve instance na jednom ringu/ALSA)
    subprocess.call(["pkill", "-f", "sendspin-daemon"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)

    # verbose prepinac: vytvor soubor 'verbose' v addon_data pred restartem
    verbose_arg = ["-v"] if os.path.exists(os.path.join(data_dir, "verbose")) else []

    cfg_path = os.path.join(data_dir, "config.conf")
    lines = [
        "server_url=%s" % url,
        "name=%s" % sget("player_name", "Kodi"),
        "device=%s" % pcm,
        "output_delay_ms=%d" % iget("output_delay_ms", 0),
        "volume_supported=%s" % ("true" if sget("enable_volume", "true") == "true"
                                 else "false"),
        "verbose=%s" % ("true" if os.path.exists(
            os.path.join(data_dir, "verbose")) else "false"),
        "kodi_url=http://127.0.0.1:%d" % port,
        "kodi_user=%s" % kodi_user,
        "kodi_pass=%s" % kodi_pass,
        "kodi_stub=sendspin://ring.wav",
        "kodi_playlist=%s" % os.path.join(
            xbmcvfs.translatePath("special://userdata"), "sendspin.m3u"),
        "kodi_device_dummy=ALSA:hw:Dummy|snd-dummy",
        "kodi_device_normal=%s" % raw,
        "stream_start_cmd=%s" % sget("stream_start_cmd"),
        "stream_end_cmd=%s" % sget("stream_end_cmd"),
    ]
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    log("config: url=%s device=%s webserver=%s:%s@127.0.0.1:%d"
        % (url, pcm, kodi_user, "***", port))

    backoff = 3
    proc = None
    while not _monitor.abortRequested():
        try:
            if os.path.getsize(log_path) > LOG_MAX_BYTES:
                os.remove(log_path)
        except OSError:
            pass
        log_f = open(log_path, "ab")
        proc = subprocess.Popen([bin_path, "-c", cfg_path] + verbose_arg,
                                stdin=subprocess.DEVNULL,
                                stdout=log_f, stderr=subprocess.STDOUT)
        log("daemon spusten (pid %d)" % proc.pid)
        while proc.poll() is None and not _monitor.abortRequested():
            time.sleep(2)
        log_f.close()
        if _monitor.abortRequested():
            break
        log("daemon skoncil rc=%s - restart za %d s" % (proc.returncode, backoff))
        if _monitor.waitForAbort(backoff):
            break
        backoff = min(backoff * 2, 30)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    log("koncim")


main()
