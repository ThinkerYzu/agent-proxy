"""Outbound writes to the pty: a paste larger than the pty buffer arrives whole.

The inner claude reads its pty only between other work, so a long prompt
written in one `os.write` used to be cut at whatever the kernel accepted
(11,776 bytes in the field); the paste end marker went with the tail.
"""

import os
import pty
import time
import tty

from agentproxy.input_encoder import BRACKETED_PASTE_END, SUBMIT, encode_user_message_chunks
from agentproxy.pty_driver import OutboundBuffer


def _pair():
    master, slave = pty.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    os.set_blocking(slave, False)
    return master, slave


def _drain(fd):
    out = bytearray()
    while True:
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return bytes(out)
        if not chunk:
            return bytes(out)
        out += chunk


def test_a_paste_larger_than_the_pty_buffer_is_kept_and_sent_in_order():
    master, slave = _pair()
    try:
        paste, submit = encode_user_message_chunks(
            {"type": "user", "message": {"role": "user", "content": "x" * 200_000 + "\nend"}}
        )
        buf = OutboundBuffer(master)
        buf.write(paste)
        # Nobody has read yet: the kernel took only part of it.
        assert 0 < buf.pending < len(paste)
        buf.write(submit)
        received = bytearray()
        deadline = time.monotonic() + 10
        while (buf.pending or len(received) < len(paste) + len(submit)) and time.monotonic() < deadline:
            received += _drain(slave)
            buf.flush()
            time.sleep(0.001)
        assert bytes(received) == paste + submit
        assert bytes(received).index(BRACKETED_PASTE_END) < bytes(received).rindex(SUBMIT)
        assert buf.pending == 0
    finally:
        os.close(master)
        os.close(slave)


def test_drained_at_moves_only_when_the_buffer_empties():
    master, slave = _pair()
    clock = iter(float(t) for t in range(100)).__next__
    try:
        buf = OutboundBuffer(master, clock=clock)
        start = buf.drained_at
        buf.write(b"y" * 300_000)
        assert buf.pending and buf.drained_at == start
        while buf.pending:
            _drain(slave)
            buf.flush()
        assert buf.drained_at > start
    finally:
        os.close(master)
        os.close(slave)


def test_a_small_write_goes_out_at_once():
    master, slave = _pair()
    try:
        buf = OutboundBuffer(master)
        assert buf.write(b"hello\r") == 6
        assert buf.pending == 0
        assert _drain(slave) == b"hello\r"
    finally:
        os.close(master)
        os.close(slave)


class SlowPty:
    """A pty that takes queued bytes only a few flushes after each write."""

    def __init__(self) -> None:
        self._read_fd, self._write_fd = os.pipe()
        self.log: list[tuple[str, bytes]] = []
        self.pending_output = 0
        self.output_drained_at = 0.0

    @property
    def fd(self) -> int:
        return self._read_fd

    def read(self, _n: int) -> bytes:
        return b""

    def write(self, data: bytes) -> int:
        self.log.append(("queued", data))
        self.pending_output += len(data)
        return len(data)

    def flush(self) -> int:
        if self.pending_output:
            self.pending_output = max(0, self.pending_output - 1000)
            if not self.pending_output:
                self.output_drained_at = time.monotonic()
                self.log.append(("drained", b""))
        return self.pending_output

    def close(self) -> None:
        for fd in (self._read_fd, self._write_fd):
            os.close(fd)


class DeafScreen:
    def feed(self, data: bytes) -> None:
        pass


def test_the_submit_cr_waits_until_the_paste_has_drained():
    from agentproxy.io_loop import run

    driver = SlowPty()
    message = {"type": "user", "message": {"role": "user", "content": "z" * 10_000}}
    try:
        run(
            driver,
            DeafScreen(),
            initial_messages=[message],
            stop_when=lambda: any(data == SUBMIT for _, data in driver.log),
            select_timeout=0.01,
            max_duration=5,
        )
    finally:
        driver.close()
    kinds = [kind for kind, _ in driver.log]
    assert kinds[0] == "queued" and kinds[1] == "drained"
    assert driver.log[2] == ("queued", SUBMIT)
