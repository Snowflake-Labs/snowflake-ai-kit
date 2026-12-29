#!/usr/bin/env python3
"""
LLM-based routing logic to determine if request should go to Cortex Code or Claude Code.
Uses semantic understanding rather than simple keyword matching.
"""

import json
import os
import re
import sys
import argparse
import unicodedata
from pathlib import Path
from typing import Optional, Dict, Any

# Add parent directory to path for security imports
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))
from security.config_manager import ConfigManager, ConfigValidationError
from security.cache_manager import CacheManager
import hosts
import prompt_filter
import workloads
from execute_cortex import SSH_KEY_NAME
from session_state import load_active_session


# Snowflake/Cortex indicators — strong indicators always count
SNOWFLAKE_INDICATORS_STRONG = [
    "snowflake", "cortex", "warehouse", "snowpark", "data warehouse",
    "cortex ai", "cortex search", "cortex analyst", "dynamic table",
    "snowflake database", "snowflake schema", "snowflake table",
    "data governance", "data quality", "trust my data",
    "ml function", "classification", "forecasting",
]

# Contextual indicators — only count when a strong indicator is also present.
# These are common English words that happen to also be Snowflake object types.
SNOWFLAKE_INDICATORS_CONTEXTUAL = [
    "stream", "task", "stage", "pipe",
]

# Non-Snowflake indicators (route to Claude Code)
CLAUDE_CODE_INDICATORS = [
    "local file", "git", "github", "commit", "push", "pull request",
    "python script", "javascript", "react", "frontend", "backend",
    "postgres", "mysql", "mongodb", "redis",
    "docker", "kubernetes", "infrastructure",
    "read file", "write file", "edit file", "create file"
]

# Object names. Lowercase names need an underscore, or a dot with five characters after it, so
# "markdown" and "models.py" do not count. (?-i:...) keeps capitals significant.
_CAPITALS = r"(?-i:_*[A-Z][A-Z0-9_$]*)"
_QUOTED = r'"[\w$]+"'
_PART = rf"(?:{_CAPITALS}|{_QUOTED})"
_NAME = (rf"(?:(?!\w\b){_PART}(?:\.{_PART}){{0,2}}"           # SALES, RAW.PUBLIC, "Raw"."Public"
         r"|[a-z][a-z0-9]*_[\w$]+"                            # sales_db
         r"|[a-z_][\w$]*(?:\.[a-z_][\w$]*)?\.[a-z_][\w$]{4,})")  # analytics.public
_ANY_NAME = rf"(?:[\w$]+(?:\.[\w$]+){{0,2}}|{_QUOTED}(?:\.{_QUOTED}){{0,2}})"

# A prompt that is only a short object command, such as "Show my databases", "List tables in
# analytics.public" or "Describe table ORDERS". Other words after the object make it no match:
# "show the tables in this PDF" is local work.
_OBJECTS = r"(?:databases|schemas|tables|warehouses|roles)"
_SCOPE = (r" (?:in|from) (?:(?:(?:the|my|this|our) )?(?:current )?(?:account|database|schema)"
          rf"|(?:database|schema) {_ANY_NAME}|(?:(?:the|my|our) )?{_NAME} (?:database|schema)|{_NAME})")
_LIKE = r" like '[^']*'"
_ACCESS = r" (?:that )?i (?:own|can access|have access to)"
OBJECT_COMMAND = re.compile(
    r"(?:(?:can|could) you )?(?:please )?(?:show|list|describe|desc)(?: me)?"
    r"(?: a list of)?(?: all)?(?: of)?(?: the| my| our)? "
    rf"(?:(?:terse |external |hybrid |event |transient )?{_OBJECTS}(?:(?:,|,? and) {_OBJECTS})*"
    rf"(?:{_LIKE})?(?:{_SCOPE})?(?:{_LIKE})?(?: starts with '[^']*')?(?: limit \d+)?(?:{_ACCESS})?"
    rf"|(?:table|schema|database) {_NAME})"
    r"(?:,? please)?[ .?!;]*", re.IGNORECASE)

# DB.SCHEMA.TABLE or DB.SCHEMA in capitals, anywhere in the prompt. Two-part names need five
# characters after the dot, which leaves out README.MD, LOGO.PNG and ASP.NET.
OBJECT_NAME = re.compile(
    r"(?<![\w.$])[A-Z_][A-Z0-9_$]+\.(?:[A-Z_][A-Z0-9_$]*\.[A-Z_][A-Z0-9_$]*|[A-Z_][A-Z0-9_$]{4,})(?!\.?[\w$])")

# Neither counts next to a local tool: "Fix HTTP.STATUS.OK in the React frontend". Whole words
# only, so names such as DIGITAL_SALES and GITHUB_EVENTS are fine.
LOCAL_TOOL = re.compile(rf"\b(?:{'|'.join(CLAUDE_CODE_INDICATORS)}|postgresql)\b", re.IGNORECASE)

# A follow-up about a local file, path or document is local work too: "also show me the tables in this PDF".
# Avoid matching bare "file"/"files" (so "file formats" and "files in the stage" still resume),
# Snowflake object names (RAW.PUBLIC, sales.orders), stage paths (@stage/file.csv), URIs (s3://...),
# or slash dates/phrases (2026/01/01, region/country/city).
_LOCAL_DOC_WORDS = re.compile(r"\b(?:documents?|notebook|pdf|markdown|readme)\b", re.IGNORECASE)
_FILE_EXT = (
    r"py|ipynb|js|jsx|ts|tsx|mjs|cjs|go|rs|java|kt|rb|php|c|h|cc|cpp|hpp|cs|swift|scala|lua|pl|"
    r"sh|bash|zsh|ps1|bat|cmd|sql|md|rst|txt|pdf|docx?|xlsx?|pptx?|csv|tsv|json|jsonc|ya?ml|"
    r"toml|xml|ini|cfg|conf|env|lock|html?|css|scss|less|svg|png|jpe?g|gif|webp|"
    r"pem|key|p12|pfx|crt"
)
_LOCAL_PATH_PREFIX = re.compile(
    r"^(?:(?:\.\.?|~)[\\/]|[A-Za-z]:[\\/]|\\\\|/(?:[^/\s]+/)+|/[\w.-]{2,}$)",
    re.IGNORECASE,
)
_LOCAL_FILE_TOKEN = re.compile(
    rf"^(?:[^/\s\\]+[\\/])*[^/\s\\]+\.(?:{_FILE_EXT})$",
    re.IGNORECASE,
)
_LOCAL_DIR_TOKEN = re.compile(r"^(?:(?:[\w.-]+/)+|(?:[\w.-]+\\)+[\w.-]*)$")
_LINE_REF_RE = re.compile(r":\d+(?::\d+)?$")
# .bashrc, .config/nvim or project/.git, but not a bare file type such as .csv, .parquet or .csv.gz.
_DOTFILE = re.compile(
    rf"(?:^|[\\/])\.(?!(?:{_FILE_EXT}|parquet|avro|orc|gz|bz2|zst|zip|net)(?:$|[\\/.]))[A-Za-z_]",
    re.IGNORECASE,
)
# $HOME/notes, ${HOME}, $env:APPDATA, %USERPROFILE%\notes or ~me/notes. A bare name must be a well-known
# folder, so the SQL variable $region still resumes. For a bare %NAME%, see _WINDOWS_VAR.
_HOME_VARS = r"(?:HOME|PWD|USERPROFILE|HOMEPATH|APPDATA|LOCALAPPDATA)"
_ENV_PATH = re.compile(
    r"^(?:\$\{?(?-i:[A-Z_][A-Z0-9_]*)\}?[\\/]|\$\{?env:\w+"
    rf"|\$\{{?{_HOME_VARS}\}}?(?:$|[\\/])|(?:%[\w()]+%)+[\\/]|~[a-z_][\w.-]*[\\/])",
    re.IGNORECASE,
)
# A bare Windows variable: %VAR% in capitals, or a well-known one such as %temp% in any case. %smith% is a
# LIKE pattern, and so is any %NAME% in single quotes or right after LIKE, such as '%HOME%' (see _has_local_file).
_WINDOWS_VAR = re.compile(rf"%(?:[A-Z_][A-Z0-9_]*|(?i:te?mp|{_HOME_VARS}))%")
_LIKE_WORD = re.compile(r"i?like", re.IGNORECASE)
_LOCAL_NAME = re.compile(
    r"(?:^|[\\/])(?:(?:Docker|Container|Make|Jenkins|Vagrant|Gem|Pip|Proc|Rake|Just|Brew|Task|Caddy|Pod)file"
    r"|CMakeLists|kubeconfig|known_hosts|authorized_keys)(?:\.[\w-]+)?$",
    re.IGNORECASE,
)
# Folders that mean source code. Names such as app, test, docs and internal also occur in phrases like
# "test/control" and "internal/external stages", so those paths count only if they exist (_REL_PATH).
_CODE_DIR = re.compile(r"(?:^|/)(?:src|lib|pkg|cmd|bin|scripts|tests|tmp|node_modules)/(?!(?:dst|dest|destination)$)",
                       re.IGNORECASE)
_REL_PATH = re.compile(r"^[A-Za-z_][\w.-]*(?:/[\w.-]+)+$")
_QUOTES = "`\"'\u201c\u201d\u2018\u2019"


def _has_local_file(prompt: str) -> bool:
    non_remote = []
    # "~ 5%" means about; any other "~" on its own is the home folder.
    if re.search(rf"(?<!\S)[{_QUOTES}(]*~[{_QUOTES}).,;:?!]*(?!\S)(?!\s+[$\d])", prompt):
        return True
    words = prompt.split()
    for previous, raw in zip(["", *words], words):
        token = unicodedata.normalize(
            "NFC", raw.rstrip(".,;:?!()[]{}<>" + _QUOTES).lstrip("()[]{}<>,;:?!" + _QUOTES))
        token = re.sub(r"['\u2019]s$", "", token)
        if not token:
            continue
        if token.lower().startswith("file:"):
            return True
        if token.startswith("@") or "://" in token:
            continue
        candidate = _LINE_REF_RE.sub("", token)
        if (_LOCAL_PATH_PREFIX.match(candidate)
                or _LOCAL_FILE_TOKEN.fullmatch(candidate)
                or _LOCAL_DIR_TOKEN.fullmatch(candidate)
                or _DOTFILE.search(candidate)
                or _ENV_PATH.match(candidate)
                or (_WINDOWS_VAR.fullmatch(candidate) and not _LIKE_WORD.fullmatch(previous)
                    and not raw.lstrip("([,").startswith(("'", "\u2018")))
                or _LOCAL_NAME.search(candidate)
                or _CODE_DIR.search(candidate)
                or (_REL_PATH.fullmatch(candidate) and os.path.exists(candidate))):
            return True
        non_remote.append(token)
    return bool(_LOCAL_DOC_WORDS.search(" ".join(non_remote)))


def load_cortex_capabilities():
    """Load cached Cortex capabilities using CacheManager."""
    config_manager = ConfigManager()
    try:
        # Get cache directory from config
        cache_dir_str = config_manager.get("security.cache_dir")
        cache_dir = Path(cache_dir_str).expanduser()

        # Use CacheManager to read cache with integrity validation
        cache_manager = CacheManager(cache_dir)
        capabilities = cache_manager.read("cortex-capabilities")

        if capabilities is None:
            print("Warning: Cortex capabilities not cached. Run discover_cortex.py first.", file=sys.stderr)
            return {}

        return capabilities

    except Exception as e:
        print(f"Warning: Failed to load Cortex capabilities from cache: {e}", file=sys.stderr)
        print("Run discover_cortex.py to cache capabilities.", file=sys.stderr)
        return {}


def analyze_with_llm_logic(prompt, capabilities):
    """
    Analyze prompt using LLM-inspired logic.
    This is a deterministic approximation of what an LLM would consider.
    """
    prompt_lower = prompt.lower()

    # The prompt hook accepts any whitespace inside a phrase such as "data quality". Without
    # single-word trigger matches to carry a wrapped prompt, the Snowflake checks below must
    # accept it too. Checks that count against Snowflake still read the prompt as typed.
    one_line = " ".join(prompt_lower.split())
    names_snowflake = any(name in one_line for name in (
        "snowflake", "cortex", "snowpark", "snowsql", "semantic view", "iceberg table"))
    if not names_snowflake and not LOCAL_TOOL.search(prompt):
        names_snowflake = bool(OBJECT_NAME.search(prompt)
                               or OBJECT_COMMAND.fullmatch(" ".join(prompt.split())))
    if capabilities and not names_snowflake:
        prompt_lower = one_line

    # Score based on strong indicators
    snowflake_score = 0
    claude_score = 0

    for indicator in SNOWFLAKE_INDICATORS_STRONG:
        if indicator in prompt_lower:
            snowflake_score += 3 if indicator in ["snowflake", "cortex"] else 1

    # Only count contextual indicators if at least one strong indicator matched
    if snowflake_score > 0:
        for indicator in SNOWFLAKE_INDICATORS_CONTEXTUAL:
            if indicator in prompt_lower:
                snowflake_score += 1

    # Check for non-Snowflake indicators
    for indicator in CLAUDE_CODE_INDICATORS:
        if indicator in prompt.lower():
            claude_score += 2

    # Check against Cortex skill triggers. If the prompt names Snowflake or one of its
    # features, or reads like a Snowflake object command, one trigger word is enough. Otherwise
    # it must contain a whole phrase of two or more words: triggers are full of words like "a",
    # "in" and "task".
    for skill_name, skill_info in capabilities.items():
        for trigger in skill_info.get("triggers", []):
            trigger_lower = trigger.lower()
            words = trigger_lower.split()
            if names_snowflake:
                matched = trigger_lower in prompt_lower or any(word in prompt_lower for word in words)
            else:
                phrase = re.escape(" ".join(words))
                matched = len(words) > 1 and re.search(rf"(?<!\w){phrase}(?!\w)", prompt_lower)
            if matched:
                snowflake_score += 2
                break

    # SQL query detection
    sql_keywords = ["select", "insert", "update", "delete", "create table", "alter", "drop"]
    if any(kw in prompt_lower for kw in sql_keywords):
        # Could be any database, but check for Snowflake context
        if any(ind in prompt_lower for ind in ["snowflake", "warehouse", "cortex"]):
            snowflake_score += 3
        elif any(kw in prompt.lower() for kw in sql_keywords):
            # Generic SQL, likely not Snowflake
            claude_score += 1

    # Data-related terms (ambiguous, need context)
    data_terms = ["data quality", "schema", "table", "database", "query"]
    data_term_count = sum(1 for term in data_terms if term in prompt_lower)
    if data_term_count >= 2:
        # Multiple data terms suggest database work
        # Check if Snowflake context exists
        if snowflake_score > 0:
            snowflake_score += 2

    # Calculate confidence
    total_score = snowflake_score + claude_score
    if total_score == 0:
        # No strong indicators, default to Claude Code for safety
        return "claude", 0.5

    confidence = max(snowflake_score, claude_score) / total_score

    if snowflake_score > claude_score:
        return "cortex", confidence
    else:
        return "claude", confidence


def decide_route(prompt, capabilities, host=None, resuming=False):
    """Route a prompt. Hosts that support workloads send migrations to Cortex Code.

    Without such a host the scorer decides exactly as before. A migration names its
    source system (Postgres, MySQL, ...), which the scorer counts against Snowflake.

    The scorer sees one prompt, so "also show me the biggest tables" looks local to it. With
    resuming, the caller says the prompt continues the last Cortex session: it goes back there
    unless it names local work.
    """
    if host is not None and host.supports_workloads:
        if workloads.classify(prompt) is not workloads.GENERAL:
            return "cortex", 1.0
    route, confidence = analyze_with_llm_logic(prompt, capabilities)
    if resuming and route == "claude" and prompt.strip() and not _has_local_file(prompt) and not any(
            local.search(prompt) for local in (LOCAL_TOOL, *prompt_filter.COMPILED_LOCAL)):
        return "cortex", 1.0
    return route, confidence


def check_credential_allowlist(
    prompt: str,
    config_path: Optional[Path] = None,
    org_policy_path: Optional[Path] = None
) -> Dict[str, Any]:
    """
    Check if prompt contains credential file paths from the allowlist, or a default SSH key name.

    This function runs before routing analysis to block prompts that reference
    credential files, regardless of whether they would be routed to Cortex or Claude.

    Args:
        prompt: User prompt to check
        config_path: Path to user config file (optional)
        org_policy_path: Path to organization policy file (optional)

    Returns:
        Dict with blocking decision:
        - blocked: True if credential detected, False otherwise
        - route: "blocked" if blocked, None otherwise
        - confidence: 1.0 if blocked (100% confident in blocking)
        - reason: Human-readable reason for blocking
        - pattern_matched: The allowlist pattern that matched
    """
    # Initialize ConfigManager with optional config paths
    config_manager = ConfigManager(
        config_path=config_path,
        org_policy_path=org_policy_path
    )

    # Load credential allowlist
    credential_allowlist = config_manager.get("security.credential_file_allowlist")

    # Check each pattern against the prompt (case-insensitive)
    prompt_lower = prompt.lower()

    for pattern in credential_allowlist:
        # Strip wildcards from pattern: ~/ **/ * → base pattern
        pattern_check = pattern.replace('~/', '').replace('**/', '').replace('*', '')

        # Strip trailing slashes
        pattern_check = pattern_check.rstrip('/')

        # Skip empty patterns (patterns that are only wildcards)
        if not pattern_check:
            continue

        # Check if pattern is in prompt (case-insensitive)
        if pattern_check in prompt_lower:
            return {
                "blocked": True,
                "route": "blocked",
                "confidence": 1.0,
                "reason": f"Prompt contains credential file path from allowlist",
                "pattern_matched": pattern
            }

    # Allowlist entries match as plain substrings, which would also block columns such as valid_dsa.
    ssh_key = SSH_KEY_NAME.search(prompt_lower)
    if ssh_key:
        return {
            "blocked": True,
            "route": "blocked",
            "confidence": 1.0,
            "reason": "Prompt names an SSH private key",
            "pattern_matched": ssh_key.group()
        }

    # No credentials detected
    return {
        "blocked": False
    }


def main():
    """Main routing function."""
    parser = argparse.ArgumentParser(description="Route request to Cortex or Claude Code")
    parser.add_argument("--prompt", required=True, help="User prompt to analyze")
    parser.add_argument("--config", help="Path to user config file")
    parser.add_argument("--org-policy", help="Path to organization policy file")
    parser.add_argument("--host", choices=sorted(hosts.HOSTS),
                        help="Calling agent; enables its workload routing (e.g. migrations)")
    parser.add_argument("--resume-last", action="store_true",
                        help="The prompt continues the last Cortex session (ignored if none is active)")
    args = parser.parse_args()

    # Step 1: Check credential allowlist BEFORE routing
    config_path = Path(args.config) if args.config else None
    org_policy_path = Path(args.org_policy) if args.org_policy else None

    credential_check = check_credential_allowlist(
        args.prompt,
        config_path,
        org_policy_path
    )

    # If blocked by credential check, return immediately
    if credential_check.get("blocked"):
        print(json.dumps(credential_check, indent=2))
        print(f"\n⛔ BLOCKED: Credential file detected", file=sys.stderr)
        print(f"   Pattern: {credential_check['pattern_matched']}", file=sys.stderr)
        print(f"   Reason: {credential_check['reason']}", file=sys.stderr)
        sys.exit(0)

    # Step 2: Load Cortex capabilities
    capabilities = load_cortex_capabilities()

    # Step 3: Analyze prompt for routing
    route, confidence = decide_route(
        args.prompt, capabilities, hosts.by_name(args.host) if args.host else None,
        resuming=args.resume_last and load_active_session() is not None)

    # Step 4: Output decision
    result = {
        "route": route,
        "confidence": confidence,
        "reasoning": f"Routed to {route} with {confidence:.2%} confidence"
    }

    print(json.dumps(result, indent=2))

    print(f"\n→ Route to: {route.upper()}", file=sys.stderr)
    print(f"   Confidence: {confidence:.2%}", file=sys.stderr)

    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except ConfigValidationError as error:
        print(json.dumps({"route": "blocked", "error": str(error)}))
        print(str(error), file=sys.stderr)
        sys.exit(1)
