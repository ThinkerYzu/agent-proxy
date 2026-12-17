"""Launch and open an OpenCode session through its private HTTP server."""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import secrets
import subprocess
from typing import IO, Sequence
from urllib.parse import urlencode, urlsplit

from agentproxy import log, orphans
from agentproxy.io_loop import run_backend_events
from agentproxy.opencode_api import OpenCodeAPI, OpenCodeError, OpenCodeEvents, session_path
from agentproxy.opencode_automation import automation_snapshot
from agentproxy.opencode_proxy import OpenCodeProxy
from agentproxy.orphans import OrphanReaper
from agentproxy.protocol import Emitter
from agentproxy.turn_tracker import TurnTracker
from agentproxy.user_input import InputRequests, input_timeout

STARTUP_TIMEOUT_S = 60
CLOSE_GRACE_S = 2
LOCAL_PROVIDER = "agent-proxy-local"
MIN_OPENCODE = (2, 6, 1)


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parse_args(argv):
    parser = Arguments(prog="agent-proxy --agent opencode", add_help=False, allow_abbrev=False)
    parser.add_argument("--model", "-m")
    parser.add_argument("--resume", "-r", nargs="?", const="")
    parser.add_argument("--continue", "-c", dest="latest", action="store_true")
    parser.add_argument("--fork-session", action="store_true")
    parser.add_argument("--opencode-automations", action=argparse.BooleanOptionalAction)
    providers = parser.add_mutually_exclusive_group()
    providers.add_argument("--opencode-local-only", action="store_true")
    providers.add_argument("--opencode-allow-hosted", dest="opencode_local_only", action="store_false")
    parser.set_defaults(opencode_local_only=False)
    args = parser.parse_args(argv)
    if args.resume is not None and args.latest:
        raise ValueError("--resume and --continue cannot be used together")
    if args.fork_session and args.resume is None and not args.latest:
        raise ValueError("--fork-session needs --resume or --continue")
    return args


def inline_config(base):
    config = json.loads(base.get("OPENCODE_CONFIG_CONTENT", "{}"))
    if not isinstance(config, dict):
        raise ValueError("OPENCODE_CONFIG_CONTENT must be a JSON object")
    return config


def configured_env(base, model, *, automations=None):
    """Keep OpenCode's provider configuration and optional session model."""
    if model is not None:
        provider, _, name = model.partition("/")
        if not provider or not name or any(character.isspace() for character in model):
            raise ValueError("--model needs provider/model when using configured OpenCode providers")
    env = dict(base)
    if automations is not None:
        config = inline_config(base)
        config["automations"] = automations
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    return env, model


def local_env(base, model, *, automations=None):
    """Select a single loopback provider without editing OpenCode config."""
    model = model or base.get("AGENTPROXY_OPENCODE_MODEL")
    if not model or not model.strip():
        raise ValueError("OpenCode needs a local model name in --model or AGENTPROXY_OPENCODE_MODEL")
    url = base.get("AGENTPROXY_OPENCODE_LOCAL_URL", "http://127.0.0.1:11434/v1")
    target = urlsplit(url)
    port = target.port
    if (port == 0 or target.scheme != "http" or target.hostname not in ("127.0.0.1", "::1", "localhost")
            or target.username is not None or target.password is not None or target.query or target.fragment):
        raise ValueError("AGENTPROXY_OPENCODE_LOCAL_URL must be an HTTP loopback model endpoint")
    config = inline_config(base)
    providers = config.setdefault("providers", {})
    policies = config.setdefault("policies", [])
    if not isinstance(providers, dict) or not isinstance(policies, list):
        raise ValueError("invalid OpenCode provider or policy configuration")
    providers[LOCAL_PROVIDER] = {
        "package": "aisdk:@ai-sdk/openai-compatible",
        "settings": {"baseURL": url},
        "models": {model: {"name": model}},
    }
    policies.extend([
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": LOCAL_PROVIDER, "effect": "allow"},
    ])
    model_id = f"{LOCAL_PROVIDER}/{model}"
    config.update(model=model_id, small_model=model_id, enabled_providers=[LOCAL_PROVIDER])
    if automations is not None:
        config["automations"] = automations
    return {**base, "OPENCODE_CONFIG_CONTENT": json.dumps(config)}, model_id


def open_session(api, cwd, args, model_id):
    version = api.request("GET", "/api/info").get("version")
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if not match or tuple(map(int, match.groups())) < MIN_OPENCODE:
        raise OpenCodeError("OpenCode 2.6.1 or later is required for the native server API")
    session_id = args.resume
    if args.latest or session_id == "":
        session_id = latest_session(api, cwd)
    if session_id is None:
        if args.fork_session:
            raise OpenCodeError("no OpenCode session in this directory to fork")
        session = api.request("POST", "/api/session", {})["data"]
    else:
        path = session_path(session_id)
        known = api.request("GET", path)["data"]
        if known.get("location", {}).get("directory") != cwd:
            project_id = api.request("GET", "/api/location").get("project", {}).get("id")
            if not project_id or known.get("projectID") != project_id:
                raise OpenCodeError("OpenCode session belongs to a different project")
        session = api.request("POST", path + "/fork", {})["data"] if args.fork_session else known
    session_id = session.get("id")
    if not isinstance(session_id, str) or not session_id:
        raise OpenCodeError("OpenCode returned no session ID")
    if model_id is not None:
        provider_id, name = model_id.split("/", 1)
        api.request("POST", session_path(session_id) + "/model",
                    {"model": {"providerID": provider_id, "id": name}})
    return session_id


def latest_session(api, cwd):
    params = {"order": "desc"}
    seen = set()
    while True:
        result = api.request("GET", "/api/session?" + urlencode(params))
        for session in result["data"]:
            session_id = session.get("id")
            if (isinstance(session_id, str) and not session.get("parentID")
                    and session.get("location", {}).get("directory") == cwd
                    and not session.get("time", {}).get("archived")):
                return session_id
        cursor = (result.get("cursor") or {}).get("next")
        if not isinstance(cursor, str) or not cursor or not result["data"]:
            return None
        if cursor in seen:
            raise OpenCodeError("OpenCode repeated a session list cursor")
        seen.add(cursor)
        params["cursor"] = cursor


def close(server):
    if server.stdin is not None:
        try:
            server.stdin.close()
        except BrokenPipeError:
            pass
    try:
        server.wait(CLOSE_GRACE_S)
    except subprocess.TimeoutExpired:
        server.terminate()
        try:
            server.wait(CLOSE_GRACE_S)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
    if server.stdout is not None:
        server.stdout.close()


def serve_opencode(stdin: IO[bytes], stdout: IO[str], passthrough: Sequence[str] = (),
                   *, user_input=False, approvals=False) -> int:
    tracker = TurnTracker()
    emitter = Emitter(tracker, out=stdout)
    try:
        args = parse_args(passthrough)
        inputs = InputRequests(input_timeout()) if user_input or approvals else None
        provider_env = local_env if args.opencode_local_only else configured_env
        env, model_id = provider_env(os.environ, args.model, automations=args.opencode_automations)
        password = secrets.token_urlsafe(32)
        env["OPENCODE_PASSWORD"] = password
        cwd = os.getcwd()
        problem = orphans.become_subreaper()
        if problem:
            log.log_text("opencode", f"cannot track orphaned processes: {problem}")
        binary = os.environ.get("AGENTPROXY_OPENCODE_BIN", "opencode")
        server = subprocess.Popen(
            [binary, "serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
        )
    except (ValueError, OSError) as exc:
        emitter.emit({"type": "error", "error": str(exc)})
        return 2

    assert server.stdout is not None
    proxy = events = None
    try:
        readable, _, _ = select.select([server.stdout], [], [], STARTUP_TIMEOUT_S)
        if not readable:
            raise OpenCodeError("OpenCode did not announce its private server address")
        announcement = server.stdout.readline()
        if not announcement:
            raise OpenCodeError("OpenCode exited before announcing its server address")
        api = OpenCodeAPI(json.loads(announcement)["url"], password)
        session_id = open_session(api, cwd, args, model_id)
        events = OpenCodeEvents(api)
        initial = events.wait_connected(STARTUP_TIMEOUT_S)
        automation_rows = automation_snapshot(api, cwd) if args.opencode_automations is not False else None
        reaper = None if problem else OrphanReaper(exclude=(server.pid,))
        emitter = Emitter(tracker, out=stdout,
                          extra_counts=(lambda: {"orphan": reaper.count()}) if reaper else None)
        proxy = OpenCodeProxy(session_id, api, tracker, emitter, reaper,
                              kill_orphans=os.environ.get("AGENTPROXY_KILL_ORPHANS", "").lower() in ("1", "true", "yes"),
                              inputs=inputs, approvals=approvals, automation_cwd=cwd if automation_rows is not None else None)
        proxy.announce_ready()
        if proxy.automations is not None:
            proxy.automations.observe(automation_rows, {session_id})
        proxy.on_messages(initial)
        reason = run_backend_events(proxy, events, stdin, events.fileno())
    except (KeyError, ValueError, OSError, RuntimeError) as exc:
        reason = str(exc)
    finally:
        if events is not None:
            events.close()
        close(server)
    if proxy is None:
        emitter.emit({"type": "error", "error": reason})
        return 2
    if reason != "stop" or any(emitter.outstanding().values()):
        proxy.poll_orphans()
        proxy.fail({
            "server_eof": "OpenCode event stream disconnected; its events cannot be replayed",
            "signal": "interrupted by signal",
            "stop": "OpenCode stopped with work still outstanding",
        }.get(reason, reason))
    return 0
