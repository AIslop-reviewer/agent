#!/usr/bin/env python3
import hashlib, hmac, json, sqlite3, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path.home() / ".local/share/pr-reviewer"
ROOT.mkdir(parents=True, exist_ok=True)
SECRET = (ROOT / "webhook-secret").read_bytes().strip()
DB = ROOT / "queue.db"
DB_LOCK = threading.Lock()
MAX_ATTEMPTS = 4


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.execute(
        "CREATE TABLE IF NOT EXISTS jobs ("
        "id INTEGER PRIMARY KEY, "
        "delivery TEXT UNIQUE, "
        "pr INTEGER NOT NULL, "
        "state TEXT NOT NULL DEFAULT \"pending\", "
        "attempts INTEGER NOT NULL DEFAULT 0, "
        "next_at REAL NOT NULL DEFAULT 0)"
    )
    return c


with DB_LOCK:
    with db() as c:
        c.execute("UPDATE jobs SET state='pending' WHERE state='running'")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/github-webhook":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 1048576:
                self.send_error(413)
                return
            body = self.rfile.read(length)
            sig = self.headers.get("X-Hub-Signature-256", "")
            expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                self.send_error(401)
                return
            payload = json.loads(body)
            event = self.headers.get("X-GitHub-Event", "")
            delivery = self.headers.get("X-GitHub-Delivery", "")
            if not delivery:
                self.send_error(400)
                return
            if (
                event == "pull_request"
                and payload.get("action") in ("opened", "reopened", "synchronize", "ready_for_review")
                and payload.get("repository", {}).get("full_name") == "dyaskur/planetlogi"
            ):
                pr = int(payload["number"])
                with DB_LOCK:
                    with db() as c:
                        if not c.execute("SELECT 1 FROM jobs WHERE delivery=? LIMIT 1", (delivery,)).fetchone():
                            existing = c.execute(
                                "SELECT id FROM jobs WHERE pr=? AND state='pending' ORDER BY id LIMIT 1",
                                (pr,),
                            ).fetchone()
                            if existing:
                                c.execute(
                                    "UPDATE jobs SET delivery=?, attempts=0, next_at=0 WHERE id=?",
                                    (delivery, existing[0]),
                                )
                            else:
                                c.execute("INSERT INTO jobs(delivery,pr) VALUES(?,?)", (delivery, pr))
            self.send_response(202)
            self.end_headers()
            self.wfile.write(b"accepted")
        except Exception as e:
            print("request failed:", repr(e), flush=True)
            self.send_error(400)

    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)


def worker():
    while True:
        with DB_LOCK:
            with db() as c:
                job = c.execute(
                    "SELECT id,pr,attempts FROM jobs "
                    "WHERE state='pending' AND next_at<=? "
                    "AND pr NOT IN (SELECT pr FROM jobs WHERE state='running') "
                    "ORDER BY attempts ASC, next_at ASC, id ASC LIMIT 1",
                    (time.time(),),
                ).fetchone()
                if job:
                    c.execute(
                        "UPDATE jobs SET state='running', attempts=attempts+1 WHERE id=?",
                        (job[0],),
                    )
        if not job:
            time.sleep(3)
            continue
        try:
            result = subprocess.run(
                ["/usr/bin/python3", str(ROOT / "runner.py"), str(job[1])],
                timeout=1800,
            )
            ok = result.returncode == 0
        except Exception as e:
            print("review failed:", repr(e), flush=True)
            ok = False
        with DB_LOCK:
            with db() as c:
                if ok:
                    c.execute("UPDATE jobs SET state='done' WHERE id=?", (job[0],))
                else:
                    next_attempts = job[2] + 1
                    c.execute(
                        "UPDATE jobs SET state=?, next_at=? WHERE id=?",
                        ("failed" if next_attempts >= MAX_ATTEMPTS else "pending", time.time() + 300, job[0]),
                    )


threading.Thread(target=worker, daemon=True).start()
ThreadingHTTPServer(("127.0.0.1", 18997), Handler).serve_forever()
