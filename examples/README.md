# Meld Sandbox examples

Four end-to-end flows for developers building agents. Run all commands from the
repository root. Each run writes a new output directory, records its unique
cleanup labels in `run.json`, and deletes its environments in `finally`.

## Prerequisites

```bash
pip install -e .
export MELD_SANDBOX_URL=http://127.0.0.1:3000
export MELD_SANDBOX_API_KEY=your-key
```

Start an API and a Linux runner first (see the root README). Use Firecracker for
untrusted model-generated code. A fake runner only echoes commands and cannot
execute these examples. The bundled Firecracker guest has Python, Git and Node.
An optional `--image name:version` uses a prepared Meld image.

Outputs go under `example-results/<random-id>/`; override with `--output PATH`.
The output directory must not already exist. Set the API key in the environment
to keep it out of shell history. Runs do not change the SDK or the server.

## 1. Coding Agent: a real SWE-bench Verified issue

Selected instance: **`sympy__sympy-20590`**, repository `sympy/sympy`, pinned base
commit `cffd4e0f86fefd4802349a9f9b19ed70934ea354`. The issue is that objects which
should reject arbitrary attributes unexpectedly expose `__dict__`.

The small pure-Python case keeps dependency and build requirements modest while
showing repository inspection, edits, regression testing and patch delivery.

First, check the execution flow without a model:

```bash
python -m examples.coding_agent.run --mode reference
```

This mode explicitly applies the dataset's reference patch. It is an
infrastructure demonstration, **not an autonomous agent success**.

To run a model-driven tool loop:

```bash
export AGENT_CHAT_URL=https://your-provider.example/v1/chat/completions
export AGENT_MODEL=your-model
export AGENT_API_KEY=your-model-key
export AGENT_NATIVE_TOOLS=1  # Recommended for models supporting function tools
python -m examples.coding_agent.run --mode agent --max-steps 20
```

Use a chat-completions-compatible endpoint. With `AGENT_NATIVE_TOOLS=1`, the
example uses standard function tool calls for shell commands, file writes and
completion, including multiple calls per response. Without that setting, the
model returns JSON actions in `choices[0].message.content`. The host executes
only sandbox tools. Model API
credentials stay on the host. Model inference receives issue text, code and tool
outputs. Command outputs are capped at 16,000 characters per turn.

The flow:

1. Fetch the pinned base commit into a new sandbox and install pinned dependencies.
2. Require the issue-specific reproduction to fail and existing basic tests to pass.
3. Let the model inspect/edit/test, or explicitly replay the reference patch.
   In model mode the host also checks changed candidates against the reproduction
   and existing tests, and stops when they pass to avoid unnecessary model turns.
4. Export `model.patch` and a `predictions.jsonl` in SWE-bench's prediction format.
5. Prepare a separate clean sandbox, apply the candidate patch, restore the
   original basic tests, apply the dataset's test patch, then run regression and
   basic tests again.
6. Save `before.json`, `baseline-tests.json`, `result.json`, and (agent mode)
   `trajectory.jsonl`; clean up both environments, including on failure.

The agent receives the problem statement, not reference.patch or test.patch.
Those fixtures are used by reference mode and post-run validation respectively.
The sandbox needs outbound access to GitHub and Python package repositories;
the default guest may also install `python3-venv` from Ubuntu repositories.
Budget 4 vCPU / 4 GiB RAM / 16 GiB disk quota for the two environments.

**Local tests are focused smoke checks, not an official SWE-bench resolved score.**
For official grading, install `swebench==4.1.0` on a Docker-capable evaluation
host for this pinned legacy dataset, then run:

```bash
python -m swebench.harness.run_evaluation \
  --dataset_name princeton-nlp/SWE-bench_Verified \
  --predictions_path example-results/YOUR_RUN/predictions.jsonl \
  --instance_ids sympy__sympy-20590 \
  --max_workers 1 --run_id meld-sympy-demo
```

Sources: [official dataset](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified),
[original fix](https://github.com/sympy/sympy/pull/20590),
[official evaluation guide](https://www.swebench.com/SWE-bench/guides/evaluation/).
`case.json`, `reference.patch`, and `test.patch` were extracted from the official
dataset on 2026-10-28. Upstream SymPy code/patches retain their upstream license:
[SymPy license](https://github.com/sympy/sympy/blob/master/LICENSE).

## 2. Code interpreter: upload CSV → compute → download report

```bash
python -m examples.data_analysis.run
python -m examples.data_analysis.run --csv /path/to/sales.csv
```

Uploads the CSV and a stdlib-only Python program, computes exact decimal totals,
and downloads `summary.json`, `totals.csv` and `report.html`. Open the HTML file
locally to view a category chart. Input needs `category` and `revenue` columns;
other columns are ignored. Invalid/empty input fails rather than silently
dropping rows. This is an in-memory category aggregation, intended for small CSVs.

The bundled six-row sample must produce **6,000 total**, split into **3,600
Software** and **2,400 Services**. No model or guest network access is required.

To have a model write and execute the program instead, set the same `AGENT_*`
variables as above and add `--agent`. This downloads the same three artifact
names and saves the tool transcript. Generated results and HTML should be
reviewed; the deterministic mode supplies the known baseline for comparison.
Both modes delete the sandbox after downloading, so local artifacts remain
usable independently of its lifetime.

## 3. Evaluations / rollout execution: baseline → fork → grade → clean up

```bash
python -m examples.evaluation.run --workers 4 --timeout 5
python -m examples.evaluation.run --candidates /path/to/candidates.jsonl --workers 2
```

The seed environment contains a deterministic primality grader. Each candidate
gets a fresh filesystem fork and executes in a separate environment. Forks copy
files, **not running processes**. Both execution concurrency and allocated fork
count are bounded by `--workers`. Forks are deleted before the next batch.

Input is JSONL: `{"id":"unique-id","code":"def is_prime(n): ..."}`. The bundled
candidates demonstrate a correct answer, a functional bug, an exception and a
timeout. Expected outcomes are respectively `passed`, `failed`,
`execution_error`, and `timeout`; binary rewards are 1, 0, 0, 0.

Each record in `trajectories.jsonl` includes candidate id, environment id, stdout,
stderr, exit code, elapsed time, grade and reward. `summary.json` includes submitted
and completed counts, infrastructure errors and success rate. Per-candidate
infrastructure failures are distinguished from candidate failures and return
process exit code 2. Provisioning failures abort the run with a nonzero exit code.
A valid evaluation returns exit code 0 even when some candidates fail tests.

The default needs capacity for five environments: **5 vCPU, 2.5 GiB RAM, 10 GiB
disk**. This example demonstrates the execution/reward interface; it does not
train a model or measure model quality. Replace candidates with model completions
and consume rewards in your training system. The guest-side grader shares a
trust boundary with candidate code and is suitable for cooperative demo code;
adversarial grading needs an external judge and tamper-resistant scoring.

## Recovery and cleanup

Normal exceptions and Ctrl-C trigger cleanup. A killed client or lost network
connection can prevent cleanup. Inspect `run.json`, then remove the exact run:

```python
import json, os
from meldsandbox.sdk import Client
run = json.load(open("example-results/YOUR_RUN/run.json"))
with Client(os.environ["MELD_SANDBOX_URL"], os.environ["MELD_SANDBOX_API_KEY"]) as client:
    print(client.delete_by_label(run["labels"]))
```

Idle timeouts stop environments but do not delete their disks. These examples
create no persistent volumes, named snapshots, or warm pools to clean up.

## 4. Personal Agent: persistent cloud computer with VNC/noVNC

```bash
python -m examples.personal_agent.run demo
python -m examples.personal_agent.run demo --agent --cua --keep
```

The full example creates a persistent user workspace and a real visible Chromium
browser, verifies files/cookies/localStorage across stop/start, exposes the shared
desktop through VNC/noVNC, tests actual framebuffer and keyboard/mouse traffic,
checks live token revocation, and exercises HTTP preview and terminal takeover.
`--agent` uses your model for local tasks; `--cua` uses a vision model with only
screenshot/click/type/key actions. `--keep` leaves the successful desktop running
for you to explore. Default demo runs clean up their resources.

Use `create`, `stop`, `session`, and `delete` with the same `--state` file to
continue across actual application processes. Application user binding is a demo;
server organization authentication remains the tenant boundary.

See [Personal Agent setup, architecture and acceptance checks](personal_agent/README.md).
The demo uses synthetic browser-session values; production credential brokerage,
third-party sign-in remain application concerns. For coordinated desktop ownership,
use `examples.personal_agent.workbench serve` and `workbench cua`. The workbench
adds server-enforced takeover, idle sleep/wake, stable preview URLs, and a clean
prebuilt desktop image; see the setup guide above.

Reference patterns: [Grok Bot](https://docs.x.ai/grok-bot/overview),
[Muse Secure VM](https://research.meta.ai/blog/security-and-safety-for-ai-agents-our-approach-with-muse).

## 5. Personal Agent Cloud Workstations: Blender 3D, Industrial CAD & Chip Design (EDA)

```bash
python -m examples.workstation.run --domain all --mode reference
python -m examples.workstation.run --domain all --mode agent
python -m examples.workstation.studio --state example-results/ws.json --store example-results/ws-gateway.json
```

Rents an on-demand cloud workstation from a Personal Agent (phone, tablet, or
laptop) and combines programmatic execution (`bpy` over a live Blender 4.0 TCP
bridge, parametric `OpenSCAD` + `PrusaSlicer`, and `Verilog` + `Verilator` /
`Icarus Verilog` + `Yosys` + `KLayout` GDSII generation) with VLM visual
self-critique, 3-way parallel `environment.fork(3)` exploration, live VNC/noVNC
desktop takeover, and an interactive zero-CDN 3D Web Preview (`/preview/{token}/`).

See [Cloud Workstation setup and MCP server](workstation/README.md).

## Run all four against a real deployment

```bash
python scripts/test-examples.py --url "$MELD_SANDBOX_URL" --with-model --with-cua
```

Without the model flags, the suite runs deterministic/reference flows plus the
full desktop/browser/RFB/PTY checks. With flags, it additionally requires live
model repair, generated CSV analysis and visual CUA. The suite checks outputs,
expected failures, resource cleanup and reusable-workspace CLI commands, and saves
per-step logs and `suite.json`. It never silently substitutes replay for a model.

## Validation

Local tests cover CSV computation and invalid input, grading failures and timeouts,
model tool protocol, persistent bindings, safe SDK reconnects and signed WebSocket
preview access/revocation.

The example's focused SymPy tests do not alone establish an official SWE-bench
resolved score. Use the separately versioned upstream evaluation harness. The
legacy Princeton dataset schema is supported by `swebench==4.1.0`; the 5.x harness
expects the newer dataset schema with prebuilt image/evaluation fields.
