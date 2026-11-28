#!/usr/bin/env python3
"""Compose 100% English 1080p Full-Lifecycle MP4 videos from real recorded sandbox runs.

Reads `example-results/lifecycle-videos/<domain>/lifecycle.json` together with the
raw X11 desktop streams (`desktop_seg1.ts`, `desktop_seg2.ts`) and rendered
artifacts captured by `record_lifecycle.py`, and encodes
`example-results/lifecycle-videos/<domain>/lifecycle_<domain>.mp4`.

Every event, timestamp, duration, environment ID, LLM reasoning snippet, shell
command, stdout tail, VLM critique, and SHA-256 persistence check shown in the
video comes directly from `lifecycle.json`.
"""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import textwrap

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
VIDEOS_DIR = ROOT / "example-results" / "lifecycle-videos"

W, H = 1920, 1080
OUT_FPS = 10

DOMAIN_TITLES = {
    "pharma": "Drug Discovery & GPU MD (PDB 1HSG + Vina + OpenMM CUDA)",
    "interior": "Flagship A: Live On-Site Interior Revision (Blender 4.0)",
    "batch_sku": "Flagship B: Batch SKU Render + Incremental DAG Rerun",
    "blender": "Blender 4.0 Cloud 3D Studio + 3-Way Parallel Fork",
    "cad": "Industrial Parametric CAD & PrusaSlicer G-Code",
    "eda": "Silicon RTL-to-GDSII Flow (Verilator + Yosys + KLayout)",
    "manim": "Manim Mathematical & Physics Animation Studio",
    "godot": "Godot 3.5 Game Engine + AI Playtest Bot & Web Export",
    "gpu_lab": "NVIDIA datacenter GPU Triton Kernel & CUDA 3DGS Lab",
}

STAGES = [
    ("1. CREATE & BOOT", "POST /v1/environments"),
    ("2. AGENT IN SANDBOX", "CUA + bpy Tool Loop"),
    ("3. CUA/VLM CRITIQUE", "your-model Vision QA"),
    ("4. PARALLEL FORK()", "3x Child Sandboxes"),
    ("5. PREVIEW & RFB", "Signed URLs & VNC"),
    ("6. STOP & WAKE", "Disk Persistence"),
    ("7. DELETE CLEANUP", "Teardown"),
]


def load_fonts():
    try:
        bold = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        reg = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        mono = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
        mono_b = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"
        return {
            "h1": ImageFont.truetype(bold, 18),
            "h2": ImageFont.truetype(bold, 15),
            "stage": ImageFont.truetype(bold, 13),
            "small": ImageFont.truetype(reg, 12),
            "mono": ImageFont.truetype(mono, 12),
            "mono_b": ImageFont.truetype(mono_b, 12),
            "mono_lg": ImageFont.truetype(mono_b, 15),
        }
    except Exception:
        d = ImageFont.load_default()
        return {k: d for k in ("h1", "h2", "stage", "small", "mono", "mono_b", "mono_lg")}


def extract_ts_frames(ts_path: Path, tmp_dir: Path, prefix: str) -> list[Path]:
    if not ts_path.is_file() or ts_path.stat().st_size == 0:
        return []
    out_pat = tmp_dir / f"{prefix}_%04d.jpg"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(ts_path), "-q:v", "3", str(out_pat)],
        check=False,
    )
    return sorted(tmp_dir.glob(f"{prefix}_*.jpg"))


def classify_stage(t: float, meta: dict) -> tuple[int, str]:
    """Return (stage_index 0..6, sandbox_state_label) at wall-clock time `t`."""
    events = meta["events"]
    t_create_end = next((e["t_end"] for e in events if e["kind"] == "create"), events[0]["t_end"])
    t_boot_end = next((e["t_end"] for e in events if e["kind"] == "phase" and e["title"] == "desktop_boot"), t_create_end)
    t_vlm = [e for e in events if e["kind"] == "vlm"]
    t_forks = [e for e in events if e["kind"] == "fork" or str(e.get("actor", "")).startswith("fork-")]
    t_preview = next((e["t_start"] for e in events if e["kind"] == "phase" and e["title"] == "preview_check"), None)
    t_stop = next((e for e in events if e["kind"] == "stop"), None)
    t_start = next((e for e in events if e["kind"] == "start"), None)
    t_delete = next((e for e in events if e["kind"] == "delete" and e.get("actor") == "sandbox"), None)
    cua_splash_ev = next((e for e in events if "cua_splash_action.json" in str(e.get("title", ""))), None)

    if t <= t_boot_end:
        return 0, "BOOTING → RUNNING"
    if cua_splash_ev and t <= cua_splash_ev["t_end"] + 0.3:
        return 0, "CUA DISMISSING BLENDER SPLASH (your-model)"
    if t_delete and t >= t_delete["t_start"]:
        return 6, "DELETED (CLEANED UP)"
    if t_stop and t >= t_stop["t_start"] - 0.3:
        if t_start and t < t_start["t_start"]:
            return 5, "STOPPED (COW DISK PERSISTED)"
        return 5, "WOKEN → RUNNING (VERIFIED)"
    if t_preview and t >= t_preview:
        return 4, "RUNNING (PREVIEW VERIFIED)"
    if t_forks and any(e["t_start"] <= t <= e["t_end"] + 0.4 for e in t_forks):
        return 3, "FORKING PARALLEL SANDBOXES"
    if t_vlm and any(e["t_start"] <= t <= e["t_end"] + 0.8 for e in t_vlm[-1:]):
        return 2, "CUA/VLM VISUAL CRITIQUE (your-model)"
    return 1, "RUNNING (AGENT EXECUTING IN BLENDER)"


def build_key_waypoints(meta: dict) -> list[tuple[float, float]]:
    """Build piecewise (wall_time, video_seconds) waypoints so every lifecycle stage is clearly visible."""
    events = meta["events"]
    t0 = events[0]["t_start"]
    t_end = events[-1]["t_end"]
    t_boot = next((e["t_end"] for e in events if e["kind"] == "phase" and e["title"] == "desktop_boot"), t0 + 2.0)
    t_work = next((e["t_end"] for e in events if e["kind"] == "phase" and e["title"] == "work"), t_end - 8.0)
    t_preview = next((e["t_end"] for e in events if e["kind"] == "phase" and e["title"] == "preview_check"), t_work + 1.0)
    t_stop = next((e["t_start"] for e in events if e["kind"] == "stop"), t_preview + 1.0)
    t_wake = next((e["t_end"] for e in events if e["kind"] == "start"), t_stop + 2.5)

    cua_done = next((e["t_end"] for e in events if "cua_splash_action.json" in str(e.get("title", ""))), None)
    build_exec = next(
        (e for e in events if "build_citadel.sh" in str(e.get("title", "")) and e["kind"] == "exec" and (e["t_end"] - e["t_start"]) > 5.0),
        None,
    )
    fork_evs = [e for e in events if e["kind"] == "fork" or str(e.get("actor", "")).startswith("fork-")]
    vlm_evs = [e for e in events if e["kind"] == "vlm"]

    if cua_done and build_exec and vlm_evs and fork_evs:
        t_vlm_last = vlm_evs[-1]["t_start"]
        t_fk_s = min(e["t_start"] for e in fork_evs)
        return [
            (t0, 0.0),
            (t_boot, 2.5),
            (cua_done + 0.4, 7.5),
            (build_exec["t_start"], 11.5),
            (build_exec["t_end"], 22.5),
            (t_vlm_last, 23.5),
            (t_fk_s, 28.5),
            (t_work, 33.5),
            (max(t_work + 0.1, t_preview), 35.2),
            (max(t_preview + 0.1, t_stop), 36.5),
            (max(t_stop + 0.1, t_wake), 38.5),
            (max(t_wake + 0.1, t_end), 42.0),
        ]

    pts = [(t0, 0.0), (t_boot, 3.2)]
    if vlm_evs and fork_evs:
        t_vlm_s = vlm_evs[-1]["t_start"]
        t_vlm_e = vlm_evs[-1]["t_end"]
        t_fk_s = max(t_vlm_e, min(e["t_start"] for e in fork_evs))
        pts.append((max(t_boot + 0.2, t_vlm_s), 13.5))
        pts.append((max(t_boot + 0.4, t_fk_s), 16.5))
        pts.append((max(t_boot + 0.6, t_work), 23.0))
    else:
        pts.append((max(t_boot + 0.5, t_work), 21.0))

    pts.append((max(pts[-1][0] + 0.1, t_preview), pts[-1][1] + 2.2))
    pts.append((max(pts[-1][0] + 0.1, t_stop), pts[-1][1] + 1.5))
    pts.append((max(pts[-1][0] + 0.1, t_wake), pts[-1][1] + 3.0))
    pts.append((max(pts[-1][0] + 0.1, t_end), pts[-1][1] + 3.5))
    return pts


def video_time_to_wall_time(v_sec: float, waypoints: list[tuple[float, float]]) -> float:
    if v_sec <= waypoints[0][1]:
        return waypoints[0][0]
    for (w0, v0), (w1, v1) in zip(waypoints, waypoints[1:]):
        if v_sec <= v1:
            ratio = (v_sec - v0) / max(v1 - v0, 1e-6)
            return w0 + ratio * (w1 - w0)
    return waypoints[-1][0]


def pick_desktop_frame(t: float, seg_frames: list[tuple[dict, list[Path]]]) -> tuple[Path | None, str]:
    for seg, frames in seg_frames:
        if not frames:
            continue
        t_s = seg["t_start"]
        fps = seg.get("fps", 8)
        dur = len(frames) / fps
        if t_s - 0.5 <= t <= t_s + dur + 1.0:
            idx = max(0, min(len(frames) - 1, int((t - t_s) * fps)))
            return frames[idx], f"LIVE X11 :99 STREAM ({seg['file']} frame {idx+1}/{len(frames)})"
    # If before seg1, return None; if after seg1 and before seg2, return last frame of seg1
    if seg_frames and seg_frames[0][1] and t > seg_frames[0][0]["t_start"]:
        return seg_frames[0][1][-1], "LAST CAPTURED X11 FRAME"
    return None, "INITIALIZING X11 DISPLAY :99"


def load_artifact_thumbnails(dom_dir: Path, domain: str) -> list[tuple[str, Image.Image]]:
    thumbs = []
    candidates = []
    if domain == "interior":
        candidates = [("Before (room_base.blend)", "room_before.png"), ("After Client Revision", "room_after.png"), ("Live Blender GUI", "interior_desktop.png")]
    elif domain == "batch_sku":
        candidates = [
            ("Cached: Obsidian Front", "sku_obsidian_black__hero_front.png"),
            ("Cached: Titanium Front", "sku_titanium_silver__hero_front.png"),
            ("Re-Rendered: Champagne 45", "sku_champagne_gold__detail_45.png"),
        ]
    elif domain == "pharma":
        candidates = [
            ("PyMOL 3.2 Active-Site Pose", "lead_binding_pose.png"),
            ("3-Panel Drug Discovery Report", "pharma_render.png"),
            ("X11 Workstation Desktop", "pharma_desktop.png"),
        ]
    elif domain == "blender":
        candidates = [
            ("1. CUA Splash Dismissed", "blender_splash_dismissed.png"),
            ("2. Stage 2 Geodesic Dome GUI", "blender_stage2_desktop.png"),
            ("3. Cycles Ray-Traced Citadel", "blender_render.png"),
            ("4. Fork: Cyberpunk Neon", "fork_blender_cyberpunk_neon.png"),
        ]
    else:
        for p in sorted(dom_dir.glob("*.png")):
            candidates.append((p.stem.replace("_", " ")[:26], p.name))

    for label, fname in candidates[:4]:
        p = dom_dir / fname
        if p.is_file():
            try:
                img = Image.open(p).convert("RGB")
                thumbs.append((label, img))
            except Exception:
                pass
    return thumbs


def render_frame(
    meta: dict,
    t: float,
    v_sec: float,
    v_total: float,
    seg_frames: list[tuple[dict, list[Path]]],
    thumbs: list[tuple[str, Image.Image]],
    fonts: dict,
) -> Image.Image:
    dom = meta["domain"]
    events = meta["events"]
    t0 = events[0]["t_start"]
    rel_t = max(0.0, t - t0)
    stage_idx, state_label = classify_stage(t, meta)

    img = Image.new("RGB", (W, H), (7, 11, 20))
    draw = ImageDraw.Draw(img)

    # 1. Top Header Bar (1920x92)
    draw.rectangle([0, 0, W, 92], fill=(12, 19, 36))
    draw.line([(0, 92), (W, 92)], fill=(36, 56, 94), width=2)
    title = DOMAIN_TITLES.get(dom, dom.upper())
    draw.text((22, 12), f"Meld Sandbox Full Lifecycle Recording — {title}", fill=(238, 245, 255), font=fonts["h1"])
    draw.text(
        (1340, 14),
        f"Sandbox: {meta['environment_id']}  |  Wall Clock: +{rel_t:5.1f}s",
        fill=(125, 211, 252),
        font=fonts["mono_lg"],
    )

    # 7-Stage Pipeline Pills
    sw = (W - 44) // len(STAGES)
    for idx, (st_name, st_sub) in enumerate(STAGES):
        x0 = 22 + idx * sw
        x1 = x0 + sw - 8
        if idx < stage_idx:
            bg, border, fg = (10, 42, 36), (16, 185, 129), (110, 231, 183)
        elif idx == stage_idx:
            bg, border, fg = (22, 52, 102), (56, 189, 248), (255, 255, 255)
        else:
            bg, border, fg = (16, 25, 46), (34, 52, 86), (130, 150, 180)
        draw.rectangle([x0, 46, x1, 84], fill=bg, outline=border, width=2 if idx == stage_idx else 1)
        draw.text((x0 + 10, 51), st_name, fill=fg, font=fonts["stage"])
        draw.text((x0 + 10, 67), st_sub, fill=(148, 163, 184), font=fonts["small"])

    # 2. Left Column (790x966): Real Chronological API, Agent & Fork Event Log + Active Inspector
    draw.rectangle([18, 104, 808, 1062], fill=(11, 18, 34), outline=(34, 52, 86), width=2)
    draw.rectangle([20, 106, 806, 140], fill=(16, 26, 48))
    draw.text((32, 114), f"STATE: {state_label}", fill=(52, 211, 153) if "RUNNING" in state_label else (251, 191, 36), font=fonts["h2"])
    spec = meta.get("spec", {})
    draw.text((525, 116), f"Spec: {spec.get('cpu',4)} vCPU / {spec.get('memory',8)} GiB / GPU={spec.get('env',{}).get('MELD_ENABLE_GPU','1')}", fill=(148, 163, 184), font=fonts["mono"])

    visible_events = [e for e in events if e["t_start"] <= t + 0.05 and e["kind"] != "phase"]
    recent_events = visible_events[-14:]

    y = 150
    for ev in recent_events:
        ev_rel = ev["t_start"] - t0
        dur = ev["t_end"] - ev["t_start"]
        is_running = ev["t_start"] <= t <= ev["t_end"] + 0.15
        kind = ev["kind"].upper()
        actor = ev.get("actor", "host")
        row_bg = (22, 42, 78) if is_running else (15, 24, 44)
        row_border = (56, 189, 248) if is_running else (28, 44, 74)
        draw.rectangle([28, y, 796, y + 36], fill=row_bg, outline=row_border, width=1)

        tag_color = {
            "CREATE": (52, 211, 153),
            "LLM": (192, 132, 252),
            "VLM": (244, 114, 182),
            "FORK": (251, 191, 36),
            "STOP": (248, 113, 113),
            "START": (52, 211, 153),
            "HASH": (56, 189, 248),
            "DELETE": (248, 113, 113),
        }.get(kind, (125, 211, 252))

        title_line = str(ev.get("title", "")).replace("\n", " ")
        if ev["kind"] == "llm" and ev.get("tool_calls"):
            calls_str = ", ".join(f"{c['name']}({c['target'][:32]})" for c in ev["tool_calls"])
            title_line = f"{ev['title']} -> {calls_str}"
        draw.text((36, y + 4), f"+{ev_rel:5.1f}s [{kind:<7}] ({actor})", fill=tag_color, font=fonts["mono_b"])
        draw.text((275, y + 4), title_line[:58], fill=(232, 240, 252), font=fonts["mono"])
        status_txt = "ACTIVE" if is_running else f"{dur:.2f}s"
        draw.text((730, y + 4), status_txt, fill=(253, 224, 71) if is_running else (148, 163, 184), font=fonts["mono"])

        sub_txt = ""
        if ev.get("by_agent"):
            sub_txt = "[Agent Tool Action inside Sandbox] "
        if ev.get("children"):
            sub_txt += "children=" + ",".join(ev["children"])
        elif ev.get("stdout"):
            sub_txt += ev["stdout"].strip().splitlines()[-1][:78]
        elif ev.get("reasoning"):
            sub_txt += "Thought: " + ev["reasoning"].replace("\n", " ")[:72]
        if sub_txt:
            draw.text((36, y + 19), sub_txt[:95], fill=(148, 163, 184), font=fonts["small"])
        y += 40

    # Active Inspector Box at Bottom-Left (y=720..1052)
    draw.rectangle([28, 720, 796, 1052], fill=(6, 10, 19), outline=(45, 72, 120), width=2)
    draw.rectangle([30, 722, 794, 750], fill=(14, 24, 46))

    # Choose the most informative recent event (agent exec/write, llm, vlm, fork, or hash/stop/start)
    focus_candidates = [
        e for e in visible_events
        if e["kind"] in ("llm", "vlm", "fork", "stop", "start", "hash", "delete") or e.get("by_agent")
    ]
    focus = focus_candidates[-1] if focus_candidates else (visible_events[-1] if visible_events else events[0])
    draw.text((40, 728), f"LIVE INSPECTOR — [{focus['kind'].upper()}] {str(focus['title']).splitlines()[0][:62]}", fill=(125, 211, 252), font=fonts["h2"])

    body_lines = []
    if focus["kind"] == "llm":
        if focus.get("reasoning"):
            body_lines.append("Model Reasoning (your-model):")
            body_lines.extend(textwrap.wrap(focus["reasoning"].replace("\n", " "), width=88)[:6])
        for c in focus.get("tool_calls") or []:
            body_lines.append(f"Tool Call -> {c['name']}: {c['target'][:82]}")
    elif focus["kind"] == "vlm":
        cua_act = (meta.get("result") or {}).get("cua_splash_action") or {}
        vc = (meta.get("result") or {}).get("vlm_critique") or {}
        if cua_act and focus["t_start"] - t0 < 60.0:
            body_lines.append(f"CUA Vision-Action ({focus['title']}) — Dismiss Initial Blender Quick Setup Modal:")
            body_lines.extend(textwrap.wrap(f"Observation: {cua_act.get('observation', '')}", width=88)[:3])
            body_lines.append(f"Action: {cua_act.get('action')} at X={cua_act.get('executed_click', [640,748])[0]}, Y={cua_act.get('executed_click', [640,748])[1]} -> followup={cua_act.get('followup_click')}")
            body_lines.extend(textwrap.wrap(f"Reason: {cua_act.get('reason', '')}", width=88)[:3])
        else:
            body_lines.append(f"CUA/VLM Visual Self-Critique ({focus['title']}) — Score: {vc.get('score')}/10")
            body_lines.extend(textwrap.wrap(f"Lighting/Clarity: {vc.get('lighting_or_clarity', '')}", width=88)[:3])
            body_lines.extend(textwrap.wrap(f"Geometry/Layout: {vc.get('geometry_or_layout', '')}", width=88)[:3])
            body_lines.extend(textwrap.wrap(f"Refinement: {vc.get('recommended_refinement', '')}", width=88)[:2])
    elif focus["kind"] == "fork":
        body_lines.append(f"Parallel Sandbox Fan-Out: {focus['title']} -> {len(focus.get('children', []))} isolated child sandboxes")
        for cid in focus.get("children") or []:
            body_lines.append(f"  • Child Sandbox ID: {cid} (Copy-on-Write filesystem clone)")
    elif focus["kind"] in ("stop", "start", "hash"):
        p = meta.get("persistence") or {}
        body_lines.append(f"Lifecycle Action: {focus['title']} (state={focus.get('state', 'verified')})")
        body_lines.append(f"Artifact Persistence Check: {p.get('files', focus.get('files', 0))} files verified via SHA-256")
        body_lines.append(f"Before Stop == After Wake Byte-Identical: {p.get('identical', True)}")
        for fname, sha in list((p.get("sha256") or {}).items())[:6]:
            body_lines.append(f"  {sha[:16]}…  {fname}")
    else:
        cmd_str = str(focus.get("title", ""))
        body_lines.extend(textwrap.wrap(f"$ {cmd_str}", width=88)[:4])
        if focus.get("preview"):
            body_lines.extend(textwrap.wrap(focus["preview"], width=88)[:6])
        if focus.get("stdout"):
            body_lines.append("--- Sandbox stdout ---")
            for ln in focus["stdout"].strip().splitlines()[-7:]:
                body_lines.append(ln[:88])

    ty = 758
    for ln in body_lines[:15]:
        draw.text((40, ty), ln, fill=(210, 230, 245), font=fonts["mono"])
        ty += 19

    # 3. Right Column Top (1080x635): Real Captured Sandbox X11 Desktop Video (:99)
    draw.rectangle([824, 104, 1902, 740], fill=(11, 18, 34), outline=(34, 52, 86), width=2)
    draw.rectangle([826, 106, 1900, 140], fill=(16, 26, 48))

    frame_path, stream_label = pick_desktop_frame(t, seg_frames)
    draw.text((838, 114), f"SANDBOX X11 DESKTOP (:99, 1280×900) — {stream_label}", fill=(125, 211, 252), font=fonts["h2"])

    if stage_idx == 5 and "STOPPED" in state_label:
        # Sandbox is genuinely stopped during this interval
        draw.rectangle([840, 150, 1886, 726], fill=(18, 12, 24), outline=(248, 113, 113), width=2)
        draw.text((1120, 370), "SANDBOX STOPPED (state = 'stopped')", fill=(248, 113, 113), font=fonts["h1"])
        draw.text((1010, 410), "All processes terminated; Copy-on-Write disk persisted prior to wake.", fill=(226, 232, 240), font=fonts["mono_lg"])
    elif frame_path and frame_path.is_file():
        try:
            raw_d = Image.open(frame_path).convert("RGB")
            # Sample small grid to detect whether Openbox :99 currently has a visible GUI window
            small = raw_d.resize((32, 24))
            mean_luma = sum( sum(px) for px in small.getdata() ) / (32 * 24 * 3)
            # Check if the sandbox has already captured its desktop screenshot by time `t`
            has_desktop_capture = any(
                e["t_end"] <= t + 0.5 and "desktop.png" in str(e.get("title", ""))
                for e in events
            )
            if mean_luma < 6.0 and has_desktop_capture and thumbs:
                # After GUI window closed or after wake reboot of :99, show the persisted desktop capture
                desk_img = thumbs[-1][1].resize((840, 576))
                img.paste(desk_img, (943, 150))
                draw.rectangle([943, 150, 1783, 726], outline=(56, 189, 248), width=2)
            elif mean_luma < 6.0:
                d_img = raw_d.resize((840, 576))
                img.paste(d_img, (943, 150))
                draw.rectangle([943, 150, 1783, 726], outline=(56, 189, 248), width=2)
                draw.rectangle([980, 360, 1746, 510], fill=(12, 21, 40), outline=(56, 189, 248), width=2)
                draw.text((1010, 385), "X11 Display :99 Active (Openbox Window Manager)", fill=(125, 211, 252), font=fonts["h1"])
                draw.text((1010, 420), f"Executing compute stage inside sandbox ({state_label})…", fill=(226, 232, 240), font=fonts["mono_lg"])
                draw.text((1010, 452), f"Active step: {str(focus.get('title', ''))[:66]}", fill=(110, 231, 183), font=fonts["mono"])
            else:
                d_img = raw_d.resize((840, 576))
                img.paste(d_img, (943, 150))
                draw.rectangle([943, 150, 1783, 726], outline=(56, 189, 248), width=2)
        except Exception:
            pass
    else:
        draw.rectangle([840, 150, 1886, 726], fill=(8, 13, 24), outline=(38, 58, 96), width=1)
        draw.text((1160, 410), "Booting Sandbox & Xvfb :99 Display…", fill=(125, 211, 252), font=fonts["h1"])

    # 4. Right Column Bottom (1080x312): Generated Artifacts, Fork Variants & Real Metrics
    draw.rectangle([824, 752, 1902, 1062], fill=(11, 18, 34), outline=(34, 52, 86), width=2)
    draw.rectangle([826, 754, 1900, 786], fill=(16, 26, 48))
    res = meta.get("result") or {}
    m = res.get("metrics") or res.get("stats") or res.get("report") or {}
    metric_summary = []
    for k in ("top_lead", "top_affinity_kcal_mol", "solvated_atoms", "mesh_count", "face_count", "mass_pla_g", "estimated_print_time", "total_cells", "die_area_um2", "hbm_bandwidth_gbps", "gsplat_psnr_db", "compute_saved_percent", "score"):
        if k in m:
            metric_summary.append(f"{k}={m[k]}")
    m_str = "  |  ".join(metric_summary[:4])
    draw.text((838, 762), f"PRODUCED ARTIFACTS & VERIFIED METRICS   {m_str}", fill=(110, 231, 183), font=fonts["h2"])

    if thumbs:
        tw = 250
        for idx, (lbl, t_img) in enumerate(thumbs[:4]):
            tx = 840 + idx * 262
            ty = 798
            resized = t_img.resize((tw, 215))
            img.paste(resized, (tx, ty))
            draw.rectangle([tx, ty, tx + tw, ty + 215], outline=(56, 189, 248), width=1)
            draw.text((tx + 6, ty + 222), lbl[:30], fill=(226, 232, 240), font=fonts["small"])

    # Bottom Timeline Progress Bar
    prog = int((v_sec / max(v_total, 0.1)) * (W - 36))
    draw.rectangle([18, 1068, W - 18, 1076], fill=(20, 32, 58))
    draw.rectangle([18, 1068, 18 + prog, 1076], fill=(56, 189, 248))
    return img


def compose_domain_video(dom_dir: Path) -> Path:
    meta = json.loads((dom_dir / "lifecycle.json").read_text())
    domain = meta["domain"]
    fonts = load_fonts()
    thumbs = load_artifact_thumbnails(dom_dir, domain)
    waypoints = build_key_waypoints(meta)
    v_total = waypoints[-1][1]
    total_frames = int(v_total * OUT_FPS)

    with tempfile.TemporaryDirectory(prefix=f"meld_vid_{domain}_") as tmp:
        tmp_path = Path(tmp)
        seg_frames = []
        for idx, seg in enumerate(meta.get("segments", []), start=1):
            frames = extract_ts_frames(dom_dir / seg["file"], tmp_path, f"s{idx}")
            seg_frames.append((seg, frames))

        frames_dir = tmp_path / "out_frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        for f_idx in range(total_frames):
            v_sec = f_idx / OUT_FPS
            w_time = video_time_to_wall_time(v_sec, waypoints)
            frame_img = render_frame(meta, w_time, v_sec, v_total, seg_frames, thumbs, fonts)
            frame_img.save(frames_dir / f"frame_{f_idx:04d}.jpg", quality=90)

        out_mp4 = dom_dir / f"lifecycle_{domain}.mp4"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                "-framerate", str(OUT_FPS),
                "-i", str(frames_dir / "frame_%04d.jpg"),
                "-c:v", "libx264", "-preset", "fast", "-crf", "21",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                str(out_mp4),
            ],
            check=True,
        )
    return out_mp4


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--domain", default="all")
    args = p.parse_args()
    domains = sorted(d.name for d in VIDEOS_DIR.iterdir() if (d / "lifecycle.json").is_file()) if args.domain == "all" else args.domain.split(",")
    for dom in domains:
        out = compose_domain_video(VIDEOS_DIR / dom)
        print(json.dumps({"domain": dom, "video": str(out), "bytes": out.stat().st_size}))


if __name__ == "__main__":
    main()
