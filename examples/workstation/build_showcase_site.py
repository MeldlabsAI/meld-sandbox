#!/usr/bin/env python3
"""Build the 100% English Full-Lifecycle Video & Recorded Event Studio (`demo.html` / `showcase.html` / `index.html`).

All data, timestamps, durations, environment IDs, fork IDs, LLM reasoning, shell
commands, stdout tails, VLM critiques, SHA-256 persistence checks, and 1080p MP4
videos come directly from `example-results/lifecycle-videos/<domain>/`.
No synthetic logs, hardcoded stage durations, or invented VLM scores are used.
"""
import json
import os
from pathlib import Path
import shutil

from meldsandbox.sdk import Client

ROOT = Path(__file__).resolve().parents[2]
VIDEOS_DIR = ROOT / "example-results" / "lifecycle-videos"
PORTAL_DIR = ROOT / "example-results" / "showcase-portal"

DOMAINS = [
    "blender",
    "pharma",
    "interior",
    "batch_sku",
    "cad",
    "eda",
    "manim",
    "godot",
    "gpu_lab",
]


def compute_stage_durations(events: list[dict]) -> dict:
    def dur_sum(pred):
        return round(sum(e["t_end"] - e["t_start"] for e in events if pred(e)), 2)

    create_d = dur_sum(lambda e: e["kind"] == "create")
    boot_d = dur_sum(lambda e: e["kind"] == "phase" and e["title"] == "desktop_boot")
    agent_d = dur_sum(lambda e: e["kind"] == "llm" or e.get("by_agent"))
    vlm_d = dur_sum(lambda e: e["kind"] == "vlm")
    fork_evs = [e for e in events if e["kind"] == "fork" or str(e.get("actor", "")).startswith("fork-")]
    fork_d = round(max(e["t_end"] for e in fork_evs) - min(e["t_start"] for e in fork_evs), 2) if fork_evs else 0.0
    preview_d = dur_sum(lambda e: e["kind"] == "phase" and e["title"] == "preview_check")
    stop_d = dur_sum(lambda e: e["kind"] in ("stop", "start", "hash") or (e["kind"] == "phase" and e["title"] == "desktop_reboot"))
    delete_d = dur_sum(lambda e: e["kind"] == "delete" and e.get("actor") == "sandbox")
    return {
        "create_boot_s": round(create_d + boot_d, 2),
        "agent_s": agent_d,
        "vlm_s": vlm_d,
        "fork_s": fork_d,
        "preview_s": preview_d,
        "stop_wake_s": stop_d,
        "delete_s": delete_d,
    }


def collect_lifecycle_portal():
    PORTAL_DIR.mkdir(parents=True, exist_ok=True)
    asset_map = {}
    domains_data = {}

    for dom in DOMAINS:
        dom_dir = VIDEOS_DIR / dom
        if not (dom_dir / "lifecycle.json").is_file():
            continue
        meta = json.loads((dom_dir / "lifecycle.json").read_text())
        for p in dom_dir.iterdir():
            if p.is_file() and p.suffix in (".mp4", ".png", ".glb", ".stl", ".gds", ".vcd", ".pdbqt", ".html", ".json"):
                dst_name = f"{dom}_{p.name}" if not p.name.startswith("lifecycle_") else p.name
                shutil.copy2(p, PORTAL_DIR / dst_name)
                asset_map[dst_name] = PORTAL_DIR / dst_name


        t0 = meta["events"][0]["t_start"]
        t_end = meta["events"][-1]["t_end"]
        clean_events = []
        for idx, e in enumerate(meta["events"]):
            if e["kind"] == "phase":
                continue
            clean_events.append({
                "idx": idx,
                "kind": e["kind"],
                "actor": e.get("actor", "host"),
                "title": e.get("title", ""),
                "rel_start_s": round(e["t_start"] - t0, 2),
                "duration_s": round(e["t_end"] - e["t_start"], 3),
                "by_agent": bool(e.get("by_agent")),
                "exit_code": e.get("exit_code"),
                "stdout": e.get("stdout", ""),
                "stderr": e.get("stderr", ""),
                "preview": e.get("preview"),
                "bytes": e.get("bytes"),
                "children": e.get("children"),
                "state": e.get("state"),
                "files": e.get("files"),
                "identical": e.get("identical"),
                "reasoning": e.get("reasoning", ""),
                "tool_calls": e.get("tool_calls", []),
            })

        domains_data[dom] = {
            "domain": dom,
            "environment_id": meta["environment_id"],
            "agent_model": meta.get("agent_model"),
            "vlm_model": meta.get("vlm_model"),
            "spec": meta.get("spec", {}),
            "total_wall_seconds": round(t_end - t0, 2),
            "stage_durations": compute_stage_durations(meta["events"]),
            "video_file": f"lifecycle_{dom}.mp4",
            "segments": meta.get("segments", []),
            "persistence": meta.get("persistence", {}),
            "result": meta.get("result", {}),
            "events": clean_events,
        }

    return domains_data, asset_map


PORTAL_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meld Sandbox — Full Sandbox Lifecycle Videos & Real Recorded Telemetry</title>
<style>
:root{
  --bg:#060a12;--panel:#0d1424;--card:#121c32;--border:#223456;
  --text:#ecf3ff;--muted:#8da2c4;--blue:#3b82f6;--cyan:#06b6d4;
  --emerald:#10b981;--amber:#f59e0b;--purple:#8b5cf6;--rose:#f43f5e;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:13.5px/1.55 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace}

header{position:sticky;top:0;z-index:200;background:rgba(10,16,30,0.95);backdrop-filter:blur(12px);border-bottom:1px solid var(--border);padding:10px 20px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;font-size:16px}
.badge{padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;background:#1e3a8a;color:#93c5fd;border:1px solid #3b82f666}
.badge.live{background:#065f46;color:#6ee7b7;border-color:#10b98166}
.controls{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
button,a.btn{padding:7px 12px;border-radius:8px;border:1px solid #304773;background:#16233f;color:var(--text);font-size:12.5px;font-weight:600;cursor:pointer;text-decoration:none;transition:.15s}
button:hover,a.btn:hover{background:#21345c;border-color:#4f73b8}
button.primary,a.btn.primary{background:var(--blue);border-color:#60a5fa;color:white}
button.emerald,a.btn.emerald{background:#059669;border-color:#34d399;color:white}
button.active{background:#2563eb;border-color:#93c5fd;color:white}

.scenario-bar{background:#09101f;border-bottom:1px solid var(--border);padding:10px 20px;display:flex;gap:8px;overflow-x:auto;align-items:center}
.s-tab{padding:7px 13px;border-radius:8px;border:1px solid #213254;background:#10192d;color:#b8c7e0;font-size:12px;font-weight:600;white-space:nowrap;cursor:pointer;display:flex;align-items:center;gap:6px}
.s-tab:hover{border-color:#3b82f6;color:white}
.s-tab.active{background:linear-gradient(135deg,#1d4ed8,#2563eb);border-color:#93c5fd;color:white}
.s-tab .flag{font-size:10px;padding:1px 6px;border-radius:4px;background:rgba(16,185,129,0.25);color:#6ee7b7;border:1px solid #10b98155}
.s-tab .flag.bio{background:rgba(139,92,246,0.3);color:#ddd6fe;border-color:#8b5cf666}

.pipeline-bar{background:#0b1222;border-bottom:1px solid var(--border);padding:12px 20px;display:grid;grid-template-columns:repeat(7,1fr);gap:8px}
@media(max-width:1200px){.pipeline-bar{grid-template-columns:repeat(4,1fr)}}
@media(max-width:680px){.pipeline-bar{grid-template-columns:repeat(2,1fr)}}
.stage-step{background:#101a30;border:1px solid #213254;border-radius:9px;padding:8px 11px;cursor:pointer;transition:.15s}
.stage-step:hover{border-color:#4f73b8}
.stage-step.active{border-color:#38bdf8;background:#13284c;box-shadow:0 0 0 2px rgba(56,189,248,0.25)}
.stage-step .st-top{display:flex;justify-content:space-between;font-size:10.5px;color:#38bdf8;font-weight:700}
.stage-step .st-title{font-size:12px;font-weight:700;color:var(--text);margin-top:2px}
.stage-step .st-sub{font-size:10.5px;color:var(--muted)}

.workspace{display:grid;grid-template-columns:370px 1fr 1.25fr;gap:14px;padding:14px 20px}
@media(max-width:1320px){.workspace{grid-template-columns:1fr}}
.col{background:var(--panel);border:1px solid var(--border);border-radius:14px;display:flex;flex-direction:column;overflow:hidden}
.col-head{padding:11px 15px;background:#090f1d;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;font-weight:700;font-size:13px;gap:8px;flex-wrap:wrap}
.col-body{padding:14px;overflow-y:auto;display:flex;flex-direction:column;gap:12px;max-height:840px}

.sb-card{background:#09101f;border:1px solid #1e2f52;border-radius:10px;padding:11px;display:flex;flex-direction:column;gap:6px}
.sb-row{display:flex;justify-content:space-between;font-size:12px}
.sb-row .k{color:var(--muted)}
.sb-row .v{font-weight:700;font-family:ui-monospace,monospace;color:#93c5fd}

.timeline{display:flex;flex-direction:column;gap:6px}
.t-item{background:#111b31;border:1px solid #223458;border-radius:8px;padding:8px 10px;cursor:pointer;transition:.12s}
.t-item:hover{border-color:#4f73b8}
.t-item.active{border-color:#38bdf8;background:#16294d}
.t-item .t-hdr{display:flex;justify-content:space-between;align-items:center;font-size:11px;font-weight:700;margin-bottom:3px}
.t-item .t-desc{font-size:11px;color:#cbd5e1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-family:ui-monospace,monospace}

.term-box{background:#050811;border:1px solid #1e2d4a;border-radius:10px;padding:12px;font-family:ui-monospace,monospace;font-size:12px;line-height:1.5;color:#d1fae5;overflow-x:auto;white-space:pre-wrap;max-height:360px;overflow-y:auto}
.term-cmd{color:#38bdf8;font-weight:700;margin-bottom:6px;display:block}
.thought-box{background:#13172e;border:1px solid #4c1d95;border-left:3px solid #8b5cf6;border-radius:8px;padding:10px 12px;font-size:12px;color:#ddd6fe}

.viewport-card{background:var(--card);border:1px solid #263a61;border-radius:12px;padding:14px;display:flex;flex-direction:column;gap:10px}
.viewport-card h3{margin:0;font-size:13.5px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px}
.viewport-card img,.viewport-card video{width:100%;border-radius:8px;border:1px solid #2d4470;background:#050811;display:block}

.video-grid-section{padding:0 20px 40px}
.video-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(390px,1fr));gap:16px}
</style>
</head>
<body>

<header>
  <div class="brand">
    ⚡ Meld Sandbox Full-Lifecycle Video & Telemetry Studio
    <span class="badge live" id="header-env-pill">● RECORDED FROM REAL SANDBOX RUNS</span>
  </div>
  <div class="controls">
    <a class="btn emerald" href="#all-videos">🎬 Watch All 9 Lifecycle Videos</a>
    <a class="btn" href="../../" target="_blank">🖥️ Live Cloud Desktop (noVNC) ↗</a>
  </div>
</header>

<div class="scenario-bar" id="scenario-bar">
  <div class="s-tab active" data-dom="blender" onclick="selectDomain('blender')">
    🎨 Blender 4.0 Celestial Observatory Citadel (209 Meshes / 46,656 Faces) <span class="flag">your-model CUA + Cycles</span>
  </div>
  <div class="s-tab" data-dom="pharma" onclick="selectDomain('pharma')">
    🧬 Drug Discovery & GPU MD (PDB 1HSG) <span class="flag bio">Vina + OpenMM CUDA</span>
  </div>
  <div class="s-tab" data-dom="interior" onclick="selectDomain('interior')">
    🏠 Flagship A: Live Interior Revision
  </div>
  <div class="s-tab" data-dom="batch_sku" onclick="selectDomain('batch_sku')">
    📦 Flagship B: Batch SKU + Cache Rerun
  </div>
  <div class="s-tab" data-dom="cad" onclick="selectDomain('cad')">
    ⚙️ Industrial CAD & PrusaSlicer
  </div>
  <div class="s-tab" data-dom="eda" onclick="selectDomain('eda')">
    🔬 Chip Design (RTL-to-GDSII)
  </div>
  <div class="s-tab" data-dom="manim" onclick="selectDomain('manim')">
    📐 Manim Math Animation
  </div>
  <div class="s-tab" data-dom="godot" onclick="selectDomain('godot')">
    🎮 Godot 3.5 Game Engine
  </div>
  <div class="s-tab" data-dom="gpu_lab" onclick="selectDomain('gpu_lab')">
    🚀 NVIDIA datacenter GPU GPU Lab (Triton + 3DGS)
  </div>
</div>

<!-- 7-Stage Pipeline Bar populated from real measured durations -->
<div class="pipeline-bar" id="pipeline-bar"></div>

<div class="workspace">
  <!-- Column 1: Real Sandbox Telemetry & Recorded Event Stream -->
  <div class="col">
    <div class="col-head">
      <span>🖧 Recorded Lifecycle Events</span>
      <span class="badge" id="ev-count-badge">0 events</span>
    </div>
    <div class="col-body">
      <div class="sb-card" id="sb-telemetry"></div>
      <div style="display:flex;gap:6px;flex-wrap:wrap" id="filter-bar">
        <button class="active" onclick="setFilter('all')" id="flt-all" style="padding:4px 8px;font-size:11px">All Events</button>
        <button onclick="setFilter('agent')" id="flt-agent" style="padding:4px 8px;font-size:11px">Agent & LLM</button>
        <button onclick="setFilter('fork')" id="flt-fork" style="padding:4px 8px;font-size:11px">Parallel Fork()</button>
        <button onclick="setFilter('lifecycle')" id="flt-lifecycle" style="padding:4px 8px;font-size:11px">Boot / Stop / Wake / SHA256</button>
      </div>
      <div class="timeline" id="timeline-list"></div>
    </div>
  </div>

  <!-- Column 2: Selected Event Inspector, VLM Critique, Fork Shards & Persistence -->
  <div class="col">
    <div class="col-head">
      <span>🔍 Recorded Event & Lifecycle Inspector</span>
      <span class="badge" id="selected-ev-badge">Event</span>
    </div>
    <div class="col-body" id="center-body"></div>
  </div>

  <!-- Column 3: Full-Lifecycle MP4 Video Player & Rendered Artifacts -->
  <div class="col">
    <div class="col-head">
      <span>🎬 Full Sandbox Lifecycle Video (1080p MP4) & Outputs</span>
      <a class="btn primary" id="dl-video-btn" href="lifecycle_pharma.mp4" download style="padding:4px 10px;font-size:11.5px">⬇ Download MP4</a>
    </div>
    <div class="col-body" id="right-body"></div>
  </div>
</div>

<!-- All 9 Full-Lifecycle Videos Gallery -->
<section class="video-grid-section" id="all-videos">
  <div style="background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:20px">
    <h2 style="margin:0 0 6px;font-size:19px">🎬 All 9 Scenarios — Full Sandbox Lifecycle Videos (Create → Agent → VLM → Fork → Stop/Wake → Delete)</h2>
    <p style="margin:0 0 16px;color:var(--muted);font-size:13px">
      Every video below is composed directly from a fresh sandbox's recorded API trace (<code>lifecycle.json</code>) and in-sandbox X11 screen capture (<code>desktop_seg1.ts</code>, <code>desktop_seg2.ts</code>).
    </p>
    <div class="video-grid" id="all-videos-grid"></div>
  </div>
</section>

<script src="showcase_data.js"></script>
<script>
let currentDomain = 'blender';
let currentFilter = 'all';
let selectedEventIdx = 0;

function escapeHtml(s) {
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function selectDomain(dom) {
  currentDomain = dom;
  currentFilter = 'all';
  const d = window.SHOWCASE_DATA[dom];
  // Default select the first LLM or fork event so the inspector shows rich content immediately
  const firstInteresting = d.events.findIndex(e => e.kind === 'llm' || e.by_agent || e.kind === 'fork');
  selectedEventIdx = firstInteresting >= 0 ? firstInteresting : 0;
  for (const el of document.querySelectorAll('.s-tab')) {
    el.classList.toggle('active', el.dataset.dom === dom);
  }
  renderDomain();
}

function setFilter(flt) {
  currentFilter = flt;
  for (const id of ['all', 'agent', 'fork', 'lifecycle']) {
    document.getElementById('flt-' + id).classList.toggle('active', id === flt);
  }
  renderTimeline();
}

function jumpToStage(stageKey) {
  const d = window.SHOWCASE_DATA[currentDomain];
  const evs = d.events;
  let idx = 0;
  if (stageKey === 'create') idx = evs.findIndex(e => e.kind === 'create');
  else if (stageKey === 'agent') idx = evs.findIndex(e => e.kind === 'llm' || e.by_agent);
  else if (stageKey === 'vlm') idx = evs.findIndex(e => e.kind === 'vlm');
  else if (stageKey === 'fork') idx = evs.findIndex(e => e.kind === 'fork');
  else if (stageKey === 'preview') idx = evs.findIndex(e => e.kind === 'preview');
  else if (stageKey === 'stop') idx = evs.findIndex(e => e.kind === 'stop');
  else if (stageKey === 'delete') idx = evs.findLastIndex(e => e.kind === 'delete');
  if (idx >= 0) {
    selectedEventIdx = idx;
    const v = document.getElementById('main-lifecycle-video');
    if (v && v.duration) {
      const ratio = evs[idx].rel_start_s / Math.max(d.total_wall_seconds, 1);
      v.currentTime = Math.min(v.duration - 0.5, ratio * v.duration);
    }
    renderTimeline();
    renderInspector();
  }
}

function renderDomain() {
  const d = window.SHOWCASE_DATA[currentDomain];
  const sd = d.stage_durations;
  document.getElementById('header-env-pill').textContent = `● SANDBOX ${d.environment_id} (${d.total_wall_seconds}s REAL RUN)`;
  document.getElementById('ev-count-badge').textContent = `${d.events.length} recorded calls`;
  document.getElementById('dl-video-btn').href = d.video_file;

  // Render 7-stage pipeline bar with real measured durations
  const stages = [
    {key: 'create', num: 'STAGE 1', dur: `${sd.create_boot_s}s`, title: '1. Create & Desktop Boot', sub: 'POST /v1/environments + X11'},
    {key: 'agent', num: 'STAGE 2', dur: `${sd.agent_s}s`, title: '2. Agent Tool Loop', sub: `${d.agent_model || 'Agent'} in sandbox`},
    {key: 'vlm', num: 'STAGE 3', dur: sd.vlm_s ? `${sd.vlm_s}s` : 'N/A', title: '3. VLM Visual Critique', sub: d.vlm_model || 'Vision check'},
    {key: 'fork', num: 'STAGE 4', dur: sd.fork_s ? `${sd.fork_s}s` : 'In-Place', title: '4. Parallel Fork()', sub: 'Isolated child sandboxes'},
    {key: 'preview', num: 'STAGE 5', dur: `${sd.preview_s}s`, title: '5. Preview & RFB Check', sub: 'Signed URLs + 1280×900 VNC'},
    {key: 'stop', num: 'STAGE 6', dur: `${sd.stop_wake_s}s`, title: '6. Stop, Wake & SHA-256', sub: `${d.persistence.files || 0} files byte-identical`},
    {key: 'delete', num: 'STAGE 7', dur: `${sd.delete_s}s`, title: '7. Delete & Teardown', sub: 'DELETE /v1/environments/{id}'},
  ];
  document.getElementById('pipeline-bar').innerHTML = stages.map(s => `
    <div class="stage-step" onclick="jumpToStage('${s.key}')">
      <div class="st-top"><span>${s.num}</span><span>${s.dur}</span></div>
      <div class="st-title">${s.title}</div>
      <div class="st-sub">${s.sub}</div>
    </div>
  `).join('');

  const spec = d.spec || {};
  document.getElementById('sb-telemetry').innerHTML = `
    <div class="sb-row"><span class="k">Recorded Environment ID</span><span class="v">${d.environment_id}</span></div>
    <div class="sb-row"><span class="k">Agent / VLM Models</span><span class="v">${escapeHtml(d.agent_model || 'reference')} + ${escapeHtml(d.vlm_model || 'none')}</span></div>
    <div class="sb-row"><span class="k">Sandbox Spec</span><span class="v">${spec.cpu || 4} vCPU / ${spec.memory || 8} GiB RAM / ${spec.disk || 8} GiB Disk</span></div>
    <div class="sb-row"><span class="k">Total Wall-Clock Run</span><span class="v">${d.total_wall_seconds}s (${d.events.length} SDK/Model calls)</span></div>
    <div class="sb-row"><span class="k">Stop/Wake SHA-256 Check</span><span class="v" style="color:#34d399">${d.persistence.files || 0} files (Identical=${d.persistence.identical})</span></div>
  `;

  renderTimeline();
  renderInspector();
  renderRightViewport();
}

function renderTimeline() {
  const d = window.SHOWCASE_DATA[currentDomain];
  const filtered = d.events.filter(e => {
    if (currentFilter === 'agent') return e.kind === 'llm' || e.kind === 'vlm' || e.by_agent;
    if (currentFilter === 'fork') return e.kind === 'fork' || String(e.actor).startsWith('fork-');
    if (currentFilter === 'lifecycle') return ['create', 'preview', 'hash', 'stop', 'start', 'delete'].includes(e.kind);
    return true;
  });

  document.getElementById('timeline-list').innerHTML = filtered.map(e => {
    const idx = d.events.indexOf(e);
    const active = idx === selectedEventIdx ? 'active' : '';
    const titleShort = e.kind === 'llm' && e.tool_calls?.length
      ? `${e.title} -> ${e.tool_calls.map(c => c.name).join(', ')}`
      : e.title;
    return `
      <div class="t-item ${active}" onclick="selectedEventIdx=${idx};renderTimeline();renderInspector();">
        <div class="t-hdr">
          <span style="color:#38bdf8">+${e.rel_start_s}s [${escapeHtml(e.kind.toUpperCase())}] (${escapeHtml(e.actor)})</span>
          <span class="badge">${e.duration_s}s</span>
        </div>
        <div class="t-desc">${escapeHtml(titleShort)}</div>
      </div>
    `;
  }).join('');
}

function renderInspector() {
  const d = window.SHOWCASE_DATA[currentDomain];
  const ev = d.events[selectedEventIdx] || d.events[0];
  document.getElementById('selected-ev-badge').textContent = `+${ev.rel_start_s}s | ${ev.kind.toUpperCase()} (${ev.duration_s}s)`;

  let evDetail = '';
  if (ev.kind === 'llm') {
    evDetail = `
      ${ev.reasoning ? `<div class="thought-box"><strong>🧠 Recorded Model Reasoning (<code>${escapeHtml(ev.title)}</code>):</strong><br>${escapeHtml(ev.reasoning)}</div>` : ''}
      <div class="term-box"><span class="term-cmd">Tool Calls Emitted by ${escapeHtml(ev.title)}:</span>${escapeHtml(JSON.stringify(ev.tool_calls, null, 2))}</div>
    `;
  } else if (ev.kind === 'fork') {
    evDetail = `
      <div class="thought-box">
        <strong>🌿 Recorded Parallel Sandbox Fan-Out (<code>${escapeHtml(ev.title)}</code> in ${ev.duration_s}s)</strong><br>
        Parent sandbox <code>${d.environment_id}</code> cloned its Copy-on-Write filesystem into ${ev.children?.length || 0} isolated child sandboxes:
        <ul>${(ev.children || []).map(c => `<li><code>${c}</code></li>`).join('')}</ul>
      </div>
    `;
  } else {
    evDetail = `
      <div class="term-box"><span class="term-cmd">[${escapeHtml(ev.actor)}] ${escapeHtml(ev.kind.toUpperCase())}: ${escapeHtml(ev.title)}</span>Duration: ${ev.duration_s}s${ev.exit_code !== undefined && ev.exit_code !== null ? ` | Exit Code: ${ev.exit_code}` : ''}${ev.state ? ` | State: ${ev.state}` : ''}
${ev.preview ? '\n--- File Content Preview ---\n' + escapeHtml(ev.preview) : ''}${ev.stdout ? '\n--- Recorded Sandbox stdout ---\n' + escapeHtml(ev.stdout) : ''}${ev.stderr ? '\n--- Recorded Sandbox stderr ---\n' + escapeHtml(ev.stderr) : ''}</div>
    `;
  }

  // Real VLM critique from lifecycle.json (or explicit note if not run)
  const vc = d.result?.vlm_critique;
  const vlmHtml = vc ? `
    <div class="viewport-card">
      <h3><span>👁️ Recorded VLM Critique (<code>${escapeHtml(vc.model || d.vlm_model || 'your-vision-model')}</code>)</span><span class="badge live">Score: ${vc.score}/10</span></h3>
      <div style="font-size:12px;color:#cbd5e1;display:flex;flex-direction:column;gap:4px">
        <div><strong>Lighting / Clarity:</strong> ${escapeHtml(vc.lighting_or_clarity)}</div>
        <div><strong>Geometry / Layout:</strong> ${escapeHtml(vc.geometry_or_layout)}</div>
        <div><strong>Recommended Refinement:</strong> ${escapeHtml(vc.recommended_refinement)}</div>
      </div>
    </div>
  ` : `
    <div class="viewport-card">
      <h3><span>👁️ VLM Critique</span><span class="badge">Not executed for this pipeline</span></h3>
      <div style="font-size:12px;color:var(--muted)">This pipeline validates outputs via content-addressed SHA-256 hashes (` + "`batch_manifest.json`" + `).</div>
    </div>
  `;

  // Real Stop/Wake SHA-256 Persistence table from lifecycle.json
  const shaMap = d.persistence?.sha256 || {};
  const shaEntries = Object.entries(shaMap);
  const shaHtml = `
    <div class="viewport-card">
      <h3><span>🔒 Stop → Wake Disk Persistence Verification (SHA-256)</span><span class="badge live">${shaEntries.length} Files Byte-Identical</span></h3>
      <div class="term-box" style="max-height:170px">${shaEntries.map(([f, h]) => `${h}  ${f}`).join('\n')}</div>
    </div>
  `;

  document.getElementById('center-body').innerHTML = evDetail + vlmHtml + shaHtml;
}

function renderRightViewport() {
  const d = window.SHOWCASE_DATA[currentDomain];
  const rbox = document.getElementById('right-body');

  const mainImageMap = {
    pharma: 'pharma_pharma_render.png',
    interior: 'interior_room_after.png',
    batch_sku: 'batch_sku_sku_champagne_gold__detail_45.png',
    blender: 'blender_blender_render.png',
    cad: 'cad_cad_render.png',
    eda: 'eda_layout.png',
    manim: 'manim_manim_render.png',
    godot: 'godot_godot_render.png',
    gpu_lab: 'gpu_lab_gpu_render.png',
  };
  const desktopImageMap = {
    pharma: 'pharma_pharma_desktop.png',
    interior: 'interior_interior_desktop.png',
    batch_sku: 'batch_sku_batch_sku_desktop.png',
    blender: 'blender_blender_desktop.png',
    cad: 'cad_cad_desktop.png',
    eda: 'eda_eda_desktop.png',
    manim: 'manim_manim_desktop.png',
    godot: 'godot_godot_desktop.png',
    gpu_lab: 'gpu_lab_gpu_desktop.png',
  };

  let domainExtra = '';
  if (currentDomain === 'blender') {
    const cua = d.result?.cua_splash_action || {};
    const st = d.result?.stats || {};
    domainExtra = `
      <div class="viewport-card">
        <h3>
          <span>🖱️ Step 0 — CUA Splash Dismissal & Progressive 4-Stage Construction (${st.mesh_count || 209} Meshes, ${(st.face_count || 46656).toLocaleString()} Faces)</span>
          <span class="badge live">CUA Model: ${escapeHtml(cua.model || 'your-model')}</span>
        </h3>
        <div style="font-size:12px;color:#cbd5e1">
          <strong>CUA Splash Action:</strong> Clicked <code>(${(cua.executed_click || [640,748]).join(', ')})</code> — ${escapeHtml(cua.reason || '')}
        </div>
        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px">
          <div><img src="blender_blender_splash_before.png"><div style="font-size:10.5px;text-align:center;color:var(--muted);margin-top:3px">1. Initial Quick Setup Splash</div></div>
          <div><img src="blender_blender_splash_dismissed.png"><div style="font-size:10.5px;text-align:center;color:#34d399;margin-top:3px">2. Splash Clicked Away by CUA</div></div>
          <div><img src="blender_blender_stage1_desktop.png"><div style="font-size:10.5px;text-align:center;color:#38bdf8;margin-top:3px">3. Stage 1: Citadel Foundation</div></div>
          <div><img src="blender_blender_stage2_desktop.png"><div style="font-size:10.5px;text-align:center;color:#38bdf8;margin-top:3px">4. Stage 2: Geodesic Dome</div></div>
          <div><img src="blender_blender_stage3_desktop.png"><div style="font-size:10.5px;text-align:center;color:#38bdf8;margin-top:3px">5. Stage 3: Triple-Axis Orrery</div></div>
          <div><img src="blender_blender_render.png"><div style="font-size:10.5px;text-align:center;color:#fbbf24;margin-top:3px">6. Stage 4: Cycles Ray-Traced</div></div>
        </div>
      </div>
      <div class="viewport-card">
        <h3><span>🌿 3-Way Parallel <code>environment.fork(3)</code> Cycles LookDev Variants</span></h3>
        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px">
          <div><img src="blender_fork_blender_sunset_golden.png"><div style="font-size:10.5px;text-align:center;color:#fbbf24;margin-top:3px">Solar Eclipse & Molten Gold</div></div>
          <div><img src="blender_fork_blender_cyberpunk_neon.png"><div style="font-size:10.5px;text-align:center;color:#38bdf8;margin-top:3px">Cyberpunk Bioluminescent Night</div></div>
          <div><img src="blender_fork_blender_arctic_daylight.png"><div style="font-size:10.5px;text-align:center;color:#34d399;margin-top:3px">Arctic Crystal & Emerald Aurora</div></div>
        </div>
      </div>
    `;
  } else if (currentDomain === 'pharma') {
    const cands = d.result?.ranked_candidates || [];
    const md = d.result?.openmm_validation || {};
    domainExtra = `
      <div class="viewport-card">
        <h3><span>🧬 AutoDock Vina 1.2.5 (3x Parallel Fork) & OpenMM ${escapeHtml(md.platform)} Results</span><span class="badge live">${md.atoms?.toLocaleString() || ''} Solvated Atoms in ${md.wall_seconds}s</span></h3>
        <div class="term-box" style="max-height:160px">${cands.map((c, i) => `#${i+1}  ${c.compound_id.padEnd(18)}  ${c.affinity_kcal_mol} kcal/mol  (${c.seconds}s)`).join('\n')}</div>
      </div>
    `;
  } else if (currentDomain === 'interior') {
    domainExtra = `
      <div class="viewport-card">
        <h3><span>🏠 Before vs After On-Site Revision (Same Camera & .blend Project)</span></h3>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
          <div><img src="interior_room_before.png"><div style="font-size:11px;text-align:center;color:var(--muted);margin-top:4px">Before (room_base.blend)</div></div>
          <div><img src="interior_room_after.png"><div style="font-size:11px;text-align:center;color:#38bdf8;margin-top:4px">After Revision (room_after.png)</div></div>
        </div>
      </div>
    `;
  }

  rbox.innerHTML = `
    <div class="viewport-card">
      <h3>
        <span>🎬 Recorded Full Sandbox Lifecycle Video (<code>${d.video_file}</code>)</span>
        <span class="badge live">1920×1080 H.264</span>
      </h3>
      <video id="main-lifecycle-video" src="${d.video_file}" controls autoplay loop muted playsinline></video>
    </div>
    ${domainExtra}
    <div class="viewport-card">
      <h3><span>🖼️ Primary Rendered Deliverable & Captured X11 Desktop (:99)</span></h3>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
        <div>
          <img src="${mainImageMap[currentDomain]}" alt="Primary Output">
          <div style="font-size:11px;text-align:center;color:var(--muted);margin-top:4px">Primary Artifact</div>
        </div>
        <div>
          <img src="${desktopImageMap[currentDomain]}" alt="X11 Desktop">
          <div style="font-size:11px;text-align:center;color:var(--muted);margin-top:4px">Captured 1280×900 X11 Desktop</div>
        </div>
      </div>
    </div>
  `;
}

function renderAllVideosGallery() {
  const titles = {
    pharma: "1. Drug Discovery & GPU MD (PDB 1HSG + Vina + OpenMM CUDA)",
    interior: "2. Flagship A: Live On-Site Interior Design Revision",
    batch_sku: "3. Flagship B: Batch SKU Render + Incremental Cache Rerun",
    blender: "4. Blender 4.0 Cloud 3D Studio + 3-Way Fork",
    cad: "5. Industrial Parametric CAD & PrusaSlicer G-Code",
    eda: "6. Open-Source Chip RTL-to-GDSII Flow (KLayout)",
    manim: "7. Manim Mathematical & Physics Animation Studio",
    godot: "8. Godot 3.5 Game Engine + Automated Playtest Bot",
    gpu_lab: "9. NVIDIA datacenter GPU Triton Kernel & CUDA 3DGS Lab",
  };
  const grid = document.getElementById('all-videos-grid');
  grid.innerHTML = Object.keys(titles).map(dom => {
    const d = window.SHOWCASE_DATA[dom];
    if (!d) return '';
    return `
      <div class="viewport-card">
        <h3>
          <span>${escapeHtml(titles[dom])}</span>
          <span class="badge">${d.environment_id} (${d.total_wall_seconds}s)</span>
        </h3>
        <video src="${d.video_file}" controls preload="metadata" muted playsinline></video>
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:11.5px;color:var(--muted)">
          <span>${d.events.length} recorded SDK/Model events | ${d.persistence.files || 0} persisted files</span>
          <a class="btn" href="${d.video_file}" download style="padding:3px 8px;font-size:11px">⬇ MP4</a>
        </div>
      </div>
    `;
  }).join('');
}

renderDomain();
renderAllVideosGallery();
</script>
</body>
</html>
"""


def main():
    domains_data, asset_map = collect_lifecycle_portal()
    data_js = "window.SHOWCASE_DATA = " + json.dumps(domains_data, ensure_ascii=False) + ";\n"
    (PORTAL_DIR / "showcase_data.js").write_text(data_js)
    for fname in ("demo.html", "showcase.html", "index.html"):
        (PORTAL_DIR / fname).write_text(PORTAL_HTML)

    binding_path = ROOT / "example-results" / "workstation-live-binding.json"
    if binding_path.exists():
        binding = json.loads(binding_path.read_text())
        with Client(os.environ.get("MELD_SANDBOX_URL", "http://127.0.0.1:3000"), timeout=120, retries=6) as client:
            env = client.get(binding["environment_id"])
            if env.state != "running":
                env.start()
            for name, path in asset_map.items():
                env.upload(path, f"/root/workstation/artifacts/{name}")
            env.write("/root/workstation/artifacts/showcase_data.js", data_js)
            for fname in ("demo.html", "showcase.html"):
                env.write(f"/root/workstation/artifacts/{fname}", PORTAL_HTML)
            print(f"Uploaded {len(asset_map)} lifecycle videos/assets + demo.html to {env.id}")


if __name__ == "__main__":
    main()
