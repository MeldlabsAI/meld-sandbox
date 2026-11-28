import argparse
import json
import os
import sys
from pathlib import Path

from .sdk import Client, Error


def out(x):
    if isinstance(x, list): x = [getattr(i, "data", i) for i in x]
    if hasattr(x, "data"): x = x.data
    print(json.dumps(x, indent=2, ensure_ascii=False))


def pairs(items):
    result = {}
    for item in items or []:
        k, sep, v = item.partition("=")
        if not sep: raise SystemExit(f"expected key=value, got {item!r}")
        result[k] = v
    return result


def main():
    p = argparse.ArgumentParser(prog="meld-sandbox", description="Meld Sandbox CLI")
    p.add_argument("--url", default=os.getenv("MELD_SANDBOX_URL", "http://127.0.0.1:3000"))
    p.add_argument("--key", default=os.getenv("MELD_SANDBOX_API_KEY", "dev-key"))
    sp = p.add_subparsers(dest="command", required=True)

    def spec_args(c):
        c.add_argument("--name"); c.add_argument("--cpu", type=int, default=1)
        c.add_argument("--memory", type=float, default=1); c.add_argument("--disk", type=float, default=2)
        c.add_argument("--image"); c.add_argument("--snapshot"); c.add_argument("--block-network", action="store_true")
        c.add_argument("--allow-domain", action="append", default=[], help="egress allowlist entry (repeatable)")
        c.add_argument("--label", action="append", help="key=value (repeatable)")
        c.add_argument("--env", action="append", help="KEY=VALUE (repeatable)")
        c.add_argument("--secret", action="append", default=[], help="secret NAME[:PATH] to mount (repeatable)")
        c.add_argument("--volume", action="append", default=[], help="NAME:PATH[:ro] (repeatable)")
        c.add_argument("--stopped", action="store_true"); c.add_argument("--idle-timeout", type=int)

    c = sp.add_parser("create"); spec_args(c); c.add_argument("--fork-from"); c.add_argument("--no-wait", action="store_true")
    b = sp.add_parser("batch", help="create COUNT environments asynchronously"); b.add_argument("count", type=int); spec_args(b)
    ls = sp.add_parser("list"); ls.add_argument("--label", action="append"); ls.add_argument("--state")
    for name in ("get", "start", "stop", "pause", "resume", "archive", "delete"):
        q = sp.add_parser(name); q.add_argument("id")
    dl = sp.add_parser("delete-by-label"); dl.add_argument("label", nargs="+", help="key=value")
    lb = sp.add_parser("label", help="replace an environment's labels"); lb.add_argument("id"); lb.add_argument("label", nargs="*")
    fk = sp.add_parser("fork"); fk.add_argument("id"); fk.add_argument("--count", type=int, default=1); fk.add_argument("--label", action="append")
    e = sp.add_parser("exec"); e.add_argument("id"); e.add_argument("shell_command", nargs=argparse.REMAINDER); e.add_argument("--timeout", type=float)
    lg = sp.add_parser("logs", help="guest console log"); lg.add_argument("id"); lg.add_argument("-f", "--follow", action="store_true")
    u = sp.add_parser("upload"); u.add_argument("id"); u.add_argument("local"); u.add_argument("remote")
    d = sp.add_parser("download"); d.add_argument("id"); d.add_argument("remote"); d.add_argument("local")
    s = sp.add_parser("snapshot"); s.add_argument("id"); s.add_argument("name")
    pv = sp.add_parser("preview", help="create a shareable preview link"); pv.add_argument("id"); pv.add_argument("port", type=int)
    pv.add_argument("--expires-in", type=int, default=3600); pv.add_argument("--public", action="store_true")

    im = sp.add_parser("image", help="build and manage images").add_subparsers(dest="image_command", required=True)
    ib = im.add_parser("build"); ib.add_argument("name"); ib.add_argument("--base"); ib.add_argument("--dockerfile", type=Path)
    ib.add_argument("--run", action="append", default=[], help="build step (repeatable)"); ib.add_argument("--disk", type=float, default=8)
    ib.add_argument("--wait", action="store_true")
    im.add_parser("list")
    il = im.add_parser("logs"); il.add_argument("name"); il.add_argument("version", type=int)
    idel = im.add_parser("delete"); idel.add_argument("name"); idel.add_argument("version", type=int)

    vo = sp.add_parser("volume").add_subparsers(dest="volume_command", required=True)
    vc = vo.add_parser("create"); vc.add_argument("name"); vc.add_argument("size", type=float)
    vo.add_parser("list")
    vd = vo.add_parser("delete"); vd.add_argument("name")

    se = sp.add_parser("secret").add_subparsers(dest="secret_command", required=True)
    ss = se.add_parser("set", help="value is read from stdin"); ss.add_argument("name")
    se.add_parser("list")
    sd = se.add_parser("delete"); sd.add_argument("name")

    po = sp.add_parser("pool").add_subparsers(dest="pool_command", required=True)
    ps = po.add_parser("set"); ps.add_argument("name"); ps.add_argument("count", type=int)
    ps.add_argument("--cpu", type=int, default=1); ps.add_argument("--memory", type=float, default=1)
    ps.add_argument("--disk", type=float, default=2); ps.add_argument("--image"); ps.add_argument("--block-network", action="store_true")
    po.add_parser("list")
    pd = po.add_parser("delete"); pd.add_argument("name")

    sp.add_parser("me")

    a = p.parse_args()
    client = Client(a.url, a.key)

    def spec(a):
        volumes = []
        for v in a.volume:
            parts = v.split(":")
            if len(parts) not in (2, 3): raise SystemExit(f"--volume expects NAME:PATH[:ro], got {v!r}")
            volumes.append({"volume": parts[0], "path": parts[1], "read_only": len(parts) == 3 and parts[2] == "ro"})
        secrets = [{"name": n, **({"path": path} if path else {})} for n, _, path in (s.partition(":") for s in a.secret)]
        return dict(name=a.name, cpu=a.cpu, memory=a.memory, disk=a.disk, image=a.image, snapshot=a.snapshot,
                    network_block_all=a.block_network, network_allow_domains=a.allow_domain, labels=pairs(a.label),
                    env=pairs(a.env), secrets=secrets, volumes=volumes, start=not a.stopped, idle_timeout=a.idle_timeout)
    try:
        if a.command == "create": out(client.create(fork_from=a.fork_from, wait=not a.no_wait, **spec(a)))
        elif a.command == "batch": out(client.batch(a.count, **spec(a)))
        elif a.command == "list": out(client.environments(labels=pairs(a.label), state=a.state))
        elif a.command == "get": out(client.get(a.id))
        elif a.command in ("start", "stop", "pause", "resume", "archive"):
            out(getattr(client.get(a.id), a.command)())
        elif a.command == "delete": out(client.get(a.id).delete())
        elif a.command == "delete-by-label": out(client.delete_by_label(pairs(a.label)))
        elif a.command == "label": out(client.get(a.id).update(labels=pairs(a.label)))
        elif a.command == "fork": out(client.get(a.id).fork(a.count, labels=pairs(a.label)))
        elif a.command == "exec":
            if not a.shell_command: p.error("exec requires a command after ID")
            r = client.get(a.id).exec(" ".join(a.shell_command), timeout=a.timeout)
            sys.stdout.write(r["result"]); raise SystemExit(0 if r["exit_code"] == 0 else 1)
        elif a.command == "logs":
            env = client.get(a.id)
            if a.follow:
                for chunk in env.stream_console(): sys.stdout.write(chunk); sys.stdout.flush()
            else:
                sys.stdout.write(env.console_logs())
        elif a.command == "upload": out(client.get(a.id).upload(a.local, a.remote))
        elif a.command == "download": print(client.get(a.id).download(a.remote, a.local))
        elif a.command == "snapshot": out(client.get(a.id).snapshot(a.name))
        elif a.command == "preview": out(client.get(a.id).create_preview(a.port, expires_in=a.expires_in, public=a.public))
        elif a.command == "image":
            if a.image_command == "build":
                if bool(a.base) == bool(a.dockerfile): p.error("image build needs exactly one of --base or --dockerfile")
                img = client.create_image(a.name, base=a.base, steps=[{"run": r} for r in a.run], disk=a.disk,
                                          dockerfile=a.dockerfile.read_text() if a.dockerfile else None)
                out(client.wait_image(a.name, img["version"]) if a.wait else img)
            elif a.image_command == "list": out(client.images())
            elif a.image_command == "logs": sys.stdout.write(client.image_logs(a.name, a.version))
            else: out(client.delete_image(a.name, a.version))
        elif a.command == "volume":
            if a.volume_command == "create": out(client.create_volume(a.name, a.size))
            elif a.volume_command == "list": out(client.volumes())
            else: out(client.delete_volume(a.name))
        elif a.command == "secret":
            if a.secret_command == "set": out(client.set_secret(a.name, sys.stdin.read().rstrip("\n")))
            elif a.secret_command == "list": out(client.secrets())
            else: out(client.delete_secret(a.name))
        elif a.command == "pool":
            if a.pool_command == "set":
                out(client.set_pool(a.name, a.count, cpu=a.cpu, memory=a.memory, disk=a.disk, image=a.image,
                                    network_block_all=a.block_network))
            elif a.pool_command == "list": out(client.pools())
            else: out(client.delete_pool(a.name))
        elif a.command == "me": out(client.me())
    except Error as e:
        print(f"error: {e}", file=sys.stderr); raise SystemExit(1)


if __name__ == "__main__": main()
