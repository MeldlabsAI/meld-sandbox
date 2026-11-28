"""Encryption of tenant secrets at rest and signing of preview-link tokens."""
import base64
import hashlib
import hmac
import os
import sys
import threading

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import config

_lock = threading.Lock()
_master = None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def master_key() -> bytes:
    global _master
    with _lock:
        if _master is None:
            if config.SECRETS_KEY:
                key = base64.b64decode(config.SECRETS_KEY)
            else:
                path = config.DATA_DIR / "secrets.key"
                if not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(base64.b64encode(os.urandom(32)))
                    print(f"[api] generated development secrets key at {path}; set MELD_SANDBOX_SECRETS_KEY "
                          "for production", file=sys.stderr, flush=True)
                key = base64.b64decode(path.read_bytes())
            if len(key) != 32:
                raise RuntimeError("MELD_SANDBOX_SECRETS_KEY must be 32 bytes, base64-encoded")
            _master = key
        return _master


def _subkey(purpose: bytes) -> bytes:
    return hmac.new(master_key(), b"meld-sandbox:" + purpose, hashlib.sha256).digest()


def encrypt(plaintext: str, context: str) -> str:
    """AES-256-GCM; `context` (org/name) is bound as associated data."""
    nonce = os.urandom(12)
    ct = AESGCM(_subkey(b"secrets")).encrypt(nonce, plaintext.encode(), context.encode())
    return "v1." + _b64(nonce + ct)


def decrypt(token: str, context: str) -> str:
    version, _, data = token.partition(".")
    if version != "v1":
        raise ValueError("unsupported secret format")
    raw = _unb64(data)
    return AESGCM(_subkey(b"secrets")).decrypt(raw[:12], raw[12:], context.encode()).decode()


def sign_preview(preview_id: str, expires_at: int) -> str:
    payload = f"{preview_id}.{expires_at}"
    sig = hmac.new(_subkey(b"preview"), payload.encode(), hashlib.sha256).digest()
    return f"{payload}.{_b64(sig[:24])}"


def verify_preview(token: str):
    """Return (preview id, expiry) for an authentic token, else None. Expiry is checked by the caller."""
    parts = token.split(".")
    if len(parts) != 3 or not parts[1].isdigit():
        return None
    expected = sign_preview(parts[0], int(parts[1]))
    if not hmac.compare_digest(expected, token):
        return None
    return parts[0], int(parts[1])
