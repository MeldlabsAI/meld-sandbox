# Personal Agent Cloud Workstations: 6 Heavy CPU & GPU Engineering Domains

This example turns a Meld Sandbox environment into an on-demand **Cloud Engineering
& GPU Workstation** controlled by a Personal Agent (from a phone, tablet, or
lightweight laptop) using a **Hybrid API + Live GUI** architecture across **6 domains**:

### Tier 1 — Industrial 3D, Mechanical CAD & Silicon Chip Design
1. **`blender` — Blender 4.0 Cloud 3D Studio**:
   - Live Blender 4.0 GUI on `DISPLAY=:99` (`1280×900`) with an embedded `bpy.app.timers` TCP bridge (`127.0.0.1:9876`), `.glb` glTF 2.0 export, studio render, VLM visual self-critique, and 3-way parallel `fork` lighting exploration.
2. **`cad` — Parametric Industrial CAD & 3D Printing (`OpenSCAD` + `PrusaSlicer`)**:
   - Parametric Raspberry Pi 5 Active Cooling Enclosure in `OpenSCAD`, watertight manifold verification (`trimesh`), real G-code slicing via `PrusaSlicer` CLI, live `OpenSCAD` GUI, and 3-way parallel `fork` DFM wall-thickness/infill sweep.
3. **`eda` — Chip Design RTL-to-GDSII Lab (`Verilator` + `Icarus Verilog` + `Yosys` + `KLayout`)**:
   - Synchronous FIFO-buffered UART transceiver in Verilog, Verilator lint + Icarus Verilog simulation (`waveform.vcd`), Yosys gate-level synthesis, KLayout physical standard-cell placement/routing (`chip.gds` + `layout.png`), live `KLayout` GUI, and 3-way parallel `fork` PPA sweep.

### Tier 2 & GPU-Accelerated — Math Animation, Game Engine & NVIDIA GPU Lab
4. **`manim` — Manim 3Blue1Brown Mathematical & Physics Animation Studio**:
   - Renders Fourier Series Epicycles, Lorenz Strange Attractors, and Quantum Wavepackets into 15fps `.mp4` videos (`manim` + `ffmpeg`) + high-res keyframes, with 3-way parallel `fork` equation rendering.
5. **`godot` — Godot 3.5 Game Engine Studio + Playable HTML5 Web Game**:
   - Generates a complete GDScript space defense game (`Meld Orbital Defense`), runs an automated 60-frame playtest bot inside `godot3` on X11, exports a zero-dependency playable HTML5 Canvas edition (`artifacts/game.html`) for mobile browsers, and forks 3 parallel sandboxes to balance weapon/wave difficulty presets.
6. **`gpu_lab` — NVIDIA datacenter GPU GPU Lab (Custom Triton Kernel + Differentiable 3D Gaussian Splatting)**:
   - Uses opt-in NVIDIA GPU passthrough (`MELD_ENABLE_GPU=1`) inside the sandbox to compile and benchmark a custom **Fused Triton GPU Kernel (`fused_swiglu_kernel`)** achieving **~1,400 GB/s HBM bandwidth (`>2.0x` speedup over PyTorch Eager)**, and runs a **CUDA Differentiable 3D Gaussian Splatting optimizer** (>37 dB PSNR in <2 seconds), with 3-way parallel GPU `fork` hyperparameter exploration.

---

## Quick Start (All 6 Domains End-to-End)

```bash
# Deterministic reference run across all 6 domains + 18 parallel fork sandboxes
python -m examples.workstation.run --domain all --mode reference

# Run only Tier-1 (blender, cad, eda) or Tier-2+GPU (manim, godot, gpu_lab)
python -m examples.workstation.run --domain tier1 --mode reference
python -m examples.workstation.run --domain tier2 --mode reference

# Model-driven Personal Agent (your-model) + VLM visual self-critique (your-vision-model)
export AGENT_CHAT_URL=https://your-provider.example/v1/chat/completions
export AGENT_MODEL=your-model
export AGENT_API_KEY=your-model-key
export AGENT_NATIVE_TOOLS=1
export CUA_MODEL=your-vision-model
python -m examples.workstation.run --domain all --mode agent
```

## Mobile-Friendly Split-View Studio Gateway (`studio.py`)

```bash
python -m examples.workstation.run --domain all --mode reference --state example-results/ws-binding.json --keep
python -m examples.workstation.studio \
  --state example-results/ws-binding.json \
  --store example-results/ws-gateway.json \
  --port 18420 --controller-url http://127.0.0.1:18420
```

## Personal Agent MCP Server (`mcp_tools.py`)

```bash
python -m examples.workstation.mcp_tools --transport stdio
```

Exposed MCP tools: `open_workstation`, `blender_execute_bpy`, `cad_build_and_slice`, `eda_run_rtl_to_gds`, `manim_render_animation`, `godot_build_and_playtest`, `gpu_run_triton_and_gsplat`, `fork_parallel_variants`, `run_preset_showcase`.

## Automated Acceptance Suite

```bash
pytest -q tests/test_workstation.py
python scripts/test-workstation.py --with-model
```
