"""Map one OpenCode native server session to the agent-proxy stream."""

from __future__ import annotations

from dataclasses import dataclass
import time
from urllib.parse import quote

from agentproxy.opencode_api import OpenCodeError, session_path
from agentproxy.opencode_automation import AutomationJobs
from agentproxy.commands import ANSWER, CANCEL, STATUS, Rejection, parse_command, tagged
from agentproxy.fallback import STALL_AFTER_S
from agentproxy.opencode_input import form_questions
from agentproxy.orphans import orphan_end_event
from agentproxy.submit_queue import SubmitQueue
from agentproxy.turn_tracker import CANCEL_INTERRUPT, CANCEL_WITHDRAWN, TASK_AGENT, CancelError

AGENT_OPENCODE = "opencode"
EXECUTION_END = {
    "session.execution.succeeded": ("completed", "success"),
    "session.execution.failed": ("failed", "error"),
    "session.execution.interrupted": ("cancelled", "cancelled"),
}
CHILD_REPORT_GRACE_S = 8


@dataclass
class ChildExecution:
    task_id: str
    last_activity: float
    finished_at: float | None = None
    status: str = "completed"



class OpenCodeProxy:
    def __init__(self, session_id, api, tracker, emitter, reaper=None,
                 *, kill_orphans=False, inputs=None, approvals=False, automation_cwd=None, clock=time.monotonic):
        self.session_id = session_id
        self.api = api
        self.path = session_path(session_id)
        self.tracker = tracker
        self.emitter = emitter
        self.reaper = reaper
        self.kill_orphans = kill_orphans
        self.inputs = inputs
        self.approvals = approvals
        self.emitter.input_requests = inputs
        self.clock = clock
        self.queue = SubmitQueue()
        self.prompt_id = None
        self.last_activity = clock()
        self.closed = False
        self.failed = False
        self.root_executing = False
        self.tools: dict[tuple[str, str, str], tuple[str, object]] = {}
        self.children: dict[str, tuple[str, str | None, dict | None]] = {}
        self.child_work: dict[str, ChildExecution] = {}
        self.child_seq = 0
        self.reports: dict[tuple[str, str], tuple[str, str]] = {}
        self.automations = (AutomationJobs(api, automation_cwd, tracker, self.emit, clock)
                            if automation_cwd is not None else None)


    def announce_ready(self):
        event = {"type": "ready", "agent": AGENT_OPENCODE, "session_id": self.session_id,
                 "permissions": {"bypass": False}}
        if self.inputs is not None:
            event["capabilities"] = {"user_input": True}
        if self.approvals:
            event["capabilities"]["permission_approvals"] = True
        if self.automations is not None:
            event.setdefault("capabilities", {})["automation_jobs"] = True
        self.emitter.emit(event)

    def emit(self, events, ref=None):
        for event in tagged(events, ref):
            self.emitter.emit(event)

    def reject(self, error, ref=None):
        self.emit([{"type": "error", "error": error}], ref)

    def fail(self, reason):
        if self.failed:
            return
        self.failed = True
        self.queue.drain()
        if self.inputs is not None:
            self.emit(self.inputs.close("error"))
        self.emit(self.tracker.fail_session(reason))
        if self.reaper is not None:
            self.emit([orphan_end_event(event) for event in self.reaper.shutdown(kill=self.kill_orphans)])

    def on_stdin_line(self, line):
        if self.failed:
            return
        command = parse_command(line)
        if isinstance(command, Rejection):
            self.reject(command.reason, command.ref)
        elif command.kind == STATUS:
            state = {"type": "state", **self.tracker.snapshot()}
            if self.inputs is not None:
                state["input_requests"] = self.inputs.snapshot()
            if self.reaper is not None:
                state["orphans"] = [process.to_wire() for process in self.reaper.alive()]
            self.emit([state], command.ref)
        elif command.kind == CANCEL:
            self.cancel(command.turn, command.ref)
        elif command.kind == ANSWER:
            self.answer(command)
        else:
            turn, events = self.tracker.submit(command.text)
            self.emit(events, command.ref)
            self.queue.accept(turn)
            self.send_prompt()

    def cancel(self, turn_id, ref):
        try:
            action, events = self.tracker.cancel(turn_id)
        except CancelError as exc:
            self.reject(str(exc), ref)
            return
        turn = self.tracker.turn(turn_id)
        self.emit([{"type": "ack", "turn": turn.ref()}], ref)
        if action == CANCEL_WITHDRAWN:
            self.queue.withdraw(turn_id)
        elif action == CANCEL_INTERRUPT:
            self.interrupt()
        elif turn is self.tracker.typed_turn and self.prompt_id is not None:
            try:
                self.api.request("DELETE", self.path + "/inbox/" + quote(self.prompt_id, safe=""))
            except OpenCodeError as exc:
                # It may have been delivered already. The delivery handler
                # will interrupt that exact turn once it sees the inbox ID.
                if exc.status not in (404, 409):
                    raise
            else:
                self.prompt_id = None
                self.emit(self.tracker.end_typed_turn("cancel:withdrawn", "cancelled"))
        self.emit(events)

    def interrupt(self):
        turn = self.tracker.running_turn
        if turn.interrupt_sent:
            return
        turn.interrupt_sent = True
        self.api.request("POST", self.path + "/interrupt?resume=true")
        if self.inputs is not None:
            self.close_inputs(self.session_id, "cancelled", deliver=True)

    def send_prompt(self):
        report_pending = any(child.finished_at is not None for child in self.child_work.values())
        if (self.root_executing or self.prompt_id is not None or report_pending
                or self.reports or (self.automations is not None and self.automations.pending)
                or self.queue.is_empty):
            return
        turn = self.queue.take()
        self.tracker.mark_typed(turn)
        self.last_activity = self.clock()
        try:
            response = self.api.request("POST", self.path + "/prompt",
                                        {"text": turn.text, "delivery": "queue"})
        except OpenCodeError as exc:
            # A definitive HTTP rejection does not affect later submissions.
            # A transport fault may have admitted the prompt, so fail closed.
            if exc.status not in (400, 404, 409, 502):
                raise
            self.emit(self.tracker.end_turn(turn.id, "opencode:failed", "error", error=str(exc)))
            return
        prompt_id = response.get("data", {}).get("id")
        if not isinstance(prompt_id, str) or not prompt_id:
            raise OpenCodeError("OpenCode accepted a prompt without an inbox ID")
        self.prompt_id = prompt_id

    def on_messages(self, messages):
        for event in messages:
            self.on_event(event["type"], event.get("data") or {})
        self.send_prompt()

    def on_event(self, kind, data):
        if kind == "form.created":
            data = data.get("form") or {}
        session = data.get("sessionID")
        if not isinstance(session, str):
            return
        if kind == "session.created":
            parent = data.get("parentID")
            if parent == self.session_id or isinstance(parent, str) and parent in self.children:
                self.remember_child(session, parent, data.get("title"))
        if session != self.session_id and session not in self.children:
            if kind != "session.execution.started" or not self.find_child(session):
                return
        if kind == "session.inbox.enqueued":
            self.on_enqueue(session, data)
        elif kind == "session.execution.started":
            if session == self.session_id:
                if self.root_executing:
                    raise OpenCodeError("OpenCode started an overlapping root execution")
                self.root_executing = True
                self.last_activity = self.clock()
            else:
                self.start_child(session)
        elif kind == "session.inbox.delivered":
            self.on_delivery(session, data["inboxID"])
        elif kind == "session.inbox.cancelled":
            inbox = data.get("inboxID")
            self.reports.pop((session, inbox), None)
            if self.automations is not None:
                self.automations.delivered(session, inbox, "stopped")
            if session == self.session_id and data.get("inboxID") == self.prompt_id and self.prompt_id is not None:
                self.prompt_id = None
                self.emit(self.tracker.end_typed_turn("cancel:withdrawn", "cancelled"))
        elif kind in EXECUTION_END:
            self.end_execution(session, kind, data)
        elif kind in ("permission.asked", "form.created"):
            self.on_request(kind, session, data)
        elif kind in ("permission.replied", "form.replied", "form.cancelled"):
            if self.inputs is not None:
                native_id = data.get("requestID") if kind == "permission.replied" else data.get("id")
                family = "permission" if kind == "permission.replied" else "form"
                self.emit(self.inputs.resolve((family, session, native_id)))
        elif kind.startswith(("session.tool.", "session.text.", "session.reasoning.", "session.step.",
                              "session.retry.")):
            self.on_update(session, kind, data)

    def open_unowned(self, cause=None):
        if self.root_executing and self.tracker.running_turn is None:
            _, events = self.tracker.open_unowned(caused_by=cause)
            self.emit(events)

    def find_child(self, session):
        """Resolve ancestry when a resumed child has no creation event in this stream."""
        lineage = []
        seen = set()
        current = session
        while current != self.session_id and current not in self.children:
            if current in seen:
                return False
            seen.add(current)
            try:
                info = self.api.request("GET", session_path(current))["data"]
            except OpenCodeError as exc:
                if exc.status == 404:
                    return False
                raise
            parent = info.get("parentID")
            if not isinstance(parent, str) or not parent:
                return False
            lineage.append((current, parent, info.get("title")))
            current = parent
        for child, parent, title in reversed(lineage):
            self.remember_child(child, parent, title)
        return True

    def remember_child(self, child, parent, title=None):
        if child not in self.children:
            owner = self.owner(parent)
            self.children[child] = (parent, title, owner.ref() if owner else None)

    def owner(self, session):
        if session == self.session_id:
            return self.tracker.running_turn
        ref = self.children[session][2]
        return self.tracker.turn(ref["id"]) if ref else None

    def start_child(self, session):
        now = self.clock()
        child = self.child_work.get(session)
        if child is None or child.finished_at is not None:
            self.child_seq += 1
            task_id = f"opencode-agent-{self.child_seq}"
            self.child_work[session] = ChildExecution(task_id, now)
            self.emit(self.tracker.start_task(task_id, TASK_AGENT, summary=self.children[session][1]))
            if child is not None:
                self.emit(self.tracker.end_task(child.task_id, child.status))
        else:
            child.last_activity = now

    def finish_child(self, session):
        child = self.child_work.pop(session, None)
        if child is not None:
            self.emit(self.tracker.end_task(child.task_id, child.status))

    def on_enqueue(self, session, data):
        item = data.get("item") or {}
        if session != self.session_id and item.get("type") == "user":
            self.start_child(session)
        if item.get("type") != "synthetic":
            return
        metadata = (item.get("payload") or {}).get("metadata") or {}
        if self.automations is not None:
            self.automations.queued(session, data["inboxID"], metadata)
        child = metadata.get("childID")
        job = self.child_work.get(child)
        if (metadata.get("source") == "subagent" and metadata.get("state") != "running"
                and job is not None and self.children[child][0] == session):
            self.reports[(session, data["inboxID"])] = (child, job.task_id)

    def on_delivery(self, session, inbox):
        report = self.reports.pop((session, inbox), None)
        if session == self.session_id:
            self.last_activity = self.clock()
            if self.prompt_id is not None and inbox == self.prompt_id:
                # OpenCode can finish prior work and deliver a queued inbox
                # item inside the same execution (observed after fork).
                previous = self.tracker.running_turn
                if previous is not None:
                    self.close_inputs(self.session_id, "backend_closed")
                    self.emit(self.tracker.end_turn(previous.id, "opencode:inbox_boundary", "success"))
                self.prompt_id = None
                self.root_executing = True
                self.emit(self.tracker.bind_typed())
                if self.tracker.running_turn.cancel_requested:
                    self.interrupt()
            else:
                cause = report[1] if report else None
                if cause is None and self.automations is not None:
                    cause = self.automations.cause(session, inbox)
                self.open_unowned(cause)
        if self.automations is not None:
            self.automations.delivered(session, inbox)
        if report:
            child, task_id = report
            job = self.child_work.get(child)
            if job is not None and job.task_id == task_id and job.finished_at is not None:
                self.finish_child(child)

    def end_execution(self, session, kind, data):
        status, outcome = EXECUTION_END[kind]
        self.close_inputs(session, "backend_closed")
        self.tools = {key: value for key, value in self.tools.items() if key[0] != session}
        if session != self.session_id:
            child = self.child_work.get(session)
            if child is not None:
                child.status = "stopped" if status == "cancelled" else status
                child.finished_at = self.clock()
            return
        self.open_unowned()
        turn = self.tracker.running_turn
        self.root_executing = False
        if turn is not None:
            error = data.get("error")
            if isinstance(error, dict):
                error = error.get("message") or (error.get("data") or {}).get("message")
            if outcome == "error" and not isinstance(error, str):
                error = "OpenCode reported an execution failure"
            self.emit(self.tracker.end_turn(turn.id, f"opencode:{status}", outcome, error=error))

    def on_update(self, session, kind, data):
        if session == self.session_id:
            self.last_activity = self.clock()
            self.open_unowned()
        elif session in self.child_work:
            self.child_work[session].last_activity = self.clock()
        turn = self.tracker.running_turn
        visible = session == self.session_id and turn is not None
        if kind in ("session.text.delta", "session.reasoning.delta") and visible:
            delta = data.get("delta")
            if isinstance(delta, str):
                event_type = "text" if kind == "session.text.delta" else "thinking"
                self.emitter.emit({"type": event_type, "turn": turn.ref(), "text": delta})
        if not kind.startswith("session.tool."):
            return
        key = (session, data.get("assistantMessageID"), data.get("id"))
        if not isinstance(key[1], str) or not isinstance(key[2], str):
            return
        wire_id = f"{key[1]}:{key[2]}"
        if kind == "session.tool.input.started":
            self.tools.setdefault(key, (data.get("name", "tool"), None))
        elif kind == "session.tool.called":
            name, _ = self.tools.get(key, ("tool", None))
            self.tools[key] = (name, data.get("input") or {})
            if visible:
                self.emitter.emit({"type": "tool_use", "turn": turn.ref(), "tool_use_id": wire_id,
                                   "tool": name, "input": data.get("input") or {}})
        elif kind in ("session.tool.success", "session.tool.failed", "session.tool.progress"):
            name, _ = self.tools.get(key, ("tool", None))
            metadata = data.get("metadata") or {}
            child = metadata.get("sessionID")
            if name == "subagent" and isinstance(child, str):
                self.remember_child(child, session)
                if metadata.get("status") == "running" and child not in self.child_work:
                    self.start_child(child)
            if kind != "session.tool.progress":
                self.tools.pop(key, None)
                if visible:
                    self.emitter.emit({"type": "tool_result", "turn": turn.ref(), "tool_use_id": wire_id,
                                       "content": data.get("content", data.get("error")),
                                       "is_error": kind == "session.tool.failed"})

    def answer(self, command):
        if self.inputs is None:
            self.reject("user input is not enabled", command.ref)
            return
        try:
            request, native = self.inputs.accept(command.request, command.answers, command.dismiss)
        except ValueError as exc:
            self.reject(str(exc), command.ref)
            return
        self.emit([{"type": "ack", "turn": request.turn, "request": request.id}], command.ref)
        reason = "dismissed" if command.dismiss else "answered"
        self.emit(self.inputs.send(request, native, reason))
        self.emit(self.inputs.resolve(request.key, reason))
        self.last_activity = self.clock()
        child = self.child_work.get(request.key[1])
        if child is not None:
            child.last_activity = self.last_activity

    def close_inputs(self, session, reason, *, deliver=False):
        if self.inputs is not None:
            for request in list(self.inputs.requests.values()):
                if request.key[1] == session:
                    if deliver and request.state == "pending":
                        request.deliver(None, reason)
                    self.emit(self.inputs.resolve(request.key, reason))

    def reply(self, method, path, body=None):
        try:
            self.api.request(method, path, body)
        except OpenCodeError as exc:
            if exc.status not in (404, 409):
                raise

    def on_request(self, kind, session, data):
        turn = self.owner(session)
        active = turn is not None and not turn.cancel_requested and not self.closed
        native_id = data.get("id")
        if not isinstance(native_id, str) or not native_id:
            raise OpenCodeError("OpenCode input request did not carry an ID")
        quoted = quote(native_id, safe="")
        if kind == "permission.asked":
            path = f"{session_path(session)}/permission/{quoted}/reply"

            def deliver(native, reason):
                approved = native is not None and native.get("permission") == ["Allow once"]
                self.reply("POST", path, {"decision": "once" if approved else "reject"})

            source = data.get("source") or {}
            tool_key = (session, source.get("messageID"), source.get("id"))
            tool, operation = self.tools.get(tool_key, (data.get("action") or "operation", {}))
            unattended = (data.get("metadata") or {}).get("unattended") is True
            if active and self.approvals and source.get("type") == "tool" and not unattended:
                details = {**operation, "resources": data.get("resources") or []} if isinstance(operation, dict) else {
                    "input": operation, "resources": data.get("resources") or [],
                }
                event = self.inputs.add_permission(("permission", session, native_id), turn.ref(), {
                    "agent": AGENT_OPENCODE, "tool": tool, "operation": details,
                }, deliver)
                if event:
                    self.emitter.emit(event)
            else:
                deliver(None, "dismissed")
            return
        path = f"{session_path(session)}/form/{quoted}"
        if not active or self.inputs is None or (data.get("metadata") or {}).get("kind") != "question":
            self.reply("DELETE", path)
            return

        def deliver(native, reason):
            if native is None:
                self.reply("DELETE", path)
            else:
                self.reply("POST", path + "/reply", {"answer": convert(native)})

        try:
            questions, convert = form_questions(data)
            event = self.inputs.add(("form", session, native_id), turn.ref(), questions,
                                    AGENT_OPENCODE, True, deliver)
        except ValueError:
            self.reply("DELETE", path)
            return
        if event:
            self.emitter.emit(event)

    def on_stdin_eof(self):
        self.closed = True
        if self.inputs is not None:
            self.emit(self.inputs.close("dismissed"))

    def poll_orphans(self):
        if self.reaper is not None:
            started, ended = self.reaper.poll()
            self.emit([{"type": "orphan_start", "process": process.to_wire()} for process in started]
                      + [orphan_end_event(event) for event in ended])

    def on_tick(self):
        self.poll_orphans()
        if self.automations is not None:
            self.automations.poll(self.children.keys() | {self.session_id})
        if self.inputs is not None:
            self.emit(self.inputs.tick())
        now = self.clock()
        blocked = {request.key[1] for request in self.inputs.requests.values()} if self.inputs else set()
        if (self.root_executing or self.prompt_id is not None) and self.session_id not in blocked:
            if now - self.last_activity >= STALL_AFTER_S:
                raise OpenCodeError("OpenCode did not finish the root execution")
        overdue = []
        for session, child in self.child_work.items():
            if child.finished_at is not None and now - child.finished_at >= CHILD_REPORT_GRACE_S:
                overdue.append(session)
            elif child.finished_at is None and session not in blocked and now - child.last_activity >= STALL_AFTER_S:
                raise OpenCodeError("OpenCode did not finish a child execution")
        if overdue:
            active = self.api.request("GET", "/api/session/active")["data"]
            for session in overdue:
                if session not in active:
                    self.finish_child(session)
                    self.reports = {key: value for key, value in self.reports.items() if value[0] != session}
                else:
                    self.child_work[session].finished_at = now
        self.send_prompt()

    def should_stop(self):
        return (self.closed and not self.root_executing and self.prompt_id is None
                and self.queue.is_empty and not self.child_work and not self.reports
                and (self.automations is None or not (self.automations.running or self.automations.pending)))
