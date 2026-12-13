#!/usr/bin/env python3
# Copyright (c) 2022 Nitro Agility S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""Deletes what a Permguard Admin workspace keeps of an experiment, and nothing else.

Deleted: the traces the OTLP receiver kept (Open Decision Lineage, Open Compliance Lineage, their deletions
and the catalogs read), and the decision and event logs downloaded from each control plane, with the offsets
they were read to. Admin reads those logs again from the start, as it does the first time.

Kept: the workspace's configuration, its control planes and their keys, the ledgers' clones, the lab it
deployed, the layout, the benchmarks.

It takes the lock Admin takes when it opens the workspace, so it refuses while Admin has it open, and Admin
cannot open it while the reset runs.

    python3 scripts/reset-workspace.py playground/workspace
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

CONFIG = "permguard-admin.toml"
LOCK = ".permguard-admin/open.lock"
LOG_TABLES = ("decision_logs", "event_logs")
LOG_FOLDERS = ("decision-logs", "event-logs")
# What a log row holds of how far it was read: every one has a default, the start.
PROGRESS = re.compile(r"^\s*(next|synced_at|records|restarted_at|unavailable)\s*=")
HEADER = re.compile(r"^\s*\[\[?\s*([A-Za-z0-9_.-]+)\s*\]\]?\s*$")


def reset_rows(text: str) -> tuple[str, int]:
    """The configuration with the progress of every log row removed; how many rows were reset."""
    lines, table, reset = [], None, 0
    for line in text.splitlines(keepends=True):
        header = HEADER.match(line)
        if header:
            table = header.group(1)
            reset += table in LOG_TABLES
        elif table in LOG_TABLES and PROGRESS.match(line):
            continue
        lines.append(line)
    return "".join(lines), reset


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    root = Path(argv[1]).resolve()
    config_path = root / CONFIG
    if not config_path.is_file():
        print(f"{root} holds no Permguard Admin workspace: nothing to reset.")
        return 0

    lock_path = root / LOCK
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Permguard Admin has this workspace open: quit it, then reset.", file=sys.stderr)
            return 1

        text = config_path.read_text(encoding="utf-8")
        before = tomllib.loads(text)
        reset_text, rows = reset_rows(text)
        after = tomllib.loads(reset_text)
        for table in LOG_TABLES:
            kept = [(r["control_plane"], r["zone"], r["name"]) for r in after.get(table, [])]
            if kept != [(r["control_plane"], r["zone"], r["name"]) for r in before.get(table, [])]:
                print(f"The rows of {table} would change, not only their progress: nothing done.", file=sys.stderr)
                return 1
        temporary = config_path.with_suffix(".toml.reset")
        temporary.write_text(reset_text, encoding="utf-8")
        os.replace(temporary, config_path)

        planes = {plane["id"] for plane in after.get("control_planes", [])}
        folders = 0
        for plane in sorted(planes):
            for name in LOG_FOLDERS:
                folder = root / plane / name
                if folder.is_dir():
                    shutil.rmtree(folder)
                    folders += 1

        traces = root / "traces"
        removed = 0
        if traces.is_dir():
            for entry in traces.iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    removed += sum(1 for item in entry.rglob("*") if item.is_file())
                    shutil.rmtree(entry)
                else:
                    removed += 1
                    entry.unlink()

    print(
        f"Admin workspace reset in {root}: {rows} log rows read again from the start, {folders} log folders "
        f"and {removed} trace files deleted. The configuration, the control planes and the lab stay."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
