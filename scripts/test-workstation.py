#!/usr/bin/env python3
"""End-to-end acceptance test for Personal Agent Cloud Workstations (Blender 3D / CAD / Chip EDA).

Starts a local Meld Sandbox API + Linux namespace runner if `--url` is not passed,
runs the full 3-domain workstation pipeline (`blender`, `cad`, `eda`), verifies
3-way parallel `client.fork()` exploration, live VNC RFB 3.8 streaming, interactive
3D/CAD/GDSII Web Preview, Split-View Studio Gateway ownership/sleep/wake, and
cleanup of all environments.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

from fastapi.testclient import TestClient
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.personal_agent.run import load_binding  # noqa: E402
from examples.workstation.studio import WorkstationBroker, create_studio_app  # noqa: E402
from meldsandbox.sdk import Client  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    p = argparse.ArgumentParser(description="Verify Blender 3D, Industrial CAD, and Chip Design (EDA) Cloud Workstations")
    p.add_argument("--url", help="Existing Meld Sandbox API URL (starts an isolated local cluster if omitted)")
    p.add_argument("--api-key", default=os.getenv("MELD_SANDBOX_API_KEY", "dev-key"))
    p.add_argument("--with-model", action="store_true", help="Also run real LLM + VLM agent mode")
    p.add_argument("--output", type=Path, default=ROOT / "example-results" / "workstation-acceptance")
    args = p.parse_args()

    if args.output.exists():
        shutil.rmtree(args.output)
    args.output.mkdir(mode=0o700, parents=True)

    local_data = None
    api_proc = None
    runner_proc = None
    api_url = args.url
    env = os.environ | {
        "PYTHONPATH": str(ROOT),
        "MELD_SANDBOX_QUOTA_CPU": "64",
        "MELD_SANDBOX_QUOTA_MEMORY": "128",
        "MELD_SANDBOX_QUOTA_DISK": "256",
    }

    try:
        if not api_url:
            if os.geteuid() != 0:
                raise SystemExit("Starting a local namespace runner requires root")
            local_data = Path(tempfile.mkdtemp(prefix="meld-workstation-suite-"))
            env["MELD_SANDBOX_DATA"] = str(local_data)
            api_port, runner_port = free_port(), free_port()
            api_url = f"http://127.0.0.1:{api_port}"
            api_proc = subprocess.Popen(
                [sys.executable, "-m", "meldsandbox.api", "--port", str(api_port)],
                cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            runner_proc = subprocess.Popen(
                [sys.executable, "-m", "meldsandbox.runner", "--port", str(runner_port), "--api-url", api_url],
                cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for _ in range(100):
                try:
                    if httpx.get(f"{api_url}/health", timeout=1).json().get("live_runners") == 1:
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("Local Meld Sandbox runner did not become ready")

        # 1. Run full 3-domain reference suite + keep workstation to test Studio Gateway
        state_file = args.output / "binding.json"
        ref_out = args.output / "reference"
        cmd = [
            sys.executable, "-m", "examples.workstation.run",
            "--url", api_url,
            "--api-key", args.api_key,
            "--domain", "all",
            "--mode", "reference",
            "--state", str(state_file),
            "--keep",
            "--output", str(ref_out),
        ]
        r = subprocess.run(cmd, cwd=ROOT, env=env, text=True, capture_output=True, timeout=360)
        if r.returncode != 0:
            raise RuntimeError(f"Reference run failed:\n{r.stdout}\n{r.stderr}")
        ref_result = json.loads((ref_out / "result.json").read_text())

        # 2. Verify Split-View Studio Gateway against the live kept workstation
        binding = load_binding(state_file, "demo-user", api_url)
        store_file = args.output / "studio-gateway.json"
        with Client(api_url, args.api_key, timeout=1800) as sdk_client:
            broker = WorkstationBroker(sdk_client, binding, store_file, domain="eda", idle_seconds=30)
            with TestClient(create_studio_app(broker)) as web:
                view = f"/w/{broker.data['view_token']}/"
                woke = web.post(view + "action", json={"action": "wake"})
                assert woke.status_code == 200 and woke.json()["lifecycle"] == "running"
                vpage = web.get(view + "viewer/")
                assert vpage.status_code == 200 and "Meld Cloud Workstation" in vpage.text
                manifest = web.get(view + "viewer/api/manifest").json()
                assert manifest["blender"]["mesh_count"] >= 10
                assert manifest["cad"]["watertight"] is True
                assert manifest["eda"]["sim_passed"] is True
                assert manifest["manim"]["mp4_bytes"] > 5000
                assert manifest["godot"]["score"] > 0
                assert manifest["gpu_lab"]["gsplat_psnr_db"] >= 25.0
                slept = web.post(view + "action", json={"action": "sleep"})
                assert slept.status_code == 200 and slept.json()["lifecycle"] == "stopped"
            sdk_client.delete_by_label(binding["labels"])

        # 3. Optional real LLM + VLM agent suite
        agent_result = None
        if args.with_model:
            agent_out = args.output / "agent"
            acmd = [
                sys.executable, "-m", "examples.workstation.run",
                "--url", api_url,
                "--api-key", args.api_key,
                "--domain", "all",
                "--mode", "agent",
                "--output", str(agent_out),
            ]
            ar = subprocess.run(acmd, cwd=ROOT, env=env, text=True, capture_output=True, timeout=600)
            if ar.returncode != 0:
                raise RuntimeError(f"Agent run failed:\n{ar.stdout}\n{ar.stderr}")
            agent_result = json.loads((agent_out / "result.json").read_text())

        with Client(api_url, args.api_key) as sdk_client:
            remaining = [e.id for e in sdk_client.environments(labels={"example": "workstation"})]
            assert remaining == [], f"Leaked workstation environments: {remaining}"

        summary = {
            "ok": True,
            "reference_elapsed_seconds": ref_result["elapsed_seconds"],
            "studio_gateway_verified": True,
            "blender_meshes": ref_result["results"]["blender"]["stats"]["mesh_count"],
            "blender_forks": ref_result["results"]["blender"]["forks"]["fork_count"],
            "cad_watertight": ref_result["results"]["cad"]["metrics"]["watertight"],
            "cad_gcode_layers": ref_result["results"]["cad"]["metrics"]["gcode_layers"],
            "cad_forks": ref_result["results"]["cad"]["forks"]["fork_count"],
            "eda_sim_passed": ref_result["results"]["eda"]["metrics"]["sim_passed"],
            "eda_total_cells": ref_result["results"]["eda"]["metrics"]["total_cells"],
            "eda_die_area_um2": ref_result["results"]["eda"]["metrics"]["die_area_um2"],
            "eda_forks": ref_result["results"]["eda"]["forks"]["fork_count"],
            "manim_mp4_bytes": ref_result["results"]["manim"]["metrics"]["mp4_bytes"],
            "manim_forks": ref_result["results"]["manim"]["forks"]["fork_count"],
            "godot_score": ref_result["results"]["godot"]["metrics"]["score"],
            "godot_forks": ref_result["results"]["godot"]["forks"]["fork_count"],
            "gpu_name": ref_result["results"]["gpu_lab"]["metrics"]["gpu_name"],
            "gpu_triton_bandwidth_gbps": ref_result["results"]["gpu_lab"]["metrics"]["hbm_bandwidth_gbps"],
            "gpu_triton_speedup_x": ref_result["results"]["gpu_lab"]["metrics"]["triton_speedup_x"],
            "gpu_gsplat_psnr_db": ref_result["results"]["gpu_lab"]["metrics"]["gsplat_psnr_db"],
            "gpu_forks": ref_result["results"]["gpu_lab"]["forks"]["fork_count"],
            "agent_verified": bool(agent_result),
            "agent_elapsed_seconds": agent_result["elapsed_seconds"] if agent_result else None,
        }
        (args.output / "acceptance.json").write_text(json.dumps(summary, indent=2) + "\n")
        print(json.dumps(summary, indent=2))
    finally:
        for proc in (runner_proc, api_proc):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if local_data:
            for line in Path("/proc/mounts").read_text().splitlines():
                if str(local_data) in line.split()[1]:
                    subprocess.run(["umount", "-l", line.split()[1]], stderr=subprocess.DEVNULL)
            shutil.rmtree(local_data, ignore_errors=True)


if __name__ == "__main__":
    main()
