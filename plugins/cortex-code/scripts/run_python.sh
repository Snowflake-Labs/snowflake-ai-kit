#!/usr/bin/env bash
# Probe interpreters without consuming hook stdin, then run the command exactly once.
# Order: python3 (standard), python (if Python 3), py -3 (Windows launcher), each in PATH order.
# Prefer the first Python 3 that has PyYAML, so an activated venv without it doesn't shadow
# one that has it (config files need PyYAML). With none, use the first Python 3 as before.
probe='import sys
if sys.version_info[0] != 3: sys.exit(1)
try:
    import yaml
except ImportError:
    sys.exit(2)'

candidates=()
for name in python3 python; do
    # Collect first: a loop reading this list would hand its stdin, not the hook's, to exec.
    while IFS= read -r path; do
        [ -n "$path" ] && candidates+=("$path")
    done < <(type -a -p "$name" 2>/dev/null)
done

fallback=()
for candidate in "${candidates[@]}"; do
    "$candidate" -c "$probe" </dev/null >/dev/null 2>&1
    status=$?
    if [ "$status" -eq 0 ]; then
        exec "$candidate" -u "$@"
    elif [ "$status" -eq 2 ] && [ ${#fallback[@]} -eq 0 ]; then
        fallback=("$candidate")
    fi
done
if command -v py >/dev/null 2>&1; then
    py -3 -c "$probe" </dev/null >/dev/null 2>&1
    status=$?
    if [ "$status" -eq 0 ]; then
        exec py -3 -u "$@"
    elif [ "$status" -eq 2 ] && [ ${#fallback[@]} -eq 0 ]; then
        fallback=(py -3)
    fi
fi
if [ ${#fallback[@]} -gt 0 ]; then
    exec "${fallback[@]}" -u "$@"
fi

printf '%s\n' 'Cortex Code plugin requires Python 3 on PATH (python3 preferred, python accepted, py -3 on Windows).' >&2
exit 127
