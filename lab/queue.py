"""Durable jobs, worker presence, and expiring leases."""

from contextlib import contextmanager
import sqlite3
import time
import uuid

LEASE_SECONDS = 45
PRESENCE_SECONDS = 60
MAX_ATTEMPTS = 3
ROLES = ("fast", "reason", "cpu", "diagnostic")


class QueueError(ValueError):
    pass


class Queue:
    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, prompt TEXT NOT NULL,
                    profile TEXT NOT NULL, status TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    worker TEXT, lease TEXT, expires REAL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    output TEXT, error TEXT, duration_ms INTEGER,
                    input_tokens INTEGER, output_tokens INTEGER
                );
                CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(status, created);
                CREATE TABLE IF NOT EXISTS nodes (
                    id TEXT PRIMARY KEY, seen REAL NOT NULL,
                    roles TEXT NOT NULL, model TEXT NOT NULL,
                    arch TEXT NOT NULL, cores INTEGER, memory_mib INTEGER,
                    ready INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0
                );
            """)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def expire(db, now):
        db.execute("""
            UPDATE jobs SET
                status=CASE WHEN attempts>=? THEN 'failed' ELSE 'queued' END,
                error=CASE WHEN attempts>=? THEN 'Worker repeatedly disconnected' END,
                worker=NULL, lease=NULL, expires=NULL, updated=?
            WHERE status='running' AND expires<=?
        """, (MAX_ATTEMPTS, MAX_ATTEMPTS, now, now))

    def recover_expired(self):
        with self.connection(write=True) as db:
            self.expire(db, self.clock())

    def submit(self, prompt, profile):
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 16_000:
            raise QueueError("Enter a prompt of 1 to 16,000 characters.")
        if profile not in ("auto", *ROLES):
            raise QueueError("Choose a valid model profile.")
        now = self.clock()
        job_id = uuid.uuid4().hex
        with self.connection(write=True) as db:
            self.expire(db, now)
            if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0] >= 100:
                raise QueueError("The queue is full.")
            db.execute(
                "INSERT INTO jobs(id,prompt,profile,status,created,updated) VALUES(?,?,?,'queued',?,?)",
                (job_id, prompt.strip(), profile, now, now),
            )
        return job_id

    def claim(self, node_id, roles, info):
        now = self.clock()
        with self.connection(write=True) as db:
            self.expire(db, now)
            db.execute("""
                INSERT INTO nodes(id,seen,roles,model,arch,cores,memory_mib,ready)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET seen=excluded.seen, roles=excluded.roles,
                    model=excluded.model, arch=excluded.arch, cores=excluded.cores,
                    memory_mib=excluded.memory_mib, ready=excluded.ready
            """, (node_id, now, ",".join(roles), info["model"], info["arch"],
                  info["cores"], info["memory_mib"], info["ready"]))
            paused = db.execute("SELECT paused FROM nodes WHERE id=?", (node_id,)).fetchone()[0]
            busy = db.execute(
                "SELECT 1 FROM jobs WHERE worker=? AND status='running'", (node_id,)
            ).fetchone()
            if paused or busy or not info["ready"] or not roles:
                return None
            profiles = list(roles)
            if any(role != "diagnostic" for role in roles):
                profiles.append("auto")
            placeholders = ",".join("?" for _ in profiles)
            job = db.execute(f"""
                SELECT id, prompt, profile FROM jobs
                WHERE status='queued' AND profile IN ({placeholders})
                ORDER BY (profile='auto'), created, id LIMIT 1
            """, profiles).fetchone()
            if job is None:
                return None
            lease = uuid.uuid4().hex
            db.execute("""
                UPDATE jobs SET status='running', worker=?, lease=?, expires=?,
                    attempts=attempts+1, updated=? WHERE id=?
            """, (node_id, lease, now + LEASE_SECONDS, now, job["id"]))
            return dict(job, lease=lease)

    def renew(self, node_id, job_id, lease):
        now = self.clock()
        with self.connection(write=True) as db:
            db.execute("UPDATE nodes SET seen=? WHERE id=?", (now, node_id))
            updated = db.execute("""
                UPDATE jobs SET expires=?
                WHERE id=? AND worker=? AND lease=? AND status='running' AND expires>?
            """, (now + LEASE_SECONDS, job_id, node_id, lease, now))
            return updated.rowcount == 1

    def finish(self, node_id, job_id, lease, result):
        now = self.clock()
        ok = result["error"] is None
        with self.connection(write=True) as db:
            updated = db.execute("""
                UPDATE jobs SET status=?, updated=?, output=?, error=?,
                    duration_ms=?, input_tokens=?, output_tokens=?, lease=NULL, expires=NULL
                WHERE id=? AND worker=? AND lease=? AND status='running' AND expires>?
            """, ("done" if ok else "failed", now, result["output"], result["error"],
                  result["duration_ms"], result["input_tokens"], result["output_tokens"],
                  job_id, node_id, lease, now))
            return updated.rowcount == 1

    def change_job(self, job_id, action):
        if action == "cancel":
            statement = """
                UPDATE jobs SET status='cancelled', lease=NULL, expires=NULL, updated=?
                WHERE id=? AND status IN ('queued','running')
            """
        else:
            statement = """
                UPDATE jobs SET status='queued', attempts=0, worker=NULL, updated=?,
                    output=NULL, error=NULL, duration_ms=NULL, input_tokens=NULL, output_tokens=NULL
                WHERE id=? AND status IN ('failed','cancelled')
            """
        with self.connection(write=True) as db:
            return db.execute(statement, (self.clock(), job_id)).rowcount == 1

    def set_paused(self, node_id, paused):
        with self.connection(write=True) as db:
            return db.execute(
                "UPDATE nodes SET paused=? WHERE id=?", (paused, node_id)
            ).rowcount == 1

    def job(self, job_id):
        with self.connection() as db:
            row = db.execute("""
                SELECT id,prompt,profile,status,created,updated,worker,attempts,
                    output,error,duration_ms,input_tokens,output_tokens FROM jobs WHERE id=?
            """, (job_id,)).fetchone()
            return dict(row) if row else None

    def snapshot(self):
        now = self.clock()
        with self.connection() as db:
            jobs = db.execute("""
                SELECT id,profile,status,created,updated,worker,attempts
                FROM jobs ORDER BY created DESC, id DESC LIMIT 30
            """).fetchall()
            nodes = db.execute("""
                SELECT id,seen,roles,model,arch,cores,memory_mib,ready,paused,seen>? AS online
                FROM nodes ORDER BY id
            """, (now - PRESENCE_SECONDS,)).fetchall()
            return {"jobs": [dict(job) for job in jobs], "nodes": [dict(node) for node in nodes]}

    def counts(self):
        with self.connection() as db:
            jobs = dict(db.execute("SELECT status,count(*) FROM jobs GROUP BY status").fetchall())
            nodes = db.execute("SELECT count(*) FROM nodes WHERE seen>?",
                               (self.clock() - PRESENCE_SECONDS,)).fetchone()[0]
        return {
            "online": nodes,
            "queued": jobs.get("queued", 0),
            "running": jobs.get("running", 0),
            "done": jobs.get("done", 0),
        }
