#!/usr/bin/env python3
"""跨网段临时中继：把本机 18898 端口转发到 192.168.1.1:8898（路由器插件）。

用法：python tcp_relay.py [listen_host] [listen_port] [target_host] [target_port]
仅用于测试/临时连通；正式部署应让 NAS 与路由器 LAN 处于同一可达二层网段或配置静态路由。
"""
from __future__ import annotations

import socket
import sys
import threading


def pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client: socket.socket, target_host: str, target_port: int) -> None:
    try:
        upstream = socket.create_connection((target_host, target_port), timeout=8)
    except OSError:
        client.close()
        return
    t1 = threading.Thread(target=pipe, args=(client, upstream), daemon=True)
    t2 = threading.Thread(target=pipe, args=(upstream, client), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    client.close()
    upstream.close()


def main() -> int:
    listen_host = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
    listen_port = int(sys.argv[2]) if len(sys.argv) > 2 else 18898
    target_host = sys.argv[3] if len(sys.argv) > 3 else "192.168.1.1"
    target_port = int(sys.argv[4]) if len(sys.argv) > 4 else 8898
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((listen_host, listen_port))
    srv.listen(64)
    print(f"relay {listen_host}:{listen_port} -> {target_host}:{target_port}", flush=True)
    while True:
        client, _addr = srv.accept()
        threading.Thread(target=handle, args=(client, target_host, target_port), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())