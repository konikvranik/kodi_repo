# service.sendspin.konikvranik

Sendspin klient pro Music Assistant jako Kodi service addon — multiroom audio
s přesnou synchronizací **a kompletně nativním Kodi UI**.

## Architektura (split, ověřeno na kiosku 11/2026)

```
MA skupina ──Sendspin (Noise KKpsk2, PCM 48k/16bit)──▶ addon
                                                        ├─ sync audio ─▶ direct ALSA
                                                        │    (device z guisettings Kodi)
                                                        └─ Kodi ─▶ ALSA hw:Dummy,0 (snd-dummy)
                                                             ├─ fullscreen vizualizér (12006)
                                                             ├─ music OSD + CEC ovládání
                                                             └─ CU LRC Lyrics (karaoke)
```

- **Sync audio** (±1 ms dle spec) jde mimo Kodi AudioEngine přímo na ALSA
  device převzatý z `audiooutput.audiodevice` — Kodi buffering neumí přesný
  playout, proto direct ALSA se `snd_pcm_delay` pacingem a korekcí drop/dup
  snímků (Kalmanův filtr dle Sendspin spec v1).
- **Kodi si během streamu „přehrává" dummy loop** do virtuálního `snd-dummy`
  (kernel modul s realtime pacingem). Tím fungují nativně: vizualizér dle
  vašeho nastavení, music OSD, CEC dálkové ovládání (play/pause/seek/next/
  prev → `controller@v1` příkazy do MA) a CU LRC Lyrics, který reaguje na
  tagy skladby injektované přes `player.updateInfoTag()` (mechanismus z
  původního addonu shardshunt/Sendspin-kodi).
- **SW hlasitost**: group volume z MA = zesílení `(vol/100)^1.5` se 50 ms
  rampou aplikované jen na stream. Hlasitost Kodi/AV zůstává netknutá.
  Klávesy volume na ovladači se překládají na group volume.

## Požadavky (kiosk)

- **aarch64** (vendored `lib/audioop` = audioop-lts cp313 aarch64)
- **libcrypto.so.3** (OpenSSL 3 — krypto přes ctypes; python3-cryptography
  v procesu Kodi nefunguje: PyO3 `_rust` modul jde inicializovat jen jednou)
- **modul `snd-dummy`**: `modprobe snd_dummy`; persist přes
  `/etc/modules-load.d/snd-dummy.conf` (řeší ansible role `kiosk_kodi`)
- **CU LRC Lyrics** (`script.cu.lrclyrics`) pro lyrics — na kiosku instalován
- Music Assistant ≥ 2.10.7 (Sendspin spec v1)

## Nastavení

| Setting | Význam |
|---|---|
| `server_url` | `ws://<ma-host>:8927/sendspin` (client-initiated spojení) |
| `player_name` | Jméno playera v MA |
| `audio_device` | Override ALSA device (prázdné = z nastavení Kodi) |
| `psk` | Long-term PSK; prázdné = Sentinel PSK (nepárovaný přístup v MA) |
| `output_delay_ms` | Zpoždění za audio portem (soundbar DSP apod.) |
| `enable_volume` | SW hlasitost řízená z MA (přepínač) |

## Chování

- **Stream start**: stop Kodi playbacku → uložení `audiodevice` → přepnutí
  na `ALSA:hw:Dummy,0` → čekání na `Opened device "hw:Dummy,0"` v kodi.log
  (AE přechod chvíli drží starou cestu) → otevření our device (EBUSY retry)
  → dummy playback (repeat=cycle) → okno 12006.
- **Track change**: retag dummy + seek na 0 (timing lyrics/OSD odpovídá
  pozici skladby). Scheduled metadata se aplikují podle casového filtru.
- **Pauza z MA** (`playback_speed 0`) ↔ pauza Kodi (OSD pause → `pause`
  příkaz MA, resume → `play`, seek v OSD → `seek_relative`).
- **Stream end / odpojení**: stop dummy → restore `audiodevice`.
- User stop/skok v Kodi playbacku (reálné médium) během streamu: v1 neřeší
  interakci — Sendspin audio běží dál; pro sledování filmu vypněte skupinu
  v MA (nebo addon stopněte v nastavení).

## Výkon a limity

- CPU: ~10–20 % jádra (decrypt + volume + ALSA) na RPi5, vizualizér navíc
- Dummy pipeline má ~0,2–0,8 s latenci proti sync audiu — vizualizér/lyrics
  mohou zaostávat o stovky ms (konfigurovatelné později; audio je vždy přesné)
- Dummy loop je 30 min pink noise; u delších skladeb lyrics timing po 30 min
  neodpovídá (v1 limit)

## Licence

- Kód addonu: GPL-3.0-or-later
- `sendspin/time_filter.py`: Apache-2.0 — 1:1 z Sendspin/aiosendspin
- `lib/websocket` (websocket-client): BSD-3-Clause — vendored
- Noise handshake je ručně implementovaný pro kompatibilitu s noiseprotocol
  0.3.1 (MA server) — ta se od Noise rev.34 liší v detailách (pre-message
  static mix, MixKey po e tokenu, 3-výstupový HKDF pro psk, mix ciphertextu,
  nonce prefix) — viz poznámky v `noise_channel.py` a
  `test_noise_differential.py`
- `lib/audioop` (audioop-lts): PSF-2.0-like — vendored wheel
