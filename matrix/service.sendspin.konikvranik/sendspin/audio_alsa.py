# SPDX-License-Identifier: GPL-3.0-or-later
#
# Pomocnik pro prevod ALSA device z guisettings Kodi na raw ALSA name.
#
# Historie: tady byl i AlsaOutput - in-process vykreslovaci engine s
# playout dle spec (Kalman, deadband, drop/dup korekce, gain rampa).
# Engine SEL do SAMOSTATNEHO PROCESU (audio_proc.py) - GIL Kodi mohl
# stradat engine vlakno v tomto interpreteru (drop-stormy 4. 11. 2026).
# Playout logika dale zije v audio_proc.AudioEngine; tato vrstva zustava
# jen pro parsovani device nastaveni (service.py).


def device_from_kodi_setting(value: str) -> str:
    """'ALSA:sysdefault:CARD=vc4hdmi0|vc4-hdmi-0 (vc4hdmi0)' -> 'sysdefault:CARD=vc4hdmi0'."""
    if not value or not value.startswith("ALSA:"):
        return value or "default"
    dev = value[5:]
    if "|" in dev:
        dev = dev.split("|", 1)[0]
    return dev.strip()
