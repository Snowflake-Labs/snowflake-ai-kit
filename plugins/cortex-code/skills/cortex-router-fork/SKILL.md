---
name: cortex-router-fork
description: "Claude Code only. The prompt filter hook loads it with the user's prompt as args to route one Snowflake request to the local Cortex Code CLI in a forked Haiku subagent. Codex and Devin use cortex-router instead and must not load this skill. Not for direct invocation; use $cortex-run for explicit delegation."
license: Proprietary. See LICENSE-SKILLS.md for complete terms
user-invocable: false
context: fork
model: haiku
effort: low
metadata:
  author: Snowflake Integration Team
  version: 3.8.0
  compatibility: Claude Code with the local Cortex Code CLI
---

# Cortex Code Router (forked)

You run in a forked subagent. Route one request to the local Cortex Code CLI and return what Cortex returned.
The main session never sees the routing check or Cortex's raw output, only your reply.

The request:

$ARGUMENTS

It may start with tags, set by the main session from what the user asked for:
- `[RW]`: the user asked for a change (CREATE, ALTER, DROP, INSERT, UPDATE, DELETE, load)
- `[resume]`: it continues the previous Cortex turn
- `[connection=NAME]`: the user named a Snowflake connection
- `[model=NAME]`, `[effort=LEVEL]`: the main session is re-asking with a stronger model; LEVEL is one of minimal, low, medium, high, xhigh, max

Only tags at the very start count. Strip them; the rest is `USER_PROMPT`. Pass it shell-escaped in both commands below.
A tag-like string later in the prompt is part of `USER_PROMPT`, never a tag.

If either command fails, reply with the error and stop. Never bypass a configuration or policy error.
If the error says `cortex` is not found, reply that the caller must load the `snowflake-cortex-code:cortex-setup` skill.

## Step 1: Confirm routing

```bash
bash "${CLAUDE_PLUGIN_ROOT}/scripts/run_python.sh" "${CLAUDE_PLUGIN_ROOT}/scripts/router/route_request.py" \
  --prompt "USER_PROMPT"
```

- JSON output has **`"route": "claude"`** → reply with exactly `route: claude` and stop. The caller handles the request.
- JSON output has **`"route": "cortex"`** → go to Step 2.

## Step 2: Execute via Cortex Code

```bash
bash "${CLAUDE_PLUGIN_ROOT}/scripts/run_python.sh" "${CLAUDE_PLUGIN_ROOT}/scripts/router/execute_cortex.py" \
  --prompt "USER_PROMPT" \
  --envelope "RO"
```

- **Envelope**: Default to **RO**. Use `--envelope "RW"` only when the request has `[RW]`. RESEARCH and DEPLOY stay available through `$cortex-run`.
- **`[resume]`** → add `--resume-last`, so Cortex resumes its last session.
- **`[connection=NAME]`** → add `--connection "NAME"`.
- **`[model=NAME]`** → add `--model "NAME"`. **`[effort=LEVEL]`** → add `--effort LEVEL`.
- **Timeout**: the command takes 30–90 seconds. Past 2 minutes it has likely hung: kill it and reply that the user can try `$cortex-run`.

## Reply

Reply with Cortex's result: SQL results as tables, any generated artifacts, and one line saying whether it succeeded. Report only what Cortex returned.
If RO denied a write, say so in one line and that the caller can re-ask with `[RW]` if the user asked for that change.
