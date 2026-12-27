"""Node adapter loop: claim -> inbox -> running -> execute -> checkpoint ->
result/failed, with durable outbox retries and strict error handling.

Error policy:
  - AuthError (401/403): step_once still propagates it (callers/tests can
    observe it), but run_forever does NOT exit permanently: it logs the
    code, backs off (30s doubling to 300s, re-reading the token file via
    the status reporter's retry path when configured), and resumes once
    a credential works again.  Only an explicit stop ends the loop.
  - ConflictError with stale_fencing_token: the local write is abandoned
    (old executor must not write the authoritative ledger); task marked
    "superseded" locally. terminal_state_conflict: stop the current task.
    Other 409 codes (result_conflict/failure_conflict/checkpoint_*):
    stop the current write and mark the local row "conflict".
  - BadRequestError (400): bug/quarantine - stops that task, logged.
  - TransientError (network/5xx): the write stays in the outbox and is
    retried with exponential backoff; claiming pauses while outbox is dirty
    for the affected task.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timezone

from .client import AuthError, BadRequestError, Client, ConflictError, TransientError
from .config import AdapterConfig
from .executor import DemoNoopExecutor, Executor, ExecutionOutcome
from .gateway_executor import build_executor_from_env
from .messenger import build_messenger
from .status_reporter import (AUTH_BACKOFF_BASE_SECONDS, AUTH_BACKOFF_MAX_SECONDS,
                              StatusReporter, make_local_session_activity_loader)
from .store import AdapterStore

TERMINAL_CODES = {"terminal_state_conflict"}


def _lease_expired(row) -> bool:
    exp = row.get("lease_expires")
    if not exp:
        return False
    try:
        exp_dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if exp_dt.tzinfo is None:
        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
    return exp_dt <= datetime.now(timezone.utc)


def _outcome_to_dict(o) -> dict:
    return {"ok": bool(o.ok), "result_ref": o.result_ref or "",
            "checkpoints": [[int(s), str(sm)[:2000]] for (s, sm) in (o.checkpoints or ())],
            "error": o.error, "stopped": bool(o.stopped),
            "decision": getattr(o, "decision", None)}


def _outcome_from_dict(d) -> ExecutionOutcome:
    return ExecutionOutcome(ok=bool(d.get("ok")), result_ref=str(d.get("result_ref") or ""),
                            checkpoints=tuple((int(s), str(sm)) for s, sm in (d.get("checkpoints") or [])),
                            error=d.get("error"), stopped=bool(d.get("stopped")),
                            decision=d.get("decision"))
STALE_CODES = {"stale_fencing_token"}


def _log(msg: str):
    # Logs carry node_id/task_id/error codes only - never tokens.
    try:
        sys.stderr.write(msg + "\n"); sys.stderr.flush()
    except Exception:
        pass


def _backoff(cfg: AdapterConfig, attempts: int) -> float:
    return min(cfg.backoff_max_seconds, cfg.backoff_base_seconds * (2 ** attempts))


class NodeAdapter:
    def __init__(self, cfg: AdapterConfig, executor: Executor | None = None,
                 client: Client | None = None, store: AdapterStore | None = None,
                 status_reporter: StatusReporter | None = None):
        self.cfg = cfg
        self.executor = executor or DemoNoopExecutor()
        self.client = client or Client(cfg.control_url, cfg.node_token, cfg.request_timeout_seconds)
        self.store = store or AdapterStore(cfg.db_path)
        if status_reporter is not None:
            self.status_reporter = status_reporter
        elif cfg.status_enabled:
            # Opt-in only: disabled configs keep the exact old behaviour
            # (no reporter, no extra CLI calls, no status HTTP requests).
            self.status_reporter = StatusReporter(
                self.client, cfg.node_id, cfg.status_agent_map,
                openclaw_bin=cfg.status_openclaw_bin,
                openclaw_prefix=cfg.status_openclaw_prefix,
                interval_seconds=cfg.status_interval_seconds,
                # Local-list CLI timeout/cache are decoupled from the
                # control-plane request timeout: ``agents list`` takes
                # ~33s on real nodes and is cached for 5 minutes.
                timeout_seconds=cfg.status_local_list_timeout_seconds,
                local_list_cache_seconds=cfg.status_local_list_cache_seconds,
                token_file=cfg.node_token_file,
                token_refresh_seconds=cfg.status_token_refresh_seconds,
                # Ledger-backed lighting as union fallback: in this process
                # task_started/task_finished keep the in-memory set exact,
                # but the ledger union also covers tasks this adapter
                # instance did not start itself.  Loader failures skip
                # the sync instead of greying a busy card (ADR-0006).
                active_task_loader=self.client.get_active_tasks,
                # Independently-working nodes also light: union locally
                # active sessions (metadata-only scan; terminal rows
                # only within the recent grace, cron never, None-status
                # only within the short unknown window) mapped to
                # this node's cards.
                session_activity_loader=make_local_session_activity_loader(
                    cfg.status_sessions_root,
                    cfg.status_session_running_minutes,
                    cfg.status_session_unknown_minutes,
                    recent_minutes=cfg.status_session_recent_minutes),
            )
        else:
            self.status_reporter = None
        # ADR-0011：消息总线轮询（缺省关闭）。开启时每轮投递本节点消息；
        # 失败不阻塞任务循环（AuthError 向上传播，与主循环一致）。
        self.messenger = build_messenger(
            cfg, self.client, executor=self.executor, store=self.store)
        self._stop = False
        self._auth_failed = False
        self._auth_backoff_attempts = 0
        self._cancelled_tasks = set()
        self._status_thread = None
        self._status_background = False

    # -- lifecycle ------------------------------------------------------------
    def stop(self):
        self._stop = True

    def close(self):
        if self.status_reporter is not None:
            if self._status_thread is not None and self._status_thread.is_alive():
                self.status_reporter.stop()
                self._status_thread.join(timeout=5.0)
            elif self._stop and not self.status_reporter.offline_sent:
                # Normal stop in step-driven mode: best-effort offline.
                self.status_reporter.report_offline_best_effort()
        self.store.close()

    # -- one full cycle ---------------------------------------------------------
    def step_once(self) -> dict:
        """Flush outbox, run claimed inbox work, then claim new tasks.

        Returns a small status dict. AuthError propagates to the caller.
        """
        summary = {"flushed": 0, "executed": 0, "claimed": 0, "auth_failed": False}
        if self.status_reporter is not None and not self._status_background:
            try:
                self.status_reporter.maybe_sync()
            except AuthError:
                self._auth_failed = True
                summary["auth_failed"] = True
                raise
        self._flush_outbox(summary)
        if self._stop:
            return summary
        if self.messenger is not None:
            try:
                self.messenger.poll_once()
            except AuthError:
                self._auth_failed = True
                summary["auth_failed"] = True
                raise
            except Exception:
                pass
        self._execute_pending(summary)
        if self._stop:
            return summary
        # claim new work only when not auth-failed
        try:
            tasks = self.client.claim(self.cfg.node_id, self.cfg.capabilities, self.cfg.max_tasks_per_claim)
        except AuthError:
            self._auth_failed = True
            summary["auth_failed"] = True
            raise
        except TransientError:
            return summary
        except ConflictError as e:
            _log(f"adapter node={self.cfg.node_id} claim_conflict code={e.code}")
            return summary
        for task in tasks:
            self.store.put_inbox(task)
            summary["claimed"] += 1
        if tasks:
            self._execute_pending(summary)
        return summary

    def _auth_backoff_delay(self) -> float:
        delay = AUTH_BACKOFF_BASE_SECONDS * (2 ** self._auth_backoff_attempts)
        return min(AUTH_BACKOFF_MAX_SECONDS, delay)

    def _wait_auth_backoff(self) -> bool:
        """Sleep out the adapter auth backoff (interruptible by stop()).

        Returns False when stop() was requested."""
        delay = self._auth_backoff_delay()
        self._auth_backoff_attempts += 1
        deadline = time.monotonic() + delay
        while not self._stop:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))
        return not self._stop

    def _reload_reporter_token(self):
        """Let the status reporter re-read its token file (if any) so a
        renewed credential is adopted before the next claim/flush."""
        if self.status_reporter is None:
            return
        try:
            self.status_reporter._reload_token_from_file()
        except Exception:
            pass

    def run_forever(self):
        """Polling loop.  Auth errors back off and retry (never silently,
        never busy-looping); only stop() ends the loop."""
        _log(f"adapter start node={self.cfg.node_id} executor={self.executor.name} "
             f"poll={self.cfg.poll_interval_seconds}s")
        if self.status_reporter is not None:
            try:
                # Credential self-refresh first (only when a token file is
                # configured): the periodic reporter loop would otherwise
                # refresh at its start, but the adapter performs its own
                # initial sync here before starting that thread.  --once
                # and step-driven modes never refresh through this hook
                # unless run_forever() is driving the reporter.
                self.status_reporter.refresh_credential_now()
                # Startup calibration with the empty active set clears any
                # stale busy left by a previous crash.
                self.status_reporter.sync_once()
            except AuthError as e:
                # Do not stop permanently: the background reporter loop is
                # already backing off/re-reading its token file; keep the
                # adapter alive on the same policy and resume on success.
                self._auth_failed = True
                _log(f"adapter node={self.cfg.node_id} AUTH_FAILED source=status "
                     f"status={e.status} code={e.code} retrying")
            # Always start the background status thread, even when the
            # startup refresh/sync failed with 401: the reporter owns its
            # own auth backoff + token-file reload, so status heartbeats
            # resume automatically once a renewed credential is in place.
            self._status_background = True
            self._status_thread = threading.Thread(
                target=self.status_reporter.run_forever,
                kwargs={"initial_sync": False, "refresh_on_start": False},
                daemon=True,
            )
            self._status_thread.start()
        while not self._stop:
            try:
                self.step_once()
                if self._auth_failed:
                    self._auth_failed = False
                    self._auth_backoff_attempts = 0
                    _log(f"adapter node={self.cfg.node_id} auth_recovered code=ok")
            except AuthError as e:
                self._auth_failed = True
                _log(f"adapter node={self.cfg.node_id} AUTH_FAILED status={e.status} code={e.code} "
                     f"backoff={int(self._auth_backoff_delay())}s retrying")
                self._reload_reporter_token()
                if not self._wait_auth_backoff():
                    break
                continue
            except Exception as e:  # defensive: keep loop alive, log type only
                _log(f"adapter node={self.cfg.node_id} internal type={type(e).__name__}")
            if (self.status_reporter is not None and self.status_reporter.auth_failed
                    and not self._auth_failed):
                # The reporter thread owns its own auth backoff/retry; the
                # adapter just pauses claiming (poll sleep below) and keeps
                # the process alive instead of exiting on reporter auth.
                _log(f"adapter node={self.cfg.node_id} reporter_auth_failed retrying in background")
            if self._stop:
                break
            time.sleep(max(0.0, self.cfg.poll_interval_seconds))
        if self._status_thread is not None:
            self.status_reporter.stop()
            self._status_thread.join(timeout=5.0)
            self._status_background = False
        _log(f"adapter stopped node={self.cfg.node_id} auth_failed={self._auth_failed}")

    # -- outbox flush -------------------------------------------------------------
    def _flush_outbox(self, summary):
        for row in self.store.due_outbox(limit=50):
            if self._stop:
                return
            try:
                self._dispatch(row["kind"], row["task_id"], _loads(row["payload"]))
            except AuthError:
                self._auth_failed = True
                summary["auth_failed"] = True
                raise
            except TransientError as e:
                self.store.reschedule(row["event_id"], _backoff(self.cfg, int(row["attempts"])), str(e.code))
                continue
            except ConflictError as e:
                self._handle_conflict(row["task_id"], e)
                self.store.delete_outbox(row["event_id"])
                continue
            except BadRequestError as e:
                _log(f"adapter node={self.cfg.node_id} outbox_bad_request task={row['task_id']} code={e.code}")
                self.store.set_local_state(row["task_id"], "rejected", e.code)
                self.store.delete_outbox(row["event_id"])
                continue
            self.store.delete_outbox(row["event_id"])
            summary["flushed"] += 1
            self._after_flush(row["task_id"], row["kind"], _loads(row["payload"]))

    def _dispatch(self, kind: str, task_id: str, payload: dict):
        if kind == "running":
            return self.client.post_running(task_id, payload["fencing_token"])
        if kind == "checkpoint":
            return self.client.post_checkpoint(task_id, payload)
        if kind == "result":
            return self.client.post_result(task_id, payload["fencing_token"], payload["result_ref"],
                                           decision=payload.get("decision"))
        if kind == "failed":
            return self.client.post_failed(task_id, payload["fencing_token"], payload["error"])
        if kind == "cancellation_ack":
            return self.client.post_cancellation_ack(task_id, payload["fencing_token"], payload["outcome"])
        raise BadRequestError(400, "unknown_kind", kind)

    def _after_flush(self, task_id: str, kind: str, payload: dict):
        row = self.store.get_inbox(task_id)
        if not row:
            return
        if kind == "running" and row["local_state"] == "claimed":
            self.store.set_local_state(task_id, "running")
        elif kind == "checkpoint" and row["local_state"] in ("running", "claimed", "executed"):
            self.store.set_local_state(task_id, "checkpointed")
        elif kind == "result":
            self.store.set_local_state(task_id, "done-acked", "result")
        elif kind == "failed":
            self.store.set_local_state(task_id, "failed-acked", "failed")
        elif kind == "cancellation_ack":
            self.store.set_local_state(task_id, "cancelled-acked", payload.get("outcome", "stopped"))

    def _handle_conflict(self, task_id: str, e: ConflictError):
        if e.code in STALE_CODES:
            _log(f"adapter node={self.cfg.node_id} stale_fencing task={task_id} - abandoning local writes")
            self.store.set_local_state(task_id, "superseded", e.code)
        elif e.code in TERMINAL_CODES:
            _log(f"adapter node={self.cfg.node_id} terminal_conflict task={task_id} code={e.code}")
            self.store.set_local_state(task_id, "terminal", e.code)
        else:
            _log(f"adapter node={self.cfg.node_id} conflict task={task_id} code={e.code}")
            self.store.set_local_state(task_id, "conflict", e.code)

    # -- execution of claimed inbox tasks -----------------------------------------
    def _execute_pending(self, summary):
        for row in self.store.list_inbox(states=("claimed", "running", "checkpointed", "executed")):
            if self._stop:
                return
            # Lease already expired locally: do not execute, do not write the ledger.
            if _lease_expired(row):
                _log(f"adapter node={self.cfg.node_id} lease_expired_local task={row['task_id']} - skipping execution")
                self.store.set_local_state(row["task_id"], "expired", "lease_expired")
                continue
            # Skip tasks with undelivered outbox writes (ordering: running before checkpoint/result)
            pending_kinds = self.store.task_outbox_kinds(row["task_id"])
            if pending_kinds:
                continue
            try:
                self._execute_one(row, summary)
            except AuthError:
                raise
            except Exception as e:
                # Last-resort guard only; executor exceptions are converted to a
                # persisted failed outcome inside _execute_one and never reach here.
                _log(f"adapter node={self.cfg.node_id} execute_internal task={row['task_id']} type={type(e).__name__}")

    def _poll_cancel(self, task_id: str, fencing: int, row=None) -> bool:
        """Poll ADR-0004 node task state; True iff state is cancelling/cancelled.

        Error policy (never swallowed):
          - AuthError (401/403): propagates (operator-visible, stops loop).
          - ConflictError stale_fencing_token: our lease was superseded ->
            mark local row superseded and stop this task (return True so the
            caller abandons execution without further ledger writes).
          - other ConflictError codes: mark conflict, stop this task (True).
          - TransientError (network/5xx): treated as "not cancelled (yet)" for
            this check only; the durable outbox/claim path will surface the
            outage loudly on its next write. Logged with code.
          - 404 ControlPlaneError (no longer lease owner / task gone):
            mark superseded and stop this task (True).
        """
        try:
            task = self.client.get_node_task_state(task_id, fencing)
        except AuthError:
            raise
        except TransientError as e:
            _log(f"adapter node={self.cfg.node_id} cancel_poll_transient task={task_id} code={e.code}")
            return False
        except ConflictError as e:
            if e.code in STALE_CODES:
                _log(f"adapter node={self.cfg.node_id} cancel_poll_stale task={task_id} - lease superseded")
                self.store.set_local_state(task_id, "superseded", e.code)
            else:
                _log(f"adapter node={self.cfg.node_id} cancel_poll_conflict task={task_id} code={e.code}")
                self.store.set_local_state(task_id, "conflict", e.code)
            return True
        except BadRequestError:
            raise
        except Exception as e:
            # 404 from _call is a plain ControlPlaneError
            if getattr(e, "status", None) == 404:
                _log(f"adapter node={self.cfg.node_id} cancel_poll_not_owner task={task_id} - stopping")
                self.store.set_local_state(task_id, "superseded", "not_found")
                return True
            raise
        state = str(task.get("state", ""))
        if state in ("cancelling", "cancelled"):
            self._cancelled_tasks.add(task_id)
            return True
        return False

    def _is_cancel_requested(self, row) -> bool:
        return self._poll_cancel(row["task_id"], int(row["fencing_token"]), row)

    def note_cancellation(self, task_id: str):
        """Local cancellation hint (secondary). Primary path is ADR-0004
        polling via _poll_cancel; this hook remains for local signal sources
        and tests that do not drive the control plane."""
        self._cancelled_tasks.add(task_id)

    def _execute_one(self, row, summary):
        task_id = row["task_id"]
        task = _loads(row["task_json"])
        fencing = int(row["fencing_token"])
        if _lease_expired(row):
            _log(f"adapter node={self.cfg.node_id} lease_expired task={task_id} - not executing")
            self.store.set_local_state(task_id, "expired", "lease_expired")
            return
        # 1) report running (leased->running / checkpointed->running), durable first
        if row["local_state"] == "claimed":
            if not self._enqueue_and_try(task_id, "running", {"fencing_token": fencing}, summary):
                return
            row = self.store.get_inbox(task_id)
        # 2) resume an already-persisted outcome WITHOUT re-running the executor.
        #    At-least-once note: if a crash happens between executor side effects
        #    and save_execution_outcome, the executor may run again after restart;
        #    real executors MUST therefore be idempotent.
        saved = self.store.get_execution_outcome(task_id)
        if saved is not None:
            outcome = _outcome_from_dict(saved)
            self._deliver_outcome(task_id, fencing, outcome, summary, already_counted=True)
            return
        # 3) cancellation check before executing
        if self._is_cancel_requested(row):
            self._enqueue_and_try(task_id, "cancellation_ack",
                                  {"fencing_token": fencing, "outcome": "not_started"}, summary)
            return
        # 4) run the pluggable executor; exceptions become ONE structured failure
        status_card = self._task_agent_card(task)
        status_marked = False
        if self.status_reporter is not None and status_card:
            self.status_reporter.task_started(status_card)
            status_marked = True
        try:
            try:
                outcome: ExecutionOutcome = self.executor.execute(task, lambda: self._is_cancel_flag(task_id))
            except Exception as e:
                summary["executed"] += 1
                err = {"code": "executor_exception", "message": f"{type(e).__name__}: {str(e)[:500] or 'executor raised'}", "retryable": False}
                outcome = ExecutionOutcome(ok=False, error=err)
                # Persist BEFORE delivery: the same exception is reported exactly once;
                # a restart resumes from this outcome instead of re-running the executor.
                self.store.save_execution_outcome(task_id, _outcome_to_dict(outcome))
                _log(f"adapter node={self.cfg.node_id} executor_exception task={task_id} type={type(e).__name__} - reporting failed once")
                self._deliver_outcome(task_id, fencing, outcome, summary, already_counted=True)
                return
        finally:
            if status_marked:
                self.status_reporter.task_finished(status_card)
        summary["executed"] += 1
        # Persist the full outcome immediately, before any checkpoint/result delivery.
        self.store.save_execution_outcome(task_id, _outcome_to_dict(outcome))
        self._deliver_outcome(task_id, fencing, outcome, summary, already_counted=True)

    @staticmethod
    def _task_agent_card(task: dict) -> str:
        target = task.get("target") if isinstance(task.get("target"), dict) else {}
        lease = task.get("lease") if isinstance(task.get("lease"), dict) else {}
        card_id = target.get("agent_id") or lease.get("agent_id") or ""
        return card_id if isinstance(card_id, str) else ""

    def _deliver_outcome(self, task_id, fencing, outcome, summary, already_counted=False):
        # checkpoints (durable outbox, delivered ordered)
        for seq_hint, csummary in outcome.checkpoints:
            if self._is_cancel_flag(task_id) and not outcome.stopped:
                self._enqueue_and_try(task_id, "cancellation_ack",
                                      {"fencing_token": fencing, "outcome": "stopped"}, summary)
                return
            seq, cp_id = self.store.next_checkpoint_seq(task_id)
            payload = {"checkpoint_id": cp_id, "sequence": seq, "fencing_token": fencing, "summary": str(csummary)[:2000]}
            if not self._enqueue_and_try(task_id, "checkpoint", payload, summary):
                return
        if outcome.stopped or self._is_cancel_flag(task_id):
            self._enqueue_and_try(task_id, "cancellation_ack",
                                  {"fencing_token": fencing, "outcome": "stopped"}, summary)
            return
        if outcome.ok:
            payload = {"fencing_token": fencing, "result_ref": outcome.result_ref}
            dec = getattr(outcome, "decision", None)
            if dec is not None:
                payload["decision"] = dec
            self._enqueue_and_try(task_id, "result", payload, summary)
        else:
            err = outcome.error or {"code": "executor_error", "message": "executor failed", "retryable": True}
            self._enqueue_and_try(task_id, "failed", {"fencing_token": fencing, "error": err}, summary)

    def _is_cancel_flag(self, task_id: str) -> bool:
        if task_id in self._cancelled_tasks:
            return True
        row = self.store.get_inbox(task_id)
        if row is None:
            return False
        return self._poll_cancel(task_id, int(row["fencing_token"]), row)

    def _enqueue_and_try(self, task_id: str, kind: str, payload: dict, summary) -> bool:
        """Persist to outbox first, then attempt immediate delivery.

        Returns True if delivered (or superseded/conflict handled), False if
        the write remains queued for retry (transient) - caller stops this task.
        """
        eid = self.store.enqueue(task_id, kind, payload)
        try:
            self._dispatch(kind, task_id, payload)
        except AuthError:
            raise
        except TransientError as e:
            self.store.reschedule(eid, _backoff(self.cfg, 0), str(e.code))
            return False
        except ConflictError as e:
            self._handle_conflict(task_id, e)
            self.store.delete_outbox(eid)
            return False
        except BadRequestError as e:
            _log(f"adapter node={self.cfg.node_id} bad_request task={task_id} kind={kind} code={e.code}")
            self.store.set_local_state(task_id, "rejected", e.code)
            self.store.delete_outbox(eid)
            return False
        self.store.delete_outbox(eid)
        summary["flushed"] = summary.get("flushed", 0) + 1
        self._after_flush(task_id, kind, payload)
        return True


def _loads(s):
    import json as _json
    return _json.loads(s)


def main():
    cfg = AdapterConfig.from_env()
    # Explicit opt-in factory: demo by default; AGENT_FLEET_EXECUTOR=
    # openclaw_gateway is the only path to the real Gateway executor.
    # NodeAdapter's own default (no executor argument) stays demo.
    adapter = NodeAdapter(cfg, executor=build_executor_from_env())
    try:
        adapter.run_forever()
    finally:
        adapter.close()


if __name__ == "__main__":
    main()
