#!/usr/bin/env python3
"""Project Board store CRUD + static dashboard renderer.

Standard-library only. The repo-local store is:
  docs/backlog/items.jsonl
  docs/backlog/inbox.jsonl
  docs/backlog/roadmap.json
  docs/backlog/.provenance.json
  docs/backlog/.refine-guidance.md
  docs/dashboard.html
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator


KIND_VALUES = {"bug", "feat", "infra", "docs", "chore", "spike"}
MATURITY_VALUES = {"fuzzy", "refined"}
STATUS_VALUES = {"unscheduled", "scheduled", "in_progress", "done"}
DISPOSITION_VALUES = {"active", "deferred", "trimmed", "wontfix"}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def today() -> str:
    return dt.date.today().isoformat()


def skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def default_template() -> Path:
    return skill_root() / "templates" / "board.dashboard.html"


def store_dir(root: Path) -> Path:
    return root / "docs" / "backlog"


def paths(root: Path) -> dict[str, Path]:
    d = store_dir(root)
    return {
        "dir": d,
        "items": d / "items.jsonl",
        "inbox": d / "inbox.jsonl",
        "roadmap": d / "roadmap.json",
        "provenance": d / ".provenance.json",
        "guidance": d / ".refine-guidance.md",
        "dashboard": root / "docs" / "dashboard.html",
        "lock": d / ".board.lock",
    }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    # Split on "\n" ONLY — never str.splitlines(), which also breaks on U+2028/U+2029,
    # \r, \v, \f, U+0085 etc. json.dumps(ensure_ascii=False) emits those literally inside
    # string values (a real \n inside a value is escaped to \\n), so splitlines() would tear
    # a single valid record into broken halves and permanently corrupt the store.
    for lineno, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise SystemExit(f"{path}:{lineno}: each JSONL row must be an object")
        rows.append(row)
    return rows


def jsonl_text(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)


def write_jsonl_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    write_text_atomic(path, jsonl_text(rows))


def read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: root must be a JSON object")
    return data


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _replace(src: Any, dst: Any) -> None:
    # Windows refuses the swap while a virus scanner or indexer briefly holds the file.
    for wait in (0.05, 0.1, 0.2, 0.4, 0.8):
        try:
            return os.replace(src, dst)
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:  # hashes must match on Windows
            f.write(text)
        _replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


STALE_LOCK_SECONDS = 3600  # a lock older than this is treated as left by a crashed run


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists (e.g. owned by another user) or a platform without signals
    return True


def _lock_is_stale(lock: Path) -> bool:
    """A lock is stale if its recorded pid is no longer running, or the file is
    older than STALE_LOCK_SECONDS — both signatures of a crashed mutation that
    would otherwise block every future write until the lock is removed by hand."""
    try:
        text = lock.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    m = re.search(r"pid=(\d+)", text)
    if m and not _pid_alive(int(m.group(1))):
        return True
    try:
        age = dt.datetime.now(dt.timezone.utc).timestamp() - lock.stat().st_mtime
    except FileNotFoundError:
        return True
    return age > STALE_LOCK_SECONDS


@contextlib.contextmanager
def board_lock(root: Path) -> Iterator[None]:
    p = paths(root)
    p["dir"].mkdir(parents=True, exist_ok=True)
    lock = p["lock"]
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        # Break a lock left behind by a crashed run (dead pid / stale mtime); a live
        # lock still wins. The second O_EXCL closes the unlink->create race safely.
        if not _lock_is_stale(lock):
            raise SystemExit(f"board store is locked: {lock}") from exc
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc2:
            raise SystemExit(f"board store is locked: {lock}") from exc2
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:  # hashes must match on Windows
            f.write(f"pid={os.getpid()} utc={utc_now()}\n")
        yield
    finally:
        with contextlib.suppress(FileNotFoundError):
            lock.unlink()


def file_hash(path: Path) -> str:
    if not path.exists():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def initial_roadmap() -> dict[str, Any]:
    return {
        "_meta": {
            "rev": 1,
            "created_at": utc_now(),
            "updated_at": utc_now(),
            "next_decision_id": 1,
        },
        "milestones": [],
    }


def initial_provenance() -> dict[str, Any]:
    return {
        "artifact_name": "project-board-store",
        "source_reference": "docs/backlog/project-board-system.md",
        "owner": "shared-user-facing",
        "review_policy": "groom + version-assign during /project-meta roadmap (DASH-08)",
        "last_reviewed": today(),
    }


def init_store(root: Path) -> None:
    p = paths(root)
    p["dir"].mkdir(parents=True, exist_ok=True)
    if not p["items"].exists():
        write_jsonl_atomic(p["items"], [])
    if not p["inbox"].exists():
        write_jsonl_atomic(p["inbox"], [])
    if not p["roadmap"].exists():
        roadmap = initial_roadmap()
        roadmap["_meta"]["items_sha256"] = file_hash(p["items"])
        write_json_atomic(p["roadmap"], roadmap)
    if not p["provenance"].exists():
        write_json_atomic(p["provenance"], initial_provenance())
    if not p["guidance"].exists():
        write_text_atomic(
            p["guidance"],
            "# Project Board Refinement Guidance\n\n"
            "Distilled guidance from DASH-08 co-review sessions. Keep this small and actionable.\n",
        )


def normalize_labels(values: list[str] | None) -> list[str]:
    labels: list[str] = []
    for value in values or []:
        for part in value.split(","):
            label = part.strip()
            if label and label not in labels:
                labels.append(label)
    return labels


def next_id(rows: list[dict[str, Any]], prefix: str | None = None) -> str:
    """Allocate the next sequential id. The prefix defaults to the dominant prefix
    already in the store (so a store seeded as DASH-* keeps producing DASH-*),
    falling back to 'PB' for an empty store."""
    pat = re.compile(r"^([A-Za-z]+)-(\d+)$")
    counts: dict[str, int] = {}
    maxima: dict[str, int] = {}
    for row in rows:
        m = pat.match(str(row.get("id", "")))
        if m:
            pfx, num = m.group(1), int(m.group(2))
            counts[pfx] = counts.get(pfx, 0) + 1
            maxima[pfx] = max(maxima.get(pfx, 0), num)
    if prefix is None:
        prefix = max(counts, key=lambda k: (counts[k], maxima[k])) if counts else "PB"
    return f"{prefix}-{maxima.get(prefix, 0) + 1:03d}"


def find_item(rows: list[dict[str, Any]], item_id: str) -> dict[str, Any]:
    for row in rows:
        if row.get("id") == item_id:
            return row
    raise SystemExit(f"no item with id {item_id!r}")


def validate_item(row: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    required = (
        "id",
        "kind",
        "title",
        "body",
        "acceptance_shape",
        "rough_size",
        "labels",
        "links",
        "linear_id",
        "maturity",
        "status",
        "disposition",
        "version",
        "source",
        "created_at",
        "updated_at",
    )
    for key in required:
        if key not in row:
            errors.append(f"{row.get('id', '<missing id>')}: missing {key}")
    if not (isinstance(row.get("id"), str) and row.get("id").strip()):
        errors.append(f"{row.get('id')!r}: id must be a non-empty string")
    if row.get("kind") not in KIND_VALUES:
        errors.append(f"{row.get('id')}: bad kind {row.get('kind')!r}")
    if row.get("maturity") not in MATURITY_VALUES:
        errors.append(f"{row.get('id')}: bad maturity {row.get('maturity')!r}")
    if row.get("status") not in STATUS_VALUES:
        errors.append(f"{row.get('id')}: bad status {row.get('status')!r}")
    if row.get("disposition") not in DISPOSITION_VALUES:
        errors.append(f"{row.get('id')}: bad disposition {row.get('disposition')!r}")
    if not (row.get("version") is None or isinstance(row.get("version"), str)):
        errors.append(f"{row.get('id')}: version must be null or string")
    if not isinstance(row.get("labels", []), list):
        errors.append(f"{row.get('id')}: labels must be a list")
    if not isinstance(row.get("links", []), list):
        errors.append(f"{row.get('id')}: links must be a list")
    return errors


def _validate_decisions(milestone: dict[str, Any], all_ids: set[str]) -> list[str]:
    """Validate a milestone's decisions list. Returns error strings."""
    errors: list[str] = []
    version = milestone.get("version", "<unknown>")
    decisions = milestone.get("decisions", [])
    if not isinstance(decisions, list):
        errors.append(f"milestone {version}: decisions must be a list")
        return errors
    required_keys = {"id", "question", "options", "recommendation", "blocks", "resolution", "created_at"}
    seen_dec_ids: set[str] = set()
    for dec in decisions:
        if not isinstance(dec, dict):
            errors.append(f"milestone {version}: decision entry must be an object")
            continue
        dec_id = str(dec.get("id", "<missing>"))
        if dec_id in seen_dec_ids:
            errors.append(f"milestone {version}: duplicate decision id {dec_id}")
        seen_dec_ids.add(dec_id)
        for key in required_keys:
            if key not in dec:
                errors.append(f"milestone {version} {dec_id}: missing key {key!r}")
        if not isinstance(dec.get("options"), list):
            errors.append(f"milestone {version} {dec_id}: options must be a list")
        if not isinstance(dec.get("blocks"), list):
            errors.append(f"milestone {version} {dec_id}: blocks must be a list")
        else:
            for bid in dec.get("blocks", []):
                if bid not in all_ids:
                    errors.append(
                        f"milestone {version} {dec_id}: blocks references unknown item id {bid!r}"
                    )
    return errors


def _id_sort_key(item_id: str) -> tuple[str, int, str]:
    """Sort key for item ids: numeric suffix first (so DASH-001 < DASH-010), then lexical."""
    m = re.match(r"^([A-Za-z]+)-(\d+)$", str(item_id))
    if m:
        return (m.group(1), int(m.group(2)), "")
    return ("", 0, str(item_id))


def _sync_milestone_membership(rows: list[dict[str, Any]], roadmap: dict[str, Any]) -> None:
    """Recompute each milestone's items list from item.version fields.

    For each milestone m, set m["items"] to the sorted list of item ids whose
    version == m.version.  Items whose version has no matching milestone object
    (bare release-tag versions like "1.13.0") are untouched — they appear in no
    milestone.items, which is correct.

    This is called inside mutate_items after validation and before the atomic write,
    so every verb that can change item.version (add/move/edit) keeps membership correct.
    Recomputing from scratch is simpler and less error-prone than incremental add/remove.
    """
    milestone_versions: set[str] = {
        str(m.get("version", "")) for m in roadmap.get("milestones", [])
    }
    # Build a mapping: version -> sorted list of ids
    version_to_ids: dict[str, list[str]] = {v: [] for v in milestone_versions if v}
    for row in rows:
        v = row.get("version")
        if v and v in version_to_ids:
            version_to_ids[v].append(str(row.get("id", "")))
    # Sort each list by id sort key for stable, readable order
    for v in version_to_ids:
        version_to_ids[v].sort(key=_id_sort_key)
    # Write back into milestone objects
    for milestone in roadmap.get("milestones", []):
        v = str(milestone.get("version", ""))
        if v in version_to_ids:
            milestone["items"] = version_to_ids[v]


def _scheduling_gate_violation(rows: list[dict[str, Any]], roadmap: dict[str, Any]) -> list[str]:
    """Return human-readable violation strings for items in a final state of 'scheduled'
    that are blocked by an unresolved decision on their target milestone.

    A violation occurs when:
      - item.status == 'scheduled'
      - item.version == vX
      - milestone vX exists with status != 'done'
      - milestone vX has >= 1 unresolved decision whose blocks is [] (whole-milestone)
        OR contains this item's id
    Done milestones are exempt (retro decisions are records, not gates).
    """
    violations: list[str] = []
    milestone_map: dict[str, dict[str, Any]] = {
        m.get("version", ""): m for m in roadmap.get("milestones", [])
    }
    for row in rows:
        if row.get("status") != "scheduled":
            continue
        version = row.get("version")
        if not version:
            continue
        milestone = milestone_map.get(version)
        if milestone is None:
            continue
        if milestone.get("status") == "done":
            continue
        item_id = str(row.get("id", ""))
        for dec in milestone.get("decisions", []):
            if dec.get("resolution") is not None:
                continue  # resolved — not blocking
            blocks = dec.get("blocks", [])
            if isinstance(blocks, list) and (len(blocks) == 0 or item_id in blocks):
                dec_id = dec.get("id", "<unknown>")
                violations.append(
                    f"item {item_id} is scheduled into milestone {version} which has unresolved "
                    f"decision {dec_id} (blocks={'whole milestone' if not blocks else item_id})"
                )
    return violations


def validate_store(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    p = paths(root)
    rows = read_jsonl(p["items"])
    roadmap = read_json(p["roadmap"], initial_roadmap())
    errors: list[str] = []
    ids: set[str] = set()
    for row in rows:
        item_id = str(row.get("id", ""))
        if item_id in ids:
            errors.append(f"duplicate id: {item_id}")
        ids.add(item_id)
        errors.extend(validate_item(row))
    # Check for duplicate milestone versions
    milestone_versions: list[str] = []
    seen_versions: set[str] = set()
    for milestone in roadmap.get("milestones", []):
        v = str(milestone.get("version", ""))
        if v in seen_versions:
            errors.append(f"duplicate milestone version: {v}")
        seen_versions.add(v)
        milestone_versions.append(v)
        for item_id in milestone.get("items", []):
            if item_id not in ids:
                errors.append(f"roadmap references missing item: {item_id}")
        # Validate decisions (treat absent decisions key as [])
        errors.extend(_validate_decisions(milestone, ids))
    # Milestone membership invariant: for each milestone m,
    # set(m.items) must equal {id : item.version == m.version}.
    # Items with a version matching no milestone (bare release tags like "1.13.0") are exempt.
    version_to_ids: dict[str, set[str]] = {
        str(m.get("version", "")): set() for m in roadmap.get("milestones", [])
    }
    for row in rows:
        v = row.get("version")
        if v and v in version_to_ids:
            version_to_ids[v].add(str(row.get("id", "")))
    for milestone in roadmap.get("milestones", []):
        v = str(milestone.get("version", ""))
        expected_ids = version_to_ids.get(v, set())
        actual_ids = set(milestone.get("items", []))
        if expected_ids != actual_ids:
            missing = sorted(expected_ids - actual_ids, key=_id_sort_key)
            extra = sorted(actual_ids - expected_ids, key=_id_sort_key)
            parts = []
            if missing:
                parts.append(f"missing from items list: {missing}")
            if extra:
                parts.append(f"extra in items list (no matching version): {extra}")
            errors.append(f"milestone {v} membership mismatch — " + "; ".join(parts))
    meta = roadmap.get("_meta", {})
    expected_hash = meta.get("items_sha256")
    actual_hash = file_hash(p["items"])
    if not expected_hash:
        errors.append("roadmap _meta.items_sha256 is missing")
    elif expected_hash != actual_hash:
        errors.append(f"roadmap _meta.items_sha256 is stale: {expected_hash} != {actual_hash}")
    # Scheduling gate backstop — catches hand-edits that bypass tx
    errors.extend(_scheduling_gate_violation(rows, roadmap))
    return rows, roadmap, errors


def mutate_roadmap(root: Path, mutate_fn: Any, *, template: Path) -> None:
    """Atomic roadmap-only write path (for milestone/decision CRUD).

    Unlike write_items_and_roadmap_atomic this path does NOT write items — items
    are read only, but their hash is re-stamped so the sha256 stays honest.
    """
    init_store(root)
    with board_lock(root):
        p = paths(root)
        rows = read_jsonl(p["items"])
        roadmap = read_json(p["roadmap"], initial_roadmap())
        # Lazily initialize next_decision_id on old stores
        meta = roadmap.setdefault("_meta", {})
        if "next_decision_id" not in meta:
            meta["next_decision_id"] = 1
        mutate_fn(roadmap)
        # Validate after mutation
        ids: set[str] = {str(r.get("id", "")) for r in rows}
        errors: list[str] = []
        seen_versions: set[str] = set()
        for milestone in roadmap.get("milestones", []):
            v = str(milestone.get("version", ""))
            if v in seen_versions:
                errors.append(f"duplicate milestone version: {v}")
            seen_versions.add(v)
            errors.extend(_validate_decisions(milestone, ids))
        # Scheduling gate
        errors.extend(_scheduling_gate_violation(rows, roadmap))
        if errors:
            raise SystemExit("store validation failed:\n  - " + "\n  - ".join(errors))
        # Bump meta and re-stamp items hash (items unchanged, keep stamp honest)
        meta["rev"] = int(meta.get("rev", 0)) + 1
        meta["updated_at"] = utc_now()
        meta["items_sha256"] = file_hash(p["items"])
        write_json_atomic(p["roadmap"], roadmap)
    render_dashboard(root, template)


def write_items_and_roadmap_atomic(root: Path, rows: list[dict[str, Any]], roadmap: dict[str, Any], before_hash: str) -> None:
    p = paths(root)
    meta = roadmap.setdefault("_meta", {})
    expected_hash = meta.get("items_sha256")
    if expected_hash and expected_hash != before_hash:
        raise SystemExit(f"stale board snapshot: roadmap items_sha256 {expected_hash} != current {before_hash}")
    items_text = jsonl_text(rows)
    meta["rev"] = int(meta.get("rev", 0)) + 1
    meta["updated_at"] = utc_now()
    meta["items_sha256"] = text_hash(items_text)
    write_text_atomic(p["items"], items_text)
    write_json_atomic(p["roadmap"], roadmap)


def mutate_items(root: Path, mutate: Any, *, template: Path) -> None:
    init_store(root)
    with board_lock(root):
        p = paths(root)
        before = file_hash(p["items"])
        rows = read_jsonl(p["items"])
        roadmap = read_json(p["roadmap"], initial_roadmap())
        mutate(rows)
        errors = []
        ids: set[str] = set()
        for row in rows:
            if row.get("id") in ids:
                errors.append(f"duplicate id: {row.get('id')}")
            ids.add(str(row.get("id")))
            errors.extend(validate_item(row))
        # Scheduling gate — catches any add/move/edit that would place an item into
        # a milestone blocked by an unresolved decision
        gate_violations = _scheduling_gate_violation(rows, roadmap)
        if gate_violations:
            raise SystemExit("scheduling gate:\n  - " + "\n  - ".join(gate_violations))
        if errors:
            raise SystemExit("store validation failed:\n  - " + "\n  - ".join(errors))
        # Resync milestone membership from item.version fields so every milestone's
        # items list stays consistent with the items store (DASH-milestone-sync fix).
        # Items with a version that matches no milestone (bare release tags) are left alone.
        _sync_milestone_membership(rows, roadmap)
        write_items_and_roadmap_atomic(root, rows, roadmap, before)
    render_dashboard(root, template)


def cmd_milestone_add(args: argparse.Namespace) -> int:
    def mutate_fn(roadmap: dict[str, Any]) -> None:
        milestones = roadmap.setdefault("milestones", [])
        if any(m.get("version") == args.version for m in milestones):
            raise SystemExit(f"milestone {args.version!r} already exists")
        milestones.append(
            {
                "version": args.version,
                "title": args.title,
                "detail": args.detail or "",
                "status": args.status,
                "items": [],
                "decisions": [],
            }
        )

    mutate_roadmap(args.root, mutate_fn, template=args.template)
    print(f"added milestone {args.version}: {args.title}")
    return 0


def cmd_milestone_edit(args: argparse.Namespace) -> int:
    def mutate_fn(roadmap: dict[str, Any]) -> None:
        milestone = next(
            (m for m in roadmap.get("milestones", []) if m.get("version") == args.version),
            None,
        )
        if milestone is None:
            raise SystemExit(f"milestone {args.version!r} not found")
        if args.title is not None:
            milestone["title"] = args.title
        if args.detail is not None:
            milestone["detail"] = args.detail
        if args.status is not None:
            milestone["status"] = args.status

    mutate_roadmap(args.root, mutate_fn, template=args.template)
    print(f"edited milestone {args.version}")
    return 0


def _next_decision_id(roadmap: dict[str, Any]) -> str:
    meta = roadmap.setdefault("_meta", {})
    n = int(meta.get("next_decision_id", 1))
    meta["next_decision_id"] = n + 1
    return f"DEC-{n:03d}"


def cmd_decision_add(args: argparse.Namespace) -> int:
    dec_id_holder: list[str] = []

    def mutate_fn(roadmap: dict[str, Any]) -> None:
        milestone = next(
            (m for m in roadmap.get("milestones", []) if m.get("version") == args.version),
            None,
        )
        if milestone is None:
            raise SystemExit(f"milestone {args.version!r} not found")
        options = [opt.strip() for opt in args.options.split("|")]
        blocks = [b.strip() for b in args.blocks.split(",")] if args.blocks else []
        dec_id = _next_decision_id(roadmap)
        dec_id_holder.append(dec_id)
        milestone.setdefault("decisions", []).append(
            {
                "id": dec_id,
                "question": args.question,
                "options": options,
                "recommendation": args.recommendation,
                "blocks": blocks,
                "resolution": None,
                "created_at": utc_now(),
            }
        )

    mutate_roadmap(args.root, mutate_fn, template=args.template)
    dec_id = dec_id_holder[0] if dec_id_holder else "DEC-???"
    print(f"added decision {dec_id} to milestone {args.version}")
    return 0


def cmd_decision_resolve(args: argparse.Namespace) -> int:
    def mutate_fn(roadmap: dict[str, Any]) -> None:
        milestone = next(
            (m for m in roadmap.get("milestones", []) if m.get("version") == args.version),
            None,
        )
        if milestone is None:
            raise SystemExit(f"milestone {args.version!r} not found")
        dec = next(
            (d for d in milestone.get("decisions", []) if d.get("id") == args.dec_id),
            None,
        )
        if dec is None:
            raise SystemExit(f"decision {args.dec_id!r} not found in milestone {args.version!r}")
        if dec.get("resolution") is not None:
            raise SystemExit(f"decision {args.dec_id!r} is already resolved")
        dec["resolution"] = {
            "option": args.option,
            "resolver": args.resolver,
            "resolved_at": utc_now(),
        }

    mutate_roadmap(args.root, mutate_fn, template=args.template)
    print(f"resolved {args.dec_id} in milestone {args.version}")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    init_store(args.root)
    render_dashboard(args.root, args.template)
    print(f"initialized {store_dir(args.root)}")
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    def mutate(rows: list[dict[str, Any]]) -> None:
        now = utc_now()
        item_id = args.id or next_id(rows)
        if any(row.get("id") == item_id for row in rows):
            raise SystemExit(f"duplicate id: {item_id}")
        rows.append(
            {
                "id": item_id,
                "kind": args.kind,
                "title": args.title,
                "body": args.body or "",
                "acceptance_shape": args.acceptance_shape or "",
                "rough_size": args.rough_size or "",
                "labels": normalize_labels(args.label),
                "links": normalize_labels(args.link),
                "linear_id": args.linear_id,
                "maturity": args.maturity,
                "status": args.status,
                "disposition": args.disposition,
                "version": args.version,
                "source": args.source or "manual",
                "created_at": now,
                "updated_at": now,
            }
        )

    mutate_items(args.root, mutate, template=args.template)
    print(f"added {args.id or '<auto>'}: {args.title}")
    return 0


def cmd_refine(args: argparse.Namespace) -> int:
    def mutate(rows: list[dict[str, Any]]) -> None:
        row = find_item(rows, args.id)
        row["maturity"] = "refined"
        if args.acceptance_shape is not None:
            row["acceptance_shape"] = args.acceptance_shape
        if args.rough_size is not None:
            row["rough_size"] = args.rough_size
        if args.body is not None:
            row["body"] = args.body
        row["updated_at"] = utc_now()

    mutate_items(args.root, mutate, template=args.template)
    print(f"refined {args.id}")
    return 0


def cmd_move(args: argparse.Namespace) -> int:
    def mutate(rows: list[dict[str, Any]]) -> None:
        row = find_item(rows, args.id)
        row["status"] = args.status
        if args.version is not None:
            row["version"] = args.version
        row["updated_at"] = utc_now()

    mutate_items(args.root, mutate, template=args.template)
    print(f"moved {args.id} -> {args.status}")
    return 0


def cmd_disposition(args: argparse.Namespace) -> int:
    def mutate(rows: list[dict[str, Any]]) -> None:
        row = find_item(rows, args.id)
        row["disposition"] = args.disposition
        row["updated_at"] = utc_now()

    mutate_items(args.root, mutate, template=args.template)
    print(f"{args.id} disposition -> {args.disposition}")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    def mutate(rows: list[dict[str, Any]]) -> None:
        row = find_item(rows, args.id)
        for key in ("title", "body", "acceptance_shape", "rough_size", "kind", "maturity", "status", "disposition", "version", "linear_id"):
            val = getattr(args, key)
            if val is not None:
                row[key] = val
        if args.label is not None:
            row["labels"] = normalize_labels(args.label)
        if args.link is not None:
            row["links"] = normalize_labels(args.link)
        row["updated_at"] = utc_now()

    mutate_items(args.root, mutate, template=args.template)
    print(f"edited {args.id}")
    return 0


def row_matches(row: dict[str, Any], args: argparse.Namespace) -> bool:
    for key in ("kind", "maturity", "status", "disposition", "version"):
        val = getattr(args, key)
        if val is not None and row.get(key) != val:
            return False
    return True


def cmd_list(args: argparse.Namespace) -> int:
    rows = [row for row in read_jsonl(paths(args.root)["items"]) if row_matches(row, args)]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if not rows:
        print("no items")
        return 0
    widths = {"id": 8, "kind": 6, "maturity": 8, "status": 11, "version": 8}
    for row in rows:
        print(
            f"{str(row.get('id','')):<{widths['id']}} "
            f"{str(row.get('kind','')):<{widths['kind']}} "
            f"{str(row.get('maturity','')):<{widths['maturity']}} "
            f"{str(row.get('status','')):<{widths['status']}} "
            f"{str(row.get('version','') or '-'):<{widths['version']}} "
            f"{row.get('title','')}"
        )
    return 0


def linear_state_hint(status: str) -> str:
    return {
        "unscheduled": "Backlog",
        "scheduled": "Todo",
        "in_progress": "In Progress",
        "done": "Done",
    }.get(status, "Backlog")


def linear_body(row: dict[str, Any], root: Path) -> str:
    links = row.get("links") if isinstance(row.get("links"), list) else []
    source = str(row.get("source") or "docs/backlog/items.jsonl")
    backlink = links[0] if links else source
    parts = [
        f"Project Board item: {row.get('id', '')}",
        "",
        str(row.get("body") or "").strip(),
        "",
        "Acceptance:",
        str(row.get("acceptance_shape") or "").strip() or "(not specified)",
        "",
        f"Repo backlink: {backlink}",
        f"Canonical store: {paths(root)['items'].relative_to(root).as_posix()}",
        f"Status: {row.get('status', '')}",
        f"Version: {row.get('version') or '-'}",
    ]
    labels = row.get("labels") if isinstance(row.get("labels"), list) else []
    if labels:
        parts.append("Labels: " + ", ".join(str(label) for label in labels))
    return "\n".join(parts).strip() + "\n"


def mirror_linear_rows(root: Path, rows: list[dict[str, Any]], *, include_done: bool) -> list[dict[str, Any]]:
    candidates = []
    for row in rows:
        if row.get("disposition") != "active":
            continue
        if not include_done and row.get("status") == "done":
            continue
        candidates.append(
            {
                "id": row.get("id"),
                "linear_id": row.get("linear_id"),
                "action": "update" if row.get("linear_id") else "create",
                "title": f"[{row.get('id')}] {row.get('title', '')}",
                "state_hint": linear_state_hint(str(row.get("status") or "unscheduled")),
                "repo_backlink": (row.get("links") or [row.get("source") or "docs/backlog/items.jsonl"])[0],
                "source": row.get("source") or "docs/backlog/items.jsonl",
                "body": linear_body(row, root),
                "dry_run": True,
            }
        )
    return candidates


def cmd_mirror_linear(args: argparse.Namespace) -> int:
    """Dry-run/export Project Board rows for an interactive, push-only Linear mirror.

    This command deliberately performs no network calls and no writes. It is the repo-canonical
    plan leg for the issue-tracker Track Loop; an operator/agent with Linear access performs the
    live push and records returned ids with `board.py edit <id> --linear-id <LINEAR-ID>`.
    """
    rows, _roadmap, errors = validate_store(args.root)
    if errors:
        raise SystemExit("store validation failed:\n  - " + "\n  - ".join(errors))
    planned = mirror_linear_rows(args.root, rows, include_done=args.include_done)
    if args.json:
        print(json.dumps({"dry_run": True, "items": planned}, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    print("Linear mirror dry-run/export only (push-only, interactive-only; no network writes).")
    print("Repo remains canonical; Linear bodies must link back and created ids are recorded as linear_id.")
    if not planned:
        print("no active items to mirror")
        return 0
    for item in planned:
        lid = item.get("linear_id") or "-"
        print(f"{item['action']:<6} {item['id']:<8} linear={lid:<12} state={item['state_hint']:<11} {item['title']}")
    return 0


_INLINE_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*([^*\s][^*]*?)\*(?!\*)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_WIKILINK = re.compile(r"\[\[([^\]]+)\]\]")


def _esc_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "page"


def _safe_url(url: str) -> str:
    """Neutralize a Markdown link target before it goes into an href="..." that the
    dashboard renders via innerHTML. The doc source is HTML-escaped before this runs
    (so < > & are already entities), but `"` is not — and an active-content scheme is
    still dangerous. Block javascript:/data:/vbscript: (-> '#') and escape the quote so
    it cannot break out of the attribute."""
    scheme = re.sub(r"[\x00-\x20]", "", url).lower()
    if scheme.startswith(("javascript:", "data:", "vbscript:")):
        return "#"
    return url.replace('"', "&quot;")


def _md_inline(text: str) -> str:
    """Inline Markdown on already-HTML-escaped text. Code spans are protected first so
    formatting inside them is left literal."""
    spans: list[str] = []

    def stash(m: "re.Match[str]") -> str:
        spans.append(f"<code>{m.group(1)}</code>")
        return f"\x00{len(spans) - 1}\x00"

    text = _INLINE_CODE.sub(stash, text)
    text = _WIKILINK.sub(lambda m: f'<a href="#doc-{_slug(m.group(1))}" data-wikilink="{_slug(m.group(1))}">{m.group(1)}</a>', text)
    text = _LINK.sub(lambda m: f'<a href="{_safe_url(m.group(2))}">{m.group(1)}</a>', text)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(r"<em>\1</em>", text)
    for i, span in enumerate(spans):
        text = text.replace(f"\x00{i}\x00", span)
    return text


def md_to_html(md: str) -> tuple[str, list[dict[str, Any]]]:
    """Minimal, dependency-free Markdown -> HTML (DASH-25). Supports ATX headings, fenced
    code, ordered/unordered lists, blockquotes, hr, paragraphs, and inline code/bold/italic/
    links/[[wikilinks]]. The whole source is HTML-escaped first, so the only tags in the
    output are the ones this renderer emits — doc content cannot inject markup."""
    lines = _esc_html(md).split("\n")
    out: list[str] = []
    headings: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    para: list[str] = []
    list_type: str | None = None
    in_code = False
    code_buf: list[str] = []

    def flush_para() -> None:
        if para:
            out.append("<p>" + _md_inline(" ".join(para)) + "</p>")
            para.clear()

    def close_list() -> None:
        nonlocal list_type
        if list_type:
            out.append(f"</{list_type}>")
            list_type = None

    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            if in_code:
                out.append("<pre><code>" + "\n".join(code_buf) + "</code></pre>")
                code_buf = []
                in_code = False
            else:
                flush_para()
                close_list()
                in_code = True
            continue
        if in_code:
            code_buf.append(raw)
            continue
        if not stripped:
            flush_para()
            close_list()
            continue
        m = re.match(r"(#{1,6})\s+(.*)$", stripped)
        if m:
            flush_para()
            close_list()
            level = len(m.group(1))
            text = m.group(2).strip()
            # The index text is consumed by the dashboard nav, which HTML-escapes it again
            # (esc()); store the un-escaped form so it is not double-escaped. Slug from it too.
            plain = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
            slug = base = _slug(plain)
            n = 2
            while slug in seen_slugs:  # keep ids/anchors unique so nav jumps to the right heading
                slug = f"{base}-{n}"
                n += 1
            seen_slugs.add(slug)
            headings.append({"level": level, "text": plain, "slug": slug})
            out.append(f'<h{level} id="h-{slug}">{_md_inline(text)}</h{level}>')
            continue
        if re.match(r"(-{3,}|\*{3,}|_{3,})$", stripped):
            flush_para()
            close_list()
            out.append("<hr>")
            continue
        m = re.match(r"[-*+]\s+(.*)$", stripped)
        if m:
            flush_para()
            if list_type != "ul":
                close_list()
                out.append("<ul>")
                list_type = "ul"
            out.append("<li>" + _md_inline(m.group(1)) + "</li>")
            continue
        m = re.match(r"\d+\.\s+(.*)$", stripped)
        if m:
            flush_para()
            if list_type != "ol":
                close_list()
                out.append("<ol>")
                list_type = "ol"
            out.append("<li>" + _md_inline(m.group(1)) + "</li>")
            continue
        if stripped.startswith("&gt;"):  # blockquote (">" was HTML-escaped)
            flush_para()
            close_list()
            out.append("<blockquote>" + _md_inline(stripped[4:].strip()) + "</blockquote>")
            continue
        para.append(stripped)

    if in_code:  # unterminated fence — emit what we have
        out.append("<pre><code>" + "\n".join(code_buf) + "</code></pre>")
    flush_para()
    close_list()
    return "\n".join(out), headings


def _doc_title(md: str, fallback: str) -> str:
    for line in md.split("\n"):
        m = re.match(r"#\s+(.*)$", line.strip())
        if m:
            return m.group(1).strip()
    return fallback


def collect_docs(root: Path) -> list[dict[str, Any]]:
    """README.md + top-level docs/*.md, rendered to HTML for the dashboard wiki (DASH-25).
    A derived view — the Markdown source stays canonical."""
    candidates: list[Path] = []
    readme = root / "README.md"
    if readme.is_file():
        candidates.append(readme)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        candidates += sorted(p for p in docs_dir.glob("*.md") if p.is_file())
    docs: list[dict[str, Any]] = []
    for path in candidates:
        text = path.read_text(encoding="utf-8", errors="replace")
        body, headings = md_to_html(text)
        stem = "readme" if path.name == "README.md" else path.stem
        docs.append(
            {
                "slug": _slug(stem),
                "title": _doc_title(text, path.stem),
                "path": path.relative_to(root).as_posix(),
                "html": body,
                "headings": headings,
            }
        )
    return docs


HARNESS_PROFILES = ("minimal", "standard", "strict")


def _read_settings_json(root: Path) -> dict[str, Any]:
    """Best-effort read of .claude/settings.json. A malformed/absent file is not fatal
    for a dashboard render — harness state is derived, not authoritative here — so swallow
    parse errors and return {}."""
    path = root / ".claude" / "settings.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _routed_in(root: Path, needle: str) -> list[str]:
    """Canonical memory files that reference `needle` (an artifact path) — the 'present AND
    wired' integrity rule recipes/settings.md and the validator use. Empty list = unrouted."""
    hits: list[str] = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        f = root / name
        if f.is_file():
            try:
                if needle in f.read_text(encoding="utf-8"):
                    hits.append(name)
            except OSError:
                continue
    return hits


_HOOK_SH = re.compile(r"\.claude/hooks/[\w.\-/]+\.sh")
_ANY_SH = re.compile(r"[\w.\-/]+\.sh")


def _resolve_hook_script(root: Path, command: str) -> tuple[str | None, bool | None]:
    """Best-effort: pull a hook script path out of a hook command string and report whether the
    file exists on disk. Returns (relpath, exists) — or (None, None) for an inline/non-script
    command. Lets the dashboard flag a wiring whose script is missing (a dangling hook)."""
    m = _HOOK_SH.search(command)
    cand = m.group(0) if m else None
    if cand is None:
        m2 = _ANY_SH.search(command)
        if not m2:
            return None, None
        cand = m2.group(0).lstrip("./")
    return cand, (root / cand).exists()


def _parse_hooks(root: Path, settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten .claude/settings.json `hooks` into one row per wired command —
    {event, matcher, command, script, present} — tolerant of partial/legacy shapes."""
    out: list[dict[str, Any]] = []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return out
    for event, blocks in hooks.items():
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            matcher = block.get("matcher")
            entries = block.get("hooks")
            if not isinstance(entries, list):
                continue
            for hk in entries:
                if not isinstance(hk, dict):
                    continue
                command = str(hk.get("command") or "")
                script, present = _resolve_hook_script(root, command) if command else (None, None)
                out.append({
                    "event": str(event),
                    "matcher": matcher if isinstance(matcher, str) else None,
                    "command": command,
                    "script": script,
                    "present": present,
                })
    return out


def _cap_state(present: bool, wired: bool) -> str:
    """on iff present AND wired; off iff neither; half-installed iff exactly one — a doc
    without routing (or a hook without its wiring) is a FAIL, never reported as 'on'."""
    if present and wired:
        return "on"
    if present or wired:
        return "half"
    return "off"


# Literal fallback for the capability-detection engine's NAME LIST — used whenever
# capabilities.json is missing, malformed, or fails schema validation. Board writes
# must never fail because of the registry (see _load_capability_names).
_FALLBACK_CAPS: tuple[str, ...] = (
    "hooks", "phase-lock", "multi-host", "issue-tracker", "code-graph", "land-queue",
)


def _load_capability_names() -> tuple[str, ...]:
    """Read the capability NAME LIST from the project-meta capabilities.json registry
    (resolved relative to this script's own location, not the target repo). On ANY
    failure — missing file, malformed JSON, wrong schema — fall back to the literal
    _FALLBACK_CAPS so board rendering never breaks because of the registry."""
    try:
        registry_path = Path(__file__).resolve().parent.parent / "capabilities.json"
        entries = json.loads(registry_path.read_text(encoding="utf-8"))
        names = tuple(entry["name"] for entry in entries)
        if not names or not all(isinstance(n, str) and n for n in names):
            raise ValueError("capabilities.json: empty or non-string name(s)")
        return names
    except Exception:
        return _FALLBACK_CAPS


def collect_harness(root: Path) -> dict[str, Any]:
    """Derive the harness settings matrix from where each fact already lives (recipes/settings.md):
    HARNESS_PROFILE from .claude/settings.json, and each optional capability's on/off/half-installed
    state from its real artifacts + routing. There is deliberately NO .harness/settings.json — that
    would drift against the real artifacts (AP-VAL-2). The dashboard renders this read-only; the
    canonical writer stays the `/project-meta settings` CLI."""
    settings = _read_settings_json(root)
    env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    profile_value = env.get("HARNESS_PROFILE") if isinstance(env, dict) else None
    profile = profile_value if profile_value in HARNESS_PROFILES else ("unset" if not profile_value else profile_value)

    def rel(p: Path) -> str:
        try:
            return p.relative_to(root).as_posix()
        except ValueError:
            return str(p)

    # hooks — scripts on disk + the wiring parsed from settings.json (present AND wired)
    hooks_dir = root / ".claude" / "hooks"
    hook_scripts = sorted(hooks_dir.glob("*.sh")) if hooks_dir.is_dir() else []
    hooks_wired = bool(settings.get("hooks"))
    hook_script_paths = [rel(s) for s in hook_scripts]
    wired_hooks = _parse_hooks(root, settings)
    referenced = {w["script"] for w in wired_hooks if w.get("script")}
    hook_orphans = [s for s in hook_script_paths if s not in referenced]
    hooks_sources = list(hook_script_paths)
    if hooks_wired:
        hooks_sources.append(".claude/settings.json (hooks)")
    hooks_detail = {"wired": wired_hooks, "scripts": hook_script_paths, "orphans": hook_orphans}

    # phase-lock — contract doc + live phase-state + gate scripts
    pl_contract = root / "agents" / "phase-lock-contract.md"
    pl_state = root / ".harness" / "phase-state.json"
    pl_sources = [rel(p) for p in (pl_contract, pl_state) if p.exists()]
    pl_state_data: dict[str, Any] = {}
    if pl_state.is_file():
        try:
            loaded = json.loads(pl_state.read_text(encoding="utf-8"))
            pl_state_data = loaded if isinstance(loaded, dict) else {}
        except (json.JSONDecodeError, OSError):
            pl_state_data = {}
    gates_dir = root / ".harness" / "gates"
    pl_gates = [rel(g) for g in sorted(gates_dir.glob("*.sh"))] if gates_dir.is_dir() else []
    phase_detail = {
        "contract": rel(pl_contract) if pl_contract.is_file() else None,
        "state_file": rel(pl_state) if pl_state.is_file() else None,
        "current_phase": pl_state_data.get("current_phase") or pl_state_data.get("phase"),
        "gates": pl_gates,
    }

    # multi-host — each generated mirror artifact, present or not
    mirror_candidates = [
        ".cursor/rules/agents.md",
        ".opencode/instructions.md",
        "gemini-extension.json",
        ".codex/AGENTS.md",
        ".codex/config.toml",
    ]
    mirrors_detail = [{"path": m, "present": (root / m).exists()} for m in mirror_candidates]
    mirror_present = [m["path"] for m in mirrors_detail if m["present"]]

    # issue-tracker — doc present AND routed from canonical memory
    it_doc = root / "agents" / "issue-tracking.md"
    it_present = it_doc.is_file()
    it_routed_in = _routed_in(root, "agents/issue-tracking.md")
    it_sources = [rel(it_doc)] if it_present else []
    it_tracker = None
    if it_present:
        try:
            low = it_doc.read_text(encoding="utf-8").lower()
            for name in ("linear", "github", "jira"):
                if name in low:
                    it_tracker = name
                    break
        except OSError:
            it_tracker = None
    issue_detail = {"doc": rel(it_doc) if it_present else None, "routed_in": it_routed_in, "tracker": it_tracker}

    # code-graph — doc present AND routed from canonical memory
    cg_doc = root / "agents" / "code-graph.md"
    cg_present = cg_doc.is_file()
    cg_routed_in = _routed_in(root, "agents/code-graph.md")
    cg_sources = [rel(cg_doc)] if cg_present else []
    cg_detail = {"doc": rel(cg_doc) if cg_present else None, "routed_in": cg_routed_in}

    # land-queue — doc + executable script + routed from canonical memory
    lq_doc = root / "agents" / "land-queue.md"
    lq_script = root / "scripts" / "land.sh"
    lq_present = lq_doc.is_file()
    lq_script_ok = lq_script.is_file() and os.access(lq_script, os.X_OK)
    lq_routed_in = _routed_in(root, "agents/land-queue.md")
    lq_sources = [rel(p) for p, ok in ((lq_doc, lq_present), (lq_script, lq_script.is_file())) if ok]
    lq_detail = {
        "doc": rel(lq_doc) if lq_present else None,
        "script": rel(lq_script) if lq_script.is_file() else None,
        "routed_in": lq_routed_in,
    }

    # Bespoke per-capability detection logic, keyed by name. A registry name with no
    # entry here (unknown to this engine version) is handled safely below — rendered
    # as state "unknown" rather than raising KeyError.
    _cap_by_name: dict[str, dict[str, Any]] = {
        "hooks": {"state": _cap_state(bool(hook_scripts), hooks_wired), "sources": hooks_sources, "detail": hooks_detail},
        "phase-lock": {"state": _cap_state(pl_contract.is_file(), pl_state.is_file()), "sources": pl_sources, "detail": phase_detail},
        "multi-host": {"state": "on" if mirror_present else "off", "sources": mirror_present, "detail": {"mirrors": mirrors_detail}},
        "issue-tracker": {"state": _cap_state(it_present, bool(it_routed_in)), "sources": it_sources, "detail": issue_detail},
        "code-graph": {"state": _cap_state(cg_present, bool(cg_routed_in)), "sources": cg_sources, "detail": cg_detail},
        "land-queue": {"state": _cap_state(lq_present or lq_script.is_file(), lq_present and lq_script_ok and bool(lq_routed_in)), "sources": lq_sources, "detail": lq_detail},
    }
    capabilities = [
        {"key": name, **_cap_by_name.get(name, {"state": "unknown", "sources": [], "detail": {}})}
        for name in _load_capability_names()
    ]

    return {
        "profile": profile,
        "profile_source": ".claude/settings.json" if profile != "unset" else None,
        "profiles": list(HARNESS_PROFILES),
        "capabilities": capabilities,
    }


def dashboard_data(root: Path) -> dict[str, Any]:
    p = paths(root)
    rows, roadmap, errors = validate_store(root)
    if errors:
        raise SystemExit("store validation failed:\n  - " + "\n  - ".join(errors))
    counts = {
        "items": len(rows),
        "active": sum(1 for row in rows if row.get("disposition") == "active"),
        "refined": sum(1 for row in rows if row.get("maturity") == "refined"),
        "done": sum(1 for row in rows if row.get("status") == "done"),
    }
    return {
        "generated_at": utc_now(),
        "source_reference": "docs/backlog/project-board-system.md",
        "store": {
            "items": p["items"].relative_to(root).as_posix(),
            "roadmap": p["roadmap"].relative_to(root).as_posix(),
            "inbox": p["inbox"].relative_to(root).as_posix(),
            "dashboard": p["dashboard"].relative_to(root).as_posix(),
        },
        "counts": counts,
        "items": rows,
        "roadmap": roadmap,
        "docs": collect_docs(root),
        "harness": collect_harness(root),
    }


def fill_template(template: Path, data: dict[str, Any]) -> str:
    if not template.exists():
        raise SystemExit(f"dashboard template not found: {template}")
    # Embedded inside a <script> block. json.dumps does NOT escape '<', so a value
    # containing '</script>' (or '<!--') would close the tag early — corrupting the
    # dashboard and enabling stored XSS once arbitrary content (DASH-02/DASH-25) is fed
    # in. Escape the three HTML-significant chars to \uXXXX: still valid JSON (they only
    # occur inside string values), and no '</script>' can survive.
    payload = (
        json.dumps(data, ensure_ascii=False, sort_keys=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    template_text = template.read_text(encoding="utf-8")
    if "__BOARD_DATA_JSON__" not in template_text:
        raise SystemExit(f"dashboard template missing __BOARD_DATA_JSON__ marker: {template}")
    return template_text.replace("__BOARD_DATA_JSON__", payload)


def render_dashboard(root: Path, template: Path) -> None:
    init_store(root)
    p = paths(root)
    write_text_atomic(p["dashboard"], fill_template(template, dashboard_data(root)))
    print(f"rendered {p['dashboard']}")


def cmd_render(args: argparse.Namespace) -> int:
    render_dashboard(args.root, args.template)
    return 0


def cmd_tx(args: argparse.Namespace) -> int:
    p = paths(args.root)
    if not p["items"].exists() and not p["roadmap"].exists():
        print(f"board tx: no store at {store_dir(args.root)}")
        return 0
    rows, roadmap, errors = validate_store(args.root)
    if errors:
        print("board tx: FAIL", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    # Advisory (WARN, not FAIL — legacy stores carry historical duplicates):
    # duplicate inbox ids make id-addressed verbs ambiguous.
    inbox_ids = [str(r.get("id", "")) for r in read_jsonl(p["inbox"])] if p["inbox"].exists() else []
    for dup in sorted({i for i in inbox_ids if inbox_ids.count(i) > 1}):
        print(f"board tx: WARN duplicate inbox id: {dup}", file=sys.stderr)
    rev = roadmap.get("_meta", {}).get("rev", "?")
    print(f"board tx: PASS ({len(rows)} items, roadmap rev {rev})")
    return 0


def cmd_inbox_add(args: argparse.Namespace) -> int:
    init_store(args.root)
    p = paths(args.root)
    now = utc_now()
    # Timestamp ids have 1s resolution — two captures in the same second (same
    # process or same wall-second) would collide, and a shared id used to make
    # `promote` strip every row bearing it. Suffix -2/-3/... on collision.
    row_id = args.id or f"INBOX-{now}"
    if not args.id:
        existing = {r.get("id") for r in read_jsonl(p["inbox"])}
        n = 2
        while row_id in existing:
            row_id = f"INBOX-{now}-{n}"
            n += 1
    row = {
        "id": row_id,
        "kind": args.kind,
        "title": args.title,
        "body": args.body or "",
        "labels": normalize_labels(args.label),
        "maturity": "fuzzy",
        "status": "unscheduled",
        "disposition": "active",
        "version": None,
        "source": args.source or "capture",
        "created_at": now,
        "updated_at": now,
    }
    # Append-only, lock-free, multi-instance-safe (DASH-24): mode "a" opens with O_APPEND,
    # under which a single write of one short JSON line (< PIPE_BUF) is atomic on POSIX —
    # concurrent captures cannot interleave or clobber. No board_lock here on purpose;
    # all dedup/mutation of existing rows happens later at the single-writer refine gate.
    with p["inbox"].open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    print(f"captured {row['id']}: {row['title']}")
    return 0


def cmd_promote(args: argparse.Namespace) -> int:
    """Move an inbox capture into items.jsonl as a fuzzy item (backfilling required
    fields), removing it from the inbox. The single-writer gate where a multi-instance
    capture first becomes a mutable row (DASH-23/DASH-24). items.jsonl is written first,
    inbox second, so a crash mid-promote can at worst duplicate (guarded), never lose."""
    init_store(args.root)
    with board_lock(args.root):
        p = paths(args.root)
        inbox_rows = read_jsonl(p["inbox"])
        match = next((r for r in inbox_rows if r.get("id") == args.id), None)
        if match is None:
            raise SystemExit(f"no inbox item with id {args.id!r}")
        before = file_hash(p["items"])
        rows = read_jsonl(p["items"])
        if any(r.get("id") == args.id for r in rows):
            raise SystemExit(f"id {args.id} already in items.jsonl")
        roadmap = read_json(p["roadmap"], initial_roadmap())
        now = utc_now()
        rows.append(
            {
                "id": match["id"],
                "kind": match.get("kind", "feat"),
                "title": match.get("title", ""),
                "body": match.get("body", ""),
                "acceptance_shape": "",
                "rough_size": "",
                "labels": match.get("labels", []),
                "links": [],
                "linear_id": None,
                "maturity": "fuzzy",
                "status": "unscheduled",
                "disposition": "active",
                "version": None,
                "source": match.get("source", "capture"),
                "created_at": match.get("created_at", now),
                "updated_at": now,
            }
        )
        errors: list[str] = []
        ids: set[str] = set()
        for row in rows:
            if row.get("id") in ids:
                errors.append(f"duplicate id: {row.get('id')}")
            ids.add(str(row.get("id")))
            errors.extend(validate_item(row))
        if errors:
            raise SystemExit("store validation failed:\n  - " + "\n  - ".join(errors))
        write_items_and_roadmap_atomic(args.root, rows, roadmap, before)
        # Remove ONLY the promoted row instance. Legacy stores may carry
        # duplicate inbox ids (1s-resolution timestamps); an id-filter here
        # would silently strip every row sharing the id — data loss.
        remaining = list(inbox_rows)
        remaining.remove(match)
        write_jsonl_atomic(p["inbox"], remaining)
    render_dashboard(args.root, args.template)
    print(f"promoted {args.id} from inbox -> items (fuzzy); refine next")
    return 0


def add_common(parser: argparse.ArgumentParser, *, subcommand: bool = True) -> None:
    default: Any = argparse.SUPPRESS if subcommand else Path.cwd()
    template_default: Any = argparse.SUPPRESS if subcommand else default_template()
    parser.add_argument("--root", type=Path, default=default, help="target repository root")
    parser.add_argument("--template", type=Path, default=template_default, help="dashboard template")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Project Board CRUD + render")
    add_common(parser, subcommand=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    add_common(p_init)
    p_init.set_defaults(func=cmd_init)

    p_add = sub.add_parser("add")
    add_common(p_add)
    p_add.add_argument("--id")
    p_add.add_argument("--kind", default="feat", choices=sorted(KIND_VALUES))
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--body")
    p_add.add_argument("--acceptance-shape")
    p_add.add_argument("--rough-size")
    p_add.add_argument("--label", action="append")
    p_add.add_argument("--link", action="append")
    p_add.add_argument("--linear-id")
    p_add.add_argument("--maturity", default="fuzzy", choices=sorted(MATURITY_VALUES))
    p_add.add_argument("--status", default="unscheduled", choices=sorted(STATUS_VALUES))
    p_add.add_argument("--disposition", default="active", choices=sorted(DISPOSITION_VALUES))
    p_add.add_argument("--version")
    p_add.add_argument("--source")
    p_add.set_defaults(func=cmd_add)

    p_refine = sub.add_parser("refine")
    add_common(p_refine)
    p_refine.add_argument("id")
    p_refine.add_argument("--acceptance-shape")
    p_refine.add_argument("--rough-size")
    p_refine.add_argument("--body")
    p_refine.set_defaults(func=cmd_refine)

    p_move = sub.add_parser("move")
    add_common(p_move)
    p_move.add_argument("id")
    p_move.add_argument("status", choices=sorted(STATUS_VALUES))
    p_move.add_argument("--version")
    p_move.set_defaults(func=cmd_move)

    for name, disposition in {"defer": "deferred", "trim": "trimmed", "wontfix": "wontfix"}.items():
        p_disp = sub.add_parser(name)
        add_common(p_disp)
        p_disp.add_argument("id")
        p_disp.set_defaults(func=cmd_disposition, disposition=disposition)

    p_edit = sub.add_parser("edit")
    add_common(p_edit)
    p_edit.add_argument("id")
    for key in ("title", "body", "acceptance-shape", "rough-size", "kind", "maturity", "status", "disposition", "version", "linear-id"):
        p_edit.add_argument(f"--{key}")
    p_edit.add_argument("--label", action="append")
    p_edit.add_argument("--link", action="append")
    p_edit.set_defaults(func=cmd_edit)

    p_list = sub.add_parser("list")
    add_common(p_list)
    for key in ("kind", "maturity", "status", "disposition", "version"):
        p_list.add_argument(f"--{key}")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_mirror_linear = sub.add_parser("mirror-linear")
    add_common(p_mirror_linear)
    p_mirror_linear.add_argument("--include-done", action="store_true", help="include done items in the export")
    p_mirror_linear.add_argument("--json", action="store_true", help="emit machine-readable dry-run export")
    p_mirror_linear.set_defaults(func=cmd_mirror_linear)

    p_render = sub.add_parser("render")
    add_common(p_render)
    p_render.set_defaults(func=cmd_render)

    p_tx = sub.add_parser("tx")
    add_common(p_tx)
    p_tx.set_defaults(func=cmd_tx)

    p_inbox = sub.add_parser("inbox-add")
    add_common(p_inbox)
    p_inbox.add_argument("--id")
    p_inbox.add_argument("--kind", default="feat", choices=sorted(KIND_VALUES))
    p_inbox.add_argument("--title", required=True)
    p_inbox.add_argument("--body")
    p_inbox.add_argument("--label", action="append")
    p_inbox.add_argument("--source")
    p_inbox.set_defaults(func=cmd_inbox_add)

    p_promote = sub.add_parser("promote")
    add_common(p_promote)
    p_promote.add_argument("id", help="inbox item id to move into items.jsonl as fuzzy")
    p_promote.set_defaults(func=cmd_promote)

    p_ms_add = sub.add_parser("milestone-add")
    add_common(p_ms_add)
    p_ms_add.add_argument("version", help="milestone version string, e.g. v0.7")
    p_ms_add.add_argument("--title", required=True, help="short milestone title")
    p_ms_add.add_argument("--detail", help="longer milestone description")
    p_ms_add.add_argument("--status", default="todo", choices=["todo", "done"], help="milestone status (default: todo)")
    p_ms_add.set_defaults(func=cmd_milestone_add)

    p_ms_edit = sub.add_parser("milestone-edit")
    add_common(p_ms_edit)
    p_ms_edit.add_argument("version", help="milestone version to update")
    p_ms_edit.add_argument("--title", help="new title")
    p_ms_edit.add_argument("--detail", help="new detail")
    p_ms_edit.add_argument("--status", choices=["todo", "done"], help="new status")
    p_ms_edit.set_defaults(func=cmd_milestone_edit)

    p_dec_add = sub.add_parser("decision-add")
    add_common(p_dec_add)
    p_dec_add.add_argument("version", help="milestone version to attach decision to")
    p_dec_add.add_argument("--question", required=True, help="decision question")
    p_dec_add.add_argument("--options", required=True, help='pipe-separated options, e.g. "a | b"')
    p_dec_add.add_argument("--recommendation", required=True, help="recommended option")
    p_dec_add.add_argument("--blocks", help="comma-separated item ids blocked; omit to block whole milestone")
    p_dec_add.set_defaults(func=cmd_decision_add)

    p_dec_resolve = sub.add_parser("decision-resolve")
    add_common(p_dec_resolve)
    p_dec_resolve.add_argument("version", help="milestone version")
    p_dec_resolve.add_argument("dec_id", metavar="DEC-id", help="decision id, e.g. DEC-001")
    p_dec_resolve.add_argument("--option", required=True, help="chosen option")
    p_dec_resolve.add_argument("--resolver", required=True, help="who resolved this decision")
    p_dec_resolve.set_defaults(func=cmd_decision_resolve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.root = args.root.resolve()
    args.template = args.template.resolve()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
