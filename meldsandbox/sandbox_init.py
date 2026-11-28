"""Sandbox bootstrap: executed by the runner as a detached process.

    python3 -m meldsandbox.sandbox_init <sandbox_dir>

Process tree (host view):
    shim (this script, host pid ns)  -- waits for init, records exit status
      └─ init (pid 1 in new pid ns)  -- builds rootfs, pivot_root, reaps zombies
           └─ daemon (toolbox API, capabilities dropped, no_new_privs)
                └─ user commands
Killing init tears down the whole pid namespace (all sandbox processes).
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import config
from .linux import (MNT_DETACH, MS_BIND, MS_NODEV, MS_NOEXEC, MS_NOSUID, MS_PRIVATE, MS_RDONLY,
                    MS_REC, MS_REMOUNT, mount, pivot_root, umount)

CLONE_NEWNS, CLONE_NEWUTS, CLONE_NEWIPC, CLONE_NEWPID, CLONE_NEWNET = (
    0x00020000, 0x04000000, 0x08000000, 0x20000000, 0x40000000)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def setup_rootfs(meta: dict, sbdir: Path):
    rootfs = sbdir / "rootfs"
    disk = sbdir / "disk"
    lower = ":".join(meta["lowerdirs"])
    mount(None, "/", None, MS_REC | MS_PRIVATE)
    mount("overlay", rootfs, "overlay", 0,
          f"lowerdir={lower},upperdir={disk}/upper,workdir={disk}/work")

    def mk(p):
        p = rootfs / p.lstrip("/")
        p.mkdir(parents=True, exist_ok=True)
        return p

    mount("proc", mk("/proc"), "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC)
    # sysfs read-only (fresh instance reflects our net namespace)
    try:
        mount("sysfs", mk("/sys"), "sysfs", MS_RDONLY | MS_NOSUID | MS_NODEV | MS_NOEXEC)
    except OSError:
        mount("/sys", mk("/sys"), None, MS_BIND | MS_REC)
        mount(None, rootfs / "sys", None, MS_BIND | MS_REMOUNT | MS_RDONLY)

    # minimal /dev (plus opt-in NVIDIA GPU device nodes when MELD_ENABLE_GPU=1)
    dev = mk("/dev")
    mount("tmpfs", dev, "tmpfs", MS_NOSUID, "mode=755,size=64k")
    for name in ["null", "zero", "full", "random", "urandom", "tty"]:
        (dev / name).touch()
        mount(f"/dev/{name}", dev / name, None, MS_BIND)
    if (meta.get("env") or {}).get("MELD_ENABLE_GPU") == "1":
        for nv in Path("/dev").glob("nvidia*"):
            if not nv.is_dir():
                (dev / nv.name).touch()
                mount(str(nv), dev / nv.name, None, MS_BIND)
        for line in Path("/proc/mounts").read_text().splitlines():
            mp = line.split()[1]
            if mp.startswith("/usr/") and ("nvidia" in mp or "cuda" in mp) and os.path.isfile(mp):
                dst = rootfs / mp.lstrip("/")
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.touch()
                mount(mp, dst, None, MS_BIND)
                mount(None, dst, None, MS_BIND | MS_REMOUNT | MS_RDONLY)
    (dev / "pts").mkdir()
    mount("devpts", dev / "pts", "devpts", MS_NOSUID | MS_NOEXEC, "newinstance,ptmxmode=0666,mode=620")
    os.symlink("pts/ptmx", dev / "ptmx")
    (dev / "shm").mkdir()
    mount("tmpfs", dev / "shm", "tmpfs", MS_NOSUID | MS_NODEV, "mode=1777,size=256m")
    for src, dst in [("/proc/self/fd", "fd"), ("/proc/self/fd/0", "stdin"),
                     ("/proc/self/fd/1", "stdout"), ("/proc/self/fd/2", "stderr")]:
        os.symlink(src, dev / dst)

    # platform code (read-only) + socket directory shared with the runner
    mount(str(config.CODE_ROOT), mk("/.meld-sandbox/lib"), None, MS_BIND | MS_REC)
    mount(None, rootfs / ".meld-sandbox/lib", None, MS_BIND | MS_REMOUNT | MS_RDONLY | MS_NOSUID)
    mount(str(sbdir / "sock"), mk("/.meld-sandbox/run"), None, MS_BIND)

    # Secrets live on a private tmpfs so they never reach the writable layer, archives or snapshots.
    mount("tmpfs", mk("/run/secrets"), "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, "mode=700,size=1m")

    # Directory volumes (the namespace backend shares the live directory, also for read-only mounts).
    for vol in meta.get("volumes") or []:
        target = mk(vol["path"])
        mount(vol["source"], target, None, MS_BIND)
        flags = MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NODEV
        mount(None, target, None, flags | (MS_RDONLY if vol["read_only"] else 0))

    # resolv.conf / hosts from host so DNS works when network is allowed
    for f in ["/etc/resolv.conf"]:
        if os.path.exists(f) and not meta.get("network_block_all"):
            target = rootfs / f.lstrip("/")
            if target.is_symlink() or not target.exists():
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
                target.write_text(Path(f).read_text())

    hn = meta["hostname"]
    hosts = rootfs / "etc/hosts"
    try:
        hosts.write_text(f"127.0.0.1 localhost {hn}\n::1 localhost ip6-localhost\n")
    except OSError:
        pass

    old = mk("/.meld-sandbox/oldroot")
    os.chdir(rootfs)
    pivot_root(".", ".meld-sandbox/oldroot")
    os.chdir("/")
    umount("/.meld-sandbox/oldroot", MNT_DETACH)
    os.rmdir("/.meld-sandbox/oldroot")


def run_init(meta: dict, sbdir: Path):
    """We are pid 1 of the new pid namespace."""
    setup_rootfs(meta, sbdir)
    socket.sethostname(meta["hostname"])
    if meta.get("network_block_all"):
        subprocess.run(["ip", "link", "set", "lo", "up"], check=False)

    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "xterm-256color",
        "HOSTNAME": meta["hostname"], "PYTHONPATH": "/.meld-sandbox/lib",
        "MELD_SANDBOX_SANDBOX_ID": meta["id"],
        "MELD_SANDBOX_MEMORY_GB": str(meta["memory"]),
        "OPENBLAS_NUM_THREADS": str(meta["cpu"]),
        "OMP_NUM_THREADS": str(meta["cpu"]),
        "LP_NUM_THREADS": str(min(meta["cpu"], 8)),
    }
    env.update(meta.get("env") or {})
    env["PYTHONPATH"] = "/.meld-sandbox/lib"  # the daemon needs it; daemon strips it for user commands
    caps = ",".join(["-all"] + [f"+{c}" for c in config.SANDBOX_CAPS])
    argv = ["setpriv", f"--bounding-set={caps}", f"--inh-caps=-all", "--no-new-privs",
            sys.executable, "-m", "meldsandbox.daemon"]
    os.makedirs("/root", exist_ok=True)
    daemon = subprocess.Popen(argv, env=env, cwd="/root", stdin=subprocess.DEVNULL)

    def forward(sig, _frm):
        try:
            os.kill(-1, sig)  # every process in our pid namespace
        except ProcessLookupError:
            pass

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    while True:
        try:
            pid, status = os.wait()
        except ChildProcessError:
            return 0
        except InterruptedError:
            continue
        if pid == daemon.pid:
            log(f"daemon exited status={status}")
            return os.waitstatus_to_exitcode(status)


def main():
    sbdir = Path(sys.argv[1])
    meta = json.loads((sbdir / "meta.json").read_text())
    if meta.get("cpus"):
        os.sched_setaffinity(0, meta["cpus"])
    flags = CLONE_NEWNS | CLONE_NEWUTS | CLONE_NEWIPC | CLONE_NEWPID
    if meta.get("network_block_all"):
        flags |= CLONE_NEWNET
    os.unshare(flags)
    pid = os.fork()
    if pid == 0:
        try:
            code = run_init(meta, sbdir)
        except BaseException as e:  # noqa
            log(f"init failed: {e!r}")
            code = 125
        os._exit(code)

    # shim
    (sbdir / "init.pid").write_text(str(pid))
    signal.signal(signal.SIGTERM, lambda *_: os.kill(pid, signal.SIGTERM))
    while True:
        try:
            _, status = os.waitpid(pid, 0)
            break
        except InterruptedError:
            continue
    code = os.waitstatus_to_exitcode(status)
    (sbdir / "exit.json").write_text(json.dumps({"code": code, "at": time.time()}))
    log(f"init exited code={code}")


if __name__ == "__main__":
    main()
