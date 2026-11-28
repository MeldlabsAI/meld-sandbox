"""End-to-end Personal Agent Cloud Workstation runner (Blender 3D, Industrial CAD, Chip Design EDA).

Demonstrates:
1. Renting a cloud workstation sandbox from a Personal Agent (phone/laptop friendly)
2. Hybrid execution: fast code/API modeling (`bpy`, `OpenSCAD`/`PrusaSlicer`, `Verilog`/`Yosys`/`KLayout`)
   synchronized with the live 1280x900 X11 GUI desktop
3. VLM visual self-critique & automated refinement loop
4. 3-way parallel design/lighting/PPA exploration via `environment.fork(3)`
5. Live VNC/noVNC RFB 3.8 framebuffer stream + interactive 3D/CAD/GDSII Web Preview (`/preview/{token}/`)
6. Stop/Wake disk persistence across workstation sleep cycles
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import struct
import time
from urllib.parse import quote

import httpx
import websockets

from examples.common import cleanup, connect, parser, run_labels, save
from examples.personal_agent.run import owner_hash
from examples.workstation.domains import (
    ARTIFACTS,
    WORK,
    ensure_workstation_desktop,
    run_blender_workstation,
    run_cad_workstation,
    run_eda_workstation,
    run_godot_workstation,
    run_gpu_workstation,
    run_manim_workstation,
)
from examples.workstation.flagship_demos import (
    run_batch_sku_workstation,
    run_interior_workstation,
)
from examples.workstation.pharma import run_pharma_workstation


async def verify_rfb_stream(ws_url: str) -> dict:
    """Connect to the workstation VNC preview over WebSocket and verify a live 1280x900 framebuffer."""
    uri = ws_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    async with websockets.connect(uri, subprotocols=["binary"], max_size=2 ** 22) as ws:
        buf = b""

        async def read_exact(n):
            nonlocal buf
            while len(buf) < n:
                chunk = await asyncio.wait_for(ws.recv(), timeout=15)
                if isinstance(chunk, str):
                    chunk = chunk.encode()
                buf += chunk
            out, buf = buf[:n], buf[n:]
            return out

        version = (await read_exact(12)).decode("ascii", errors="replace").strip()
        await ws.send(b"RFB 003.008\n")
        nsec = (await read_exact(1))[0]
        sec_types = await read_exact(nsec)
        assert 1 in sec_types, f" Expected SecurityType None (1), got {list(sec_types)}"
        await ws.send(b"\x01")
        sec_result = struct.unpack("!I", await read_exact(4))[0]
        assert sec_result == 0, f"VNC auth failed: {sec_result}"
        await ws.send(b"\x01")  # ClientInit shared=1
        init = await read_exact(24)
        width, height = struct.unpack("!HH", init[:4])
        name_len = struct.unpack("!I", init[20:24])[0]
        desktop_name = (await read_exact(name_len)).decode("utf-8", errors="replace")
        # Request Raw encoding (0) and a 64x64 patch to verify live pixel delivery
        await ws.send(struct.pack("!BBHI", 2, 0, 1, 0))
        await ws.send(struct.pack("!BBHHHH", 3, 0, 100, 100, 64, 64))
        msg_type = (await read_exact(1))[0]
        assert msg_type == 0, f"Expected FramebufferUpdate (0), got {msg_type}"
        _pad, num_rects = struct.unpack("!BH", await read_exact(3))
        rect_hdr = await read_exact(12)
        rx, ry, rw, rh, enc = struct.unpack("!HHHHi", rect_hdr)
        pixels = await read_exact(rw * rh * 4)
        return {
            "protocol": version,
            "width": width,
            "height": height,
            "desktop_name": desktop_name,
            "sample_rect": [rx, ry, rw, rh],
            "sample_sha256": hashlib.sha256(pixels).hexdigest(),
        }


def verify_viewer_preview(base_url: str, environment) -> dict:
    """Verify the guest 3D / CAD / EDA preview server on port 8090 via signed Meld preview link."""
    prv = environment.create_preview(8090, expires_in=1800)
    static = environment.create_preview(6080, expires_in=1800)
    tcp = environment.create_preview(5900, expires_in=1800)
    viewer_url = f"{base_url.rstrip('/')}/preview/{prv['token']}/"
    tcp_path = f"preview/{tcp['token']}/tcp"
    desktop_url = f"{base_url.rstrip('/')}/preview/{static['token']}/vnc.html?autoconnect=1&resize=scale&path={quote(tcp_path, safe='')}"
    with httpx.Client(follow_redirects=True, timeout=15) as http:
        page = http.get(viewer_url)
        page.raise_for_status()
        assert "Meld Cloud Workstation" in page.text
        manifest = http.get(viewer_url + "api/manifest").json()
        mesh_preview = http.get(viewer_url + "api/mesh_preview.json").json()
    rfb_check = asyncio.run(verify_rfb_stream(f"{base_url.rstrip('/')}/preview/{tcp['token']}/tcp"))
    return {
        "viewer_url": viewer_url,
        "desktop_url": desktop_url,
        "manifest_files": [f["name"] for f in manifest.get("files", [])],
        "mesh_preview_available": mesh_preview.get("available", False),
        "mesh_preview_faces": mesh_preview.get("face_count", 0),
        "rfb": rfb_check,
    }


def save_binding(state_path: Path, user: str, url: str, environment_id: str, labels: dict, domain: str):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    binding = {
        "version": 1,
        "owner": owner_hash(user),
        "url": url,
        "environment_id": environment_id,
        "labels": labels,
        "domain": domain,
    }
    fd = os.open(state_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(binding, f, indent=2)


def main():
    p = parser("Personal Agent Cloud Workstation Demo (Blender 3D / CAD / Chip EDA / Manim / Godot / NVIDIA GPU Lab)")
    p.add_argument(
        "--domain",
        choices=["interior", "batch_sku", "flagship", "blender", "cad", "eda", "manim", "godot", "gpu_lab", "pharma", "tier1", "tier2", "all"],
        default="all",
    )
    p.add_argument("--mode", choices=["reference", "agent"], default="reference")
    p.add_argument("--no-forks", action="store_true", help="Skip 3-way parallel fork exploration")
    p.add_argument("--keep", action="store_true", help="Keep the workstation running for interactive exploration")
    p.add_argument("--state", type=Path, help="Optional binding file path to persist for `studio.py`")
    p.add_argument("--user", default="demo-user")
    args = p.parse_args()

    labels = run_labels("workstation")
    if args.domain == "all":
        domains = ["interior", "batch_sku", "blender", "cad", "eda", "manim", "godot", "gpu_lab", "pharma"]
    elif args.domain == "flagship":
        domains = ["interior", "batch_sku"]
    elif args.domain == "tier1":
        domains = ["blender", "cad", "eda"]
    elif args.domain == "tier2":
        domains = ["manim", "godot", "gpu_lab"]
    else:
        domains = [args.domain]
    run_forks = not args.no_forks

    with connect(args) as client:
        save(args.output / "run.json", {"labels": labels, "domain": args.domain, "mode": args.mode})
        try:
            t0 = time.monotonic()
            # Use network_block_all=True when running against local namespace backend so each
            # workstation gets an isolated loopback netns (no port collisions across Xvfb/VNC/bridge).
            env = client.create(
                name=f"workstation-{args.domain}",
                image=args.image,
                labels=labels | {"owner": owner_hash(args.user)},
                cpu=4,
                memory=8,
                disk=8,
                env={"MELD_ENABLE_GPU": "1"},
                idle_timeout=1800,
                network_block_all=True,
            )
            if args.state:
                save_binding(args.state, args.user, args.url, env.id, labels, domains[0])

            results = {}
            for dom in domains:
                dom_dir = args.output / dom
                dom_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                runner = {
                    "interior": run_interior_workstation,
                    "batch_sku": run_batch_sku_workstation,
                    "blender": run_blender_workstation,
                    "cad": run_cad_workstation,
                    "eda": run_eda_workstation,
                    "manim": run_manim_workstation,
                    "godot": run_godot_workstation,
                    "gpu_lab": run_gpu_workstation,
                    "pharma": run_pharma_workstation,
                }[dom]
                results[dom] = runner(env, dom_dir, mode=args.mode, run_forks=run_forks)

            preview_check = verify_viewer_preview(args.url, env)

            # Verify stop & wake disk persistence across workstation sleep cycles
            before_files = sorted(x["name"] for x in env.ls(ARTIFACTS))
            env.stop()
            assert env.state == "stopped"
            env.start()
            assert env.refresh().state == "running"
            ensure_workstation_desktop(env, domain=domains[-1])
            after_files = sorted(x["name"] for x in env.ls(ARTIFACTS))
            assert before_files == after_files, f"Artifacts changed across stop/start: {before_files} vs {after_files}"
            fresh_preview = verify_viewer_preview(args.url, env)

            summary = {
                "ok": True,
                "environment_id": env.id,
                "mode": args.mode,
                "domains_executed": domains,
                "forks_enabled": run_forks,
                "persistence_verified": True,
                "retained_artifacts": after_files,
                "desktop_url": fresh_preview["desktop_url"],
                "viewer_url": fresh_preview["viewer_url"],
                "rfb_verification": fresh_preview["rfb"],
                "results": results,
                "elapsed_seconds": round(time.monotonic() - t0, 3),
            }
            save(args.output / "result.json", summary)
            print(json.dumps({
                "ok": True,
                "environment_id": env.id,
                "domains": domains,
                "desktop_url": fresh_preview["desktop_url"],
                "viewer_url": fresh_preview["viewer_url"],
                "output": str(args.output),
                "elapsed_seconds": summary["elapsed_seconds"],
            }, indent=2))
        finally:
            if not args.keep:
                cleanup(client, labels)


if __name__ == "__main__":
    main()
