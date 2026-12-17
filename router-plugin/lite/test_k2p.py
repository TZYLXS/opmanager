#!/usr/bin/env python3
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("OPM_BASE", "http://192.168.9.1:8898")
TOKEN = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("OPM_TOKEN", "")


def req(method, path, payload=None, token=None, timeout=30):
    data = None
    headers = {"Accept": "application/json", "User-Agent": "opmanager-lite-test"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["X-Agent-Token"] = token
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return -1, repr(e)


def show(label, code, raw, limit=1200):
    print("\n=== %s [HTTP %s] ===" % (label, code))
    print(raw[:limit] + ("..." if len(raw) > limit else ""))


if __name__ == "__main__":
    code, raw = req("GET", "/api/v1/health")
    show("health", code, raw)

    code, raw = req("GET", "/api/v1/status")
    show("status without token", code, raw)

    code, raw = req("POST", "/api/v1/register", {"token": TOKEN})
    show("register", code, raw)

    code, raw = req("GET", "/api/v1/status", token=TOKEN, timeout=40)
    show("status", code, raw, 4000)
    if code == 200:
        obj = json.loads(raw)
        print("device:", json.dumps(obj.get("device"), ensure_ascii=False))
        print("wan:", json.dumps(obj.get("wan"), ensure_ascii=False))
        print("features:", json.dumps(obj.get("features"), ensure_ascii=False))
        print("ports:", json.dumps(obj.get("ports"), ensure_ascii=False))
        print("wifi:", json.dumps(obj.get("wifi"), ensure_ascii=False))
        print("clients:", json.dumps(obj.get("clients"), ensure_ascii=False))

    code, raw = req("GET", "/api/v1/network", token=TOKEN)
    show("network", code, raw, 3500)

    code, raw = req("GET", "/api/v1/bridge/identity", token=TOKEN)
    show("bridge identity", code, raw)

    code, raw = req("GET", "/api/v1/bridge/peers", token=TOKEN, timeout=40)
    show("bridge peers", code, raw, 2500)

    code, raw = req("POST", "/api/v1/action", {
        "action": "set_wifi",
        "params": {"band": "2.4G", "ssid": "QWRT-2.4G", "encryption": "sae-mixed", "key": "12345678"},
        "dry_run": True,
        "confirm": True,
    }, token=TOKEN)
    show("set_wifi dry_run", code, raw)

    code, raw = req("GET", "/api/v1/traffic", token=TOKEN)
    show("traffic", code, raw)