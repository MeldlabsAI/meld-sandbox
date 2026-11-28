#!/usr/bin/env python3
"""Run and assert the four product examples against a real Firecracker API.

    python scripts/test-examples.py --url http://127.0.0.1:3000 --with-model --with-cua

Requires capacity, guest outbound access, and AGENT_* / CUA_* for optional model
runs. Does not start or stop infrastructure. Logs and machine-readable evidence
are saved under a new output directory. No model credentials are written there.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from meldsandbox.sdk import Client  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=os.getenv("MELD_SANDBOX_URL", "http://127.0.0.1:3000"))
    p.add_argument("--output", type=Path, default=ROOT / "example-results" / f"suite-{uuid.uuid4().hex[:10]}")
    p.add_argument("--with-model", action="store_true")
    p.add_argument("--with-cua", action="store_true")
    args = p.parse_args()
    if args.with_model and not all(os.getenv(k) for k in ("AGENT_CHAT_URL", "AGENT_MODEL")):
        p.error("--with-model requires AGENT_CHAT_URL and AGENT_MODEL")
    if args.with_cua and not (os.getenv("CUA_MODEL") or os.getenv("AGENT_MODEL")):
        p.error("--with-cua requires CUA_MODEL or a vision-capable AGENT_MODEL")
    args.output = args.output.resolve()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    steps = []
    passed = False
    key = os.getenv("MELD_SANDBOX_API_KEY", "dev-key")

    def run(name, module, extra=(), expect_success=True):
        destination = args.output / name
        command = [sys.executable, "-u", "-m", module, *extra, "--url", args.url, "--output", str(destination)]
        started = time.monotonic()
        print(f"RUN {name}", flush=True)
        with (args.output / f"{name}.log").open("w") as log:
            result = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        record = {"step": name, "exit_code": result.returncode,
                  "expected_success": expect_success,
                  "seconds": round(time.monotonic() - started, 3)}
        steps.append(record)
        assert (result.returncode == 0) == expect_success, f"{name}: inspect {args.output / (name + '.log')}"
        if (destination / "run.json").exists():
            labels = json.loads((destination / "run.json").read_text())["labels"]
            # Persistent CLI steps intentionally keep their workspace until delete.
            if not name.startswith("persistent-") or name == "persistent-delete":
                assert not client.environments(labels=labels), f"Leaked environments after {name}"
        print(f"PASS {name} ({record['seconds']}s)", flush=True)
        return destination

    with Client(args.url, key, timeout=1800) as client:
        caps = client._request("GET", "/v1/capabilities")
        assert any(r["capabilities"]["backend"] == "firecracker" for r in caps), "Real Firecracker runner required"
        (args.output / "capabilities.json").write_text(json.dumps(caps, indent=2))
        try:
            reference = run("coding-reference", "examples.coding_agent.run", ["--mode", "reference"])
            assert json.loads((reference / "result.json").read_text())["passed"]
            assert json.loads((reference / "before.json").read_text())["exit_code"] != 0
            assert (reference / "model.patch").stat().st_size > 0
            prediction = json.loads((reference / "predictions.jsonl").read_text())
            assert prediction["instance_id"] == "sympy__sympy-20590"
            if args.with_model:
                model = run("coding-model", "examples.coding_agent.run", ["--mode", "agent", "--max-steps", "40"])
                assert json.loads((model / "result.json").read_text())["passed"]
                assert (model / "trajectory.jsonl").stat().st_size > 0
            data = run("data", "examples.data_analysis.run")
            expected = json.loads((data / "summary.json").read_text())
            assert expected["rows"] == 6 and float(expected["total_revenue"]) == 6000
            assert (data / "report.html").stat().st_size > 100
            invalid = args.output / "invalid.csv"
            invalid.write_text("category,revenue\nsoftware,NaN\n")
            run("data-invalid", "examples.data_analysis.run", ["--csv", str(invalid)], expect_success=False)
            if args.with_model:
                generated = run("data-model", "examples.data_analysis.run", ["--agent"])
                actual = json.loads((generated / "summary.json").read_text())
                assert float(actual["total_revenue"]) == 6000
                assert actual["rows"] == 6
                assert {k: float(v) for k, v in actual["by_category"].items()} == {"Software": 3600, "Services": 2400}
                assert (generated / "report.html").stat().st_size > 100
            evaluation = run("evaluation", "examples.evaluation.run")
            records = [json.loads(line) for line in (evaluation / "trajectories.jsonl").read_text().splitlines()]
            assert {r["id"]: (r["status"], r["reward"]) for r in records} == {
                "correct": ("passed", 1), "buggy": ("failed", 0),
                "crash": ("execution_error", 0), "timeout": ("timeout", 0)}
            state = args.output / "personal-binding.json"
            extra = ["demo", "--state", str(state)]
            if args.with_model:
                extra.append("--agent")
            if args.with_cua:
                extra.append("--cua")
            personal = run("personal-desktop", "examples.personal_agent.run", extra)
            result = json.loads((personal / "result.json").read_text())
            for field in ("passed", "pause_resume", "stop_start_files_retained", "human_preview_write",
                          "preview_revoked", "other_workspace_isolated", "other_demo_user_binding_rejected",
                          "cleanup_verified"):
                assert result[field] is True, field
            assert result["browser_after"]["cookie_retained"] and result["browser_after"]["local_storage_retained"]
            assert result["vnc"]["live_gui_navigation_verified"] and result["vnc"]["live_revocation_closed"]
            if args.with_cua:
                assert result["cua_saved_note_verified"]
            for phase in ("seed", "resume"):
                assert (personal / f"browser-{phase}.png").read_bytes().startswith(b"\x89PNG")
            assert not state.exists()
            # Additional real process boundaries for the reusable workspace CLI.
            persistent = args.output / "persistent-binding.json"
            base = ["--state", str(persistent), "--skip-browser"]
            run("persistent-create", "examples.personal_agent.run", ["create", *base])
            run("persistent-wrong-user", "examples.personal_agent.run", ["session", *base, "--user", "other"], False)
            run("persistent-stop", "examples.personal_agent.run", ["stop", *base])
            run("persistent-session", "examples.personal_agent.run", ["session", *base])
            run("persistent-delete", "examples.personal_agent.run", ["delete", *base])
            assert not persistent.exists()
            passed = True
        finally:
            # Recover even when a subprocess was interrupted or an assertion failed.
            for binding in args.output.glob("*-binding.json"):
                labels = json.loads(binding.read_text())["labels"]
                client.delete_by_label(labels)
                binding.unlink()
            (args.output / "suite.json").write_text(json.dumps({"passed": passed, "steps": steps}, indent=2))
    print(f"All example assertions passed. Evidence: {args.output}")


if __name__ == "__main__":
    main()
