#!/usr/bin/env python3
"""Guest-side interactive 3D / CAD / EDA preview server on loopback port 8090.

Served through Meld Sandbox signed Preview URLs (`/preview/{token}/`) and the
host Split-View Cloud Workstation gateway. Includes a zero-dependency HTML5
Canvas 3D Orbit Viewer (backed by `trimesh` extraction of `.glb`/`.stl` meshes)
so interactive 3D inspection works even in offline/air-gapped browser sessions.
"""
import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import struct
import threading
import time
import uuid

ROOT = Path("/root/workstation")
ARTIFACTS = ROOT / "artifacts"
LOCK = threading.Lock()

MIME_MAP = {
    ".glb": "model/gltf-binary",
    ".stl": "model/stl",
    ".scad": "text/plain; charset=utf-8",
    ".gcode": "text/plain; charset=utf-8",
    ".v": "text/plain; charset=utf-8",
    ".vcd": "text/plain; charset=utf-8",
    ".gds": "application/octet-stream",
    ".blend": "application/octet-stream",
    ".mp4": "video/mp4",
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
}


def read_notes():
    path = ROOT / "notes.json"
    return json.loads(path.read_text()) if path.exists() else {"notes": []}


def append_note(author, text, domain="workstation"):
    ROOT.mkdir(parents=True, exist_ok=True)
    with LOCK, (ROOT / "notes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_notes()
        state["notes"].append({
            "author": author,
            "domain": domain,
            "text": text,
            "at": round(time.time(), 3),
        })
        temp = ROOT / f"notes-{uuid.uuid4().hex}.tmp"
        with temp.open("w") as f:
            f.write(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        temp.replace(ROOT / "notes.json")
    return state


def _parse_stl_fallback(raw: bytes):
    verts, vmap, faces = [], {}, []
    if len(raw) >= 84:
        count = struct.unpack("<I", raw[80:84])[0]
        if 84 + count * 50 == len(raw):
            for i in range(count):
                vals = struct.unpack("<12fH", raw[84 + i * 50 : 84 + (i + 1) * 50])
                tri = []
                for j in (3, 6, 9):
                    v = (round(vals[j], 3), round(vals[j + 1], 3), round(vals[j + 2], 3))
                    idx = vmap.setdefault(v, len(verts))
                    if idx == len(verts):
                        verts.append(list(v))
                    tri.append(idx)
                faces.append(tri)
            return verts, faces
    tri = []
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        parts = line.strip().split()
        if len(parts) == 4 and parts[0] == "vertex":
            v = (round(float(parts[1]), 3), round(float(parts[2]), 3), round(float(parts[3]), 3))
            idx = vmap.setdefault(v, len(verts))
            if idx == len(verts):
                verts.append(list(v))
            tri.append(idx)
            if len(tri) == 3:
                faces.append(tri)
                tri = []
    return verts, faces


def build_mesh_preview():
    """Extract decimated vertices/faces/colors from scene.glb or enclosure.stl for zero-CDN 3D orbit canvas."""
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    cache_path = ARTIFACTS / "mesh_preview.json"
    source = None
    for candidate in ("scene.glb", "enclosure.stl"):
        p = ARTIFACTS / candidate
        if p.is_file():
            source = p
            break
    if source is None:
        return {"available": False, "vertices": [], "faces": [], "colors": []}
    if cache_path.is_file() and cache_path.stat().st_mtime >= source.stat().st_mtime:
        try:
            return json.loads(cache_path.read_text())
        except Exception:
            pass
    try:
        try:
            import trimesh
        except ImportError:
            trimesh = None

        if trimesh is None:
            if source.suffix.lower() != ".stl":
                raise RuntimeError("trimesh is required for non-STL meshes")
            all_verts, raw_faces = _parse_stl_fallback(source.read_bytes())
            step = max(1, len(raw_faces) // 1800)
            all_faces = raw_faces[::step]
            all_colors = [[235, 220, 195]] * len(all_faces)
        else:
            loaded = trimesh.load(str(source), force="scene")
            if isinstance(loaded, trimesh.Trimesh):
                geometries = [("mesh", loaded)]
            else:
                geometries = []
                for node_name in loaded.graph.nodes_geometry:
                    transform, geom_name = loaded.graph[node_name]
                    mesh = loaded.geometry[geom_name].copy()
                    mesh.apply_transform(transform)
                    geometries.append((node_name, mesh))

            all_verts = []
            all_faces = []
            all_colors = []
            palette = [
                [235, 220, 195],
                [215, 75, 65],
                [60, 145, 210],
                [95, 175, 110],
                [250, 205, 70],
                [150, 160, 175],
            ]
            v_offset = 0
            for idx, (_name, mesh) in enumerate(geometries):
                if len(mesh.faces) == 0:
                    continue
                step = max(1, len(mesh.faces) // 1800)
                faces = mesh.faces[::step]
                verts = mesh.vertices
                all_verts.extend([[round(float(x), 3) for x in v] for v in verts])
                all_faces.extend([[int(f[0] + v_offset), int(f[1] + v_offset), int(f[2] + v_offset)] for f in faces])
                base_color = palette[idx % len(palette)]
                try:
                    if hasattr(mesh.visual, "main_color") and mesh.visual.main_color is not None:
                        mc = [int(x) for x in mesh.visual.main_color[:3]]
                        if sum(mc) > 30:
                            base_color = mc
                except Exception:
                    pass
                all_colors.extend([base_color] * len(faces))
                v_offset += len(verts)

        data = {
            "available": bool(all_faces),
            "source": source.name,
            "vertex_count": len(all_verts),
            "face_count": len(all_faces),
            "vertices": all_verts[:12000],
            "faces": [f for f in all_faces[:8000] if max(f, default=0) < 12000],
            "colors": all_colors[:8000],
        }
        cache_path.write_text(json.dumps(data))
        return data
    except Exception as exc:
        return {"available": False, "error": str(exc), "vertices": [], "faces": [], "colors": []}


def build_manifest():
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    files = []
    for p in sorted(ARTIFACTS.iterdir()):
        if p.is_file() and not p.name.startswith("."):
            files.append({
                "name": p.name,
                "size": p.stat().st_size,
                "modified_at": round(p.stat().st_mtime, 3),
                "url": f"artifacts/{p.name}",
            })

    def load_json(name):
        p = ARTIFACTS / name
        if p.is_file():
            try:
                return json.loads(p.read_text())
            except Exception:
                return None
        return None

    return {
        "version": 1,
        "files": files,
        "blender": load_json("scene_stats.json"),
        "cad": load_json("cad_metrics.json"),
        "eda": load_json("eda_metrics.json"),
        "manim": load_json("manim_metrics.json"),
        "godot": load_json("godot_metrics.json"),
        "gpu_lab": load_json("gpu_metrics.json"),
        "interior": load_json("interior_diff.json"),
        "batch_sku": load_json("batch_manifest.json"),
        "forks": load_json("fork_comparison.json"),
        "critique": load_json("vlm_critique.json"),
        "notes": read_notes()["notes"],
    }


PREVIEW_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meld Cloud Workstation — 3D / CAD / EDA Live Preview</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b101d;color:#e6eefc;font:14px/1.45 system-ui,-apple-system,sans-serif}
header{display:flex;align-items:center;justify-content:space-between;padding:12px 18px;background:#11192c;border-bottom:1px solid #263554;flex-wrap:wrap;gap:10px}
.brand{font-weight:700;font-size:16px;display:flex;align-items:center;gap:8px}
.badge{background:#1e3a8a;color:#93c5fd;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600}
.layout{display:grid;grid-template-columns:1.35fr 1fr;gap:14px;padding:14px;min-height:calc(100vh - 58px)}
@media(max-width:900px){.layout{grid-template-columns:1fr}}
.card{background:#121b2f;border:1px solid #243352;border-radius:12px;padding:14px;display:flex;flex-direction:column;gap:10px}
.card h2{margin:0;font-size:15px;color:#bfdbfe;display:flex;justify-content:space-between;align-items:center}
#canvas-wrap{position:relative;flex:1;min-height:360px;background:radial-gradient(circle at 50% 35%,#1b2845,#090d18);border-radius:8px;overflow:hidden;display:flex;align-items:center;justify-content:center}
canvas{width:100%;height:100%;display:block;touch-action:none;cursor:grab}
canvas:active{cursor:grabbing}
.toolbar{display:flex;gap:8px;flex-wrap:wrap}
button,a.btn{padding:6px 12px;border-radius:7px;border:1px solid #3b4f78;background:#1c2946;color:#e6eefc;cursor:pointer;text-decoration:none;font-size:12px}
button:hover,a.btn:hover{background:#293c66}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px}
.metric{background:#0d1424;border:1px solid #1f2d4a;padding:9px 11px;border-radius:8px}
.metric .k{font-size:11px;color:#8ca2c8;text-transform:uppercase}
.metric .v{font-size:16px;font-weight:700;color:#f8fafc;margin-top:2px}
.gallery{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px}
.gallery figure{margin:0;background:#0d1424;border:1px solid #1f2d4a;border-radius:8px;padding:6px}
.gallery img{width:100%;height:140px;object-fit:contain;border-radius:4px;background:#060911}
.gallery figcaption{font-size:11px;color:#9fb2d4;margin-top:4px;text-align:center}
.files{display:flex;flex-wrap:wrap;gap:6px}
pre{background:#090d18;padding:10px;border-radius:8px;overflow:auto;max-height:180px;font-size:12px;margin:0;color:#cbd5e1}
</style>
</head>
<body>
<header>
  <div class="brand">⚡ Meld Cloud Workstation <span class="badge" id="domain-badge">3D / CAD / EDA</span></div>
  <div class="toolbar">
    <button id="toggle-wire">Toggle Wireframe</button>
    <button id="reset-cam">Reset View</button>
    <button id="refresh-btn">Refresh Artifacts</button>
  </div>
</header>
<div class="layout">
  <div class="card">
    <h2><span>Interactive 3D Mesh / Layout Viewport (Touch & Mouse Orbit)</span><small id="mesh-info">Loading…</small></h2>
    <div id="canvas-wrap"><canvas id="viewport" width="760" height="480"></canvas></div>
    <div class="files" id="file-links"></div>
  </div>
  <div style="display:flex;flex-direction:column;gap:14px">
    <div class="card">
      <h2>Engineering & Synthesis Telemetry</h2>
      <div class="metrics" id="metrics-grid"></div>
    </div>
    <div class="card">
      <h2>Rendered Outputs, CAD Views & GDSII Silicon Layouts</h2>
      <div class="gallery" id="gallery"></div>
    </div>
    <div class="card">
      <h2>Fork Parallel Exploration & VLM Critique</h2>
      <pre id="details-box">Waiting for workstation data…</pre>
    </div>
  </div>
</div>
<script>
const canvas = document.getElementById('viewport');
const ctx = canvas.getContext('2d');
let mesh = {vertices:[], faces:[], colors:[]};
let yaw = 0.65, pitch = 0.42, zoom = 1.0, wireframe = false, dragging = false, lx = 0, ly = 0;

function drawMesh() {
  const w = canvas.width = canvas.clientWidth || 720;
  const h = canvas.height = canvas.clientHeight || 440;
  ctx.clearRect(0, 0, w, h);
  if (!mesh.vertices || !mesh.vertices.length) {
    ctx.fillStyle = '#8ca2c8';
    ctx.font = '14px system-ui';
    ctx.textAlign = 'center';
    ctx.fillText('3D mesh or GDSII layout preview will appear here once generated.', w/2, h/2);
    return;
  }
  const verts = mesh.vertices;
  let minX=1e9,minY=1e9,minZ=1e9,maxX=-1e9,maxY=-1e9,maxZ=-1e9;
  for (const [x,y,z] of verts) {
    if(x<minX)minX=x; if(x>maxX)maxX=x;
    if(y<minY)minY=y; if(y>maxY)maxY=y;
    if(z<minZ)minZ=z; if(z>maxZ)maxZ=z;
  }
  const cx=(minX+maxX)/2, cy=(minY+maxY)/2, cz=(minZ+maxZ)/2;
  const span = Math.max(maxX-minX, maxY-minY, maxZ-minZ, 0.001);
  const scale = (Math.min(w, h) * 0.62 * zoom) / span;
  const cyaw = Math.cos(yaw), syaw = Math.sin(yaw);
  const cpitch = Math.cos(pitch), spitch = Math.sin(pitch);

  const proj = verts.map(([x,y,z]) => {
    const dx = x - cx, dy = y - cy, dz = z - cz;
    const rx = dx * cyaw - dy * syaw;
    const ry = dx * syaw + dy * cyaw;
    const rz = dz * cpitch - ry * spitch;
    const depth = dz * spitch + ry * cpitch;
    return [w/2 + rx * scale, h/2 - rz * scale, depth, [dx, dy, dz]];
  });

  const tris = [];
  for (let i = 0; i < mesh.faces.length; i++) {
    const [a, b, c] = mesh.faces[i];
    const pa = proj[a], pb = proj[b], pc = proj[c];
    if (!pa || !pb || !pc) continue;
    const z = (pa[2] + pb[2] + pc[2]) / 3;
    const ux = pb[0] - pa[0], uy = pb[1] - pa[1];
    const vx = pc[0] - pa[0], vy = pc[1] - pa[1];
    const nz = ux * vy - uy * vx;
    const col = (mesh.colors && mesh.colors[i]) || [120, 175, 245];
    tris.push({pa, pb, pc, z, shade: Math.min(1.15, Math.max(0.38, 0.65 + (nz > 0 ? 0.25 : -0.15))), col});
  }
  tris.sort((x, y) => x.z - y.z);
  ctx.lineWidth = wireframe ? 0.9 : 0.35;
  for (const t of tris) {
    ctx.beginPath();
    ctx.moveTo(t.pa[0], t.pa[1]);
    ctx.lineTo(t.pb[0], t.pb[1]);
    ctx.lineTo(t.pc[0], t.pc[1]);
    ctx.closePath();
    const r = Math.min(255, Math.round(t.col[0] * t.shade));
    const g = Math.min(255, Math.round(t.col[1] * t.shade));
    const b = Math.min(255, Math.round(t.col[2] * t.shade));
    if (!wireframe) {
      ctx.fillStyle = `rgb(${r},${g},${b})`;
      ctx.fill();
    }
    ctx.strokeStyle = wireframe ? `rgb(${r},${g},${b})` : 'rgba(15,23,42,0.22)';
    ctx.stroke();
  }
}

canvas.addEventListener('pointerdown', e => { dragging = true; lx = e.clientX; ly = e.clientY; canvas.setPointerCapture(e.pointerId); });
canvas.addEventListener('pointermove', e => {
  if (!dragging) return;
  yaw += (e.clientX - lx) * 0.01;
  pitch = Math.max(-1.4, Math.min(1.4, pitch + (e.clientY - ly) * 0.01));
  lx = e.clientX; ly = e.clientY;
  drawMesh();
});
canvas.addEventListener('pointerup', () => dragging = false);
canvas.addEventListener('wheel', e => { e.preventDefault(); zoom = Math.max(0.3, Math.min(4.0, zoom * (e.deltaY < 0 ? 1.1 : 0.9))); drawMesh(); }, {passive:false});
document.getElementById('toggle-wire').onclick = () => { wireframe = !wireframe; drawMesh(); };
document.getElementById('reset-cam').onclick = () => { yaw = 0.65; pitch = 0.42; zoom = 1.0; drawMesh(); };

async function refresh() {
  const [mRes, pRes] = await Promise.all([fetch('api/manifest'), fetch('api/mesh_preview.json')]);
  const manifest = await mRes.json();
  mesh = await pRes.json();
  document.getElementById('mesh-info').textContent = mesh.available ? `${mesh.source} (${mesh.vertex_count} verts, ${mesh.face_count} tris)` : 'Artifact view';
  drawMesh();

  const links = document.getElementById('file-links');
  links.replaceChildren();
  for (const f of manifest.files || []) {
    const a = document.createElement('a');
    a.className = 'btn';
    a.href = f.url;
    a.target = '_blank';
    a.textContent = `⬇ ${f.name} (${(f.size/1024).toFixed(1)} KB)`;
    links.appendChild(a);
  }

  const metrics = [];
  if (manifest.blender) {
    document.getElementById('domain-badge').textContent = 'Blender 3D Studio';
    metrics.push(['Meshes', manifest.blender.mesh_count], ['Vertices', manifest.blender.vertex_count], ['Faces', manifest.blender.face_count], ['Materials', manifest.blender.material_count]);
  }
  if (manifest.cad) {
    document.getElementById('domain-badge').textContent = 'Industrial CAD & Slicer';
    metrics.push(['Watertight', manifest.cad.watertight ? 'YES' : 'NO'], ['Volume (cm³)', manifest.cad.volume_cm3], ['Est. Mass (g)', manifest.cad.mass_pla_g], ['G-code Layers', manifest.cad.gcode_layers]);
  }
  if (manifest.eda) {
    document.getElementById('domain-badge').textContent = 'Chip Design (RTL-to-GDSII)';
    metrics.push(['Sim Pass', manifest.eda.sim_passed ? 'PASS' : 'FAIL'], ['Gate Cells', manifest.eda.total_cells], ['Flip-Flops', manifest.eda.dff_cells], ['Die Area (µm²)', manifest.eda.die_area_um2]);
  }
  if (manifest.manim) {
    document.getElementById('domain-badge').textContent = 'Manim Math Animation';
    metrics.push(['Preset', manifest.manim.preset], ['MP4 Size (KB)', (manifest.manim.mp4_bytes/1024).toFixed(1)], ['FPS', manifest.manim.fps]);
  }
  if (manifest.godot) {
    document.getElementById('domain-badge').textContent = 'Godot Game Studio';
    metrics.push(['Game Score', manifest.godot.score], ['Defeated', `${manifest.godot.enemies_defeated}/${manifest.godot.enemies_total}`]);
  }
  if (manifest.gpu_lab) {
    document.getElementById('domain-badge').textContent = `GPU Lab (${manifest.gpu_lab.gpu_name})`;
    metrics.push(['GPU', manifest.gpu_lab.gpu_name], ['Triton HBM (GB/s)', manifest.gpu_lab.hbm_bandwidth_gbps], ['Triton Speedup', `${manifest.gpu_lab.triton_speedup_x}x`], ['3DGS PSNR (dB)', manifest.gpu_lab.gsplat_psnr_db]);
  }
  const grid = document.getElementById('metrics-grid');
  grid.replaceChildren();
  for (const [k, v] of metrics) {
    const d = document.createElement('div');
    d.className = 'metric';
    d.innerHTML = `<div class="k">${k}</div><div class="v">${v ?? '-'}</div>`;
    grid.appendChild(d);
  }

  const gal = document.getElementById('gallery');
  gal.replaceChildren();
  for (const f of (manifest.files || []).filter(x => x.name.endsWith('.png'))) {
    const fig = document.createElement('figure');
    fig.innerHTML = `<img src="${f.url}?t=${Date.now()}" alt="${f.name}"><figcaption>${f.name}</figcaption>`;
    gal.appendChild(fig);
  }

  document.getElementById('details-box').textContent = JSON.stringify({
    critique: manifest.critique,
    forks: manifest.forks,
    notes: (manifest.notes || []).slice(-5),
  }, null, 2);
}
document.getElementById('refresh-btn').onclick = refresh;
refresh();
setInterval(() => { if (!dragging) { yaw += 0.015; drawMesh(); } }, 80);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, body, content_type="application/json; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self.respond(200, PREVIEW_PAGE, "text/html; charset=utf-8")
        if path == "/api/health":
            return self.respond(200, json.dumps({"version": 1, "ok": True}))
        if path == "/api/manifest":
            return self.respond(200, json.dumps(build_manifest(), ensure_ascii=False))
        if path == "/api/mesh_preview.json":
            return self.respond(200, json.dumps(build_mesh_preview()))
        if path.startswith("/artifacts/"):
            name = Path(path.removeprefix("/artifacts/")).name
            target = ARTIFACTS / name
            if not target.is_file():
                return self.respond(404, '{"error":"artifact not found"}')
            ctype = MIME_MAP.get(target.suffix.lower()) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return self.respond(200, target.read_bytes(), ctype)
        return self.respond(404, '{"error":"not found"}')

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/notes":
            return self.respond(404, '{"error":"not found"}')
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            text = str(body.get("text", "")).strip()
            author = str(body.get("author", "human")).strip() or "human"
            domain = str(body.get("domain", "workstation")).strip() or "workstation"
            if not text:
                raise ValueError("text required")
            return self.respond(200, json.dumps(append_note(author, text, domain), ensure_ascii=False))
        except Exception as exc:
            return self.respond(400, json.dumps({"error": str(exc)}))

    def log_message(self, *args):
        pass


def main():
    p = argparse.ArgumentParser(description="Workstation artifact & 3D preview HTTP server")
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--note", help="Append a note from CLI and exit")
    p.add_argument("--author", default="agent")
    p.add_argument("--domain", default="workstation")
    args = p.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    if args.note is not None:
        print(json.dumps(append_note(args.author, args.note, args.domain), ensure_ascii=False))
    else:
        ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
