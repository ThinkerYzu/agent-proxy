"""Track session-owned OpenCode automations via snapshots and prompt delivery."""

from __future__ import annotations

import re
import time
from urllib.parse import urlencode

from agentproxy.opencode_api import OpenCodeError
from agentproxy.turn_tracker import TASK_UNKNOWN

POLL_INTERVAL_S = 0.75


def automation_snapshot(api, cwd):
    """Return project automations, or None when OpenCode disables access."""
    path = "/api/experimental/automation?" + urlencode({"directory": cwd})
    try:
        return api.request("GET", path)["data"]
    except OpenCodeError as exc:
        if exc.status == 403:
            return None
        raise


class AutomationJobs:
    def __init__(self, api, cwd, tracker, emit, clock=time.monotonic):
        self.api = api
        self.cwd = cwd
        self.tracker = tracker
        self.emit = emit
        self.clock = clock
        self.next_poll = clock()
        self.started_ms = int(time.time() * 1000)
        self.initialized = False
        self.checkpoints: dict[str, int] = {}
        self.running: dict[str, str] = {}
        self.pending: dict[tuple[str, str], str] = {}
        self.finished: dict[str, tuple[str, int | None, str | None]] = {}

    @staticmethod
    def task_id(automation_id: str, run: int) -> str:
        return f"opencode-automation:{automation_id}:{run}"

    def queued(self, session, inbox, metadata):
        info = metadata.get("automation")
        if metadata.get("source") != "automation" or not isinstance(info, dict):
            return
        native_id, run = info.get("id"), info.get("run")
        if not isinstance(native_id, str) or not isinstance(run, int) or run < 1:
            return
        key = (session, inbox)
        if key in self.pending:
            return
        task = self.running.get(native_id) or self.task_id(native_id, run)
        self.pending[key] = task
        self.checkpoints[native_id] = max(run, self.checkpoints.get(native_id, 0))
        self.emit(self.tracker.start_task(task, TASK_UNKNOWN, summary=info.get("name")))

    def cause(self, session, inbox):
        return self.pending.get((session, inbox))

    def delivered(self, session, inbox, status="completed"):
        task = self.pending.pop((session, inbox), None)
        if task is None or task in self.running.values() or task in self.pending.values():
            return
        self.end(task, self.finished.get(task, (status, None, None)))

    def poll(self, sessions):
        now = self.clock()
        if now < self.next_poll:
            return
        self.next_poll = now + POLL_INTERVAL_S
        data = automation_snapshot(self.api, self.cwd)
        self.observe(data or [], sessions)

    def observe(self, rows, sessions):
        seen = set()
        for row in rows:
            if row.get("sessionID") not in sessions:
                continue
            native_id, run = row.get("id"), row.get("runCount")
            if not isinstance(native_id, str) or not isinstance(run, int):
                continue
            action = row.get("action") or {}
            if action.get("type") not in ("shell", "code"):
                # Updating a definition's action does not interrupt a run.
                if native_id in self.running and row.get("running") is True:
                    seen.add(native_id)
                continue
            seen.add(native_id)
            old_run = self.checkpoints.get(native_id, 0)
            active = self.running.get(native_id)
            if row.get("running") is True:
                if active is None:
                    # Shell checkpoints at admission, code at completion.
                    index = run if action["type"] == "shell" and run > old_run else run + 1
                    active = self.task_id(native_id, index)
                    self.running[native_id] = active
                    self.emit(self.tracker.start_task(active, TASK_UNKNOWN, summary=row.get("name"),
                                                       command=action.get("command")))
            elif active is not None:
                self.running.pop(native_id)
                self.end(active, self.outcome(row))
            elif self.initialized and run > old_run and row.get("lastOutcome") is not None:
                last = row.get("lastRunAt")
                if native_id in self.checkpoints or isinstance(last, (float, int)) and last >= self.started_ms:
                    # A short run can finish between snapshots. Report its
                    # latest recorded completion without replaying history.
                    task = self.task_id(native_id, run)
                    self.emit(self.tracker.start_task(task, TASK_UNKNOWN, summary=row.get("name"),
                                                       command=action.get("command")))
                    self.end(task, self.outcome(row))
            self.checkpoints[native_id] = max(run, old_run)

        for native_id in self.running.keys() - seen:
            self.end(self.running.pop(native_id), ("stopped", None, None))
        self.initialized = True

    def end(self, task, result):
        if task in self.pending.values():
            self.finished[task] = result
            return
        self.finished.pop(task, None)
        self.emit(self.tracker.end_task(task, *result))

    @staticmethod
    def outcome(row):
        if row.get("status") == "paused":
            return "stopped", None, None
        status = {"fired": "completed", "late": "completed", "failed": "failed"}.get(
            row.get("lastOutcome"), "stopped",
        )
        output = row.get("lastOutput")
        if not isinstance(output, str):
            return status, None, None
        match = re.match(r"^Exit code: (-?\d+)\n", output) if row["action"]["type"] == "shell" else None
        exit_code = int(match[1]) if match else None
        return status, exit_code, output[-256:]
