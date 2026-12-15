#!/usr/bin/env python3
"""本地复核已签名 fnOS FPK：哈希、META-INF 签名件、signature 证书指纹、是否混入私钥/数据。"""
import hashlib
import json
import sys
import tarfile
from pathlib import Path

EXPECTED_CERT_SHA256 = (
    "9f64abf9c8c315b3345992d0812a38e62ee89551cc5a93c7ad9629a585640320"
)


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: verify-fpk.py <file.fpk>")
        return 2
    path = Path(sys.argv[1])
    raw = path.read_bytes()
    print(f"file   : {path.name} ({len(raw):,} B)")
    print(f"sha256 : {hashlib.sha256(raw).hexdigest()}")

    with tarfile.open(path, "r:gz") as tf:
        names = tf.getnames()
        metas = [n for n in names if n.startswith("META-INF/") or "/META-INF/" in n]
        print("\nMETA-INF entries:")
        for n in sorted(metas):
            print("  -", n)

        sig_name = next((n for n in names if n.endswith("META-INF/signature.json")), None)
        cert_ok = False
        if sig_name:
            sig = json.loads(tf.extractfile(sig_name).read().decode("utf-8"))
            print("\nsignature.json:")
            print(json.dumps(sig, ensure_ascii=False, indent=2))
            cert_hash = str(sig.get("certificate_sha256", "")).replace(":", "").lower()
            cert_ok = cert_hash == EXPECTED_CERT_SHA256
            print(f"\ncertificate_sha256 match: {cert_ok}")
        else:
            print("\nERROR: signature.json 缺失")

        bad = [
            n for n in names
            if n.endswith(".key")
            or "/data/" in n
            or "/logs/" in n
            or "__pycache__" in n
            or n.endswith(".pyc")
            or n.endswith("/device.env")
        ]
        print("forbidden entries (key/data/logs/pyc/device.env):", bad if bad else "none")
        print("total entries:", len(names))

    required = {"checksums.json", "developer.crt", "signature.json"}
    have = {Path(n).name for n in metas}
    meta_ok = required.issubset(have)
    print(f"\nMETA-INF complete: {meta_ok}")
    return 0 if meta_ok and cert_ok and not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
