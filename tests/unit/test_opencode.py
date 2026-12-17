import io
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from agentproxy.opencode_api import OpenCodeAPI, OpenCodeError
from agentproxy.opencode_automation import AutomationJobs
from agentproxy.opencode_cli import configured_env, latest_session, local_env, parse_args
from agentproxy.opencode_proxy import OpenCodeProxy
from agentproxy.protocol import Emitter
from agentproxy.turn_tracker import TurnTracker
from agentproxy.user_input import InputRequests


class Session:
    def __init__(self):
        self.requests = []
        self.output = io.StringIO()
        self.next_prompt = 1
        self.prompt = None
        self.fail_next_prompt = False
        tracker = TurnTracker()
        self.proxy = OpenCodeProxy("ses_main", self, tracker, Emitter(tracker, out=self.output),
                                   inputs=InputRequests(), approvals=True)
        self.proxy.announce_ready()

    def request(self, method, path, body=None):
        self.requests.append((method, path, body))
        if path.endswith("/prompt"):
            if self.fail_next_prompt:
                self.fail_next_prompt = False
                raise OpenCodeError("provider unavailable", 502)
            self.prompt = f"inbox-{self.next_prompt}"
            self.next_prompt += 1
            return {"data": {"id": self.prompt}}
        if method == "GET" and path.startswith("/api/session/ses_"):
            return {"data": {}}
        return {}

    def send(self, kind, **kwargs):
        self.proxy.on_stdin_line(json.dumps({"type": kind, **kwargs}))

    def event(self, kind, session="ses_main", **fields):
        self.proxy.on_messages([{"type": kind, "data": {"sessionID": session, **fields}}])

    def start(self):
        self.event("session.execution.started")
        self.event("session.inbox.delivered", inboxID=self.prompt)

    def messages(self, kind):
        return [event for line in self.output.getvalue().splitlines()
                if (event := json.loads(line))["type"] == kind]


def test_queue_and_cancellation_use_the_native_inbox_and_execution():
    session = Session()
    session.send("submit", text="first", ref="first")
    session.start()
    session.send("submit", text="withdraw", ref="second")
    session.send("submit", text="third", ref="third")
    ack1, ack2, ack3 = session.messages("ack")
    session.send("cancel", turn=ack2["turn"]["id"])
    session.send("cancel", turn=ack1["turn"]["id"])
    assert session.requests[-1] == ("POST", "/api/session/ses_main/interrupt?resume=true", None)

    session.event("session.execution.interrupted")
    assert session.requests[-1] == ("POST", "/api/session/ses_main/prompt", {"text": "third", "delivery": "queue"})
    assert len(session.messages("turn_start")) == 1
    session.start()
    assert session.messages("turn_start")[-1]["turn"] == ack3["turn"]
    session.event("session.execution.succeeded")
    ends = session.messages("turn_end")
    assert [event["outcome"] for event in ends] == ["cancelled", "cancelled", "success"]
    assert all(not count for count in ends[-1]["outstanding"].values())


def test_cancelling_native_inbox_withdraws_before_delivery():
    session = Session()
    session.send("submit", text="first")
    turn = session.messages("ack")[0]["turn"]["id"]
    session.send("cancel", turn=turn)
    assert session.requests[-1] == ("DELETE", "/api/session/ses_main/inbox/inbox-1", None)
    assert session.messages("turn_end")[0]["basis"] == "cancel:withdrawn"
    assert not session.messages("turn_start")


def test_permission_and_form_replies_use_native_ids():
    session = Session()
    session.send("submit", text="first")
    session.start()
    session.event("permission.asked", id="perm", action="shell", resources=["echo marker"],
                  source={"type": "tool", "messageID": "m1", "id": "shell"})
    request = session.messages("input_request")[0]["request"]
    session.send("status", ref="state")
    assert session.messages("state")[-1]["input_requests"][0]["id"] == request["id"]
    session.send("answer", request=request["id"], answers={"q-1": {"choices": ["o-1"]}})
    assert session.requests[-1] == ("POST", "/api/session/ses_main/permission/perm/reply", {"decision": "once"})

    session.event("form.created", form={"id": "form", "sessionID": "ses_main", "metadata": {"kind": "question"},
                  "fields": [{"key": "q0", "title": "Tools", "type": "multiselect",
                              "options": [{"label": "A", "value": "a"}, {"label": "B", "value": "b"}]}]})
    request = session.messages("input_request")[-1]["request"]
    session.send("answer", request=request["id"], answers={"q-1": {"choices": ["o-1", "o-2"]}})
    assert session.requests[-1] == ("POST", "/api/session/ses_main/form/form/reply", {"answer": {"q0": ["a", "b"]}})
    assert session.messages("input_resolved")[-1]["outstanding"]["input"] == 0


def test_backend_loss_closes_input_active_turn_and_queue():
    session = Session()
    session.send("submit", text="first")
    session.start()
    session.send("submit", text="second")
    session.event("form.created", form={"id": "form", "sessionID": "ses_main", "metadata": {"kind": "question"},
                  "fields": [{"key": "q0", "title": "Name", "type": "string"}]})
    session.proxy.fail("event stream closed")
    assert session.messages("input_resolved")[-1]["reason"] == "error"
    assert [event["outcome"] for event in session.messages("turn_end")] == ["error", "error"]
    assert not any(session.messages("turn_end")[-1]["outstanding"].values())


def test_child_report_keeps_session_busy_and_opens_an_unowned_turn():
    session = Session()
    session.send("submit", text="first")
    session.start()
    session.event("session.created", session="ses_other", parentID="other-parent")
    session.event("session.execution.started", session="ses_other")
    session.event("session.created", session="ses_child", parentID="ses_main", title="Child")
    session.event("session.execution.started", session="ses_child")
    (task,) = session.messages("task_start")
    session.event("session.execution.succeeded")
    assert session.messages("turn_end")[-1]["outstanding"]["agent"] == 1
    session.event("session.execution.succeeded", session="ses_child")
    session.send("submit", text="second")
    assert session.prompt == "inbox-1"
    session.event("session.inbox.enqueued", inboxID="report", item={
        "type": "synthetic", "payload": {"metadata": {"source": "subagent", "childID": "ses_child"}},
    })
    session.event("session.execution.started")
    session.event("session.inbox.delivered", inboxID="report")
    start = session.messages("turn_start")[-1]
    assert (start["turn"]["kind"], start["caused_by"]) == ("unowned", task["task"]["id"])
    end = session.messages("task_end")[-1]
    assert end["outstanding"]["agent"] == 0 and end["outstanding"]["unowned"] == 1
    session.event("session.execution.succeeded")
    assert session.requests[-1][-1]["text"] == "second"


def test_latest_filters_child_sessions_and_paginates():
    class API:
        def request(self, method, path):
            assert method == "GET"
            if "cursor" not in parse_qs(urlsplit(path).query):
                return {"cursor": {"next": "page2"}, "data": [
                    {"id": "ses_child", "location": {"directory": "/work"}, "parentID": "ses_main"},
                    {"id": "ses_other", "location": {"directory": "/other"}},
                ]}
            return {"data": [{"id": "ses_main", "location": {"directory": "/work"}}]}

    assert latest_session(API(), "/work") == "ses_main"
    assert parse_args(["--resume=ses_main", "--fork-session"]).fork_session


def test_local_profile_restricts_provider_and_preserves_native_permissions():
    user_config = {"permission": {"bash": "ask"}}
    base = {"AGENTPROXY_OPENCODE_MODEL": "stub", "OPENCODE_CONFIG_CONTENT": json.dumps(user_config)}
    env, model = local_env(base, None)
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert config["model"] == config["small_model"] == model
    assert config["enabled_providers"] == ["agent-proxy-local"]
    assert config["permission"] == user_config["permission"]
    assert "automations" not in config
    assert all(rule["action"] == "provider.use" for rule in config["policies"])
    assert json.loads(base["OPENCODE_CONFIG_CONTENT"]) == user_config
    with pytest.raises(ValueError, match="loopback"):
        local_env({**base, "AGENTPROXY_OPENCODE_LOCAL_URL": "http://example.com/v1"}, None)
    with pytest.raises(OpenCodeError, match="private server address"):
        OpenCodeAPI("http://example.com:8080", "unused-password")


def test_provider_rejection_ends_only_the_matching_turn():
    session = Session()
    session.fail_next_prompt = True
    session.send("submit", text="bad prompt")
    session.send("submit", text="successor")
    (ended,) = session.messages("turn_end")
    assert (ended["basis"], ended["outcome"]) == ("opencode:failed", "error")
    assert "provider unavailable" in ended["error"]
    assert session.requests[-1][-1] == {"text": "successor", "delivery": "queue"}


def test_queued_inbox_delivery_can_split_an_execution_after_unowned_work():
    session = Session()
    session.send("submit", text="mine")
    session.event("session.execution.started")
    session.event("session.inbox.delivered", inboxID="native-other")
    session.event("session.text.delta", delta="unowned content")
    session.event("session.inbox.delivered", inboxID=session.prompt)
    session.event("session.text.delta", delta="prompt response")
    session.event("session.execution.succeeded")
    assert [m["turn"]["kind"] for m in session.messages("text")] == ["unowned", "user"]
    assert [m["basis"] for m in session.messages("turn_end")] == [
        "opencode:inbox_boundary", "opencode:completed",
    ]


def test_user_prompt_can_run_while_child_is_active_and_fold_its_report():
    session = Session()
    session.send("submit", text="launch")
    session.start()
    session.event("session.created", session="ses_child", parentID="ses_main")
    session.event("session.execution.started", session="ses_child")
    session.event("session.execution.succeeded")
    session.send("submit", text="new work")
    assert session.prompt == "inbox-2"
    session.start()
    session.event("session.execution.succeeded", session="ses_child")
    session.event("session.inbox.enqueued", inboxID="report", item={
        "type": "synthetic", "payload": {"metadata": {"source": "subagent", "childID": "ses_child"}},
    })
    session.event("session.inbox.delivered", inboxID="report")
    assert session.messages("task_end")[-1]["outstanding"]["user"] == 1
    session.event("session.execution.succeeded")
    assert [message["turn"]["kind"] for message in session.messages("turn_start")] == ["user", "user"]


def test_automation_snapshots_scope_runs_and_report_short_completions():
    session = Session()
    jobs = AutomationJobs(session, "/work", session.proxy.tracker, session.proxy.emit)
    root = {session.proxy.session_id}
    shell = {"id": "shell", "sessionID": "ses_main", "name": "job", "runCount": 0,
             "action": {"type": "shell", "command": "echo ready"}}
    old = {**shell, "id": "history", "runCount": 3, "lastOutcome": "fired"}
    foreign = {**shell, "id": "foreign", "sessionID": "ses_other", "running": True}
    jobs.observe([shell, old, foreign], root)
    assert not session.messages("task_start")
    jobs.observe([{**shell, "running": True, "runCount": 1}], root)
    jobs.observe([{**shell, "running": True, "runCount": 2}], root)
    (active,) = session.messages("task_start")
    assert active["command"] == "echo ready"
    assert active["outstanding"]["background"] == 1
    jobs.observe([{**shell, "runCount": 2, "lastOutcome": "failed", "lastOutput": "Exit code: 1\nno"}], root)
    (finished,) = session.messages("task_end")
    assert finished["task"] == active["task"]
    assert (finished["status"], finished["exit_code"]) == ("failed", 1)
    jobs.observe([{**shell, "runCount": 3, "lastOutcome": "fired", "lastOutput": "Exit code: 0\nready"}], root)
    assert len(session.messages("task_start")) == len(session.messages("task_end")) == 2
    assert session.messages("task_end")[-1]["outstanding"]["background"] == 0


def test_unattended_automation_permissions_are_not_relayed_as_once_only_approvals():
    session = Session()
    session.send("submit", text="first")
    session.start()
    session.event("permission.asked", id="unattended", action="shell", resources=["echo marker"],
                  source={"type": "tool", "messageID": "m1", "id": "shell"},
                  metadata={"unattended": True})
    assert not session.messages("input_request")
    assert session.requests[-1] == ("POST", "/api/session/ses_main/permission/unattended/reply",
                                   {"decision": "reject"})


def test_event_automation_handoff_tracks_queued_work_and_causality():
    session = Session()
    session.proxy.automations = AutomationJobs(session, "/work", session.proxy.tracker, session.proxy.emit)
    for owner, inbox in (("ses_other", "foreign"), ("ses_main", "mine")):
        session.event("session.inbox.enqueued", session=owner, inboxID=inbox, item={
            "type": "synthetic",
            "payload": {"metadata": {"source": "automation", "automation": {
                "id": "aut_watch", "name": "MCP event watch", "run": 1, "trigger": "event",
            }}},
        })
    (task,) = session.messages("task_start")
    assert task["outstanding"]["background"] == 1
    session.event("session.execution.started")
    session.event("session.inbox.delivered", inboxID="mine")
    (start,) = session.messages("turn_start")
    assert start["turn"]["kind"] == "unowned"
    assert start["caused_by"] == task["task"]["id"]
    assert session.messages("task_end")[-1]["outstanding"]["unowned"] == 1
    session.event("session.execution.succeeded")
    assert not any(session.messages("turn_end")[-1]["outstanding"].values())


def test_automation_defaults_follow_native_config_and_explicit_flags_override_it():
    base = {"OPENCODE_CONFIG_CONTENT": '{"automations": false}'}
    args = parse_args([])
    assert args.opencode_automations is None
    env, _ = local_env(base, "stub", automations=args.opencode_automations)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["automations"] is False
    enabled = parse_args(["--opencode-automations"])
    env, _ = local_env(base, "stub", automations=enabled.opencode_automations)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["automations"] is True
    disabled = parse_args(["--no-opencode-automations"])
    env, _ = local_env({}, "stub", automations=disabled.opencode_automations)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["automations"] is False


def test_configured_provider_defaults_preserve_configuration_and_require_explicit_model_override():
    config = {"model": "catalog/default", "providers": {"catalog": {}},
              "policies": [{"action": "provider.use", "resource": "other", "effect": "deny"}]}
    raw = json.dumps(config, indent=2)
    base = {"OPENCODE_CONFIG_CONTENT": raw, "AGENTPROXY_OPENCODE_MODEL": "local-stub"}
    assert not parse_args([]).opencode_local_only
    assert parse_args(["--opencode-local-only"]).opencode_local_only
    assert not parse_args(["--opencode-allow-hosted"]).opencode_local_only
    with pytest.raises(ValueError):
        parse_args(["--opencode-local-only", "--opencode-allow-hosted"])
    env, model = configured_env(base, None)
    assert env == base and model is None
    env, model = configured_env(base, "catalog/explicit", automations=False)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {**config, "automations": False}
    assert model == "catalog/explicit"
    assert base["OPENCODE_CONFIG_CONTENT"] == raw


@pytest.mark.parametrize("model", ["", "bare-model", "/missing-provider", "catalog/", "catalog/with space"])
def test_configured_providers_reject_unqualified_model_names(model):
    with pytest.raises(ValueError, match="provider/model"):
        configured_env({}, model)
