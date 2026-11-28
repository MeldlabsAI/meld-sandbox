"""Guest-only demo portal. Preview access is authenticated by the Meld proxy."""
import argparse
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import uuid

ROOT = Path(__file__).parent
LOCK = threading.Lock()


def read_state():
    path = ROOT / "notes.json"
    return json.loads(path.read_text()) if path.exists() else {"notes": []}


def append_note(author, text):
    with LOCK, (ROOT / "notes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state()
        state["notes"].append({"author": author, "text": text})
        temp = ROOT / f"notes-{uuid.uuid4().hex}.tmp"
        with temp.open("w") as f:
            f.write(json.dumps(state, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        temp.replace(ROOT / "notes.json")
    return state


PAGE = """<!doctype html><html lang="en"><meta charset="utf-8">
<title>Personal Agent Workspace</title><style>
body{font:17px system-ui;max-width:850px;margin:3rem auto;padding:1rem;background:#f6f8fb}
article{background:white;padding:1rem;margin:1rem 0;border-radius:12px}
textarea{box-sizing:border-box;width:100%;height:100px}button{padding:10px 20px;margin:10px 0}
</style><h1>Your persistent workspace</h1>
<p>Agent work and your notes survive stopping and restarting this computer.</p>
<article><h2>Human takeover</h2><textarea id="note" placeholder="Leave a note for your agent"></textarea>
<button id="save">Save note</button><span id="status"></span></article><section id="notes"></section>
<script>
async function refresh(){let r=await fetch('api/state');let s=await r.json();
let list=document.getElementById('notes');list.replaceChildren();
for(let n of s.notes){let a=document.createElement('article');let h=document.createElement('h3');
h.textContent=n.author;let p=document.createElement('p');p.textContent=n.text;a.append(h,p);list.append(a)}}
document.getElementById('note').oninput=()=>document.getElementById('status').textContent='Unsaved';
document.getElementById('save').onclick=async()=>{let text=document.getElementById('note').value;
let r=await fetch('api/notes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});
document.getElementById('status').textContent=r.ok?'Saved':'Failed';await refresh()};refresh();
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, data, content_type="application/json"):
        payload = data.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/":
            self.respond(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/api/state":
            with LOCK:
                self.respond(200, json.dumps(read_state(), ensure_ascii=False))
        elif self.path == "/api/health":
            self.respond(200, '{"version":2}')
        else:
            self.respond(404, '{}')

    def do_POST(self):
        if self.path != "/api/notes":
            return self.respond(404, '{}')
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                raise ValueError("Body must be between 1 and 65536 bytes")
            text = json.loads(self.rfile.read(size))["text"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Nonempty text required")
            self.respond(200, json.dumps(append_note("human", text), ensure_ascii=False))
        except (ValueError, KeyError, TypeError) as exc:
            self.respond(400, json.dumps({"error": str(exc)}))

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--note", help="Append a deterministic agent task result instead of serving HTTP")
    args = p.parse_args()
    if args.note is not None:
        print(json.dumps(append_note("agent", args.note), ensure_ascii=False))
    else:
        ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
