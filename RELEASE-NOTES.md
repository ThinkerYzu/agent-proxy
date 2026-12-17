# agent-proxy v0.3.2

The Claude backend now honors `CLAUDE_CONFIG_DIR` when locating session
transcripts. This fixes transcript reads and session lookup with
`--continue` or bare `--resume` for custom Claude configuration directories.
An unset or empty value uses `~/.claude/projects`.

## Installation

```bash
uv tool install thinkeryzu-agent-proxy==0.3.2
```

Or install with `pip install thinkeryzu-agent-proxy==0.3.2`. The command is
`agent-proxy`, and the Python import is `agentproxy`.
