#!/usr/bin/env python3
"""MA websocket bootstrap pro test bench (iterace 2 - pozna MA API format).

- /setup onboarding (prvni spusteni) -> admin token
- ws + auth (args.token, message_id je STRING)
- filesystem provider na /media/music
- prehrani tracku na daemon queue + seek + overeni ringu
"""
import json
import os
import sys
import time

import requests
import websocket

BASE = "http://localhost:18095"
MA_WS = "ws://localhost:18095/ws"
TOKEN_FILE = os.path.join(os.path.dirname(__file__), ".ma_token")


class MaApi:
    def __init__(self):
        self.ws = websocket.create_connection(MA_WS, timeout=15)
        self.mid = itertools_count()

    def recv_json(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.ws.settimeout(max(0.1, deadline - time.time()))
            try:
                raw = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as e:
                return {"__err__": str(e)}
            if not raw:
                continue
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                continue
        return None

    def cmd(self, command, data=None, timeout=15):
        m = str(next(self.mid))
        msg = {"command": command, "message_id": m}
        if data is not None:
            msg["args"] = data
        self.ws.send(json.dumps(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.recv_json(max(0.1, deadline - time.time()))
            if r and r.get("message_id") == m:
                if r.get("error_code"):
                    raise RuntimeError("%s -> err %s: %s" % (command, r["error_code"],
                                                             r.get("details")))
                return r.get("result")
            if r and "__err__" in r:
                raise RuntimeError("%s -> %s" % (command, r["__err__"]))
        raise TimeoutError(command)


def itertools_count():
    n = 0
    while True:
        n += 1
        yield n


def get_token():
    """Onboarding jestli treba; vraci admin token."""
    info = requests.get(BASE + "/info", timeout=5).json()
    if os.path.exists(TOKEN_FILE):
        return open(TOKEN_FILE).read().strip()
    r = requests.post(BASE + "/setup", json={"username": "test",
                                             "password": "testpass123"}, timeout=5)
    d = r.json()
    if not d.get("success"):
        # setup jiz hotovy - prihlas se pres auth login endpoint
        r = requests.post(BASE + "/auth/login",
                          json={"provider_id": "builtin",
                                "credentials": {"username": "test",
                                                "password": "testpass123"}},
                          timeout=5)
        d = r.json()
        if not d.get("success") and not d.get("token"):
            raise RuntimeError("login: %s" % d)
    token = d["token"]
    open(TOKEN_FILE, "w").write(token)
    return token


def main():
    token = get_token()
    print("== token OK ==")
    api = MaApi()
    r = api.recv_json(5)
    print("server:", (r or {}).get("name"), (r or {}).get("server_version"))
    r = api.cmd("auth", {"token": token})
    print("== auth:", r.get("authenticated"), r.get("user", {}).get("username"), "==")

    # 1. filesystem provider
    provs = api.cmd("config/providers") or []
    fs = [p for p in provs if p.get("provider") in ("filesystem", "file") or
          "filesystem" in str(p.get("provider_id", ""))]
    if fs:
        print("== provider existuje:", fs[0].get("provider_id"), fs[0].get("path"))
    else:
        print("== pridavam filesystem provider (flow) ==")
        flow = api.cmd("config/providers/setup",
                       {"provider_domain": "filesystem_local"}, timeout=30)
        for _ in range(10):
            if flow.get("type") == "create_entry":
                print("provider vytvoren")
                break
            if flow.get("type") != "form":
                print("flow step:", flow.get("type"), str(flow)[:300])
                break
            values = {}
            for e in flow.get("entries", []):
                if e.get("default_value") is not None:
                    values[e["key"]] = e["default_value"]
            values["path"] = "/media/music"
            values.setdefault("content_type", "music")
            flow = api.cmd("config/flows/submit",
                           {"flow_id": flow["flow_id"], "values": values},
                           timeout=60)

    # 2. tracky
    uri = None
    for _ in range(20):
        try:
            res = api.cmd("music/tracks/library_items", {})
            items = res.get("items", []) if isinstance(res, dict) else res
            for t in items or []:
                if t.get("uri"):
                    uri = t["uri"]
                    break
            if uri:
                break
        except Exception as exc:
            print("library_items:", str(exc)[:100])
        time.sleep(3)
    if not uri:
        print("FAIL: zadny track uri")
        return 1
    print("== track:", uri)

    # 3. queue pro daemon player
    queues = api.cmd("player_queues/all") or []
    print("== queues:", [q.get("queue_id") for q in queues][:5])
    queue = (queues or [{}])[0].get("queue_id")
    if not queue:
        print("FAIL: zadna fronta")
        return 1

    # 4. play
    api.cmd("player_queues/play_media", {"queue_id": queue,
                                         "media": [uri]}, timeout=30)
    print("== play_media OK ==")
    time.sleep(8)
    q = api.cmd("player_queues/get", {"queue_id": queue})
    print("queue:", json.dumps({k: q.get(k) for k in
                                ("state", "current_item", "elapsed_time",
                                 "items_len")}, default=str)[:400])

    # 5. seek
    api.cmd("player_queues/seek", {"queue_id": queue, "position": 30})
    print("== seek 30 s OK ==")
    time.sleep(3)
    q = api.cmd("player_queues/get", {"queue_id": queue})
    print("queue po seeku:", json.dumps({k: q.get(k) for k in
                                         ("state", "elapsed_time")},
                                        default=str)[:200])

    print("== BOOTSTRAP OK ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
