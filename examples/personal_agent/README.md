# Personal Agent: a persistent cloud computer

This example assigns a Linux MicroVM to one demo account, keeps files and a real
Chromium profile across conversations and reboots, and lets a person view or
control the same desktop as the agent through **VNC/noVNC**.

Run from the repository root against a current Firecracker deployment:

```bash
python -m examples.personal_agent.run demo --keep
```

The command prints a workspace portal URL and a **Desktop** URL. Open Desktop
in a browser: no local VNC client is required. You can watch Chromium, type in
the page, use the terminal, and take over with your own mouse and keyboard.
Without `--keep`, the demo deletes its environments and local binding on exit.

First startup installs Python/Playwright/Chromium and the desktop packages
(Xvfb, Openbox, x11vnc, noVNC, xterm, xdotool, scrot). It requires guest internet
access, apt/pip/browser-download access and an Ubuntu/Debian-based image with
Python and Bash. Allow several minutes. The workspace reserves 2 vCPU, 2 GiB RAM
and 8 GiB disk; the isolation check temporarily adds a 1-vCPU/0.5-GiB/2-GiB VM.

## What the full demo verifies

1. Create a user/workspace binding on the host and persistent notes in the VM.
2. Perform a task, launch a real visible Chromium window on display `:99`, set
   a demonstration cookie and localStorage preference, edit a note through the UI,
   and download a screenshot.
3. Pause/resume the VM and check that its boot identity is retained.
4. Close Chromium cleanly to flush its profile, stop the VM, and open a new SDK
   connection using the saved binding. Check the same workspace id, retained notes,
   a new guest boot identity, and a second task using the retained state.
5. Reopen visible Chromium and verify the cookie and localStorage survived the
   reboot. These are demonstration values, not real third-party credentials.
6. Open a real RFB 3.8 connection over the API WebSocket, receive a 1280×900
   framebuffer, send mouse and keyboard input, and verify that input navigated
   the live Chromium page. Revoke the token and require the **already connected**
   VNC session to close with policy code 1008.
7. Write a human note through the HTTP preview, operate the WebSocket terminal,
   reject unauthenticated API access, revoke the HTTP preview, and check that
   another workspace cannot see the notes.
8. Save results and screenshots, and verify environment cleanup unless `--keep`.

`result.json` records each assertion; `browser-seed.png` and `browser-resume.png`
show the actual browser before and after restart. VNC evidence includes protocol,
framebuffer size/hash, GUI-input verification and live revocation.

## Real model tasks and visual CUA

Set `AGENT_CHAT_URL`, `AGENT_MODEL` and `AGENT_API_KEY` as described in the parent
README. `--agent` runs personal note tasks through a model with scoped read/append
tools. The wrapper permits reading the notes and calling the existing append CLI;
it rejects direct writes and arbitrary commands that could change the portal or
desktop infrastructure. The host sends notes/tool output to the configured model service;
model credentials are not injected into the VM.

For a vision model to operate the desktop from pixels:

```bash
export CUA_CHAT_URL=https://your-provider.example/v1/chat/completions
export CUA_MODEL=your-vision-model
export CUA_API_KEY=your-model-key
python -m examples.personal_agent.run demo --agent --cua --keep
```

CUA variables fall back to their `AGENT_*` equivalents. The CUA phase exposes
only **screenshot, click, type and key** actions. Shell, DOM and HTTP actions are
unavailable in that phase. It asks the model to locate the note box visually,
type a specified message, click Save, then verify the screen. The host checks
the persisted note independently and rejects premature completion. Mouse
coordinates are normalized to 0–1000 on both axes and converted to the real
1280×900 display. `cua-trajectory.jsonl` records actions without
embedding image base64; `cua-screen.png` saves the last observed desktop.
Intermediate observations are saved as `desktop-step-*.png` for inspection.

Desktop screenshots are sent to your configured vision provider during CUA.
The demo page and its task data are synthetic. The basic `run` command shares the desktop directly. Use the coordinated
workbench below for server-enforced human/agent ownership and idle sleep.

## Reuse the same workspace across actual processes

```bash
python -m examples.personal_agent.run create --state example-results/alice.json --user alice
python -m examples.personal_agent.run stop --state example-results/alice.json --user alice
python -m examples.personal_agent.run session --state example-results/alice.json --user alice --task 'Continue my earlier work'
python -m examples.personal_agent.run delete --state example-results/alice.json --user alice
```

`create` and `session` leave the VM available. `stop` closes the browser cleanly
and stops the VM while retaining its disk. `session` resumes the same VM and
opens a fresh view; `delete` removes its environments and binding. Use
`--skip-browser` for a lighter files/portal/terminal workflow. Do not use it with
`--cua`.

The binding stores the API URL, environment id and a hash of the demo user name,
without API keys. The file has mode `0600`. `--user` demonstrates application
routing and mismatch checks; it is **not authentication**. Server API keys and
organization authorization enforce tenant isolation. A deployed application
must derive the user/workspace association from its authenticated backend.

## Desktop transport and access

```text
Browser noVNC client
  → signed API WebSocket preview (one VM, one port, expiry and revocation)
  → private authenticated runner
  → guest toolbox over vsock
  → 127.0.0.1:5900 (x11vnc)
  → Xvfb display :99 / Openbox / Chromium
```

Static noVNC files are served on guest loopback port 6080 through a separate HTTP
preview. VNC port 5900 is never publicly published. The loopback VNC service has
no additional password because the outer signed preview capability authenticates
access. Both previews expire after 30 minutes. Treat their URLs as credentials;
generated host artifacts are ignored by Git. Use TLS for a remotely accessible
API. The new TCP preview transport is supported by the Firecracker backend.

The complete automated suite is:

```bash
python scripts/test-examples.py --url "$MELD_SANDBOX_URL" --with-model --with-cua
```

The suite also runs `create → wrong-user rejection → stop → session → delete`
as separate processes and checks that resources are reclaimed.


## Coordinated workbench: control, sleep and a stable desktop URL

Build a clean desktop dependency image once, then create a workspace from it:

```bash
python -m examples.personal_agent.build_image --name personal-desktop --output example-results/desktop-image
python -m examples.personal_agent.run create --image personal-desktop:1 --state example-results/alice.json --user alice
python -m examples.personal_agent.workbench serve --state example-results/alice.json --user alice --store example-results/alice-gateway.json --port 18410 --controller-url http://127.0.0.1:18410
```

Pass the same `--url` and API credentials to each command for a remote API.
The build output supplies the actual image reference. The dependency image
contains Chromium, Playwright and desktop packages, without notes or a browser
profile. Existing workspaces can use the gateway without rebuilding their disk.

Open the printed workbench URL. **Pause Agent** stops further Agent input;
**Take control** enables human keyboard/mouse and rejects Agent actions;
**Return to Agent** disables human input while allowing the Agent to continue.
The gateway checks ownership on both the RFB stream and Agent action endpoint.
Reopening an already healthy desktop checks services and reuses valid previews,
avoiding repeated uploads and preview creation.
Every control change invalidates queued actions and late completion callbacks.
Expired leases reject inputs and completion; reacquiring an expired lease starts
a new generation and requires a fresh observation. The Agent waits for control,
then observes a fresh screenshot before continuing. Already executing actions
finish before a takeover is acknowledged. Only one Agent worker holds a lease.
Use this worker to run a visual task through that gate:

```bash
python -m examples.personal_agent.workbench cua --state example-results/alice.json --user alice --store example-results/alice-gateway.json --controller-url http://127.0.0.1:18410 --output example-results/alice-cua --task 'Append a note through the visible browser UI'
```

Configure the `CUA_*` variables above on the worker host. Click Return to Agent
in the workbench to allow the worker to run. Model credentials stay on the host.
Only completion from the active worker and control generation returns control
to the human. A stale completion is ignored without changing the current task.
The worker records `completion_accepted` in its result. The basic `run --cua` command
uses the earlier direct desktop path; coordinated tasks must use `workbench cua`.

**Sleep** closes Chromium cleanly and stops the VM, retaining its disk and
browser profile. **Wake** starts that same workspace and its desktop services.
This preserves files and disk-backed browser state, rather than RAM or unsaved
application state. The default idle timeout is 900 seconds (`--idle-seconds`).
Viewing the screen and polling status do not extend it; human input and Agent
activity do. A model turn holds a 240-second lease to cover inference. Reopening
the workbench wakes the computer; a page left open after idle sleep waits for
an explicit Wake.

The stable URL terminates at the host gateway, which renews short-lived API
previews and proxies noVNC assets and the VNC WebSocket. Browser clients receive
no raw API preview tokens. On adoption, previous direct desktop previews are
revoked. Run a single gateway process per workspace; a local file lock excludes
a second process using the same store. On gateway restart, the URL is retained,
control returns to the human and old Agent actions are rejected.

Keep the gateway store private (`0600`), persistent and outside the VM. It holds
separate view/control and Agent capabilities. Anyone holding the workbench URL
can control that workspace. This example binds to localhost; use SSH forwarding
for remote access, or put authenticated HTTPS in front of a deployed service.
Stop creating direct VNC previews or running direct CUA workers alongside the
gateway: those independent paths do not participate in its ownership protocol.

Run repeatable lifecycle/input acceptance checks on a **disposable** workspace:

```bash
# Start its gateway with --idle-seconds 10, then:
python scripts/test-workbench.py --controller-url http://127.0.0.1:18410 --store example-results/test-gateway.json --idle-wait 30 --output example-results/workbench-acceptance.json
pytest -q tests/test_workbench.py tests/test_examples.py
```

The integration check moves the mouse, attempts input during Agent ownership,
checks stale actions after takeover/return, renews previews, stops/wakes the VM,
and compares notes. Run the original full demo suite separately to validate the
other examples and the direct transport path.
