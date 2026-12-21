"""`agent-proxy --agent codex` as a process, against the fake app-server over stdio.

What `tests/requirements/test_codex.py` cannot reach: argv parsing, the
startup order, the environment the app-server is spawned into, the loop over
real pipes, and the exit codes. `AGENTPROXY_CODEX_BIN` points the proxy at a
wrapper that runs `tests/fake_app_server.py`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

FAKE = Path(__file__).resolve().parent.parent / "fake_app_server.py"


@pytest.fixture
def codex_bin(tmp_path) -> Path:
    wrapper = tmp_path / "codex"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    wrapper.chmod(0o755)
    return wrapper


def run_proxy(codex_bin, tmp_path, args=(), lines=(), env_extra=None, timeout=20):
    """Run one proxy to completion; return (exit status, messages)."""
    env = {**os.environ, "AGENTPROXY_CODEX_BIN": str(codex_bin), **(env_extra or {})}
    env.pop("FAKE_CODEX_ACCOUNT", None)
    if env_extra and "FAKE_CODEX_ACCOUNT" in env_extra:
        env["FAKE_CODEX_ACCOUNT"] = env_extra["FAKE_CODEX_ACCOUNT"]
    stdin = "".join(json.dumps(line) + "\n" for line in lines)
    done = subprocess.run(
        [sys.executable, "-m", "agentproxy", "--agent", "codex", *args],
        input=stdin.encode(),
        capture_output=True,
        cwd=tmp_path,
        env=env,
        timeout=timeout,
    )
    messages = [json.loads(line) for line in done.stdout.decode().splitlines()]
    return done.returncode, messages


def test_a_prompt_runs_end_to_end_and_the_stream_drains(codex_bin, tmp_path):
    status, messages = run_proxy(
        codex_bin, tmp_path, lines=[{"type": "submit", "text": "reply ok", "ref": "a"}]
    )
    assert status == 0
    assert [m["type"] for m in messages] == ["ready", "ack", "turn_start", "text", "turn_end"]
    assert messages[0]["agent"] == "codex"
    assert messages[-1]["basis"] == "codex:completed"
    assert not any(messages[-1]["outstanding"].values())


@pytest.mark.parametrize("how, reason", [("full", ": fake spend cap reached"), ("silent", ""), ("exit", "")])
def test_a_system_error_reaches_the_client_with_codex_s_reason(codex_bin, tmp_path, how, reason):
    """`exit`: a server that dies during the wait is still reported as the system error."""
    status, messages = run_proxy(
        codex_bin, tmp_path, lines=[{"type": "submit", "text": f"syserr {how}"}]
    )
    assert status == 0
    assert [m["type"] for m in messages] == ["ready", "ack", "turn_start", "error", "turn_end"]
    assert messages[3]["error"] == "codex reported a system error on the thread" + reason
    assert messages[4]["basis"] == "error"
    assert not any(messages[-1]["outstanding"].values())


def test_an_api_key_in_the_environment_never_reaches_codex(codex_bin, tmp_path):
    """The fake reports an API-key login if it can see a key, as real codex
    would bill one; the proxy starting normally means it saw none."""
    status, messages = run_proxy(
        codex_bin,
        tmp_path,
        lines=[{"type": "status"}],
        env_extra={"OPENAI_API_KEY": "sk-test", "CODEX_API_KEY": "sk-test"},
    )
    assert status == 0
    assert messages[0]["type"] == "ready"


@pytest.mark.parametrize("account", ["apiKey", "none"])
def test_an_account_that_is_not_chatgpt_is_refused_before_ready(codex_bin, tmp_path, account):
    status, messages = run_proxy(codex_bin, tmp_path, env_extra={"FAKE_CODEX_ACCOUNT": account})
    assert status == 2
    (only,) = messages
    assert only["type"] == "error"
    assert "not ChatGPT" in only["error"]


def test_resuming_a_thread_codex_does_not_know_is_refused(codex_bin, tmp_path):
    """Requirement 15(b): a claude session id handed to codex is an error at
    startup, not an empty conversation."""
    status, messages = run_proxy(
        codex_bin, tmp_path, args=["--resume", "4f0d2a61-claude-session"]
    )
    assert status == 2
    assert messages[0]["type"] == "error"
    assert "not found" in messages[0]["error"]


def test_continue_resumes_the_newest_thread(codex_bin, tmp_path):
    status, messages = run_proxy(codex_bin, tmp_path, args=["--continue"])
    assert status == 0
    assert messages[0]["session_id"] == "th-old"


def test_a_claude_only_option_is_refused_by_name(codex_bin, tmp_path):
    status, messages = run_proxy(codex_bin, tmp_path, args=["--allowedTools", "Bash"])
    assert status == 2
    assert messages == [
        {
            "seq": 1,
            "type": "error",
            "outstanding": messages[0]["outstanding"],
            "error": "--allowedTools has no codex equivalent",
        }
    ]


def test_a_missing_codex_binary_is_reported(tmp_path):
    status, messages = run_proxy(tmp_path / "no-such-codex", tmp_path)
    assert status == 2
    assert "not found" in messages[0]["error"]


def test_input_timeout_config_rejected_before_starting(codex_bin,tmp_path):
    status,messages=run_proxy(codex_bin,tmp_path,args=['--user-input'],env_extra={'AGENTPROXY_INPUT_TIMEOUT_S':'nan'})
    assert status == 2 and len(messages) == 1
    assert messages[0]['type'] == 'error' and 'AGENTPROXY_INPUT_TIMEOUT_S' in messages[0]['error']


@pytest.mark.parametrize('action',['answer','expire','eof'])
def test_choice_round_trip_through_real_process(codex_bin,tmp_path,action):
    from tests.live.test_live_session import Reader
    env={**os.environ,'AGENTPROXY_CODEX_BIN':str(codex_bin),'AGENTPROXY_INPUT_TIMEOUT_S':'0.5' if action=='expire' else '60'}
    proc=subprocess.Popen([sys.executable,'-m','agentproxy','--agent','codex','--user-input'],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,cwd=tmp_path,env=env)
    reader=Reader(proc)
    def send(c):proc.stdin.write(json.dumps(c)+'\n');proc.stdin.flush()
    try:
        send({'type':'submit','text':'ask'})
        messages=reader.wait_for(lambda ms:any(m['type']=='input_request' for m in ms),5)
        request=next(m['request'] for m in messages if m['type']=='input_request')
        assert messages[0]['capabilities']['user_input'] is True
        assert messages[0]['outstanding']['input']==0
        if action=='answer':
            send({'type':'answer','request':request['id'],'answers':{'q-1':{'choices':['o-2']}},'ref':'pick'})
        elif action=='eof':proc.stdin.close()
        messages=reader.wait_for(lambda ms:any(m['type']=='turn_end' for m in ms),5)
        resolved=[m for m in messages if m['type']=='input_resolved']
        assert len(resolved)==1
        assert resolved[0]['reason']=={'answer':'answered','expire':'expired','eof':'dismissed'}[action]
        assert messages[-1]['outstanding']['input']==0
        if action=='answer':
            assert any(m.get('type')=='text' and 'Green' in m.get('text','') for m in messages)
        if not proc.stdin.closed:proc.stdin.close()
        assert proc.wait(timeout=5)==0
    finally:
        if proc.poll() is None:proc.kill();proc.wait()
