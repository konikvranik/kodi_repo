#!/usr/bin/env python3
"""Kodi JSON-RPC kontrola pro test bench.

- overi webserver, addon registraci, player stav
- F2: Player.Open stub -> PAPlayer musi vybrat audiodecoder.sendspin
"""
import json
import sys
import time

import requests  # pip install requests (host)

KODI = "http://kodi:alphax@localhost:18080/jsonrpc"


def rpc(method, params=None):
    payload = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params:
        payload["params"] = params
    r = requests.post(KODI, json=payload, timeout=10)
    return r.json()


def main():
    print("== Application.Properties ==")
    try:
        props = rpc("Application.GetProperties",
                    {"properties": ["version", "name"]})
        print(json.dumps(props)[:300])
    except Exception as exc:
        print("FAIL:", exc)
        return 1

    print("== Addons.GetAddonDetails audiodecoder.sendspin ==")
    try:
        res = rpc("Addons.GetAddonDetails",
                  {"addonid": "audiodecoder.sendspin",
                   "properties": ["enabled", "version"]})
        print(json.dumps(res)[:300])
    except Exception as exc:
        print("FAIL:", exc)

    print("== Player state ==")
    try:
        res = rpc("Player.GetProperties",
                  {"playerid": 0,
                   "properties": ["state", "time", "speed", "file"]})
        print(json.dumps(res)[:300])
    except Exception as exc:
        print("FAIL:", exc)

    # F2: otevre stub (pause neni treba - live stream)
    if "--play-stub" in sys.argv:
        print("== Player.Open stub ==")
        res = rpc("Player.Open",
                  {"item": {"file": "special://userdata/sendspin-stub.wav"}})
        print(json.dumps(res)[:300])
        time.sleep(3)
        res = rpc("Player.GetProperties",
                  {"playerid": 0,
                   "properties": ["state", "time", "speed", "file"]})
        print("po 3 s:", json.dumps(res)[:400])
    return 0


if __name__ == "__main__":
    sys.exit(main())
