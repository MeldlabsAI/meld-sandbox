"""Session-wide control plane + fake runner on real sockets.

Configuration is read by meldsandbox.config at import time, so the environment is prepared here
before any meldsandbox module is imported.
"""
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(Path(__file__).parent)]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


API_PORT, RUNNER_PORT = free_port(), free_port()
DATA = Path(tempfile.mkdtemp(prefix="meld-sandbox-tests-"))

os.environ.update({
    "MELD_SANDBOX_DATA": str(DATA),
    "MELD_SANDBOX_API_KEYS": "dev-key:default,org2-key:org2",
    "MELD_SANDBOX_QUOTA_SANDBOXES": "100000",
    "MELD_SANDBOX_QUOTA_CPU": "100000",
    "MELD_SANDBOX_QUOTA_MEMORY": "100000",
    "MELD_SANDBOX_QUOTA_DISK": "10000000",
    "MELD_SANDBOX_RECONCILE_INTERVAL": "0.2",
    "MELD_SANDBOX_FULL_RESYNC_INTERVAL": "1",
    "MELD_SANDBOX_ORPHAN_GRACE": "1",
    "MELD_SANDBOX_RUNNER_TIMEOUT": "5",
    "MELD_SANDBOX_PREVIEW_DOMAIN": "preview.test",
})

import uvicorn  # noqa: E402

from fake_runner import FakeRunner  # noqa: E402
from meldsandbox import api  # noqa: E402
from meldsandbox.sdk import Client  # noqa: E402

API_URL = f"http://127.0.0.1:{API_PORT}"


class Stack:
    def __init__(self):
        server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=API_PORT, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        while not server.started:
            time.sleep(0.01)
        self.runner = FakeRunner().serve(RUNNER_PORT, API_URL, heartbeat_interval=0.3)
        self.url = API_URL
        self.wait(lambda: api.live_runners(), timeout=10)

    def client(self, key="dev-key"):
        return Client(self.url, key, retries=0)

    @staticmethod
    def wait(fn, timeout=10, interval=0.05):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                value = fn()
                if value:
                    return value
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(interval)
        raise TimeoutError(f"condition not met within {timeout}s (last error: {last!r})")


@pytest.fixture(scope="session")
def stack():
    return Stack()


@pytest.fixture
def client(stack):
    with stack.client() as c:
        yield c
