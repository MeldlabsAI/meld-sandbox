"""python -m examples.coding_agent.run --mode agent|reference"""
import json
import os
from pathlib import Path
import shlex

from examples.common import agent, checked, cleanup, connect, parser, run_labels, save

HERE = Path(__file__).parent
WORK = "/root/work/repo"
PYTHON = "/root/work/venv/bin/python"
REGRESSION = f"{PYTHON} /root/work/reproduce.py"
TESTS = (f"PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {PYTHON} -m pytest -o addopts='' "
         "sympy/core/tests/test_basic.py -q")


def prepare(environment, case):
    checked(environment, "mkdir -p /root/work/repo && git init /root/work/repo")
    checked(environment, f"git remote add origin https://github.com/{case['repo']}.git && "
                         f"git fetch --depth=1 origin {shlex.quote(case['base_commit'])} && "
                         "git checkout --detach FETCH_HEAD", cwd=WORK, timeout=600)
    checked(environment, "(python3 -m venv /root/work/venv || "
                         "(apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv "
                         "&& python3 -m venv /root/work/venv)) && "
                         f"{PYTHON} -m pip install setuptools==75.8.0 mpmath==1.3.0 pytest==8.3.5", timeout=600)
    environment.upload(HERE / "reproduce.py", "/root/work/reproduce.py")


def export_patch(environment):
    # Include newly created files as well as edits to tracked files. Resetting
    # the index first also handles agents which stage their changes.
    checked(environment, "git reset --mixed HEAD && git add -N .", cwd=WORK)
    return checked(environment, "git diff --binary HEAD", cwd=WORK)["stdout"]


def main():
    p = parser("Fix a pinned SWE-bench Verified SymPy issue in a Meld sandbox")
    p.add_argument("--mode", choices=["agent", "reference"], default="agent",
                   help="reference replays the dataset gold patch; it is not a model result")
    p.add_argument("--max-steps", type=int, default=40)
    args = p.parse_args()
    if args.mode == "agent" and not all(os.getenv(k) for k in ("AGENT_CHAT_URL", "AGENT_MODEL")):
        p.error("Agent mode requires AGENT_CHAT_URL and AGENT_MODEL; use --mode reference for an infrastructure demo")
    if args.max_steps < 1:
        p.error("max-steps must be positive")
    case = json.loads((HERE / "case.json").read_text())
    labels = run_labels("coding-agent")
    report = {"instance_id": case["instance_id"], "base_commit": case["base_commit"],
              "mode": args.mode, "validation": "focused smoke tests, not official SWE-bench grading"}
    with connect(args) as client:
        save(args.output / "run.json", {"labels": labels})
        try:
            e = client.create(name=case["instance_id"], image=args.image, labels=labels,
                              cpu=2, memory=2, disk=8, idle_timeout=1800)
            prepare(e, case)
            # Explicit PYTHONPATH is needed because reproduce.py is outside repo.
            regression = f"PYTHONPATH={WORK} {REGRESSION}"
            baseline = e.exec(regression, cwd=WORK, timeout=60)
            save(args.output / "before.json", baseline)
            if baseline["exit_code"] == 0 or "unexpectedly has __dict__" not in baseline["stderr"]:
                raise RuntimeError("Expected issue-specific failure was not reproduced; inspect before.json")
            # Require existing tests to pass before changes, so dependency/setup
            # failures are not confused with the target regression.
            save(args.output / "baseline-tests.json", checked(e, TESTS, cwd=WORK))
            if args.mode == "reference":
                e.upload(HERE / "reference.patch", "/root/work/reference.patch")
                checked(e, "git apply /root/work/reference.patch", cwd=WORK)
                report["agent_summary"] = "Dataset gold patch replay; no model was called."
            else:
                class CodingTools:
                    def exec(self, command, **kwargs):
                        return e.exec(command, env={"PATH": "/root/work/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                                                    "PYTHONPATH": WORK}, **kwargs)

                    def write(self, path, content):
                        return e.write(path, content)

                def candidate_ready():
                    if e.exec("git diff --quiet HEAD", cwd=WORK)["exit_code"] == 0:
                        return False
                    reproduction = e.exec(regression, cwd=WORK, timeout=60)
                    if reproduction["exit_code"] or reproduction.get("timed_out"):
                        return False
                    tests = e.exec(TESTS, cwd=WORK, timeout=300)
                    if tests["exit_code"] or tests.get("timed_out"):
                        return False
                    save(args.output / "agent-checks.json", {"regression": reproduction, "tests": tests})
                    return True

                report["agent_summary"] = agent(
                    CodingTools(), f"Fix this issue in {WORK}:\n{case['problem_statement']}\n"
                    f"Use {PYTHON} for Python. Verify with: {regression}\n{TESTS}\n"
                    "Use Python introspection to inspect the class hierarchy and each base class's slots, then read focused source files. "
                    "Do not change tests, create commits, or fetch upstream fixes.",
                    args.output / "trajectory.jsonl", cwd=WORK, max_steps=args.max_steps,
                    stop_when_verified=candidate_ready)
            if checked(e, "git rev-parse HEAD", cwd=WORK)["stdout"].strip() != case["base_commit"]:
                raise RuntimeError("Agent changed HEAD; cannot export a patch against the dataset base")
            patch = export_patch(e)
            if not patch.strip():
                raise RuntimeError("No patch produced")
            (args.output / "model.patch").write_text(patch)
            prediction = {"instance_id": case["instance_id"], "model_name_or_path":
                          "reference-replay" if args.mode == "reference" else os.environ["AGENT_MODEL"],
                          "model_patch": patch}
            (args.output / "predictions.jsonl").write_text(json.dumps(prediction) + "\n")

            # Validate in a fresh environment, removing agent-modified tests,
            # installed dependencies, and runtime state from the test boundary.
            validation = client.create(name="clean-validation", image=args.image, labels=labels,
                                       cpu=2, memory=2, disk=8, idle_timeout=1800)
            prepare(validation, case)
            validation.write("/root/work/model.patch", patch)
            checked(validation, "git apply /root/work/model.patch", cwd=WORK)
            # Restore original tests regardless of what the candidate changed.
            checked(validation, "git restore --source=HEAD --worktree -- sympy/core/tests", cwd=WORK)
            validation.upload(HERE / "test.patch", "/root/work/test.patch")
            checked(validation, "git apply /root/work/test.patch", cwd=WORK)
            report["regression"] = validation.exec(regression, cwd=WORK, timeout=60)
            report["tests"] = validation.exec(TESTS, cwd=WORK, timeout=300)
            report["passed"] = all(report[k]["exit_code"] == 0 and not report[k].get("timed_out")
                                   for k in ("regression", "tests"))
            print(f"{case['instance_id']}: smoke {'PASS' if report['passed'] else 'FAIL'} ({args.mode})")
            print(f"Patch and SWE-bench predictions: {args.output}")
        except Exception as exc:
            report["error"] = str(exc)
            raise
        finally:
            save(args.output / "result.json", report)
            cleanup(client, labels)
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
