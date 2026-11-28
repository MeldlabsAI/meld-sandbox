"""Verify real guest computations locally; these checks do not emulate VM isolation."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys

import pytest
import httpx

from examples import common
from examples.data_analysis.analyze import analyze
from examples.evaluation.run import evaluate
from examples.personal_agent.run import load_binding, owner_hash
from meldsandbox.sdk import Client, AsyncClient
import asyncio

ROOT = Path(__file__).resolve().parents[1]


def test_model_actions_accept_fences_and_never_silently_run_extra_commands():
    action, extra = common.parse_action('```json\n{"action":"exec","command":"echo first"}\n```')
    assert action["command"] == "echo first" and not extra
    action, extra = common.parse_action('{"action":"exec","command":"echo first"}\n{"action":"exec","command":"echo second"}')
    assert action["command"] == "echo first" and extra


def test_cua_coordinates_map_from_normalized_model_space_to_display_pixels():
    assert common.desktop_pixel(220, 520) == (282, 468)
    assert common.desktop_pixel(220, 629) == (282, 566)
    assert common.desktop_pixel(1000, 1000) == (1279, 899)
    with pytest.raises(ValueError):
        common.desktop_pixel(1280, 900)


def test_native_model_tools_preserve_call_ids_and_execute_each_requested_action(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_CHAT_URL", "https://model.test/chat/completions")
    monkeypatch.setenv("AGENT_MODEL", "native-test")
    monkeypatch.setenv("AGENT_NATIVE_TOOLS", "1")
    calls = []
    responses = iter([
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": "exec", "arguments": '{"command":"echo hello"}'}},
            {"id": "call-2", "type": "function", "function": {"name": "write", "arguments": '{"path":"/root/a","content":"ok"}'}},
        ]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call-3", "type": "function", "function": {"name": "done", "arguments": '{"summary":"verified"}'}}
        ]},
    ])

    def respond(request):
        body = json.loads(request.content)
        assert {x["function"]["name"] for x in body["tools"]} == {"exec", "write", "done"}
        if calls:
            assert [m["tool_call_id"] for m in body["messages"] if m["role"] == "tool"] == ["call-1", "call-2"]
        return httpx.Response(200, json={"choices": [{"message": next(responses)}]})

    client_type = httpx.Client
    monkeypatch.setattr(common.httpx, "Client", lambda **kw: client_type(transport=httpx.MockTransport(respond), **kw))

    class Guest:
        def exec(self, command, **kwargs):
            calls.append(("exec", command))
            return {"exit_code": 0, "stdout": "hello", "stderr": ""}

        def write(self, path, content):
            calls.append(("write", path, content))
            return {"ok": True}

    assert common.agent(Guest(), "test", tmp_path / "trajectory.jsonl", cwd="/root", max_steps=2) == "verified"
    assert calls == [("exec", "echo hello"), ("write", "/root/a", "ok")]


def test_csv_artifacts_and_html_escaping(tmp_path):
    summary = analyze(ROOT / "examples/data_analysis/sales.csv", tmp_path / "report")
    assert summary == {"rows": 6, "total_revenue": "6000.00",
                       "by_category": {"Software": "3600.00", "Services": "2400.00"}}
    assert (tmp_path / "report/totals.csv").read_text().splitlines() == [
        "category,revenue", "Software,3600.00", "Services,2400.00"]
    source = tmp_path / "input.csv"
    source.write_text('category,revenue\n<script>,0.10\n<script>,0.20\nreturns,-0.10\n')
    summary = analyze(source, tmp_path / "escaped")
    assert summary["total_revenue"] == "0.20"
    html = (tmp_path / "escaped/report.html").read_text()
    assert "&lt;script&gt;" in html and "<script>" not in html


@pytest.mark.parametrize("content", ["category,revenue\n", "category,revenue\na,NaN\n",
                                     "category,revenue\n,1\n", "wrong,headers\na,1\n"])
def test_csv_invalid_input_is_not_silently_dropped(tmp_path, content):
    source = tmp_path / "input.csv"
    source.write_text(content)
    with pytest.raises(ValueError):
        analyze(source, tmp_path / "output")


class LocalGuest:
    """Run only our checked-in fixture code in temporary directories for tests."""
    def __init__(self, directory):
        self.directory = directory
        self.id = directory.name
        directory.mkdir()
        (directory / "grade.py").write_bytes((ROOT / "examples/evaluation/grade.py").read_bytes())

    def write(self, path, content):
        (self.directory / Path(path).name).write_text(content)

    def exec(self, command, *, cwd, timeout):
        try:
            result = subprocess.run([sys.executable, "grade.py", "candidate.py"], cwd=self.directory,
                                    timeout=timeout, text=True, capture_output=True)
            return {"exit_code": result.returncode, "stdout": result.stdout,
                    "stderr": result.stderr, "timed_out": False}
        except subprocess.TimeoutExpired:
            return {"exit_code": 124, "stdout": "", "stderr": "", "timed_out": True}


def test_parallel_grading_distinguishes_wrong_crashed_and_timed_out(tmp_path):
    candidates = [json.loads(line) for line in
                  (ROOT / "examples/evaluation/candidates.jsonl").read_text().splitlines()]
    guests = [LocalGuest(tmp_path / c["id"]) for c in candidates]
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(lambda pair: evaluate(*pair, timeout=1), zip(guests, candidates)))
    assert [(r["status"], r["reward"]) for r in records] == [
        ("passed", 1), ("failed", 0), ("execution_error", 0), ("timeout", 0)]
    assert len({r["environment_id"] for r in records}) == 4


def test_grading_infrastructure_failure_is_not_a_candidate_failure():
    class BrokenGuest:
        id = "broken"

        def write(self, *args):
            raise ConnectionError("runner unavailable")

    record = evaluate(BrokenGuest(), {"id": "candidate", "code": ""}, timeout=1)
    assert record["status"] == "infrastructure_error"
    assert record["reward"] == 0


def test_agent_executes_tools_and_keeps_model_key_on_host(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_CHAT_URL", "https://model.test/chat/completions")
    monkeypatch.setenv("AGENT_MODEL", "test-model")
    monkeypatch.setenv("AGENT_API_KEY", "host-only-key")
    replies = iter(['not JSON', '{"action":"write","path":"/root/file","content":"hello"}',
                    '{"action":"exec","command":"cat /root/file"}',
                    '{"action":"done","summary":"verified"}'])

    def respond(request):
        assert request.headers["Authorization"] == "Bearer host-only-key"
        assert "host-only-key" not in request.content.decode()
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    client_type = httpx.Client
    monkeypatch.setattr(common.httpx, "Client", lambda **kw: client_type(
        transport=httpx.MockTransport(respond), **kw))

    class Guest:
        def write(self, path, content):
            assert (path, content) == ("/root/file", "hello")
            return {"ok": True}

        def exec(self, command, *, cwd, timeout):
            assert (command, cwd, timeout) == ("cat /root/file", "/root", 120)
            return {"exit_code": 0, "stdout": "hello", "stderr": ""}

    transcript = tmp_path / "trajectory.jsonl"
    assert common.agent(Guest(), "test", transcript, cwd="/root", max_steps=4) == "verified"
    records = [json.loads(line) for line in transcript.read_text().splitlines()]
    assert any("Invalid action" in r.get("tool", "") for r in records)
    assert any("hello" in r.get("tool", "") for r in records)
    assert "host-only-key" not in transcript.read_text()


def test_personal_workspace_binding_survives_a_new_session_and_rejects_mismatch(tmp_path):
    state = tmp_path / "workspace.json"
    state.write_text(json.dumps({"owner": owner_hash("alice"), "url": "http://api.test",
                                 "environment_id": "env_persisted"}))
    assert load_binding(state, "alice", "http://api.test/")["environment_id"] == "env_persisted"
    with pytest.raises(ValueError, match="different demo user"):
        load_binding(state, "bob", "http://api.test")
    with pytest.raises(ValueError, match="different API endpoint"):
        load_binding(state, "alice", "http://another.test")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_sdk_retries_disconnect_only_for_replayable_idempotent_calls(asynchronous):
    calls = []

    def respond(request):
        calls.append(request.method)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("stale keep-alive socket")
        return httpx.Response(200, json={"id": "deleted"})

    if asynchronous:
        async def check():
            async with AsyncClient("http://api.test", retries=1) as client:
                await client.http.aclose()
                client.http = httpx.AsyncClient(base_url="http://api.test", transport=httpx.MockTransport(respond))
                assert (await client._request("DELETE", "/environment"))["id"] == "deleted"
                calls.clear()
                with pytest.raises(httpx.RemoteProtocolError):
                    await client._request("POST", "/execute", json={"command": "side-effect"})
                assert calls == ["POST"]
        asyncio.run(check())
    else:
        with Client("http://api.test", retries=1) as client:
            client.http.close()
            client.http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(respond))
            assert client._request("DELETE", "/environment")["id"] == "deleted"
            calls.clear()
            with pytest.raises(httpx.RemoteProtocolError):
                client._request("POST", "/execute", json={"command": "side-effect"})
            assert calls == ["POST"]
