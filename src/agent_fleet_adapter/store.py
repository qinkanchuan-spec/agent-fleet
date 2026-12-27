"""Local SQLite inbox/outbox for the node adapter (no tokens persisted)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid


def now_ts() -> float:
    return time.time()


class AdapterStore:
    """Durable local state:

    inbox:  claimed tasks (task JSON + lease, local lifecycle state)
    outbox: pending control-plane writes (kind + payload), retried with backoff
    meta:   monotonic checkpoint sequence per task tracking is in inbox row
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS inbox(
          task_id TEXT PRIMARY KEY, task_json TEXT NOT NULL,
          fencing_token INTEGER NOT NULL, lease_expires TEXT,
          local_state TEXT NOT NULL, checkpoint_seq INTEGER NOT NULL DEFAULT 0,
          outcome TEXT, execution_outcome TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox(
          event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
          payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fleet_messages(
          message_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at REAL NOT NULL);
        """)
        # Migration for DBs created before execution_outcome existed.
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(inbox)").fetchall()}
        if "execution_outcome" not in cols:
            self.conn.execute("ALTER TABLE inbox ADD COLUMN execution_outcome TEXT")
        self.conn.commit()

    def put_inbox(self, task: dict) -> None:
        lease = task.get("lease") or {}
        new_fence = int(lease.get("fencing_token", 0))
        with self.lock:
            existing = self.conn.execute("SELECT fencing_token FROM inbox WHERE task_id=?",
                                         (task["task_id"],)).fetchone()
            if existing is None:
                self.conn.execute(
                    """INSERT INTO inbox(task_id,task_json,fencing_token,lease_expires,local_state,checkpoint_seq,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (task["task_id"], json.dumps(task, sort_keys=True), new_fence,
                     lease.get("expires_at"), "claimed", 0, now_ts(), now_ts()))
            elif int(existing["fencing_token"]) != new_fence:
                # Re-claimed under a NEW fencing token: this is a fresh attempt.
                # Reset lifecycle + clear stale execution outcome, but PRESERVE
                # the task-level checkpoint sequence (control plane requires
                # strictly increasing checkpoint sequences per task).
                self.conn.execute(
                    """UPDATE inbox SET task_json=?, fencing_token=?, lease_expires=?,
                       local_state='claimed', outcome=NULL, execution_outcome=NULL, updated_at=?
                       WHERE task_id=?""",
                    (json.dumps(task, sort_keys=True), new_fence, lease.get("expires_at"), now_ts(), task["task_id"]))
            else:
                self.conn.execute(
                    """UPDATE inbox SET task_json=?, lease_expires=?, updated_at=? WHERE task_id=?""",
                    (json.dumps(task, sort_keys=True), lease.get("expires_at"), now_ts(), task["task_id"]))
            self.conn.commit()

    def save_execution_outcome(self, task_id: str, outcome: dict) -> None:
        """Persist the executor outcome immediately after it returns.

        Restart then resumes only outbox delivery - the executor is not
        re-run for this attempt. This remains at-least-once: a crash between
        executor side effects and this write can still re-run the executor,
        so real executors MUST be idempotent.
        """
        with self.lock:
            self.conn.execute(
                "UPDATE inbox SET execution_outcome=?, local_state='executed', updated_at=? WHERE task_id=?",
                (json.dumps(outcome, sort_keys=True), now_ts(), task_id))
            self.conn.commit()

    def get_execution_outcome(self, task_id: str):
        with self.lock:
            row = self.conn.execute("SELECT execution_outcome FROM inbox WHERE task_id=?", (task_id,)).fetchone()
            if not row or not row["execution_outcome"]:
                return None
            return json.loads(row["execution_outcome"])

    def get_inbox(self, task_id: str):
        with self.lock:
            row = self.conn.execute("SELECT * FROM inbox WHERE task_id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def list_inbox(self, states=None):
        with self.lock:
            if states:
                q = "SELECT * FROM inbox WHERE local_state IN (%s) ORDER BY created_at" % ",".join("?" * len(states))
                rows = self.conn.execute(q, list(states)).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM inbox ORDER BY created_at").fetchall()
            return [dict(r) for r in rows]

    def set_local_state(self, task_id: str, state: str, outcome: str | None = None):
        with self.lock:
            self.conn.execute("UPDATE inbox SET local_state=?, outcome=COALESCE(?,outcome), updated_at=? WHERE task_id=?",
                              (state, outcome, now_ts(), task_id))
            self.conn.commit()

    def next_checkpoint_seq(self, task_id: str) -> tuple:
        """Return (seq, cp_id) with seq = previous+1 persisted atomically."""
        with self.lock:
            row = self.conn.execute("SELECT checkpoint_seq FROM inbox WHERE task_id=?", (task_id,)).fetchone()
            seq = int(row["checkpoint_seq"]) + 1 if row else 1
            self.conn.execute("UPDATE inbox SET checkpoint_seq=?, updated_at=? WHERE task_id=?", (seq, now_ts(), task_id))
            self.conn.commit()
            return seq, f"cp-{task_id[-8:]}-{seq}"

    def enqueue(self, task_id: str, kind: str, payload: dict) -> str:
        eid = "evt-" + uuid.uuid4().hex
        with self.lock:
            self.conn.execute(
                "INSERT INTO outbox(event_id,task_id,kind,payload,attempts,next_attempt_at,created_at) VALUES(?,?,?,?,0,?,?)",
                (eid, task_id, kind, json.dumps(payload, sort_keys=True), now_ts(), now_ts()))
            self.conn.commit()
            return eid

    def due_outbox(self, limit: int = 20):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM outbox WHERE next_attempt_at<=? ORDER BY created_at LIMIT ?",
                (now_ts(), limit)).fetchall()
            return [dict(r) for r in rows]

    def delete_outbox(self, event_id: str):
        with self.lock:
            self.conn.execute("DELETE FROM outbox WHERE event_id=?", (event_id,))
            self.conn.commit()

    def reschedule(self, event_id: str, delay: float, error: str):
        with self.lock:
            self.conn.execute(
                "UPDATE outbox SET attempts=attempts+1, next_attempt_at=?, last_error=? WHERE event_id=?",
                (now_ts() + delay, error[:500], event_id))
            self.conn.commit()

    def task_outbox_kinds(self, task_id: str):
        with self.lock:
            rows = self.conn.execute("SELECT kind FROM outbox WHERE task_id=?", (task_id,)).fetchall()
            return {r["kind"] for r in rows}

    def has_seen_message(self, message_id: str) -> bool:
        with self.lock:
            row = self.conn.execute("SELECT message_id FROM fleet_messages WHERE message_id=?", (message_id,)).fetchone()
            return row is not None

    def mark_message_seen(self, message_id: str, state: str = "seen") -> None:
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO fleet_messages(message_id,state,updated_at) VALUES(?,?,?)",
                              (message_id, state, now_ts()))
            self.conn.commit()

    def close(self):
        with self.lock:
            self.conn.close()
