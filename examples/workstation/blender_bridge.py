#!/usr/bin/env python3
"""Live Blender 4.0 GUI bridge and CLI client with Cycles path-tracing and viewport turntable support.

When executed inside Blender (`blender --python blender_bridge.py`), starts a
loopback TCP listener on 127.0.0.1:9876 and executes incoming `bpy` scripts on
Blender's main UI thread via `bpy.app.timers`, keeping the visible 3D viewport,
Cycles ray-traced frames, `.blend` project, and exported `.glb` asset in sync.
"""
import argparse
import json
import math
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import time
import traceback

BRIDGE_PORT = 9876


def _run_inside_blender():
    import bpy
    import mathutils

    req_q: queue.Queue = queue.Queue()

    def handle_client(conn):
        try:
            data = b""
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
                if b"\n__END__\n" in data:
                    break
            payload = json.loads(data.split(b"\n__END__\n")[0].decode())
            res_q: queue.Queue = queue.Queue()
            req_q.put((payload, res_q))
            result = res_q.get(timeout=240)
            conn.sendall((json.dumps(result) + "\n").encode())
        except Exception as exc:
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode())
            except Exception:
                pass
        finally:
            conn.close()

    def server_loop():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", BRIDGE_PORT))
        srv.listen(8)
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=handle_client, args=(conn,), daemon=True).start()

    def collect_stats():
        depsgraph = bpy.context.evaluated_depsgraph_get()
        objs = []
        verts = 0
        faces = 0
        materials = len(bpy.data.materials)
        for obj in bpy.context.scene.objects:
            info = {
                "name": obj.name,
                "type": obj.type,
                "location": [round(float(x), 3) for x in obj.location],
                "dimensions": [round(float(x), 3) for x in obj.dimensions],
            }
            if obj.type == "MESH" and obj.data:
                eval_obj = obj.evaluated_get(depsgraph)
                mesh = eval_obj.to_mesh()
                v = len(mesh.vertices)
                f = len(mesh.polygons)
                eval_obj.to_mesh_clear()
                verts += v
                faces += f
                info["vertices"] = v
                info["faces"] = f
            objs.append(info)
        return {
            "objects": objs,
            "object_count": len(objs),
            "mesh_count": sum(1 for o in objs if o["type"] == "MESH"),
            "light_count": sum(1 for o in objs if o["type"] == "LIGHT"),
            "camera_count": sum(1 for o in objs if o["type"] == "CAMERA"),
            "material_count": materials,
            "vertex_count": verts,
            "face_count": faces,
        }

    def configure_viewport(*, keep_splash=False, perspective="CAMERA", turntable_steps=0, focus_dist=21.0):
        if not keep_splash:
            try:
                bpy.context.preferences.view.show_splash = False
            except Exception:
                pass
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    for space in area.spaces:
                        if space.type == "VIEW_3D":
                            space.shading.type = "SOLID"
                            space.shading.light = "STUDIO"
                            space.shading.color_type = "MATERIAL"
                            space.shading.show_shadows = True
                            space.shading.show_cavity = True
                            space.shading.cavity_type = "BOTH"
                            space.shading.curvature_ridge_factor = 1.2
                            space.shading.curvature_valley_factor = 1.0
                            space.shading.show_specular_highlight = True
                            space.overlay.show_floor = True
                            space.overlay.show_ortho_grid = False
                            space.overlay.show_relationship_lines = False
                            if turntable_steps > 0 and not bpy.app.background:
                                space.region_3d.view_perspective = "PERSP"
                                space.region_3d.view_location = mathutils.Vector((0.0, 0.0, 5.4))
                                space.region_3d.view_distance = focus_dist
                                for step in range(turntable_steps):
                                    angle = 0.65 + (2.0 * math.pi * step / max(turntable_steps, 1)) * 0.45
                                    eul = mathutils.Euler((math.radians(66.0), 0.0, angle), "XYZ")
                                    space.region_3d.view_rotation = eul.to_quaternion()
                                    try:
                                        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
                                    except Exception:
                                        pass
                                    time.sleep(0.08)
                            if perspective == "CAMERA" and bpy.context.scene.camera:
                                space.region_3d.view_perspective = "CAMERA"
                                space.region_3d.view_camera_zoom = 16.0
                            elif perspective == "PERSP":
                                space.region_3d.view_perspective = "PERSP"

    def _view3d_override():
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    for region in area.regions:
                        if region.type == "WINDOW":
                            return {"window": window, "screen": window.screen, "area": area, "region": region}
        for window in bpy.context.window_manager.windows:
            return {"window": window, "screen": window.screen}
        return {}

    def _apply_inner(payload):
        if payload.get("redraw_only"):
            try:
                bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=2)
            except Exception:
                pass
            return {"ok": True, "redraw_only": True}

        if payload.get("code"):
            ns = {"bpy": bpy, "math": math, "mathutils": mathutils, "__name__": "__main__"}
            exec(payload["code"], ns)
        bpy.context.view_layer.update()
        configure_viewport(
            keep_splash=bool(payload.get("keep_splash")),
            perspective=payload.get("perspective", "CAMERA"),
            turntable_steps=int(payload.get("turntable_steps", 0)),
            focus_dist=float(payload.get("focus_dist", 21.0)),
        )
        if payload.get("blend_path"):
            Path(payload["blend_path"]).parent.mkdir(parents=True, exist_ok=True)
            bpy.ops.wm.save_as_mainfile(filepath=payload["blend_path"])
        if payload.get("glb_path"):
            Path(payload["glb_path"]).parent.mkdir(parents=True, exist_ok=True)
            bpy.ops.export_scene.gltf(filepath=payload["glb_path"], export_format="GLB")
        if payload.get("render_path"):
            Path(payload["render_path"]).parent.mkdir(parents=True, exist_ok=True)
            scene = bpy.context.scene
            engine = payload.get("engine", "CYCLES")
            scene.render.engine = engine
            if engine == "CYCLES":
                try:
                    prefs = bpy.context.preferences.addons["cycles"].preferences
                    prefs.compute_device_type = "NONE"
                except Exception:
                    pass
                scene.cycles.device = "CPU"
                scene.cycles.samples = int(payload.get("samples", 48))
                scene.cycles.use_adaptive_sampling = True
                scene.cycles.adaptive_threshold = 0.025
                scene.cycles.use_denoising = False
                scene.cycles.caustics_reflective = False
                scene.cycles.caustics_refractive = False
                scene.cycles.sample_clamp_direct = 10.0
                scene.cycles.sample_clamp_indirect = 2.0
                scene.cycles.max_bounces = 6
                scene.cycles.diffuse_bounces = 2
                scene.cycles.glossy_bounces = 3
                scene.cycles.transmission_bounces = 4
            else:
                scene.display.shading.light = "STUDIO"
                scene.display.shading.color_type = "MATERIAL"
                scene.display.shading.show_shadows = True
                scene.display.shading.show_cavity = True
            scene.render.filepath = payload["render_path"]
            scene.render.resolution_x = int(payload.get("width", 1280))
            scene.render.resolution_y = int(payload.get("height", 800))
            bpy.ops.render.render(write_still=True)
        try:
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=2)
        except Exception:
            pass
        return {"ok": True, **collect_stats()}

    def apply_payload(payload):
        if payload.get("open_blend") and (bpy.app.background or bpy.data.filepath != payload["open_blend"]):
            bpy.ops.wm.open_mainfile(filepath=payload["open_blend"])
        ovr = _view3d_override()
        if ovr:
            with bpy.context.temp_override(**ovr):
                return _apply_inner(payload)
        return _apply_inner(payload)

    def process_queue():
        while not req_q.empty():
            payload, res_q = req_q.get_nowait()
            try:
                res_q.put(apply_payload(payload))
            except Exception as exc:
                res_q.put({"ok": False, "error": str(exc), "traceback": traceback.format_exc()})
        return 0.05

    if "--headless-payload" in sys.argv:
        idx = sys.argv.index("--headless-payload")
        payload = json.loads(Path(sys.argv[idx + 1]).read_text())
        out_path = Path(sys.argv[idx + 2])
        try:
            res = apply_payload(payload)
        except Exception as exc:
            res = {"ok": False, "error": str(exc), "traceback": traceback.format_exc()}
        out_path.write_text(json.dumps(res, indent=2))
        return

    threading.Thread(target=server_loop, daemon=True).start()
    bpy.app.timers.register(process_queue, first_interval=0.1, persistent=True)


def send_to_bridge(payload: dict, *, timeout: float = 180.0, headless: bool = False) -> dict:
    if not headless:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", BRIDGE_PORT), timeout=2.0) as sock:
                    sock.settimeout(timeout)
                    sock.sendall((json.dumps(payload) + "\n__END__\n").encode())
                    line = sock.makefile().readline()
                    if line:
                        return json.loads(line)
            except OSError:
                time.sleep(0.25)
    work = Path("/tmp/blender-headless-job")
    work.mkdir(parents=True, exist_ok=True)
    req_file = work / "payload.json"
    res_file = work / "result.json"
    req_file.write_text(json.dumps(payload))
    res_file.unlink(missing_ok=True)
    cmd = ["blender", "-b", "--python", str(Path(__file__).resolve()), "--",
           "--headless-payload", str(req_file), str(res_file)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if not res_file.exists():
        raise RuntimeError(f"Blender headless execution failed:\n{r.stdout}\n{r.stderr}")
    return json.loads(res_file.read_text())


def main():
    p = argparse.ArgumentParser(description="Execute bpy Python in the live Blender GUI or headless")
    p.add_argument("--script", type=Path, help="Path to Python script using bpy")
    p.add_argument("--code", help="Inline Python code using bpy")
    p.add_argument("--open-blend", help="Optional .blend file to open before running code")
    p.add_argument("--blend", default="/root/workstation/artifacts/scene.blend")
    p.add_argument("--glb", default="/root/workstation/artifacts/scene.glb")
    p.add_argument("--render", default="/root/workstation/artifacts/render.png")
    p.add_argument("--stats", default="/root/workstation/artifacts/scene_stats.json")
    p.add_argument("--engine", default="CYCLES")
    p.add_argument("--samples", type=int, default=32)
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=800)
    p.add_argument("--turntable", type=int, default=0)
    p.add_argument("--perspective", default="CAMERA")
    p.add_argument("--redraw-only", action="store_true")
    p.add_argument("--headless", action="store_true")
    args = p.parse_args()
    code = args.code or (args.script.read_text() if args.script else "")
    payload = {
        "code": code,
        "open_blend": args.open_blend,
        "blend_path": args.blend,
        "glb_path": args.glb,
        "render_path": args.render,
        "engine": args.engine,
        "samples": args.samples,
        "width": args.width,
        "height": args.height,
        "turntable_steps": args.turntable,
        "perspective": args.perspective,
        "redraw_only": args.redraw_only,
    }
    res = send_to_bridge(payload, headless=args.headless)
    if args.stats and not args.redraw_only:
        Path(args.stats).parent.mkdir(parents=True, exist_ok=True)
        Path(args.stats).write_text(json.dumps(res, indent=2) + "\n")
    print(json.dumps(res, indent=2))
    if not res.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    try:
        import bpy as _bpy  # noqa: F401
        _in_blender = True
    except ImportError:
        _in_blender = False
    if _in_blender:
        _run_inside_blender()
    else:
        main()
