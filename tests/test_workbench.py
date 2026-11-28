import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import threading

import httpx
import pytest
from fastapi import HTTPException

from examples import common
from examples.personal_agent.rfb import ClientFrames
from examples.personal_agent.workbench import Broker


class Environment:
    state = "running"

    def __init__(self, now):
        self.now = now
        self.calls = []
        self.entered, self.release = threading.Event(), threading.Event()
        self.slow = False

    def exec(self, command, **kw):
        self.calls.append(command)
        if self.slow and "type --clearmodifiers" in command:
            self.entered.set()
            assert self.release.wait(5)
        return {"exit_code": 1 if command.startswith("pgrep") else 0, "stdout": "", "stderr": ""}

    def stop(self):
        self.state = "stopped"

    def create_preview(self, port, expires_in):
        return {"id": str(len(self.calls)), "token": str(len(self.calls)) + str(port), "expires_at": self.now() + expires_in}

    def previews(self):
        return []


def broker(tmp_path):
    clock = [1000.0]
    e = Environment(lambda: clock[0])

    class Client:
        def get(self, eid):
            return e

    b = Broker(Client(), {"environment_id": "env_test", "url": "http://api.test"}, tmp_path / "gateway.json",
               idle_seconds=10, preview_seconds=60, clock=lambda: clock[0])
    def ready():
        e.state = "running"
        b.data.update(lifecycle="running", ready=True)
    b.ensure_running = ready
    return b, e, clock


def test_takeover_waits_for_current_action_then_fences_queued_actions(tmp_path):
    b, e, _ = broker(tmp_path)
    b.control("agent")
    generation = b.turn()["generation"]
    e.slow = True
    thread = threading.Thread(target=b.agent_action, args=(generation, {"action": "type", "text": "in flight"}))
    thread.start()
    assert e.entered.wait(2)
    acknowledged = threading.Event()
    takeover = threading.Thread(target=lambda: (b.control("takeover"), acknowledged.set()))
    takeover.start()
    assert not acknowledged.wait(.1)
    e.release.set()
    thread.join(3); takeover.join(3)
    assert acknowledged.is_set() and b.data["control"] == "human"
    before = list(e.calls)
    with pytest.raises(HTTPException) as denied:
        b.agent_action(generation, {"action": "click", "x": 220, "y": 520})
    assert denied.value.status_code == 409 and e.calls == before
    b.control("agent")
    with pytest.raises(HTTPException):
        b.agent_action(generation, {"action": "key", "key": "ctrl+a"})
    b.agent_action(b.turn()["generation"], {"action": "key", "key": "ctrl+a"})


def test_idle_observers_do_not_keep_vm_awake_but_model_lease_does(tmp_path):
    b, e, clock = broker(tmp_path)
    b.control("agent"); b.turn()
    clock[0] += 20
    assert not b.maybe_sleep()
    b.control("pause")
    for _ in range(5):
        b.status()  # viewer polls do not count as interaction
    clock[0] += 11
    assert b.maybe_sleep() and e.state == "stopped"
    token = b.data["view_token"]
    b.control("wake")
    assert e.state == "running" and b.data["view_token"] == token


def test_restart_keeps_url_but_revokes_prior_agent_generation(tmp_path):
    b, _, _ = broker(tmp_path)
    b.control("agent")
    generation = b.turn()["generation"]
    restarted = Broker(b.client, b.binding, b.store)
    assert restarted.data["view_token"] == b.data["view_token"]
    assert restarted.data["control"] == "human" and restarted.data["agent_state"] == "interrupted"
    with pytest.raises(HTTPException):
        restarted.agent_action(generation, {"action": "check"})
    assert b.store.stat().st_mode & 0o777 == 0o600


def test_rfb_parser_preserves_frames_and_identifies_input_across_fragments():
    handshake = b"RFB 003.008\n\x01\x01"
    display = struct.pack("!BBHHHH", 3, 0, 0, 0, 1280, 900)
    key = struct.pack("!BBHI", 4, 1, 0, ord("a"))
    pointer = struct.pack("!BBHH", 5, 1, 300, 400)
    stream = handshake + display + key + pointer + display
    parser = ClientFrames(); out = []
    for offset in range(0, len(stream), 3):
        out.extend(parser.feed(stream[offset:offset+3]))
    assert b"".join(frame for _, frame in out) == stream
    assert [frame for is_input, frame in out if is_input] == [key, pointer]
    with pytest.raises(ValueError):
        parser.feed(b"\x7f")


def test_cua_discards_model_action_after_takeover_and_observes_fresh_screen(tmp_path, monkeypatch):
    monkeypatch.setenv("CUA_CHAT_URL", "https://vision.test/chat")
    monkeypatch.setenv("CUA_MODEL", "vision")
    replies = iter(['{"action":"click","x":220,"y":520}', '{"action":"done","summary":"resumed"}'])
    requests = []
    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})
    client = httpx.Client
    monkeypatch.setattr(common.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    class Driver:
        turns = 0
        def before_turn(self):
            self.turns += 1
            return self.turns
        def execute(self, action, generation):
            if generation == 1:
                raise common.DesktopControlChanged()
            assert action == {"action": "check"}
        def screenshot(self, generation):
            assert generation == 2
            return b"fresh PNG"
    assert common.agent(None, "test", tmp_path / "trace.jsonl", cwd="/root", desktop=True,
                        desktop_driver=Driver(), max_steps=2) == "resumed"
    assert (tmp_path / "desktop-step-01-resumed.png").read_bytes() == b"fresh PNG"
    assert any(isinstance(m["content"], list) for m in requests[1]["messages"])


def test_notes_from_multiple_processes_are_not_lost(tmp_path):
    source = Path(__file__).resolve().parents[1] / "examples/personal_agent/portal.py"
    shutil.copy(source, tmp_path / "portal.py")
    script = "import portal,sys; [portal.append_note('agent',sys.argv[1]+'-'+str(i)) for i in range(20)]"
    processes = [subprocess.Popen([sys.executable, "-c", script, str(i)], cwd=tmp_path) for i in range(4)]
    assert all(p.wait(timeout=10) == 0 for p in processes)
    notes = json.loads((tmp_path / "notes.json").read_text())["notes"]
    assert len(notes) == len({n["text"] for n in notes}) == 80


def test_single_worker_lease_and_new_worker_after_expiration(tmp_path):
    b, _, clock = broker(tmp_path)
    b.control('agent')
    generation = b.turn('first')['generation']
    with pytest.raises(HTTPException):
        fresh = b.turn('second')['generation']
    clock[0] += 241
    fresh = b.turn('second')['generation']
    with pytest.raises(HTTPException):
        b.agent_action(generation, {'action': 'check'}, 'first')
    with pytest.raises(HTTPException):
        b.finish('stale completion', generation, worker='first')
    b.agent_action(fresh, {'action': 'check'}, 'second')
    assert b.finish('done', fresh, worker='second')['control'] == 'human'


def test_http_capabilities_are_separate_and_private_state_is_hidden(tmp_path):
    from fastapi.testclient import TestClient
    from examples.personal_agent.workbench import create_app
    b, _, _ = broker(tmp_path)
    with TestClient(create_app(b)) as client:
        view = '/w/' + b.data['view_token'] + '/'
        assert client.get('/w/invalid/state').status_code == 403
        status = client.get(view+'state')
        assert status.status_code == 200
        assert not {'agent_token', 'view_token', 'previews', 'api_url'} & status.json().keys()
        assert client.get('/agent/turn').status_code == 403
        assert client.get('/agent/turn', headers={'Authorization': 'Bearer '+b.data['view_token']}).status_code == 403
        auth = {'Authorization': 'Bearer '+b.data['agent_token']}
        assert client.get('/agent/turn', headers=auth).status_code == 409
        assert client.post(view+'action', json={'action': 'agent'}).status_code == 200
        assert client.get('/agent/turn', headers=auth).status_code == 200
        assert client.post(view+'action', json={'action': 'unknown'}).status_code == 400


@pytest.mark.parametrize('next_control', ['takeover', 'pause', 'agent'])
def test_stale_completion_cannot_override_control_or_new_task(tmp_path, next_control):
    b, _, _ = broker(tmp_path)
    b.control('agent')
    old = b.turn('worker')['generation']
    b.control(next_control)
    if next_control == 'agent':
        b.turn('worker')  # Same process, newer task/control generation.
    before = dict(b.data)
    with pytest.raises(HTTPException) as denied:
        b.finish('late completion', old, worker='worker')
    assert denied.value.status_code == 409 and b.data == before


def test_expired_lease_rejects_actions_and_requires_new_observation(tmp_path):
    b, e, clock = broker(tmp_path)
    b.control('agent')
    old = b.turn('worker')['generation']
    clock[0] += 240
    before = list(e.calls)
    with pytest.raises(HTTPException):
        b.agent_action(old, {'action': 'key', 'key': 'a'}, 'worker')
    with pytest.raises(HTTPException):
        b.finish('late completion', old, worker='worker')
    assert e.calls == before
    fresh = b.turn('worker')['generation']
    assert fresh > old
    b.agent_action(fresh, {'action': 'check'}, 'worker')
    assert b.finish('done', fresh, worker='worker')['summary'] == 'done'


def test_ready_wake_preserves_valid_previews_without_uploads(tmp_path, monkeypatch):
    from examples.personal_agent import workbench
    b, e, _ = broker(tmp_path)
    b.data.update(ready=True, lifecycle='running')
    b.previews()
    previews = b.data['previews']
    monkeypatch.setattr(workbench, 'resume_workspace', lambda *args: e)
    monkeypatch.setattr(e, 'exec', lambda *args, **kwargs: {'exit_code': 0})
    # Fake environment has no upload method; an unnecessary upload would fail.
    Broker.ensure_running(b)
    assert b.data['previews'] is previews
    assert b.data['ready']


def test_remote_completion_uses_acquired_generation_and_reports_stale_result():
    from examples.personal_agent.workbench import RemoteDesktop
    requests = []
    def respond(request):
        requests.append(request)
        if request.url.path == '/agent/turn':
            return httpx.Response(200, json={'generation': 12})
        assert json.loads(request.content)['generation'] == 12
        return httpx.Response(409, json={'detail': 'stale completion'})
    driver = RemoteDesktop('http://gateway.test', 'agent-secret')
    driver.http.close()
    driver.http = httpx.Client(base_url='http://gateway.test', transport=httpx.MockTransport(respond))
    assert driver.finish('never acquired control') is False and requests == []
    assert driver.before_turn() == 12
    assert driver.finish('late result') is False
    driver.http.close()
