#!/usr/bin/env python3
"""K2P SSH helper: run command or upload a file via SSH stdin (SFTP unavailable)."""
import argparse
import base64
import os
import sys
import paramiko

HOST = os.environ.get("K2P_HOST", "192.168.9.1")
USER = os.environ.get("K2P_USER", "root")
PASSWORD = os.environ.get("K2P_PASSWORD", "password")


def connect():
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, username=USER, password=PASSWORD, timeout=8, banner_timeout=8, auth_timeout=8)
    return c


def run(c, cmd, timeout=30):
    stdin, stdout, stderr = c.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    return rc, out, err


def put_bytes(c, remote, data, mode="0644"):
    b64 = base64.b64encode(data).decode("ascii")
    tmp = remote + ".b64"
    stdin, stdout, stderr = c.exec_command("mkdir -p $(dirname '%s') && cat > '%s'" % (remote, tmp), timeout=20)
    # chunk writes to avoid channel window issues
    step = 60000
    for i in range(0, len(b64), step):
        stdin.write(b64[i:i + step] + "\n")
    stdin.flush()
    stdin.channel.shutdown_write()
    err = stderr.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    if rc != 0:
        raise RuntimeError("upload b64 failed: %s" % err)
    rc, out, err = run(c, "base64 -d '%s' > '%s' && chmod %s '%s' && rm -f '%s' && wc -c '%s'" % (tmp, remote, mode, remote, tmp, remote))
    if rc != 0:
        raise RuntimeError("decode upload failed: %s %s" % (out, err))
    return out.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["run", "put", "runfile"])
    ap.add_argument("arg1")
    ap.add_argument("arg2", nargs="?")
    ap.add_argument("--mode", default="0644")
    args = ap.parse_args()
    c = connect()
    try:
        if args.action == "run":
            rc, out, err = run(c, args.arg1, timeout=60)
            sys.stdout.write(out)
            if err:
                sys.stderr.write(err)
            sys.exit(rc)
        if args.action == "put":
            with open(args.arg1, "rb") as f:
                data = f.read()
            print(put_bytes(c, args.arg2, data, args.mode))
        if args.action == "runfile":
            with open(args.arg1, "r", encoding="utf-8") as f:
                cmd = f.read()
            rc, out, err = run(c, cmd, timeout=120)
            sys.stdout.write(out)
            if err:
                sys.stderr.write(err)
            sys.exit(rc)
    finally:
        c.close()


if __name__ == "__main__":
    main()