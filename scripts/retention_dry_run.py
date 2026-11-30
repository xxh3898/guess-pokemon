#!/usr/bin/env python3
"""Read a verified backup inventory and print a local Tier 3 retention dry-run."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat

KST = timezone(timedelta(hours=9))
FLOORS = {"daily": 14, "weekly": 8, "monthly": 6}
RECENT = 4
MAX_AGE = timedelta(hours=6)
PROJECTS = ("cubing-hub", "guess-pokemon")


class Hold(Exception):
    pass


def regular_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Hold("UNSAFE_FILE")
    return os.fdopen(fd, encoding="utf-8")


@contextmanager
def operation_lock(path):
    with regular_file(path) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Hold("OPERATION_LOCK_BUSY") from None
        yield


def read_json(path):
    with regular_file(path) as source:
        result = json.load(source)
    if not isinstance(result, dict):
        raise Hold("INVALID_DOCUMENT")
    return result


def utc_timestamp(value):
    if not isinstance(value, str):
        raise Hold("INVALID_TIMESTAMP")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() != timedelta(0):
        raise Hold("INVALID_TIMESTAMP")
    return result


def inventory(root, project, now):
    if root.resolve(strict=True) != root or not root.is_dir():
        raise Hold("UNSAFE_BACKUP_ROOT")
    document = read_json(root / "retention-plan.json")
    if (document.get("schemaVersion"), document.get("project"), document.get("mode")) != (
        1, project, "dry-run"
    ):
        raise Hold("WRONG_VERIFIED_INVENTORY")
    observed = utc_timestamp(document["generatedAt"])
    if not timedelta(0) <= now - observed <= MAX_AGE:
        raise Hold("STALE_VERIFIED_INVENTORY")

    names = []
    for key in ("keep", "pruneCandidates"):
        group = document.get(key)
        if not isinstance(group, list) or not all(isinstance(name, str) for name in group):
            raise Hold("INVALID_INVENTORY_LIST")
        names.extend(group)
    if len(names) != len(set(names)):
        raise Hold("DUPLICATE_BACKUP_SET")

    snapshots = []
    pattern = re.compile(re.escape(project) + r"-production-[0-9]{8}T[0-9]{6}Z")
    for name in names:
        if not pattern.fullmatch(name):
            raise Hold("UNSAFE_BACKUP_SET")
        directory = root / name
        if directory.is_symlink() or not directory.is_dir():
            raise Hold("UNSAFE_BACKUP_SET")
        with regular_file(directory / "SUCCESS") as marker:
            if not marker.read(1):
                raise Hold("INVALID_SUCCESS_MARKER")
        manifest = read_json(directory / "manifest.json")
        if tuple(manifest.get(key) for key in ("schemaVersion", "project", "environment", "status")) != (
            1, project, "production", "success"
        ):
            raise Hold("WRONG_BACKUP_MANIFEST")
        point = utc_timestamp(manifest["startedAt"])
        finished = utc_timestamp(manifest["completedAt"])
        if not point <= finished <= observed:
            raise Hold("INVALID_BACKUP_INTERVAL")
        snapshots.append((point, name))
    return sorted(snapshots, reverse=True)


def retention(snapshots, now):
    buckets = {kind: {} for kind in FLOORS}
    for point, name in snapshots:
        local = point.astimezone(KST)
        keys = {
            "daily": local.date(),
            "weekly": local.isocalendar()[:2],
            "monthly": (local.year, local.month),
        }
        for kind, key in keys.items():
            buckets[kind].setdefault(key, name)
    counts = {kind: len(items) for kind, items in buckets.items()}
    keep = {name for _, name in snapshots[:RECENT]}
    for kind, items in buckets.items():
        keep.update(list(items.values())[:FLOORS[kind]])

    reasons = []
    if len(snapshots) < 3:
        reasons.append("VERIFIED_FLOOR_UNMET")
    if not snapshots or now - snapshots[0][0] > MAX_AGE:
        reasons.append("RECOVERY_POINT_STALE")
    reasons.extend(
        kind.upper() + "_FLOOR_UNMET" for kind, limit in FLOORS.items() if counts[kind] < limit
    )
    names = {name for _, name in snapshots}
    return {
        "status": "HOLD" if reasons else "READY",
        "reasons": reasons,
        "verifiedCount": len(snapshots),
        "availableBuckets": counts,
        "latestRecoveryPoint": snapshots[0][0].isoformat() if snapshots else None,
        "keep": sorted(names if reasons else keep),
        "pruneCandidates": [] if reasons else sorted(names - keep),
    }


def blocked(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, choices=PROJECTS)
    parser.add_argument("--backup-root", required=True, type=Path)
    parser.add_argument("--operation-lock", required=True, type=Path)
    parser.add_argument("--block-if-exists", action="append", type=Path, default=[])
    parser.add_argument("--source-revision")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    report = {
        "project": args.project,
        "mode": "dry-run",
        "tier": 3,
        "observedAt": now.isoformat(),
        "sourceRevision": args.source_revision,
        "deletedCount": 0,
    }
    try:
        with operation_lock(args.operation_lock):
            if any(blocked(path) for path in args.block_if_exists):
                raise Hold("PROTECTED_OPERATION")
            report.update(retention(inventory(args.backup_root, args.project, now), now))
    except Hold as error:
        report.update(status="HOLD", reasons=[str(error)], pruneCandidates=[])
    except (OSError, ValueError, KeyError):
        report.update(status="HOLD", reasons=["BACKUP_EVIDENCE_UNAVAILABLE"], pruneCandidates=[])
    if args.summary:
        keep = report.pop("keep", None)
        report["keptCount"] = len(keep) if keep is not None else None
        report["candidateCount"] = len(report.pop("pruneCandidates"))
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "READY" else 1


if __name__ == "__main__":
    raise SystemExit(main())
