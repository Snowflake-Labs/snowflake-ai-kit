#!/usr/bin/env python3
"""
Discovers Cortex Code capabilities by listing skills and parsing their metadata.
Sessions that start within 24 hours reuse the cached result. It stays readable
for 48 hours, so each of those sessions can route with it for at least 24 hours.
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
import re

from backend import BackendConfigError, resolve_backend, remote_routing_instruction

# Add parent directory to path for security imports
sys.path.insert(0, str(Path(__file__).parent.parent))
from security.cache_manager import CacheManager
from security.config_manager import ConfigManager, ConfigValidationError

REUSE_SECONDS = 24 * 60 * 60


def _cortex_cmd(args):
    """Build a subprocess-safe command list for the cortex CLI.

    On Windows, cortex is installed as cortex.cmd (a batch script).
    Python's subprocess cannot execute .cmd files directly without
    shell=True. Instead we prepend 'cmd.exe /c' and use the fully
    resolved path to avoid PATH lookup issues in subprocess environments.
    """
    cortex_bin = shutil.which("cortex") or "cortex"
    if platform.system() == "Windows":
        return ["cmd.exe", "/c", cortex_bin] + args
    return [cortex_bin] + args


def run_command(cmd):
    """Run command and return output."""
    try:
        result = subprocess.run(
            cmd if isinstance(cmd, list) else cmd.split(),
            shell=False,
            capture_output=True,
            text=True,
            timeout=10
        )
        return result.stdout, result.stderr, result.returncode
    except subprocess.TimeoutExpired:
        return "", "Command timed out", 1


def discover_cortex_skills():
    """Discover all available Cortex Code skills."""
    if resolve_backend().mode == "remote":
        return {}
    cortex_path = shutil.which("cortex")
    cortex_missing = False

    if not cortex_path:
        cortex_missing = True
    else:
        # Verify cortex is functional (not a stub)
        try:
            check = subprocess.run(
                _cortex_cmd(["--version"]),
                capture_output=True, text=True, timeout=5
            )
            if check.returncode != 0:
                cortex_missing = True
        except (subprocess.TimeoutExpired, OSError):
            cortex_missing = True

    if cortex_missing:
        print("Cortex Code CLI not found — skipping discovery.", file=sys.stderr)
        return {}

    print("Discovering Cortex Code capabilities...", file=sys.stderr)

    # Run cortex skill list
    stdout, stderr, code = run_command(_cortex_cmd(["skill", "list"]))

    if code != 0:
        print(f"Error running cortex skill list: {stderr}", file=sys.stderr)
        return {}

    # Parse skill list output
    skills = {}

    # Handles two formats:
    # Old format: "skill-name /path/to/skill"
    # New format (v1.0.5.6+):
    #   [BUNDLED]
    #    - skill-name: /path/to/skill
    for line in stdout.strip().split('\n'):
        if not line.strip():
            continue

        # Skip section headers like [BUNDLED], [PROJECT], [GLOBAL]
        if re.match(r'^\[.*\]$', line.strip()):
            continue

        # New format: "  - skill-name: /path/to/skill"
        new_format_match = re.match(r'^\s*-\s+(\S+?):\s+', line)
        if new_format_match:
            skill_name = new_format_match.group(1).strip()
        else:
            # Old format: "skill-name /path/to/skill"
            parts = line.split()
            if not parts:
                continue
            skill_name = parts[0].strip(':').strip()

        # Read the skill's SKILL.md to get description and triggers
        skill_info = read_skill_metadata(skill_name)
        if skill_info:
            skills[skill_name] = skill_info

    return skills


def get_cortex_share_dir() -> Path:
    """Return the Cortex Code data directory for the current platform."""
    if platform.system() == "Windows":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return local_app_data / "cortex"
    else:
        return Path.home() / ".local" / "share" / "cortex"


def _normalized(path):
    """Return one spelling per location: absolute, links resolved, Windows case folded."""
    return os.path.normcase(Path(path).resolve())


def discovery_context():
    """Describe what discovery depends on, without launching the CLI.

    Includes the working directory because the CLI may list skills per project.
    Returns None if the CLI is not on PATH.
    """
    cortex_path = shutil.which("cortex")
    if not cortex_path:
        return None
    stat = os.stat(cortex_path)
    share = get_cortex_share_dir()
    versions = sorted(d.name for d in share.iterdir() if d.is_dir()) if share.exists() else []
    return {
        "cli": [_normalized(cortex_path), stat.st_size, stat.st_mtime_ns],
        "skills": [_normalized(share), versions],
        "project": _normalized(os.getcwd()),
    }


def read_skill_metadata(skill_name):
    """Read SKILL.md frontmatter for a specific skill."""
    cortex_share = get_cortex_share_dir()

    # Find the most recent version directory
    if not cortex_share.exists():
        return None

    version_dirs = sorted([d for d in cortex_share.iterdir() if d.is_dir()], reverse=True)

    for version_dir in version_dirs:
        bundled_skills = version_dir / "bundled_skills"
        if not bundled_skills.exists():
            continue

        # Look for skill directory
        skill_path = bundled_skills / skill_name / "SKILL.md"
        if skill_path.exists():
            return parse_skill_md(skill_path)

    return None


def parse_skill_md(skill_path):
    """Parse SKILL.md file and extract frontmatter."""
    try:
        with open(skill_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # Extract YAML frontmatter
        frontmatter_match = re.match(r'^---\n(.*?)\n---', content, re.DOTALL)
        if not frontmatter_match:
            return None

        frontmatter = frontmatter_match.group(1)

        # Simple YAML parsing for name and description
        name_match = re.search(r'name:\s*(.+)', frontmatter)
        desc_match = re.search(r'description:\s*["\']?(.+?)["\']?$', frontmatter, re.MULTILINE | re.DOTALL)

        if name_match and desc_match:
            name = name_match.group(1).strip().strip('"\'')
            description = desc_match.group(1).strip().strip('"\'')

            # Extract "Use when" trigger patterns from body
            triggers = extract_triggers(content)

            return {
                "name": name,
                "description": description,
                "triggers": triggers
            }
    except Exception as e:
        print(f"Error parsing {skill_path}: {e}", file=sys.stderr)
        return None


def extract_triggers(content):
    """Extract trigger phrases from skill content."""
    triggers = []

    # Look for "Use when", "Trigger", "When to use" sections
    trigger_patterns = [
        r'(?:Use when|When to use|Trigger).*?:\s*(.+?)(?=\n\n|\#\#)',
        r'- Use (?:when|for|if):\s*(.+?)$'
    ]

    for pattern in trigger_patterns:
        matches = re.finditer(pattern, content, re.MULTILINE | re.DOTALL)
        for match in matches:
            trigger_text = match.group(1).strip()
            # Clean up and split by common separators
            phrases = re.split(r'[,;]|\n-', trigger_text)
            triggers.extend([p.strip() for p in phrases if p.strip()])

    return triggers[:10]  # Limit to 10 most relevant triggers


def main():
    """Main discovery function."""
    # Parse command line arguments
    parser = argparse.ArgumentParser(description="Discover Cortex Code capabilities")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        help="Cache directory for storing capabilities (default: from config or ~/.cache/cortex-skill)"
    )
    args = parser.parse_args()

    try:
        backend = resolve_backend()
    except BackendConfigError as error:
        context_msg = f"STOP. {error}"
    else:
        context_msg = remote_routing_instruction(backend) if backend.mode == "remote" else None
    if context_msg:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context_msg,
            }
        }))
        return 0

    # Validate policy even when the cache directory was supplied explicitly.
    config_manager = ConfigManager()
    # Determine cache directory
    if args.cache_dir:
        cache_dir = args.cache_dir
    else:
        # Get default from config
        cache_dir_str = config_manager.get("security.cache_dir")
        cache_dir = Path(cache_dir_str).expanduser()

    # Reuse a recent result from the same CLI and project. Any cache problem is a miss.
    capabilities = context = None
    try:
        context = discovery_context()
        if context:
            capabilities = CacheManager(cache_dir).read(
                "cortex-capabilities", context,
                min_remaining=REUSE_SECONDS, max_remaining=2 * REUSE_SECONDS)
    except Exception as e:
        print(f"Warning: Failed to read cached capabilities: {e}", file=sys.stderr)

    cached = isinstance(capabilities, dict) and bool(capabilities)
    if not cached:
        capabilities = discover_cortex_skills()

    # If empty (cortex missing or no skills found), the systemMessage was already
    # printed to stdout by discover_cortex_skills(). Exit early to avoid printing
    # a second JSON object that would break the hook protocol.
    if not capabilities:
        return 0

    # Cache using CacheManager with SHA256 fingerprint validation.
    # A hit is not rewritten, so it cannot extend the TTL.
    if not cached:
        try:
            cache_manager = CacheManager(cache_dir)
            cache_manager.write("cortex-capabilities", capabilities, ttl=2 * REUSE_SECONDS, context=context)
            print(f"Discovered {len(capabilities)} Cortex skills", file=sys.stderr)
            print(f"Cached to: {cache_dir / 'cortex-capabilities.json'}", file=sys.stderr)
        except Exception as e:
            # If cache fails, log warning but continue
            print(f"Warning: Failed to cache capabilities: {e}", file=sys.stderr)
            print(f"Discovered {len(capabilities)} Cortex skills", file=sys.stderr)

    # Output as hook-compatible JSON (SessionStart expects hookSpecificOutput format)
    skill_summary = ", ".join(sorted(capabilities.keys())[:20])
    context_msg = (
        f"Cortex Code CLI is available with {len(capabilities)} skills: {skill_summary}. "
        "Use the cortex-router to handle Snowflake-related requests."
    )
    output = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context_msg,
        }
    }
    print(json.dumps(output))

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ConfigValidationError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
