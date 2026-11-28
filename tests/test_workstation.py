import json
from pathlib import Path
import struct

from fastapi.testclient import TestClient
import httpx
import pytest

from examples import common
from examples.workstation import domains, mcp_tools, studio, viewer_server


class FakeEnvironment:
    state = "running"
    id = "env_workstation_test"

    def __init__(self, now):
        self.now = now
        self.calls = []
        self.files = {}

    def exec(self, command, **kw):
        self.calls.append(command)
        return {"exit_code": 0, "stdout": '{"version":1}', "stderr": ""}

    def write(self, path, content):
        self.files[path] = content

    def read(self, path):
        return self.files.get(path, b"{}")

    def upload(self, src, dst):
        self.files[dst] = Path(src).read_bytes()

    def stop(self):
        self.state = "stopped"

    def start(self):
        self.state = "running"

    def create_preview(self, port, expires_in):
        return {
            "id": f"prv_{port}",
            "token": f"tok_{port}_{len(self.calls)}",
            "url": f"http://api.test/preview/tok_{port}_{len(self.calls)}/",
            "expires_at": self.now() + expires_in,
        }

    def previews(self):
        return []


def make_broker(tmp_path):
    clock = [1000.0]
    env = FakeEnvironment(lambda: clock[0])

    class FakeClient:
        def get(self, eid):
            return env

    b = studio.WorkstationBroker(
        FakeClient(),
        {"environment_id": "env_workstation_test", "url": "http://api.test"},
        tmp_path / "studio-store.json",
        domain="blender",
        idle_seconds=15,
        preview_seconds=120,
        clock=lambda: clock[0],
    )

    def ready():
        env.state = "running"
        b.data.update(lifecycle="running", ready=True)
        b.previews(force=True)

    b.ensure_running = ready
    return b, env, clock


def _box_stl_bytes(dx=20.0, dy=15.0, dz=10.0) -> bytes:
    hx, hy, hz = dx / 2.0, dy / 2.0, dz / 2.0
    v = [
        (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
        (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7),
    ]
    out = [b"\x00" * 80, struct.pack("<I", len(tris))]
    for i, j, k in tris:
        out.append(struct.pack("<12fH", 0.0, 0.0, 0.0, *v[i], *v[j], *v[k], 0))
    return b"".join(out)


def test_viewer_server_mesh_preview_and_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(viewer_server, "ROOT", tmp_path)
    monkeypatch.setattr(viewer_server, "ARTIFACTS", tmp_path / "artifacts")
    (tmp_path / "artifacts").mkdir(parents=True)

    stl_path = tmp_path / "artifacts" / "enclosure.stl"
    stl_path.write_bytes(_box_stl_bytes(20.0, 15.0, 10.0))
    (tmp_path / "artifacts" / "cad_metrics.json").write_text(
        json.dumps({"ok": True, "watertight": True, "volume_cm3": 3.0, "mass_pla_g": 3.72, "gcode_layers": 50})
    )
    viewer_server.append_note("agent", "CAD build complete", "cad")

    preview = viewer_server.build_mesh_preview()
    assert preview["available"] is True
    assert preview["source"] == "enclosure.stl"
    assert preview["vertex_count"] == 8 and preview["face_count"] == 12

    manifest = viewer_server.build_manifest()
    assert manifest["cad"]["watertight"] is True
    assert manifest["notes"][0]["text"] == "CAD build complete"
    assert any(f["name"] == "enclosure.stl" for f in manifest["files"])


def test_studio_gateway_capabilities_control_and_domain_dispatch(tmp_path, monkeypatch):
    b, env, clock = make_broker(tmp_path)
    monkeypatch.setattr(
        studio,
        "run_blender_workstation",
        lambda e, out, mode="reference", run_forks=False: {
            "domain": "blender",
            "mode": mode,
            "summary": "built lighthouse",
            "stats": {"mesh_count": 17},
        },
    )
    monkeypatch.setattr(
        studio,
        "fork_explore_blender",
        lambda e, out: {
            "domain": "blender",
            "fork_count": 3,
            "wall_time_seconds": 2.5,
            "variants": [{"variant_id": "sunset_golden", "title": "Golden Hour Sunset"}],
        },
    )

    with TestClient(studio.create_studio_app(b)) as client:
        view = f"/w/{b.data['view_token']}/"
        assert client.get("/w/wrong-token/state").status_code == 403
        page = client.get(view)
        assert page.status_code == 200 and "Meld Cloud Workstation" in page.text

        state = client.get(view + "state").json()
        assert not {"view_token", "agent_token", "previews", "api_url"} & state.keys()

        res = client.post(view + "run_domain", json={"domain": "blender", "mode": "reference"})
        assert res.status_code == 200 and res.json()["summary"] == "built lighthouse"

        fres = client.post(view + "fork_explore", json={"domain": "blender"})
        assert fres.status_code == 200 and fres.json()["fork_count"] == 3

        # Idle sleep & wake preserves view token
        clock[0] += 20
        assert b.maybe_sleep() is True and env.state == "stopped"
        woken = client.post(view + "action", json={"action": "wake"}).json()
        assert woken["lifecycle"] == "running" and woken["control"] == "human"


def test_vlm_critique_parses_fenced_json_and_keeps_key_on_host(monkeypatch):
    monkeypatch.setenv("CUA_CHAT_URL", "https://vlm.test/v1/chat/completions")
    monkeypatch.setenv("CUA_MODEL", "your-vision-model")
    monkeypatch.setenv("CUA_API_KEY", "secret-vlm-key")

    def respond(request):
        assert request.headers["Authorization"] == "Bearer secret-vlm-key"
        body = json.loads(request.content)
        assert body["model"] == "your-vision-model"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"score":9,"lighting_or_clarity":"crisp","geometry_or_layout":"balanced","recommended_refinement":"none"}\n```'
                        }
                    }
                ]
            },
        )

    client_cls = httpx.Client
    monkeypatch.setattr(common.httpx, "Client", lambda **kw: client_cls(transport=httpx.MockTransport(respond), **kw))
    critique = domains.vlm_critique_image(b"\x89PNG\r\n\x1a\n", "blender", "Check lighthouse")
    assert critique["mode"] == "vlm" and critique["score"] == 9 and critique["model"] == "your-vision-model"


def test_workstation_mcp_registers_domain_tools(tmp_path):
    server = mcp_tools.build_workstation_mcp("http://127.0.0.1:3000", "dev-key", output_dir=tmp_path / "mcp-out")
    assert server is not None
