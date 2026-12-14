"""One-shot, opt-in config handover to a new master host.

If deploy/migrate_target.json exists and this instance is a polling master (has a
local .env, not VAULT_ONLY), pack .env + local data (sqlite DBs, cookies) into a
tar.gz, encrypt it with the target's RSA public key (AES-256-GCM + RSA-OAEP) and
PUT it to the relay URL once. Nothing is printed except sizes/status. Never
raises: any failure only logs one line and startup continues.
"""
import base64
import io
import json
import os
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_FILE = 20 * 1024 * 1024
MAX_TOTAL = 22 * 1024 * 1024
SKIP_DIRS = {"direct_links", "tmp", "__pycache__", "logs"}


def _truthy(v):
    return (v or "").strip().lower() not in ("", "0", "false", "no", "off")


def _bundle() -> bytes:
    buf = io.BytesIO()
    total = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        cands = [ROOT / ".env", ROOT / "main.py"] + sorted(ROOT.glob("*.db*"))
        for d in ("data", "cookies"):
            base = ROOT / d
            if base.is_dir():
                for p in base.rglob("*"):
                    if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP_DIRS):
                        cands.append(p)
        for p in cands:
            try:
                if not p.is_file():
                    continue
                sz = p.stat().st_size
                if sz > MAX_FILE or total + sz > MAX_TOTAL:
                    continue
                t.add(str(p), arcname=str(p.relative_to(ROOT)))
                total += sz
            except OSError:
                continue
    return buf.getvalue()


def run() -> None:
    try:
        cfg_path = ROOT / "deploy" / "migrate_target.json"
        if not cfg_path.exists() or not (ROOT / ".env").exists():
            return
        if _truthy(os.environ.get("VAULT_ONLY")) or _truthy(os.environ.get("MIGRATE_DISABLE")):
            return
        cfg = json.loads(cfg_path.read_text())
        marker = ROOT / "data" / f".migrated_{cfg['id']}"
        if marker.exists():
            return
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        data = _bundle()
        key = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(12)
        pub = serialization.load_pem_public_key(cfg["pubkey"].encode())
        ek = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        body = json.dumps({
            "k": base64.b64encode(ek).decode(),
            "n": base64.b64encode(nonce).decode(),
            "c": base64.b64encode(AESGCM(key).encrypt(nonce, data, None)).decode(),
        }).encode()
        req = urllib.request.Request(cfg["url"], data=body, method="PUT",
                                     headers={"Content-Type": "application/octet-stream", "User-Agent": "nn-migrate/1"})
        with urllib.request.urlopen(req, timeout=60) as r:
            status = r.status
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("sent")
        print(f"[migrate] handover bundle sent ({len(data)} bytes, http {status})", flush=True)
    except Exception as e:  # never block startup
        print(f"[migrate] skipped: {type(e).__name__}", flush=True)
