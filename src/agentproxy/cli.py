"""The `agent-proxy` entry point: spawn the inner `claude` and serve stdio.

    echo '{"type":"submit","text":"Reply PONG"}' | agent-proxy

Reads line-delimited commands on stdin, drives an interactive `claude` on a
pty, and writes the turn-aware protocol to stdout. Unrecognised arguments are
forwarded to the inner `claude`, so a client passes `--resume` or `--model`
straight through.

This module is the process boundary and nothing else — it owns the pty, the
transcript file, stdout and the signal handlers, and hands every decision to
`Proxy`. To read what the proxy *does*, start there; to replay a recorded
session through the tracker with no process at all, see `replay.py`.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import IO, Optional, Sequence

from agentproxy import inner_claude, log, orphans
from agentproxy.codex_cli import serve_codex
from agentproxy.codex_proxy import AGENT_CODEX
from agentproxy.fallback import FallbackEot
from agentproxy.io_loop import (
    RESUBMIT_QUIESCENCE_S,
    SEND_QUIESCENCE_S,
    run as run_loop,
)
from agentproxy.liveness import Liveness
from agentproxy.input_bridge import InputBridge
from agentproxy.user_input import InputRequests, input_timeout
from agentproxy.opencode_cli import serve_opencode
from agentproxy.opencode_proxy import AGENT_OPENCODE
from agentproxy.orphans import OrphanReaper
from agentproxy.protocol import Emitter
from agentproxy.proxy import AGENT_CLAUDE, Proxy
from agentproxy.pty_driver import PtyDriver
from agentproxy.screen_model import ScreenModel
from agentproxy.submit_queue import SubmitQueue
from agentproxy.transcript_tailer import TranscriptTailer
from agentproxy.turn_tracker import TurnTracker


# Beat between the keys of a multi-key dialog answer (e.g. Down then Enter for
# the trust/resume prompts). Empirically 150ms comfortably clears the repaint
# a Down-arrow triggers; the failure mode below SUBMIT_DELAY (0.05s) is a
# permanently stuck session with no retry, so this errs high rather than
# tight. Tunable for diagnostics.
DIALOG_ANSWER_DELAY_S = float(os.environ.get("AGENTPROXY_DIALOG_ANSWER_DELAY_S", "0.15"))

# What happens to the processes the proxy adopted when it exits. Off, they
# are left running and reported `abandoned`: the only default that cannot
# kill a server the model detached on purpose. On, they get SIGTERM, a grace
# period, then SIGKILL, each reported with its real ending.
KILL_ORPHANS = os.environ.get("AGENTPROXY_KILL_ORPHANS", "").lower() in ("1", "true", "yes")

# Why the loop ended, in the words the closing `error` message uses. `stop` is
# in here for one case only: the client closed stdin while a background task
# was still running, which `should_stop` deliberately does not wait for — the
# client that would hear about it has already gone.
_ABORT_REASONS = {
    "stop": "client closed stdin with background work still running",
    "crashed": "the proxy stopped unexpectedly",
    "pty_eof": "inner claude exited",
    "stdin_eof": "client closed stdin mid-turn",
    "signal": "interrupted by signal",
    "timeout": "inner claude went silent",
}


def _build_parser() -> argparse.ArgumentParser:
    # No abbreviations: every argument the proxy does not claim belongs to the
    # inner agent, and a prefix match would quietly claim one of those.
    parser = argparse.ArgumentParser(
        prog="agent-proxy",
        allow_abbrev=False,
        description=(
            "Turn-aware JSON stream around an inner coding agent. Reads "
            "{\"type\":\"submit\",\"text\":...} and {\"type\":\"status\"} on "
            "stdin; writes turn_start / turn_end / text / tool_use and the "
            "outstanding counts on stdout. Unrecognised arguments go to the "
            "inner agent: forwarded to `claude`, or mapped for codex."
        ),
    )
    parser.add_argument(
        "--no-bypass-permissions", action="store_true",
        help="use native permission checks and relay approvals as client choices (implies --user-input)",
    )
    parser.add_argument(
        "--user-input", action="store_true",
        help="relay agent questions to the client (AGENTPROXY_INPUT_TIMEOUT_S defaults to 86400)",
    )
    parser.add_argument(
        "--agent",
        choices=(AGENT_CLAUDE, AGENT_CODEX, AGENT_OPENCODE),
        default=AGENT_CLAUDE,
        help="the inner agent: an interactive claude TUI (default), codex app-server, or the OpenCode native server",
    )
    return parser


def _read_task_output(path: str) -> Optional[str]:
    """The tail of a background task's own output file, or None if unreadable.

    Read as bytes and only the last few KB, so a large build log costs one
    bounded seek-and-read rather than loading the whole file just to keep the
    last 256 characters `Proxy` will actually use.
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            data = handle.read()
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def _open_tailer(session_id: str, tail_mode: str, started_at: datetime) -> TranscriptTailer:
    """Point the tailer at the transcript the inner `claude` is about to write.

    Every session id is known before the spawn, so the path is always
    deterministic and the old directory-diff is gone. Must
    still be constructed *before* the inner starts, so a resume seeks past the
    file's existing contents rather than past whatever the inner has appended
    by the time we look.
    """
    return TranscriptTailer.for_known_path(
        os.getcwd(),
        session_id,
        start_at_end=(tail_mode == "from_end"),
        skip_before=started_at if tail_mode == "fork" else None,
    )


def serve(
    stdin: IO[bytes],
    stdout: IO[str],
    passthrough: Sequence[str] = (),
    *, user_input: bool = False, bypass_permissions: bool = True,
) -> int:
    """Run one proxied session, from spawn to the last message on stdout.

    Returns 0 for a session that ran, 2 for session flags that name no single
    session. That is the one case where `ready` is not the first message,
    because there is no session to be ready for: the failure is reported as a
    lone `error` and nothing is spawned.
    """
    # Stamped before the spawn so a forked session's backfill — which carries
    # the original's timestamps — is entirely in the past by this clock.
    started_at = datetime.now(timezone.utc)
    user_input = user_input or not bypass_permissions
    bridge = None
    inputs = None
    try:
        session_id, tail_mode, argv = inner_claude.resolve_session(passthrough)
        launch_argv = inner_claude.build_argv(argv, user_input=user_input, bypass_permissions=bypass_permissions)
        if user_input:
            inputs = InputRequests(input_timeout())
            version = subprocess.check_output(["claude", "--version"], text=True, timeout=10)
            match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
            if not match or tuple(map(int, match.groups())) < (2, 1, 316):
                raise ValueError("--user-input requires Claude Code >= 2.1.316")
            bridge = InputBridge()
            launch_argv = bridge.argv(launch_argv, inputs.timeout_s, permission_approvals=not bypass_permissions)
    except (ValueError, OSError, subprocess.SubprocessError) as bad_flags:
        if bridge is not None:
            bridge.close()
        Emitter(TurnTracker(), out=stdout).emit(
            {"type": "error", "error": str(bad_flags)}
        )
        stdout.flush()
        return 2
    tailer = _open_tailer(session_id, tail_mode, started_at)

    # Before the spawn: a parent dying reparents its children to the nearest
    # subreaper *at that moment*, so the flag has to be on already. Where it
    # cannot be set the proxy runs as before, with no `orphan` count at all.
    subreaper_problem = orphans.become_subreaper()
    if subreaper_problem is not None:
        log.log_text("proxy", f"not a subreaper, orphans uncounted: {subreaper_problem}")

    try:
        driver = PtyDriver(
            launch_argv, env=inner_claude.build_env(dict(os.environ))
        )
    except Exception:
        if bridge is not None:
            bridge.close()
        raise
    # The inner is a direct child too, but `PtyDriver` waits on it itself.
    reaper = None if subreaper_problem else OrphanReaper(exclude=(driver.pid,))

    def _send_keys(keys: Sequence[bytes]) -> None:
        # A cancel's `Esc`, and the `Esc` `Esc` that clears a handed-back
        # prompt: paced like a dialog answer, for the same repaint race, and
        # the second `Esc` must follow the first inside the inner's "Esc
        # again to clear" window, which 150ms is well within.
        for key in keys:
            time.sleep(DIALOG_ANSWER_DELAY_S)
            driver.write(key)

    def _answer_dialog(prompt: str, keys: Sequence[bytes]) -> None:
        # `keys` is computed per frame by `Liveness` from where the wanted
        # option actually sits on screen, not a fixed guess — see its
        # docstring for why a fixed one broke once already.
        #
        # A key written the instant the dialog is detected can arrive while
        # the inner is still mid-repaint of that very frame and gets eaten
        # the same way an unpaced submit CR does (see SUBMIT_DELAY) —
        # observed live as a trust-prompt dialog that renders correctly but
        # never advances, with no further frame ever produced. `on_prompt`
        # fires once per appearance, so a swallowed key here has no retry.
        # `DIALOG_ANSWER_DELAY_S` gives each key, including the first, a beat
        # to land against a settled frame; a multi-key answer (arrow(s) then
        # Enter) needs the same beat between its own keys too, since the
        # arrow's repaint is exactly what the Enter must not race.
        for key in keys:
            time.sleep(DIALOG_ANSWER_DELAY_S)
            driver.write(key)

    tracker = TurnTracker()
    # Shared with the io loop, which stamps `last_pty` on every pty read. The
    # fallback tier reads it to tell a silent inner from a busy one.
    activity: dict[str, float] = {}
    proxy = Proxy(
        tracker=tracker,
        emitter=Emitter(
            tracker,
            out=stdout,
            extra_counts=(lambda: {"orphan": reaper.count()}) if reaper else None,
        ),
        queue=SubmitQueue(),
        liveness=Liveness(on_prompt=_answer_dialog),
        fallback=FallbackEot(),
        read_entries=tailer.read_new,
        read_output=_read_task_output,
        activity=activity,
        reaper=reaper,
        kill_orphans=KILL_ORPHANS,
        send_keys=_send_keys,
        inputs=inputs,
        bridge=bridge,
        bypass_permissions=bypass_permissions,
    )

    # `on_query` answers the inner's terminal-capability probes (DA1,
    # XTVERSION). Without it, claude >= 2.1.162 never enables mode-2026
    # synchronised output, no frame ever commits, and the send gate — which
    # waits on an idle frame — stays shut forever.
    model = ScreenModel(on_commit=proxy.on_commit, on_query=driver.write)

    def _tick() -> None:
        # Poll the screen as well as taking committed frames: the inner paints
        # its first dialog before enabling mode-2026, so a trust prompt can sit
        # on a frame that never commits and would otherwise never be answered.
        proxy.on_commit(model.screen)
        proxy.on_iteration()

    proxy.announce_ready(session_id)

    # Starts at "crashed" so that an exception out of the loop is treated as
    # the abort it is, rather than inheriting the clean-stop path's `/exit`.
    outcome = "crashed"
    try:
        outcome = run_loop(
            driver,
            model,
            stdin=stdin,
            on_stdin_line=proxy.on_stdin_line,
            on_user_message=proxy.on_typed,
            on_stdin_eof=proxy.on_stdin_eof,
            on_iteration=_tick,
            send_initial_when=proxy.is_ready_to_send,
            confirm_send_when=proxy.submit_landed,
            send_quiescence_s=SEND_QUIESCENCE_S,
            resubmit_quiescence_s=RESUBMIT_QUIESCENCE_S,
            stop_when=proxy.should_stop,
            activity=activity,
        )
    except Exception as failure:  # noqa: BLE001 — reported, then re-raised
        proxy.fail(f"proxy failed: {failure}")
        raise
    finally:
        # `/exit\r` is only safe on a clean stop. Any other outcome means a
        # turn may be in flight, and the inner appends "/exit" to the pending
        # user message when it writes the transcript — corrupting the session
        # a client may later resume. SIGTERM alone is enough there.
        # A prompt that never bound may still be in the composer, so the same
        # holds after an unmatched turn even on a clean stop.
        driver.close(send_exit=(outcome == "stop" and not proxy.prompt_lost))
        if bridge is not None:
            bridge.close()
        stdout.flush()

    # Requirement 11 at the process boundary: whatever cut the loop short,
    # every turn it opened still gets an end-of-turn. A clean stop with
    # nothing outstanding says nothing at all.
    if outcome != "stop" or proxy.has_unfinished_work:
        log.log_text("proxy", f"loop ended: {outcome}")
        proxy.fail(_ABORT_REASONS.get(outcome, outcome))
    stdout.flush()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args, passthrough = _build_parser().parse_known_args(argv)
    if args.agent == AGENT_CODEX:
        return serve_codex(sys.stdin.buffer, sys.stdout, passthrough=passthrough, user_input=args.user_input, bypass_permissions=not args.no_bypass_permissions)
    if args.agent == AGENT_OPENCODE:
        return serve_opencode(sys.stdin.buffer, sys.stdout, passthrough,
                              user_input=args.user_input, approvals=args.no_bypass_permissions)
    return serve(sys.stdin.buffer, sys.stdout, passthrough=passthrough, user_input=args.user_input, bypass_permissions=not args.no_bypass_permissions)


if __name__ == "__main__":
    raise SystemExit(main())
