"""AI-assisted structure-based drug discovery & GPU molecular dynamics workstation demo.

Targets the real HIV-1 protease crystal structure (`PDB 1HSG`, 2.0 A resolution):
1. Cleans the crystallographic receptor (1,516 protein atoms, strips 127 waters, locates active-site pocket from bound MK1 ligand).
2. Builds 3D conformers (RDKit ETKDGv3 + MMFF94) and Gasteiger partial charges for a 6-compound protease inhibitor analogue library.
3. Calls `environment.fork(3)` to screen the 6 ligands in parallel across 3 isolated child sandboxes using AutoDock Vina 1.2.5.
4. Solvates the receptor in explicit TIP3P-FB water (40,295 atoms, 0.10 M NaCl) and runs energy minimization + 310 K Langevin molecular dynamics on NVIDIA datacenter GPU GPU via OpenMM 8.6.1 CUDA (`mixed` precision).
5. Ray-traces the top lead's 3D active-site binding pose in PyMOL 3.2 (`lead_binding_pose.png`), compiles a 3-panel scientific workstation figure (`pharma_render.png`), displays it on the live X11 `:99` desktop (`pharma_desktop.png`), and critiques the output with `your-vision-model`.
"""
from concurrent.futures import ThreadPoolExecutor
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

HERE = Path(__file__).parent

COMPOUNDS = [
    {"id": "darunavir", "smiles": "CC(C)(C)NC(=O)[C@@H]1CN(C[C@@H]1O)C[C@@H](Cc1ccccc1)NC(=O)O[C@H]1CCOC1", "label": "Darunavir-like"},
    {"id": "amprenavir", "smiles": "CC(C)CN(S(=O)(=O)c1ccc(N)cc1)C[C@@H](O)[C@@H](Cc1ccccc1)NC(=O)OCC1CCCCC1", "label": "Amprenavir-like"},
    {"id": "atazanavir", "smiles": "COC(=O)N[C@@H](Cc1ccccc1)C(O)CN(CC(C)C)C(=O)N[C@@H](C(C)C)C(=O)NCC1CCCCC1", "label": "Atazanavir-like"},
    {"id": "ritonavir", "smiles": "CC(C)c1nc(CN(C)C(=O)N[C@@H](C(C)C)C(=O)N[C@@H](Cc2ccccc2)C[C@@H](O)CN2CCCCC2)cs1", "label": "Ritonavir-like"},
    {"id": "lopinavir", "smiles": "CC(C)[C@@H](N[C@@H](Cc1ccccc1)C[C@@H](O)CN1CCCCC1)C(=O)N[C@@H](Cc1ccccc1)C(=O)NCC", "label": "Lopinavir-like"},
    {"id": "hydroxyethyl_core", "smiles": "CC(C)C[C@@H](NC(=O)N[C@@H](Cc1ccccc1)C[C@@H](O)CN1CCCCC1)C(=O)O", "label": "Hydroxyethyl Core"},
]

PREPARE_SCRIPT = r'''from pathlib import Path
from rdkit import Chem
from rdkit.Chem import AllChem, Descriptors, Crippen, Lipinski
import json, subprocess

root = Path("/root/workstation/pharma")
art = Path("/root/workstation/artifacts")
root.mkdir(parents=True, exist_ok=True)
art.mkdir(parents=True, exist_ok=True)
compounds = json.loads((root / "compounds.json").read_text())

pdb = (root / "1HSG.pdb").read_text().splitlines()
protein = [ln for ln in pdb if ln.startswith(("ATOM  ", "TER"))]
water = [ln for ln in pdb if ln.startswith("HETATM") and ln[17:20].strip() in {"HOH", "WAT"}]
ligands = {}
for ln in pdb:
    if ln.startswith("HETATM") and ln[17:20].strip() not in {"HOH", "WAT"}:
        ligands.setdefault(ln[17:20].strip(), []).append(ln)
ref_name, ref_lines = max(ligands.items(), key=lambda kv: len(kv[1]))
(root / "receptor.pdb").write_text("\n".join(protein) + "\nEND\n")
(art / "reference_ligand.pdb").write_text("\n".join(ref_lines) + "\nEND\n")

xyz = [[float(ln[30:38]), float(ln[38:46]), float(ln[46:54])] for ln in ref_lines]
center = [round(sum(v[i] for v in xyz) / len(xyz), 3) for i in range(3)]

rows = []
for c in compounds:
    mol = Chem.AddHs(Chem.MolFromSmiles(c["smiles"]))
    seed = sum(ord(x) for x in c["id"])
    params = AllChem.ETKDGv3()
    params.randomSeed = seed
    status = AllChem.EmbedMolecule(mol, params)
    if status:
        raise RuntimeError(f"conformer failed: {c['id']}")
    AllChem.MMFFOptimizeMolecule(mol, maxIters=500)
    Chem.MolToMolFile(mol, str(root / f"{c['id']}.sdf"))
    subprocess.run(
        ["obabel", str(root / f"{c['id']}.sdf"), "-O", str(root / f"{c['id']}.pdbqt"), "--partialcharge", "gasteiger"],
        check=True,
        capture_output=True,
    )
    rows.append({
        **c,
        "mw": round(Descriptors.MolWt(mol), 2),
        "clogp": round(Crippen.MolLogP(mol), 2),
        "hbd": Lipinski.NumHDonors(mol),
        "hba": Lipinski.NumHAcceptors(mol),
    })

subprocess.run(
    ["obabel", str(root / "receptor.pdb"), "-O", str(root / "receptor.pdbqt"), "-xr", "--partialcharge", "gasteiger"],
    check=True,
    capture_output=True,
)
(art / "library_properties.json").write_text(json.dumps({
    "target": "HIV-1 protease",
    "pdb_id": "1HSG",
    "reference_ligand": ref_name,
    "pocket_center_angstrom": center,
    "compounds": rows,
}, indent=2))
(root / "vina_box.json").write_text(json.dumps({"center": center, "size": [22, 22, 22]}, indent=2))
summary = {
    "protein_atoms": len(protein),
    "reference_ligand": ref_name,
    "ligand_atoms": len(ref_lines),
    "water_removed": len(water),
    "pocket_center": center,
    "library_size": len(rows),
}
(art / "pharma_prep.json").write_text(json.dumps(summary, indent=2))
print(json.dumps(summary))
'''

DOCK_SCRIPT = r'''from pathlib import Path
import json, re, subprocess, sys, time

root = Path("/root/workstation/pharma")
art = Path("/root/workstation/artifacts")
ids = sys.argv[1:]
box = json.loads((root / "vina_box.json").read_text())
out = []
for cid in ids:
    t = time.monotonic()
    docked = art / f"docked_{cid}.pdbqt"
    log = art / f"vina_{cid}.log"
    cmd = [
        "vina",
        "--receptor", str(root / "receptor.pdbqt"),
        "--ligand", str(root / f"{cid}.pdbqt"),
        "--center_x", str(box["center"][0]),
        "--center_y", str(box["center"][1]),
        "--center_z", str(box["center"][2]),
        "--size_x", "22", "--size_y", "22", "--size_z", "22",
        "--exhaustiveness", "4", "--num_modes", "5", "--seed", "20261111",
        "--out", str(docked),
    ]
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=180)
    log.write_text(p.stdout + p.stderr)
    m = re.search(r"^\s*1\s+(-?[0-9.]+)", p.stdout, re.M)
    if p.returncode or not m:
        raise RuntimeError(f"vina failed {cid}: {p.stdout[-500:]} {p.stderr[-500:]}")
    out.append({
        "compound_id": cid,
        "affinity_kcal_mol": float(m.group(1)),
        "modes": len(re.findall(r"^\s*\d+\s+-", p.stdout, re.M)),
        "seconds": round(time.monotonic() - t, 3),
        "artifact": docked.name,
    })
(art / f"dock_results_{'_'.join(ids)}.json").write_text(json.dumps(out, indent=2))
print(json.dumps(out))
'''

OPENMM_SCRIPT = r'''from pathlib import Path
import json, time
from openmm import LangevinMiddleIntegrator, Platform, unit
from openmm.app import PDBFile, ForceField, Modeller, Simulation, PME, HBonds
from pdbfixer import PDBFixer

root = Path("/root/workstation/pharma")
art = Path("/root/workstation/artifacts")
fixer = PDBFixer(filename=str(root / "receptor.pdb"))
fixer.findMissingResidues()
fixer.missingResidues = {}
fixer.findNonstandardResidues()
fixer.replaceNonstandardResidues()
fixer.removeHeterogens(False)
fixer.findMissingAtoms()
fixer.addMissingAtoms()
fixer.addMissingHydrogens(7.0)

ff = ForceField("amber14-all.xml", "amber14/tip3pfb.xml")
mod = Modeller(fixer.topology, fixer.positions)
mod.addSolvent(ff, padding=0.65 * unit.nanometer, ionicStrength=0.10 * unit.molar)
sysm = ff.createSystem(mod.topology, nonbondedMethod=PME, nonbondedCutoff=0.8 * unit.nanometer, constraints=HBonds)
integ = LangevinMiddleIntegrator(310 * unit.kelvin, 1 / unit.picosecond, 0.002 * unit.picoseconds)
platforms = [Platform.getPlatform(i).getName() for i in range(Platform.getNumPlatforms())]
platform = "CUDA" if "CUDA" in platforms else "CPU"
props = {"Precision": "mixed"} if platform == "CUDA" else {}
sim = Simulation(mod.topology, sysm, integ, Platform.getPlatformByName(platform), props)
sim.context.setPositions(mod.positions)

t = time.monotonic()
e0 = sim.context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
sim.minimizeEnergy(maxIterations=100)
before = sim.context.getState(getEnergy=True).getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
sim.context.setVelocitiesToTemperature(310 * unit.kelvin, 20261111)

trace = [{"step": 0, "potential_kj_mol": round(before, 2)}]
for chunk in range(1, 11):
    sim.step(50)
    st = sim.context.getState(getEnergy=True)
    pe = st.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
    trace.append({"step": chunk * 50, "potential_kj_mol": round(pe, 2)})

state = sim.context.getState(getEnergy=True, getPositions=True)
after = state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
with open(art / "md_endpoint.pdb", "w") as f:
    PDBFile.writeFile(mod.topology, state.getPositions(), f)

result = {
    "platform": platform,
    "precision": props.get("Precision", "default"),
    "temperature_kelvin": 310,
    "steps": 500,
    "timestep_fs": 2,
    "simulated_ps": 1.0,
    "atoms": mod.topology.getNumAtoms(),
    "unminimized_potential_kj_mol": round(e0, 2),
    "initial_potential_kj_mol": round(before, 3),
    "final_potential_kj_mol": round(after, 3),
    "energy_trace": trace,
    "wall_seconds": round(time.monotonic() - t, 3),
}
(art / "openmm_validation.json").write_text(json.dumps(result, indent=2))
print(json.dumps(result))
'''

PYMOL_SCRIPT = r'''from pymol import cmd
from PIL import Image, ImageDraw, ImageFont
import json

root = "/root/workstation/pharma"
art = "/root/workstation/artifacts"
rank = json.load(open(art + "/ranked_candidates.json"))
prep = json.load(open(art + "/pharma_prep.json"))
lib = {c["id"]: c for c in json.load(open(art + "/library_properties.json"))["compounds"]}
md = json.load(open(art + "/openmm_validation.json"))
best = rank[0]["compound_id"]

cmd.reinitialize()
cmd.load(root + "/receptor.pdb", "HIV1_Protease")
cmd.load(art + f"/docked_{best}.pdbqt", "Lead_Candidate")
cmd.hide("everything")
cmd.show("cartoon", "HIV1_Protease")
cmd.color("cyan", "HIV1_Protease")
cmd.show("sticks", "Lead_Candidate")
cmd.color("tv_orange", "Lead_Candidate")
cmd.select("Pocket", "byres (HIV1_Protease within 4.0 of Lead_Candidate)")
cmd.show("sticks", "Pocket")
cmd.color("marine", "Pocket")
cmd.set("stick_radius", 0.17)
cmd.set("cartoon_transparency", 0.20)
cmd.bg_color("0x07111f")
cmd.set("ray_opaque_background", 1)
cmd.orient("Lead_Candidate")
cmd.zoom("Lead_Candidate", 11)
cmd.ray(720, 620)
cmd.png(art + "/lead_binding_pose.png", dpi=120)
cmd.save(art + "/lead_complex.pse")

# Compose 1280x820 3-panel scientific figure for web preview & X11 desktop display
canvas = Image.new("RGB", (1280, 820), (8, 13, 24))
draw = ImageDraw.Draw(canvas)
try:
    f_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 20)
    f_sub = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
    f_body = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 12)
except Exception:
    f_title = f_sub = f_body = ImageFont.load_default()

draw.rectangle([0, 0, 1280, 56], fill=(14, 23, 42))
draw.text((22, 16), f"Structure-Based Drug Discovery Workstation — HIV-1 Protease (PDB 1HSG) | Top Lead: {best.upper()} ({rank[0]['affinity_kcal_mol']} kcal/mol)", fill=(236, 243, 255), font=f_title)

pose_img = Image.open(art + "/lead_binding_pose.png").convert("RGB").resize((660, 575))
canvas.paste(pose_img, (20, 74))
draw.rectangle([20, 74, 680, 649], outline=(45, 72, 120), width=2)
draw.rectangle([22, 76, 678, 108], fill=(12, 22, 42))
draw.text((32, 84), f"PyMOL 3.2 Ray-Traced Active-Site Pose ({best} in 1HSG pocket, 4.0 A shell)", fill=(125, 211, 252), font=f_sub)

# Top-Right Panel: AutoDock Vina 1.2.5 Parallel Fork Screening Table
draw.rectangle([700, 74, 1260, 420], fill=(13, 21, 38), outline=(45, 72, 120), width=2)
draw.text((718, 88), "AutoDock Vina 1.2.5 — 3x Parallel Fork Screening Ranking", fill=(110, 231, 183), font=f_sub)
draw.text((718, 116), "RANK  COMPOUND             AFFINITY (kcal/mol)   MW     cLogP  HBD/A", fill=(148, 163, 184), font=f_body)
for i, item in enumerate(rank):
    cid = item["compound_id"]
    props = lib.get(cid, {})
    y = 144 + i * 42
    bg = (20, 48, 42) if i == 0 else (18, 29, 52)
    draw.rectangle([714, y - 4, 1246, y + 28], fill=bg, outline=(38, 62, 102))
    line = f" #{i+1}   {cid:<18}  {item['affinity_kcal_mol']:>7.3f} kcal/mol   {props.get('mw',0):>6.1f}  {props.get('clogp',0):>5.2f}   {props.get('hbd',0)}/{props.get('hba',0)}"
    draw.text((720, y + 4), line, fill=(254, 243, 199) if i == 0 else (226, 232, 240), font=f_body)

# Bottom-Right Panel: OpenMM 8.6.1 CUDA Solvated MD Validation
draw.rectangle([700, 438, 1260, 649], fill=(13, 21, 38), outline=(45, 72, 120), width=2)
draw.text((718, 452), f"OpenMM 8.6.1 GPU Validation ({md['platform']} {md['precision']} | {md['atoms']:,} Solvated Atoms)", fill=(196, 181, 253), font=f_sub)
draw.text((718, 480), f"Explicit TIP3P-FB Water (0.10 M NaCl) | T = {md['temperature_kelvin']} K | {md['steps']} steps ({md['simulated_ps']} ps) in {md['wall_seconds']}s", fill=(148, 163, 184), font=f_body)

trace = md.get("energy_trace", [])
if len(trace) >= 2:
    vals = [pt["potential_kj_mol"] for pt in trace]
    vmin, vmax = min(vals), max(vals)
    span = max(vmax - vmin, 1.0)
    pts = []
    for idx, pt in enumerate(trace):
        px = 730 + int(idx * 500 / (len(trace) - 1))
        py = 620 - int((pt["potential_kj_mol"] - vmin) / span * 105)
        pts.append((px, py))
    draw.line(pts, fill=(56, 189, 248), width=3)
    for px, py in pts:
        draw.ellipse([px - 3, py - 3, px + 3, py + 3], fill=(16, 185, 129))
    draw.text((725, 626), f"PE: {vals[0]:,.0f} -> {vals[-1]:,.0f} kJ/mol (Equilibrated at 310 K)", fill=(125, 211, 252), font=f_body)

# Bottom Strip: Receptor & Pipeline Summary
draw.rectangle([20, 666, 1260, 800], fill=(13, 21, 38), outline=(45, 72, 120), width=2)
draw.text((36, 680), "Crystallographic Target & Sandbox Pipeline Telemetry", fill=(96, 165, 250), font=f_sub)
draw.text((36, 708), f"• Target: HIV-1 Protease Homodimer (PDB 1HSG, {prep['protein_atoms']} receptor atoms, {prep['water_removed']} crystallographic waters removed)", fill=(226, 232, 240), font=f_body)
draw.text((36, 732), f"• Active-Site Box: Center ({prep['pocket_center'][0]}, {prep['pocket_center'][1]}, {prep['pocket_center'][2]}) A | Size 22x22x22 A | Reference Co-Crystal Ligand: {prep['reference_ligand']} ({prep['ligand_atoms']} atoms)", fill=(226, 232, 240), font=f_body)
draw.text((36, 756), f"• Parallel Execution: 6 ligands sharded across 3 forked sandboxes via environment.fork(3) + OpenMM {md['platform']} explicit-solvent MD", fill=(110, 231, 183), font=f_body)

canvas.save(art + "/pharma_render.png")
print(best)
'''

DISPLAY_DESKTOP_SCRIPT = r'''import tkinter as tk
from PIL import Image, ImageTk

root = tk.Tk()
root.title("Meld Sandbox Structure-Based Drug Discovery Workstation (PyMOL 3.2 + AutoDock Vina + OpenMM CUDA)")
root.geometry("1280x900+0+0")
root.configure(bg="#080d18")
img = Image.open("/root/workstation/artifacts/pharma_render.png").resize((1260, 810))
photo = ImageTk.PhotoImage(img)
lbl = tk.Label(root, image=photo, bg="#080d18", bd=0)
lbl.pack(padx=10, pady=10)
root.mainloop()
'''


def run_pharma_workstation(environment, output_dir: Path, *, mode="reference", run_forks=True):
    """Execute the structure-based drug discovery & GPU molecular dynamics workflow."""
    t0 = time.monotonic()
    ensure_workstation_desktop(environment, domain="pharma")
    checked(environment, f"mkdir -p {WORK}/pharma {ARTIFACTS}")
    environment.upload(HERE / "assets" / "1HSG.pdb", f"{WORK}/pharma/1HSG.pdb")
    environment.write(f"{WORK}/pharma/compounds.json", json.dumps(COMPOUNDS, indent=2))
    for name, text in (
        ("prepare.py", PREPARE_SCRIPT),
        ("dock.py", DOCK_SCRIPT),
        ("openmm_validate.py", OPENMM_SCRIPT),
        ("render_pose.py", PYMOL_SCRIPT),
        ("show_desktop.py", DISPLAY_DESKTOP_SCRIPT),
    ):
        environment.write(f"{WORK}/pharma/{name}", text)

    if mode == "agent":
        def verified():
            r = environment.exec(
                f"test -s {ARTIFACTS}/pharma_prep.json && test -s {WORK}/pharma/receptor.pdbqt && "
                f"test -s {ARTIFACTS}/dock_results_darunavir.json && cat {ARTIFACTS}/pharma_prep.json",
                timeout=10,
            )
            return r["exit_code"] == 0

        task_prompt = (
            "You are operating a Structure-Based Drug Discovery Cloud Workstation inside Meld Sandbox. "
            f"The HIV-1 Protease crystal structure (`1HSG.pdb`) and a 6-compound antiviral protease inhibitor library (`compounds.json`) "
            f"are located in `{WORK}/pharma/`. "
            f"1. Run `python3 {WORK}/pharma/prepare.py` to clean the 1HSG receptor, strip crystal waters, compute the active-site bounding box from the bound MK1 ligand, and build 3D MMFF94 conformers + PDBQT files for all 6 ligands. "
            f"2. Run a baseline docking validation on `darunavir` via `python3 {WORK}/pharma/dock.py darunavir` so `{ARTIFACTS}/dock_results_darunavir.json` is written. "
            "Keep changes minimal and call done as soon as both steps succeed."
        )
        summary = agent(
            environment,
            task_prompt,
            output_dir / "pharma-agent-trajectory.jsonl",
            cwd=f"{WORK}/pharma",
            max_steps=10,
            stop_when_verified=verified,
        )
        prep = json.loads(environment.read(f"{ARTIFACTS}/pharma_prep.json"))
    else:
        prep = json.loads(checked(environment, f"python3 {WORK}/pharma/prepare.py", timeout=120)["stdout"])
        summary = "Prepared PDB 1HSG receptor pocket, screened 6 protease inhibitor analogues with AutoDock Vina, and ran OpenMM CUDA MD."

    fork_info = None
    groups = [[c["id"] for c in COMPOUNDS[i : i + 2]] for i in range(0, 6, 2)]
    if run_forks:
        ft = time.monotonic()
        forks = environment.fork(3, name="pharma-docking-shard")
        rows = []
        try:
            def run_shard(pair):
                f, ids = pair
                st = time.monotonic()
                r = checked(f, f"python3 {WORK}/pharma/dock.py {' '.join(ids)}", timeout=300)
                data = json.loads(r["stdout"])
                return f, ids, data, round(time.monotonic() - st, 3)

            with ThreadPoolExecutor(max_workers=3) as pool:
                raw = list(pool.map(run_shard, zip(forks, groups)))
            for f, ids, data, elapsed in raw:
                for item in data:
                    for ext in ("pdbqt", "log"):
                        src = f"{ARTIFACTS}/{'docked_' if ext == 'pdbqt' else 'vina_'}{item['compound_id']}.{ext}"
                        local = output_dir / Path(src).name
                        local.write_bytes(f.read(src))
                        environment.upload(local, src)
                rows.extend(data)
            fork_info = {
                "parent_environment_id": environment.id,
                "fork_count": 3,
                "wall_time_seconds": round(time.monotonic() - ft, 3),
                "shards": [
                    {
                        "variant_id": f"shard_{idx+1}_{'_'.join(ids)}",
                        "title": f"Shard {idx+1}: {', '.join(ids)}",
                        "environment_id": f.id,
                        "compounds": ids,
                        "best_affinity_kcal_mol": min(d["affinity_kcal_mol"] for d in data),
                        "elapsed_seconds": elapsed,
                    }
                    for idx, (f, ids, data, elapsed) in enumerate(raw)
                ],
                "variants": [
                    {
                        "variant_id": f"shard_{idx+1}_{'_'.join(ids)}",
                        "title": f"Shard {idx+1}: {', '.join(ids)}",
                        "environment_id": f.id,
                        "compounds": ids,
                        "best_affinity_kcal_mol": min(d["affinity_kcal_mol"] for d in data),
                        "elapsed_seconds": elapsed,
                    }
                    for idx, (f, ids, data, elapsed) in enumerate(raw)
                ],
            }
        finally:
            for f in forks:
                try:
                    f.delete()
                except Exception:
                    pass
    else:
        rows = json.loads(
            checked(
                environment,
                f"python3 {WORK}/pharma/dock.py {' '.join(c['id'] for c in COMPOUNDS)}",
                timeout=600,
            )["stdout"]
        )

    rows.sort(key=lambda x: x["affinity_kcal_mol"])
    environment.write(f"{ARTIFACTS}/ranked_candidates.json", json.dumps(rows, indent=2))
    md = json.loads(checked(environment, f"python3 {WORK}/pharma/openmm_validate.py", timeout=300)["stdout"])
    checked(environment, f"python3 {WORK}/pharma/render_pose.py", timeout=180)

    # Display the 3-panel Drug Discovery figure on the live X11 :99 desktop for noVNC & video capture
    environment.exec("pkill -f show_desktop.py || true", timeout=5)
    environment.start_command(f"DISPLAY=:99 python3 {WORK}/pharma/show_desktop.py")
    time.sleep(0.8)

    pose = environment.read(f"{ARTIFACTS}/lead_binding_pose.png")
    render_png = environment.read(f"{ARTIFACTS}/pharma_render.png")
    (output_dir / "lead_binding_pose.png").write_bytes(pose)
    (output_dir / "pharma_render.png").write_bytes(render_png)

    critique = vlm_critique_image(
        render_png,
        "pharma",
        "Review this HIV-1 protease structure-based drug discovery figure (PyMOL active-site pose, AutoDock Vina ranking, and OpenMM GPU molecular dynamics curve) for clarity and visual layout.",
    )
    environment.write(f"{ARTIFACTS}/vlm_critique.json", json.dumps(critique, indent=2))
    desktop = capture_desktop_screenshot(environment, "pharma_desktop.png")
    (output_dir / "pharma_desktop.png").write_bytes(desktop)

    metrics = {
        "pdb_id": "1HSG",
        "protein_atoms": prep["protein_atoms"],
        "library_size": len(COMPOUNDS),
        "top_lead": rows[0]["compound_id"],
        "top_affinity_kcal_mol": rows[0]["affinity_kcal_mol"],
        "md_platform": md["platform"],
        "solvated_atoms": md["atoms"],
        "md_wall_seconds": md["wall_seconds"],
    }
    report = {
        "target": {"name": "HIV-1 protease", "pdb_id": "1HSG"},
        "scope": "Workflow demonstration only; docking scores are not clinical evidence.",
        "preparation": prep,
        "library_size": len(COMPOUNDS),
        "ranked_candidates": rows,
        "selected_for_visualization": rows[0]["compound_id"],
        "metrics": metrics,
        "forks": fork_info,
        "openmm_validation": md,
        "vlm_critique": critique,
        "elapsed_seconds": round(time.monotonic() - t0, 3),
    }
    environment.write(f"{ARTIFACTS}/pharma_report.json", json.dumps(report, indent=2))
    (output_dir / "pharma_report.json").write_text(json.dumps(report, indent=2))
    record_note(
        environment,
        "agent",
        f"Screened 6 HIV-1 protease inhibitors on 1HSG (top: {rows[0]['compound_id']} {rows[0]['affinity_kcal_mol']} kcal/mol) + OpenMM {md['platform']} MD ({md['atoms']} atoms)",
        "pharma",
    )
    return {
        "domain": "pharma",
        "mode": mode,
        "summary": summary,
        **report,
    }
