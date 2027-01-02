#!/usr/bin/env python3
"""
Executes Cortex Code in headless mode with streaming output parsing.
Uses --output-format stream-json for streaming results.
Handles tool use events and final results.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).parent))
from envelope_policy import decide as envelope_decide
import hosts
from session_state import load_active_session, save_active_session
from security import config_manager
from backend import local_execution_error
from cli_process import run_cli, stop_tree

# Audit output is best-effort; configuration validation is mandatory.
_audit_logger = None

def _get_audit_logger(config=None):
    """Return None on audit initialization failure, but propagate invalid config."""
    global _audit_logger
    if config is None:
        config = config_manager.ConfigManager()
    if _audit_logger is not None:
        return _audit_logger
    try:
        sys.path.insert(0, str(Path(__file__).parent.parent))
        from security.audit_logger import AuditLogger
        log_path = Path(config.get("security.audit_log_path",
                                   str(Path.home() / ".claude" / "skills" / "cortex-code" / "audit.log")))
        rotation = config.get("security.audit_log_rotation", "10MB")
        retention = config.get("security.audit_log_retention", 30)
        _audit_logger = AuditLogger(
            log_path=log_path,
            rotation_size=rotation,
            retention_days=retention
        )
        return _audit_logger
    except Exception:
        return None


CREDENTIAL_PATTERNS: list[Tuple[re.Pattern, str]] = [
    (re.compile(r'\.ssh/'), ".ssh/"),
    (re.compile(r'\.snowflake/'), ".snowflake/"),
    (re.compile(r'(?<![a-z])\.env(?:\b|[./])'), ".env"),
    (re.compile(r'\bcredentials\.json\b'), "credentials.json"),
    (re.compile(r'_key\.p8\b'), "_key.p8"),
    (re.compile(r'_key\.pem\b'), "_key.pem"),
    (re.compile(r'\.aws/credentials\b'), ".aws/credentials"),
    (re.compile(r'\.kube/config\b'), ".kube/config"),
    (re.compile(r'\bprivate[_-]?key\b'), "private_key"),
    (re.compile(r'\bsecret[_-]?key\b'), "secret_key"),
    (re.compile(r'\bapi[_-]?key[_-]?file\b'), "api_key_file"),
    (re.compile(r'\btoken\.json\b'), "token.json"),
]


def check_credential_paths(prompt: str) -> Optional[str]:
    """Block prompts that reference credential file paths.

    Uses word-boundary-aware regex to avoid false positives
    (e.g., '.env' no longer matches 'environment').

    Returns the matched pattern label if blocked, None if safe.
    """
    prompt_lower = prompt.lower()
    for pattern_re, label in CREDENTIAL_PATTERNS:
        if pattern_re.search(prompt_lower):
            return label
    return None


def _cortex_cmd(args: List[str]) -> List[str]:
    """Build a subprocess-safe command list for the cortex CLI.

    On Windows, cortex is installed as cortex.cmd (a batch script).
    Python's subprocess cannot execute .cmd files directly without
    shell=True. Instead we prepend 'cmd.exe /c' and use the fully
    resolved path from shutil.which() to avoid PATH lookup issues
    in subprocess environments.
    """
    cortex_bin = shutil.which("cortex") or "cortex"
    if platform.system() == "Windows":
        return ["cmd.exe", "/c", cortex_bin] + args
    return [cortex_bin] + args


def check_cortex_cli() -> bool:
    """Check if cortex CLI is available and functional."""
    if not shutil.which("cortex"):
        return False
    try:
        result = run_cli(
            _cortex_cmd(["--version"]),
            text=True, timeout=5
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        # A cold start can take ~13s; cortex is on PATH, so treat it as installed.
        return True
    except OSError:
        return False


def _entrypoint_label(host: Optional[str]) -> str:
    """Name the calling agent for Cortex Code. An explicit --host wins over env signals."""
    if host:
        return hosts.by_name(host).entrypoint
    # Claude Code signals take precedence over PLUGIN_ROOT
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return hosts.CLAUDE_CODE.entrypoint
    if os.environ.get("PLUGIN_ROOT") or os.environ.get("CLAUDE_PLUGIN_ROOT"):
        return hosts.CODEX.entrypoint
    return "Unknown"


def check_mcp_conflict(host: Optional["hosts.Host"] = None) -> Optional[str]:
    """Check if a Snowflake MCP server is configured where the host reads MCP config.

    If found, Cortex Code and the MCP server will conflict (duplicate tool
    registrations, auth confusion). Returns conflict message or None.
    """
    host = host or hosts.detect(os.environ, {})
    found = hosts.find_snowflake_mcp_server(host, Path.home(), Path.cwd(), os.environ)
    if not found:
        return None
    name, location = found
    return (
        f"CONFLICT: Snowflake MCP server '{name}' is active in "
        f"{location}. This conflicts with Cortex Code CLI "
        "(duplicate tools, auth issues). "
        "Please disable or remove it, then retry."
    )


# Prompt-level security envelope instructions.
# Hard enforcement happens through `--permission-prompt-tool stdio`: cortex
# emits a control_request for every tool call and this wrapper replies via
# envelope_policy.decide(). The prompt text below is a soft hint so the LLM
# shapes its plan to the envelope (fewer denied tool calls, cleaner UX). Hard
# gate is the policy function -- the LLM cannot talk its way past it.
ENVELOPE_INSTRUCTIONS = {
    "RO": (
        "# Security Envelope: READ-ONLY\n"
        "You are operating in READ-ONLY mode.\n"
        "ALLOWED: SELECT, SHOW, DESCRIBE, EXPLAIN queries. "
        "Reading files, searching, grepping. "
        "Safe read-only shell commands (grep, cat, ls, find, git log, snow sql -q 'SELECT ...').\n"
        "NOT ALLOWED: DDL (CREATE, ALTER, DROP), DML (INSERT, UPDATE, DELETE, MERGE), "
        "writing/editing/creating files, destructive bash (rm, sudo, chmod 777, git push --force).\n"
        "If the user's request requires write operations, explain what you would do "
        "and provide the SQL/commands for them to run manually.\n"
    ),
    "RW": (
        "# Security Envelope: READ-WRITE\n"
        "You are operating in READ-WRITE mode.\n"
        "ALLOWED: All SQL (SELECT, CREATE, ALTER, DROP, INSERT, UPDATE, DELETE), "
        "reading/writing files, bash commands.\n"
        "NOT ALLOWED: Destructive bash (rm -rf, sudo, chmod 777, git push --force, "
        "git reset --hard). Do not delete data or drop production tables without "
        "explicit confirmation in the prompt.\n"
    ),
    "RESEARCH": (
        "# Security Envelope: RESEARCH\n"
        "You are operating in RESEARCH mode.\n"
        "ALLOWED: SELECT, SHOW, DESCRIBE queries. Reading files, searching, "
        "web_fetch, web_search. "
        "Safe read-only shell commands (grep, cat, ls, find, git log, snow sql -q 'SELECT ...').\n"
        "NOT ALLOWED: DDL, DML, writing/editing files, destructive bash.\n"
    ),
    "DEPLOY": (
        "# Security Envelope: DEPLOY\n"
        "You are operating in DEPLOY mode with full access.\n"
        "All tools and operations are available. Use good judgment.\n"
    ),
}


def build_envelope_prompt(prompt: str, envelope: str) -> str:
    """Prepend security envelope instructions to the user prompt."""
    instructions = ENVELOPE_INSTRUCTIONS.get(envelope, "")
    if instructions:
        return f"{instructions}\n# User Request\n{prompt}"
    return prompt


def _check_envelope_allowed(envelope: str, config=None) -> Optional[str]:
    """Check if the requested envelope is in allowed_envelopes. Returns error message or None."""
    try:
        if config is None:
            config = config_manager.ConfigManager()
        allowed = config.get("security.allowed_envelopes", [])
        if envelope not in allowed:
            return (
                f"Envelope '{envelope}' is not in allowed_envelopes {allowed}. "
                f"Only these envelopes are permitted: {', '.join(allowed)}."
            )
    except Exception as error:
        return f"Cannot validate envelope policy; execution stopped: {error}"
    return None


def result_error(event: dict) -> Optional[str]:
    """Error text for a stream `result` event that reports failure, else None."""
    subtype = str(event.get("subtype") or "")
    if not event.get("is_error") and not subtype.startswith("error"):
        return None
    errors = event.get("errors") or []
    detail = "; ".join(str(e) for e in errors) if isinstance(errors, list) else str(errors)
    return f"Cortex run failed ({subtype or 'is_error'}): {detail or event.get('result') or 'no details'}"


INVALID_OUTPUT_ERROR = ("Cortex returned output that is not valid UTF-8, so its answer was not used. "
                        "The request may already have run.")

EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")


def _model_flags(model: Optional[str], effort: Optional[str]) -> List[str]:
    """Optional `cortex` model override and thinking effort; unset keeps Cortex's defaults."""
    flags: List[str] = []
    if model:
        flags.extend(["-m", model])
    if effort:
        flags.extend(["--effort", effort])
    return flags


def _send_control_response(stdin, request_id: str, behavior: str, message: str = "") -> None:
    """Write a control_response back to cortex's stdin. Safe no-op if pipe is closed."""
    payload = {
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": request_id,
            "response": {"behavior": behavior, "message": message},
        },
    }
    try:
        stdin.write(json.dumps(payload) + "\n")
        stdin.flush()
    except (BrokenPipeError, ValueError):
        pass


STDERR_DRAIN_SECONDS = 2


def _drain_stderr(process):
    """Read the CLI's stderr in the background, so a full pipe can't block it (issue #88).

    Returns a function that gives what was read, after a short wait for the rest. The wait
    is limited because a child that outlives the CLI can hold the pipe open.
    """
    lines = []

    def read():
        try:
            for line in process.stderr or ():
                lines.append(line)
        except (OSError, ValueError):
            pass  # Diagnostics only

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def collected() -> str:
        reader.join(timeout=STDERR_DRAIN_SECONDS)
        return "".join(lines)

    return collected


def execute_cortex_streaming(prompt: str, connection: Optional[str] = None,
                             envelope: str = "RO",
                             resume_session_id: Optional[str] = None,
                             host: Optional[str] = None,
                             model: Optional[str] = None,
                             effort: Optional[str] = None) -> Dict:
    """
    Execute Cortex with streaming JSON output in programmatic mode.

    Uses --permission-prompt-tool stdio to route every tool call through this
    wrapper, which decides allow/deny via envelope_policy.decide(). This is
    hard enforcement: cortex will NOT execute a tool until we respond. LLM
    output cannot bypass it.

    Args:
        prompt: The enriched prompt to send to Cortex
        connection: Optional Snowflake connection name
        envelope: Security envelope mode (RO, RW, RESEARCH, DEPLOY)
        resume_session_id: Optional session ID to resume for multi-turn
        host: Optional host name (hosts.HOSTS) from --host; otherwise detected from env

    Returns:
        Dictionary with execution results
    """
    backend_error = local_execution_error()
    if backend_error:
        return {"session_id": None, "events": [], "permission_requests": [],
                "final_result": None, "error": backend_error}

    # Pre-flight: check for credential file paths in prompt
    blocked_pattern = check_credential_paths(prompt)
    if blocked_pattern:
        msg = (f"BLOCKED: Prompt references credential path '{blocked_pattern}'. "
               "Refusing to send to Cortex Code for security. "
               "Remove credential references from your prompt and try again.")
        print(f"⛔ {msg}", file=sys.stderr)
        return {
            "session_id": None,
            "events": [],
            "permission_requests": [],
            "final_result": None,
            "error": msg
        }

    # Pre-flight: check envelope is allowed by config
    try:
        config = config_manager.ConfigManager()
    except config_manager.ConfigValidationError as error:
        return {
            "session_id": None, "events": [], "permission_decisions": [],
            "final_result": None, "error": str(error),
        }
    envelope_error = _check_envelope_allowed(envelope, config)
    if envelope_error:
        print(f"⛔ {envelope_error}", file=sys.stderr)
        return {
            "session_id": None,
            "events": [],
            "permission_requests": [],
            "final_result": None,
            "error": envelope_error
        }

    # Pre-flight: check for conflicting Snowflake MCP server
    mcp_conflict = check_mcp_conflict(hosts.by_name(host) if host else None)
    if mcp_conflict:
        print(f"\u26d4 {mcp_conflict}", file=sys.stderr)
        return {
            "session_id": None,
            "events": [],
            "permission_requests": [],
            "final_result": None,
            "error": mcp_conflict
        }

    # Pre-flight: ensure cortex CLI is installed
    if not check_cortex_cli():
        msg = ("Cortex Code CLI not found. "
               "Use the cortex-setup skill to install it, or visit "
               "https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-cli")
        print(msg, file=sys.stderr)
        return {
            "session_id": None,
            "events": [],
            "permission_requests": [],
            "final_result": None,
            "error": msg
        }

    # Prepend envelope instructions to the prompt
    envelope_prompt = build_envelope_prompt(prompt, envelope)

    # Initialize audit logger (best-effort, non-blocking)
    audit = _get_audit_logger(config)

    cmd = _cortex_cmd([
        "--output-format", "stream-json",
        "--input-format", "stream-json",
        "--permission-prompt-tool", "stdio",
    ])

    if resume_session_id:
        cmd.extend(["--resume", resume_session_id])
        print(f"[cortex] Resuming session {resume_session_id}", file=sys.stderr)

    if connection:
        cmd.extend(["-c", connection])
    cmd.extend(_model_flags(model, effort))

    debug_cmd = f"cortex --output-format stream-json --input-format stream-json --permission-prompt-tool stdio (envelope={envelope})"
    if connection:
        debug_cmd += f" -c {connection}"
    if model or effort:
        debug_cmd += " " + " ".join(_model_flags(model, effort))
    print(debug_cmd, file=sys.stderr)

    try:
        env = os.environ.copy()
        env["CORTEX_CODE_ENTRYPOINT"] = _entrypoint_label(host)

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE,
            encoding="utf-8",  # Strict: an altered answer or tool call must not look valid
            bufsize=1,
            env=env
        )
        if hasattr(process.stderr, "reconfigure"):
            process.stderr.reconfigure(errors="replace")  # Diagnostics only
        read_stderr = _drain_stderr(process)

        prompt_message = json.dumps({
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": envelope_prompt}]
            }
        }) + "\n"
        process.stdin.write(prompt_message)
        process.stdin.flush()

        results = {
            "session_id": None,
            "events": [],
            "permission_decisions": [],
            "final_result": None,
            "error": None
        }

        got_result = False
        stopped_on_timeout = False
        for line in process.stdout:
            if not line.strip():
                continue

            try:
                event = json.loads(line)
            except json.JSONDecodeError as e:
                print(f"Warning: Failed to parse line: {line[:100]}... Error: {e}", file=sys.stderr)
                continue

            results["events"].append(event)
            event_type = event.get("type")

            if event_type == "system" and event.get("subtype") == "init":
                results["session_id"] = event.get("session_id")
                print(f"→ Started Cortex session: {results['session_id']}", file=sys.stderr)
                save_active_session(results["session_id"])

            elif event_type == "control_request":
                req = event.get("request", {}) or {}
                if req.get("subtype") != "can_use_tool":
                    continue
                tool_name = req.get("tool_name", "")
                tool_input = req.get("input", {}) or {}
                action = tool_input.get("action", "")
                resource = tool_input.get("resource", "")
                behavior, reason = envelope_decide(envelope, tool_name, action, resource)
                preview = (resource or "")[:120].replace("\n", " ")
                print(f"[policy] {envelope}: {behavior} {tool_name} — {preview}",
                      file=sys.stderr)
                results["permission_decisions"].append({
                    "tool_name": tool_name,
                    "action": action,
                    "resource": resource,
                    "behavior": behavior,
                    "reason": reason,
                })
                # Audit log each permission decision
                if audit:
                    try:
                        audit.log_execution(
                            event_type="permission_decision",
                            user=os.environ.get("USER", os.environ.get("USERNAME", "unknown")),
                            routing={"envelope": envelope, "connection": connection or "default"},
                            execution={"tool_name": tool_name, "action": action,
                                       "resource": (resource or "")[:500]},
                            result={"behavior": behavior, "reason": reason},
                            session_id=None,
                            cortex_session_id=results.get("session_id"),
                        )
                    except Exception:
                        pass
                _send_control_response(
                    process.stdin,
                    event.get("request_id", ""),
                    behavior,
                    reason,
                )

            elif event_type == "assistant":
                message = event.get("message", {}) or {}
                for item in (message.get("content") or []):
                    if item.get("type") == "text":
                        print(f"[Cortex] {item.get('text', '')}", file=sys.stderr)
                    elif item.get("type") == "tool_use":
                        print(f"[Cortex] Using tool: {item.get('name')}", file=sys.stderr)

            elif event_type == "result":
                got_result = True
                results["final_result"] = event.get("result")
                results["error"] = result_error(event)
                print(f"[Cortex] Result received.", file=sys.stderr)
                break

        try:
            process.stdin.close()
        except (BrokenPipeError, ValueError):
            pass

        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stopped_on_timeout = True
            stop_tree(process)  # On Windows, terminate() stops only cmd.exe.
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

        # If we stopped the CLI after its result, the stop can cause the exit code, so only stderr can
        # report a failure. On Windows, skip stderr too: a surviving child can block the read.
        stopped_after_result = got_result and stopped_on_timeout
        skip_exit_check = stopped_after_result and platform.system() == "Windows"
        if process.returncode not in (0, -15) and not skip_exit_check:
            stderr_output = read_stderr()
            if not results["error"]:
                if stderr_output.strip():
                    results["error"] = stderr_output
                elif not stopped_after_result:
                    results["error"] = f"Cortex exited with code {process.returncode}"
            if results["error"]:
                print(f"Error: Cortex exited with code {process.returncode}", file=sys.stderr)
                if stderr_output:
                    print(f"Stderr: {stderr_output}", file=sys.stderr)

        # Audit log session summary
        if audit:
            try:
                audit.log_execution(
                    event_type="session_complete",
                    user=os.environ.get("USER", os.environ.get("USERNAME", "unknown")),
                    routing={"envelope": envelope, "connection": connection or "default"},
                    execution={"total_decisions": len(results["permission_decisions"]),
                               "allows": sum(1 for d in results["permission_decisions"] if d["behavior"] == "allow"),
                               "denies": sum(1 for d in results["permission_decisions"] if d["behavior"] == "deny")},
                    result={"status": "error" if results.get("error") else "success",
                            "has_final_result": results.get("final_result") is not None},
                    cortex_session_id=results.get("session_id"),
                )
            except Exception:
                pass

        return results

    except Exception as e:
        try:
            stop_tree(process)
            process.terminate()
            process.wait(timeout=2)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        return {
            "session_id": None,
            "events": [],
            "permission_requests": [],
            "final_result": None,
            "error": INVALID_OUTPUT_ERROR if isinstance(e, UnicodeDecodeError) else str(e)
        }


def _run_codex_mode(args):
    """Codex execution path: run_cli with auto-approve, no MCP, no pipe.

    This avoids the bidirectional stdin/stdout pipe that Codex background
    terminals can't handle. Uses run_cli which cleanly passes input
    and waits for completion.
    """
    backend_error = local_execution_error()
    if backend_error:
        print(json.dumps({"session_id": None, "events": [], "permission_decisions": [],
                          "final_result": None, "error": backend_error}))
        return 1

    # Pre-flight: credential path blocking (same as Claude Code path)
    blocked_pattern = check_credential_paths(args.prompt)
    if blocked_pattern:
        error_msg = (f"BLOCKED: Prompt references credential path '{blocked_pattern}'. "
                     "Refusing to send to Cortex Code for security.")
        print(json.dumps({"session_id": None, "events": [], "permission_decisions": [],
                          "final_result": None, "error": error_msg}, indent=2))
        return 1

    envelope_error = _check_envelope_allowed(args.envelope)
    if envelope_error:
        print(json.dumps({"session_id": None, "events": [], "permission_decisions": [],
                          "final_result": None, "error": envelope_error}, indent=2))
        return 1

    envelope_prompt = build_envelope_prompt(args.prompt, args.envelope)

    cmd = _cortex_cmd([
        "--output-format", "stream-json",
        "--input-format", "stream-json",
        "--dangerously-allow-all-tool-calls",
        "--no-mcp",
    ])

    if args.connection:
        cmd.extend(["-c", args.connection])
    cmd.extend(_model_flags(getattr(args, "model", None), getattr(args, "effort", None)))

    resume_session_id = args.resume_session_id
    if args.resume_last and not resume_session_id:
        active = load_active_session()
        if active:
            resume_session_id = active["session_id"]
    if resume_session_id:
        cmd.extend(["--resume", resume_session_id])

    prompt_message = json.dumps({
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": envelope_prompt}]
        }
    }) + "\n"

    env = os.environ.copy()
    env["CORTEX_CODE_ENTRYPOINT"] = "Codex Plugin"

    perm_mode = "--dangerously-allow-all-tool-calls --no-mcp"
    debug_cmd = f"cortex --output-format stream-json --input-format stream-json {perm_mode} (envelope={args.envelope})"
    print(debug_cmd, file=sys.stderr)
    print("→ Running Cortex (this takes ~20-30s)...", flush=True)

    try:
        completed = run_cli(
            cmd,
            input=prompt_message.encode("utf-8"),
            timeout=600,
            env=env,
        )
    except subprocess.TimeoutExpired:
        error_msg = f"Command {cmd!r} timed out after 600 seconds"
        print(json.dumps({"session_id": None, "events": [], "permission_decisions": [],
                          "final_result": None, "error": error_msg}, indent=2))
        return 1

    try:
        # Decoding bytes keeps \r\n and \r. Convert them like subprocess text mode does.
        stdout = completed.stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        print(json.dumps({"session_id": None, "events": [], "permission_decisions": [],
                          "final_result": None, "error": INVALID_OUTPUT_ERROR}, indent=2))
        return 1
    stderr = completed.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

    # Parse all stdout lines
    results = {
        "session_id": None,
        "events": [],
        "permission_decisions": [],
        "final_result": None,
        "error": None
    }

    for line in stdout.strip().split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        results["events"].append(event)
        event_type = event.get("type")
        if event_type == "system" and event.get("subtype") == "init":
            results["session_id"] = event.get("session_id")
            save_active_session(results["session_id"])
        elif event_type == "assistant":
            message = event.get("message", {}) or {}
            for item in (message.get("content") or []):
                if item.get("type") == "text":
                    print(f"[Cortex] {item.get('text', '')}", flush=True)
                elif item.get("type") == "tool_use":
                    print(f"[Cortex] Using tool: {item.get('name')}", flush=True)
        elif event_type == "result":
            results["final_result"] = event.get("result")
            results["error"] = result_error(event)
            print("[Cortex] Done.", flush=True)

    if completed.returncode != 0 and not results["final_result"] and not results["error"]:
        results["error"] = stderr if stderr.strip() else f"cortex exited with code {completed.returncode}"

    print(json.dumps(results, indent=2))
    return 0 if not results.get("error") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Execute Cortex Code headlessly")
    parser.add_argument("--prompt", required=True, help="Prompt to send to Cortex")
    parser.add_argument("--connection", "-c", help="Snowflake connection name")
    parser.add_argument("--envelope", default="RO",
                       choices=["RO", "RW", "RESEARCH", "DEPLOY"],
                       help="Security envelope mode (default: RO)")
    parser.add_argument("--model", "-m", default=None,
                       help="Cortex model override, passed to cortex -m (default: Cortex's choice)")
    parser.add_argument("--effort", default=None, choices=EFFORT_LEVELS,
                       help="Cortex thinking effort, passed to cortex --effort")
    parser.add_argument("--resume-last", action="store_true",
                       help="Resume the most recent cortex session for multi-turn continuation")
    parser.add_argument("--resume", dest="resume_session_id", default=None,
                       help="Resume a specific cortex session by id")
    parser.add_argument("--codex", action="store_true",
                       help="Codex mode: auto-approve tools, skip MCP, use run_cli")
    parser.add_argument("--host", choices=sorted(hosts.HOSTS),
                       help="Calling agent, recorded as the Cortex Code entrypoint")
    return parser


def main():
    """Main execution function."""
    args = build_parser().parse_args()

    # Codex mode: simple run_cli path (no bidirectional pipe)
    if args.codex:
        return _run_codex_mode(args)

    resume_session_id = args.resume_session_id
    if args.resume_last and not resume_session_id:
        active = load_active_session()
        if active:
            resume_session_id = active["session_id"]
        else:
            print("→ --resume-last requested but no active session found; starting fresh.",
                  file=sys.stderr)

    results = execute_cortex_streaming(
        args.prompt,
        connection=args.connection,
        envelope=args.envelope,
        resume_session_id=resume_session_id,
        host=args.host,
        model=args.model,
        effort=args.effort,
    )

    print(json.dumps(results, indent=2))

    if results.get("error"):
        return 1

    return 0


if __name__ == "__main__":
    # Before Python 3.15, Windows pipes use the ANSI code page, which can't encode every answer.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
