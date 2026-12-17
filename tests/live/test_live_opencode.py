"""Real OpenCode native server, with scripted responses from a loopback model."""

import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import shutil
import signal
import subprocess
import sys
from threading import Event, Thread

import pytest

from tests.live.test_live_session import Reader, summarise
from tests.requirements.invariants import end_of_turn_is_typed

pytestmark = pytest.mark.live


@pytest.fixture
def start(tmp_path):
    if os.environ.get("AGENTPROXY_RUN_LIVE") != "1":
        pytest.skip("set AGENTPROXY_RUN_LIVE=1 to run the OpenCode native tier")
    binary = os.environ.get("AGENTPROXY_OPENCODE_BIN", "opencode")
    if not shutil.which(binary):
        pytest.skip("OpenCode binary unavailable")

    slow_prompt = Event()
    finish_slow = Event()
    child_prompt = Event()
    finish_child = Event()

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            last = request["messages"][-1]
            text = str(last.get("content"))
            if last["role"] == "user" and "provider error sentinel" in text and request.get("tools"):
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"model rejected test prompt","type":"invalid_request_error"}}')
                return
            if last["role"] == "user" and "wait for cancellation" in text and request.get("tools"):
                slow_prompt.set()
                finish_slow.wait(15)
            if last["role"] == "user" and "child model sentinel" in text:
                child_prompt.set()
                finish_child.wait(15)
            if last["role"] == "user" and "request a child" in text and request.get("tools"):
                tool = ("subagent", {"agent": "explore", "description": "Track nested activity",
                                     "prompt": "child model sentinel"})
            elif last["role"] == "user" and "schedule automation test" in text and request.get("tools"):
                if "shell" in text:
                    action = {"type": "shell", "command": "sleep 3; echo AUTOMATION_OK"}
                elif "code" in text:
                    action = {"type": "code", "code": 'console.log("CODE_OK"); return {done: true}'}
                else:
                    action = {"type": "prompt", "prompt": "Automation follow-up test"}
                spec = {"name": "test automation", "trigger": {"type": "at", "at": "in 2 seconds"}, "action": action}
                tool = ("execute", {"code": f"return await tools.automation.create({json.dumps(spec)})"})
            elif last["role"] == "user" and "request approval" in text and request.get("tools"):
                tool = ("bash", {"command": "echo marker > approved", "description": "Write test marker"})
            elif last["role"] == "user" and "request a choice" in text and request.get("tools"):
                tool = ("question", {"questions": [{
                    "header": "Package", "question": "Which package?", "multiple": True,
                    "options": [{"label": "npm", "description": "Node"}, {"label": "bun", "description": "Bun"}],
                }]})
            else:
                tool = None
            if tool:
                name, args = tool
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": f"call_{name}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }]}
            else:
                model_reply = {"configured-default": "CONFIGURED DEFAULT", "configured-explicit": "CONFIGURED EXPLICIT"}
                delta = {"role": "assistant", "content": model_reply.get(request["model"], "PONG")}
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for update, finish in ((delta, None), ({}, "tool_calls" if tool else "stop")):
                    payload = {"id": "local-test", "model": request["model"], "object": "chat.completion.chunk",
                               "created": 0, "choices": [{"index": 0, "delta": update, "finish_reason": finish}]}
                    self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

    model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    worker = Thread(target=model.serve_forever, daemon=True)
    worker.start()
    config = tmp_path / "config" / "opencode"
    config.mkdir(parents=True)
    url = f"http://127.0.0.1:{model.server_port}/v1"
    (config / "opencode.json").write_text(json.dumps({
        "permission": {"*": "deny", "bash": "ask", "question": "allow", "task": "allow", "automation_create": "allow", "automation": "allow", "execute": "allow"},
        "model": "catalog/configured-default",
        "small_model": "catalog/configured-default",
        "providers": {"catalog": {
            "package": "aisdk:@ai-sdk/openai-compatible",
            "settings": {"baseURL": url},
            "models": {"configured-default": {}, "configured-explicit": {}},
        }},
    }))
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "XDG_CONFIG_HOME": str(config.parent), "XDG_DATA_HOME": str(tmp_path / "data"),
           "XDG_STATE_HOME": str(tmp_path / "state"), "OPENCODE_DISABLE_AUTOUPDATE": "true", "AGENTPROXY_OPENCODE_MODEL": "stub",
           "AGENTPROXY_OPENCODE_LOCAL_URL": url, "OPENCODE_CONFIG_CONTENT": "{}"}
    procs = []

    def spawn(*args):
        proc = subprocess.Popen([sys.executable, "-m", "agentproxy", "--agent", "opencode", *args],
                                cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        procs.append(proc)
        reader = Reader(proc)
        assert reader.wait_for(lambda messages: messages[0]["type"] == "ready", 10)[0]["type"] == "ready"
        return proc, reader

    try:
        yield spawn, work, slow_prompt, child_prompt, finish_child
    finally:
        finish_slow.set()
        finish_child.set()
        for proc in procs:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)
            proc.stdout.close()
        model.shutdown()
        model.server_close()
        worker.join()


def send(proc, kind, **kwargs):
    proc.stdin.write(json.dumps({"type": kind, **kwargs}) + "\n")
    proc.stdin.flush()


def wait(reader, kind, count=1):
    messages = reader.wait_for(lambda ms: sum(m["type"] == kind for m in ms) >= count, 15)
    selected = [message for message in messages if message["type"] == kind]
    assert len(selected) >= count, summarise(messages)
    return selected[count - 1]


def test_live_prompt_queue_cancel_resume_and_fork(start):
    spawn, _, slow_prompt, _, _ = start
    proc, reader = spawn()
    session_id = reader.messages[0]["session_id"]
    send(proc, "submit", text="wait for cancellation", ref="cancelled")
    assert slow_prompt.wait(10)
    send(proc, "submit", text="answer", ref="queued")
    wait(reader, "ack", 2)
    first = next(event for event in reader.messages if event.get("ref") == "cancelled")
    send(proc, "cancel", turn=first["turn"]["id"])
    assert wait(reader, "turn_end")["outcome"] == "cancelled"
    end = wait(reader, "turn_end", 2)
    assert end["outcome"] == "success"
    assert not any(end["outstanding"].values())
    end_of_turn_is_typed(reader.messages)
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0

    resumed, view = spawn("--resume", session_id)
    assert view.messages[0]["session_id"] == session_id
    resumed.stdin.close()
    assert resumed.wait(timeout=10) == 0
    continued, view = spawn("--continue")
    assert view.messages[0]["session_id"] == session_id
    continued.stdin.close()
    assert continued.wait(timeout=10) == 0
    forked, view = spawn("--resume", session_id, "--fork-session")
    assert view.messages[0]["session_id"] != session_id
    send(forked, "submit", text="answer")
    messages = view.wait_for(lambda ms: any(m["type"] == "turn_end" and m["turn"]["kind"] == "user"
                                            for m in ms), 15)
    user_ends = [m for m in messages if m["type"] == "turn_end" and m["turn"]["kind"] == "user"]
    assert [m["outcome"] for m in user_ends] == ["success"], repr(messages)


def test_live_form_and_permission_decisions(start):
    spawn, work, _, _, _ = start
    proc, reader = spawn("--no-bypass-permissions")
    send(proc, "submit", text="request a choice")
    question = wait(reader, "input_request")["request"]
    assert question["questions"][0]["multi_select"]
    send(proc, "answer", request=question["id"], answers={"q-1": {"choices": ["o-1", "o-2"]}})
    assert wait(reader, "turn_end")["outcome"] == "success"
    send(proc, "submit", text="request approval")
    approval = wait(reader, "input_request", 2)["request"]
    send(proc, "answer", request=approval["id"], answers={"q-1": {"choices": ["o-2"]}})
    wait(reader, "turn_end", 2)
    assert not (work / "approved").exists()
    send(proc, "submit", text="request approval")
    approval = wait(reader, "input_request", 3)["request"]
    send(proc, "answer", request=approval["id"], answers={"q-1": {"choices": ["o-1"]}})
    assert wait(reader, "turn_end", 3)["outcome"] == "success"
    assert (work / "approved").read_text().strip() == "marker"


def test_live_subagent_outlives_parent_and_starts_an_unowned_turn(start):
    spawn, _, _, child_prompt, finish_child = start
    proc, reader = spawn()
    send(proc, "submit", text="request a child", ref="parent")
    assert child_prompt.wait(10)
    task = wait(reader, "task_start")
    assert task["task"]["kind"] == "agent"
    end = wait(reader, "turn_end")
    assert end["turn"]["kind"] == "user"
    assert end["outstanding"]["agent"] == 1
    finish_child.set()
    report_end = wait(reader, "turn_end", 2)
    assert report_end["turn"]["kind"] == "unowned"
    report_start = [message for message in reader.messages if message["type"] == "turn_start"][1]
    assert report_start["caused_by"] == task["task"]["id"]
    assert wait(reader, "task_end")["task"]["id"] == task["task"]["id"]
    assert not any(report_end["outstanding"].values())
    send(proc, "submit", text="answer", ref="after-report")
    assert wait(reader, "turn_end", 3)["turn"]["kind"] == "user"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="identifies the test's child via procfs")
def test_live_server_exit_closes_active_and_queued_turns(start):
    spawn, _, slow_prompt, _, _ = start
    proc, reader = spawn()
    send(proc, "submit", text="wait for cancellation", ref="active")
    assert slow_prompt.wait(10)
    send(proc, "submit", text="answer", ref="queued")
    wait(reader, "ack", 2)
    children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
    native_servers = [int(pid) for pid in children
                      if b"serve\x00--stdio\x00" in Path(f"/proc/{pid}/cmdline").read_bytes()]
    (server_pid,) = native_servers
    os.kill(server_pid, signal.SIGKILL)
    first = wait(reader, "turn_end")
    second = wait(reader, "turn_end", 2)
    assert [first["outcome"], second["outcome"]] == ["error", "error"]
    assert not any(second["outstanding"].values())
    assert proc.wait(timeout=10) == 0


def test_live_native_provider_error_closes_only_its_turn(start):
    spawn, _, _, _, _ = start
    proc, reader = spawn()
    send(proc, "submit", text="provider error sentinel", ref="failed")
    send(proc, "submit", text="answer", ref="next")
    failure = wait(reader, "turn_end")
    assert (failure["basis"], failure["outcome"]) == ("opencode:failed", "error"), failure
    assert "model rejected test prompt" in failure["error"]
    assert wait(reader, "turn_end", 2)["outcome"] == "success"


def test_live_automation_prompt_wakes_an_unowned_turn(start):
    spawn, _, _, _, _ = start
    proc, reader = spawn()
    assert reader.messages[0]["capabilities"]["automation_jobs"]
    send(proc, "submit", text="schedule automation test prompt")
    assert wait(reader, "turn_end")["turn"]["kind"] == "user"
    result = wait(reader, "tool_result")
    assert not result["is_error"], repr(result.get("content"))
    task = wait(reader, "task_start")
    followup = wait(reader, "turn_start", 2)
    assert followup["turn"]["kind"] == "unowned"
    assert followup["caused_by"] == task["task"]["id"]
    assert wait(reader, "task_end")["status"] == "completed"
    assert not any(wait(reader, "turn_end", 2)["outstanding"].values())


def test_live_shell_automation_reports_work_and_exit(start):
    spawn, work, _, _, _ = start
    (work / "opencode.json").write_text(json.dumps({"permission": {"bash": "allow"}}))
    proc, reader = spawn()
    send(proc, "submit", text="schedule automation test shell")
    assert wait(reader, "turn_end")["outcome"] == "success"
    result = wait(reader, "tool_result")
    assert not result["is_error"], repr(result.get("content"))
    running = wait(reader, "task_start")
    assert running["command"] == "sleep 3; echo AUTOMATION_OK"
    assert running["outstanding"]["background"] == 1
    send(proc, "status", ref="active")
    assert wait(reader, "state")["outstanding"]["background"] == 1
    ended = wait(reader, "task_end")
    assert ended["exit_code"] == 0 and "AUTOMATION_OK" in ended["output"]
    assert not any(ended["outstanding"].values())


def test_live_code_automation_reports_work_and_output(start):
    spawn, _, _, _, _ = start
    proc, reader = spawn()
    send(proc, "submit", text="schedule automation test code")
    assert wait(reader, "turn_end")["outcome"] == "success"
    result = wait(reader, "tool_result")
    assert not result["is_error"], repr(result.get("content"))
    running = wait(reader, "task_start")
    assert running["outstanding"]["background"] == 1
    ended = wait(reader, "task_end")
    assert ended["task"] == running["task"]
    assert ended["status"] == "completed" and "CODE_OK" in ended["output"], ended
    assert not any(ended["outstanding"].values())


@pytest.mark.parametrize("native_disabled", [False, True])
def test_live_automations_can_be_disabled(start, native_disabled):
    spawn, work, _, _, _ = start
    if native_disabled:
        (work / "opencode.json").write_text(json.dumps({"automations": False}))
    args = () if native_disabled else ("--no-opencode-automations",)
    proc, reader = spawn(*args)
    assert not reader.messages[0].get("capabilities", {}).get("automation_jobs")
    send(proc, "submit", text="Reply PONG")
    assert wait(reader, "turn_end")["outcome"] == "success"


def test_live_default_uses_native_config_and_preserves_saved_model_on_resume(start):
    spawn, _, _, _, _ = start

    def prompt(reader, proc, expected):
        send(proc, "submit", text="Reply with the model marker")
        assert wait(reader, "turn_end")["outcome"] == "success"
        assert "".join(m["text"] for m in reader.messages if m["type"] == "text") == expected
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0

    proc, reader = spawn()
    session_id = reader.messages[0]["session_id"]
    prompt(reader, proc, "CONFIGURED DEFAULT")
    proc, reader = spawn("--resume", session_id, "--model", "catalog/configured-explicit")
    prompt(reader, proc, "CONFIGURED EXPLICIT")
    proc, reader = spawn("--resume", session_id)
    prompt(reader, proc, "CONFIGURED EXPLICIT")


def test_live_local_only_ignores_the_configured_default_provider(start):
    spawn, _, _, _, _ = start
    proc, reader = spawn("--opencode-local-only")
    send(proc, "submit", text="Reply with the model marker")
    assert wait(reader, "turn_end")["outcome"] == "success"
    assert "".join(m["text"] for m in reader.messages if m["type"] == "text") == "PONG"


def test_live_can_resume_a_local_only_session_with_explicit_configured_model(start):
    spawn, _, _, _, _ = start
    proc, reader = spawn("--opencode-local-only")
    session_id = reader.messages[0]["session_id"]
    send(proc, "submit", text="Start a local session")
    assert wait(reader, "turn_end")["outcome"] == "success"
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0

    proc, reader = spawn("--resume", session_id, "--model", "catalog/configured-default")
    assert reader.messages[0]["session_id"] == session_id
    send(proc, "submit", text="Reply with the model marker")
    assert wait(reader, "turn_end")["outcome"] == "success"
    assert "".join(m["text"] for m in reader.messages if m["type"] == "text") == "CONFIGURED DEFAULT"
