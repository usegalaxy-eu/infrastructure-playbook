#!/usr/bin/env python3
"""Emit Postfix queue message counts in InfluxDB line protocol."""

import json
import subprocess
import sys

QUEUES = ("active", "deferred", "hold", "incoming", "maildrop")


def parse_postqueue_json(stdout: str) -> dict[str, int]:
    """Count queued messages per Postfix queue from `postqueue -j` output."""
    counts = {q: 0 for q in QUEUES}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        entry = json.loads(line)
        queue = entry.get("queue_name")
        if queue:
            counts[queue] = counts.get(queue, 0) + 1
    return counts


def main() -> int:
    proc = subprocess.run(
        ["/usr/sbin/postqueue", "-j"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(proc.stderr.strip(), file=sys.stderr)
        return proc.returncode

    counts = parse_postqueue_json(proc.stdout)
    for queue, count in counts.items():
        print(f"postfix_queue,queue={queue} count={count}i")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
