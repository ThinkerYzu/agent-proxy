# agent-proxy v0.3.4

This release fixes prompts that reached Claude Code cut off or were reported
under the wrong turn, and improves how a failed Codex session is reported.
Commands and message types are unchanged. Upgrade if you send prompts to
Claude Code.

## Claude

- **Long prompts arrive whole.** A prompt over about 12,000 bytes could lose
  its end while Claude was busy, and what was left could be joined with the
  next prompt, without an error. Chinese text reached that size between 4,000
  and 5,000 characters. The proxy now sends the whole prompt before it submits
  it.
- **Multi-line prompts end their own turn.** Claude Code 2.1.353 records the
  line breaks of a prompt differently, so the reply to a multi-line prompt
  could run as an `unowned` turn while the prompt's own turn stayed open until
  it timed out as `fallback:unmatched`.
- After a prompt that Claude never confirmed, the proxy no longer types
  `/exit` at shutdown. That could submit the leftover text as a message, which
  the next resume then answered.

## Codex

- The `error` message for a Codex system error now includes Codex's own
  reason, for example a spend cap. The proxy waits up to one second for it.
- A failed session no longer reports a second `orphan_start` for a process it
  has already abandoned.
- A failed session ignores further commands, so a late prompt is no longer
  acknowledged and left open. Do not wait for an `ack` after the session's
  `error`.

## Install

```sh
uv tool install thinkeryzu-agent-proxy==0.3.4
```

Or run `pip install thinkeryzu-agent-proxy==0.3.4`. The command is
`agent-proxy` and the Python import is `agentproxy`. Install and configure
the agent binary separately.
