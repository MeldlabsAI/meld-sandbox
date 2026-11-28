import os
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit


def setting(name, default=None):
    """Read a setting directly or from its Docker/Kubernetes secret file."""
    file_path = os.environ.get(f"{name}_FILE")
    if file_path:
        return Path(file_path).read_text().strip()
    return os.environ.get(name, default)


PKG_DIR = Path(__file__).resolve().parent
CODE_ROOT = PKG_DIR.parent  # bind-mounted read-only into each sandbox at /.meld-sandbox/lib

DATA_DIR = Path(setting("MELD_SANDBOX_DATA", "/var/lib/meld-sandbox"))

# Runner local state
RUN_DIR = DATA_DIR / "run"            # per-sandbox metadata + mountpoints
SB_DIR = RUN_DIR / "sb"
IMAGES_DIR = RUN_DIR / "images"       # tmpfs: extracted snapshot layers (contain overlay whiteouts)
OBJECTS_DIR = DATA_DIR / "objects"    # S3 stand-in: archives + snapshots (shared between runners)

# Control plane
DB_PATH = DATA_DIR / "api.db"
DATABASE_URL = setting("MELD_SANDBOX_DATABASE_URL")
if DATABASE_URL and os.environ.get("MELD_SANDBOX_DATABASE_PASSWORD_FILE"):
    parts = urlsplit(DATABASE_URL)
    password = quote(Path(os.environ["MELD_SANDBOX_DATABASE_PASSWORD_FILE"]).read_text().strip(), safe="")
    host = parts.hostname or "localhost"
    if parts.port:
        host += f":{parts.port}"
    user = quote(parts.username or "", safe="")
    DATABASE_URL = urlunsplit((parts.scheme, f"{user}:{password}@{host}", parts.path,
                               parts.query, parts.fragment))

# Base image: the host root filesystem used read-only as the lowest overlay layer.
BASE_ROOTFS = setting("MELD_SANDBOX_BASE_ROOTFS", "/")

# Paths hidden (empty tmpfs) inside every sandbox: host secrets and platform state.
MASK_PATHS = [p for p in os.environ.get(
    "MELD_SANDBOX_MASK_PATHS", f"/root:/home:/tmp:/var:/opt:/workspace:/mnt:/media:/srv:{DATA_DIR}:"
    "/run:/var/lib:/var/log:/var/run:/etc/shadow:/etc/gshadow:/etc/ssh:/etc/credentials:"
    "/etc/profile.d/dockerenv.sh").split(":") if p]

# Capabilities kept for sandbox processes (Docker default set; no SYS_ADMIN, no NET_ADMIN, ...)
SANDBOX_CAPS = ["chown", "dac_override", "fowner", "fsetid", "kill", "setgid", "setuid",
                "setpcap", "net_bind_service", "net_raw", "sys_chroot", "mknod",
                "audit_write", "setfcap"]

RUNNER_TOKEN = setting("MELD_SANDBOX_RUNNER_TOKEN", "dev-runner-token")
RUNNER_ID = setting("MELD_SANDBOX_RUNNER_ID", "runner-1")
METRICS_TOKEN = setting("MELD_SANDBOX_METRICS_TOKEN")

# Static API keys: supports "key:org" pairs in MELD_SANDBOX_API_KEYS or a single MELD_SANDBOX_API_KEY
_raw_keys = setting("MELD_SANDBOX_API_KEYS", "")
API_KEYS = {}
for _item in (_raw_keys.split(",") if _raw_keys else []):
    _item = _item.strip()
    if not _item:
        continue
    if ":" in _item:
        _k, _org = _item.split(":", 1)
        API_KEYS[_k] = _org
    else:
        API_KEYS[_item] = "default"
_single_key = setting("MELD_SANDBOX_API_KEY")
if _single_key:
    API_KEYS[_single_key] = "default"
if not API_KEYS:
    API_KEYS["dev-key"] = "default"

ORG_QUOTA = {
    "cpu": int(os.environ.get("MELD_SANDBOX_QUOTA_CPU", "64")),
    "memory": int(os.environ.get("MELD_SANDBOX_QUOTA_MEMORY", "128")),     # GiB
    "disk": int(os.environ.get("MELD_SANDBOX_QUOTA_DISK", "500")),         # GiB
    "sandboxes": int(os.environ.get("MELD_SANDBOX_QUOTA_SANDBOXES", "200")),
}


def org_quota(_org=None):
    return ORG_QUOTA


# 32-byte AES-256-GCM key (base64) for secrets and preview-link signing. When unset, a
# key is generated under DATA_DIR on first use.
SECRETS_KEY = setting("MELD_SANDBOX_SECRETS_KEY")

# Externally reachable API URL used in path-based preview links, and optional wildcard domain
# for host-based preview links (<port>-<env hex>.<domain>).
PUBLIC_URL = (setting("MELD_SANDBOX_PUBLIC_URL") or "").rstrip("/")
PREVIEW_DOMAIN = (setting("MELD_SANDBOX_PREVIEW_DOMAIN") or "").lower().strip(".")
PREVIEW_SCHEME = setting("MELD_SANDBOX_PREVIEW_SCHEME", "https")
PREVIEW_COOKIE_SECURE = setting("MELD_SANDBOX_PREVIEW_COOKIE_SECURE", "true").lower() != "false"

# Control-plane scheduling and reconciliation.
RUNNER_TIMEOUT = float(os.environ.get("MELD_SANDBOX_RUNNER_TIMEOUT", "10"))  # heartbeat expiry
RECONCILE_INTERVAL = float(os.environ.get("MELD_SANDBOX_RECONCILE_INTERVAL", "2"))
FULL_RESYNC_INTERVAL = float(os.environ.get("MELD_SANDBOX_FULL_RESYNC_INTERVAL", "30"))
RECONCILE_WORKERS = int(os.environ.get("MELD_SANDBOX_RECONCILE_WORKERS", "32"))
ORPHAN_GRACE = float(os.environ.get("MELD_SANDBOX_ORPHAN_GRACE", "60"))
