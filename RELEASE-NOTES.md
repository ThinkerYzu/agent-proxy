# agent-proxy v0.3.3

This release adds OpenCode as a third backend. Use `agent-proxy --agent opencode`
with OpenCode 2.6.1 or later. The proxy starts a private OpenCode server on
loopback and translates native session events into the agent-proxy protocol.

- Submit, cancel, resume, and fork OpenCode sessions. The proxy reports child
  executions as agent tasks and reports unowned turns when child results wake
  an idle parent.
- Relay native questions and one-time permission decisions through the
  existing client input protocol.
- Track automation work when OpenCode's configuration enables it.
  `--no-opencode-automations` disables it for an individual launch.
- Use OpenCode's configured model providers and billing by default.
  `--opencode-local-only` selects a loopback model endpoint.

Clients select the new backend with `--agent opencode`. They can use the
existing submit, cancel, status, and answer commands. See the
[OpenCode wire contract](https://github.com/ThinkerYzu/agent-proxy/blob/v0.3.3/API.md#the-opencode-agent)
for supported arguments and OpenCode-specific turn endings.

## Install

```sh
uv tool install thinkeryzu-agent-proxy==0.3.3
```

Or run `pip install thinkeryzu-agent-proxy==0.3.3`. The command is
`agent-proxy` and the Python import is `agentproxy`. Install and configure
the agent binary separately.
