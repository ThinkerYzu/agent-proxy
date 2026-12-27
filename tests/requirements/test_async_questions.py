"""Requirement 16, asynchronous part: a Codex question whose answer is a new message."""
import pytest

from agentproxy.app_server import Notification
from tests.codex_harness import CodexSessionUnderTest
from tests.requirements import invariants
from tests.requirements.reference_client import ReferenceClient

ANSWERS = {"q-1": {"choices": ["o-2"]}, "q-2": {"text": "Ada"}}
MESSAGE = "Which color?\nGreen\n\nWhich name?\nAda"


def start(prompt, *, timeout=86400, user_input=True):
    s = CodexSessionUnderTest(user_input=user_input, input_timeout_s=timeout)
    s.submit(prompt)
    return s


def of_type(s, kind):
    return [m for m in s.messages() if m["type"] == kind]


def sent(s, method):
    return [m["params"] for m in s.server.received if m.get("method") == method]


def texts(calls):
    return [part["text"] for call in calls for part in call["input"]]


def tick_until(s, kind, ticks=20):
    for _ in range(ticks):
        if of_type(s, kind):
            return
        s.tick()
    raise AssertionError(f"no {kind}: {s.messages()}")


def answer(s, **command):
    s.send({"type": "answer", "request": "i-1", "ref": "pick", **(command or {"answers": ANSWERS})})


def check_stream(s):
    """The stream is sound, and a client's own counts agree with the proxy's."""
    s.run_until_idle()
    client = ReferenceClient()
    for message in s.messages():
        client.consume(message)
    assert client.derived == s.messages()[-1]["outstanding"]
    invariants.all_of_them(s.messages())


def say_questions(s, asked, item_id="call-x"):
    """Codex completes a message item with these questions in the running turn."""
    native = s.proxy._session.codex_turn_of(s.tracker.running_turn.id)
    s.proxy.on_messages([Notification("item/completed", {
        "threadId": s.proxy._session.thread_id, "turnId": native,
        "item": {"type": "agentMessage", "id": item_id, "text": "as text", "delivery": "async", "questions": asked}})])


def test_requirement_16_async_question_is_a_form_and_not_text():
    s = start("askasync run 20")
    tick_until(s, "input_request")
    event, = of_type(s, "input_request")
    request = event["request"]
    assert request["async"] is True and request["blocking"] is False
    assert [q["question"] for q in request["questions"]] == ["Which color?", "Which name?"]
    assert [o["label"] for o in request["questions"][0]["options"]] == ["Blue", "Green"]
    assert request["questions"][1]["options"] == []
    assert all(q["allow_text"] and not q["multi_select"] for q in request["questions"])
    assert not of_type(s, "text")
    s.send({"type": "status"})
    assert s.messages()[-1]["input_requests"][0]["async"] is True


def test_requirement_16_async_answer_joins_the_running_turn():
    s = start("askasync run 20")
    tick_until(s, "input_request")
    own = s.tracker.running_turn.ref()
    answer(s)
    ack = s.messages()[-1]
    assert (ack["type"], ack["turn"], ack["request"], ack["ref"]) == ("ack", own, "i-1", "pick")
    assert ack["outstanding"]["input"] == 1  # accepted, not yet confirmed
    s.tick()
    resolved, = of_type(s, "input_resolved")
    assert resolved["reason"] == "answered" and resolved["delivered_to"] == own
    steer, = sent(s, "turn/steer")
    assert steer["expectedTurnId"] == s.proxy._session.codex_turn_of(own["id"])
    assert texts([steer]) == [MESSAGE]
    check_stream(s)
    assert len(s.turn_starts_sent()) == 1


def test_requirement_16_async_answer_after_the_turn_opens_a_user_turn():
    s = start("askasync")
    tick_until(s, "turn_end")
    assert s.emitter.outstanding()["input"] == 1
    answer(s)
    opened = [m for m in of_type(s, "ack") if "ref" not in m and "request" not in m][-1]
    assert opened["turn"] == {"id": "t-2", "kind": "user"}
    resolved, = of_type(s, "input_resolved")
    assert resolved["turn"]["id"] == "t-1" and resolved["delivered_to"] == opened["turn"]
    check_stream(s)
    assert not sent(s, "turn/steer")
    assert texts(sent(s, "turn/start")) == ["askasync", MESSAGE]


def test_requirement_16_async_answer_refused_by_codex_opens_a_turn_once():
    s = start("askasync")
    tick_until(s, "input_request")
    s.server.tick()  # codex ended the turn; the proxy has not read that yet
    assert s.server._active is None and s.tracker.running_turn is not None
    answer(s)
    s.submit("reply later")
    check_stream(s)
    assert texts(sent(s, "turn/steer")) == [MESSAGE]
    assert sorted(texts(sent(s, "turn/start"))) == sorted(["askasync", MESSAGE, "reply later"])
    resolved, = of_type(s, "input_resolved")
    assert resolved["reason"] == "answered" and resolved["delivered_to"]["id"] == "t-3"


def test_requirement_16_async_answer_joins_a_later_turn():
    s = start("askasync")
    tick_until(s, "turn_end")
    s.submit("run 20")
    s.tick()
    answer(s)
    s.tick()
    resolved, = of_type(s, "input_resolved")
    assert resolved["turn"]["id"] == "t-1" and resolved["delivered_to"]["id"] == "t-2"
    check_stream(s)


def test_requirement_16_async_answer_does_not_join_a_turn_being_cancelled():
    s = start("askasync")
    tick_until(s, "turn_end")
    s.submit("run 20")
    s.tick()
    s.send({"type": "cancel", "turn": "t-2"})
    answer(s)
    check_stream(s)
    assert not sent(s, "turn/steer")
    assert texts(sent(s, "turn/start"))[-1] == MESSAGE


@pytest.mark.parametrize("action,reason", [("dismiss", "dismissed"), ("cancel", "cancelled"),
                                           ("expire", "expired"), ("eof", "dismissed"), ("fail", "error")])
def test_requirement_16_async_question_closes_without_a_message(action, reason):
    s = start("askasync run 20", timeout=10)
    tick_until(s, "input_request")
    if action == "dismiss": answer(s, dismiss=True)
    elif action == "cancel": s.send({"type": "cancel", "turn": "t-1"})
    elif action == "expire": s.now += 11; s.proxy.on_tick()
    elif action == "eof": s.proxy.on_stdin_eof()
    else: s.proxy.fail("test")
    resolved, = of_type(s, "input_resolved")
    assert resolved["reason"] == reason and "delivered_to" not in resolved
    check_stream(s)
    assert not sent(s, "turn/steer") and len(s.turn_starts_sent()) == 1


def test_requirement_16_async_cancel_during_delivery_is_final():
    s = start("askasync")
    tick_until(s, "input_request")
    s.server.tick()  # the steer below will be refused
    answer(s)
    s.send({"type": "cancel", "turn": "t-1"})
    check_stream(s)
    assert [m["reason"] for m in of_type(s, "input_resolved")] == ["cancelled"]
    assert len(s.turn_starts_sent()) == 1


@pytest.mark.parametrize("asked", [
    [{"title": "Same?", "options": ["A", "A"]}], [{"title": " "}], [{"options": ["A"]}],
    ["Which?"], [{"title": "Which?", "options": 3}], [{"title": "Which?", "options": [3]}],
    [], None])
def test_requirement_16_async_question_without_a_valid_form_stays_text(asked):
    s = start("run 20")
    s.tick()
    say_questions(s, asked)
    assert [m["text"] for m in of_type(s, "text")] == ["as text"]
    assert not of_type(s, "input_request") and not s.proxy.failed


def test_requirement_16_async_questions_with_one_title_keep_their_answers_apart():
    s = start("run 20")
    s.tick()
    say_questions(s, [{"title": "Same?", "options": ["A"]}, {"title": "Same?", "options": None}])
    answer(s, answers={"q-1": {"choices": ["o-1"]}, "q-2": {"text": "B"}})
    assert texts(sent(s, "turn/steer")) == ["Same?\nA\n\nSame?\nB"]


def test_requirement_16_async_question_reported_twice_is_asked_once():
    s = start("run 20")
    s.tick()
    for _ in range(2):
        say_questions(s, [{"title": "Which?", "options": None}])
    assert len(of_type(s, "input_request")) == 1 and not of_type(s, "text")


def test_requirement_16_async_question_is_text_without_user_input():
    s = start("askasync", user_input=False)
    s.run_until_idle()
    assert of_type(s, "text")[0]["text"].startswith("Which color?")
    assert not of_type(s, "input_request")
