"""Share links: the storage both sides use. Nothing here imports the rest of fleet-web, because the
public share service (share.py) uses it too and must not carry Fleet's code paths with it.

A share is a folder, /shares/CODE/, written only by fleet-web:
    meta.json   name, size, kind (file or zip), password hash, owner, created, expires, max downloads,
                status (copying, ready or failed)
    blob        the copy taken when it was shared
fleet-share reads that folder read-only, and keeps what it learns (downloads, wrong passwords) in its
own volume, /share-state/CODE.json, which fleet-web reads read-only for the Shares list."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

SHARES = Path(os.environ.get("FLEET_SHARES_DIR", "/shares"))
STATE = Path(os.environ.get("FLEET_SHARE_STATE_DIR", "/share-state"))
# No 0/O, 1/l/I: codes get read aloud and retyped. 10 characters of 54 is about 57 bits, for links with
# a password. A link without one gets 32 (about 184 bits): only someone given the whole link can use it.
ALPHABET = "23456789abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
SHORT, LONG = 10, 32
CODE = re.compile(rf"^[{ALPHABET}]{{{SHORT}}}$|^[{ALPHABET}]{{{LONG}}}$")
N, R, P = 2 ** 15, 8, 1


def new_code(open_link=False):
    while True:
        code = "".join(secrets.choice(ALPHABET) for _ in range(LONG if open_link else SHORT))
        if not (SHARES / code).exists():
            return code


def new_password():
    """Four groups of four, easy to read out: e.g. k7qm-2xzp-..."""
    alphabet = "23456789abcdefghijkmnpqrstuvwxyz"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, maxmem=64 * 1024 * 1024)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${N}${R}${P}${b64(salt)}${b64(digest)}"


def check_password(password, stored):
    try:
        _, n, r, p, salt, digest = stored.split("$")
        candidate = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                   maxmem=64 * 1024 * 1024)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, base64.b64decode(digest))


DUMMY_HASH = hash_password(secrets.token_urlsafe(16))  # a wrong code costs as much time as a wrong password


def folder(code):
    if not CODE.match(code or ""):
        raise ValueError("not a share code")
    return SHARES / code


def read_meta(code):
    try:
        return json.loads((folder(code) / "meta.json").read_text())
    except (OSError, ValueError):
        return None


def write_json(path, data):
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def write_meta(code, meta):
    write_json(folder(code) / "meta.json", meta)


def read_state(code):
    try:
        return json.loads((STATE / f"{code}.json").read_text())
    except (OSError, ValueError):
        return {"downloads": 0, "last": None}


def usable(meta, state, now=None):
    """Why a share can't be downloaded, or None if it can."""
    now = now or time.time()
    if meta is None or meta.get("revoked"):
        return "gone"
    if meta.get("status") != "ready":
        return "copying" if meta.get("status") == "copying" else "gone"
    if meta.get("expires") and now >= meta["expires"]:
        return "gone"
    if meta.get("max_downloads") and state.get("downloads", 0) >= meta["max_downloads"]:
        return "gone"
    return None


OPEN_MAX_SECONDS, OPEN_MAX_DOWNLOADS = 7 * 86400, 100


def is_open(code, meta):
    """A link that needs no password: made without one, only ever with a long code, and only while it
    has an end, both in time and in downloads (fleet-web sets both; this refuses one that hasn't)."""
    return (bool(meta) and meta.get("password") is None and len(code) == LONG
            and 0 < (meta.get("expires") or 0) - meta.get("created", 0) <= OPEN_MAX_SECONDS
            and 0 < (meta.get("max_downloads") or 0) <= OPEN_MAX_DOWNLOADS)


def all_shares():
    out = []
    if SHARES.is_dir():
        for d in SHARES.iterdir():
            if CODE.match(d.name):
                meta = read_meta(d.name)
                if meta:
                    out.append(meta | {"code": d.name, "state": read_state(d.name)})
    return sorted(out, key=lambda m: m.get("created", 0), reverse=True)
