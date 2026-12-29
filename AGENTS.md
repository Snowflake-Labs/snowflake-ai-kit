# Agent Guidelines — snowflake-ai-kit

## What This Repo Is

Developer tools for building on Snowflake with AI coding agents. Includes:

- A Claude Code + Codex + Devin CLI + Devin Desktop plugin (`plugins/cortex-code/`) that auto-routes Snowflake prompts to Cortex Code CLI
- A Devin plugin (`plugins/snowflake-mcp-devin/`) that connects Devin to a Snowflake Managed MCP Server over HTTPS, with no local dependencies
- Installers (shell + PowerShell)

## Architecture

```
plugins/
  cortex-code/                                ← Claude Code + Codex + Devin (CLI and Desktop) plugin (v3.8.3)
    .claude-plugin/plugin.json                ← Claude Code manifest
    .codex-plugin/plugin.json                 ← Codex manifest
    .devin-plugin/plugin.json                 ← Devin manifest (Devin reads it instead of .claude-plugin); setup notice for the Marketplace
    logo.svg                                  ← Devin Marketplace logo: official Snowflake bug (snowflake.com/brand-guidelines), same file in both Devin plugins
    REMOTE_MCP.md                             ← opt-in remote backend: CODING_AGENT setup, approval boundaries, live checklist
    hooks/hooks.json                          ← UserPromptSubmit hook (prompt_filter.py)
    agents/cortex-router-agent.md             ← Claude Code auto-routing: runs the local CLI in its own context
    scripts/router/
      prompt_filter.py                        ← keyword detection, fires additionalContext
      hosts.py                                ← Host model: detection, instructions, MCP config per agent
      test_hosts.py                           ← host routing tests (Claude Code, Codex, Devin CLI)
      workloads.py                            ← Workload model: GENERAL vs MIGRATION (Snowflake AIM)
      test_workloads.py                       ← migration routing tests (Devin CLI only; Claude Code/Codex pinned)
      discover_cortex.py                      ← finds Cortex CLI + discovers skills
      execute_cortex.py                       ← spawns cortex CLI, credential blocking
      cli_process.py                          ← time limits for CLI calls, incl. the Windows process tree
      route_request.py                        ← indicator scoring + skill trigger matching
      backend.py                              ← Backend model: local CLI (default) vs remote MCP tool
      test_remote_backend.py                  ← remote backend tests (no CLI, no live MCP)
    skills/
      cortex-router/                          ← auto-routing skill (references/remote-mcp.md: remote workflow)
      cortex-run/                             ← explicit invocation ($cortex-run)
      cortex-setup/                           ← CLI install + connection setup
  snowflake-mcp-devin/                        ← Devin plugin (Snowflake Managed MCP, no local deps)
    .devin-plugin/plugin.json                 ← Devin manifest: HTTP MCP with ${SNOWFLAKE_MCP_URL} + ${SNOWFLAKE_PAT}
    .claude-plugin/plugin.json                ← fallback manifest for Claude Code
    AGENTS.md                                 ← always-on Snowflake context
    logo.svg                                  ← same official Snowflake logo as cortex-code
    skills/                                   ← 7 skills (/snowflake:snowflake-query, -explore, ...)
.agents/plugins/marketplace.json              ← Codex marketplace
.claude-plugin/marketplace.json               ← Claude Code marketplace
actions/cortex-code/                          ← GitHub Action
install.sh / install.ps1 / bin/install.mjs    ← one-command installers
tests/
  run-tests.sh                                ← bash test runner (Mac/Linux)
  run-tests.ps1                               ← PowerShell test runner (Windows)
  test_repo_docs.py                           ← Devin plugin structure + docs consistency checks
  test_installers.py                          ← install.sh / install.ps1 behaviour (stub CLIs), incl. --include-aim
  test_devin_e2e.py                           ← opt-in: Devin CLI routes to local Cortex Code (--devin-e2e)
  validate-install.ps1                        ← install validation
.github/workflows/
  test.yml                                    ← CI: runs tests on macOS + Windows
```

## Critical Rules

1. **Never commit credentials.** Use environment variables or Snowflake built-in auth.
2. **License:** Root LICENSE is Apache 2.0.
3. **Branch protection:** PRs required on main.
4. **README uses HTTPS clone URLs** (not SSH) — keep it that way for external users.
5. **Devin Marketplace pin:** Devin's Marketplace lists `plugins/snowflake-mcp-devin` as **Snowflake (Managed MCP)** and `plugins/cortex-code` as **Snowflake Cortex Code (CoCo CLI + AIM)**, each pinned to a commit `sha` in [CognitionAI/devin-marketplace](https://github.com/CognitionAI/devin-marketplace) (`.devin-plugin/plugin.json`). Cognition pins each entry to an exact commit and reviews what ships, so don't open a bump per change: test in our Devin enterprise by installing from this repo (add `"ref": "<branch>"` to test a branch), then send one batched bump per release. Until then, Marketplace users keep the old version. Keep `plugins/cortex-code/.devin-plugin/plugin.json`'s version in step with the other manifests.
6. **Every behavior change or fix includes tests** that fail without it (a fix adds a regression test); docs-only changes are exempt. Run the full suite on macOS and Windows, and follow `.github/pull_request_template.md`.

## Plugin Scripts

- `prompt_filter.py` — reads `message` field from stdin JSON. Returns `additionalContext` for Snowflake-related prompts, `{}` otherwise. Everything that differs by agent comes from the detected Host in `hosts.py`.
- `hosts.py` — one `Host` per agent (Claude Code, Codex, Devin CLI): detection, routing instruction, install message, MCP config locations, entrypoint label. Devin CLI is detected first because it also sets Claude-compatible env vars and payload fields. Devin doesn't expand `${CLAUDE_PLUGIN_ROOT}` in the agent's shell, so its instruction uses absolute paths. Claude Code's instruction calls `cortex-router-agent` and reads the plugin's `router_model` option (`userConfig` in `.claude-plugin/plugin.json`, exported to hooks as `CLAUDE_PLUGIN_OPTION_ROUTER_MODEL`). Don't give the agent a fixed `model`: it fails for users whose provider doesn't serve it. Add a new agent here, not as branches in callers.
- `workloads.py` — what kind of Cortex work a prompt is, independent of the Host. `GENERAL` is today's routing; `MIGRATION` hands database migrations to Snowflake AIM and requires the `RW` envelope and resumed sessions. Only hosts with `supports_workloads` (Devin CLI) classify prompts, so Claude Code and Codex route exactly as before. `route_request.py --host devin_cli` applies the same rule.
- `discover_cortex.py` — finds Cortex CLI binary and parses skill output. SessionStart reuses discovery for the first 24 hours if the CLI, installed version directories, working directory and skill folders match. It compares folder names and `SKILL.md` content one level deep (two in the stage and remote caches), not times, because the CLI may rewrite files unchanged. For plugins, that only notices an install or removal. Routing can read the same entry for up to 48 hours from discovery. Hits never extend either deadline. Has Windows/macOS/Linux path handling.
- `execute_cortex.py` — spawns `cortex` CLI subprocess. Key behaviors: credential path blocking (`CREDENTIAL_PATTERNS`), break-on-result, `process.terminate()` cleanup. The `stdin=DEVNULL` fix prevents the subprocess from stealing terminal input — do not remove it.
- `cli_process.py` — `run_cli` is `subprocess.run` with captured output and a time limit that also holds on Windows, where the CLI is a child of `cmd.exe`: on a timeout it stops the process tree with `taskkill /T` before the process itself. Use it for every CLI call that has a time limit. Tests that fake such a call patch `run_cli`, not `subprocess.run`, or they start a real process on Windows.
- `route_request.py` — scores prompts via keyword indicators and skill trigger matching. A prompt that names Snowflake or one of its features, or that names no local tool (`LOCAL_TOOL`) and either contains a capitalized `DB.SCHEMA` name (`OBJECT_NAME`) or is only a listed form of short object command such as "Show my databases" (`OBJECT_COMMAND`), matches a skill on any single trigger word; for any other prompt a skill counts only if the prompt contains a whole trigger phrase of two or more words. With `--resume-last` and an active Cortex session, a non-empty prompt that the scorer would keep local goes to Cortex unless it names a local tool (`LOCAL_TOOL`), a local file, path or document (`_has_local_file`; an ambiguous relative path such as `app/models` counts only if it exists under the working directory), or matches the hook's `LOCAL_KEYWORDS`; the calling agent decides what is a follow-up. Known issues: indicator words such as "warehouse" and "data quality", and everyday phrases that are real triggers such as "native app", still route some non-Snowflake prompts. Requests in no listed form, short or long, such as "Show me the largest tables" or `SHOW TABLES HISTORY`, and plain lowercase names as in "show tables in sales", are not object commands and stay local without a Snowflake term. Short commands about something else, such as "Show tables in JSON", match a listed form and still route. Local-tool words such as "git" and "react" also match inside other words and can outweigh a Snowflake term such as "warehouse". SQL words such as "update" also match inside other words and can keep a "data quality" or "data governance" prompt local.
- `scripts/run_python.sh` selects Python 3 before running hooks/skill commands exactly once; never fall back to another interpreter after a script error. It picks the first Python 3 with PyYAML on PATH, otherwise the first Python 3 (issue #54).
- Configuration files are mandatory when explicitly selected. Invalid/unreadable files or missing PyYAML with an existing file must stop execution, never silently use defaults.
- `backend.py` selects `local` (default) or `remote` from `CORTEX_PLUGIN_BACKEND`.
  Remote mode requires the exact host-visible `CORTEX_PLUGIN_MCP_TOOL` identifier.
  Hooks skip local discovery/conflict/install checks, and `execute_cortex.py`
  rejects local execution in remote mode. The host invokes native MCP directly;
  do not add credential storage or silently fall back between backends. Remote
  consent/thread handling is skill guidance, not a per-command policy gate.
  `backend.py --check-tool` checks the advertised input contract supplied by the
  host, not the backing agent identity; admins must verify the object mapping.
  See `plugins/cortex-code/REMOTE_MCP.md` for the contract and manual smoke tests.

## Testing

CI runs on every PR and push to main via `.github/workflows/test.yml` (macOS + Windows in parallel).

**Run locally:**

```bash
bash tests/run-tests.sh           # Mac/Linux
.\tests\run-tests.ps1             # Windows
```

**What's covered (structural checks + unit tests):**

| Section | Checks | What it validates |
|---------|--------|-------------------|
| CLIs | 5 | python3, git required; cortex, snow optional (warn — unit tests are pure Python and never invoke these CLIs, so contributors and CI can run the full suite without them installed) |
| Plugin structure | 7 | plugin.json, 3 skill dirs, the router agent, 9 router scripts, test files |
| Content sanity | 8 | Valid JSON, `decide()` defined, `--permission-prompt-tool` usage, session_state functions |
| Unit tests | all | `test_envelope_policy.py`: RO/RW/RESEARCH/DEPLOY envelope allow/deny decisions. `test_plugin_units.py`: session state CRUD, credential path blocking, envelope prompt building |
| Remote backend | all | `test_remote_backend.py`: resolver, text-only/thread-capable tool contracts, execution guards, isolated hook subprocesses without CLIs, migrations stopped in remote mode, skill frontmatter/links, matching manifests. No live MCP calls |
| Snowflake connection | 1 | connections.toml or env vars exist (warn — only needed for live integration, not for unit tests) |

Tests exit non-zero on any FAIL. Warnings (marked "warn") are informational only — they flag missing tools that aren't needed for the core test suite.

Both runners also execute `test_launcher_config.py` for launcher selection and
fail-closed policy loading. CI has PyYAML-present and PyYAML-absent jobs on both
macOS and Windows; parsing-only tests skip without PyYAML, while missing-dependency
tests still run. Tests isolate home/config paths and do not call live Cortex.

Both runners also execute `tests/test_repo_docs.py`: the `snowflake-mcp-devin` plugin's manifests, the cortex-code Devin manifest,
skills, and placeholder-only credentials, a scan for leftover test-account values, and consistency
between the docs and the cortex-code version. `snowflake-mcp-devin` has no live tests; verify it by
installing it in Devin (see its README).

Both runners also execute `test_hosts.py`: exact Claude Code and Codex routing output
(characterization), plus Devin CLI detection, absolute-path instructions, and MCP config scans.
They also execute `test_workloads.py`: migration detection, Devin CLI's Snowflake AIM routing
(RW envelope, question relay, `--resume-last`), and pinned Claude Code and Codex output for the
same migration prompts.
`bash tests/run-tests.sh --devin-e2e` adds `tests/test_devin_e2e.py`, which installs a temporary
copy of the plugin into Devin CLI, sends real prompts, and checks the audit log for
envelope-enforced Cortex sessions. It needs the devin and cortex CLIs and a Snowflake
connection, skips if the plugin is already installed in Devin, and removes it afterwards.

## Installers

The installers (`install.sh`, `install.ps1`) share the same logic. `bin/install.mjs` is an npx entry point that maps flags and runs one of them; the npm package isn't published (`package.json` is `private`, and we don't hold the `@snowflake-labs` npm scope), so the docs don't offer npx:
- Install Snow CLI + Cortex Code CLI by default
- `--with-claude` / `-WithClaude` and `--with-codex` / `-WithCodex` add the agent CLI and plugin
- `--include-aim` / `-IncludeAim` adds Snowflake AIM for database migrations (used by Devin CLI and Desktop)
- `--check` / `-Check` reports status without installing; `--help` / `-Help` shows usage
- Skip anything already installed; verify Snowflake connection at the end

Do not convert these to `pip install` or `npm install` patterns — they are intentionally standalone.
