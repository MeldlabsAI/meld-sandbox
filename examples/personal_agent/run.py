"""Persistent workspace CLI and complete lifecycle/browser/terminal demonstration."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shlex
import time
from urllib.parse import quote

import httpx
import websockets

from examples.common import agent, checked, cleanup, connect, parser, run_labels, save
from meldsandbox.sdk import Client
from examples.personal_agent.vnc import check as check_vnc

HERE = Path(__file__).parent
HOME = "/root/personal"
BROWSER_PY = f"{HOME}/venv/bin/python"


def owner_hash(user):
    return hashlib.sha256(user.encode()).hexdigest()


def load_binding(path, user, url):
    binding = json.loads(path.read_text())
    if binding["owner"] != owner_hash(user):
        raise ValueError("Workspace belongs to a different demo user")
    if binding["url"].rstrip("/") != url.rstrip("/"):
        raise ValueError("Workspace binding belongs to a different API endpoint")
    return binding


def create_workspace(client, args, labels):
    if args.state.exists():
        raise FileExistsError(f"Binding already exists: {args.state}. Use session or delete.")
    environment = client.create(name="personal-workspace", image=args.image, labels=labels | {"owner": owner_hash(args.user)},
                                cpu=2, memory=2, disk=8, idle_timeout=1800, network_block_all=False)
    checked(environment, f"mkdir -p {HOME}")
    environment.upload(HERE / "portal.py", f"{HOME}/portal.py")
    environment.upload(HERE / "browser.py", f"{HOME}/browser.py")
    environment.upload(HERE / "desktop.sh", f"{HOME}/desktop.sh")
    environment.write(f"{HOME}/notes.json", json.dumps({"notes": []}))
    binding = {"version": 1, "owner": owner_hash(args.user), "url": args.url,
               "environment_id": environment.id, "labels": labels, "browser_seeded": False}
    args.state.parent.mkdir(parents=True, exist_ok=True)
    with args.state.open("x") as f:
        os.chmod(args.state, 0o600)
        json.dump(binding, f, indent=2)
    return environment, binding


def resume_workspace(client, binding):
    e = client.get(binding["environment_id"])
    if e.labels.get("owner") != binding["owner"]:
        raise ValueError("Workspace owner label does not match the binding")
    if e.state == "stopped":
        e.start()
    elif e.state == "paused":
        e.resume()
    elif e.state == "creating":
        e.wait_until_ready()
    if e.refresh().state != "running":
        raise RuntimeError(f"Cannot resume workspace in state {e.state}")
    return e


def portal(environment, client, args):
    probe = environment.exec("python3 -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/state', timeout=1)\"", timeout=5)
    if probe["exit_code"]:
        environment.start_command(f"python3 {HOME}/portal.py")
    preview = environment.create_preview(8080, expires_in=1800)
    # Use the configured API origin so SSH tunnels work regardless of the
    # server's public hostname. This is the documented path preview endpoint.
    url = f"{args.url.rstrip('/')}/preview/{preview['token']}/"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with httpx.Client(follow_redirects=True, timeout=5) as http:
            try:
                response = http.get(url)
                if response.status_code == 200 and "Your persistent workspace" in response.text:
                    return url, preview
            except httpx.HTTPError:
                pass
        time.sleep(0.2)
    raise TimeoutError("Workspace preview did not become ready")


def task(environment, args, text):
    if args.agent:
        class NoteTools:
            """Personal task tools cannot rewrite the desktop/portal infrastructure."""
            def exec(self, command, **kwargs):
                tokens = shlex.split(command)
                if tokens in (["cat", f"{HOME}/notes.json"], ["cat", "notes.json"]):
                    return environment.exec(f"cat {HOME}/notes.json", **kwargs)
                if len(tokens) == 4 and tokens[:3] == ["python3", f"{HOME}/portal.py", "--note"]:
                    return environment.exec(shlex.join(tokens), **kwargs)
                raise ValueError(f"Only cat {HOME}/notes.json and python3 {HOME}/portal.py --note 'text' are available")

            def write(self, *args):
                raise ValueError("Direct file writes are unavailable; append your result using the existing portal CLI")

        before = len(json.loads(environment.read(f"{HOME}/notes.json"))["notes"])
        summary = agent(NoteTools(), f"You are the user's personal agent. Complete this local task: {text}\n"
                        f"Your only available commands are: cat {HOME}/notes.json (read persistent notes) and "
                        f"python3 {HOME}/portal.py --note 'your result' (append a note). "
                        "The notes file and portal already exist. Read the notes, append your result using the exact CLI, then finish. "
                        "Do not create scripts, invent input data or use any other commands.",
                        args.output / f"trajectory-{time.time_ns()}.jsonl", cwd=HOME)
        assert len(json.loads(environment.read(f"{HOME}/notes.json"))["notes"]) > before, "Agent did not append a task result"
        return {"mode": "agent", "summary": summary}
    return checked(environment, f"python3 {HOME}/portal.py --note {shlex.quote(text)}")


def browser(environment, phase, output):
    if environment.exec("pgrep -f '[b]rowser.py.*--hold'")["exit_code"] == 0:
        close_browser(environment)
    prebuilt = environment.exec("test -f /opt/meld-desktop/ready.json && test -x /opt/meld-desktop/venv/bin/python")["exit_code"] == 0
    browser_python = "/opt/meld-desktop/venv/bin/python" if prebuilt else BROWSER_PY
    installed = environment.exec(
        f"{browser_python} -c 'from playwright.sync_api import sync_playwright; from pathlib import Path; "
        "p=sync_playwright().start(); assert Path(p.chromium.executable_path).is_file(); p.stop()' "
        "&& command -v Xvfb x11vnc xdotool scrot >/dev/null", timeout=10)["exit_code"] == 0
    if not prebuilt and not installed:
        checked(environment, f"(python3 -m venv {HOME}/venv || "
                f"(apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv && python3 -m venv {HOME}/venv)) "
                f"&& {BROWSER_PY} -m pip install playwright==1.55.0 "
                f"&& {BROWSER_PY} -m playwright install --with-deps chromium", timeout=900)
        checked(environment, f"bash {HOME}/desktop.sh install", timeout=600)
        checked(environment, f"touch {HOME}/dependencies-ready")
    desktop_probe = environment.exec("test -S /tmp/.X11-unix/X99")
    if desktop_probe["exit_code"]:
        environment.start_command(f"bash {HOME}/desktop.sh start")
        checked(environment, "for i in $(seq 1 100); do test -S /tmp/.X11-unix/X99 && exit 0; sleep 0.1; done; exit 1")
    checked(environment, f"rm -f {HOME}/browser-close {HOME}/browser-closed {HOME}/browser-{phase}.json")
    command = environment.start_command(f"DISPLAY=:99 {browser_python} {HOME}/browser.py {shlex.quote(phase)} --hold")
    deadline = time.monotonic() + 120
    result = None
    while time.monotonic() < deadline:
        try:
            result = json.loads(environment.read(f"{HOME}/browser-{phase}.json"))
            break
        except Exception:
            time.sleep(0.5)
    if result is None or "error" in result:
        raise RuntimeError(f"Desktop browser failed: {result}; {environment.logs(command['id'])}")
    environment.download(f"{HOME}/browser-{phase}.png", output / f"browser-{phase}.png")
    return result


def close_browser(environment):
    checked(environment, f"touch {HOME}/browser-close; "
            f"for i in $(seq 1 100); do test -f {HOME}/browser-closed && exit 0; sleep 0.1; done; exit 1")


def desktop_preview(environment, args):
    static = environment.create_preview(6080, expires_in=1800)
    tcp = environment.create_preview(5900, expires_in=1800)
    path = f"preview/{tcp['token']}/tcp"
    url = f"{args.url.rstrip('/')}/preview/{static['token']}/vnc.html?autoconnect=1&resize=scale&path={quote(path, safe='')}"
    httpx.get(url, timeout=15).raise_for_status()
    return url, static, tcp


async def verify_desktop(environment, args):
    url, static, tcp = desktop_preview(environment, args)
    checked(environment, "DISPLAY=:99 xdotool search --onlyvisible --name 'Personal Agent Workspace' windowactivate --sync")
    checked(environment, f"DISPLAY=:99 scrot -o {HOME}/vnc-before.png")
    environment.download(f"{HOME}/vnc-before.png", args.output / "vnc-before.png")

    async def revoke():
        live = {}
        for _ in range(25):
            live = json.loads(environment.read(f"{HOME}/browser-live.json"))
            if live["url"].endswith("#cua-check"):
                break
            await asyncio.sleep(0.2)
        checked(environment, f"DISPLAY=:99 scrot -o {HOME}/vnc-after.png")
        environment.download(f"{HOME}/vnc-after.png", args.output / "vnc-after.png")
        assert live["url"].endswith("#cua-check"), f"VNC input did not reach Chromium: {live}"
        environment.revoke_preview(tcp["id"])

    result = await check_vnc(f"{args.url}/preview/{tcp['token']}/tcp",
                             target_url="http://127.0.0.1:8080/#cua-check", revoke=revoke)
    environment.revoke_preview(static["id"])
    result["live_gui_navigation_verified"] = True
    return result


async def terminal(args, environment_id):
    uri = f"{args.url.rstrip('/')}/v1/environments/{environment_id}/pty"
    uri = uri.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    async with websockets.connect(uri, additional_headers={"Authorization": f"Bearer {args.api_key}"}) as ws:
        await ws.send("printf 'PERSONAL_%s\\n' 'PTY_OK'\n")
        output = ""
        async with asyncio.timeout(20):
            while "PERSONAL_PTY_OK" not in output:
                chunk = await ws.recv()
                output += chunk.decode(errors="replace") if isinstance(chunk, bytes) else chunk
        return output


def main():
    p = parser("Personal Agent: persistent files, browser profile, human preview and terminal takeover")
    p.add_argument("action", choices=["demo", "create", "session", "stop", "delete"], nargs="?", default="demo")
    p.add_argument("--state", type=Path, default=Path("example-results/personal-workspace.json"))
    p.add_argument("--user", default="demo-user", help="Demo application identity; not a substitute for server authentication")
    p.add_argument("--task", default="Read the existing notes, then write a short plan for tomorrow's work.")
    p.add_argument("--agent", action="store_true", help="Use the configured model for personal tasks")
    p.add_argument("--cua", action="store_true", help="Use a vision model to operate the visible desktop through screenshots/mouse/keyboard")
    p.add_argument("--skip-browser", action="store_true", help="Run only workspace/preview/PTY checks")
    p.add_argument("--keep", action="store_true", help="Keep a successful demo workspace for manual exploration")
    args = p.parse_args()
    if args.agent and not all(os.getenv(k) for k in ("AGENT_CHAT_URL", "AGENT_MODEL")):
        p.error("--agent requires AGENT_CHAT_URL and AGENT_MODEL")
    if args.cua and (args.skip_browser or not (os.getenv("CUA_MODEL") or os.getenv("AGENT_MODEL"))):
        p.error("--cua requires the browser and CUA_MODEL (or a vision-capable AGENT_MODEL)")
    if args.action in ("demo", "create") and args.state.exists():
        p.error("State file already exists; use session/delete or a new --state path")
    labels = run_labels("personal-agent")
    report = {"action": args.action, "browser_enabled": not args.skip_browser, "passed": False}
    binding = None
    with connect(args) as client:
        try:
            if args.action in ("demo", "create"):
                e, binding = create_workspace(client, args, labels)
            else:
                binding = load_binding(args.state, args.user, args.url)
                labels = binding["labels"]
                e = client.get(binding["environment_id"])
            save(args.output / "run.json", {"labels": labels, "state_file": str(args.state)})
            if args.action == "delete":
                cleanup(client, labels)
                args.state.unlink()
                report["passed"] = not client.environments(labels=labels)
            elif args.action == "stop":
                if e.state == "running" and e.exec("pgrep -f '[b]rowser.py.*--hold'")["exit_code"] == 0:
                    close_browser(e)
                e.stop()
                report["passed"] = e.refresh().state == "stopped"
            else:
                e = resume_workspace(client, binding)
                report["environment_id"] = e.id
                report["first_task"] = task(e, args, args.task)
                url, preview = portal(e, client, args)
                report["preview_url"] = url
                if not args.skip_browser:
                    phase = "resume" if binding["browser_seeded"] else "seed"
                    report["browser_before"] = browser(e, phase, args.output)
                    binding["browser_seeded"] = True
                    save(args.state, binding)
                    report["desktop_url"], _, _ = desktop_preview(e, args)
                if args.action == "demo":
                    before = e.read(f"{HOME}/notes.json")
                    boot_before = checked(e, "cat /proc/sys/kernel/random/boot_id")["stdout"].strip()
                    e.pause()
                    assert e.refresh().state == "paused"
                    e.resume()
                    assert checked(e, "cat /proc/sys/kernel/random/boot_id")["stdout"].strip() == boot_before
                    report["pause_resume"] = True
                    if not args.skip_browser:
                        close_browser(e)
                    e.stop()
                    assert e.refresh().state == "stopped"
                    # A new SDK connection loads the on-disk binding: this models
                    # a later conversation after the original application exits.
                    with Client(args.url, args.api_key, timeout=1800) as next_client:
                        resumed = resume_workspace(next_client, load_binding(args.state, args.user, args.url))
                        assert resumed.id == e.id and resumed.read(f"{HOME}/notes.json") == before
                        boot_after = checked(resumed, "cat /proc/sys/kernel/random/boot_id")["stdout"].strip()
                        assert boot_after != boot_before, "stop/start did not create a new guest boot"
                        report["stop_start_files_retained"] = True
                        report["second_task"] = task(resumed, args, "Continue from the saved notes and add one next action.")
                        e = resumed
                        url, preview = portal(e, next_client, args)
                        report["preview_url"] = url
                        if not args.skip_browser:
                            report["browser_after"] = browser(e, "resume", args.output)
                            report["vnc"] = asyncio.run(verify_desktop(e, args))
                            if args.cua:
                                def cua_ready():
                                    saved = json.loads(e.read(f"{HOME}/notes.json"))
                                    return any(n["text"] == "CUA agent completed the desktop task" for n in saved["notes"])

                                report["cua_summary"] = agent(e,
                                    "Use only screenshots and mouse/keyboard to operate the visible Chromium browser. "
                                    "Take a screenshot first. In Personal Agent Workspace, click the Human takeover text area, "
                                    "press ctrl+a to replace its existing text, type exactly 'CUA agent completed the desktop task', then click Save note. "
                                    "Take another screenshot and verify the saved note is visible. Do not use shell commands, "
                                    "DOM selectors, HTTP requests or file writes.", args.output / "cua-trajectory.jsonl",
                                    cwd=HOME, max_steps=20, desktop=True, stop_when_verified=cua_ready)
                                checked(e, f"DISPLAY=:99 scrot -o {HOME}/.agent-screen.png")
                                e.download(f"{HOME}/.agent-screen.png", args.output / "cua-screen.png")
                                saved = json.loads(e.read(f"{HOME}/notes.json"))
                                assert any(n["text"] == "CUA agent completed the desktop task" for n in saved["notes"])
                                report["cua_saved_note_verified"] = True
                        with httpx.Client(follow_redirects=True, timeout=15) as http:
                            http.get(url).raise_for_status()
                            human = http.post(f"{url}api/notes", json={"text": "Human approved the next action"})
                            human.raise_for_status()
                            assert human.json()["notes"][-1]["author"] == "human"
                            unauthenticated = httpx.get(f"{args.url}/v1/environments/{e.id}/toolbox/files")
                            assert unauthenticated.status_code in (401, 403)
                        report["human_preview_write"] = True
                        report["terminal_output"] = asyncio.run(terminal(args, e.id))
                        e.revoke_preview(preview["id"])
                        assert httpx.get(url, follow_redirects=True).status_code == 401
                        report["preview_revoked"] = True
                        other = client.create(name="other-user-isolation", labels=labels,
                                              memory=0.5, disk=2, network_block_all=True)
                        assert other.exec(f"test -e {HOME}/notes.json")["exit_code"] != 0
                        other.delete()
                        report["other_workspace_isolated"] = True
                        try:
                            load_binding(args.state, args.user + "-other", args.url)
                        except ValueError:
                            report["other_demo_user_binding_rejected"] = True
                        else:
                            raise AssertionError("Owner mismatch was not rejected")
                        e.download(f"{HOME}/notes.json", args.output / "notes.json")
                    if args.keep:
                        url, _ = portal(client.get(e.id), client, args)
                        report["preview_url"] = url
                        if not args.skip_browser:
                            report["desktop_url"], _, _ = desktop_preview(client.get(e.id), args)
                report["passed"] = True
                print(f"Workspace {e.id}\nPreview: {report['preview_url']}\nDesktop: {report.get('desktop_url', 'disabled')}\nBinding: {args.state}")
        except Exception as exc:
            report["error"] = str(exc)
            raise
        finally:
            if args.action == "demo" and (not args.keep or not report["passed"]):
                cleanup(client, labels)
                if binding:
                    args.state.unlink(missing_ok=True)
                report["cleanup_verified"] = not client.environments(labels=labels)
            elif args.action == "create" and not report["passed"]:
                cleanup(client, labels)
                if binding:
                    args.state.unlink(missing_ok=True)
            save(args.output / "result.json", report)
    if not report["passed"] or report.get("cleanup_verified") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
