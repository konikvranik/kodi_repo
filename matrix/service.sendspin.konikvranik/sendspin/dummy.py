# SPDX-License-Identifier: GPL-3.0-or-later
#
# Dummy director - "split" vazba na Kodi. Behem Sendspin streamu prepneme
# Kodi audiooutput na ALSA hw:Dummy,0 (snd-dummy kernel modul - jediny
# virtualni vystup s realtime pacingem; ALSA null plugin neumi pacing a
# Kodi stream okamzite dohraje). Kodi si "mysli", ze hraje dummy soubor, tak
# funguje VSE nativne: fullscreen vizualizer (okno 12006, uzivateluv addon
# dle guisettings), music OSD, CEC ovladani, CU LRC Lyrics (reaguje na
# MusicPlayer tags + pozici). Nase sync audio jde mezitim direct na ALSA
# device ze settings Kodi.
#
# Mechanismus metadat je prevzat z puvodniho addonu (shardshunt/Sendspin-kodi):
# player.updateInfoTag(ListItem) s tagy aktualni skladby z MA - OSD i lyrics
# pak ukazuji reálnou skladbu. Dummy startujeme/seekujeme na hranici tracku,
# aby pozice Kodi odpovidala pozici skladby (timing CU Lyrics).

from __future__ import annotations

import json
import os
import re
import time

import xbmc
import xbmcgui
import xbmcvfs

DUMMY_DEVICE = "ALSA:hw:Dummy,0|Sendspin dummy"
WINDOW_VISUALISATION = 12006


class DummyDirector:
    # kdyz neni znama normalni hodnota (stale Dummy pri startu service),
    # pouzije se tento fallback - kiosk vc4hdmi0
    FALLBACK_NORMAL_DEVICE = ("ALSA:sysdefault:CARD=vc4hdmi0"
                              "|vc4-hdmi-0 (vc4hdmi0)")

    def __init__(self, addon_path: str, log=None, start_lead_ms: int = 250,
                 normal_device: str | None = None,
                 storage_dir: str | None = None,
                 lyrics_offset_ms: int = 750):
        self._loop_file = os.path.join(addon_path, "resources", "dummy-loop.mp3")
        self._log = log or (lambda msg: None)
        self._start_lead_ms = start_lead_ms
        # lyrics posun: dummy pozice bezi o tolik VEDLE ode song pozice,
        # aby CU LRC Lyrics zobrazovala radky driv (pipeline latenci + lidska
        # prefernce "text driv nez zvuk")
        self.lyrics_offset_ms = max(0, int(lyrics_offset_ms))
        # referencni "normalni" audiodevice: persistovana hodnota ze zdraveho
        # stavu (addon_data soubor) - chraní pred poinstalcni smyckou, kdyz
        # guisettings pri startu service obsahuje stale Dummy
        self._storage_dir = storage_dir
        self._normal_device = self._resolve_normal_device(normal_device)
        self._saved_device: str | None = None
        self._active = False
        self._last_tag = None
        self._tagged_play = False   # True, kdyz dummy bezi s realnymi tagy
        self.mirror_url = "http://127.0.0.1:8377/audio.wav"

    def _resolve_normal_device(self, candidate: str | None) -> str:
        if candidate and "hw:Dummy" not in candidate:
            self._persist_normal_device(candidate)
            return candidate
        stored = self._load_normal_device()
        if stored:
            self._log("normal device z addon_data: %s" % stored)
            return stored
        self._log("normal device neznamy - fallback konstanta")
        return self.FALLBACK_NORMAL_DEVICE

    def _normal_device_path(self) -> str:
        return os.path.join(self._storage_dir or "", "normal_device.txt")

    def _persist_normal_device(self, value: str) -> None:
        if not self._storage_dir:
            return
        try:
            os.makedirs(self._storage_dir, exist_ok=True)
            with open(self._normal_device_path(), "w", encoding="utf-8") as f:
                f.write(value)
        except OSError:
            pass

    def _load_normal_device(self) -> str | None:
        try:
            with open(self._normal_device_path(), "r", encoding="utf-8") as f:
                value = f.read().strip()
            return value or None
        except OSError:
            return None

    # --- handover -----------------------------------------------------------

    def begin(self, title: str = "", artist: str = "", album: str = "",
              duration_ms: int = 0) -> bool:
        """Prepnuti Kodi na dummy device a start dummy playbacku.

        Vraci True, kdyz se Kodi uvolnilo a AE jede na snd-dummy.
        """
        if self._active:
            return True
        xbmc.executebuiltin("Dialog.Close(all,true)")
        # stop vlastniho prehravani Kodi - uvolni hdmi0 (AE drzi device
        # jen behem playbacku; viz experiment - idle = closed)
        player = xbmc.Player()
        if player.isPlaying():
            self._log("stopuji Kodi playback kvuli handoveru")
            player.stop()
            time.sleep(1.0)

        current = (self._jsonrpc("Settings.GetSettingValue",
                                 {"setting": "audiooutput.audiodevice"})
                   or {}).get("value")
        if current == DUMMY_DEVICE:
            # stale stav po neuspesnem predchozim handoveru - NEukladat ho
            # jako "saved" (restore by vratil Dummy!); self-heal na normalni
            self._log("stale dummy audiodevice - self-heal na normal")
            self._saved_device = self._normal_device
        else:
            self._saved_device = current
            self._persist_normal_device(current)
        self._log("ukladam audiodevice: %s" % self._saved_device)

        # snd-dummy musi byt nahodeny - bez nej nema dummy smysl (ALSA null
        # plugin neumi pacing). Fallback: audio-only bez vizualizeru.
        try:
            with open("/proc/asound/cards") as f:
                if "Dummy" not in f.read():
                    self._log("snd-dummy neni nahodeny - handover skip "
                              "(audio-only, modprobe snd_dummy)")
                    return False
        except OSError:
            pass

        # stale DUMMY == DUMMY by bylo no-op (AE by se neprepnul) - projit
        # CYKLICKY pres normal: forced zmena -> AE re-init -> verifikace
        if current == DUMMY_DEVICE:
            self._log("stale dummy - cycle pres normal pro AE re-init")
            self._jsonrpc("Settings.SetSettingValue",
                          {"setting": "audiooutput.audiodevice",
                           "value": self._normal_device})
            if not self._wait_last_opened(
                    self._alsa_dev_from_setting(self._normal_device),
                    timeout=8.0):
                self._log("AE se neprepnul na normal (cycle)")
            else:
                self._log("AE prepnut na normal (cycle mezikrok)")

        self._jsonrpc("Settings.SetSettingValue",
                      {"setting": "audiooutput.audiodevice", "value": DUMMY_DEVICE})

        # CEKAT, az AE fakt prepne na hw:Dummy,0 (posledni 'Opened device'
        # v kodi.log) - jinak play() raceuje s prepinanim sinku a dummy se
        # spusti na STARYM sinku = brutalni sum ze soundbaru (bug z 3.11.)
        if not self._wait_last_opened("hw:Dummy,0", timeout=8.0):
            self._log("AE se neprepnul na dummy - vracim nastaveni")
            self._restore_device()
            return False

        li = xbmcgui.ListItem(path=self.mirror_url)
        self._tag_listitem(li, title, artist, album, duration_ms)
        player.play(self.mirror_url, li)
        self._jsonrpc("Player.SetRepeat", {"playerid": 0, "repeat": "cycle"})
        self._tag_current(title, artist, album, duration_ms)
        xbmc.executebuiltin("ActivateWindow(%d)" % WINDOW_VISUALISATION)
        self._active = True
        # tagged_play: True jen kdyz mame realny title/artist (podle toho
        # bridge rozhoduje o restartu s tagy, az prijdou metadata z MA)
        self._tagged_play = bool(title or artist)
        self._log("dummy handover hotov (device prepnut, dummy bezi)")
        return True

    def end(self, keep_playback: bool = False) -> None:
        """Uklid handoveru. keep_playback=True=NESHazovat Kodi playback
        (preemption: film startuje - jen uvolnit audio cestu a reset)."""
        if not self._active:
            return
        self._active = False
        if not keep_playback:
            try:
                xbmc.Player().stop()
            except Exception:
                pass
        self._restore_device()
        self._last_tag = None
        self._tagged_play = False

    def _restore_device(self) -> None:
        if self._saved_device is not None:
            self._log("vracim audiodevice: %s" % self._saved_device)
            self._jsonrpc("Settings.SetSettingValue",
                          {"setting": "audiooutput.audiodevice",
                           "value": self._saved_device})
            self._saved_device = None

    # --- metadata / pozice ----------------------------------------------------

    def restart_with_tags(self, title: str, artist: str, album: str,
                          duration_ms: int) -> None:
        """Restart dummy playbacku s tagovanym ListItemem.

        Volano, kdyz po startu streamu prisla prvni realna metadata (dummy
        jel s placeholder tagy) - CU LRC Lyrics reaguje na Player.OnPlay a
        cte tagy itemu; updateInfoTag po startu ji nespusti hledani.
        Pozici doladi bridge pres sync_position.
        """
        if not self._active:
            return
        li = xbmcgui.ListItem(path=self.mirror_url)
        self._tag_listitem(li, title, artist, album, duration_ms)
        player = xbmc.Player()
        player.play(self.mirror_url, li)
        self._jsonrpc("Player.SetRepeat", {"playerid": 0, "repeat": "cycle"})
        # play(path, li) nesebere tagy spolehlive na Kodi 21 - updateInfoTag
        # je dueprene do beziciho itemu (OSD + CU LRC Lyrics)
        time.sleep(0.3)
        self._tag_current(title, artist, album, duration_ms)
        # restart playbacku shodi fullscreen vizualizer okno - vratit na nej
        xbmc.executebuiltin("ActivateWindow(%d)" % WINDOW_VISUALISATION)
        self._tagged_play = True
        self._last_tag = (title, artist, duration_ms)
        self._log("dummy restart s tagy: %s - %s" % (artist, title))

    def update_track(self, title: str, artist: str, album: str,
                     duration_ms: int, restart: bool) -> None:
        """Nova skladba: retag + zarovnani pozice dummy na zacatek skladby.

        restart=True = zacina nova skladba (scheduled update) - seek dummy
        na 0, aby pozice Kodi odpovidala pozici skladby (timing lyrics).
        """
        if not self._active:
            return
        key = (title, artist, duration_ms)
        player = xbmc.Player()
        if not player.isPlaying():
            return
        if restart:
            try:
                if self.mirror_url in (player.getPlayingFile() or ""):
                    player.seekTime(0)
            except Exception:
                pass
        if key != self._last_tag:
            self._tag_current(title, artist, album, duration_ms)
            self._last_tag = key

    def sync_position(self, position_ms: int) -> None:
        """Dosad pozici dummy na pozici skladby (po seeku ze serveru).

        Volano pri stream/clear (seek/skok) - CU Lyrics pak pracuje se
        spravnou pozici. Nejprve odpocita pipeline latenci dummy.
        """
        if not self._active:
            return
        player = xbmc.Player()
        if not player.isPlaying() or player.isPlayingAudio() is False:
            return
        try:
            target_s = max(0.0, (position_ms + self.lyrics_offset_ms) / 1000.0)
            if abs(player.getTime() - target_s) > 0.6:
                self._log("dummy pozici dosazuji na %.1f s" % target_s)
                player.seekTime(target_s)
        except Exception as exc:
            self._log("sync pozice failed: %s" % exc)

    def is_playing_dummy(self) -> bool:
        try:
            return self.mirror_url in (xbmc.Player().getPlayingFile() or "")
        except Exception:
            return False

    # --- pomocne ---------------------------------------------------------------

    def _tag_listitem(self, li, title, artist, album, duration_ms):
        # vsechny hodnoty musit byt str (MA muze poslat null -> None by
        # setArtist/setTitle odmitlo: "must be unicode")
        tag = li.getMusicInfoTag()
        tag.setTitle(str(title or "Sendspin"))
        # Kodi 21 API: setArtist bere STRING (list odmitne "must be unicode or str")
        tag.setArtist(str(artist or ""))
        tag.setAlbum(str(album or ""))
        try:
            tag.setDuration(max(0, int(duration_ms or 0) // 1000))
        except (TypeError, ValueError):
            tag.setDuration(0)
        return li

    def _tag_current(self, title, artist, album, duration_ms):
        if not title and not artist:
            return
        li = xbmcgui.ListItem(path=self._loop_file)
        self._tag_listitem(li, title, artist, album, duration_ms)
        try:
            xbmc.Player().updateInfoTag(li)
        except Exception as exc:
            self._log("updateInfoTag failed: %s" % exc)

    def _jsonrpc(self, method: str, params: dict):
        query = json.dumps({"jsonrpc": "2.0", "method": method,
                            "params": params, "id": 1})
        try:
            resp = json.loads(xbmc.executeJSONRPC(query))
            return resp.get("result")
        except Exception as exc:
            self._log("jsonrpc %s failed: %s" % (method, exc))
            return None

    # --- log poslouchani (cekani na prepnuti sinku) ------------------------------

    @staticmethod
    def _kodi_log_path() -> str:
        return xbmcvfs.translatePath("special://logpath/kodi.log")

    def _log_tail_pos(self) -> int:
        try:
            return os.path.getsize(self._kodi_log_path())
        except OSError:
            return 0

    def _wait_last_opened(self, device: str, timeout: float = 8.0) -> bool:
        """Ceka, az bude POSLEDNI 'Opened device "X"' v kodi.log == device.

        Kontroluje se posledni vyskyt (ne jen nove radky) - detekuje i stav,
        kdy AE uz na danem zarizeni je (stale setting = zadna nova radka)."""
        pattern = re.compile(r'Opened device "([^"]+)"')
        deadline = time.monotonic() + timeout
        path = self._kodi_log_path()
        while time.monotonic() < deadline:
            try:
                with open(path, "rb") as f:
                    size = f.seek(0, 2)
                    f.seek(max(0, size - 60000))
                    tail = f.read().decode("utf-8", "replace")
                opened = pattern.findall(tail)
                if opened and opened[-1] == device:
                    return True
            except OSError:
                pass
            time.sleep(0.3)
        return False

    @staticmethod
    def _alsa_dev_from_setting(value: str) -> str:
        if not value or not value.startswith("ALSA:"):
            return value or "default"
        dev = value[5:]
        if "|" in dev:
            dev = dev.split("|", 1)[0]
        return dev.strip()
