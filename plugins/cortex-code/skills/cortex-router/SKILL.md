---
name: cortex-router
description: "Routes Snowflake operations to the selected local CLI or remote MCP backend. Loaded by the prompt filter for requests such as 'show Snowflake warehouses', 'list Snowflake tables', 'check data quality', 'inspect data governance', and 'analyze Snowflake queries'. Not for direct invocation or local file work; use $cortex-run for explicit delegation."
license: Proprietary. See LICENSE-SKILLS.md for complete terms
user-invocable: false
metadata:
  author: Snowflake Integration Team
  version: 3.8.3
  compatibility: Requires Python and either Cortex Code CLI or a host-authenticated managed MCP tool
---

# Cortex Code Router

Route Snowflake operations to the selected Cortex Code backend.

## First: Select the backend

Before any CLI check or routing script, run:

```bash
bash "${CLAUDE_PLUGIN_ROOT}/scripts/run_python.sh" "${CLAUDE_PLUGIN_ROOT}/scripts/router/backend.py"
```

Codex may use `${PLUGIN_ROOT}` instead of
`${CLAUDE_PLUGIN_ROOT}`. In Devin, use the absolute plugin root the prompt hook gives you. Stop on an error; do not guess a backend.

- `remote`: read and follow [Remote MCP delegation](references/remote-mcp.md),
  using only the exact tool returned by the helper. **Do not run the local steps
  below**, install Cortex, or disable the managed MCP connection. The remote
  workflow handles approval consent, schema checks, context and continuation.
- `local`: follow the existing CLI workflow below.

## Local CLI workflow

The local CLI has specialized bundled skills (data-quality, semantic views,
cost-intelligence, ML, governance, etc.).

**CRITICAL: Follow steps 1 → 2 → 3 in order. Do NOT skip to Step 3.**

In Devin CLI and Devin Desktop, `${CLAUDE_PLUGIN_ROOT}` is not set in your shell. The prompt hook gives
the exact commands with absolute paths: run those instead of the ones below.

## Step 1: Verify CLI

```bash
which cortex 2>/dev/null && cortex --version
```

If `cortex` is NOT found:
1. Tell the user: "Cortex Code CLI is not installed. Setting it up now."
2. Load the `snowflake-cortex-code:cortex-setup` skill using the Skill tool.
3. **STOP** — do not continue until the CLI is installed.

## Step 2: Confirm Routing

Run the routing script to check if this prompt should go to Cortex or stay in Claude Code:

```bash
bash "${CLAUDE_PLUGIN_ROOT}/scripts/run_python.sh" "${CLAUDE_PLUGIN_ROOT}/scripts/router/route_request.py" --prompt "USER_PROMPT_HERE"
```

Replace `USER_PROMPT_HERE` with the actual user prompt (shell-escaped).

If the prompt continues the previous Cortex turn (see [Multi-turn](#multi-turn---resume-last-vs-fresh)),
add `--resume-last` here too. Read on its own, "also show me the biggest tables" looks like local work.

The shared launcher selects a Python 3, preferring one with PyYAML.
Use Bash (Git Bash on Windows). It never retries a failed script under another interpreter.
If routing fails, STOP and report the error; do not bypass a configuration/policy error.

**Read the output carefully:**
- If the JSON output has **`"route": "cortex"`** → proceed to Step 3
- If the JSON output has **`"route": "claude"`** → **STOP**. Handle the request yourself with your own tools (sql_execute, Read, Write, etc.). Do NOT run execute_cortex.py.

## Step 3: Execute via Cortex Code

Only reach this step if Step 2 confirmed routing to Cortex.

Choose a security envelope based on the operation:
- **RO**: Read-only queries (SELECT, SHOW, DESCRIBE) — won't run DDL or DML
- **RW**: Data modifications, DDL (CREATE, ALTER, DROP), only when the user asked for a change
- **RESEARCH**: Read + web access, no writes
- **DEPLOY**: Full access (use sparingly)

Default to **RO**. Use **RW** only when the user asked to create, alter, load or delete something.

```bash
bash "${CLAUDE_PLUGIN_ROOT}/scripts/run_python.sh" "${CLAUDE_PLUGIN_ROOT}/scripts/router/execute_cortex.py" \
  --prompt "USER_PROMPT_HERE" \
  --envelope "RO"
```

Add `--connection CONNECTION_NAME` if a specific Snowflake connection is needed.

If the answer isn't good enough (complex SQL, multi-step analysis), re-send the prompt with a stronger model and keep the context: add `--model <name>` and/or `--effort <minimal|low|medium|high|xhigh|max>` together with `--resume-last`. Both are optional; unset, Cortex picks its defaults. Model names aren't validated by the plugin; your account decides which are available.

### Multi-turn: `--resume-last` vs fresh

Every cortex invocation returns a `session_id` that the router persists. Follow-up
turns can resume that session so Cortex sees the prior conversation -- real
multi-turn, not one-shot batches per prompt.

- **Add `--resume-last`** when the current prompt is a continuation of the
  previous Cortex turn: "keep going", "apply the top suggestion", "dig deeper",
  "also show me ...", "and for last quarter", or any clarification
  of an answer Cortex just gave.
- **Omit `--resume-last`** (start fresh) when the user switches topics, asks
  about a different database/warehouse, or begins a clearly new task.
- `--resume <session_id>` is also accepted if you have an explicit id.

```bash
# Follow-up on the previous Cortex turn
bash "${CLAUDE_PLUGIN_ROOT}/scripts/run_python.sh" "${CLAUDE_PLUGIN_ROOT}/scripts/router/execute_cortex.py" \
  --prompt "drill into the top customer" --envelope "RO" \
  --resume-last
```

**Timeout**: This command may take 30-90 seconds. If it takes longer than 2 minutes, it likely hung — kill the process and tell the user to try `$cortex-run` for direct invocation.

## Step 4: Return Results

Format Cortex's output for the user:
- Show SQL results in readable tables
- Display any generated artifacts or analysis
- Report success/failure clearly

## Notes

- Cortex has bundled skills for: data-quality, semantic-view, cost-intelligence, ML, governance, security, lineage, dynamic-tables, and more
- For simple SQL queries that don't need Cortex skills, Step 2 should route to Claude Code
- If routing or execution fails, STOP and report the error rather than bypassing the plugin
- Multi-turn context is preserved across invocations via `--resume-last` (see Step 3)
