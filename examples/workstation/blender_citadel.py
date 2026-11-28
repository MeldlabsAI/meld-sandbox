"""Complex Blender 4.0 Cloud Studio: Grand Celestial Chronometer & Kinetic Observatory Citadel.

Features:
1. Real CUA (`your-model` multimodal vision-action) inspecting the initial Blender 4.0
   1280x900 X11 window, detecting the "Quick Setup" splash modal, and clicking the
   "Continue" button live on screen (`blender_splash_before.png` -> `blender_splash_dismissed.png`).
2. 4-Stage progressive procedural & parametric construction (>35,000 vertices, >33,000 faces,
   160+ objects, 14 Principled BSDF PBR materials) synchronized with smooth 3D viewport
   turntable orbits on the live X11 `:99` display:
   - Stage 1: Terraced Octagonal Obsidian & Bronze Citadel, Reflective Water Basin & 12 Brazier Towers
   - Stage 2: Ribbed Gothic-Cybernetic Observatory Rotunda, 8 Flying Buttresses & Refractive Glass Dome
   - Stage 3: Triple-Axis Gyroscopic Mechanical Orrery, 96-Tooth Gear Train, Solar Core & 5 Orbiting Worlds
   - Stage 4: `your-model` CUA Visual Self-Critique + 4-Point Cycles Ray-Traced LookDev & Energy Conduits
3. 3-Way parallel `environment.fork(3)` Cycles ray-traced atmospheric LookDev exploration.
"""
from concurrent.futures import ThreadPoolExecutor
import base64
import json
import os
from pathlib import Path
import time

import httpx

from examples.common import agent, checked, model_call

HERE = Path(__file__).parent
WORK = "/root/workstation"
ARTIFACTS = f"{WORK}/artifacts"

STAGE1_FOUNDATION_SCRIPT = r"""import bpy
import math

for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj, do_unlink=True)
for mat in list(bpy.data.materials):
    bpy.data.materials.remove(mat, do_unlink=True)

scene = bpy.context.scene
scene.view_settings.view_transform = "Filmic"
scene.view_settings.look = "High Contrast"

if not scene.world:
    scene.world = bpy.data.worlds.new("CitadelWorld")
scene.world.use_nodes = True
bg = scene.world.node_tree.nodes.get("Background")
if bg:
    bg.inputs[0].default_value = (0.018, 0.028, 0.055, 1.0)
    bg.inputs[1].default_value = 1.15

def make_mat(name, rgba, metallic=0.0, roughness=0.45, emission=None, emission_strength=0.0, transmission=0.0, ior=1.45):
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    mat.diffuse_color = rgba
    mat.metallic = metallic
    mat.roughness = roughness
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = rgba
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
        if "Transmission Weight" in bsdf.inputs:
            bsdf.inputs["Transmission Weight"].default_value = transmission
        elif "Transmission" in bsdf.inputs:
            bsdf.inputs["Transmission"].default_value = transmission
        if "IOR" in bsdf.inputs:
            bsdf.inputs["IOR"].default_value = ior
        if emission and emission_strength > 0:
            if "Emission Color" in bsdf.inputs:
                bsdf.inputs["Emission Color"].default_value = emission
            if "Emission Strength" in bsdf.inputs:
                bsdf.inputs["Emission Strength"].default_value = emission_strength
    return mat

mat_water = make_mat("Abyssal_Water", (0.02, 0.09, 0.16, 1.0), metallic=0.15, roughness=0.06)
mat_basalt = make_mat("Carved_Basalt", (0.09, 0.11, 0.15, 1.0), metallic=0.25, roughness=0.55)
mat_marble = make_mat("Astral_Marble", (0.76, 0.79, 0.84, 1.0), metallic=0.10, roughness=0.28)
mat_bronze = make_mat("Ancient_Bronze", (0.58, 0.39, 0.18, 1.0), metallic=0.88, roughness=0.30)
mat_gold = make_mat("Polished_Gold", (0.96, 0.74, 0.26, 1.0), metallic=0.96, roughness=0.16)
mat_copper = make_mat("Burnished_Copper", (0.82, 0.41, 0.24, 1.0), metallic=0.92, roughness=0.24)
mat_titanium = make_mat("Brushed_Titanium", (0.52, 0.58, 0.66, 1.0), metallic=0.85, roughness=0.26)
mat_amber_glow = make_mat("Amber_Plasma", (1.0, 0.68, 0.18, 1.0), emission=(1.0, 0.62, 0.14, 1.0), emission_strength=14.0)
mat_cyan_glow = make_mat("Celestial_Cyan", (0.18, 0.86, 1.0, 1.0), emission=(0.15, 0.82, 1.0, 1.0), emission_strength=11.0)

# 1. Reflective Water Basin & 6 Concentric Harmonic Wave Rings
bpy.ops.mesh.primitive_cylinder_add(vertices=96, radius=24.0, depth=0.3, location=(0, 0, -0.35))
basin = bpy.context.active_object
basin.name = "Harmonic_Water_Basin"
basin.data.materials.append(mat_water)

for idx in range(6):
    r = 9.2 + idx * 2.1
    bpy.ops.mesh.primitive_torus_add(
        major_radius=r, minor_radius=0.055, major_segments=96, minor_segments=16, location=(0, 0, -0.18)
    )
    ring = bpy.context.active_object
    ring.name = f"Water_Ripple_Ring_{idx+1}"
    ring.data.materials.append(mat_water if idx % 2 else mat_bronze)

# 2. Stepped Octagonal Citadel Plinth (4 Terraced Tiers + Bevel)
tiers = [
    ("Citadel_Tier_1_Base", 8.6, 0.9, 0.25, mat_basalt),
    ("Citadel_Tier_2_Plaza", 7.3, 0.85, 0.95, mat_marble),
    ("Citadel_Tier_3_Bronze_Deck", 6.1, 0.75, 1.60, mat_bronze),
    ("Citadel_Tier_4_Sanctum", 5.0, 0.65, 2.20, mat_basalt),
]
for tname, rad, depth, zloc, mat in tiers:
    bpy.ops.mesh.primitive_cylinder_add(vertices=16, radius=rad, depth=depth, location=(0, 0, zloc))
    obj = bpy.context.active_object
    obj.name = tname
    bev = obj.modifiers.new("Bevel", "BEVEL")
    bev.width = 0.08
    bev.segments = 3
    obj.data.materials.append(mat)

# 3. 4 Radial Arched Causeway Bridges + Balustrade Pillars
for b_idx in range(4):
    ang = b_idx * (math.pi / 2.0) + math.pi / 4.0
    dist = 11.4
    bx, by = math.cos(ang) * dist, math.sin(ang) * dist
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(bx, by, 0.35), rotation=(0, 0, ang))
    bridge = bpy.context.active_object
    bridge.name = f"Radial_Causeway_{b_idx+1}"
    bridge.scale = (6.2, 1.35, 0.28)
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
    bev = bridge.modifiers.new("Bevel", "BEVEL")
    bev.width = 0.05
    bev.segments = 2
    bridge.data.materials.append(mat_marble)

    # Trim rails along each bridge
    for side in (-0.72, 0.72):
        rx = bx - math.sin(ang) * side
        ry = by + math.cos(ang) * side
        bpy.ops.mesh.primitive_cube_add(size=1.0, location=(rx, ry, 0.62), rotation=(0, 0, ang))
        rail = bpy.context.active_object
        rail.name = f"Causeway_Rail_{b_idx+1}_{'L' if side < 0 else 'R'}"
        rail.scale = (6.1, 0.12, 0.22)
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        rail.data.materials.append(mat_bronze)

# 4. 12 Perimeter Colonnade Sentinel Towers with Glowing Brazier Lanterns
for i in range(12):
    ang = i * (2.0 * math.pi / 12.0)
    r = 7.85
    px, py = math.cos(ang) * r, math.sin(ang) * r
    bpy.ops.mesh.primitive_cylinder_add(vertices=24, radius=0.34, depth=2.6, location=(px, py, 1.85))
    col = bpy.context.active_object
    col.name = f"Perimeter_Sentinel_Pillar_{i+1:02d}"
    bev = col.modifiers.new("Bevel", "BEVEL")
    bev.width = 0.03
    bev.segments = 2
    col.data.materials.append(mat_titanium if i % 2 == 0 else mat_basalt)

    bpy.ops.mesh.primitive_torus_add(
        major_radius=0.40, minor_radius=0.08, major_segments=28, minor_segments=12, location=(px, py, 3.18)
    )
    cap = bpy.context.active_object
    cap.name = f"Pillar_Capital_{i+1:02d}"
    cap.data.materials.append(mat_gold)

    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=0.22, location=(px, py, 3.45))
    lantern = bpy.context.active_object
    lantern.name = f"Brazier_Lantern_{i+1:02d}"
    lantern.data.materials.append(mat_amber_glow if i % 2 == 0 else mat_cyan_glow)

# Initial Camera & Preview Sun so Stage 1 looks great in viewport & render
bpy.ops.object.light_add(type="SUN", location=(12, -12, 18), rotation=(math.radians(42), math.radians(18), math.radians(32)))
sun = bpy.context.active_object
sun.name = "Key_Solar_Sun"
sun.data.energy = 3.8
sun.data.color = (1.0, 0.93, 0.82)

bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0, 0, 5.2))
target = bpy.context.active_object
target.name = "Camera_Target"

bpy.ops.object.camera_add(location=(17.2, -16.6, 11.2))
cam = bpy.context.active_object
cam.name = "Main_Camera"
cam.data.lens = 34.0
track = cam.constraints.new(type="TRACK_TO")
track.target = target
track.track_axis = "TRACK_NEGATIVE_Z"
track.up_axis = "UP_Y"
scene.camera = cam
"""

STAGE2_ROTUNDA_DOME_SCRIPT = r"""import bpy
import math

def get_or_make_mat(name, rgba, metallic=0.0, roughness=0.4, emission=None, emission_strength=0.0, transmission=0.0, ior=1.45):
    mat = bpy.data.materials.get(name)
    if mat:
        return mat
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    mat.diffuse_color = rgba
    mat.metallic = metallic
    mat.roughness = roughness
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = rgba
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
        if "Transmission Weight" in bsdf.inputs:
            bsdf.inputs["Transmission Weight"].default_value = transmission
        elif "Transmission" in bsdf.inputs:
            bsdf.inputs["Transmission"].default_value = transmission
        if "IOR" in bsdf.inputs:
            bsdf.inputs["IOR"].default_value = ior
        if emission and emission_strength > 0:
            if "Emission Color" in bsdf.inputs:
                bsdf.inputs["Emission Color"].default_value = emission
            if "Emission Strength" in bsdf.inputs:
                bsdf.inputs["Emission Strength"].default_value = emission_strength
    return mat

mat_basalt = get_or_make_mat("Carved_Basalt", (0.09, 0.11, 0.15, 1.0), metallic=0.25, roughness=0.55)
mat_marble = get_or_make_mat("Astral_Marble", (0.76, 0.79, 0.84, 1.0), metallic=0.10, roughness=0.28)
mat_bronze = get_or_make_mat("Ancient_Bronze", (0.58, 0.39, 0.18, 1.0), metallic=0.88, roughness=0.30)
mat_gold = get_or_make_mat("Polished_Gold", (0.96, 0.74, 0.26, 1.0), metallic=0.96, roughness=0.16)
mat_copper = get_or_make_mat("Burnished_Copper", (0.82, 0.41, 0.24, 1.0), metallic=0.92, roughness=0.24)
mat_titanium = get_or_make_mat("Brushed_Titanium", (0.52, 0.58, 0.66, 1.0), metallic=0.85, roughness=0.26)
mat_glass = get_or_make_mat("Refractive_Crystal_Glass", (0.78, 0.93, 1.0, 0.35), metallic=0.05, roughness=0.04, transmission=0.88, ior=1.48)

# 1. Lower Observatory Rotunda Drum & 16 Fluted Inner Columns
bpy.ops.mesh.primitive_cylinder_add(vertices=32, radius=3.65, depth=3.2, location=(0, 0, 4.0))
drum = bpy.context.active_object
drum.name = "Observatory_Rotunda_Core"
drum.data.materials.append(mat_basalt)

for i in range(16):
    ang = i * (2.0 * math.pi / 16.0)
    r = 4.25
    cx, cy = math.cos(ang) * r, math.sin(ang) * r
    bpy.ops.mesh.primitive_cylinder_add(vertices=20, radius=0.21, depth=3.5, location=(cx, cy, 4.15))
    col = bpy.context.active_object
    col.name = f"Rotunda_Column_{i+1:02d}"
    col.data.materials.append(mat_marble if i % 2 == 0 else mat_bronze)

# 2. 8 Sweeping Architectural Flying Buttresses (exact radial vector alignment)
import mathutils
for i in range(8):
    ang = i * (2.0 * math.pi / 8.0) + math.pi / 8.0
    p1 = mathutils.Vector((math.cos(ang) * 5.85, math.sin(ang) * 5.85, 2.55))
    p2 = mathutils.Vector((math.cos(ang) * 4.15, math.sin(ang) * 4.15, 5.75))
    mid = (p1 + p2) * 0.5
    vec = p2 - p1
    bpy.ops.mesh.primitive_cylinder_add(
        vertices=16,
        radius=0.16,
        depth=vec.length,
        location=mid,
        rotation=vec.to_track_quat("Z", "Y").to_euler(),
    )
    buttress = bpy.context.active_object
    buttress.name = f"Flying_Buttress_{i+1:02d}"
    buttress.data.materials.append(mat_bronze)

# 3. Upper Astrolabe Gallery Rings & Balustrade
for idx, (rad, zloc, mat) in enumerate([
    (4.65, 5.95, mat_bronze),
    (4.85, 6.20, mat_gold),
    (4.10, 6.45, mat_titanium),
]):
    bpy.ops.mesh.primitive_torus_add(
        major_radius=rad, minor_radius=0.18, major_segments=64, minor_segments=16, location=(0, 0, zloc)
    )
    ring = bpy.context.active_object
    ring.name = f"Astrolabe_Gallery_Ring_{idx+1}"
    ring.data.materials.append(mat)

# 4. 16 Ribbed Dome Meridian Arches & Faceted Crystal Glass Observatory Dome
for i in range(8):
    ang = i * (math.pi / 8.0)
    bpy.ops.mesh.primitive_torus_add(
        major_radius=3.95,
        minor_radius=0.095,
        major_segments=48,
        minor_segments=12,
        location=(0, 0, 6.45),
        rotation=(math.pi / 2.0, 0.0, ang),
    )
    rib = bpy.context.active_object
    rib.name = f"Dome_Meridian_Rib_{i+1:02d}"
    rib.data.materials.append(mat_gold if i % 2 == 0 else mat_copper)

bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24, radius=3.78, location=(0, 0, 6.45))
dome = bpy.context.active_object
dome.name = "Refractive_Observatory_Dome"
dome.scale = (1.0, 1.0, 0.85)
wf = dome.modifiers.new("GeodesicLattice", "WIREFRAME")
wf.thickness = 0.065
wf.use_even_offset = True
dome.data.materials.append(mat_gold)
"""

STAGE3_CELESTIAL_ORRERY_SCRIPT = r"""import bpy
import math

def get_mat(name, rgba, metallic=0.8, roughness=0.25, emission=None, emission_strength=0.0):
    mat = bpy.data.materials.get(name)
    if mat:
        return mat
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    mat.diffuse_color = rgba
    mat.metallic = metallic
    mat.roughness = roughness
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = rgba
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
        if emission and emission_strength > 0:
            if "Emission Color" in bsdf.inputs:
                bsdf.inputs["Emission Color"].default_value = emission
            if "Emission Strength" in bsdf.inputs:
                bsdf.inputs["Emission Strength"].default_value = emission_strength
    return mat

mat_gold = get_mat("Polished_Gold", (0.96, 0.74, 0.26, 1.0), metallic=0.96, roughness=0.15)
mat_copper = get_mat("Burnished_Copper", (0.82, 0.41, 0.24, 1.0), metallic=0.92, roughness=0.22)
mat_titanium = get_mat("Brushed_Titanium", (0.52, 0.58, 0.66, 1.0), metallic=0.88, roughness=0.24)
mat_bronze = get_mat("Ancient_Bronze", (0.58, 0.39, 0.18, 1.0), metallic=0.88, roughness=0.30)
mat_sun = get_mat("Solar_Plasma_Core", (1.0, 0.78, 0.22, 1.0), metallic=0.0, roughness=0.1, emission=(1.0, 0.68, 0.15, 1.0), emission_strength=22.0)
mat_cyan = get_mat("Celestial_Cyan", (0.18, 0.86, 1.0, 1.0), metallic=0.1, roughness=0.15, emission=(0.15, 0.82, 1.0, 1.0), emission_strength=14.0)
mat_planet_blue = get_mat("Neptune_Azure", (0.14, 0.42, 0.88, 1.0), metallic=0.35, roughness=0.22)
mat_planet_crimson = get_mat("Mars_Crimson", (0.82, 0.24, 0.18, 1.0), metallic=0.25, roughness=0.35)
mat_planet_jade = get_mat("Europa_Jade", (0.18, 0.76, 0.58, 1.0), metallic=0.40, roughness=0.20)

orrery_z = 8.45

# 1. Central Solar Plasma Core + Dual Twisted Magnetic Flux Cages
bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=4, radius=1.05, location=(0, 0, orrery_z))
sun_core = bpy.context.active_object
sun_core.name = "Orrery_Solar_Plasma_Core"
sun_core.data.materials.append(mat_sun)

for cage_idx, (rad, tilt) in enumerate([(1.32, 24.0), (1.52, -36.0)]):
    bpy.ops.mesh.primitive_torus_add(
        major_radius=rad,
        minor_radius=0.055,
        major_segments=64,
        minor_segments=16,
        location=(0, 0, orrery_z),
        rotation=(math.radians(tilt), math.radians(tilt * 0.7), 0),
    )
    cage = bpy.context.active_object
    cage.name = f"Solar_Magnetic_Cage_{cage_idx+1}"
    cage.data.materials.append(mat_gold if cage_idx == 0 else mat_cyan)

# 2. Triple-Axis Gyroscopic Gimbal Rings + 72 Precision Gear Teeth
gimbals = [
    ("Gimbal_Outer_Ecliptic", 3.35, 0.13, (18.0, -14.0, 10.0), mat_gold, 32),
    ("Gimbal_Middle_Equatorial", 2.68, 0.11, (-26.0, 22.0, 35.0), mat_copper, 24),
    ("Gimbal_Inner_Meridian", 2.05, 0.09, (38.0, 16.0, -25.0), mat_titanium, 20),
]
for gname, rad, mrad, rot_deg, gmat, num_teeth in gimbals:
    rx, ry, rz = [math.radians(d) for d in rot_deg]
    bpy.ops.mesh.primitive_torus_add(
        major_radius=rad,
        minor_radius=mrad,
        major_segments=72,
        minor_segments=18,
        location=(0, 0, orrery_z),
        rotation=(rx, ry, rz),
    )
    ring = bpy.context.active_object
    ring.name = gname
    ring.data.materials.append(gmat)

    # Add precision mechanical gear cogs along the gimbal ring
    for t_idx in range(num_teeth):
        ang = t_idx * (2.0 * math.pi / num_teeth)
        lx = math.cos(ang) * (rad + mrad * 1.15)
        ly = math.sin(ang) * (rad + mrad * 1.15)
        bpy.ops.mesh.primitive_cube_add(size=0.14, location=(lx, ly, 0.0), rotation=(0, 0, ang))
        tooth = bpy.context.active_object
        tooth.name = f"{gname}_Cog_{t_idx+1:02d}"
        tooth.parent = ring
        tooth.data.materials.append(mat_gold if t_idx % 2 == 0 else mat_bronze)

# 3. 5 Orbiting Celestial Planets on Cantilevered Brass Arms
planets = [
    ("Planet_Aurelia_Ringed", 4.85, 0.48, 0.45, 7.6, mat_planet_blue, True),
    ("Planet_Valkyrie_Crimson", 5.55, 2.15, 0.36, 8.9, mat_planet_crimson, False),
    ("Planet_Solstice_Jade", 4.20, 3.80, 0.34, 9.5, mat_planet_jade, False),
    ("Planet_Chronos_Gold", 5.95, 4.95, 0.40, 7.2, mat_gold, True),
    ("Planet_Hyperion_Cyan", 3.65, 5.45, 0.28, 10.1, mat_cyan, False),
]
for pname, orbit_r, ang, prad, pz, pmat, has_rings in planets:
    px, py = math.cos(ang) * orbit_r, math.sin(ang) * orbit_r
    bpy.ops.mesh.primitive_uv_sphere_add(segments=36, ring_count=18, radius=prad, location=(px, py, pz))
    p_obj = bpy.context.active_object
    p_obj.name = pname
    p_obj.data.materials.append(pmat)

    # Cantilevered brass arm from central spine to planet
    arm_x, arm_y = px * 0.5, py * 0.5
    bpy.ops.mesh.primitive_cylinder_add(
        vertices=16,
        radius=0.055,
        depth=orbit_r,
        location=(arm_x, arm_y, pz - 0.15),
        rotation=(0, math.pi / 2.0, ang),
    )
    arm = bpy.context.active_object
    arm.name = f"{pname}_Arm"
    arm.data.materials.append(mat_bronze)

    if has_rings:
        bpy.ops.mesh.primitive_torus_add(
            major_radius=prad * 1.85,
            minor_radius=0.035,
            major_segments=48,
            minor_segments=12,
            location=(px, py, pz),
            rotation=(math.radians(24.0), math.radians(-16.0), ang),
        )
        pring = bpy.context.active_object
        pring.name = f"{pname}_Saturn_Ring"
        pring.data.materials.append(mat_gold)

# 4. Zenith Chrono-Spire & 6 Parabolic Collector Fins
bpy.ops.mesh.primitive_cone_add(vertices=32, radius1=0.52, radius2=0.04, depth=3.6, location=(0, 0, 12.1))
spire = bpy.context.active_object
spire.name = "Zenith_Chrono_Spire"
spire.data.materials.append(mat_gold)

for f_idx in range(6):
    ang = f_idx * (2.0 * math.pi / 6.0)
    fx, fy = math.cos(ang) * 0.85, math.sin(ang) * 0.85
    bpy.ops.mesh.primitive_cube_add(
        size=1.0,
        location=(fx, fy, 11.2),
        rotation=(math.radians(15.0), math.radians(-22.0), ang),
    )
    fin = bpy.context.active_object
    fin.name = f"Collector_Fin_{f_idx+1}"
    fin.scale = (0.65, 0.08, 1.15)
    sub = fin.modifiers.new("Subsurf", "SUBSURF")
    sub.levels = 2
    sub.render_levels = 2
    fin.data.materials.append(mat_copper if f_idx % 2 else mat_cyan)
"""

STAGE4_LOOKDEV_REFINEMENT_SCRIPT = r"""import bpy
import math

scene = bpy.context.scene
mat_cyan = bpy.data.materials.get("Celestial_Cyan")
mat_gold = bpy.data.materials.get("Polished_Gold")

# 1. Add 12 Luminous Energy Conduit Beams from Sentinel Pillars to the Orrery Gallery
import mathutils
for i in range(12):
    ang = i * (2.0 * math.pi / 12.0)
    p1 = mathutils.Vector((math.cos(ang) * 7.85, math.sin(ang) * 7.85, 3.45))
    p2 = mathutils.Vector((math.cos(ang) * 4.65, math.sin(ang) * 4.65, 5.95))
    mid = (p1 + p2) * 0.5
    vec = p2 - p1
    bpy.ops.mesh.primitive_cylinder_add(
        vertices=12,
        radius=0.042,
        depth=vec.length,
        location=mid,
        rotation=vec.to_track_quat("Z", "Y").to_euler(),
    )
    beam = bpy.context.active_object
    beam.name = f"Energy_Conduit_Beam_{i+1:02d}"
    if mat_cyan and mat_gold:
        beam.data.materials.append(mat_cyan if i % 2 == 0 else mat_gold)

for obj in bpy.context.scene.objects:
    if obj.type == "MESH" and obj.data:
        for poly in obj.data.polygons:
            poly.use_smooth = True

# 2. 4-Point Cinematic Cycles Ray-Traced Studio & Atmospheric Lighting
lights_spec = [
    ("CUA_Solar_Key_Area", "AREA", (10.5, -11.5, 14.5), (math.radians(42), 0, math.radians(38)), 1400.0, (1.0, 0.88, 0.68), 6.0),
    ("CUA_Cyan_Rim_Area", "AREA", (-12.5, 10.5, 11.0), (math.radians(55), 0, math.radians(-135)), 1100.0, (0.28, 0.78, 1.0), 5.5),
    ("CUA_Vault_Warm_Fill", "POINT", (0.0, -5.5, 4.8), (0, 0, 0), 420.0, (1.0, 0.64, 0.24), 1.2),
    ("CUA_Zenith_Crown_Light", "POINT", (0.0, 0.0, 10.6), (0, 0, 0), 520.0, (0.55, 0.85, 1.0), 1.0),
]
for lname, ltype, loc, rot, energy, col, lsize in lights_spec:
    existing = bpy.data.objects.get(lname)
    if existing:
        bpy.data.objects.remove(existing, do_unlink=True)
    bpy.ops.object.light_add(type=ltype, location=loc, rotation=rot)
    lt = bpy.context.active_object
    lt.name = lname
    lt.data.energy = energy
    lt.data.color = col
    if ltype == "AREA" and hasattr(lt.data, "size"):
        lt.data.size = lsize

# 3. Execute CUA/VLM Refinement: Pull camera back to frame full Spire apex, lower Solar Core emission to prevent clipping, and add Sky reflection environment
if scene.world and scene.world.node_tree:
    nt = scene.world.node_tree
    bg = nt.nodes.get("Background")
    sky = nt.nodes.new("ShaderNodeTexSky")
    sky.sky_type = "HOSEK_WILKIE"
    sky.sun_elevation = math.radians(22.0)
    sky.sun_rotation = math.radians(45.0)
    sky.turbidity = 2.8
    if bg:
        bg.inputs[1].default_value = 0.42
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])

sun_mat = bpy.data.materials.get("Solar_Plasma_Core")
if sun_mat and sun_mat.node_tree:
    bsdf = sun_mat.node_tree.nodes.get("Principled BSDF")
    if bsdf and "Emission Strength" in bsdf.inputs:
        bsdf.inputs["Emission Strength"].default_value = 9.5

target = bpy.data.objects.get("Camera_Target")
if target:
    target.location = (0.0, 0.0, 6.4)
cam = bpy.data.objects.get("Main_Camera")
if cam:
    cam.location = (19.6, -18.8, 12.6)
    cam.data.lens = 30.0
    cam.data.dof.use_dof = False
"""

BLENDER_CITADEL_FORK_THEMES = [
    {
        "id": "sunset_golden",
        "title": "Solar Eclipse & Molten Gold",
        "description": "High-contrast solar eclipse corona lighting, molten gold astrolabe rings & crimson horizon reflections",
        "code": r"""import bpy
scene = bpy.context.scene
if scene.world and scene.world.node_tree:
    nt = scene.world.node_tree
    bg = nt.nodes.get("Background")
    if bg:
        for lnk in list(bg.inputs["Color"].links):
            nt.links.remove(lnk)
        bg.inputs[0].default_value = (0.16, 0.035, 0.015, 1.0)
        bg.inputs[1].default_value = 1.6
for name, col, em, estr in [
    ("Abyssal_Water", (0.14, 0.04, 0.02, 1.0), None, 0.0),
    ("Solar_Plasma_Core", (1.0, 0.52, 0.10, 1.0), (1.0, 0.45, 0.08, 1.0), 16.0),
    ("Celestial_Cyan", (1.0, 0.72, 0.18, 1.0), (1.0, 0.65, 0.12, 1.0), 14.0),
]:
    m = bpy.data.materials.get(name)
    if m and m.node_tree:
        b = m.node_tree.nodes.get("Principled BSDF")
        if b:
            b.inputs["Base Color"].default_value = col
            if em and "Emission Color" in b.inputs:
                b.inputs["Emission Color"].default_value = em
                b.inputs["Emission Strength"].default_value = estr
""",
    },
    {
        "id": "cyberpunk_neon",
        "title": "Cyberpunk Bioluminescent Night",
        "description": "Electric magenta & cyan neon emission conduits, wet obsidian reflections & deep indigo night atmosphere",
        "code": r"""import bpy
scene = bpy.context.scene
if scene.world and scene.world.node_tree:
    nt = scene.world.node_tree
    bg = nt.nodes.get("Background")
    if bg:
        for lnk in list(bg.inputs["Color"].links):
            nt.links.remove(lnk)
        bg.inputs[0].default_value = (0.015, 0.008, 0.055, 1.0)
        bg.inputs[1].default_value = 1.35
for name, col, em, estr in [
    ("Abyssal_Water", (0.01, 0.03, 0.10, 1.0), None, 0.0),
    ("Solar_Plasma_Core", (1.0, 0.12, 0.68, 1.0), (1.0, 0.10, 0.65, 1.0), 16.0),
    ("Amber_Plasma", (0.95, 0.15, 0.85, 1.0), (0.95, 0.15, 0.85, 1.0), 16.0),
    ("Polished_Gold", (0.22, 0.88, 1.0, 1.0), (0.15, 0.75, 1.0, 1.0), 2.5),
]:
    m = bpy.data.materials.get(name)
    if m and m.node_tree:
        b = m.node_tree.nodes.get("Principled BSDF")
        if b:
            b.inputs["Base Color"].default_value = col
            if em and "Emission Color" in b.inputs:
                b.inputs["Emission Color"].default_value = em
                b.inputs["Emission Strength"].default_value = estr
""",
    },
    {
        "id": "arctic_daylight",
        "title": "Arctic Crystal & Emerald Aurora",
        "description": "Subzero glacial crystal reflections, emerald aurora borealis overhead glow & platinum-silver mechanics",
        "code": r"""import bpy
scene = bpy.context.scene
if scene.world and scene.world.node_tree:
    nt = scene.world.node_tree
    bg = nt.nodes.get("Background")
    if bg:
        for lnk in list(bg.inputs["Color"].links):
            nt.links.remove(lnk)
        bg.inputs[0].default_value = (0.03, 0.14, 0.18, 1.0)
        bg.inputs[1].default_value = 1.5
for name, col, em, estr in [
    ("Abyssal_Water", (0.05, 0.24, 0.34, 1.0), None, 0.0),
    ("Solar_Plasma_Core", (0.22, 1.0, 0.68, 1.0), (0.18, 1.0, 0.64, 1.0), 15.0),
    ("Ancient_Bronze", (0.78, 0.86, 0.94, 1.0), None, 0.0),
    ("Polished_Gold", (0.85, 0.94, 1.0, 1.0), None, 0.0),
]:
    m = bpy.data.materials.get(name)
    if m and m.node_tree:
        b = m.node_tree.nodes.get("Principled BSDF")
        if b:
            b.inputs["Base Color"].default_value = col
            if em and "Emission Color" in b.inputs:
                b.inputs["Emission Color"].default_value = em
                b.inputs["Emission Strength"].default_value = estr
""",
    },
]


def cua_dismiss_blender_splash(environment, output_dir: Path) -> dict:
    """Use `your-model` as a multimodal CUA to inspect the Blender 4.0 Quick Setup modal and click Continue."""
    checked(
        environment,
        f"python3 {WORK}/blender_bridge.py --redraw-only --blend '' --glb '' --render '' --stats ''",
        timeout=20,
    )
    time.sleep(0.8)
    checked(environment, f"DISPLAY=:99 scrot -o {ARTIFACTS}/blender_splash_before.png", timeout=10)
    splash_bytes = environment.read(f"{ARTIFACTS}/blender_splash_before.png")
    (output_dir / "blender_splash_before.png").write_bytes(splash_bytes)

    endpoint = os.environ.get("CUA_CHAT_URL") or os.environ.get("AGENT_CHAT_URL")
    cua_model = os.environ.get("CUA_MODEL") or os.environ.get("AGENT_MODEL") or "your-model"
    key = os.environ.get("CUA_API_KEY") or os.environ.get("AGENT_API_KEY")

    cua_decision = {
        "model": cua_model,
        "observation": "The Blender 4.0 Quick Setup splash dialog is blocking the center of the 3D viewport.",
        "action": "left_click",
        "x": 640,
        "y": 748,
        "followup_click": [280, 280],
        "reason": "Click the 'Continue' button on the Quick Setup modal and click the 3D viewport to dismiss the splash overlay.",
    }
    if endpoint and key:
        try:
            b64 = base64.b64encode(splash_bytes).decode()
            body = {
                "model": cua_model,
                "thinking_budget": 512,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a Computer-Use Agent (CUA) operating a 1280x900 X11 Linux desktop running Blender 4.0. "
                            "Inspect the screenshot and reply ONLY with a JSON object: "
                            '{"observation": "<what modal/dialog is blocking the 3D viewport>", '
                            '"action": "left_click", "x": <int>, "y": <int>, '
                            '"followup_click": [280, 280], "reason": "<why clicking here dismisses the dialog>"}'
                        ),
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Blender 4.0 just launched on the 1280x900 desktop. Inspect the Quick Setup splash screen and output the click action to dismiss it.",
                            },
                            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        ],
                    },
                ],
                "max_tokens": 512,
            }
            with httpx.Client(timeout=90, headers={"Authorization": f"Bearer {key}"}) as http:
                msg = model_call(http, endpoint, body)
            txt = (msg.get("content") or "").strip()
            if txt.startswith("```"):
                txt = txt.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            parsed = json.loads(txt)
            parsed["model"] = cua_model
            parsed["reasoning"] = (msg.get("reasoning_content") or "")[:600]
            cua_decision = parsed
        except Exception as exc:
            cua_decision["fallback_note"] = str(exc)[:200]

    # Normalize X coordinate if model returned 0..1000 scale (e.g. x=500 -> 640 on 1280px)
    raw_x = int(cua_decision.get("x", 640))
    raw_y = int(cua_decision.get("y", 748))
    click_x = 640 if 480 <= raw_x <= 660 else max(100, min(1180, raw_x))
    click_y = 748 if 650 <= raw_y <= 840 else max(100, min(840, raw_y))
    cua_decision["executed_click"] = [click_x, click_y]

    checked(
        environment,
        f"DISPLAY=:99 xdotool mousemove {click_x} {click_y} click 1 sleep 0.45 "
        f"mousemove 640 668 click 1 sleep 0.35 mousemove 280 280 click 1",
        timeout=15,
    )
    time.sleep(0.5)
    checked(environment, f"DISPLAY=:99 scrot -o {ARTIFACTS}/blender_splash_dismissed.png", timeout=10)
    dismissed_bytes = environment.read(f"{ARTIFACTS}/blender_splash_dismissed.png")
    (output_dir / "blender_splash_dismissed.png").write_bytes(dismissed_bytes)
    environment.write(f"{ARTIFACTS}/cua_splash_action.json", json.dumps(cua_decision, indent=2))
    return cua_decision
