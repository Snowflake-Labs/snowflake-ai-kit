"""Runs the Cortex CLI with a time limit that also holds on Windows."""

import os
import platform
import subprocess

TASKKILL_SECONDS = 3
DRAIN_SECONDS = 2


def run_cli(cmd, *, timeout, input=None, **kwargs):
    """subprocess.run(capture_output=True), except for a timeout on Windows.

    There the CLI is a child of cmd.exe. subprocess.run would stop only cmd.exe, then
    wait without a limit for the output pipes that the CLI still holds (issue #68).
    """
    if platform.system() != "Windows":
        return subprocess.run(cmd, input=input, capture_output=True, timeout=timeout, **kwargs)

    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    # Not a `with` block: leaving one closes the pipes, which waits for whoever holds them.
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    try:
        stdout, stderr = process.communicate(input, timeout=timeout)
    except BaseException as exc:  # Like subprocess.run, also stop the CLI on Ctrl+C.
        stop_tree(process)
        try:
            process.kill()  # In case stop_tree failed.
            out, err = process.communicate(timeout=DRAIN_SECONDS)
            if isinstance(exc, subprocess.TimeoutExpired):
                exc.stdout, exc.stderr = out, err
        except (OSError, ValueError, subprocess.TimeoutExpired):
            try:
                process.wait(timeout=DRAIN_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                pass  # Something still holds the pipes. Leave them to it.
        raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def stop_tree(process):
    """On Windows, stop a process and its children. Elsewhere, do nothing.

    Call it before stopping the process itself: taskkill finds the children through it.
    Never raises, so callers must still stop the process in case this failed.
    """
    if platform.system() != "Windows":
        return
    # A full path, because Windows looks in the working directory before System32.
    taskkill = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "taskkill.exe")
    try:
        subprocess.run([taskkill, "/T", "/F", "/PID", str(process.pid)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=TASKKILL_SECONDS)
        process.wait(timeout=DRAIN_SECONDS)
    except (OSError, subprocess.SubprocessError):
        pass
