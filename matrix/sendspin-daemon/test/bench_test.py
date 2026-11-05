#!/usr/bin/env python3
import json
import os
import sys
import time
import itertools
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "../../service.sendspin.konikvranik/lib"))
import websocket
TOKEN_FILE = os.path.join(HERE, ".ma_token")
KODI_RPC_URL = "http://localhost:18080/jsonrpc"
KODI_USER = "kodi"
KODI_PASS = "alphax"


def kodi_rpc(method, params=None):
    payload = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params is not None:
        payload["params"] = params
    req = urllib.request.Request(
        KODI_RPC_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    import base64
    auth = base64.b64encode(f"{KODI_USER}:{KODI_PASS}".encode("utf-8")).decode("ascii")
    req.add_header("Authorization", f"Basic {auth}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[kodi_rpc error] {method}: {e}", file=sys.stderr)
        return {}


def get_active_kodi_player_id():
    res = kodi_rpc("Player.GetActivePlayers")
    players = res.get("result", [])
    for p in players:
        if p.get("type") == "audio":
            return p.get("playerid")
    if players:
        return players[0].get("playerid")
    return None


def get_kodi_pos(player_id=None):
    if player_id is None:
        player_id = get_active_kodi_player_id()
    if player_id is None:
        return None
    res = kodi_rpc(
        "Player.GetProperties",
        {"playerid": player_id, "properties": ["speed", "time"]},
    )
    t = res.get("result", {}).get("time", {})
    if not t:
        active = get_active_kodi_player_id()
        if active is not None and active != player_id:
            res = kodi_rpc(
                "Player.GetProperties",
                {"playerid": active, "properties": ["speed", "time"]},
            )
            t = res.get("result", {}).get("time", {})
    if not t:
        return None
    return t.get("seconds", 0) + t.get("milliseconds", 0) / 1000.0 + t.get("minutes", 0) * 60


def main():
    if not os.path.exists(TOKEN_FILE):
        print(f"Token file {TOKEN_FILE} not found!", file=sys.stderr)
        return 1
    with open(TOKEN_FILE) as f:
        token = f.read().strip()

    ws = websocket.create_connection("ws://localhost:18095/ws", timeout=15)
    mid = itertools.count(1)

    def recv_json(timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            ws.settimeout(max(0.1, deadline - time.time()))
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as e:
                return {"__err__": str(e)}
            if not raw:
                continue
            try:
                return json.loads(raw)
            except Exception:
                continue
        return None

    def cmd(command, data=None, timeout=15):
        m = str(next(mid))
        msg = {"command": command, "message_id": m}
        if data is not None:
            msg["args"] = data
        ws.send(json.dumps(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = recv_json(max(0.1, deadline - time.time()))
            if r and r.get("message_id") == m:
                if r.get("error_code"):
                    raise RuntimeError(f"{command} err: {r.get('details')}")
                return r.get("result")
            if r and "__err__" in r:
                raise RuntimeError(r["__err__"])
        raise TimeoutError(command)

    print("Authenticating with Music Assistant...")
    cmd("auth", {"token": token})

    # Get players to find queue_id
    players = cmd("players/all")
    queue_id = None
    for p in players:
        if p.get("name") == "Kodi-Test" or p.get("player_id") == "kodi_test":
            queue_id = p.get("player_id")
            break
    if not queue_id and players:
        queue_id = players[0].get("player_id", "upe62448fc")
    if not queue_id:
        queue_id = "upe62448fc"

    print(f"Target player queue_id: {queue_id}")
    print("Starting playback of library://track/2...")
    cmd(
        "player_queues/play_media",
        {"queue_id": queue_id, "media": ["library://track/2"]},
        timeout=30,
    )

    print("Waiting 15 s for PAPlayer start and buffer fill...")
    time.sleep(15)

    pid = get_active_kodi_player_id()
    print(f"Kodi active audio playerid: {pid}")

    for i in range(3):
        q = cmd("player_queues/get", {"queue_id": queue_id})
        ma_elapsed = q.get("elapsed_time", 0)
        kpos = get_kodi_pos(pid)
        kpos_str = f"{kpos:6.2f}" if kpos is not None else "  None"
        drift_str = f"{kpos - ma_elapsed:+5.2f}" if kpos is not None else "  N/A"
        print(f"MA {ma_elapsed:6.2f} | Kodi {kpos_str} | drift {drift_str}")
        time.sleep(8)

    print("\nSeeking queue to position 25 s...")
    cmd("player_queues/seek", {"queue_id": queue_id, "position": 25})
    print("Waiting 10 s after seek...")
    time.sleep(10)

    q = cmd("player_queues/get", {"queue_id": queue_id})
    ma_elapsed = q.get("elapsed_time", 0)
    kpos = get_kodi_pos(pid)
    kpos_str = f"{kpos:6.2f}" if kpos is not None else "  None"
    drift_str = f"{kpos - ma_elapsed:+5.2f}" if kpos is not None else "  N/A"
    print(f"Po seeku 25: MA {ma_elapsed:6.2f} | Kodi {kpos_str} | drift {drift_str}")

    time.sleep(8)
    q = cmd("player_queues/get", {"queue_id": queue_id})
    ma_elapsed = q.get("elapsed_time", 0)
    kpos = get_kodi_pos(pid)
    kpos_str = f"{kpos:6.2f}" if kpos is not None else "  None"
    drift_str = f"{kpos - ma_elapsed:+5.2f}" if kpos is not None else "  N/A"
    print(f"Po 8 s:      MA {ma_elapsed:6.2f} | Kodi {kpos_str} | drift {drift_str}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
