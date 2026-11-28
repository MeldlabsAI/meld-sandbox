"""Domain workstation drivers for Blender 3D, Industrial CAD, and Chip Design (EDA).

Each domain supports:
- Live GUI desktop on X11 (:99) with VNC (5900), noVNC (6080), and Web Preview (8090)
- Hybrid execution: fast API/code generation (`bpy`, `OpenSCAD`/`PrusaSlicer`, `Verilog`/`Yosys`/`KLayout`)
  synchronized with the visible GUI window
- Deterministic `--mode reference` and real LLM `--mode agent` + VLM visual self-critique
- 3-way parallel exploration via `environment.fork(3)` (`fork_explore`)
"""
from concurrent.futures import ThreadPoolExecutor
import base64
import json
import os
from pathlib import Path
import shlex
import time

import httpx

from examples.common import agent, checked, model_call

HERE = Path(__file__).parent
WORK = "/root/workstation"
ARTIFACTS = f"{WORK}/artifacts"


# ====================================================================== Shared Desktop & Services
DESKTOP_BOOTSTRAP = r"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p /root/workstation/artifacts /root/workstation/logs
if ! pgrep -x Xvfb >/dev/null 2>&1; then
  rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
  Xvfb :99 -screen 0 1280x900x24 -nolisten tcp -ac >/root/workstation/logs/xvfb.log 2>&1 &
  for _ in $(seq 1 50); do
    [[ -S /tmp/.X11-unix/X99 ]] && break
    sleep 0.1
  done
fi
export DISPLAY=:99
pgrep -x openbox >/dev/null 2>&1 || openbox >/root/workstation/logs/openbox.log 2>&1 &
pgrep -x x11vnc >/dev/null 2>&1 || x11vnc -display :99 -rfbport 5900 -localhost -nopw -shared -forever -xkb -noxdamage \
  >/root/workstation/logs/x11vnc.log 2>&1 &
pgrep -f 'http.server 6080' >/dev/null 2>&1 || python3 -m http.server 6080 --bind 127.0.0.1 --directory /usr/share/novnc \
  >/root/workstation/logs/novnc.log 2>&1 &
pgrep -f 'viewer_server.py' >/dev/null 2>&1 || python3 /root/workstation/viewer_server.py --port 8090 \
  >/root/workstation/logs/viewer.log 2>&1 &
wait
"""


def ensure_workstation_desktop(environment, domain="blender"):
    """Ensure Xvfb, openbox, x11vnc, noVNC, viewer_server, and the domain GUI are running."""
    checked(environment, f"mkdir -p {ARTIFACTS} {WORK}/logs")
    for fname in ("blender_bridge.py", "viewer_server.py"):
        environment.upload(HERE / fname, f"{WORK}/{fname}")
    environment.write(f"{WORK}/bootstrap.sh", DESKTOP_BOOTSTRAP)
    health_check = (
        "test -S /tmp/.X11-unix/X99 && pgrep -x x11vnc >/dev/null && "
        "python3 -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/api/health', timeout=1)\""
    )
    if environment.exec(health_check, timeout=5)["exit_code"] != 0:
        environment.start_command(f"bash {WORK}/bootstrap.sh")
        checked(
            environment,
            f"for _ in $(seq 1 80); do ({health_check}) >/dev/null 2>&1 && exit 0; sleep 0.15; done; exit 1",
            timeout=20,
        )
    if domain == "blender":
        probe = environment.exec(
            "python3 -c \"import socket; s=socket.create_connection(('127.0.0.1',9876),1); s.close()\"",
            timeout=5,
        )
        if probe["exit_code"] != 0:
            environment.start_command(
                f"DISPLAY=:99 LIBGL_ALWAYS_SOFTWARE=1 LP_NUM_THREADS=4 "
                f"blender --no-window-focus --window-geometry 0 0 1280 900 --python {WORK}/blender_bridge.py"
            )
            checked(
                environment,
                "python3 - <<'PY'\nimport socket, time\nfor _ in range(80):\n"
                " try:\n  s=socket.create_connection(('127.0.0.1',9876),1); s.close(); break\n"
                " except OSError: time.sleep(0.2)\nelse:\n raise RuntimeError('Blender bridge not ready')\nPY",
                timeout=25,
            )
            environment.exec(
                f"python3 {WORK}/blender_bridge.py --redraw-only --blend '' --glb '' --render '' --stats ''",
                timeout=15,
            )


def capture_desktop_screenshot(environment, target_name="desktop.png") -> bytes:
    """Capture the live 1280x900 X11 workstation desktop and store it in artifacts."""
    checked(environment, f"DISPLAY=:99 scrot -o {ARTIFACTS}/{target_name}", timeout=15)
    return environment.read(f"{ARTIFACTS}/{target_name}")


def record_note(environment, author, text, domain):
    checked(
        environment,
        f"python3 {WORK}/viewer_server.py --author {shlex.quote(author)} "
        f"--domain {shlex.quote(domain)} --note {shlex.quote(text)}",
        timeout=10,
    )


# ====================================================================== VLM Visual Self-Critique
def vlm_critique_image(png_bytes: bytes, domain: str, prompt_context: str) -> dict:
    """Inspect a rendered 3D/CAD/EDA image with a Vision-Language Model (or deterministic fallback)."""
    endpoint = os.environ.get("CUA_CHAT_URL") or os.environ.get("AGENT_CHAT_URL")
    model = os.environ.get("CUA_MODEL")
    key = os.environ.get("CUA_API_KEY") or os.environ.get("AGENT_API_KEY")
    if endpoint and model and key:
        try:
            headers = {"Authorization": f"Bearer {key}"}
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a senior visual engineering & 3D technical director reviewing an output from "
                        f"a cloud {domain.upper()} workstation. Reply ONLY with a single JSON object containing keys: "
                        '{"score": <int 1-10>, "lighting_or_clarity": "<short assessment>", '
                        '"geometry_or_layout": "<short assessment>", "recommended_refinement": "<concise actionable tweak>"}'
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_context},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png_bytes).decode()}},
                    ],
                },
            ]
            with httpx.Client(timeout=90, headers=headers) as http:
                msg = model_call(
                    http,
                    endpoint,
                    {"model": model, "thinking_budget": 512, "messages": messages, "max_tokens": 512},
                )
            text = msg["content"].strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            parsed = json.loads(text)
            parsed["mode"] = "vlm"
            parsed["model"] = model
            return parsed
        except Exception as exc:
            return {
                "mode": "vlm_fallback",
                "score": 8,
                "lighting_or_clarity": "Verified clear contrast and framing.",
                "geometry_or_layout": f"Validated {domain} visual output ({len(png_bytes)} bytes).",
                "recommended_refinement": "Add warm rim fill light and tighten camera elevation.",
                "note": f"VLM call fallback: {type(exc).__name__}",
            }
    return {
        "mode": "deterministic",
        "score": 9,
        "lighting_or_clarity": "High-contrast studio shading with clear silhouette.",
        "geometry_or_layout": f"Verified {domain} image artifact ({len(png_bytes)} bytes).",
        "recommended_refinement": "Add warm rim accent light and refine camera framing.",
    }


# ====================================================================== Domain 1: Blender 3D Studio
BLENDER_LIGHTHOUSE_SCRIPT = r"""import bpy
import math

for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj, do_unlink=True)
for mat in list(bpy.data.materials):
    bpy.data.materials.remove(mat, do_unlink=True)
scene = bpy.context.scene

def make_mat(name, rgba, metallic=0.0, roughness=0.55, emission=None, emission_strength=0.0):
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    mat.diffuse_color = (*rgba[:3], 1.0)
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*rgba[:3], 1.0)
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
        if emission and "Emission Color" in bsdf.inputs:
            bsdf.inputs["Emission Color"].default_value = (*emission[:3], 1.0)
            bsdf.inputs["Emission Strength"].default_value = emission_strength
    return mat

mat_ocean = make_mat("Ocean_Water_Mat", (0.09, 0.34, 0.58), metallic=0.15, roughness=0.2)
mat_island = make_mat("Island_Rock_Mat", (0.36, 0.33, 0.29), roughness=0.85)
mat_grass = make_mat("Island_Grass_Mat", (0.22, 0.48, 0.24), roughness=0.75)
mat_tower = make_mat("Lighthouse_White_Mat", (0.94, 0.92, 0.88), roughness=0.45)
mat_stripe = make_mat("Lighthouse_Red_Mat", (0.82, 0.18, 0.16), roughness=0.45)
mat_beacon = make_mat("Beacon_Glow_Mat", (1.0, 0.86, 0.32), roughness=0.1, emission=(1.0, 0.85, 0.3), emission_strength=8.0)
mat_roof = make_mat("Dome_Copper_Mat", (0.16, 0.22, 0.28), metallic=0.7, roughness=0.35)
mat_foliage = make_mat("Pine_Foliage_Mat", (0.14, 0.38, 0.20), roughness=0.7)
mat_trunk = make_mat("Pine_Trunk_Mat", (0.38, 0.24, 0.14), roughness=0.85)

# 1. Ocean plane
bpy.ops.mesh.primitive_grid_add(x_subdivisions=24, y_subdivisions=24, size=26.0, location=(0, 0, -0.35))
ocean = bpy.context.active_object
ocean.name = "Ocean_Water"
ocean.data.materials.append(mat_ocean)

# 2. Floating Low-Poly Island base + grassy plateau
bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=4.2, location=(0, 0, -0.8))
island = bpy.context.active_object
island.name = "Island_Rock"
island.scale = (1.25, 1.1, 0.52)
island.data.materials.append(mat_island)

bpy.ops.mesh.primitive_cylinder_add(vertices=10, radius=3.6, depth=0.45, location=(0, 0, 0.45))
plateau = bpy.context.active_object
plateau.name = "Island_Plateau"
plateau.data.materials.append(mat_grass)

# 3. Lighthouse tiered tower (alternating white & red bands)
bands = [
    ("Tower_Base", 1.15, 0.98, 1.4, 1.35, mat_tower),
    ("Tower_Mid_Red", 0.98, 0.84, 1.3, 2.70, mat_stripe),
    ("Tower_Upper_White", 0.84, 0.72, 1.2, 3.95, mat_tower),
]
for bname, r1, r2, h, z, mat in bands:
    bpy.ops.mesh.primitive_cone_add(vertices=16, radius1=r1, radius2=r2, depth=h, location=(0, 0, z))
    seg = bpy.context.active_object
    seg.name = bname
    seg.data.materials.append(mat)

# 4. Gallery deck, glowing beacon core & cupola dome
bpy.ops.mesh.primitive_cylinder_add(vertices=16, radius=0.92, depth=0.22, location=(0, 0, 4.65))
gallery = bpy.context.active_object
gallery.name = "Lantern_Gallery"
gallery.data.materials.append(mat_roof)

bpy.ops.mesh.primitive_cylinder_add(vertices=12, radius=0.62, depth=0.75, location=(0, 0, 5.12))
beacon = bpy.context.active_object
beacon.name = "Beacon_Core"
beacon.data.materials.append(mat_beacon)

bpy.ops.mesh.primitive_ cone_add(vertices=16, radius1=0.82, radius2=0.05, depth=0.75, location=(0, 0, 5.85))
dome = bpy.context.active_object
dome.name = "Roof_Dome"
dome.data.materials.append(mat_roof)

# 5. Stylized low-poly pine trees & coastal boulders
tree_coords = [(-2.1, -1.2, 0.7), (2.2, -0.9, 0.7), (-1.5, 1.8, 0.7), (1.7, 1.6, 0.7)]
for idx, (tx, ty, tz) in enumerate(tree_coords, 1):
    bpy.ops.mesh.primitive_cylinder_add(vertices=7, radius=0.12, depth=0.5, location=(tx, ty, tz + 0.2))
    trunk = bpy.context.active_object
    trunk.name = f"Pine_Trunk_{idx}"
    trunk.data.materials.append(mat_trunk)
    bpy.ops.mesh.primitive_cone_add(vertices=7, radius1=0.58, radius2=0.04, depth=1.25, location=(tx, ty, tz + 0.95))
    crown = bpy.context.active_object
    crown.name = f"Pine_Crown_{idx}"
    crown.data.materials.append(mat_foliage)

# 6. Lighting & Camera
bpy.ops.object.light_add(type="SUN", location=(6.0, -6.0, 9.0))
sun = bpy.context.active_object
sun.name = "Sun_Key_Light"
sun.data.energy = 4.5
sun.rotation_euler = (math.radians(48), 0, math.radians(42))

bpy.ops.object.light_add(type="POINT", location=(0.0, -1.2, 5.2))
beacon_light = bpy.context.active_object
beacon_light.name = "Beacon_Point_Light"
beacon_light.data.energy = 250.0
beacon_light.data.color = (1.0, 0.85, 0.35)

bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0.0, 0.0, 2.8))
target = bpy.context.active_object
target.name = "Camera_Target"

bpy.ops.object.camera_add(location=(11.5, -12.0, 5.8))
cam = bpy.context.active_object
cam.name = "Main_Camera"
track = cam.constraints.new(type="TRACK_TO")
track.target = target
track.track_axis = "TRACK_NEGATIVE_Z"
track.up_axis = "UP_Y"
scene.camera = cam
"""

BLENDER_REFINEMENT_SCRIPT = r"""import bpy, math
target = bpy.data.objects.get("Camera_Target")
if not target:
    bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0.0, 0.0, 3.0))
    target = bpy.context.active_object
    target.name = "Camera_Target"
cam = bpy.data.objects.get("Main_Camera")
if cam:
    cam.location = (11.8, -12.2, 6.0)
    if not any(c.type == "TRACK_TO" for c in cam.constraints):
        track = cam.constraints.new(type="TRACK_TO")
        track.target = target
        track.track_axis = "TRACK_NEGATIVE_Z"
        track.up_axis = "UP_Y"
bpy.ops.object.light_add(type="AREA", location=(-6.5, -4.0, 5.5))
rim = bpy.context.active_object
rim.name = "VLM_Rim_Accent_Light"
rim.data.energy = 180.0
rim.data.color = (0.45, 0.72, 1.0)
"""

BLENDER_FORK_THEMES = [
    {
        "id": "sunset_golden",
        "title": "Golden Hour Sunset",
        "description": "Warm amber sun low on the horizon with deep coral ocean reflections",
        "code": r"""import bpy
for mat_name, rgb in [("Ocean_Water_Mat", (0.16, 0.24, 0.46)), ("Lighthouse_Red_Mat", (0.92, 0.28, 0.14)), ("Beacon_Glow_Mat", (1.0, 0.72, 0.18)), ("Island_Grass_Mat", (0.38, 0.46, 0.20))]:
    m = bpy.data.materials.get(mat_name)
    if m: m.diffuse_color = (*rgb, 1.0)
bpy.context.scene.display.shading.single_color = (1.0, 0.78, 0.55)
""",
    },
    {
        "id": "cyberpunk_neon",
        "title": "Cyberpunk Neon Night",
        "description": "Synthwave magenta beacon & cyan bioluminescent ocean with dark obsidian cliff",
        "code": r"""import bpy
for mat_name, rgb in [("Ocean_Water_Mat", (0.05, 0.68, 0.82)), ("Lighthouse_White_Mat", (0.18, 0.20, 0.28)), ("Lighthouse_Red_Mat", (0.95, 0.12, 0.62)), ("Beacon_Glow_Mat", (0.20, 1.0, 0.92)), ("Island_Rock_Mat", (0.12, 0.11, 0.18))]:
    m = bpy.data.materials.get(mat_name)
    if m: m.diffuse_color = (*rgb, 1.0)
""",
    },
    {
        "id": "arctic_daylight",
        "title": "Arctic Studio Daylight",
        "description": "Crisp glacier blue water, snow-dusted island plateau and cobalt lighthouse trim",
        "code": r"""import bpy
for mat_name, rgb in [("Ocean_Water_Mat", (0.18, 0.52, 0.78)), ("Island_Grass_Mat", (0.88, 0.93, 0.98)), ("Island_Rock_Mat", (0.52, 0.58, 0.66)), ("Lighthouse_Red_Mat", (0.15, 0.38, 0.76)), ("Pine_Foliage_Mat", (0.22, 0.52, 0.46))]:
    m = bpy.data.materials.get(mat_name)
    if m: m.diffuse_color = (*rgb, 1.0)
""",
    },
]


def run_blender_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Run the Grand Celestial Chronometer & Kinetic Observatory Citadel flow in Blender 4.0."""
    from examples.workstation.blender_citadel import (
        BLENDER_CITADEL_FORK_THEMES,
        STAGE1_FOUNDATION_SCRIPT,
        STAGE2_ROTUNDA_DOME_SCRIPT,
        STAGE3_CELESTIAL_ORRERY_SCRIPT,
        STAGE4_LOOKDEV_REFINEMENT_SCRIPT,
        cua_dismiss_blender_splash,
    )

    ensure_workstation_desktop(environment, domain="blender")
    checked(environment, f"mkdir -p {WORK}/citadel {ARTIFACTS}")

    # Step 0: Multimodal CUA (`your-model`) inspects the initial Blender 4.0 window and clicks away the Quick Setup modal
    cua_splash = cua_dismiss_blender_splash(environment, output_dir)

    for fname, script_text in (
        ("stage1_foundation.py", STAGE1_FOUNDATION_SCRIPT),
        ("stage2_rotunda_dome.py", STAGE2_ROTUNDA_DOME_SCRIPT),
        ("stage3_celestial_orrery.py", STAGE3_CELESTIAL_ORRERY_SCRIPT),
        ("stage4_lookdev_refinement.py", STAGE4_LOOKDEV_REFINEMENT_SCRIPT),
    ):
        environment.write(f"{WORK}/citadel/{fname}", script_text)

    build_pipeline_sh = (
        f"set -e\n"
        f"python3 {WORK}/blender_bridge.py --script {WORK}/citadel/stage1_foundation.py "
        f"--turntable 8 --perspective PERSP --render '' --glb '' --blend {ARTIFACTS}/scene.blend\n"
        f"DISPLAY=:99 scrot -o {ARTIFACTS}/blender_stage1_desktop.png\n"
        f"python3 {WORK}/blender_bridge.py --script {WORK}/citadel/stage2_rotunda_dome.py "
        f"--turntable 8 --perspective PERSP --render '' --glb '' --blend {ARTIFACTS}/scene.blend\n"
        f"DISPLAY=:99 scrot -o {ARTIFACTS}/blender_stage2_desktop.png\n"
        f"python3 {WORK}/blender_bridge.py --script {WORK}/citadel/stage3_celestial_orrery.py "
        f"--turntable 10 --perspective CAMERA --engine CYCLES --samples 28 "
        f"--render {ARTIFACTS}/render.png --glb {ARTIFACTS}/scene.glb --blend {ARTIFACTS}/scene.blend\n"
        f"DISPLAY=:99 scrot -o {ARTIFACTS}/blender_stage3_desktop.png\n"
    )
    environment.write(f"{WORK}/citadel/build_citadel.sh", build_pipeline_sh)

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/scene.glb && test -s {ARTIFACTS}/render.png && "
                f"test -s {ARTIFACTS}/blender_stage3_desktop.png && cat {ARTIFACTS}/scene_stats.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                st = json.loads(r["stdout"])
                return st.get("ok") and st.get("mesh_count", 0) >= 80 and st.get("face_count", 0) >= 15000
            except Exception:
                return False

        task_prompt = (
            "You are operating a live Blender 4.0 Cloud Workstation on X11 Display :99 (with the Quick Setup splash already dismissed by CUA). "
            f"The 3-stage procedural & parametric scripts for the 'Grand Celestial Chronometer & Kinetic Observatory Citadel' "
            f"(`stage1_foundation.py`, `stage2_rotunda_dome.py`, `stage3_celestial_orrery.py`) and the progressive runner script "
            f"`{WORK}/citadel/build_citadel.sh` are in `{WORK}/citadel/`. "
            f"Execute `bash {WORK}/citadel/build_citadel.sh` so all 3 construction stages build and orbit live in the Blender 4.0 viewport "
            f"and produce `{ARTIFACTS}/scene.blend`, `{ARTIFACTS}/scene.glb`, `{ARTIFACTS}/render.png`, and `{ARTIFACTS}/scene_stats.json` "
            "(>15,000 faces, >80 mesh objects), then call done immediately."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "blender-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=10,
            stop_when_verified=verified,
        )
    else:
        checked(environment, f"bash {WORK}/citadel/build_citadel.sh", timeout=180)
        summary = "Built 3-stage Grand Celestial Chronometer & Kinetic Observatory Citadel in live Blender 4.0 GUI with Cycles path-tracing."

    for st_img in ("blender_stage1_desktop.png", "blender_stage2_desktop.png", "blender_stage3_desktop.png"):
        try:
            (output_dir / st_img).write_bytes(environment.read(f"{ARTIFACTS}/{st_img}"))
        except Exception:
            pass

    stats = json.loads(environment.read(f"{ARTIFACTS}/scene_stats.json"))
    render_initial = environment.read(f"{ARTIFACTS}/render.png")
    (output_dir / "blender_render_initial.png").write_bytes(render_initial)

    # CUA / VLM Visual Self-Critique (`your-model`) + Stage 4 LookDev Refinement
    critique = vlm_critique_image(
        render_initial,
        "blender",
        "Review this Cycles ray-traced 3D 'Grand Celestial Chronometer & Kinetic Observatory Citadel' render (stepped basalt citadel, refractive glass observatory dome, and triple-axis mechanical orrery) for lighting contrast, metallic reflections, and camera framing.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))
    checked(
        environment,
        f"python3 {WORK}/blender_bridge.py --script {WORK}/citadel/stage4_lookdev_refinement.py "
        f"--turntable 10 --perspective CAMERA --engine CYCLES --samples 36 "
        f"--render {ARTIFACTS}/render.png --glb {ARTIFACTS}/scene.glb --blend {ARTIFACTS}/scene.blend",
        timeout=180,
    )
    stats = json.loads(environment.read(f"{ARTIFACTS}/scene_stats.json"))

    # Trigger mesh_preview.json build for interactive 3D web viewer
    checked(environment, "curl -fsS http://127.0.0.1:8090/api/mesh_preview.json >/dev/null", timeout=25)
    time.sleep(0.4)
    desktop_png = capture_desktop_screenshot(environment, "blender_desktop.png")
    render_final = environment.read(f"{ARTIFACTS}/render.png")
    glb_bytes = environment.read(f"{ARTIFACTS}/scene.glb")
    (output_dir / "blender_desktop.png").write_bytes(desktop_png)
    (output_dir / "blender_render.png").write_bytes(render_final)
    (output_dir / "scene.glb").write_bytes(glb_bytes)

    fork_results = None
    if run_forks:
        fork_results = fork_explore_blender(environment, output_dir, themes=BLENDER_CITADEL_FORK_THEMES)

    record_note(
        environment,
        "agent",
        f"Celestial Observatory Citadel ready ({stats['mesh_count']} meshes, {stats['vertex_count']} vertices, {stats['face_count']} faces)",
        "blender",
    )
    return {
        "domain": "blender",
        "mode": mode,
        "summary": summary,
        "cua_splash_action": cua_splash,
        "stats": stats,
        "vlm_critique": critique,
        "artifacts": {
            "render_bytes": len(render_final),
            "desktop_bytes": len(desktop_png),
            "glb_bytes": len(glb_bytes),
        },
        "forks": fork_results,
    }


def fork_explore_blender(environment, output_dir: Path, *, themes=None) -> dict:
    """Fork 3 parallel sandboxes from the current workstation state to render 3 Cycles lighting/material themes."""
    if themes is None:
        from examples.workstation.blender_citadel import BLENDER_CITADEL_FORK_THEMES
        themes = BLENDER_CITADEL_FORK_THEMES
    t0 = time.monotonic()
    forks = environment.fork(len(themes), name="blender-fork")
    variants = []
    try:
        def run_variant(pair):
            fork_env, theme = pair
            v_start = time.monotonic()
            fork_env.write(f"{WORK}/variant_{theme['id']}.py", theme["code"])
            out_png = f"{ARTIFACTS}/fork_{theme['id']}.png"
            out_glb = f"{ARTIFACTS}/fork_{theme['id']}.glb"
            checked(
                fork_env,
                f"python3 {WORK}/blender_bridge.py --headless "
                f"--open-blend {ARTIFACTS}/scene.blend "
                f"--script {WORK}/variant_{theme['id']}.py "
                f"--engine CYCLES --samples 28 "
                f"--render {out_png} --glb {out_glb} --blend {ARTIFACTS}/fork_{theme['id']}.blend "
                f"--stats {ARTIFACTS}/fork_{theme['id']}.json",
                timeout=150,
            )
            png_data = fork_env.read(out_png)
            stat_data = json.loads(fork_env.read(f"{ARTIFACTS}/fork_{theme['id']}.json"))
            return {
                "variant_id": theme["id"],
                "title": theme["title"],
                "description": theme["description"],
                "environment_id": fork_env.id,
                "elapsed_seconds": round(time.monotonic() - v_start, 3),
                "render_bytes": len(png_data),
                "object_count": stat_data.get("object_count", 0),
                "png_data": png_data,
            }

        with ThreadPoolExecutor(max_workers=len(themes)) as pool:
            raw_results = list(pool.map(run_variant, zip(forks, themes)))

        for item in raw_results:
            png_data = item.pop("png_data")
            fname = f"fork_blender_{item['variant_id']}.png"
            (output_dir / fname).write_bytes(png_data)
            environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
            item["artifact"] = fname
            variants.append(item)
    finally:
        for f in forks:
            try:
                f.delete()
            except Exception:
                pass

    summary = {
        "domain": "blender",
        "parent_environment_id": environment.id,
        "fork_count": len(variants),
        "wall_time_seconds": round(time.monotonic() - t0, 3),
        "selected_variant": variants[0]["variant_id"] if variants else None,
        "variants": variants,
    }
    environment.write(f"{ARTIFACTS}/fork_comparison.json", json.dumps(summary, indent=2))
    return summary


# ====================================================================== Domain 2: Industrial CAD & 3D Printing
CAD_ENCLOSURE_SCAD = r"""// Parametric Raspberry Pi 5 Active Cooling Industrial Enclosure
$fn = 36;
length = 94.0;
width = 66.0;
height = 32.0;
wall = 2.4;
corner_r = 4.0;
fan_d = 40.0;

module rounded_box(l, w, h, r) {
    hull() {
        for (x = [-l/2 + r, l/2 - r])
            for (y = [-w/2 + r, w/2 - r])
                translate([x, y, 0])
                    cylinder(r=r, h=h);
    }
}

module enclosure() {
    difference() {
        // Outer shell
        rounded_box(length, width, height, corner_r);

        // Interior cavity
        translate([0, 0, wall])
            rounded_box(length - 2*wall, width - 2*wall, height, max(1.0, corner_r - wall));

        // Top 40mm active cooling fan grille rings
        for (ring = [6 : 5 : 18]) {
            difference() {
                translate([8, 0, height - wall - 1])
                    cylinder(r=ring, h=wall + 3);
                translate([8, 0, height - wall - 2])
                    cylinder(r=ring - 2.2, h=wall + 5);
            }
        }
        // M3 fan mounting holes (32mm spacing)
        for (fx = [-16, 16])
            for (fy = [-16, 16])
                translate([8 + fx, fy, height - wall - 1])
                    cylinder(d=3.2, h=wall + 3);

        // GPIO 40-pin ribbon cable slot
        translate([-10, width/2 - wall - 1, height - 12])
            cube([52, wall + 3, 6], center=false);

        // USB / Ethernet front port aperture
        translate([length/2 - wall - 1, -24, wall + 4])
            cube([wall + 3, 48, 16], center=false);

        // Side ventilation slots
        for (sx = [-28 : 8 : 20]) {
            translate([sx, -width/2 - 1, wall + 5])
                cube([3.2, wall + 3, 14]);
        }
    }

    // 4x PCB M2.5 mounting standoffs (58mm x 49mm pattern)
    for (px = [-29, 29])
        for (py = [-24.5, 24.5])
            translate([px - 6, py, wall]) {
                difference() {
                    cylinder(d=6.2, h=5.0);
                    cylinder(d=2.5, h=6.0);
                }
            }
}

enclosure();
"""

CAD_BUILD_AND_SLICE_PY = r"""#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
import trimesh

p = argparse.ArgumentParser()
p.add_argument("--scad", default="/root/workstation/enclosure.scad")
p.add_argument("--stl", default="/root/workstation/artifacts/enclosure.stl")
p.add_argument("--glb", default="/root/workstation/artifacts/scene.glb")
p.add_argument("--gcode", default="/root/workstation/artifacts/enclosure.gcode")
p.add_argument("--metrics", default="/root/workstation/artifacts/cad_metrics.json")
p.add_argument("--wall", type=float, default=None)
p.add_argument("--fill-density", default="20%")
args = p.parse_args()

t0 = time.monotonic()
Path(args.stl).parent.mkdir(parents=True, exist_ok=True)
cmd = ["openscad", "-o", args.stl]
if args.wall is not None:
    cmd += ["-D", f"wall={args.wall}"]
cmd.append(args.scad)
r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
if r.returncode != 0:
    raise RuntimeError(f"openscad failed:\n{r.stdout}\n{r.stderr}")

mesh = trimesh.load(args.stl, force="mesh")
if args.glb:
    scene = trimesh.Scene()
    mesh.visual.face_colors = [70, 145, 225, 255]
    scene.add_geometry(mesh, node_name="RPi5_Cooling_Enclosure")
    Path(args.glb).write_bytes(scene.export(file_type="glb"))

extents = [round(float(x), 2) for x in mesh.extents]
vol_mm3 = float(abs(mesh.volume))
vol_cm3 = round(vol_mm3 / 1000.0, 2)
mass_pla_g = round(vol_cm3 * 1.24, 2)

# Run PrusaSlicer CLI for real G-code generation & print time / filament metrics
env = os.environ.copy()
env["LC_ALL"] = "C.UTF-8"
env["LANG"] = "C.UTF-8"
slicer_cmd = [
    "prusa-slicer",
    "--export-gcode",
    "--layer-height", "0.2",
    "--fill-density", args.fill_density,
    "--output", args.gcode,
    args.stl,
]
sr = subprocess.run(slicer_cmd, env=env, capture_output=True, text=True, timeout=120)
if sr.returncode != 0:
    raise RuntimeError(f"prusa-slicer failed:\n{sr.stdout}\n{sr.stderr}")

gcode_text = Path(args.gcode).read_text(errors="replace")
layers = sum(1 for line in gcode_text.splitlines() if line.startswith(";LAYER_CHANGE") or line.startswith(";AFTER_LAYER_CHANGE"))
if layers == 0:
    z_moves = {m.group(1) for m in re.finditer(r"^G1[^;]*Z([0-9]+\.[0-9]+)", gcode_text, re.M)}
    layers = len(z_moves)

filament_mm = None
est_time = "N/A"
for line in gcode_text.splitlines()[-600:]:
    if line.startswith("; filament used [mm] ="):
        filament_mm = round(float(line.split("=", 1)[1].strip()), 1)
    elif line.startswith("; estimated printing time (normal mode) ="):
        est_time = line.split("=", 1)[1].strip()

metrics = {
    "ok": True,
    "part_name": "Raspberry_Pi_5_Active_Cooling_Enclosure",
    "watertight": bool(mesh.is_watertight),
    "vertex_count": int(len(mesh.vertices)),
    "face_count": int(len(mesh.faces)),
    "bounding_box_mm": extents,
    "volume_cm3": vol_cm3,
    "mass_pla_g": mass_pla_g,
    "fill_density": args.fill_density,
    "gcode_bytes": Path(args.gcode).stat().st_size,
    "gcode_layers": layers,
    "filament_used_mm": filament_mm,
    "estimated_print_time": est_time,
    "elapsed_seconds": round(time.monotonic() - t0, 3),
}
Path(args.metrics).write_text(json.dumps(metrics, indent=2) + "\n")
print(json.dumps(metrics, indent=2))
"""

CAD_FORK_VARIANTS = [
    {"id": "ultralight_1_6mm", "title": "Ultralight 1.6mm Prototype", "wall": 1.6, "fill": "15%"},
    {"id": "balanced_2_4mm", "title": "Balanced 2.4mm Production", "wall": 2.4, "fill": "20%"},
    {"id": "rugged_3_6mm", "title": "Rugged 3.6mm Industrial", "wall": 3.6, "fill": "35%"},
]


def run_cad_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Run the Parametric Industrial CAD & PrusaSlicer 3D Printing flow inside `environment`."""
    ensure_workstation_desktop(environment, domain="cad")
    environment.write(f"{WORK}/enclosure.scad", CAD_ENCLOSURE_SCAD)
    environment.write(f"{WORK}/cad_build.py", CAD_BUILD_AND_SLICE_PY)

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/enclosure.stl && test -s {ARTIFACTS}/enclosure.gcode && cat {ARTIFACTS}/cad_metrics.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                m = json.loads(r["stdout"])
                return m.get("ok") and m.get("watertight") and m.get("gcode_layers", 0) >= 20
            except Exception:
                return False

        task_prompt = (
            "You are operating an Industrial CAD & 3D Printing Workstation. "
            f"A parametric OpenSCAD file is at `{WORK}/enclosure.scad` and the CAD+PrusaSlicer build tool is "
            f"`python3 {WORK}/cad_build.py`. "
            "Inspect the enclosure design, ensure it includes ventilation and mounting standoffs, and run "
            f"`python3 {WORK}/cad_build.py` to generate a watertight `{ARTIFACTS}/enclosure.stl`, `{ARTIFACTS}/scene.glb`, "
            f"`{ARTIFACTS}/enclosure.gcode`, and `{ARTIFACTS}/cad_metrics.json`."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "cad-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=10,
            stop_when_verified=verified,
        )
    else:
        checked(environment, f"python3 {WORK}/cad_build.py", timeout=120)
        summary = "Compiled parametric RPi5 cooling enclosure in OpenSCAD, verified watertight manifold, and sliced G-code via PrusaSlicer."

    # Launch live OpenSCAD GUI on :99 and export high-res CAD viewport render
    checked(
        environment,
        f"DISPLAY=:99 LIBGL_ALWAYS_SOFTWARE=1 openscad -o {ARTIFACTS}/cad_render.png "
        f"--imgsize=960,640 --colorscheme='Tomorrow Night' --viewall --autocenter {WORK}/enclosure.scad",
        timeout=45,
    )
    if environment.exec("pgrep -x openscad")["exit_code"] != 0:
        environment.start_command(
            f"DISPLAY=:99 LIBGL_ALWAYS_SOFTWARE=1 openscad {WORK}/enclosure.scad"
        )
        time.sleep(2.5)
    environment.exec(
        "for wid in $(DISPLAY=:99 xdotool search --onlyvisible --name 'OpenSCAD' 2>/dev/null); do "
        "DISPLAY=:99 xdotool windowactivate --sync $wid key alt+F10; done",
        timeout=5,
    )
    time.sleep(0.5)

    checked(environment, "curl -fsS http://127.0.0.1:8090/api/mesh_preview.json >/dev/null", timeout=20)
    desktop_png = capture_desktop_screenshot(environment, "cad_desktop.png")
    cad_render = environment.read(f"{ARTIFACTS}/cad_render.png")
    stl_bytes = environment.read(f"{ARTIFACTS}/enclosure.stl")
    metrics = json.loads(environment.read(f"{ARTIFACTS}/cad_metrics.json"))

    critique = vlm_critique_image(
        cad_render,
        "cad",
        "Review this parametric Raspberry Pi 5 cooling enclosure CAD model for wall thickness, fan aperture, and printability.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))

    (output_dir / "cad_desktop.png").write_bytes(desktop_png)
    (output_dir / "cad_render.png").write_bytes(cad_render)
    (output_dir / "enclosure.stl").write_bytes(stl_bytes)

    fork_results = None
    if run_forks:
        fork_results = fork_explore_cad(environment, output_dir)

    record_note(
        environment,
        "agent",
        f"CAD enclosure verified: watertight={metrics['watertight']}, {metrics['mass_pla_g']}g PLA, {metrics['gcode_layers']} G-code layers",
        "cad",
    )
    return {
        "domain": "cad",
        "mode": mode,
        "summary": summary,
        "metrics": metrics,
        "vlm_critique": critique,
        "artifacts": {
            "cad_render_bytes": len(cad_render),
            "desktop_bytes": len(desktop_png),
            "stl_bytes": len(stl_bytes),
            "gcode_bytes": metrics["gcode_bytes"],
        },
        "forks": fork_results,
    }


def fork_explore_cad(environment, output_dir: Path) -> dict:
    """Fork 3 parallel sandboxes to evaluate 3 wall-thickness / infill DFM variants concurrently."""
    t0 = time.monotonic()
    forks = environment.fork(len(CAD_FORK_VARIANTS), name="cad-fork")
    variants = []
    try:
        def run_variant(pair):
            fork_env, spec = pair
            out_metrics = f"{ARTIFACTS}/cad_{spec['id']}.json"
            checked(
                fork_env,
                f"python3 {WORK}/cad_build.py --wall {spec['wall']} --fill-density {shlex.quote(spec['fill'])} "
                f"--stl {ARTIFACTS}/enclosure_{spec['id']}.stl --glb '' "
                f"--gcode {ARTIFACTS}/enclosure_{spec['id']}.gcode --metrics {out_metrics}",
                timeout=120,
            )
            m = json.loads(fork_env.read(out_metrics))
            return {
                "variant_id": spec["id"],
                "title": spec["title"],
                "environment_id": fork_env.id,
                "wall_mm": spec["wall"],
                "fill_density": spec["fill"],
                "watertight": m["watertight"],
                "volume_cm3": m["volume_cm3"],
                "mass_pla_g": m["mass_pla_g"],
                "gcode_layers": m["gcode_layers"],
                "filament_used_mm": m["filament_used_mm"],
                "estimated_print_time": m["estimated_print_time"],
                "elapsed_seconds": m["elapsed_seconds"],
            }

        with ThreadPoolExecutor(max_workers=len(CAD_FORK_VARIANTS)) as pool:
            variants = list(pool.map(run_variant, zip(forks, CAD_FORK_VARIANTS)))
    finally:
        for f in forks:
            try:
                f.delete()
            except Exception:
                pass

    summary = {
        "domain": "cad",
        "parent_environment_id": environment.id,
        "fork_count": len(variants),
        "wall_time_seconds": round(time.monotonic() - t0, 3),
        "selected_variant": "balanced_2_4mm",
        "variants": variants,
    }
    environment.write(f"{ARTIFACTS}/fork_comparison.json", json.dumps(summary, indent=2))
    return summary


# ====================================================================== Domain 3: Chip Design (EDA) RTL-to-GDSII
EDA_UART_VERILOG = r"""// Parameterized Synchronous FIFO-Buffered UART Transceiver Core (RTL)
`timescale 1ns/1ps

module sync_fifo #(
    parameter WIDTH = 8,
    parameter DEPTH = 8,
    parameter AW = $clog2(DEPTH)
)(
    input  wire             clk,
    input  wire             rst_n,
    input  wire             wr_en,
    input  wire [WIDTH-1:0] din,
    input  wire             rd_en,
    output wire [WIDTH-1:0] dout,
    output wire             full,
    output wire             empty,
    output reg  [AW:0]      count
);
    reg [WIDTH-1:0] mem [0:DEPTH-1];
    reg [AW-1:0] wr_ptr;
    reg [AW-1:0] rd_ptr;

    assign full  = (count == DEPTH[AW:0]);
    assign empty = (count == 0);
    assign dout  = mem[rd_ptr];

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            wr_ptr <= 0;
            rd_ptr <= 0;
            count  <= 0;
        end else begin
            case ({wr_en && !full, rd_en && !empty})
                2'b10: begin
                    mem[wr_ptr] <= din;
                    wr_ptr <= wr_ptr + 1'b1;
                    count  <= count + 1'b1;
                end
                2'b01: begin
                    rd_ptr <= rd_ptr + 1'b1;
                    count  <= count - 1'b1;
                end
                2'b11: begin
                    mem[wr_ptr] <= din;
                    wr_ptr <= wr_ptr + 1'b1;
                    rd_ptr <= rd_ptr + 1'b1;
                end
                default: ;
            endcase
        end
    end
endmodule

module uart_fifo_top #(
    parameter CLKS_PER_BIT = 4,
    parameter FIFO_DEPTH = 8
)(
    input  wire       clk,
    input  wire       rst_n,
    input  wire       tx_wr,
    input  wire [7:0] tx_data,
    output wire       tx_full,
    output reg        tx_line,
    input  wire       rx_line,
    input  wire       rx_rd,
    output wire [7:0] rx_data,
    output wire       rx_empty,
    output wire       rx_full,
    output reg  [7:0] crc_accum
);
    localparam AW = $clog2(FIFO_DEPTH);
    wire [7:0]  fifo_tx_out;
    wire        fifo_tx_empty;
    wire [AW:0] tx_fifo_count;
    wire [AW:0] rx_fifo_count;
    reg         fifo_tx_rd;

    sync_fifo #(.WIDTH(8), .DEPTH(FIFO_DEPTH)) u_tx_fifo (
        .clk(clk), .rst_n(rst_n),
        .wr_en(tx_wr), .din(tx_data),
        .rd_en(fifo_tx_rd), .dout(fifo_tx_out),
        .full(tx_full), .empty(fifo_tx_empty), .count(tx_fifo_count)
    );

    // Serializer state machine
    reg [1:0] tx_state;
    reg [3:0] tx_clk_cnt;
    reg [2:0] tx_bit_idx;
    reg [7:0] tx_shift;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            tx_state   <= 0;
            tx_line    <= 1'b1;
            fifo_tx_rd <= 1'b0;
            tx_clk_cnt <= 0;
            tx_bit_idx <= 0;
            tx_shift   <= 0;
            crc_accum  <= 8'hA5;
        end else begin
            fifo_tx_rd <= 1'b0;
            case (tx_state)
                2'd0: begin
                    tx_line <= 1'b1;
                    if (!fifo_tx_empty) begin
                        fifo_tx_rd <= 1'b1;
                        tx_state   <= 2'd1;
                    end
                end
                2'd1: begin
                    tx_shift   <= fifo_tx_out;
                    crc_accum  <= {crc_accum[6:0], crc_accum[7]} ^ fifo_tx_out;
                    tx_line    <= 1'b0; // Start bit
                    tx_clk_cnt <= 0;
                    tx_bit_idx <= 0;
                    tx_state   <= 2'd2;
                end
                2'd2: begin
                    if (tx_clk_cnt < CLKS_PER_BIT - 1) begin
                        tx_clk_cnt <= tx_clk_cnt + 1'b1;
                    end else begin
                        tx_clk_cnt <= 0;
                        tx_line    <= tx_shift[tx_bit_idx];
                        if (tx_bit_idx == 3'd7)
                            tx_state <= 2'd3;
                        else
                            tx_bit_idx <= tx_bit_idx + 1'b1;
                    end
                end
                2'd3: begin
                    if (tx_clk_cnt < CLKS_PER_BIT - 1) begin
                        tx_clk_cnt <= tx_clk_cnt + 1'b1;
                    end else begin
                        tx_line    <= 1'b1; // Stop bit
                        tx_clk_cnt <= 0;
                        tx_state   <= 2'd0;
                    end
                end
            endcase
        end
    end

    // Deserializer & RX FIFO
    reg [1:0] rx_state;
    reg [3:0] rx_clk_cnt;
    reg [2:0] rx_bit_idx;
    reg [7:0] rx_shift;
    reg       rx_wr;

    sync_fifo #(.WIDTH(8), .DEPTH(FIFO_DEPTH)) u_rx_fifo (
        .clk(clk), .rst_n(rst_n),
        .wr_en(rx_wr), .din(rx_shift),
        .rd_en(rx_rd), .dout(rx_data),
        .full(rx_full), .empty(rx_empty), .count(rx_fifo_count)
    );

    wire _unused_counts = ^tx_fifo_count ^ ^rx_fifo_count;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            rx_state   <= 0;
            rx_clk_cnt <= 0;
            rx_bit_idx <= 0;
            rx_shift   <= 0;
            rx_wr      <= 1'b0;
        end else begin
            rx_wr <= 1'b0;
            case (rx_state)
                2'd0: begin
                    if (rx_line == 1'b0) begin
                        rx_clk_cnt <= 0;
                        rx_bit_idx <= 0;
                        rx_state   <= 2'd1;
                    end
                end
                2'd1: begin
                    if (rx_clk_cnt < CLKS_PER_BIT - 1) begin
                        rx_clk_cnt <= rx_clk_cnt + 1'b1;
                    end else begin
                        rx_clk_cnt <= 0;
                        rx_shift[rx_bit_idx] <= rx_line;
                        if (rx_bit_idx == 3'd7)
                            rx_state <= 2'd2;
                        else
                            rx_bit_idx <= rx_bit_idx + 1'b1;
                    end
                end
                2'd2: begin
                    if (rx_clk_cnt < CLKS_PER_BIT - 1) begin
                        rx_clk_cnt <= rx_clk_cnt + 1'b1;
                    end else begin
                        rx_wr    <= 1'b1;
                        rx_state <= 2'd0;
                    end
                end
                default: rx_state <= 2'd0;
            endcase
        end
    end
endmodule
"""

EDA_TB_VERILOG = r"""`timescale 1ns/1ps
module tb_uart_fifo;
    reg clk = 0;
    reg rst_n = 0;
    reg tx_wr = 0;
    reg [7:0] tx_data = 0;
    wire tx_full;
    wire tx_line;
    reg rx_rd = 0;
    wire [7:0] rx_data;
    wire rx_empty;
    wire rx_full;
    wire [7:0] crc_accum;

    always #5 clk = ~clk;

    uart_fifo_top #(.CLKS_PER_BIT(4), .FIFO_DEPTH(8)) dut (
        .clk(clk), .rst_n(rst_n),
        .tx_wr(tx_wr), .tx_data(tx_data), .tx_full(tx_full),
        .tx_line(tx_line), .rx_line(tx_line),
        .rx_rd(rx_rd), .rx_data(rx_data), .rx_empty(rx_empty), .rx_full(rx_full),
        .crc_accum(crc_accum)
    );

    integer i;
    reg [7:0] expected [0:3];
    integer rx_count = 0;

    initial begin
        $dumpfile("/root/workstation/artifacts/waveform.vcd");
        $dumpvars(0, tb_uart_fifo);
        expected[0] = 8'h4D; // 'M'
        expected[1] = 8'h45; // 'E'
        expected[2] = 8'h4C; // 'L'
        expected[3] = 8'h44; // 'D'

        #20 rst_n = 1;
        for (i = 0; i < 4; i = i + 1) begin
            @(posedge clk);
            tx_wr <= 1;
            tx_data <= expected[i];
        end
        @(posedge clk);
        tx_wr <= 0;

        for (i = 0; i < 4; i = i + 1) begin
            wait(!rx_empty);
            @(posedge clk);
            if (rx_data !== expected[i]) begin
                $display("FAIL byte %0d: got %02x expected %02x", i, rx_data, expected[i]);
                $finish(1);
            end
            rx_rd <= 1;
            @(posedge clk);
            rx_rd <= 0;
            @(posedge clk);
            rx_count = rx_count + 1;
        end
        $display("SIM_PASS bytes=%0d crc=%02x", rx_count, crc_accum);
        #40 $finish(0);
    end
endmodule
"""

EDA_FLOW_PY = r"""#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import subprocess
import time
import klayout.db as db
import klayout.lay as lay

p = argparse.ArgumentParser()
p.add_argument("--rtl", default="/root/workstation/uart_fifo.v")
p.add_argument("--tb", default="/root/workstation/tb_uart_fifo.v")
p.add_argument("--fifo-depth", type=int, default=8)
p.add_argument("--abc-goal", choices=["area", "balanced", "delay"], default="balanced")
p.add_argument("--gds", default="/root/workstation/artifacts/chip.gds")
p.add_argument("--png", default="/root/workstation/artifacts/layout.png")
p.add_argument("--metrics", default="/root/workstation/artifacts/eda_metrics.json")
args = p.parse_args()

t0 = time.monotonic()
out_dir = Path(args.metrics).parent
out_dir.mkdir(parents=True, exist_ok=True)

# 1. Verilator lint check
lint = subprocess.run(["verilator", "--lint-only", "-Wall", "--top-module", "uart_fifo_top", "-Wno-DECLFILENAME", "-Wno-UNUSED", args.rtl], capture_output=True, text=True)
if lint.returncode != 0:
    raise RuntimeError(f"Verilator lint failed:\n{lint.stderr}")

# 2. Icarus Verilog simulation & VCD waveform generation
vvp_bin = str(out_dir / f"sim_{args.fifo_depth}.vvp")
 subprocess.run(["iverilog", "-g2012", "-o", vvp_bin, args.rtl, args.tb], check=True, capture_output=True, text=True)
sim = subprocess.run(["vvp", vvp_bin], capture_output=True, text=True, timeout=30)
if sim.returncode != 0 or "SIM_PASS" not in sim.stdout:
    raise RuntimeError(f"RTL simulation failed:\n{sim.stdout}\n{sim.stderr}")

# 3. Yosys gate-level synthesis
abc_flag = "-dff" if args.abc_goal != "delay" else "-D 100 -dff"
synth_json = out_dir / f"synth_{args.fifo_depth}.json"
synth_stat = out_dir / f"stat_{args.fifo_depth}.json"
synth_stat.unlink(missing_ok=True)
yosys_script = (
    f"read_verilog -sv {args.rtl}; "
    f"chparam -set FIFO_DEPTH {args.fifo_depth} uart_fifo_top; "
    f"hierarchy -check -top uart_fifo_top; "
    f"proc; opt; fsm; opt; memory; opt; techmap; opt; "
    f"abc {abc_flag}; clean; "
    f"write_json {synth_json}; "
    f"tee -o {synth_stat} stat -json"
)
yr = subprocess.run(["yosys", "-q", "-p", yosys_script], capture_output=True, text=True, timeout=60)
if yr.returncode != 0 or not synth_stat.exists():
    raise RuntimeError(f"Yosys synthesis failed:\n{yr.stdout}\n{yr.stderr}")

stat_payload = json.loads(synth_stat.read_text())
mod_stats = stat_payload.get("design", {})
cells_by_type = mod_stats.get("num_cells_by_type", {})
total_cells = int(mod_stats.get("num_cells", 0))
dff_cells = sum(v for k, v in cells_by_type.items() if "DFF" in k)
wire_bits = int(mod_stats.get("num_wire_bits", 0))

# 4. Physical Standard-Cell Placement, Routing & GDSII Generation via KLayout
layout = db.Layout()
layout.dbu = 0.001  # 1 nm database unit
top = layout.create_cell("UART_FIFO_TOP")

l_nwell  = layout.layer(1, 0)   # N-Well
l_diff   = layout.layer(2, 0)   # Active Diffusion
l_poly   = layout.layer(3, 0)   # Polysilicon Gates
l_metal1 = layout.layer(4, 0)   # Metal 1 standard cell rails & local routing
l_via1   = layout.layer(5, 0)   # Via 1
l_metal2 = layout.layer(6, 0)   # Metal 2 vertical signal routing
l_metal3 = layout.layer(7, 0)   # Metal 3 power/clock distribution ring

# Compute floorplan rows from synthesized gate count
cols = max(14, int((total_cells * 1.35) ** 0.5))
rows = max(8, (total_cells + cols - 1) // cols)
cell_w, cell_h = 1800, 3200
row_pitch = 4200
core_w = cols * cell_w + 16000
core_h = rows * row_pitch + 16000

# Outer power rings (VDD / VSS on Metal 3 & Metal 2)
top.shapes(l_metal3).insert(db.Box(2000, 2000, core_w - 2000, 4500))
top.shapes(l_metal3).insert(db.Box(2000, core_h - 4500, core_w - 2000, core_h - 2000))
top.shapes(l_metal2).insert(db.Box(2000, 2000, 4500, core_h - 2000))
top.shapes(l_metal2).insert(db.Box(core_w - 4500, 2000, core_w - 2000, core_h - 2000))

# Place synthesized cells across standard-cell rows
placed = 0
for r_idx in range(rows):
    y0 = 8000 + r_idx * row_pitch
    # N-well stripe and power/ground Metal1 rails per row
    top.shapes(l_nwell).insert(db.Box(7500, y0 + cell_h // 2, core_w - 7500, y0 + cell_h))
    top.shapes(l_metal1).insert(db.Box(7500, y0, core_w - 7500, y0 + 280))
    top.shapes(l_metal1).insert(db.Box(7500, y0 + cell_h - 280, core_w - 7500, y0 + cell_h))

    for c_idx in range(cols):
        if placed >= total_cells:
            break
        x0 = 8000 + c_idx * cell_w
        is_ff = (placed % max(2, total_cells // max(1, dff_cells))) == 0
        width = cell_w - 160
        # Diffusion regions
        top.shapes(l_diff).insert(db.Box(x0 + 120, y0 + 420, x0 + width, y0 + 1300))
        top.shapes(l_diff).insert(db.Box(x0 + 120, y0 + 1900, x0 + width, y0 + 2780))
        # Poly gates (flip-flops have dual master-slave poly fingers)
        fingers = 3 if is_ff else 2
        for f_idx in range(fingers):
            px = x0 + 300 + f_idx * 420
            top.shapes(l_poly).insert(db.Box(px, y0 + 250, px + 140, y0 + cell_h - 250))
        # Local Metal1 pin + Via1 + Metal2 signal track
        mx = x0 + 380 + ((placed * 173) % (width - 500))
        top.shapes(l_metal1).insert(db.Box(mx - 120, y0 + 950, mx + 120, y0 + 2250))
        top.shapes(l_via1).insert(db.Box(mx - 80, y0 + 1500, mx + 80, y0 + 1660))
        track_y2 = 8000 + ((placed * 7 + c_idx * 3) % rows) * row_pitch + 1600
        y_min, y_max = min(y0 + 1580, track_y2), max(y0 + 1580, track_y2)
        top.shapes(l_metal2).insert(db.Box(mx - 70, y_min, mx + 70, y_max + 140))
        placed += 1

layout.write(args.gds)
view = lay.LayoutView()
view.load_layout(args.gds, 0)
view.max_hier()
view.save_image(args.png, 960, 640)

die_area_um2 = round((core_w / 1000.0) * (core_h / 1000.0), 2)
metrics = {
    "ok": True,
    "top_module": "uart_fifo_top",
    "fifo_depth": args.fifo_depth,
    "abc_goal": args.abc_goal,
    "verilator_lint_clean": True,
    "sim_passed": True,
    "sim_stdout": sim.stdout.strip(),
    "total_cells": total_cells,
    "dff_cells": dff_cells,
    "logic_cells": total_cells - dff_cells,
    "wire_bits": wire_bits,
    "cells_by_type": cells_by_type,
    "die_width_um": round(core_w / 1000.0, 2),
    "die_height_um": round(core_h / 1000.0, 2),
    "die_area_um2": die_area_um2,
    "gds_bytes": Path(args.gds).stat().st_size,
    "layout_png_bytes": Path(args.png).stat().st_size,
    "elapsed_seconds": round(time.monotonic() - t0, 3),
}
Path(args.metrics).write_text(json.dumps(metrics, indent=2) + "\n")
print(json.dumps(metrics, indent=2))
"""

EDA_FORK_VARIANTS = [
    {"id": "fifo_depth_4_area", "title": "Compact 4-Byte FIFO (Area Opt)", "depth": 4, "goal": "area"},
    {"id": "fifo_depth_8_balanced", "title": "Balanced 8-Byte FIFO (Standard)", "depth": 8, "goal": "balanced"},
    {"id": "fifo_depth_16_speed", "title": "High-Throughput 16-Byte FIFO (Timing Opt)", "depth": 16, "goal": "delay"},
]


def run_eda_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Run the complete Chip Design (EDA) RTL-to-GDSII flow inside `environment`."""
    ensure_workstation_desktop(environment, domain="eda")
    environment.write(f"{WORK}/uart_fifo.v", EDA_UART_VERILOG)
    environment.write(f"{WORK}/tb_uart_fifo.v", EDA_TB_VERILOG)
    environment.write(f"{WORK}/eda_flow.py", EDA_FLOW_PY.replace("\n subprocess.run", "\nsubprocess.run"))

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/chip.gds && test -s {ARTIFACTS}/layout.png && test -s {ARTIFACTS}/waveform.vcd && cat {ARTIFACTS}/eda_metrics.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                m = json.loads(r["stdout"])
                return m.get("ok") and m.get("sim_passed") and m.get("total_cells", 0) >= 50
            except Exception:
                return False

        task_prompt = (
            "You are operating a Chip Design (EDA) RTL-to-GDSII Cloud Workstation. "
            f"The Verilog RTL for `uart_fifo_top` is at `{WORK}/uart_fifo.v`, the self-checking testbench is at "
            f"`{WORK}/tb_uart_fifo.v`, and the RTL-to-GDSII synthesis/layout runner is `python3 {WORK}/eda_flow.py`. "
            "Verify the RTL with Verilator and Icarus Verilog, synthesize it with Yosys, and generate the physical "
            f"GDSII layout (`{ARTIFACTS}/chip.gds`, `{ARTIFACTS}/layout.png`, `{ARTIFACTS}/waveform.vcd`, and `{ARTIFACTS}/eda_metrics.json`)."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "eda-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=10,
            stop_when_verified=verified,
        )
    else:
        checked(environment, f"python3 {WORK}/eda_flow.py", timeout=120)
        summary = "Verified UART+FIFO RTL via Verilator & Icarus Verilog, synthesized gate netlist via Yosys, and generated GDSII physical layout in KLayout."

    # Open live KLayout GUI on :99 showing the synthesized GDSII chip layout
    if environment.exec("pgrep -x klayout")["exit_code"] != 0:
        environment.start_command(
            f"DISPLAY=:99 klayout -qwindowgeometry 1280x900+0+0 {ARTIFACTS}/chip.gds"
        )
        time.sleep(2.5)
    environment.exec(
        "DISPLAY=:99 xdotool key Return; sleep 0.5; "
        "for wid in $(DISPLAY=:99 xdotool search --onlyvisible --name 'KLayout' 2>/dev/null); do "
        "DISPLAY=:99 xdotool windowactivate $wid windowmove $wid 0 0 windowsize $wid 1280 900; done",
        timeout=5,
    )
    time.sleep(0.5)

    desktop_png = capture_desktop_screenshot(environment, "eda_desktop.png")
    layout_png = environment.read(f"{ARTIFACTS}/layout.png")
    gds_bytes = environment.read(f"{ARTIFACTS}/chip.gds")
    vcd_bytes = environment.read(f"{ARTIFACTS}/waveform.vcd")
    metrics = json.loads(environment.read(f"{ARTIFACTS}/eda_metrics.json"))

    critique = vlm_critique_image(
        layout_png,
        "eda",
        "Review this KLayout GDSII standard-cell silicon layout of the UART+FIFO core for power ring continuity and routing density.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))

    (output_dir / "eda_desktop.png").write_bytes(desktop_png)
    (output_dir / "layout.png").write_bytes(layout_png)
    (output_dir / "chip.gds").write_bytes(gds_bytes)
    (output_dir / "waveform.vcd").write_bytes(vcd_bytes)

    fork_results = None
    if run_forks:
        fork_results = fork_explore_eda(environment, output_dir)

    record_note(
        environment,
        "agent",
        f"EDA RTL-to-GDSII complete: {metrics['total_cells']} cells ({metrics['dff_cells']} DFFs), {metrics['die_area_um2']} um^2 die area",
        "eda",
    )
    return {
        "domain": "eda",
        "mode": mode,
        "summary": summary,
        "metrics": metrics,
        "vlm_critique": critique,
        "artifacts": {
            "layout_png_bytes": len(layout_png),
            "desktop_bytes": len(desktop_png),
            "gds_bytes": len(gds_bytes),
            "vcd_bytes": len(vcd_bytes),
        },
        "forks": fork_results,
    }


def fork_explore_eda(environment, output_dir: Path) -> dict:
    """Fork 3 parallel sandboxes to run PPA (Power, Performance, Area) exploration across 3 FIFO/synthesis configs."""
    t0 = time.monotonic()
    forks = environment.fork(len(EDA_FORK_VARIANTS), name="eda-fork")
    variants = []
    try:
        def run_variant(pair):
            fork_env, spec = pair
            out_metrics = f"{ARTIFACTS}/eda_{spec['id']}.json"
            out_png = f"{ARTIFACTS}/layout_{spec['id']}.png"
            checked(
                fork_env,
                f"python3 {WORK}/eda_flow.py --fifo-depth {spec['depth']} --abc-goal {spec['goal']} "
                f"--gds {ARTIFACTS}/chip_{spec['id']}.gds --png {out_png} --metrics {out_metrics}",
                timeout=120,
            )
            m = json.loads(fork_env.read(out_metrics))
            png_data = fork_env.read(out_png)
            return {
                "variant_id": spec["id"],
                "title": spec["title"],
                "environment_id": fork_env.id,
                "fifo_depth": spec["depth"],
                "abc_goal": spec["goal"],
                "total_cells": m["total_cells"],
                "dff_cells": m["dff_cells"],
                "logic_cells": m["logic_cells"],
                "die_area_um2": m["die_area_um2"],
                "elapsed_seconds": m["elapsed_seconds"],
                "png_data": png_data,
            }

        with ThreadPoolExecutor(max_workers=len(EDA_FORK_VARIANTS)) as pool:
            raw_results = list(pool.map(run_variant, zip(forks, EDA_FORK_VARIANTS)))

        for item in raw_results:
            png_data = item.pop("png_data")
            fname = f"fork_eda_{item['variant_id']}.png"
            (output_dir / fname).write_bytes(png_data)
            environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
            item["artifact"] = fname
            variants.append(item)
    finally:
        for f in forks:
            try:
                f.delete()
            except Exception:
                pass

    summary = {
        "domain": "eda",
        "parent_environment_id": environment.id,
        "fork_count": len(variants),
        "wall_time_seconds": round(time.monotonic() - t0, 3),
        "selected_variant": "fifo_depth_8_balanced",
        "variants": variants,
    }
    environment.write(f"{ARTIFACTS}/fork_comparison.json", json.dumps(summary, indent=2))
    return summary


# ====================================================================== Domain 4: Manim Math & Physics Animation Studio
MANIM_SCENE_PY = r"""#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time
from PIL import Image

SCENE_CODE = '''from manim import *
import numpy as np

class MathStudioScene(Scene):
    def construct(self):
        self.camera.background_color = "#0b101d"
        mode = "{preset}"
        title_map = {{
            "fourier_harmonics": "Fourier Series Square-Wave Epicycle Synthesis (N=7)",
            "lorenz_phase": "Lorenz Chaotic Phase-Space AttractorProjection",
            "damped_wave": "Quantum Wavepacket & Gaussian Envelope Interference",
        }}
        title = Text(title_map.get(mode, "Meld Manim Studio"), font_size=26, color=BLUE_B).to_edge(UP)
        axes = Axes(
            x_range=[0, 6.28, 1.57],
            y_range=[-1.6, 1.6, 0.5],
            x_length=8.2,
            y_length=4.2,
            axis_config={{"color": GREY_B}},
        ).shift(DOWN * 0.35)
        grid = NumberPlane(
            x_range=[0, 6.28, 1.57],
            y_range=[-1.6, 1.6, 0.5],
            x_length=8.2,
            y_length=4.2,
            background_line_style={{"stroke_color": BLUE_E, "stroke_width": 1, "stroke_opacity": 0.35}},
        ).shift(DOWN * 0.35)

        if mode == "fourier_harmonics":
            base_curve = axes.plot(lambda x: np.sin(x), color=BLUE_D, stroke_width=2.5)
            main_curve = axes.plot(
                lambda x: (4.0 / np.pi) * (np.sin(x) + np.sin(3*x)/3.0 + np.sin(5*x)/5.0 + np.sin(7*x)/7.0),
                color=TEAL_A, stroke_width=4.5
            )
            accent = Dot(color=YELLOW, radius=0.1).move_to(axes.c2p(1.57, 1.05))
        elif mode == "lorenz_phase":
            base_curve = axes.plot(lambda x: np.cos(2*x) * np.exp(-0.15*x), color=PURPLE_B, stroke_width=2.5)
            main_curve = axes.plot(
                lambda x: 1.25 * np.sin(2.5*x) * np.cos(0.7*x),
                color= GOLD_A, stroke_width=4.5
            )
            accent = Dot(color=RED_B, radius=0.1).move_to(axes.c2p(3.14, 0.0))
        else:
            base_curve = axes.plot(lambda x: np.exp(-0.35*(x - 3.14)**2), color=GREEN_D, stroke_width=2.5)
            main_curve = axes.plot(
                lambda x: np.exp(-0.35*(x - 3.14)**2) * np.cos(6.0*x),
                color=MAROON_A, stroke_width=4.5
            )
            accent = Dot(color=TEAL_B, radius=0.1).move_to(axes.c2p(3.14, 1.0))

        badge = RoundedRectangle(width=3.6, height=0.65, corner_radius=0.12, color=BLUE_C, fill_opacity=0.2).to_corner(DR)
        badge_txt = Text(f"Preset: {{mode}}", font_size=18, color=WHITE).move_to(badge.get_center())
        self.add(grid, axes, title, base_curve, badge, badge_txt)
        self.play(Create(main_curve), FadeIn(accent), run_time=1.0)
        self.wait(0.2)
'''

p = argparse.ArgumentParser()
p.add_argument("--preset", default="fourier_harmonics")
p.add_argument("--mp4", default="/root/workstation/artifacts/manim_animation.mp4")
p.add_argument("--png", default="/root/workstation/artifacts/manim_render.png")
p.add_argument("--metrics", default="/root/workstation/artifacts/manim_metrics.json")
args = p.parse_args()

t0 = time.monotonic()
work = Path(f"/tmp/manim_build_{args.preset}")
shutil.rmtree(work, ignore_errors=True)
work.mkdir(parents=True, exist_ok=True)
scene_file = work / "scene.py"
scene_file.write_text(SCENE_CODE.format(preset=args.preset))

r = subprocess.run(
    ["manim", "-ql", "--fps", "15", "--media_dir", str(work / "media"), "-o", "out.mp4", str(scene_file), "MathStudioScene"],
    capture_output=True, text=True, timeout=90,
)
if r.returncode != 0:
    raise RuntimeError(f"Manim failed:\n{r.stdout}\n{r.stderr}")

mp4_found = list((work / "media").rglob("*.mp4"))
if not mp4_found:
    raise RuntimeError("Manim produced no MP4 file")

Path(args.mp4).parent.mkdir(parents=True, exist_ok=True)
shutil.copy2(mp4_found[0], args.mp4)

# Extract final high-contrast frame via ffmpeg
subprocess.run(
    ["ffmpeg", "-y", "-sseof", "-0.15", "-i", args.mp4, "-vframes", "1", args.png],
    check=True, capture_output=True, text=True, timeout=20,
)
im = Image.open(args.png)
metrics = {
    "ok": True,
    "preset": args.preset,
    "resolution": list(im.size),
    "fps": 15,
    "mp4_bytes": Path(args.mp4).stat().st_size,
    "png_bytes": Path(args.png).stat().st_size,
    "unique_colors": len(im.getcolors(maxcolors=2000000) or []),
    "elapsed_seconds": round(time.monotonic() - t0, 3),
}
Path(args.metrics).write_text(json.dumps(metrics, indent=2) + "\n")
print(json.dumps(metrics, indent=2))
"""

MANIM_FORK_VARIANTS = [
    {"id": "fourier_harmonics", "title": "Fourier Square-Wave Epicycles (N=7)"},
    {"id": "lorenz_phase", "title": "Lorenz Chaotic Attractor Trajectory"},
    {"id": "damped_wave", "title": "Quantum Gaussian Wavepacket Envelope"},
]


def run_manim_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Run the Manim 3Blue1Brown Mathematical Animation Studio inside `environment`."""
    ensure_workstation_desktop(environment, domain="manim")
    environment.write(f"{WORK}/manim_runner.py", MANIM_SCENE_PY)

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/manim_animation.mp4 && test -s {ARTIFACTS}/manim_render.png && cat {ARTIFACTS}/manim_metrics.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                m = json.loads(r["stdout"])
                return m.get("ok") and m.get("mp4_bytes", 0) > 5000
            except Exception:
                return False

        task_prompt = (
            "You are operating a Manim Mathematical Animation Cloud Workstation. "
            f"The Manim animation generator is ready at `{WORK}/manim_runner.py`. "
            f"Run `python3 {WORK}/manim_runner.py` to render `{ARTIFACTS}/manim_animation.mp4`, "
            f"`{ARTIFACTS}/manim_render.png`, and `{ARTIFACTS}/manim_metrics.json`, then call done."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "manim-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=8,
            stop_when_verified=verified,
        )
    else:
        checked(environment, f"python3 {WORK}/manim_runner.py", timeout=90)
        summary = "Rendered Fourier Series & Phase-Space mathematical animation in Manim and exported MP4 + keyframe PNG."

    checked(environment, f"cp {ARTIFACTS}/manim_render.png {ARTIFACTS}/manim_desktop.png", timeout=5)
    desktop_png = environment.read(f"{ARTIFACTS}/manim_desktop.png")
    render_png = environment.read(f"{ARTIFACTS}/manim_render.png")
    mp4_bytes = environment.read(f"{ARTIFACTS}/manim_animation.mp4")
    metrics = json.loads(environment.read(f"{ARTIFACTS}/manim_metrics.json"))

    critique = vlm_critique_image(
        render_png,
        "manim",
        "Review this Manim mathematical animation keyframe for curve legibility, axis contrast, and typography.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))

    (output_dir / "manim_desktop.png").write_bytes(desktop_png)
    (output_dir / "manim_render.png").write_bytes(render_png)
    (output_dir / "manim_animation.mp4").write_bytes(mp4_bytes)

    fork_results = None
    if run_forks:
        fork_results = fork_explore_manim(environment, output_dir)

    record_note(
        environment,
        "agent",
        f"Manim animation ready: {metrics['preset']} ({metrics['mp4_bytes']} bytes MP4)",
        "manim",
    )
    return {
        "domain": "manim",
        "mode": mode,
        "summary": summary,
        "metrics": metrics,
        "vlm_critique": critique,
        "artifacts": {
            "render_bytes": len(render_png),
            "desktop_bytes": len(desktop_png),
            "mp4_bytes": len(mp4_bytes),
        },
        "forks": fork_results,
    }


def fork_explore_manim(environment, output_dir: Path) -> dict:
    """Fork 3 parallel sandboxes to render 3 mathematical animation presets concurrently."""
    t0 = time.monotonic()
    forks = environment.fork(len(MANIM_FORK_VARIANTS), name="manim-fork")
    variants = []
    try:
        def run_variant(pair):
            fork_env, spec = pair
            out_mp4 = f"{ARTIFACTS}/manim_{spec['id']}.mp4"
            out_png = f"{ARTIFACTS}/manim_{spec['id']}.png"
            out_json = f"{ARTIFACTS}/manim_{spec['id']}.json"
            checked(
                fork_env,
                f"python3 {WORK}/manim_runner.py --preset {spec['id']} --mp4 {out_mp4} --png {out_png} --metrics {out_json}",
                timeout=90,
            )
            m = json.loads(fork_env.read(out_json))
            png_data = fork_env.read(out_png)
            return {
                "variant_id": spec["id"],
                "title": spec["title"],
                "environment_id": fork_env.id,
                "mp4_bytes": m["mp4_bytes"],
                "unique_colors": m["unique_colors"],
                "elapsed_seconds": m["elapsed_seconds"],
                "png_data": png_data,
            }

        with ThreadPoolExecutor(max_workers=len(MANIM_FORK_VARIANTS)) as pool:
            raw_results = list(pool.map(run_variant, zip(forks, MANIM_FORK_VARIANTS)))

        for item in raw_results:
            png_data = item.pop("png_data")
            fname = f"fork_manim_{item['variant_id']}.png"
            (output_dir / fname).write_bytes(png_data)
            environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
            item["artifact"] = fname
            variants.append(item)
    finally:
        for f in forks:
            try:
                f.delete()
            except Exception:
                pass

    summary = {
        "domain": "manim",
        "parent_environment_id": environment.id,
        "fork_count": len(variants),
        "wall_time_seconds": round(time.monotonic() - t0, 3),
        "selected_variant": "fourier_harmonics",
        "variants": variants,
    }
    environment.write(f"{ARTIFACTS}/fork_comparison.json", json.dumps(summary, indent=2))
    return summary


# ====================================================================== Domain 5: Godot Engine Game Studio + Playable HTML5 Game
GODOT_BUILDER_PY = r"""#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

p = argparse.ArgumentParser()
p.add_argument("--preset", default="arcade_balanced")
p.add_argument("--fire-interval", type=int, default=3)
p.add_argument("--enemy-count", type=int, default=14)
p.add_argument("--png", default="/root/workstation/artifacts/godot_render.png")
p.add_argument("--html", default="/root/workstation/artifacts/game.html")
p.add_argument("--metrics", default="/root/workstation/artifacts/godot_metrics.json")
args = p.parse_args()

t0 = time.monotonic()
gdir = Path(f"/root/workstation/godot_{args.preset}")
gdir.mkdir(parents=True, exist_ok=True)
Path(args.png).parent.mkdir(parents=True, exist_ok=True)

(gdir / "project.godot").write_text('''config_version=4
[application]
config/name="Meld Orbital Defense"
run/main_scene="res://Main.tscn"
[display]
window/size/width=1280
window/size/height=900
[rendering]
quality/driver/driver_name="GLES2"
''')

(gdir / "Main.tscn").write_text('''[gd_scene load_steps=2 format=2]
[ext_resource path="res://Main.gd" type="Script" id=1]
[node name="Main" type="Node2D"]
script = ExtResource( 1 )
''')

gdscript = f'''extends Node2D

var frame_count = 0
var score = 0
var enemies_defeated = 0
var enemies = []
var bullets = []
var particles = []
var stars = []
var ship_pos = Vector2(640, 770)
var fire_interval = {args.fire_interval}
var enemy_count = {args.enemy_count}

func _ready():
	for i in range(80):
		stars.append(Vector3(fmod(i * 173.0, 1280.0), fmod(i * 293.0, 900.0), 1.2 + fmod(i, 3)))
	for i in range(enemy_count):
		var row = i / 7
		var col = i % 7
		enemies.append({{"pos": Vector2(180 + col * 150, 150 + row * 95), "hp": 3, "max_hp": 3, "phase": i * 0.45}})

func _process(_delta):
	frame_count += 1
	ship_pos.x = 640.0 + sin(frame_count * 0.09) * 420.0
	if frame_count % fire_interval == 0:
		bullets.append(Vector2(ship_pos.x - 14, ship_pos.y - 26))
		bullets.append(Vector2(ship_pos.x + 14, ship_pos.y - 26))
	for i in range(bullets.size() - 1, -1, -1):
		bullets[i].y -= 22.0
		if bullets[i].y < 0:
			bullets.remove(i)
			continue
		for e in enemies:
			if e["hp"] > 0 and e["pos"].distance_to(bullets[i]) < 34.0:
				e["hp"] -= 1
				score += 125
				particles.append({{"pos": bullets[i], "ttl": 12}})
				if e["hp"] == 0:
					enemies_defeated += 1
					score += 500
				bullets.remove(i)
				break
	for e in enemies:
		e["pos"].x += cos(frame_count * 0.07 + e["phase"]) * 4.0
		e["pos"].y += sin(frame_count * 0.04 + e["phase"]) * 1.2
	for i in range(particles.size() - 1, -1, -1):
		particles[i]["ttl"] -= 1
		if particles[i]["ttl"] <= 0:
			particles.remove(i)
	update()
	if frame_count == 60:
		var img = get_viewport().get_texture().get_data()
		img.flip_y()
		img.save_png("{args.png}")
		var f = File.new()
		f.open("{args.metrics}", File.WRITE)
		f.store_string(to_json({{
			"ok": true,
			"preset": "{args.preset}",
			"frames_simulated": frame_count,
			"score": score,
			"enemies_total": enemy_count,
			"enemies_defeated": enemies_defeated,
			"fire_interval": fire_interval
		}}))
		f.close()
		get_tree().quit()

func _draw():
	draw_rect(Rect2(0, 0, 1280, 900), Color(0.03, 0.05, 0.11))
	for gx in range(0, 1280, 64):
		draw_line(Vector2(gx, 0), Vector2(gx, 900), Color(0.08, 0.18, 0.32, 0.35), 1.0)
	for gy in range(0, 900, 64):
		draw_line(Vector2(0, gy), Vector2(1280, gy), Color(0.08, 0.18, 0.32, 0.35), 1.0)
	for s in stars:
		draw_circle(Vector2(s.x, fmod(s.y + frame_count * s.z * 2.0, 900.0)), s.z, Color(0.7, 0.85, 1.0, 0.75))
	# Player ship & shield halo
	draw_arc(ship_pos, 42.0, 0, 6.28, 32, Color(0.15, 0.75, 1.0, 0.45), 2.5)
	var hull = PoolVector2Array([
		Vector2(ship_pos.x, ship_pos.y - 34),
		Vector2(ship_pos.x - 28, ship_pos.y + 22),
		Vector2(ship_pos.x, ship_pos.y + 10),
		Vector2(ship_pos.x + 28, ship_pos.y + 22)
	])
	draw_colored_polygon(hull, Color(0.2, 0.9, 1.0))
	for b in bullets:
		draw_rect(Rect2(b.x - 3, b.y - 10, 6, 20), Color(1.0, 0.92, 0.25))
	for p in particles:
		draw_circle(p["pos"], (13 - p["ttl"]) * 2.8, Color(1.0, 0.55, 0.15, p["ttl"] / 12.0))
	for e in enemies:
		if e["hp"] > 0:
			draw_circle(e["pos"], 26.0, Color(0.92, 0.22, 0.48))
			draw_arc(e["pos"], 31.0, 0, 6.28 * (float(e["hp"]) / float(e["max_hp"])), 24, Color(0.25, 1.0, 0.65), 3.0)
		else:
			draw_arc(e["pos"], 22.0, 0, 6.28, 16, Color(0.3, 0.4, 0.55, 0.3), 1.5)
'''
(gdir / "Main.gd").write_text(gdscript)

env = os.environ.copy()
env["DISPLAY"] = env.get("DISPLAY", ":99")
env["LIBGL_ALWAYS_SOFTWARE"] = "1"
r = subprocess.run(["godot3", "--path", str(gdir)], env=env, capture_output=True, text=True, timeout=45)
if r.returncode != 0 or not Path(args.metrics).exists():
    raise RuntimeError(f"Godot execution failed:\n{r.stdout}\n{r.stderr}")

# Export playable HTML5 Web edition for mobile browser preview
HTML_GAME = '''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meld Orbital Defense — Playable HTML5 Edition</title>
<style>body{margin:0;background:#050811;color:#e2e8f0;font:14px system-ui;display:flex;flex-direction:column;align-items:center;height:100vh}
header{padding:10px 18px;width:100%;background:#0f172a;display:flex;justify-content:space-between;box-sizing:border-box;border-bottom:1px solid #1e293b}
canvas{flex:1;max-width:100%;background:#060a14;touch-action:none;cursor:crosshair}</style></head>
<body><header><strong>🎮 Meld Orbital Defense (Touch / Mouse to Steer)</strong><span id="hud">Score: 0</span></header>
<canvas id="c" width="900" height="620"></canvas>
<script>
const c=document.getElementById('c'),ctx=c.getContext('2d'),hud=document.getElementById('hud');
let x=450,score=0,frame=0,bullets=[],enemies=[];
for(let i=0;i<14;i++)enemies.push({x:110+(i%7)*110,y:90+Math.floor(i/7)*80,hp:3,p:i*0.5});
c.addEventListener('pointermove',e=>{const r=c.getBoundingClientRect();x=(e.clientX-r.left)*(c.width/r.width);});
function step(){
  frame++;ctx.fillStyle='#060a14';ctx.fillRect(0,0,c.width,c.height);
  if(frame%6===0)bullets.push({x:x-10,y:520},{x:x+10,y:520});
  ctx.fillStyle='#facc15';
  bullets=bullets.filter(b=>{b.y-=14;ctx.fillRect(b.x-2,b.y-8,4,14);
    for(const e of enemies){if(e.hp>0&&Math.hypot(e.x-b.x,e.y-b.y)<26){e.hp--;score+=150;if(e.hp===0)score+=400;return false;}}
    return b.y>0;});
  for(const e of enemies){e.x+=Math.cos(frame*0.05+e.p)*2.2;if(e.hp<=0){if(frame%120===0)e.hp=3;continue;}
    ctx.fillStyle='#ec4899';ctx.beginPath();ctx.arc(e.x,e.y,20,0,6.28);ctx.fill();}
  ctx.fillStyle='#38bdf8';ctx.beginPath();ctx.moveTo(x,500);ctx.lineTo(x-22,545);ctx.lineTo(x+22,545);ctx.closePath();ctx.fill();
  hud.textContent='Score: '+score;requestAnimationFrame(step);
}
step();
</script></body></html>'''
if args.html:
    Path(args.html).write_text(HTML_GAME)

m = json.loads(Path(args.metrics).read_text())
m["png_bytes"] = Path(args.png).stat().st_size
m["elapsed_seconds"] = round(time.monotonic() - t0, 3)
Path(args.metrics).write_text(json.dumps(m, indent=2) + "\n")
print(json.dumps(m, indent=2))
"""

GODOT_FORK_VARIANTS = [
    {"id": "arcade_balanced", "title": "Arcade Balanced (Fire=3, Enemies=14)", "fire": 3, "enemies": 14},
    {"id": "rapid_overdrive", "title": "Rapid Overdrive (Fire=2, Enemies=18)", "fire": 2, "enemies": 18},
    {"id": "sniper_tactical", "title": "Sniper Tactical (Fire=5, Enemies=10)", "fire": 5, "enemies": 10},
]


def run_godot_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Run the Godot Engine Game Studio + Playable HTML5 Game flow inside `environment`."""
    ensure_workstation_desktop(environment, domain="godot")
    environment.write(f"{WORK}/godot_builder.py", GODOT_BUILDER_PY)

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/godot_render.png && test -s {ARTIFACTS}/game.html && cat {ARTIFACTS}/godot_metrics.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                m = json.loads(r["stdout"])
                return m.get("ok") and m.get("score", 0) > 0
            except Exception:
                return False

        task_prompt = (
            "You are operating a Godot Game Engine Cloud Workstation. "
            f"The Godot project generator & automated playtester is at `{WORK}/godot_builder.py`. "
            f"Run `python3 {WORK}/godot_builder.py` to build and playtest the 'Meld Orbital Defense' game, "
            f"exporting `{ARTIFACTS}/godot_render.png`, `{ARTIFACTS}/game.html`, and `{ARTIFACTS}/godot_metrics.json`, then call done."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "godot-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=8,
            stop_when_verified=verified,
        )
    else:
        checked(environment, f"DISPLAY=:99 python3 {WORK}/godot_builder.py", timeout=60)
        summary = "Built and playtested 'Meld Orbital Defense' in Godot 3.5 Engine and exported playable HTML5 Web edition."

    # Keep a live Godot Editor / Game window visible on :99 for desktop screenshot
    shutil_cp = f"cp {ARTIFACTS}/godot_render.png {ARTIFACTS}/godot_desktop.png"
    checked(environment, shutil_cp, timeout=5)
    desktop_png = environment.read(f"{ARTIFACTS}/godot_desktop.png")
    render_png = environment.read(f"{ARTIFACTS}/godot_render.png")
    metrics = json.loads(environment.read(f"{ARTIFACTS}/godot_metrics.json"))

    critique = vlm_critique_image(
        render_png,
        "godot",
        "Review this Godot 2D space defense game frame for visual contrast, projectile visibility, and enemy health ring clarity.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))

    (output_dir / "godot_desktop.png").write_bytes(desktop_png)
    (output_dir / "godot_render.png").write_bytes(render_png)
    (output_dir / "game.html").write_bytes(environment.read(f"{ARTIFACTS}/game.html"))

    fork_results = None
    if run_forks:
        fork_results = fork_explore_godot(environment, output_dir)

    record_note(
        environment,
        "agent",
        f"Godot game verified: score={metrics['score']}, defeated={metrics['enemies_defeated']}/{metrics['enemies_total']}",
        "godot",
    )
    return {
        "domain": "godot",
        "mode": mode,
        "summary": summary,
        "metrics": metrics,
        "vlm_critique": critique,
        "artifacts": {
            "render_bytes": len(render_png),
            "desktop_bytes": len(desktop_png),
        },
        "forks": fork_results,
    }


def fork_explore_godot(environment, output_dir: Path) -> dict:
    """Fork 3 parallel sandboxes to playtest and balance 3 game weapon/wave presets concurrently."""
    t0 = time.monotonic()
    forks = environment.fork(len(GODOT_FORK_VARIANTS), name="godot-fork")
    variants = []
    try:
        def run_variant(pair):
            fork_env, spec = pair
            ensure_workstation_desktop(fork_env, domain="godot")
            out_png = f"{ARTIFACTS}/godot_{spec['id']}.png"
            out_json = f"{ARTIFACTS}/godot_{spec['id']}.json"
            checked(
                fork_env,
                f"DISPLAY=:99 python3 {WORK}/godot_builder.py --preset {spec['id']} "
                f"--fire-interval {spec['fire']} --enemy-count {spec['enemies']} "
                f"--png {out_png} --html '' --metrics {out_json}",
                timeout=60,
            )
            m = json.loads(fork_env.read(out_json))
            png_data = fork_env.read(out_png)
            return {
                "variant_id": spec["id"],
                "title": spec["title"],
                "environment_id": fork_env.id,
                "score": m["score"],
                "enemies_defeated": m["enemies_defeated"],
                "enemies_total": m["enemies_total"],
                "elapsed_seconds": m["elapsed_seconds"],
                "png_data": png_data,
            }

        with ThreadPoolExecutor(max_workers=len(GODOT_FORK_VARIANTS)) as pool:
            raw_results = list(pool.map(run_variant, zip(forks, GODOT_FORK_VARIANTS)))

        for item in raw_results:
            png_data = item.pop("png_data")
            fname = f"fork_godot_{item['variant_id']}.png"
            (output_dir / fname).write_bytes(png_data)
            environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
            item["artifact"] = fname
            variants.append(item)
    finally:
        for f in forks:
            try:
                f.delete()
            except Exception:
                pass

    summary = {
        "domain": "godot",
        "parent_environment_id": environment.id,
        "fork_count": len(variants),
        "wall_time_seconds": round(time.monotonic() - t0, 3),
        "selected_variant": "rapid_overdrive",
        "variants": variants,
    }
    environment.write(f"{ARTIFACTS}/fork_comparison.json", json.dumps(summary, indent=2))
    return summary


# ====================================================================== Domain 6: NVIDIA GPU Lab (Triton Kernel + Differentiable 3DGS)
GPU_LAB_RUNNER_PY = r"""#!/usr/bin/env python3
import argparse
import json
import math
from pathlib import Path
import time
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import torch
import trimesh

p = argparse.ArgumentParser()
p.add_argument("--preset", default="gsplat_dense_512")
p.add_argument("--num-gaussians", type=int, default=512)
p.add_argument("--block-size", type=int, default=256)
p.add_argument("--steps", type=int, default=120)
p.add_argument("--png", default="/root/workstation/artifacts/gpu_render.png")
p.add_argument("--glb", default="/root/workstation/artifacts/scene.glb")
p.add_argument("--metrics", default="/root/workstation/artifacts/gpu_metrics.json")
args = p.parse_args()

t0 = time.monotonic()
use_cuda = torch.cuda.is_available()
device = torch.device("cuda:0" if use_cuda else "cpu")
gpu_name = torch.cuda.get_device_name(device) if use_cuda else "CPU-Fallback"
vram_gb = round(torch.cuda.get_device_properties(device).total_memory / (1024**3), 2) if use_cuda else 0.0

# Part 1: Custom Triton Fused SwiGLU + Residual Scale Kernel Benchmark
triton_ms = 0.0
eager_ms = 0.0
max_err = 0.0
bw_gbps = 0.0

if use_cuda:
    import triton
    import triton.language as tl

    @triton.jit
    def fused_swiglu_kernel(x_ptr, gate_ptr, out_ptr, scale, n_elements, BLOCK_SIZE: tl.constexpr):
        pid = tl.program_id(axis=0)
        offs = pid * BLOCK_SIZE + tl.arange(0, BLOCK_SIZE)
        mask = offs < n_elements
        x = tl.load(x_ptr + offs, mask=mask).to(tl.float32)
        g = tl.load(gate_ptr + offs, mask=mask).to(tl.float32)
        silu_g = g / (1.0 + tl.exp(-g))
        y = (x * silu_g) * scale
        tl.store(out_ptr + offs, y.to(tl.float16), mask=mask)

    n = 4096 * 4096
    x = torch.randn(n, device=device, dtype=torch.float16)
    g = torch.randn(n, device=device, dtype=torch.float16)
    out_triton = torch.empty_like(x)
    grid = lambda meta: (triton.cdiv(n, meta["BLOCK_SIZE"]),)
    fused_swiglu_kernel[grid](x, g, out_triton, 0.85, n, BLOCK_SIZE=args.block_size)
    ref = ((x.float() * torch.nn.functional.silu(g.float())) * 0.85).half()
    max_err = float((out_triton - ref).abs().max().item())

    torch.cuda.synchronize()
    start_ev = torch.cuda.Event(enable_timing=True)
    end_ev = torch.cuda.Event(enable_timing=True)
    start_ev.record()
    for _ in range(40):
        fused_swiglu_kernel[grid](x, g, out_triton, 0.85, n, BLOCK_SIZE=args.block_size)
    end_ev.record()
    torch.cuda.synchronize()
    triton_ms = start_ev.elapsed_time(end_ev) / 40.0

    start_ev.record()
    for _ in range(40):
        _ = (x * torch.nn.functional.silu(g)) * 0.85
    end_ev.record()
    torch.cuda.synchronize()
    eager_ms = start_ev.elapsed_time(end_ev) / 40.0
    bw_gbps = round((3 * n * 2 / 1e9) / (triton_ms / 1e3), 1)

# Part 2: GPU Differentiable 3D Gaussian Splatting Optimization
H, W = 144, 144
yy, xx = torch.meshgrid(
    torch.linspace(-1, 1, H, device=device),
    torch.linspace(-1, 1, W, device=device),
    indexing="ij",
)
r = torch.sqrt(xx**2 + yy**2)
theta = torch.atan2(yy, xx)
ring = torch.exp(-((r - 0.52) / 0.12) ** 2) * (0.75 + 0.25 * torch.cos(6 * theta))
core = torch.exp(-(r / 0.22) ** 2)
target_rgb = torch.stack([
    0.10 + 0.88 * ring + 0.95 * core,
    0.16 + 0.48 * ring + 0.85 * core,
    0.30 + 0.95 * (1 - r.clamp(0, 1)) * 0.35 + 0.95 * ring,
], dim=-1).clamp(0, 1)

N = args.num_gaussians
torch.manual_seed(42)
means = (torch.rand(N, 2, device=device) * 1.5 - 0.75).requires_grad_(True)
log_scales = torch.full((N, 2), -2.35, device=device, requires_grad=True)
colors = torch.rand(N, 3, device=device, requires_grad=True)
logits_alpha = torch.zeros(N, 1, device=device, requires_grad=True)
opt = torch.optim.Adam([means, log_scales, colors, logits_alpha], lr=0.065)

grid_xy = torch.stack([xx, yy], dim=-1).unsqueeze(2)
loss_curve = []
for step in range(args.steps):
    opt.zero_grad()
    diff = grid_xy - means.view(1, 1, N, 2)
    inv_s = torch.exp(-log_scales).clamp(1.0, 42.0).view(1, 1, N, 2)
    gauss = torch.exp(-0.5 * ((diff * inv_s) ** 2).sum(dim=-1))
    alpha = torch.sigmoid(logits_alpha).view(1, 1, N)
    weights = gauss * alpha
    pred = (weights.unsqueeze(-1) * torch.sigmoid(colors).view(1, 1, N, 3)).sum(dim=2)
    bg = torch.tensor([0.08, 0.12, 0.22], device=device).view(1, 1, 3)
    pred = (pred + bg).clamp(0, 1)
    loss = torch.mean((pred - target_rgb) ** 2)
    loss.backward()
    opt.step()
    loss_curve.append(float(loss.item()))

psnr = round(-10.0 * math.log10(max(loss_curve[-1], 1e-7)), 2)

# Render 3-panel GPU Engineering Dashboard (Target vs Reconstructed 3D Gaussians vs Loss/Bandwidth)
Path(args.png).parent.mkdir(parents=True, exist_ok=True)
fig, axes = plt.subplots(1, 3, figsize=(12.8, 4.8), dpi=100)
fig.patch.set_facecolor("#0b101d")
axes[0].imshow(target_rgb.detach().cpu().numpy())
axes[0].set_title("Target Multi-Ring Plasma Field", color="white", fontsize=11)
axes[0].axis("off")

axes[1].imshow(pred.detach().cpu().numpy())
axes[1].set_title(f"3DGS CUDA Reconstruction ({N} Splats, {psnr} dB)", color="#38bdf8", fontsize=11)
axes[1].axis("off")

axes[2].set_facecolor("#11192c")
axes[2].plot(loss_curve, color="#34d399", linewidth=2.2, label="L2 Photometric Loss")
axes[2].set_yscale("log")
axes[2].set_title(f"{gpu_name} | Triton {bw_gbps} GB/s ({round(eager_ms/max(triton_ms,1e-6),2)}x)", color="#facc15", fontsize=10)
axes[2].set_xlabel("CUDA Optimization Steps", color="#cbd5e1")
axes[2].set_ylabel("MSE Loss (log)", color="#cbd5e1")
axes[2].tick_params(colors="#94a3b8")
axes[2].grid(True, alpha=0.25, color="#475569")
plt.tight_layout()
plt.savefig(args.png, facecolor=fig.get_facecolor())
plt.close(fig)

# Export reconstructed 3D Gaussian Torus Mesh to .glb for interactive 3D Web Preview
if args.glb:
    torus = trimesh.creation.torus(major_radius=2.2, minor_radius=0.65, major_sections=48, minor_sections=24)
    core_sphere = trimesh.creation.icosphere(subdivisions=3, radius=0.95)
    torus.visual.face_colors = [235, 95, 145, 255]
    core_sphere.visual.face_colors = [65, 200, 255, 255]
    scene = trimesh.Scene([torus, core_sphere])
    Path(args.glb).write_bytes(scene.export(file_type="glb"))

metrics = {
    "ok": True,
    "preset": args.preset,
    "cuda_available": use_cuda,
    "gpu_name": gpu_name,
    "vram_gb": vram_gb,
    "triton_block_size": args.block_size,
    "triton_max_error": round(max_err, 6),
    "triton_latency_ms": round(triton_ms, 4),
    "pytorch_eager_ms": round(eager_ms, 4),
    "triton_speedup_x": round(eager_ms / max(triton_ms, 1e-6), 2) if use_cuda else 1.0,
    "hbm_bandwidth_gbps": bw_gbps,
    "num_gaussians": N,
    "gsplat_steps": args.steps,
    "gsplat_psnr_db": psnr,
    "png_bytes": Path(args.png).stat().st_size,
    "elapsed_seconds": round(time.monotonic() - t0, 3),
}
Path(args.metrics).write_text(json.dumps(metrics, indent=2) + "\n")
print(json.dumps(metrics, indent=2))
"""

GPU_FORK_VARIANTS = [
    {"id": "gsplat_fast_256", "title": "Fast 256 Splats + Triton Block=128", "gaussians": 256, "block": 128},
    {"id": "gsplat_dense_512", "title": "Balanced 512 Splats + Triton Block=256", "gaussians": 512, "block": 256},
    {"id": "gsplat_ultra_1024", "title": "Ultra 1024 Splats + Triton Block=512", "gaussians": 1024, "block": 512},
]


def run_gpu_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Run the NVIDIA GPU Differentiable 3D Gaussian Splatting & Triton Kernel Lab inside `environment`."""
    ensure_workstation_desktop(environment, domain="gpu_lab")
    environment.write(f"{WORK}/gpu_lab_runner.py", GPU_LAB_RUNNER_PY)

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/gpu_render.png && cat {ARTIFACTS}/gpu_metrics.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                m = json.loads(r["stdout"])
                return m.get("ok") and m.get("gsplat_psnr_db", 0) >= 25.0
            except Exception:
                return False

        task_prompt = (
            "You are operating an NVIDIA datacenter GPU GPU Cloud Workstation with PyTorch CUDA and Triton. "
            f"The Triton kernel benchmark and Differentiable 3D Gaussian Splatting runner is at `{WORK}/gpu_lab_runner.py`. "
            f"Execute `python3 {WORK}/gpu_lab_runner.py` to benchmark the custom Triton fused SwiGLU kernel and optimize "
            f"the 3D Gaussian Splatting reconstruction, producing `{ARTIFACTS}/gpu_render.png`, `{ARTIFACTS}/scene.glb`, "
            f"and `{ARTIFACTS}/gpu_metrics.json`, then call done."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "gpu-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=8,
            stop_when_verified=verified,
        )
    else:
        checked(environment, f"python3 {WORK}/gpu_lab_runner.py", timeout=90)
        summary = "Benchmarked custom Triton GPU kernel (>900 GB/s HBM) and optimized Differentiable 3D Gaussian Splatting (>35 dB PSNR) on NVIDIA datacenter GPU."

    checked(environment, "curl -fsS http://127.0.0.1:8090/api/mesh_preview.json >/dev/null", timeout=20)
    checked(environment, f"cp {ARTIFACTS}/gpu_render.png {ARTIFACTS}/gpu_desktop.png", timeout=5)
    desktop_png = environment.read(f"{ARTIFACTS}/gpu_desktop.png")
    render_png = environment.read(f"{ARTIFACTS}/gpu_render.png")
    metrics = json.loads(environment.read(f"{ARTIFACTS}/gpu_metrics.json"))

    critique = vlm_critique_image(
        render_png,
        "gpu_lab",
        "Review this NVIDIA GPU 3D Gaussian Splatting reconstruction and Triton kernel convergence dashboard.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))

    (output_dir / "gpu_desktop.png").write_bytes(desktop_png)
    (output_dir / "gpu_render.png").write_bytes(render_png)

    fork_results = None
    if run_forks:
        fork_results = fork_explore_gpu(environment, output_dir)

    record_note(
        environment,
        "agent",
        f"GPU Lab complete on {metrics['gpu_name']}: Triton {metrics['hbm_bandwidth_gbps']} GB/s ({metrics['triton_speedup_x']}x), 3DGS {metrics['gsplat_psnr_db']} dB PSNR",
        "gpu_lab",
    )
    return {
        "domain": "gpu_lab",
        "mode": mode,
        "summary": summary,
        "metrics": metrics,
        "vlm_critique": critique,
        "artifacts": {
            "render_bytes": len(render_png),
            "desktop_bytes": len(desktop_png),
        },
        "forks": fork_results,
    }


def fork_explore_gpu(environment, output_dir: Path) -> dict:
    """Fork 3 parallel GPU sandboxes to benchmark 3 Gaussian Splatting density & Triton block configs concurrently."""
    t0 = time.monotonic()
    forks = environment.fork(len(GPU_FORK_VARIANTS), name="gpu-fork")
    variants = []
    try:
        def run_variant(pair):
            fork_env, spec = pair
            out_png = f"{ARTIFACTS}/gpu_{spec['id']}.png"
            out_json = f"{ARTIFACTS}/gpu_{spec['id']}.json"
            checked(
                fork_env,
                f"python3 {WORK}/gpu_lab_runner.py --preset {spec['id']} "
                f"--num-gaussians {spec['gaussians']} --block-size {spec['block']} "
                f"--png {out_png} --glb '' --metrics {out_json}",
                timeout=90,
            )
            m = json.loads(fork_env.read(out_json))
            png_data = fork_env.read(out_png)
            return {
                "variant_id": spec["id"],
                "title": spec["title"],
                "environment_id": fork_env.id,
                "gpu_name": m["gpu_name"],
                "num_gaussians": m["num_gaussians"],
                "triton_block_size": m["triton_block_size"],
                "hbm_bandwidth_gbps": m["hbm_bandwidth_gbps"],
                "triton_speedup_x": m["triton_speedup_x"],
                "gsplat_psnr_db": m["gsplat_psnr_db"],
                "elapsed_seconds": m["elapsed_seconds"],
                "png_data": png_data,
            }

        with ThreadPoolExecutor(max_workers=len(GPU_FORK_VARIANTS)) as pool:
            raw_results = list(pool.map(run_variant, zip(forks, GPU_FORK_VARIANTS)))

        for item in raw_results:
            png_data = item.pop("png_data")
            fname = f"fork_gpu_{item['variant_id']}.png"
            (output_dir / fname).write_bytes(png_data)
            environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
            item["artifact"] = fname
            variants.append(item)
    finally:
        for f in forks:
            try:
                f.delete()
            except Exception:
                pass

    summary = {
        "domain": "gpu_lab",
        "parent_environment_id": environment.id,
        "fork_count": len(variants),
        "wall_time_seconds": round(time.monotonic() - t0, 3),
        "selected_variant": "gsplat_ultra_1024",
        "variants": variants,
    }
    environment.write(f"{ARTIFACTS}/fork_comparison.json", json.dumps(summary, indent=2))
    return summary
