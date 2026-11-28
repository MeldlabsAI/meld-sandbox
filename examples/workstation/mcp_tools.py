"""Personal Agent MCP Server for Cloud 3D (Blender), CAD (OpenSCAD/PrusaSlicer), and Chip Design (EDA).

Exposes domain-aware workstation tools on top of Meld Sandbox so a personal agent
running on a phone, tablet, or lightweight laptop can rent and operate heavy
engineering software in the cloud with live noVNC GUI & 3D Web Preview links.
"""
import argparse
import json
import os
from pathlib import Path
import shlex
from typing import Optional
from urllib.parse import quote

from examples.workstation.domains import (
    ARTIFACTS,
    WORK,
    ensure_workstation_desktop,
    fork_explore_blender,
    fork_explore_cad,
    fork_explore_eda,
    fork_explore_godot,
    fork_explore_gpu,
    fork_explore_manim,
    run_blender_workstation,
    run_cad_workstation,
    run_eda_workstation,
    run_godot_workstation,
    run_gpu_workstation,
    run_manim_workstation,
)
from meldsandbox.mcp_server import _server_class
from meldsandbox.sdk import Client


def build_workstation_mcp(url: str, api_key: str, output_dir: Optional[Path] = None):
    mcp = _server_class()(
        "meld-cloud-workstation",
        instructions=(
            "Rent and operate cloud engineering workstations (Blender 3D Studio, Industrial CAD + 3D Printing, "
            "and Chip Design RTL-to-GDSII EDA) on Meld Sandbox. Every workstation provides both fast code/API "
            "execution and live VNC/noVNC + interactive 3D Web Preview links for mobile or desktop takeover."
        ),
    )
    client = Client(url, api_key, timeout=1800)
    out_root = output_dir or Path("example-results/mcp-workstation")
    out_root.mkdir(mode=0o700, parents=True, exist_ok=True)

    @mcp.tool()
    def open_workstation(domain: str = "blender", cpu: int = 4, memory_gib: float = 6, disk_gib: float = 8,
                         image: Optional[str] = None) -> dict:
        """Create and start a cloud workstation for `blender`, `cad`, `eda`, `manim`, `godot`, or `gpu_lab`."""
        if domain not in ("blender", "cad", "eda", "manim", "godot", "gpu_lab"):
            raise ValueError("domain must be 'blender', 'cad', 'eda', 'manim', 'godot', or 'gpu_lab'")
        e = client.create(
            name=f"workstation-{domain}",
            image=image,
            cpu=cpu,
            memory=memory_gib,
            disk=disk_gib,
            env={"MELD_ENABLE_GPU": "1"},
            network_block_all=True,
            labels={"app": "workstation", "domain": domain},
        )
        ensure_workstation_desktop(e, domain=domain)
        static = e.create_preview(6080, expires_in=3600)
        tcp = e.create_preview(5900, expires_in=3600)
        viewer = e.create_preview(8090, expires_in=3600)
        tcp_path = f"preview/{tcp['token']}/tcp"
        desktop_url = f"{url.rstrip('/')}/preview/{static['token']}/vnc.html?autoconnect=1&resize=scale&path={quote(tcp_path, safe='')}"
        viewer_url = f"{url.rstrip('/')}/preview/{viewer['token']}/"
        return {
            "sandbox_id": e.id,
            "domain": domain,
            "state": e.state,
            "desktop_novnc_url": desktop_url,
            "interactive_3d_preview_url": viewer_url,
        }

    @mcp.tool()
    def blender_execute_bpy(sandbox_id: str, bpy_code: str) -> dict:
        """Execute a `bpy` Python script inside the live Blender 4.0 GUI window, render the frame, and export `.glb`."""
        e = client.get(sandbox_id)
        ensure_workstation_desktop(e, domain="blender")
        e.write(f"{WORK}/mcp_custom.py", bpy_code)
        r = e.exec(f"python3 {WORK}/blender_bridge.py --script {WORK}/mcp_custom.py", timeout=90)
        if r["exit_code"] != 0:
            raise RuntimeError(f"Blender execution failed: {r['stdout']}\n{r['stderr']}")
        e.exec("curl -fsS http://127.0.0.1:8090/api/mesh_preview.json >/dev/null", timeout=15)
        e.exec(f"DISPLAY=:99 scrot -o {ARTIFACTS}/blender_desktop.png", timeout=10)
        return json.loads(e.read(f"{ARTIFACTS}/scene_stats.json"))

    @mcp.tool()
    def cad_build_and_slice(sandbox_id: str, scad_code: Optional[str] = None, wall_mm: float = 2.4,
                            fill_density: str = "20%") -> dict:
        """Compile an OpenSCAD parametric part to `.stl`/`.glb`, verify watertightness, and slice G-code with PrusaSlicer."""
        e = client.get(sandbox_id)
        ensure_workstation_desktop(e, domain="cad")
        if scad_code:
            e.write(f"{WORK}/enclosure.scad", scad_code)
        res = run_cad_workstation(e, out_root, mode="reference", run_forks=False)
        if wall_mm != 2.4 or fill_density != "20%":
            e.exec(f"python3 {WORK}/cad_build.py --wall {wall_mm} --fill-density {shlex.quote(fill_density)}", timeout=120)
            res["metrics"] = json.loads(e.read(f"{ARTIFACTS}/cad_metrics.json"))
        return res["metrics"]

    @mcp.tool()
    def eda_run_rtl_to_gds(sandbox_id: str, verilog_rtl: Optional[str] = None, fifo_depth: int = 8,
                           abc_goal: str = "balanced") -> dict:
        """Run Verilator lint, Icarus Verilog testbench simulation, Yosys gate synthesis, and KLayout GDSII layout."""
        e = client.get(sandbox_id)
        ensure_workstation_desktop(e, domain="eda")
        res = run_eda_workstation(e, out_root, mode="reference", run_forks=False)
        if verilog_rtl:
            e.write(f"{WORK}/uart_fifo.v", verilog_rtl)
        if verilog_rtl or fifo_depth != 8 or abc_goal != "balanced":
            e.exec(f"python3 {WORK}/eda_flow.py --fifo-depth {int(fifo_depth)} --abc-goal {shlex.quote(abc_goal)}", timeout=120)
            res["metrics"] = json.loads(e.read(f"{ARTIFACTS}/eda_metrics.json"))
        return res["metrics"]

    @mcp.tool()
    def manim_render_animation(sandbox_id: str, preset: str = "fourier_harmonics") -> dict:
        """Render a Manim mathematical/physics animation (`fourier_harmonics`, `lorenz_phase`, or `damped_wave`) to MP4 + PNG."""
        e = client.get(sandbox_id)
        res = run_manim_workstation(e, out_root, mode="reference", run_forks=False)
        if preset != "fourier_harmonics":
            e.exec(f"python3 {WORK}/manim_runner.py --preset {shlex.quote(preset)}", timeout=90)
            res["metrics"] = json.loads(e.read(f"{ARTIFACTS}/manim_metrics.json"))
        return res["metrics"]

    @mcp.tool()
    def godot_build_and_playtest(sandbox_id: str, fire_interval: int = 3, enemy_count: int = 14) -> dict:
        """Build and playtest the Godot 3.5 Orbital Defense game and export the playable HTML5 Web edition."""
        e = client.get(sandbox_id)
        res = run_godot_workstation(e, out_root, mode="reference", run_forks=False)
        if fire_interval != 3 or enemy_count != 14:
            e.exec(
                f"DISPLAY=:99 python3 {WORK}/godot_builder.py --fire-interval {int(fire_interval)} --enemy-count {int(enemy_count)}",
                timeout=60,
            )
            res["metrics"] = json.loads(e.read(f"{ARTIFACTS}/godot_metrics.json"))
        return res["metrics"]

    @mcp.tool()
    def gpu_run_triton_and_gsplat(sandbox_id: str, num_gaussians: int = 512, block_size: int = 256) -> dict:
        """Benchmark a custom Triton GPU kernel and run CUDA Differentiable 3D Gaussian Splatting on NVIDIA GPU."""
        e = client.get(sandbox_id)
        res = run_gpu_workstation(e, out_root, mode="reference", run_forks=False)
        if num_gaussians != 512 or block_size != 256:
            e.exec(
                f"python3 {WORK}/gpu_lab_runner.py --num-gaussians {int(num_gaussians)} --block-size {int(block_size)}",
                timeout=90,
            )
            res["metrics"] = json.loads(e.read(f"{ARTIFACTS}/gpu_metrics.json"))
        return res["metrics"]

    @mcp.tool()
    def fork_parallel_variants(sandbox_id: str, domain: str = "blender") -> dict:
        """Fork 3 parallel child sandboxes via `environment.fork(3)` to evaluate 3 design/lighting/PPA/GPU variants concurrently."""
        e = client.get(sandbox_id)
        fn = {
            "blender": fork_explore_blender,
            "cad": fork_explore_cad,
            "eda": fork_explore_eda,
            "manim": fork_explore_manim,
            "godot": fork_explore_godot,
            "gpu_lab": fork_explore_gpu,
        }.get(domain)
        if not fn:
            raise ValueError("domain must be 'blender', 'cad', 'eda', 'manim', 'godot', or 'gpu_lab'")
        return fn(e, out_root)

    @mcp.tool()
    def run_preset_showcase(sandbox_id: str, domain: str = "blender") -> dict:
        """Run the complete end-to-end showcase (build + VLM critique + 3-way Fork exploration) for any domain."""
        e = client.get(sandbox_id)
        fn = {
            "blender": run_blender_workstation,
            "cad": run_cad_workstation,
            "eda": run_eda_workstation,
            "manim": run_manim_workstation,
            "godot": run_godot_workstation,
            "gpu_lab": run_gpu_workstation,
        }.get(domain)
        if not fn:
            raise ValueError("domain must be 'blender', 'cad', 'eda', 'manim', 'godot', or 'gpu_lab'")
        return fn(e, out_root, mode="reference", run_forks=True)

    return mcp


def main():
    ap = argparse.ArgumentParser(prog="meld-workstation-mcp")
    ap.add_argument("--url", default=os.getenv("MELD_SANDBOX_URL", "http://127.0.0.1:3000"))
    ap.add_argument("--key", default=os.getenv("MELD_SANDBOX_API_KEY", "dev-key"))
    ap.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8766)
    args = ap.parse_args()
    server = build_workstation_mcp(args.url, args.key)
    if args.transport == "stdio":
        server.run(transport="stdio")
    elif hasattr(server.settings, "port"):
        server.settings.host, server.settings.port = args.host, args.port
        server.run(transport=args.transport)
    else:
        server.run(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
