"""Thin wrapper around `ptyprocess.PtyProcess` for the inner `claude` TUI.

Geometry is locked at spawn (120 cols x 40 rows) and never resized; `SIGWINCH`
from the outer caller is intentionally not forwarded. The pty master fd is
flipped non-blocking so the `selectors` loop can drain it on EVENT_READ
without risk of stalling the single-threaded loop.

Hardening flags are applied here in `argv` / `env` rather than at the call
site so the wrapper has a single, auditable hardening surface.
"""

from __future__ import annotations

import errno
import os
import signal
import time
from typing import Optional, Sequence

import ptyprocess

from agentproxy import log


DEFAULT_COLS = 120
DEFAULT_ROWS = 40


class OutboundBuffer:
    """Bytes on their way to a non-blocking fd, kept until the fd takes them.

    The pty accepts only what fits in the kernel's buffer at that moment;
    while the inner is busy a large paste can be cut short. Written straight
    out with one `os.write`, the rest of a long prompt was simply dropped,
    the bracketed-paste end marker with it, so the submit CR and every
    re-send became newlines inside a paste that never closed (seen at
    11,776 bytes). This keeps the remainder and sends it on later `flush`
    calls, in order, so nothing typed is lost or reordered.
    """

    def __init__(self, fd: int, clock=time.monotonic) -> None:
        self._fd = fd
        self._clock = clock
        self._data = bytearray()
        # When the buffer last became empty: a submit CR must not follow
        # the paste end marker too closely (see input_encoder.SUBMIT_DELAY).
        self.drained_at = clock()

    @property
    def pending(self) -> int:
        """Bytes queued and not yet accepted by the fd."""
        return len(self._data)

    def write(self, data: bytes) -> int:
        """Queue `data` and send as much as the fd takes now; returns len(data)."""
        if data:
            self._data += data
            self.flush()
        return len(data)

    def flush(self) -> int:
        """Send queued bytes until the fd would block; returns what is still queued."""
        while self._data:
            try:
                sent = os.write(self._fd, self._data)
            except BlockingIOError:
                break
            if sent <= 0:
                break
            del self._data[:sent]
            if not self._data:
                self.drained_at = self._clock()
        return len(self._data)


class PtyDriver:
    """Owns the inner-`claude` pty pair; exposes non-blocking IO."""

    def __init__(
        self,
        argv: Sequence[str],
        env: dict[str, str],
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
    ) -> None:
        self._proc = ptyprocess.PtyProcess.spawn(
            list(argv),
            env=dict(env),
            dimensions=(rows, cols),
        )
        self._fd = self._proc.fd
        os.set_blocking(self._fd, False)
        self._out = OutboundBuffer(self._fd)

    @property
    def pending_output(self) -> int:
        """Bytes written but not yet accepted by the pty."""
        return self._out.pending

    @property
    def output_drained_at(self) -> float:
        """Monotonic time the outbound buffer last became empty."""
        return self._out.drained_at

    def flush(self) -> int:
        """Send more queued bytes to the pty; returns how many are still queued."""
        return self._out.flush()

    @property
    def fd(self) -> int:
        return self._fd

    @property
    def pid(self) -> int:
        return self._proc.pid

    def read(self, n: int) -> bytes:
        """Non-blocking read. Returns ``b""`` on EAGAIN or on pty EOF."""
        try:
            data = os.read(self._fd, n)
        except BlockingIOError:
            return b""
        except OSError as exc:
            # Linux raises EIO on the master side after the child closes its
            # controlling tty; treat that as EOF rather than an error.
            if exc.errno in (errno.EIO,):
                return b""
            raise
        log.log_bytes("pty.in", data)
        return data

    def write(self, data: bytes) -> int:
        """Queue `data` for the pty, in order; the io loop flushes what does not fit now."""
        log.log_bytes("pty.out", data)
        return self._out.write(data)

    def send_signal(self, sig: int) -> None:
        try:
            self._proc.kill(sig)
        except (OSError, ProcessLookupError):
            pass

    def is_alive(self) -> bool:
        return self._proc.isalive()

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        """Block (up to ``timeout`` seconds) for the child to exit.

        Returns the exit status, or ``None`` if the timeout expires while the
        child is still alive.
        """
        if timeout is None:
            self._proc.wait()
            return self._proc.exitstatus
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._proc.isalive():
                return self._proc.exitstatus
            try:
                time.sleep(0.05)
            except (KeyboardInterrupt, SystemExit):
                # Signal delivered during grace-period sleep — stop waiting;
                # the caller's signal handler will run after we return.
                break
        return None

    def close(self, grace: float = 2.0, send_exit: bool = True) -> Optional[int]:
        """Graceful shutdown: optionally send ``/exit\\r`` first, then ``SIGTERM``.

        ``send_exit=False`` skips the ``/exit\\r`` write and goes straight to
        SIGTERM. Use this when a turn is in flight: the inner TUI accumulates
        PTY bytes during an API call and would append "/exit" to the pending
        user message when writing the transcript, corrupting the session.

        Returns the child's exit status if it terminated within the grace
        window plus a brief post-SIGTERM wait, otherwise ``None``.
        """
        if self._proc.isalive():
            # "/exit" typed behind an unfinished paste would land in the
            # composer and submit the partial prompt as a message, which the
            # next --resume then answers; give queued bytes a moment, and
            # if they still do not go, stop by signal instead.
            deadline = time.monotonic() + 1.0
            while self._out.flush() and time.monotonic() < deadline:
                self.read(65536)
                time.sleep(0.01)
            if self._out.pending:
                send_exit = False
            if send_exit:
                try:
                    os.write(self._fd, b"/exit\r")
                except OSError:
                    pass
                self.wait(timeout=grace)
        if self._proc.isalive():
            self.send_signal(signal.SIGTERM)
            self.wait(timeout=1.0)
        try:
            self._proc.close(force=True)
        except OSError:
            pass
        return self._proc.exitstatus
