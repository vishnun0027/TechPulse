"""Run a scheduled job and report its exit status to Healthchecks.io.

    python cron_ping.py <check-slug> <command> [args...]

Only the exit status is sent, never output. Without HC_PING_KEY the job just runs.
A failed ping never affects the job. The same file is used in PraxisIQ, SignalZero
and TechPulse.
"""

import os
import subprocess
import sys
import time
import urllib.request


def ping(slug: str, status: int = 0, attempts: int = 3) -> None:
    """Report an exit status (0 = success) for a check."""
    key = os.getenv("HC_PING_KEY")
    if not key:
        return
    base = os.getenv("HC_PING_URL", "https://hc-ping.com")
    for attempt in range(1, attempts + 1):
        try:
            urllib.request.urlopen(f"{base}/{key}/{slug}/{status}", timeout=10).close()
            return
        except Exception as exc:
            # Only the error type: the URL contains the ping key
            error = type(exc).__name__
            print(f"Healthchecks ping failed for {slug}: {error}", file=sys.stderr, flush=True)
            if attempt < attempts:
                time.sleep(5)


def main() -> int:
    slug, command = sys.argv[1], sys.argv[2:]
    try:
        code = subprocess.run(command, check=False).returncode
    except OSError as exc:
        print(f"Could not start {command[0]}: {exc}", file=sys.stderr, flush=True)
        code = 127
    if code < 0:  # killed by a signal
        code = 1
    ping(slug, code)
    return code


if __name__ == "__main__":
    sys.exit(main())
