#!/usr/bin/env python3
"""
Discovers Cortex Code capabilities by listing skills and parsing their metadata.
Sessions that start within 24 hours reuse the cached result, unless the CLI, the
working directory or a watched skill folder changed. It stays readable for 48
hours, so each of those sessions can route with it for at least 24 hours.
"""

import argparse
import hashlib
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
MAX_HASHED_BYTES = 1024 * 1024
MAX_FOLDER_ENTRIES = 2000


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
            timeout=30  # `skill list` runs longer than `--version`, which can take ~13s cold.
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
        except subprocess.TimeoutExpired:
            pass  # A cold start can take ~13s; cortex is on PATH, so treat it as installed.
        except OSError:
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


def _fingerprint(path):
    """Return a file's size and a hash of its first 1 MiB, or None if it can't be read.

    Times are left out because the CLI may write the same content again.
    """
    if not os.path.isfile(path):  # Opening a named pipe could block forever.
        return None
    try:
        with open(path, "rb") as f:
            return [os.fstat(f.fileno()).st_size, hashlib.sha256(f.read(MAX_HASHED_BYTES)).hexdigest()]
    except OSError:
        return None


def _skills_in(directory, nested=False):
    """Map each subfolder to the fingerprint of its SKILL.md. None if the directory can't be listed.

    With nested, a subfolder that has no SKILL.md is listed too, and no deeper. Links
    out of the directory are then not followed, so a scan can't wander off. Elsewhere
    they are, because linking a skill into a skill folder is a normal way to install it.
    Checks MAX_FOLDER_ENTRIES entries at most, in name order, and marks a longer list.
    """
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        return None
    root = os.path.join(os.path.normcase(os.path.realpath(directory)), "")
    skills = {}
    for index, entry in enumerate(entries):  # Nested entries are appended below.
        if index == MAX_FOLDER_ENTRIES:
            skills[""] = "more entries"
            break
        folder = os.path.join(directory, entry)
        skill = os.path.join(folder, "SKILL.md")
        if nested and not os.path.normcase(os.path.realpath(skill)).startswith(root):
            skills[entry] = None
            continue
        if not os.path.isdir(folder):
            continue
        skills[entry] = _fingerprint(skill)
        is_group = skills[entry] is None and os.sep not in entry
        if nested and is_group and len(entries) <= MAX_FOLDER_ENTRIES:
            try:
                entries += [os.path.join(entry, name) for name in sorted(os.listdir(folder))]
            except OSError:
                continue
    return skills


def _external_skills():
    """Describe the folders where the CLI looks for skills that it doesn't bundle.

    All paths are under https://docs.snowflake.com/en/user-guide/cortex-code/
    extensibility: skills, ~/.claude/skills, and .cortex and .claude in a project
    cortex-code-desktop/skills: stage_cache, remote_cache and skills.json
    cortex-code-plugins: plugins
    changelog (1.0.77): .agents and .snowflake/cortex in a project
    settings: SNOWFLAKE_HOME

    The docs don't show how the two caches are laid out. They are read one level
    deeper, to find skills inside the folder of a stage or repository.
    """
    snowflake_home = os.environ.get("SNOWFLAKE_HOME") or Path.home() / ".snowflake"
    cortex_home = Path(snowflake_home).expanduser() / "cortex"
    project = Path(os.getcwd())
    folders = [
        cortex_home,
        cortex_home / "skills",
        cortex_home / "plugins",
        Path.home() / ".claude" / "skills",
        *(project / name / "skills" for name in (".cortex", ".claude", ".agents", ".snowflake/cortex")),
    ]
    caches = [cortex_home / "stage_cache", cortex_home / "remote_cache"]
    return {
        "registered": _fingerprint(cortex_home / "skills.json"),
        "folders": {folder: _skills_in(folder) for folder in dict.fromkeys(map(_normalized, folders))},
        "caches": {folder: _skills_in(folder, nested=True) for folder in map(_normalized, caches)},
    }


def discovery_context():
    """Describe what discovery depends on, without launching the CLI.

    Includes the working directory because the CLI may list skills per project, and
    bundled skills because the CLI may update them between releases (changelog 1.1.8).
    Returns None if the CLI is not on PATH.
    """
    cortex_path = shutil.which("cortex")
    if not cortex_path:
        return None
    stat = os.stat(cortex_path)
    share = get_cortex_share_dir()
    versions = [d for d in share.iterdir() if d.is_dir()] if share.exists() else []
    return {
        "cli": [_normalized(cortex_path), stat.st_size, stat.st_mtime_ns],
        "skills": [_normalized(share), {d.name: _skills_in(d / "bundled_skills") for d in versions}],
        "project": _normalized(os.getcwd()),
        "external": _external_skills(),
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

    # Reuse a recent result from the same CLI, project and skill folders. Any cache problem is a miss.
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
            if context:
                # The CLI may have updated these itself. Bundled skills keep the earlier
                # reading, so a change since they were parsed is still a miss.
                context["external"] = _external_skills()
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
