#!/usr/bin/env python3
"""Record one real, complete sandbox lifecycle per workstation scenario.

For every scenario a *fresh* sandbox goes through
create -> desktop boot -> agent work -> VLM critique -> fork fan-out -> preview check
-> stop -> wake -> persistence check -> delete, while this script records

* every SDK call made against the sandbox (wall-clock start/end, command, exit code, output tail),
* every model call (agent turns and VLM critiques) with its real latency,
* the sandbox's X11 desktop (ffmpeg x11grab running inside the sandbox).

Nothing here is synthesized: `compose_lifecycle_video.py` only lays out what was recorded.

    AGENT_CHAT_URL=... AGENT_MODEL=... AGENT_API_KEY=... AGENT_NATIVE_TOOLS=1 CUA_MODEL=... \
    python3 -m examples.workstation.record_lifecycle --url http://127.0.0.1:3000 --domain all
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
import traceback

import examples.common as common
from examples.common import run_labels, save
from meldsandbox.sdk import Client
import examples.workstation.blender_citadel as citadel_mod
import examples.workstation.domains as domains_mod
from examples.workstation.domains import (
    ARTIFACTS,
    ensure_workstation_desktop,
    run_blender_workstation,
    run_cad_workstation,
    run_eda_workstation,
    run_godot_workstation,
    run_gpu_workstation,
    run_manim_workstation,
)
from examples.workstation.flagship_demos import run_batch_sku_workstation, run_interior_workstation
from examples.workstation.pharma import run_pharma_workstation
from examples.workstation.run import verify_viewer_preview

RUNNERS = {
    "interior": (run_interior_workstation, "blender"),
    "batch_sku": (run_batch_sku_workstation, "blender"),
    "blender": (run_blender_workstation, "blender"),
    "cad": (run_cad_workstation, "cad"),
    "eda": (run_eda_workstation, "eda"),
    "manim": (run_manim_workstation, "manim"),
    "godot": (run_godot_workstation, "godot"),
    "gpu_lab": (run_gpu_workstation, "gpu_lab"),
    "pharma": (run_pharma_workstation, "pharma"),
}
SPEC = {"cpu": 4, "memory": 8, "disk": 8, "env": {"MELD_ENABLE_GPU": "1"}, "idle_timeout": 1800, "network_block_all": True}
REC_DIR = "/root/.rec"
FPS = 8


def tail(text, limit=1500):
    text = text or ""
    return text if len(text) <= limit else "…" + text[-limit:]


class Recorder:
    def __init__(self):
        self.events = []
        self.lock = threading.Lock()
        self.agent_pending = set()

    @contextmanager
    def span(self, kind, title, **extra):
        event = {"kind": kind, "title": title, "t_start": time.time(), **extra}
        try:
            yield event
        except BaseException as exc:
            event["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            raise
        finally:
            event["t_end"] = time.time()
            with self.lock:
                self.events.append(event)


class RecordedEnv:
    """Transparent proxy over an SDK Environment that timestamps the calls shown in the video."""

    def __init__(self, env, rec, actor="sandbox"):
        self._env, self._rec, self._actor = env, rec, actor

    def __getattr__(self, name):
        return getattr(self._env, name)

    def _span(self, kind, title, **extra):
        return self._rec.span(kind, title, actor=self._actor, environment_id=self._env.id, **extra)

    def exec(self, command, **kw):
        by_agent = command in self._rec.agent_pending
        with self._span("exec", command, by_agent=by_agent) as ev:
            result = self._env.exec(command, **kw)
            ev.update(exit_code=result.get("exit_code"), stdout=tail(result.get("stdout")), stderr=tail(result.get("stderr"), 600))
            return result

    def start_command(self, command, **kw):
        with self._span("start_command", command):
            return self._env.start_command(command, **kw)

    def write(self, remote_path, data, mode=None):
        by_agent = remote_path in self._rec.agent_pending
        with self._span("write", remote_path, bytes=len(data), by_agent=by_agent,
                        preview=data[:1200] if by_agent and isinstance(data, str) else None):
            return self._env.write(remote_path, data, mode)

    def upload(self, local_path, remote_path, mode=None):
        with self._span("upload", remote_path, bytes=Path(local_path).stat().st_size):
            return self._env.upload(local_path, remote_path, mode)

    def read(self, remote_path):
        with self._span("read", remote_path) as ev:
            data = self._env.read(remote_path)
            ev["bytes"] = len(data)
            return data

    def fork(self, count=1, **kw):
        with self._span("fork", f"fork({count})", count=count) as ev:
            children = self._env.fork(count, **kw)
            ev["children"] = [c.id for c in children]
            return [RecordedEnv(c, self._rec, actor=f"fork-{i + 1}") for i, c in enumerate(children)]

    def create_preview(self, port, **kw):
        with self._span("preview", f"create_preview({port})", port=port):
            return self._env.create_preview(port, **kw)

    def stop(self):
        with self._span("stop", "POST /actions/stop") as ev:
            self._env.stop()
            ev["state"] = self._env.state

    def start(self):
        with self._span("start", "POST /actions/start") as ev:
            self._env.start()
            ev["state"] = self._env.refresh().state

    def delete(self):
        with self._span("delete", "DELETE /v1/environments/{id}"):
            return self._env.delete()


def patch_model_calls(rec):
    original = common.model_call

    def recorded(http, endpoint, body):
        has_image = any(
            isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"])
            for m in body.get("messages", [])
        )
        with rec.span("vlm" if has_image else "llm", body.get("model", "model")) as ev:
            message = original(http, endpoint, body)
            calls = []
            pending = set()
            for call in message.get("tool_calls") or []:
                fn = call.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                calls.append({"name": fn.get("name"), "target": str(args.get("command") or args.get("path") or args.get("summary") or "")[:400]})
                if args.get("command"):
                    pending.add(args["command"])
                if args.get("path"):
                    pending.add(args["path"])
            rec.agent_pending = pending
            ev.update(
                tool_calls=calls,
                reasoning=tail(message.get("reasoning_content") or "", 900),
                content=tail(message.get("content") or "", 900),
            )
            return message

    common.model_call = recorded
    domains_mod.model_call = recorded
    citadel_mod.model_call = recorded
    return original


def start_capture(env, index):
    """Record the sandbox's real X11 display from inside the sandbox."""
    env.exec(f"mkdir -p {REC_DIR}", timeout=10)
    env.start_command(
        f"date +%s.%N > {REC_DIR}/seg{index}.start; DISPLAY=:99 exec ffmpeg -nostdin -loglevel error -y "
        f"-f x11grab -framerate {FPS} -video_size 1280x900 -i :99 -c:v libx264 -preset ultrafast -crf 23 "
        f"-pix_fmt yuv420p -f mpegts {REC_DIR}/seg{index}.ts"
    )


def stop_capture(env, index, out_dir):
    env.exec("pkill -INT -f x11grab; for _ in $(seq 1 30); do pgrep -f x11grab >/dev/null || break; sleep 0.1; done", timeout=15)
    started = float(env.read(f"{REC_DIR}/seg{index}.start").decode().strip())
    local = out_dir / f"desktop_seg{index}.ts"
    env.download(f"{REC_DIR}/seg{index}.ts", local)
    env.exec(f"rm -f {REC_DIR}/seg{index}.ts", timeout=10)
    return {"file": local.name, "t_start": started, "fps": FPS, "bytes": local.stat().st_size}


def artifact_hashes(env):
    out = env.exec(f"cd {ARTIFACTS} && find . -maxdepth 1 -type f | sort | xargs sha256sum", timeout=60)
    assert out["exit_code"] == 0, out
    return dict(reversed(line.split(None, 1)) for line in out["stdout"].splitlines() if line.strip())


def strip_bytes(value):
    if isinstance(value, dict):
        return {k: strip_bytes(v) for k, v in value.items() if not isinstance(v, (bytes, bytearray))}
    if isinstance(value, list):
        return [strip_bytes(v) for v in value]
    return value


def record_domain(client, url, domain, out_dir, mode):
    out_dir.mkdir(parents=True, exist_ok=True)
    runner, gui = RUNNERS[domain]
    rec = Recorder()
    original_model_call = patch_model_calls(rec)
    labels = run_labels("workstation-lifecycle")
    meta = {
        "domain": domain,
        "mode": mode,
        "agent_model": os.environ.get("AGENT_MODEL") if mode == "agent" else None,
        "vlm_model": os.environ.get("CUA_MODEL"),
        "spec": SPEC,
        "segments": [],
        "ok": False,
    }
    env = None
    try:
        with rec.span("create", "POST /v1/environments", actor="sandbox") as ev:
            env = client.create(name=f"lifecycle-{domain}", labels=labels, **SPEC)
            ev.update(environment_id=env.id, state=env.state)
        meta["environment_id"] = env.id
        renv = RecordedEnv(env, rec)

        with rec.span("phase", "desktop_boot", actor="sandbox"):
            ensure_workstation_desktop(renv, domain=gui)
        start_capture(env, 1)

        with rec.span("phase", "work", actor="sandbox"):
            result = runner(renv, out_dir, mode=mode, run_forks=True)
        meta["result"] = strip_bytes(result)

        with rec.span("phase", "preview_check", actor="sandbox") as ev:
            preview = verify_viewer_preview(url, renv)
            ev.update(rfb=preview["rfb"], manifest_files=len(preview["manifest_files"]))

        with rec.span("hash", "sha256sum artifacts (before stop)", actor="sandbox") as ev:
            before = artifact_hashes(env)
            ev["files"] = len(before)
        time.sleep(1.0)
        meta["segments"].append(stop_capture(env, 1, out_dir))

        renv.stop()
        assert env.state == "stopped", env.state
        time.sleep(2.0)  # the sandbox really is down for this interval; the video shows it as such
        renv.start()
        assert env.state == "running", env.state

        with rec.span("phase", "desktop_reboot", actor="sandbox"):
            ensure_workstation_desktop(renv, domain=gui)
            if gui == "blender":
                renv.exec(
                    f"DISPLAY=:99 xdotool mousemove 640 748 click 1 sleep 0.3 mousemove 280 280 click 1 && "
                    f"python3 /root/workstation/blender_bridge.py --open-blend {ARTIFACTS}/scene.blend "
                    f"--code 'pass' --blend '' --glb '' --render '' --stats ''",
                    timeout=35,
                )
        start_capture(env, 2)
        with rec.span("hash", "sha256sum artifacts (after wake)", actor="sandbox") as ev:
            after = artifact_hashes(env)
            ev.update(files=len(after), identical=before == after)
        assert before == after, "artifacts changed across stop/start"
        meta["persistence"] = {"files": len(after), "identical": True, "sha256": after}
        time.sleep(3.0)
        meta["segments"].append(stop_capture(env, 2, out_dir))

        renv.delete()
        env = None
        meta["ok"] = True
    except Exception:
        meta["error"] = traceback.format_exc()
        print(meta["error"])
    finally:
        common.model_call = original_model_call
        domains_mod.model_call = original_model_call
        citadel_mod.model_call = original_model_call
        try:
            client.delete_by_label(labels)
        except Exception as exc:  # the lifecycle already deleted it on success
            print(f"cleanup: {exc}")
        meta["events"] = sorted(rec.events, key=lambda e: e["t_start"])
        save(out_dir / "lifecycle.json", meta)
    return meta


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", default=os.getenv("MELD_SANDBOX_URL", "http://127.0.0.1:3000"))
    p.add_argument("--api-key", default=os.getenv("MELD_SANDBOX_API_KEY", "dev-key"))
    p.add_argument("--domain", default="all", help="comma separated list or 'all'")
    p.add_argument("--mode", choices=["reference", "agent"], default="agent")
    p.add_argument("--output", type=Path, default=Path("example-results") / "lifecycle-videos")
    args = p.parse_args()
    names = list(RUNNERS) if args.domain == "all" else args.domain.split(",")
    with Client(args.url, args.api_key, timeout=1800, retries=8) as client:
        for name in names:
            t0 = time.time()
            meta = record_domain(client, args.url, name, args.output / name, args.mode)
            print(json.dumps({"domain": name, "ok": meta["ok"], "events": len(meta["events"]),
                              "segments": meta["segments"], "seconds": round(time.time() - t0, 1)}))


if __name__ == "__main__":
    main()
