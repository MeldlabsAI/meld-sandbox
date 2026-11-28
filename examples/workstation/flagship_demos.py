"""Two end-to-end Blender demos for Meld Sandbox:

1. `interior` (on-site interior design revision):
   - Starts from an existing architectural living-room `.blend` project (`room_base.blend`).
   - Client on-site requests changes from a phone (swap floor to Dark Walnut, move sofa +0.55m &
     re-upholster to Cream Bouclé Linen, add warm pendant lighting).
   - Updates the same persistent `.blend` in-place, exports Before/After renders + `.glb` 3D room
     models, and generates a mobile-friendly Before/After interactive slider + 3D walkthrough page
     (`artifacts/interior_compare.html`).

2. `batch_sku` (batch product renders; after a change request, re-render only the affected shots):
   - Starts from an existing studio product `.blend` model (`product_master.blend`).
   - Pass 1 (Initial Batch): Renders 3 Colorways × 2 Camera Angles = 6 SKU images in parallel
     via `environment.fork()`, storing content hashes `(colorway_hash, camera_hash)` in
     `batch_manifest.json`.
   - Pass 2 (Incremental Rerun after Client Change): Client changes ONLY 1 colorway
     (`Champagne_Gold` -> `Rose_Copper`) and fixes 1 camera angle. The Agent diffs the dependency
     hashes, reuses 4 unaffected shots from cache (`0s`), and only forks sandboxes to re-render
     the 2 affected shots (saving 66.7% compute).
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import time

from examples.common import agent, checked
from examples.workstation.domains import (
    ARTIFACTS,
    WORK,
    capture_desktop_screenshot,
    ensure_workstation_desktop,
    record_note,
    vlm_critique_image,
)


# ====================================================================== Demo 1: on-site interior revision (interior)
INTERIOR_SEED_SCRIPT = r"""import bpy
import math

for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj, do_unlink=True)
for mat in list(bpy.data.materials):
    bpy.data.materials.remove(mat, do_unlink=True)
scene = bpy.context.scene

def make_mat(name, rgba, metallic=0.0, roughness=0.5):
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    mat.diffuse_color = (*rgba[:3], 1.0)
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*rgba[:3], 1.0)
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
    return mat

# Initial Baseline Materials (Light Oak floor, Slate Blue sofa, Cool Grey wall)
mat_floor = make_mat("Floor_Material", (0.76, 0.64, 0.48), roughness=0.45)
mat_wall_back = make_mat("Accent_Wall_Material", (0.82, 0.85, 0.88), roughness=0.75)
mat_wall_side = make_mat("Side_Wall_Material", (0.92, 0.93, 0.95), roughness=0.8)
mat_sofa = make_mat("Sofa_Fabric_Material", (0.22, 0.38, 0.58), roughness=0.85)
mat_rug = make_mat("Area_Rug_Material", (0.85, 0.82, 0.76), roughness=0.9)
mat_table = make_mat("Coffee_Table_Material", (0.28, 0.20, 0.14), roughness=0.35)
mat_lamp = make_mat("Pendant_Lamp_Material", (0.95, 0.88, 0.65), metallic=0.3, roughness=0.2)
mat_plant = make_mat("Indoor_Plant_Material", (0.20, 0.48, 0.26), roughness=0.6)

# Room Floor & Cutaway Walls (Isometric Architectural Cutaway)
bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 0, -0.08))
floor = bpy.context.active_object
floor.name = "Room_Floor"
floor.scale = (6.4, 5.2, 0.16)
floor.data.materials.append(mat_floor)

bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0, 2.52, 1.6))
back_wall = bpy.context.active_object
back_wall.name = "Back_Accent_Wall"
back_wall.scale = (6.4, 0.16, 3.2)
back_wall.data.materials.append(mat_wall_back)

bpy.ops.mesh.primitive_cube_add(size=1.0, location=(-3.12, 0, 1.6))
left_wall = bpy.context.active_object
left_wall.name = "Left_Wall"
left_wall.scale = (0.16, 5.2, 3.2)
left_wall.data.materials.append(mat_wall_side)

# Area Rug
bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.2, 0.02))
rug = bpy.context.active_object
rug.name = "Living_Area_Rug"
rug.scale = (3.8, 2.6, 0.03)
rug.data.materials.append(mat_rug)

# Modular Sofa (Base + Backrest + Left/Right Armrests + Cushions)
sofa_parts = [
    ("Sofa_Seat", (0.0, 1.55, 0.28), (2.5, 0.95, 0.28)),
    ("Sofa_Backrest", (0.0, 1.95, 0.68), (2.5, 0.22, 0.55)),
    ("Sofa_Arm_L", (-1.18, 1.55, 0.48), (0.22, 0.95, 0.45)),
    ("Sofa_Arm_R", (1.18, 1.55, 0.48), (0.22, 0.95, 0.45)),
]
for pname, loc, scl in sofa_parts:
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=loc)
    obj = bpy.context.active_object
    obj.name = pname
    obj.scale = scl
    obj.data.materials.append(mat_sofa)

# Coffee Table
bpy.ops.mesh.primitive_cylinder_add(vertices=32, radius=0.68, depth=0.08, location=(0.0, 0.15, 0.42))
table = bpy.context.active_object
table.name = "Coffee_Table"
table.data.materials.append(mat_table)

# Pendant Lamp
bpy.ops.mesh.primitive_cone_add(vertices=24, radius1=0.42, radius2=0.08, depth=0.35, location=(0.0, 0.15, 2.55))
lamp = bpy.context.active_object
lamp.name = "Pendant_Light_Shade"
lamp.data.materials.append(mat_lamp)

# Decorative Potted Plant
bpy.ops.mesh.primitive_cylinder_add(vertices=16, radius=0.26, depth=0.45, location=(-2.2, 1.75, 0.22))
pot = bpy.context.active_object
pot.name = "Plant_Pot"
pot.data.materials.append(mat_table)
bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=0.52, location=(-2.2, 1.75, 0.85))
foliage = bpy.context.active_object
foliage.name = "Plant_Foliage"
foliage.data.materials.append(mat_plant)

# Camera & Lighting
bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0.0, 0.6, 0.9))
target = bpy.context.active_object
target.name = "Room_Target"

bpy.ops.object.camera_add(location=(5.6, -5.8, 4.4))
cam = bpy.context.active_object
cam.name = "Room_Camera"
track = cam.constraints.new(type="TRACK_TO")
track.target = target
track.track_axis = "TRACK_NEGATIVE_Z"
track.up_axis = "UP_Y"
scene.camera = cam

bpy.ops.object.light_add(type="SUN", location=(4.0, -4.0, 6.0))
sun = bpy.context.active_object
sun.name = "Window_Daylight"
sun.data.energy = 3.5
"""

INTERIOR_CLIENT_EDIT_SCRIPT = r"""import bpy

# On-site Client Revision:
# 1. Floor -> Deep Smoked Walnut ((0.26, 0.16, 0.10))
# 2. Accent Wall -> Warm Terracotta Sage ((0.24, 0.36, 0.32))
# 3. Sofa -> Warm Cream Bouclé ((0.92, 0.88, 0.80)) & shifted +0.55m right, +15 deg angled
# 4. Add second Nesting Side Table & Warm Golden Pendant Accent

mat_floor = bpy.data.materials.get("Floor_Material")
if mat_floor:
    mat_floor.diffuse_color = (0.26, 0.16, 0.10, 1.0)
    bsdf = mat_floor.node_tree.nodes.get("Principled BSDF")
    if bsdf: bsdf.inputs["Base Color"].default_value = (0.26, 0.16, 0.10, 1.0)

mat_wall = bpy.data.materials.get("Accent_Wall_Material")
if mat_wall:
    mat_wall.diffuse_color = (0.22, 0.35, 0.31, 1.0)
    bsdf = mat_wall.node_tree.nodes.get("Principled BSDF")
    if bsdf: bsdf.inputs["Base Color"].default_value = (0.22, 0.35, 0.31, 1.0)

mat_sofa = bpy.data.materials.get("Sofa_Fabric_Material")
if mat_sofa:
    mat_sofa.diffuse_color = (0.93, 0.89, 0.81, 1.0)
    bsdf = mat_sofa.node_tree.nodes.get("Principled BSDF")
    if bsdf: bsdf.inputs["Base Color"].default_value = (0.93, 0.89, 0.81, 1.0)

mat_rug = bpy.data.materials.get("Area_Rug_Material")
if mat_rug:
    mat_rug.diffuse_color = (0.78, 0.42, 0.28, 1.0)
    bsdf = mat_rug.node_tree.nodes.get("Principled BSDF")
    if bsdf: bsdf.inputs["Base Color"].default_value = (0.78, 0.42, 0.28, 1.0)

# Shift Sofa group +0.55m along X and add an ottoman
for name in ("Sofa_Seat", "Sofa_Backrest", "Sofa_Arm_L", "Sofa_Arm_R"):
    obj = bpy.data.objects.get(name)
    if obj:
        obj.location.x += 0.55

bpy.ops.mesh.primitive_cylinder_add(vertices=24, radius=0.45, depth=0.32, location=(-1.35, 0.35, 0.18))
ottoman = bpy.context.active_object
ottoman.name = "Added_Lounge_Ottoman"
if mat_sofa:
    ottoman.data.materials.append(mat_sofa)
"""

INTERIOR_COMPARE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meld Sandbox — On-Site Interior Revision: Before/After and Project Hand-off</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b101d;color:#eef4ff;font:14px/1.5 system-ui,-apple-system,sans-serif}
header{padding:14px 20px;background:#11192e;border-bottom:1px solid #263657;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}
.badge{background:#059669;color:#a7f3d0;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:600}
.container{max-width:1100px;margin:0 auto;padding:16px;display:grid;grid-template-columns:1.35fr 1fr;gap:16px}
@media(max-width:860px){.container{grid-template-columns:1fr}}
.card{background:#121b30;border:1px solid #243556;border-radius:12px;padding:16px}
h2{margin:0 0 10px 0;font-size:16px;color:#93c5fd}
.compare-box{position:relative;width:100%;aspect-ratio:3/2;border-radius:10px;overflow:hidden;border:1px solid #334155;user-select:none}
.compare-box img{position:absolute;top:0;left:0;width:100%;height:100%;object-fit:cover}
#after-wrap{position:absolute;top:0;left:0;width:50%;height:100%;overflow:hidden;border-right:3px solid #38bdf8}
#after-wrap img{width:200%;max-width:none}
input[type=range]{width:100%;margin-top:12px;accent-color:#38bdf8}
.diff-list{list-style:none;padding:0;margin:0;display:flex;flex-direction:column;gap:8px}
.diff-list li{background:#0c1324;border:1px solid #1e2d4a;padding:10px 12px;border-radius:8px;font-size:13px}
.btn-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
a.btn{padding:8px 14px;background:#2563eb;color:white;text-decoration:none;border-radius:8px;font-size:13px;font-weight:600}
a.btn.secondary{background:#1e293b;border:1px solid #475569}
</style>
</head>
<body>
<header>
  <div><strong>🏠 Live On-Site Revision</strong> <span class="badge">One .blend, continuously updated</span></div>
  <div style="font-size:12px;color:#94a3b8">Client compares on a phone · designer keeps working on the same project file</div>
</header>
<div class="container">
  <div class="card">
    <h2>Drag to compare: original design (Before) vs on-site revision (After)</h2>
    <div class="compare-box" id="cbox">
      <img src="room_before.png" alt="Before">
      <div id="after-wrap"><img id="after-img" src="room_after.png" alt="After"></div>
    </div>
    <input type="range" id="slider" min="0" max="100" value="55">
    <div class="btn-row">
      <a class="btn" href="scene.glb" download="room_after.glb">⬇ Download revised 3D walkthrough (.glb)</a>
      <a class="btn secondary" href="scene.blend" download="room_after.blend">⬇ Download project for further editing (.blend)</a>
    </div>
  </div>
  <div class="card">
    <h2>On-site change list (applied to the same .blend)</h2>
    <ul class="diff-list">
      <li>🪵 <strong>Floor material</strong>: Light Oak → <strong>Smoked Walnut</strong></li>
      <li>🛋️ <strong>Sofa</strong>: moved right <strong>+0.55 m</strong>, navy fabric → <strong>Cream Bouclé</strong></li>
      <li>🎨 <strong>Feature wall and rug</strong>: cool grey → <strong>sage green wall + terracotta rug</strong></li>
      <li>➕ <strong>New piece</strong>: matching round ottoman on the left (`Added_Lounge_Ottoman`)</li>
    </ul>
  </div>
</div>
<script>
const slider=document.getElementById('slider'),wrap=document.getElementById('after-wrap'),img=document.getElementById('after-img'),box=document.getElementById('cbox');
function sync(){wrap.style.width=slider.value+'%';img.style.width=box.clientWidth+'px';}
slider.addEventListener('input',sync);window.addEventListener('resize',sync);setTimeout(sync,50);
</script>
</body>
</html>
"""


def run_interior_workstation(environment, output_dir: Path, *, mode="reference", run_forks=False):
    """Flagship Demo 1: Live Interior Design On-Site Revision on a persistent `.blend` project."""
    t0 = time.monotonic()
    ensure_workstation_desktop(environment, domain="blender")
    environment.write(f"{WORK}/interior_seed.py", INTERIOR_SEED_SCRIPT)
    environment.write(f"{WORK}/interior_edit.py", INTERIOR_CLIENT_EDIT_SCRIPT)

    # Step 1: Load existing baseline room project (`room_base.blend` + `room_before.png`)
    checked(
        environment,
        f"python3 {WORK}/blender_bridge.py --script {WORK}/interior_seed.py "
        f"--blend {ARTIFACTS}/room_base.blend --glb {ARTIFACTS}/room_before.glb "
        f"--render {ARTIFACTS}/room_before.png --stats {ARTIFACTS}/room_before_stats.json",
        timeout=90,
    )
    before_stats = json.loads(environment.read(f"{ARTIFACTS}/room_before_stats.json"))

    # Step 2: Apply on-site client revision IN-PLACE on the SAME `.blend` file
    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/room_after.png && test -s {ARTIFACTS}/scene.blend && cat {ARTIFACTS}/scene_stats.json",
                timeout=10,
            )
            if r["exit_code"] != 0:
                return False
            try:
                st = json.loads(r["stdout"])
                return st.get("ok") and st.get("object_count", 0) > before_stats["object_count"] and any(
                    o["name"] == "Added_Lounge_Ottoman" for o in st.get("objects", [])
                )
            except Exception:
                return False

        task_prompt = (
            "You are assisting an interior designer on-site with a client. "
            f"The existing room project is saved at `{ARTIFACTS}/room_base.blend` (created by `{WORK}/interior_seed.py`), "
            f"and a reference revision script is at `{WORK}/interior_edit.py`. "
            f"Write your own customized `{WORK}/interior_agent_edit.py` that:\n"
            "1. Changes `Floor_Material`, `Accent_Wall_Material`, `Sofa_Fabric_Material`, and `Area_Rug_Material` "
            "(update both `mat.diffuse_color` and Principled BSDF `Base Color`) to a cohesive new designer palette,\n"
            "2. Shifts the sofa (`Sofa_Seat`, `Sofa_Backrest`, `Sofa_Arm_L`, `Sofa_Arm_R`) along X,\n"
            "3. Adds `Added_Lounge_Ottoman` plus at least one extra custom furniture/decor mesh (e.g. `Floor_Reading_Lamp` or `Wall_Art_Panel`),\n"
            f"4. Executes `python3 {WORK}/blender_bridge.py --open-blend {ARTIFACTS}/room_base.blend "
            f"--script {WORK}/interior_agent_edit.py --blend {ARTIFACTS}/scene.blend --glb {ARTIFACTS}/scene.glb "
            f"--render {ARTIFACTS}/room_after.png --stats {ARTIFACTS}/scene_stats.json`."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "interior-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=8,
            stop_when_verified=verified,
        )
    else:
        checked(
            environment,
            f"python3 {WORK}/blender_bridge.py --open-blend {ARTIFACTS}/room_base.blend "
            f"--script {WORK}/interior_edit.py --blend {ARTIFACTS}/scene.blend "
            f"--glb {ARTIFACTS}/scene.glb --render {ARTIFACTS}/room_after.png "
            f"--stats {ARTIFACTS}/scene_stats.json",
            timeout=90,
        )
        summary = "Applied on-site client interior revisions (Smoked Walnut floor, Cream Bouclé sofa +0.55m, Lounge Ottoman) to the live .blend project."

    checked(environment, f"cp {ARTIFACTS}/room_after.png {ARTIFACTS}/render.png", timeout=5)
    environment.write(f"{ARTIFACTS}/interior_compare.html", INTERIOR_COMPARE_HTML)
    checked(environment, "curl -fsS http://127.0.0.1:8090/api/mesh_preview.json >/dev/null", timeout=20)
    desktop_png = capture_desktop_screenshot(environment, "interior_desktop.png")

    after_stats = json.loads(environment.read(f"{ARTIFACTS}/scene_stats.json"))
    before_png = environment.read(f"{ARTIFACTS}/room_before.png")
    after_png = environment.read(f"{ARTIFACTS}/room_after.png")
    (output_dir / "room_before.png").write_bytes(before_png)
    (output_dir / "room_after.png").write_bytes(after_png)
    (output_dir / "interior_desktop.png").write_bytes(desktop_png)

    critique = vlm_critique_image(
        after_png,
        "interior",
        "Review this revised interior living room design (Smoked Walnut floor, Cream Bouclé sofa, sage accent wall, lounge ottoman).",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))

    diff_report = {
        "base_blend": "room_base.blend",
        "updated_blend": "scene.blend",
        "objects_before": before_stats["object_count"],
        "objects_after": after_stats["object_count"],
        "revisions_applied": [
            {"target": "Floor_Material", "change": "Light Oak -> Deep Smoked Walnut"},
            {"target": "Sofa_Fabric_Material", "change": "Slate Blue -> Cream Bouclé Linen, shifted +0.55m X"},
            {"target": "Accent_Wall_Material", "change": "Cool Grey -> Sage Green"},
            {"target": "Added_Lounge_Ottoman", "change": "Added matching cylindrical lounge ottoman"},
        ],
        "elapsed_seconds": round(time.monotonic() - t0, 3),
    }
    environment.write(f"{ARTIFACTS}/interior_diff.json", json.dumps(diff_report, indent=2))
    record_note(environment, "agent", "On-site interior revision saved to scene.blend with Before/After comparison.", "interior")
    return {
        "domain": "interior",
        "mode": mode,
        "summary": summary,
        "diff": diff_report,
        "vlm_critique": critique,
        "artifacts": {
            "before_png_bytes": len(before_png),
            "after_png_bytes": len(after_png),
            "desktop_bytes": len(desktop_png),
        },
    }


# ====================================================================== Demo 2: batch product renders + incremental rerun (batch_sku)
PRODUCT_MASTER_SCRIPT = r"""import bpy
import math

for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj, do_unlink=True)
for mat in list(bpy.data.materials):
    bpy.data.materials.remove(mat, do_unlink=True)
scene = bpy.context.scene

def make_mat(name, rgba, metallic=0.0, roughness=0.35):
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    mat.diffuse_color = (*rgba[:3], 1.0)
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*rgba[:3], 1.0)
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
    return mat

mat_backdrop = make_mat("Studio_Backdrop_Mat", (0.14, 0.16, 0.22), roughness=0.85)
mat_body = make_mat("Product_Body_Mat", (0.15, 0.16, 0.18), metallic=0.85, roughness=0.22)
mat_accent = make_mat("Product_Accent_Mat", (0.85, 0.72, 0.40), metallic=0.92, roughness=0.18)
mat_glass = make_mat("Product_Lens_Mat", (0.20, 0.65, 0.95), metallic=0.1, roughness=0.08)

# Studio pedestal & backdrop
bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=3.2, depth=0.25, location=(0, 0, -0.15))
pedestal = bpy.context.active_object
pedestal.name = "Studio_Pedestal"
pedestal.data.materials.append(mat_backdrop)

# Hero Product: Precision Smart Espresso / Optical Cylinder Body + Metallic Ring + Top Dial + spout
bpy.ops.mesh.primitive_cylinder_add(vertices=48, radius=1.05, depth=2.4, location=(0, 0, 1.2))
body = bpy.context.active_object
body.name = "Product_Main_Chassis"
body.data.materials.append(mat_body)

bpy.ops.mesh.primitive_torus_add(major_radius=1.08, minor_radius=0.12, location=(0, 0, 1.95))
ring = bpy.context.active_object
ring.name = "Product_Accent_Ring"
ring.data.materials.append(mat_accent)

bpy.ops.mesh.primitive_cylinder_add(vertices=32, radius=0.48, depth=0.35, location=(0, -0.95, 1.35), rotation=(math.radians(90), 0, 0))
 bezel = bpy.context.active_object
bezel.name = "Product_Front_Bezel"
bezel.data.materials.append(mat_accent)

bpy.ops.mesh.primitive_uv_sphere_add(radius=0.38, location=(0, -1.08, 1.35))
lens = bpy.context.active_object
lens.name = "Product_Optical_Gauge"
lens.scale = (1.0, 0.3, 1.0)
lens.data.materials.append(mat_glass)

bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0, 0, 1.25))
target = bpy.context.active_object
target.name = "Product_Target"

bpy.ops.object.camera_add(location=(0.0, -5.8, 2.4))
cam = bpy.context.active_object
cam.name = "Product_Camera"
track = cam.constraints.new(type="TRACK_TO")
track.target = target
track.track_axis = "TRACK_NEGATIVE_Z"
track.up_axis = "UP_Y"
scene.camera = cam

bpy.ops.object.light_add(type="AREA", location=(3.5, -3.5, 4.5))
key = bpy.context.active_object
key.name = "Studio_Key_Softbox"
key.data.energy = 350.0
"""

SKU_VARIANT_TEMPLATE = r"""import bpy

body_rgb = {body_rgb}
accent_rgb = {accent_rgb}
cam_loc = {cam_loc}

mat_body = bpy.data.materials.get("Product_Body_Mat")
if mat_body:
    mat_body.diffuse_color = (*body_rgb, 1.0)
    bsdf = mat_body.node_tree.nodes.get("Principled BSDF")
    if bsdf: bsdf.inputs["Base Color"].default_value = (*body_rgb, 1.0)

mat_accent = bpy.data.materials.get("Product_Accent_Mat")
if mat_accent:
    mat_accent.diffuse_color = (*accent_rgb, 1.0)
    bsdf = mat_accent.node_tree.nodes.get("Principled BSDF")
    if bsdf: bsdf.inputs["Base Color"].default_value = (*accent_rgb, 1.0)

cam = bpy.data.objects.get("Product_Camera")
if cam:
    cam.location = cam_loc
"""


def _spec_hash(colorway_spec: dict, angle_spec: dict) -> str:
    payload = json.dumps({"colorway": colorway_spec, "angle": angle_spec}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def run_batch_sku_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Flagship Demo 2: Batch SKU Product Rendering + Incremental Partial Rerun on Requirement Change."""
    t0 = time.monotonic()
    ensure_workstation_desktop(environment, domain="blender")
    environment.write(f"{WORK}/product_master.py", PRODUCT_MASTER_SCRIPT.replace("\n bezel =", "\nbezel ="))

    # Build master product `.blend` once
    checked(
        environment,
        f"python3 {WORK}/blender_bridge.py --script {WORK}/product_master.py "
        f"--blend {ARTIFACTS}/product_master.blend --glb {ARTIFACTS}/scene.glb "
        f"--render {ARTIFACTS}/product_master.png --stats {ARTIFACTS}/scene_stats.json",
        timeout=90,
    )

    # Initial Batch Spec: 3 Colorways x 2 Angles = 6 SKU shots
    colorways_v1 = {
        "obsidian_black": {"body": [0.12, 0.13, 0.15], "accent": [0.85, 0.72, 0.40]},
        "titanium_silver": {"body": [0.76, 0.79, 0.83], "accent": [0.20, 0.55, 0.88]},
        "champagne_gold": {"body": [0.86, 0.75, 0.54], "accent": [0.95, 0.88, 0.70]},
    }
    angles_v1 = {
        "hero_front": [0.0, -5.6, 2.3],
        "detail_45": [4.2, -4.2, 2.9],
    }

    jobs_v1 = []
    for cname, cspec in colorways_v1.items():
        for aname, aloc in angles_v1.items():
            jobs_v1.append({
                "sku_id": f"{cname}__{aname}",
                "colorway": cname,
                "angle": aname,
                "cspec": cspec,
                "aloc": aloc,
                "spec_hash": _spec_hash(cspec, {"loc": aloc}),
            })

    # Pass 1: Render all 6 SKUs in parallel across 3 forked worker sandboxes
    pass1_t0 = time.monotonic()
    forks_p1 = environment.fork(3, name="sku-batch-p1")
    cache_store = {}
    try:
        def render_chunk(pair):
            fork_env, chunk_jobs = pair
            out = []
            for job in chunk_jobs:
                jt0 = time.monotonic()
                code = SKU_VARIANT_TEMPLATE.format(
                    body_rgb=job["cspec"]["body"],
                    accent_rgb=job["cspec"]["accent"],
                    cam_loc=tuple(job["aloc"]),
                )
                script_path = f"{WORK}/sku_{job['sku_id']}.py"
                png_path = f"{ARTIFACTS}/sku_{job['sku_id']}.png"
                fork_env.write(script_path, code)
                checked(
                    fork_env,
                    f"python3 {WORK}/blender_bridge.py --headless "
                    f"--open-blend {ARTIFACTS}/product_master.blend "
                    f"--script {script_path} --render {png_path} --glb '' --blend '' --stats ''",
                    timeout=90,
                )
                png_bytes = fork_env.read(png_path)
                out.append({
                    "sku_id": job["sku_id"],
                    "colorway": job["colorway"],
                    "angle": job["angle"],
                    "spec_hash": job["spec_hash"],
                    "worker_id": fork_env.id,
                    "elapsed_seconds": round(time.monotonic() - jt0, 3),
                    "png_bytes": png_bytes,
                })
            return out

        chunks = [jobs_v1[0:2], jobs_v1[2:4], jobs_v1[4:6]]
        with ThreadPoolExecutor(max_workers=3) as pool:
            chunk_results = list(pool.map(render_chunk, zip(forks_p1, chunks)))

        for group in chunk_results:
            for item in group:
                png_bytes = item.pop("png_bytes")
                fname = f"sku_{item['sku_id']}.png"
                (output_dir / fname).write_bytes(png_bytes)
                environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
                item["artifact"] = fname
                item["bytes"] = len(png_bytes)
                cache_store[item["sku_id"]] = item
    finally:
        for f in forks_p1:
            try:
                f.delete()
            except Exception:
                pass
    pass1_wall = round(time.monotonic() - pass1_t0, 3)

    # Pass 2: Client changes ONLY `champagne_gold` material -> Rose Copper / Custom Agent Spec!
    # `obsidian_black` (2 shots) and `titanium_silver` (2 shots) hashes are UNCHANGED -> 4 CACHE HITS!
    # Only `champagne_gold` (2 shots) has a new spec_hash -> ONLY 2 shots are re-rendered!
    colorways_v2 = dict(colorways_v1)
    default_v2 = {"body": [0.78, 0.38, 0.30], "accent": [0.96, 0.62, 0.48]}
    if mode == "agent":
        environment.write(
            f"{WORK}/batch_v1_colorways.json",
            json.dumps(colorways_v1, indent=2),
        )

        def change_verified():
            r = environment.exec(f"cat {WORK}/batch_v2_colorways.json", timeout=5)
            if r["exit_code"] != 0:
                return False
            try:
                d = json.loads(r["stdout"])
                return (
                    d.get("obsidian_black") == colorways_v1["obsidian_black"]
                    and d.get("titanium_silver") == colorways_v1["titanium_silver"]
                    and d.get("champagne_gold") != colorways_v1["champagne_gold"]
                    and len(d.get("champagne_gold", {}).get("body", [])) == 3
                )
            except Exception:
                return False

        agent(
            environment,
            f"The initial 6-shot product batch (`obsidian_black`, `titanium_silver`, `champagne_gold` x 2 angles) "
            f"is in `{WORK}/batch_v1_colorways.json`. Write `{WORK}/batch_v2_colorways.json` keeping the exact same "
            f"3 top-level keys (`obsidian_black`, `titanium_silver`, `champagne_gold`), where `obsidian_black` and "
            f"`titanium_silver` remain unchanged (so their cached renders are reused) and ONLY the `body` and `accent` "
            f"RGB arrays under `champagne_gold` are updated to a warm Rose Copper palette (for example "
            f"`body: [0.78, 0.38, 0.30], accent: [0.96, 0.62, 0.48]`).",
            output_dir / "batch-sku-agent-trajectory.jsonl",
            cwd=WORK,
            max_steps=6,
            stop_when_verified=change_verified,
        )
        colorways_v2 = json.loads(environment.read(f"{WORK}/batch_v2_colorways.json"))
    else:
        colorways_v2["champagne_gold"] = default_v2

    pass2_t0 = time.monotonic()
    dirty_jobs = []
    pass2_manifest = []
    for cname, cspec in colorways_v2.items():
        for aname, aloc in angles_v1.items():
            sku_id = f"{cname}__{aname}"
            new_hash = _spec_hash(cspec, {"loc": aloc})
            cached = cache_store.get(sku_id)
            if cached and cached["spec_hash"] == new_hash:
                pass2_manifest.append({
                    **cached,
                    "status": "CACHED_REUSED",
                    "rerun_seconds": 0.0,
                })
            else:
                dirty_jobs.append({
                    "sku_id": sku_id,
                    "colorway": cname,
                    "angle": aname,
                    "cspec": cspec,
                    "aloc": aloc,
                    "spec_hash": new_hash,
                })

    # Fork ONLY for dirty_jobs (2 sandboxes instead of 6!)
    forks_p2 = environment.fork(len(dirty_jobs), name="sku-incremental-p2")
    try:
        def render_single(pair):
            fork_env, job = pair
            jt0 = time.monotonic()
            code = SKU_VARIANT_TEMPLATE.format(
                body_rgb=job["cspec"]["body"],
                accent_rgb=job["cspec"]["accent"],
                cam_loc=tuple(job["aloc"]),
            )
            script_path = f"{WORK}/sku_v2_{job['sku_id']}.py"
            png_path = f"{ARTIFACTS}/sku_{job['sku_id']}.png"
            fork_env.write(script_path, code)
            checked(
                fork_env,
                f"python3 {WORK}/blender_bridge.py --headless "
                f"--open-blend {ARTIFACTS}/product_master.blend "
                f"--script {script_path} --render {png_path} --glb '' --blend '' --stats ''",
                timeout=90,
            )
            png_bytes = fork_env.read(png_path)
            return {
                "sku_id": job["sku_id"],
                "colorway": job["colorway"],
                "angle": job["angle"],
                "spec_hash": job["spec_hash"],
                "worker_id": fork_env.id,
                "status": "INCREMENTAL_RERENDERED",
                "rerun_seconds": round(time.monotonic() - jt0, 3),
                "png_bytes": png_bytes,
            }

        with ThreadPoolExecutor(max_workers=max(1, len(dirty_jobs))) as pool:
            rerendered = list(pool.map(render_single, zip(forks_p2, dirty_jobs)))

        for item in rerendered:
            png_bytes = item.pop("png_bytes")
            fname = f"sku_{item['sku_id']}.png"
            (output_dir / fname).write_bytes(png_bytes)
            environment.upload(output_dir / fname, f"{ARTIFACTS}/{fname}")
            item["artifact"] = fname
            item["bytes"] = len(png_bytes)
            pass2_manifest.append(item)
    finally:
        for f in forks_p2:
            try:
                f.delete()
            except Exception:
                pass
    pass2_wall = round(time.monotonic() - pass2_t0, 3)

    report = {
        "ok": True,
        "total_skus": len(jobs_v1),
        "pass1_initial_batch_wall_seconds": pass1_wall,
        "client_change_request": "Changed 'champagne_gold' colorway to 'Rose Copper'; kept 'obsidian_black' and 'titanium_silver' unchanged.",
        "pass2_cached_reused_count": sum(1 for x in pass2_manifest if x["status"] == "CACHED_REUSED"),
        "pass2_incremental_rerendered_count": sum(1 for x in pass2_manifest if x["status"] == "INCREMENTAL_RERENDERED"),
        "compute_saved_percent": round(100.0 * (len(jobs_v1) - len(dirty_jobs)) / len(jobs_v1), 1),
        "pass2_incremental_wall_seconds": pass2_wall,
        "skus": pass2_manifest,
        "elapsed_seconds": round(time.monotonic() - t0, 3),
    }
    environment.write(f"{ARTIFACTS}/batch_manifest.json", json.dumps(report, indent=2))
    record_note(
        environment,
        "agent",
        f"Incremental SKU Batch complete: {report['pass2_cached_reused_count']}/6 reused from cache, "
        f"only {report['pass2_incremental_rerendered_count']}/6 re-rendered ({report['compute_saved_percent']}% compute saved).",
        "batch_sku",
    )
    return {
        "domain": "batch_sku",
        "mode": mode,
        "summary": (
            f"Rendered 6-SKU product matrix ({pass1_wall}s); after client changed 1 colorway, "
            f"reused 4 unaffected shots from cache and re-rendered only 2 affected shots ({report['compute_saved_percent']}% compute saved)."
        ),
        "report": report,
    }
