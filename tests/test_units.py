import json

import pytest

from meldsandbox import crypto, db as dbmod, dockerfile
from meldsandbox.identity import Identity


def test_dockerfile_subset():
    parsed = dockerfile.parse("""
# comment
ARG PY=3.12
FROM python:${PY}-slim AS base
ENV PIP_NO_CACHE_DIR=1 \\
    APP_HOME=/app
WORKDIR $APP_HOME
RUN pip install \\
      numpy
RUN ["python", "-c", "print(1)"]
USER nobody
LABEL team=rl
CMD ["python", "-m", "http.server"]
""")
    assert parsed["base"] == "python:3.12-slim"
    assert parsed["steps"][0] == {"env": {"PIP_NO_CACHE_DIR": "1", "APP_HOME": "/app"}}
    assert parsed["steps"][1] == {"workdir": "/app"}
    assert parsed["steps"][2]["run"].split()[-3:] == ["pip", "install", "numpy"]
    assert "export PY=3.12;" in parsed["steps"][2]["run"]
    assert parsed["steps"][3]["run"].endswith("python -c 'print(1)'")
    assert parsed["steps"][4] == {"user": "nobody"}
    assert parsed["steps"][5] == {"cmd": ["python", "-m", "http.server"]}
    assert parsed["metadata"]["labels"] == {"team": "rl"}


@pytest.mark.parametrize("text, error", [
    ("RUN echo hi", "before FROM"),
    ("FROM a\nFROM b", "multi-stage"),
    ("FROM a\nCOPY . /app", "COPY is not supported"),
    ("FROM a\nWORKDIR relative", "absolute"),
    ("ARG X\nFROM a", "needs a default"),
    ("FROM a\nFROBNICATE x", "unknown instruction"),
    ("", "no FROM"),
])
def test_dockerfile_rejections(text, error):
    with pytest.raises(dockerfile.DockerfileError, match=error):
        dockerfile.parse(text)


def test_secret_encryption_binds_context():
    token = crypto.encrypt("hunter2", "org/name")
    assert "hunter2" not in token
    assert crypto.decrypt(token, "org/name") == "hunter2"
    with pytest.raises(Exception):
        crypto.decrypt(token, "other-org/name")


def test_preview_tokens_are_tamper_evident():
    token = crypto.sign_preview("prv_1", 2000000000)
    assert crypto.verify_preview(token) == ("prv_1", 2000000000)
    assert crypto.verify_preview(token.replace("2000000000", "2000000001")) is None
    assert crypto.verify_preview("prv_1.123") is None


def test_identity_auth():
    ident = Identity()
    p = ident.authenticate("Bearer dev-key")
    assert p.org == "default" and "environments:write" in p.scopes
    assert ident.cached("Bearer dev-key").org == "default"
    assert ident.cached("Bearer invalid") is None


def test_migrations_are_idempotent(tmp_path, monkeypatch):
    path = tmp_path / "api.db"
    monkeypatch.setattr(dbmod, "DB_PATH", path)
    monkeypatch.setattr(dbmod, "DATABASE_URL", None)
    database = dbmod.Database()
    assert database.schema_version() == dbmod.SCHEMA_VERSION
    again = dbmod.Database()
    assert again.schema_version() == dbmod.SCHEMA_VERSION
    applied = [r["version"] for r in again.all("SELECT version FROM schema_migrations ORDER BY version")]
    assert applied == [v for v, _, _ in dbmod.MIGRATIONS]


def test_namespace_runner_event_ring():
    from meldsandbox.runner import Events
    events = Events(size=3)
    for i in range(5):
        events.emit(f"env_{i}", "state", state="running")
    page = events.since(0)
    assert page["truncated"] and [e["seq"] for e in page["events"]] == [3, 4, 5]
    assert events.since(4) == {"epoch": events.epoch, "seq": 5, "truncated": False, "events": [page["events"][-1]]}
    assert json.dumps(page)
