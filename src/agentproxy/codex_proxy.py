"""The wiring between the client's stdio protocol and a `codex app-server` thread.

The codex counterpart of `proxy.py`, and much smaller, because codex states
what `claude` makes `Proxy` infer: there is no screen to read, no composer
to keep clean and no transcript to match prompts against. What is left is
deciding when a prompt may go out, asking codex to interrupt a turn, the two
fallbacks that still apply, and the orphans. Every decision is here and no
process I/O is: `cli.serve_codex` owns the pipes, and the tests drive this
with a fake server's messages.

One prompt goes out at a time, and only with nothing running. Codex folds a
`turn/start` sent mid-turn into the running turn, so holding the next prompt
until the turn ends is what keeps one prompt one turn (SPEC C2).
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from agentproxy import log
from agentproxy.app_server import AppServerPeer, Message, Notification, Response, ServerRequest
from agentproxy.codex_session import CodexSession
from agentproxy.commands import ANSWER, CANCEL, STATUS, SUBMIT, Rejection, parse_command, tagged
from agentproxy.user_input import InputRequests
from agentproxy.fallback import BASIS_STALLED, BASIS_UNMATCHED, STALL_AFTER_S, UNMATCHED_AFTER_S
from agentproxy.orphans import OrphanReaper, orphan_end_event
from agentproxy.protocol import Emitter
from agentproxy.submit_queue import SubmitQueue
from agentproxy.turn_tracker import (
    CANCEL_INTERRUPT,
    CANCEL_WITHDRAWN,
    CancelError,
    TurnTracker,
)


AGENT_CODEX = "codex"

# How long a system error waits for the `error` notification that explains
# it. Codex 0.179.0 sent both within 1 ms; this only bounds a codex that
# never says why.
SYSTEM_ERROR_REASON_WAIT_S = 1.0

# `task_end.output` is a preview, as on the claude path.
TASK_OUTPUT_MAX_CHARS = 256

# Default refusals for requests this session cannot serve. User-input
# requests bypass this table only when the client enabled their bridge.
# Each refusal follows the native request schema.
_REFUSALS: dict[str, dict] = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "applyPatchApproval": {"decision": "denied"},
    "execCommandApproval": {"decision": "denied"},
    "item/permissions/requestApproval": {"permissions": {}},
    "item/tool/requestUserInput": {"answers": {}},
    "mcpServer/elicitation/request": {"action": "cancel"},
    "item/tool/call": {"success": False, "contentItems": []},
}
# JSON-RPC "method not found", for a request with no refusal of its own.
_METHOD_NOT_FOUND = -32601


def _async_questions(asked: list) -> list:
    """Codex's asynchronous questions in the shape of its `requestUserInput` ones.

    They have no ids, so each gets its position. Codex always accepts free text.
    """
    return [
        {
            "id": str(number),
            "question": question.get("title"),
            "isOther": True,
            "options": [{"label": label} for label in question["options"]]
            if isinstance(question.get("options"), list) else question.get("options"),
        } if isinstance(question, dict) else question
        for number, question in enumerate(asked)
    ]


def _answer_message(asked: list, native: dict) -> str:
    """The user message for a set of answers: each question with its answer below it."""
    return "\n\n".join(
        question["title"] + "\n" + ", ".join(native[str(number)])
        for number, question in enumerate(asked)
    )


class CodexProxy:
    """One codex thread, seen from the client's side of the pipe."""

    def __init__(
        self,
        tracker: TurnTracker,
        emitter: Emitter,
        queue: SubmitQueue,
        session: CodexSession,
        peer: AppServerPeer,
        reaper: Optional[OrphanReaper] = None,
        kill_orphans: bool = False,
        clock: Callable[[], float] = time.monotonic,
        stall_after_s: float = STALL_AFTER_S,
        unmatched_after_s: float = UNMATCHED_AFTER_S,
        inputs: Optional[InputRequests] = None,
        bypass_permissions: bool = True,
    ) -> None:
        self._tracker = tracker
        self._emitter = emitter
        self._queue = queue
        self._session = session
        self._peer = peer
        self._reaper = reaper
        self._kill_orphans = kill_orphans
        self._clock = clock
        self._stall_after_s = stall_after_s
        self._unmatched_after_s = unmatched_after_s
        self._stdin_closed = False
        self._failed = False
        # The `turn/start` waiting for its response, and when it was sent:
        # the second term of the send gate, and the unmatched clock.
        self._turn_start_id: Optional[int] = None
        self._typed_at: Optional[float] = None
        self._last_heard = clock()
        # When the session began holding a system error, waiting for its reason.
        self._system_error_at: Optional[float] = None
        self._inputs = inputs
        self._bypass_permissions = bypass_permissions
        self._emitter.input_requests = inputs
        self._permission_items = {}
        self._early_inputs: list[tuple[ServerRequest, float]] = []
        # `turn/steer` requests not yet answered, by RPC id: the key of the
        # asynchronous question each one answers, the message it carries,
        # and the turn it joins.
        self._steers: dict[int, tuple[object, str, dict]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def announce_ready(self, thread_id: str) -> None:
        """Tell the client the session is up: always the first message."""
        ready = {"type": "ready", "session_id": thread_id, "agent": AGENT_CODEX}
        if self._inputs is not None:
            ready["capabilities"] = {"user_input": True}
        if not self._bypass_permissions:
            ready["permissions"] = {"bypass": False}
            ready["capabilities"]["permission_approvals"] = True
        self._emit([ready])

    def fail(self, reason: str) -> None:
        """Close out a session that cannot continue, leaving nothing outstanding.

        The same closing as `Proxy.fail`: the running turn, everything queued,
        every task, then the orphans, abandoned or killed.
        """
        if self._failed:
            return
        self._failed = True
        log.log_text("codex-proxy", f"session failed: {reason}")
        self._queue.drain()
        self._turn_start_id = None
        if self._inputs is not None:
            self._emit(self._inputs.close("error"))
        self._early_inputs.clear()
        self._steers.clear()
        self._emit(self._tracker.fail_session(reason))
        if self._reaper is not None:
            self._emit([orphan_end_event(e) for e in self._reaper.shutdown(kill=self._kill_orphans)])

    def held_failure(self) -> Optional[str]:
        """The system error still waiting for its reason, or None.

        For the caller to report when the loop ends during that wait: the
        system error came first, and is why the session is over.
        """
        self._session.stop_awaiting_reason()
        return self._session.failure

    @property
    def failed(self) -> bool:
        return self._failed

    @property
    def has_unfinished_work(self) -> bool:
        return any(self._emitter.outstanding().values())

    # ------------------------------------------------------------------
    # Client side
    # ------------------------------------------------------------------

    def on_stdin_line(self, line: str) -> None:
        """Handle one client command, answering it before codex hears anything.

        Ignores it once the session has failed: the loop can read stdin once
        more after `on_messages` fails the session, and a prompt acknowledged
        then would never get its `turn_end`.
        """
        if self._failed:
            log.log_text("codex-proxy", "command ignored: the session has failed")
            return
        command = parse_command(line)
        if isinstance(command, Rejection):
            self._reject(command.reason, command.ref)
        elif command.kind == SUBMIT:
            turn, events = self._tracker.submit(command.text)
            self._emit(tagged(events, command.ref))
            self._queue.accept(turn)
            self._send_if_ready()
        elif command.kind == STATUS:
            state = {"type": "state", **self._tracker.snapshot()}
            if self._inputs is not None:
                state["input_requests"] = self._inputs.snapshot()
            if self._reaper is not None:
                state["orphans"] = [o.to_wire() for o in self._reaper.alive()]
            self._emit(tagged([state], command.ref))
        elif command.kind == ANSWER:
            self._answer(command)
        else:
            assert command.kind == CANCEL
            self._cancel(command.turn, command.ref)

    def on_stdin_eof(self) -> None:
        """The client closed its end; finish what is in flight and stop."""
        self._stdin_closed = True
        if self._inputs is not None:
            self._emit(self._inputs.close("dismissed"))

    def _answer(self, command) -> None:
        if self._inputs is None:
            self._reject("user input is not enabled", command.ref)
            return
        try:
            request, native = self._inputs.accept(command.request, command.answers, command.dismiss)
        except ValueError as exc:
            self._reject(str(exc), command.ref)
            return
        self._emit(tagged([{"type": "ack", "turn": request.turn, "request": request.id}], command.ref))
        self._last_heard = self._clock()
        self._emit(self._inputs.send(request, native, "dismissed" if command.dismiss else "answered"))

    def _cancel(self, turn_id: str, ref: object) -> None:
        """Answer a `cancel` by the turn's state, as `Proxy._cancel` does.

        Running: `turn/interrupt`, and the turn ends when codex says it was
        interrupted. Typed (its `turn/start` unanswered): held, and the
        interrupt goes out once the response binds it.
        """
        try:
            action, events = self._tracker.cancel(turn_id)
        except CancelError as why:
            self._reject(str(why), ref)
            return
        turn = self._tracker.turn(turn_id)
        assert turn is not None
        self._emit(tagged([{"type": "ack", "turn": turn.ref()}], ref))
        if self._inputs is not None:
            self._emit(self._inputs.close("cancelled", turn_id))
        if action == CANCEL_WITHDRAWN:
            self._queue.withdraw(turn_id)
        self._emit(events)
        if action == CANCEL_INTERRUPT:
            self._interrupt_if_due()

    def _interrupt_if_due(self) -> None:
        """Send the one `turn/interrupt` a cancelled running turn is owed."""
        turn = self._tracker.running_turn
        if turn is None or not turn.cancel_requested or turn.interrupt_sent:
            return
        codex_id = self._session.codex_turn_of(turn.id)
        if codex_id is None:
            return
        turn.interrupt_sent = True
        log.log_text("codex-proxy", f"{turn.id}: turn/interrupt {codex_id}")
        self._peer.request(
            "turn/interrupt", {"threadId": self._session.thread_id, "turnId": codex_id}
        )

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    def is_ready_to_send(self) -> bool:
        """True when the next prompt may go to codex: nothing running, nothing in flight."""
        return (
            not self._failed
            and not self._session.awaiting_error_reason
            and self._tracker.running_turn is None
            and self._tracker.typed_turn is None
            and self._turn_start_id is None
        )

    def _send_if_ready(self) -> None:
        """Send the next queued prompt as a `turn/start`, if the gate is open."""
        if self._queue.is_empty or not self.is_ready_to_send():
            return
        turn = self._queue.take()
        if turn is None:
            return
        self._tracker.mark_typed(turn)
        self._typed_at = self._clock()
        self._turn_start_id = self._peer.request(
            "turn/start",
            {
                "threadId": self._session.thread_id,
                "input": [{"type": "text", "text": turn.text or ""}],
            },
        )
        log.log_text("codex-proxy", f"{turn.id}: turn/start sent")

    # ------------------------------------------------------------------
    # Server side
    # ------------------------------------------------------------------

    def on_messages(self, messages: list[Message]) -> None:
        """Act on what the app-server said since the last call."""
        for message in messages:
            self._last_heard = self._clock()
            if isinstance(message, Response):
                self._on_response(message)
            elif isinstance(message, ServerRequest):
                if self._inputs is not None and (message.method == "item/tool/requestUserInput"
                    or (not self._bypass_permissions and message.method in (
                        "item/commandExecution/requestApproval", "item/fileChange/requestApproval"))):
                    self._on_input(message)
                else:
                    self._refuse(message)
            elif isinstance(message, Notification):
                if (not self._bypass_permissions and message.method == "item/started"
                    and message.params.get("threadId") == self._session.thread_id):
                    item = message.params.get("item") or {}
                    if isinstance(item.get("id"), str) and item.get("type") in ("fileChange", "commandExecution"):
                        self._permission_items[(message.params.get("turnId"), item["id"])] = dict(item)
                if message.method == "turn/completed":
                    native_id = (message.params.get("turn") or {}).get("id")
                    self._permission_items = {k: v for k, v in self._permission_items.items() if k[0] != native_id}
                if (self._inputs is not None and message.method == "serverRequest/resolved"
                    and message.params.get("threadId") == self._session.thread_id):
                    key = ("codex", message.params.get("requestId"))
                    self._emit(self._inputs.resolve(key))
                    self._early_inputs = [(r, t) for r, t in self._early_inputs if r.id != message.params.get("requestId")]
                if not self._on_async_question(message):
                    self._emit(self._session.on_notification(message.method, message.params))
            if self._session.failure is not None:
                self.fail(self._session.failure)
                return
        if self._session.awaiting_error_reason and self._system_error_at is None:
            self._system_error_at = self._clock()
        for request, arrived in list(self._early_inputs):
            if self._session.turn_ref_of(request.params.get("turnId")) is not None:
                self._early_inputs.remove((request, arrived))
                self._on_input(request)
        self._interrupt_if_due()
        self._send_if_ready()

    def _on_input(self, request: ServerRequest) -> None:
        params = request.params
        if (params.get("threadId") != self._session.thread_id
            or not isinstance(params.get("turnId"), str)
            or not isinstance(params.get("itemId"), str)
            or not isinstance(params.get("isBlocking", True), bool)):
            self._peer.respond_error(request.id, -32602, "input request has invalid session/turn/item identity")
            return
        turn = self._session.turn_ref_of(params["turnId"])
        if turn is None:
            if self._turn_start_id is not None:
                if not any(r.id == request.id for r, _ in self._early_inputs):
                    self._early_inputs.append((request, self._clock()))
            else:
                self._peer.respond_error(request.id, -32602, "input request names an unknown turn")
            return
        if request.method != "item/tool/requestUserInput":
            self._on_permission(request, turn)
            return
        def deliver(native, reason):
            self._peer.respond(request.id, {"answers": {} if native is None else {
                q: {"answers": a} for q, a in native.items()}})
        try:
            event = self._inputs.add(("codex", request.id), turn, params.get("questions"),
                                     "codex", params.get("isBlocking", True), deliver,
                                     {"auto_resolution_ms": params["autoResolutionMs"]}
                                     if params.get("autoResolutionMs") is not None else None)
        except ValueError as exc:
            self._peer.respond_error(request.id, -32602, str(exc))
            return
        if event is not None:
            self._emit([event])
        self._close_if_unanswerable(turn)

    def _on_async_question(self, message: Notification) -> bool:
        """Relay a question Codex asked without waiting; False if this is not one to relay.

        Such a question is an `agentMessage` with a `questions` list. The
        caller handles the message as usual on False, so a question that
        cannot be shown as a form still reaches the client as `text`.
        """
        params = message.params
        item = params.get("item") or {}
        if (self._inputs is None or message.method != "item/completed"
            or params.get("threadId") != self._session.thread_id
            or item.get("type") != "agentMessage" or not isinstance(item.get("id"), str)
            or not isinstance(params.get("turnId"), str)):
            return False
        asked = item.get("questions")
        turn = self._session.turn_ref_of(params["turnId"])
        if not isinstance(asked, list) or not asked or turn is None:
            return False
        key = ("codex-async", item["id"])
        def deliver(native, reason):
            if native is not None:
                self._deliver_message(key, _answer_message(asked, native))
        try:
            event = self._inputs.add(key, turn, _async_questions(asked), "codex", False, deliver,
                                     {"async": True})
        except ValueError as exc:
            log.log_text("codex-proxy", f"asynchronous question sent as text: {exc}")
            return False
        if event is not None:
            self._emit([event])
            self._close_if_unanswerable(turn)
        return True

    def _deliver_message(self, key: object, text: str) -> None:
        """Send the answer to an asynchronous question to Codex as a user message.

        It joins the running turn if there is one to join: Codex may be
        waiting inside that turn for this reply. Otherwise it gets a turn.
        """
        running = self._tracker.running_turn
        codex_id = None if running is None or running.cancel_requested else self._session.codex_turn_of(running.id)
        if codex_id is None:
            self._submit_answer(key, text)
            return
        request_id = self._peer.request("turn/steer", {
            "threadId": self._session.thread_id, "expectedTurnId": codex_id,
            "input": [{"type": "text", "text": text}]})
        self._steers[request_id] = (key, text, running.ref())

    def _submit_answer(self, key: object, text: str) -> None:
        """Open a user turn for an answer no running turn took, and close its question."""
        turn, events = self._tracker.submit(text)
        self._queue.accept(turn)
        self._emit(events)
        self._emit(self._inputs.resolve(key, "answered", turn.ref()))
        self._send_if_ready()

    def _on_steer_response(self, response: Response) -> None:
        """Close the question whose answer was steered in, or give the answer its own turn.

        Does nothing if the question closed meanwhile: the client has already
        been told how it ended.
        """
        key, text, turn = self._steers.pop(response.id, (None, "", None))
        if key is None or self._inputs.get_key(key) is None:
            return
        if response.error is not None:
            log.log_text("codex-proxy", f"turn/steer refused: {response.error.get('message')}")
            self._submit_answer(key, text)
            return
        self._emit(self._inputs.resolve(key, "answered", turn))

    def _close_if_unanswerable(self, turn: dict) -> None:
        """Close a new request at once if its turn is being cancelled or the client has gone."""
        owner = self._tracker.turn(turn["id"])
        cancelled = owner is not None and owner.cancel_requested
        if self._stdin_closed or cancelled:
            self._emit(self._inputs.close("cancelled" if cancelled else "dismissed", turn["id"]))

    def _on_permission(self, request: ServerRequest, turn: dict) -> None:
        params = request.params
        owner = self._tracker.turn(turn["id"])
        if owner is None or owner.state == "ended" or params.get("grantRoot") is not None:
            self._refuse(request)
            self._reject("permission request has no active operation or asks for a broader grant")
            return
        decisions = params.get("availableDecisions")
        if decisions is not None and (not isinstance(decisions, list)
                                      or not any(d in decisions for d in ("decline", "cancel"))):
            self._refuse(request)
            self._reject("permission request has no supported denial decision")
            return
        deny = "decline" if decisions is None or "decline" in decisions else "cancel"
        def deliver(native, reason):
            allow = native is not None and native.get("permission") == ["Allow once"]
            self._peer.respond(request.id, {"decision": "accept" if allow else deny})
        event = self._inputs.add_permission(("codex", request.id), turn, {
            "agent": "codex", "method": request.method, "operation": dict(params),
            "item": self._permission_items.get((params["turnId"], params["itemId"])),
        }, deliver, allow=decisions is None or "accept" in decisions)
        if event is not None:
            self._emit([event])
        self._close_if_unanswerable(turn)

    def _on_response(self, response: Response) -> None:
        if response.method == "turn/start" and response.id == self._turn_start_id:
            self._turn_start_id = None
            self._typed_at = None
            self._emit(self._session.on_turn_started_response(response.result, response.error))
        elif response.method == "turn/steer":
            self._on_steer_response(response)
        elif response.error is not None:
            log.log_text(
                "codex-proxy", f"{response.method} failed: {response.error.get('message')}"
            )

    def _refuse(self, request: ServerRequest) -> None:
        """Answer a request no client can serve, with the refusal codex expects."""
        if not self._bypass_permissions and request.method in ("item/permissions/requestApproval", "execCommandApproval", "applyPatchApproval"):
            self._reject(f"unsupported permission request refused: {request.method}")
        refusal = _REFUSALS.get(request.method)
        log.log_text("codex-proxy", f"refusing server request {request.method}")
        if refusal is None:
            self._peer.respond_error(
                request.id, _METHOD_NOT_FOUND, f"agent-proxy does not serve {request.method}"
            )
        else:
            self._peer.respond(request.id, dict(refusal))

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------

    def on_tick(self) -> None:
        """One loop tick: orphans, an unexplained system error, the two fallbacks, the next prompt.

        Does nothing once the session has failed: the loop still ticks once
        after `on_messages` fails it, and polling then would adopt the orphans
        `fail` has just reported abandoned, with no `orphan_end` to follow.
        """
        if self._failed:
            return
        self._poll_orphans()
        if self._inputs is not None:
            try:
                self._emit(self._inputs.tick())
                if any(self._clock() - arrived >= 30 for _, arrived in self._early_inputs):
                    raise RuntimeError("input request's native turn was not bound within 30 seconds")
            except RuntimeError as exc:
                self.fail(str(exc))
                return
        now = self._clock()
        if (
            self._system_error_at is not None
            and now - self._system_error_at >= SYSTEM_ERROR_REASON_WAIT_S
        ):
            self._session.stop_awaiting_reason()
            if self._session.failure is not None:
                self.fail(self._session.failure)
                return
        running = self._tracker.running_turn
        typed = self._tracker.typed_turn
        blocked = running is not None and self._inputs is not None and self._inputs.blocks(running.id)
        if running is not None and not blocked and now - self._last_heard >= self._stall_after_s:
            log.log_text("codex-proxy", f"{running.id} ended on {BASIS_STALLED}")
            self._emit(self._tracker.end_running_turn(BASIS_STALLED))
        elif (
            typed is not None
            and self._typed_at is not None
            and now - self._typed_at >= self._unmatched_after_s
        ):
            # A late answer then finds no typed turn and is only logged.
            log.log_text("codex-proxy", f"{typed.id}: turn/start unanswered; {BASIS_UNMATCHED}")
            self._turn_start_id = None
            self._typed_at = None
            self._emit(self._tracker.end_typed_turn(BASIS_UNMATCHED))
        self._send_if_ready()

    def should_stop(self) -> bool:
        """True when the client has gone and nothing is owed to it, as `Proxy.should_stop`."""
        return (
            self._stdin_closed
            and self._queue.is_empty
            and self._tracker.running_turn is None
            and self._tracker.typed_turn is None
        )

    def _poll_orphans(self) -> None:
        if self._reaper is None:
            return
        arrived, ended = self._reaper.poll()
        self._emit(
            [{"type": "orphan_start", "process": o.to_wire()} for o in arrived]
            + [orphan_end_event(e) for e in ended]
        )

    # ------------------------------------------------------------------
    # Emission
    # ------------------------------------------------------------------

    def _emit(self, events: list[dict]) -> None:
        for event in events:
            if self._inputs is not None:
                if event.get("type") == "input_resolved":
                    self._last_heard = self._clock()
                elif event.get("type") == "turn_end":
                    # Nonblocking questions may remain answerable after their turn ends.
                    for r in list(self._inputs.requests.values()):
                        if r.blocking and r.turn["id"] == event["turn"]["id"]:
                            self._emit(self._inputs.resolve(r.key, "backend_closed"))
            if event.get("type") == "task_end" and isinstance(event.get("output"), str):
                event["output"] = event["output"][-TASK_OUTPUT_MAX_CHARS:] or None
            self._emitter.emit(event)

    def _reject(self, reason: str, ref: object = None) -> None:
        log.log_text("codex-proxy", f"rejected: {reason}")
        self._emit(tagged([{"type": "error", "error": reason}], ref))
