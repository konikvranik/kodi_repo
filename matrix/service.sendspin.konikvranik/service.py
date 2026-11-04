# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sendspin klient pro Music Assistant jako Kodi service addon.
#
# Architektura "split" (overeno na kiosku experimentem 3. 11. 2026):
#  - sync audio jde direct na ALSA device prevzaty z guisettings Kodi
#    (mimo Kodi AE - buffering Kodi playeru neumi +-1 ms sync)
#  - Kodi se behem streamu prepnout na virtualni vystup snd-dummy a hraje
#    dummy loop - tim zustava CELY nativni UI: fullscreen vizualizer
#    (okno 12006 s uzivatelovym vizualizerem), music OSD, CEC ovladani,
#    CU LRC Lyrics (karaoke dle tagu aktualni skladby)
#  - SW volume ridi MA (group volume) jako gain na streamu; master volume
#    Kodi/AV zustava netknuta
#
# Vendorovane knihovny v lib/ (websocket-client, noiseprotocol, audioop-lts);
# cryptography se ocekava jako systemovy python3-cryptography.

import os
import sys

ADDON_PATH = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ADDON_PATH, "lib"))
sys.path.insert(0, ADDON_PATH)

import xbmc
import xbmcaddon
import xbmcvfs

ADDON_ID = "service.sendspin.konikvranik"
_addon = xbmcaddon.Addon(id=ADDON_ID)


def log(msg):
    xbmc.log("[%s] %s" % (ADDON_ID, msg), level=xbmc.LOGINFO)


_monitor = xbmc.Monitor()


def main():
    # getSetting (string API) misto getSettingBool/Int - odolne proti cache
    # definic settings v Addons33.db (TypeError: Invalid setting type)
    def sget(name, default=""):
        try:
            val = _addon.getSetting(name)
            return val if val else default
        except Exception:
            return default

    def bget(name, default=False):
        return sget(name, str(default)).lower() == "true"

    def iget(name, default=0):
        try:
            return int(sget(name, str(default)))
        except ValueError:
            return default

    url = sget("server_url").strip()
    if not url:
        log("neni nastaven server_url - addon spi")
        while not _monitor.waitForAbort(5):
            pass
        return

    name = sget("player_name").strip() or "Kodi"
    psk = sget("psk").strip()
    output_delay_ms = iget("output_delay_ms")
    device_setting = sget("audio_device").strip()

    import xbmcgui  # noqa: F401  (iniciace GUI threading prostredi)
    from sendspin.audio_alsa import device_from_kodi_setting
    from sendspin.audio_proxy import AudioProxy
    from sendspin.bridge import MaBridge
    from sendspin.client import SendspinClient
    from sendspin.dummy import DummyDirector

    identity_dir = os.path.join(xbmcvfs.translatePath("special://profile"),
                                "addon_data", ADDON_ID)

    if device_setting:
        device_raw = device_setting
    else:
        device_raw = _jsonrpc_value("Settings.GetSettingValue",
                                    {"setting": "audiooutput.audiodevice"}) or ""
    if "hw:Dummy" in device_raw:
        # stale dummy z predchozi session - pro NAS engine (i pro handover
        # self-heal) pouzijeme normalni device perzistovany v addon_data
        try:
            with open(os.path.join(identity_dir, "normal_device.txt"),
                      "r", encoding="utf-8") as f:
                device_raw = f.read().strip()
        except OSError:
            pass
        if not device_raw or "hw:Dummy" in device_raw:
            device_raw = ("ALSA:sysdefault:CARD=vc4hdmi0"
                          "|vc4-hdmi-0 (vc4hdmi0)")
        log("stale dummy device - self-heal na %s" % device_raw)
    device = device_from_kodi_setting(device_raw)
    log("ALSA vystupni device: %s (url=%s, player=%s)" % (device, url, name))

    # perzistence volume Sendspinu (nezavisla na Kodi master volume -
    # ten ma zustat 100% pro UI a ne-passthrough filmy)
    volume_file = os.path.join(identity_dir, "volume.txt")

    def load_volume(default=100):
        try:
            with open(volume_file, "r", encoding="utf-8") as f:
                return max(0, min(100, int(f.read().strip())))
        except (OSError, ValueError):
            return default

    def save_volume(vol, muted):
        try:
            os.makedirs(identity_dir, exist_ok=True)
            with open(volume_file, "w", encoding="utf-8") as f:
                f.write(str(int(vol)))
        except OSError:
            pass

    initial_volume = load_volume(100)
    log("pocatecni volume Sendspinu: %d" % initial_volume)

    client = SendspinClient(url, identity_dir, name,
                            psk.encode() if psk else None,
                            output_delay_ms=output_delay_ms,
                            volume_supported=bget("enable_volume", True),
                            initial_volume=initial_volume,
                            log=log)
    client._persist_volume_cb = save_volume
    # mirror HTTP server v SAMOSTATNEM PROCESU - xbmc binding (seekTime
    # apod.) drzi GIL addonu, dokud Kodi ceka na mirror data; mirror ve
    # stejnem Pythonu by se zablokoval sam se sebou (3x 21 s, 4. 11. 2026)
    from sendspin.mirror_proxy import MirrorProxy  # noqa: PLC0415
    mirror = MirrorProxy(log=log)
    # audio engine v SAMOSTATNEM PROCESU (audio_proc) - GIL Kodi nesmi
    # moct stradat audio vlakno (drop-stormy cely den 4. 11. 2026);
    # pocatecni volume jde pres argv - UDP 'V' hned po spawnu se ztrati
    audio = AudioProxy(device, initial_volume=initial_volume, log=log)
    client._audio_feed_cb = audio.feed
    client._audio_time_cb = audio.time_update
    client._audio_shift_cb = audio.shift
    client._audio_delay_cb = audio.set_delay
    client._audio_flush_cb = audio.flush
    client._audio_reset_cb = audio.reset_anchor
    director = DummyDirector(log=log, normal_device=device_raw,
                             storage_dir=identity_dir,
                             lyrics_offset_ms=iget("lyrics_offset_ms", 750))
    bridge = MaBridge(client, director, audio, mirror, log=log,
                      stream_start_cmd=sget("stream_start_cmd"),
                      video_start_cmd=sget("video_start_cmd"))

    client.start()
    log("spusteno")
    while not bridge.waitForAbort(0.5):
        bridge.tick()
    log("koncim")
    client.stop()
    audio.stop()
    director.end()
    mirror.stop()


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


if __name__ == "__main__":
    main()
