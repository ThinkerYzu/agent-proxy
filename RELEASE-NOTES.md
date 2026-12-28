# agent-proxy v0.3.5

This release relays the questions that Codex asks without waiting for an
answer. It matters only if you use `--user-input` with Codex. Nothing changes
for Claude Code and OpenCode.

## Codex

- **Asynchronous questions are input requests.** Some Codex models ask with
  `request_user_input_async`: the turn goes on, and the reply is expected
  later. Until now these questions reached clients as plain `text`. They are
  now `input_request` messages with `"async": true` and `"blocking": false`.
- **An answer joins the running turn.** If no turn can take it, it gets a user
  turn of its own, announced by a second `ack` without `ref` and `request`.
- **`input_resolved` has a new field, `delivered_to`,** which names the turn
  that got the answer.

See [Asynchronous Codex questions](https://github.com/ThinkerYzu/agent-proxy/blob/v0.3.5/API.md#asynchronous-codex-questions).

## Upgrading

- Clients that ignore unknown fields need no change to keep working. Count the
  turn of a second `ack` like any other turn.
- Without `--user-input`, these questions still arrive as `text`.

## Validation

The offline tests cover this with a scripted app server. The live tests passed
with Claude Code and OpenCode 2.6.1. Those with a real Codex model have not been
run for this release.

Install or upgrade with:

```bash
uv tool install --upgrade thinkeryzu-agent-proxy
```
