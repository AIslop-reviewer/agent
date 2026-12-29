#!/usr/bin/env python3
import fnmatch
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ROOT = Path(
    os.environ.get("PR_REVIEWER_HOME", str(Path.home() / ".local/share/pr-reviewer"))
).expanduser()
SECRET_FILE = Path(
    os.environ.get("PR_REVIEWER_SECRET_FILE", str(ROOT / "webhook-secret"))
).expanduser()
DB = Path(os.environ.get("PR_REVIEWER_DB", str(ROOT / "queue.db"))).expanduser()
HOST = os.environ.get("PR_REVIEWER_HOST", "127.0.0.1")
PORT = int(os.environ.get("PR_REVIEWER_PORT", "18997"))
WEBHOOK_PATH = os.environ.get("PR_REVIEWER_WEBHOOK_PATH", "/github-webhook")
WORKERS = max(1, int(os.environ.get("PR_REVIEWER_WORKERS", "2")))
MAX_ATTEMPTS = max(1, int(os.environ.get("PR_REVIEWER_MAX_ATTEMPTS", "4")))
RETRY_DELAY = max(1, int(os.environ.get("PR_REVIEWER_RETRY_DELAY", "300")))
ALLOWED_REPOS = [
    item.strip()
    for item in os.environ.get("PR_REVIEWER_ALLOWED_REPOS", "").split(",")
    if item.strip()
]
RUNNER = Path(
    os.environ.get("PR_REVIEWER_RUNNER", str(Path(__file__).resolve().parent / "runner.py"))
).expanduser()

DB_LOCK = threading.Lock()
SECRET = b""


class ReuseAddrThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def repo_allowed(repo, patterns):
    if not isinstance(repo, str) or not REPO_RE.match(repo):
        return False
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return False
    if not patterns:
        return True
    return any(fnmatch.fnmatchcase(repo, pattern) for pattern in patterns)


def init_db(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS jobs ("
        "id INTEGER PRIMARY KEY, "
        "delivery TEXT UNIQUE, "
        "repo TEXT NOT NULL DEFAULT '', "
        "pr INTEGER NOT NULL, "
        "state TEXT NOT NULL DEFAULT 'pending', "
        "attempts INTEGER NOT NULL DEFAULT 0, "
        "next_at REAL NOT NULL DEFAULT 0)"
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "repo" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN repo TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE jobs SET state='pending' WHERE state='running'")


def db():
    return sqlite3.connect(DB, timeout=30)


def enqueue_job(conn, delivery, repo, pr):
    if conn.execute("SELECT 1 FROM jobs WHERE delivery=? LIMIT 1", (delivery,)).fetchone():
        return False
    existing = conn.execute(
        "SELECT id FROM jobs WHERE repo=? AND pr=? AND state='pending' ORDER BY id LIMIT 1",
        (repo, pr),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE jobs SET delivery=?, attempts=0, next_at=0 WHERE id=?",
            (delivery, existing[0]),
        )
    else:
        conn.execute("INSERT INTO jobs(delivery,repo,pr) VALUES(?,?,?)", (delivery, repo, pr))
    return True


def claim_next_job(conn, now=None):
    if now is None:
        now = time.time()
    job = conn.execute(
        "SELECT id,repo,pr,attempts FROM jobs "
        "WHERE state='pending' AND next_at<=? AND repo!='' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM jobs r WHERE r.state='running' AND r.repo=jobs.repo AND r.pr=jobs.pr"
        ") "
        "ORDER BY attempts ASC, next_at ASC, id ASC LIMIT 1",
        (now,),
    ).fetchone()
    if job:
        conn.execute(
            "UPDATE jobs SET state='running', attempts=attempts+1 WHERE id=?",
            (job[0],),
        )
    return job


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != WEBHOOK_PATH:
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
            if event == "pull_request" and payload.get("action") in (
                "opened",
                "reopened",
                "synchronize",
                "ready_for_review",
            ):
                repo = payload.get("repository", {}).get("full_name", "")
                if repo_allowed(repo, ALLOWED_REPOS):
                    pr = int(payload["number"])
                    with DB_LOCK:
                        with db() as c:
                            enqueue_job(c, delivery, repo, pr)
            self.send_response(202)
            self.end_headers()
            self.wfile.write(b"accepted")
        except Exception as e:
            print("request failed:", repr(e), flush=True)
            self.send_error(400)

    def log_message(self, fmt, *args):
        print(fmt % args, flush=True)


def worker(worker_id):
    while True:
        with DB_LOCK:
            with db() as c:
                job = claim_next_job(c)
        if not job:
            time.sleep(3)
            continue
        job_id, repo, pr, prev_attempts = job
        attempt = prev_attempts + 1
        print(
            f"[w{worker_id}] start job={job_id} repo={repo} pr={pr} attempt={attempt}/{MAX_ATTEMPTS}",
            flush=True,
        )
        try:
            env = {
                **os.environ,
                "REVIEW_ATTEMPT": str(attempt),
                "REVIEW_MAX_ATTEMPTS": str(MAX_ATTEMPTS),
            }
            result = subprocess.run(
                [sys.executable, str(RUNNER), repo, str(pr)],
                env=env,
                timeout=2100,
            )
            ok = result.returncode == 0
        except Exception as e:
            print(
                f"[w{worker_id}] review failed job={job_id} repo={repo} pr={pr}: {e!r}",
                flush=True,
            )
            ok = False
        with DB_LOCK:
            with db() as c:
                if ok:
                    c.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
                    state = "done"
                else:
                    state = "failed" if attempt >= MAX_ATTEMPTS else "pending"
                    c.execute(
                        "UPDATE jobs SET state=?, next_at=? WHERE id=?",
                        (state, time.time() + RETRY_DELAY, job_id),
                    )
        print(
            f"[w{worker_id}] finish job={job_id} repo={repo} pr={pr} state={state} attempt={attempt}/{MAX_ATTEMPTS}",
            flush=True,
        )


def main():
    global SECRET
    ROOT.mkdir(parents=True, exist_ok=True)
    SECRET = SECRET_FILE.read_bytes().strip()
    if not SECRET:
        raise RuntimeError(f"Webhook secret file is empty: {SECRET_FILE}")
    with DB_LOCK:
        with db() as c:
            init_db(c)
    for i in range(WORKERS):
        threading.Thread(target=worker, args=(i + 1,), daemon=True).start()
    scope = ",".join(ALLOWED_REPOS) if ALLOWED_REPOS else "*"
    print(
        f"starting webhook server on {HOST}:{PORT}{WEBHOOK_PATH} "
        f"workers={WORKERS} allowed_repos={scope}",
        flush=True,
    )
    ReuseAddrThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
