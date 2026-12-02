"""Queue storage for hermes-patch-queue: read, check and atomically write queue.json.

Data only: no process execution, no dynamic loading. Callers of save_queue hold the queue lock.

queue.json holds {"schema": 1, "patches": [unit, ...]}. A unit is a dict with at least
"id" and "file" (a path under patches/); see the README for the optional fields.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path


def version_names(entry: dict) -> list[str]:
    """The unit's patch, then its versions ported ahead for the coming upstream (``alternatives``).

    Never raises on a malformed ``alternatives``: the run goes on with what it can read.
    """
    names = [entry["file"]]
    ahead = entry.get("alternatives")
    if isinstance(ahead, str):
        ahead = [ahead]
    for name in ahead if isinstance(ahead, (list, tuple)) else []:
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


def queue_numbers(entry: dict) -> set[int]:
    """Leading numbers of the entry's id and file name (``101-fix`` and ``patches/101-fix.patch``)."""
    numbers = set()
    for value in (entry.get("id"), entry.get("file")):
        if isinstance(value, str):
            match = re.match(r"^([0-9]+)(?![0-9])", value.rsplit("/", 1)[-1])
            if match:
                numbers.add(int(match.group(1)))
    return numbers


def safe_name(name: object) -> bool:
    """A patch path relative to the queue directory, under patches/, without traversal."""
    return (isinstance(name, str) and name.startswith("patches/") and "\\" not in name
            and not any(part in ("", ".", "..") for part in name.split("/")))


def check_shape(queue: object) -> None:
    """Refuse a queue the runner cannot read safely, before anything touches the tree."""
    if not isinstance(queue, dict) or not isinstance(queue.get("patches"), list):
        raise ValueError("queue.json must hold an object with a 'patches' list")
    seen = set()
    for entry in queue["patches"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) \
                or not isinstance(entry.get("file"), str):
            raise ValueError(f"invalid queue entry: {str(entry)[:120]}")
        if entry["id"] in seen:
            raise ValueError(f"duplicate id {entry['id']!r}")
        seen.add(entry["id"])
        for name in version_names(entry):
            if not safe_name(name):
                raise ValueError(f"entry {entry['id']!r}: file outside patches/: {name!r}")


def validate_before_write(queue: dict, current: dict) -> None:
    """Keep existing versions as they are; check each newly added path and its number.

    A unit's id and file names share one leading number, and no two units share a number.
    """
    current_entries = {entry["id"]: entry for entry in current.get("patches", [])}
    owners: dict[int, set[str]] = {}
    for entry_id, entry in current_entries.items():
        for filename in version_names(entry):
            for number in queue_numbers({"id": entry_id, "file": filename}):
                owners.setdefault(number, set()).add(entry_id)
    seen_ids = set()
    for entry in queue.get("patches", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise ValueError("invalid queue entry")
        entry_id = entry["id"]
        if entry_id in seen_ids:
            raise ValueError(f"duplicate id {entry_id!r}")
        seen_ids.add(entry_id)
        previous = current_entries.get(entry_id)
        previous_names = version_names(previous) if previous is not None else []
        names = version_names(entry)
        numbers = queue_numbers(entry)
        for filename in names:
            numbers.update(queue_numbers({"file": filename}))
        for filename in names:
            if filename in previous_names:
                continue
            if not safe_name(filename):
                raise ValueError(f"entry {entry_id!r}: file outside patches/")
            if len(numbers) > 1:
                raise ValueError(f"entry {entry_id!r}: inconsistent numbers")
            for number in numbers:
                if owners.get(number, set()) - {entry_id}:
                    raise ValueError(f"entry {entry_id!r}: number {number} already taken")
                owners.setdefault(number, set()).add(entry_id)


def load_queue(queue_dir: Path) -> dict:
    queue = json.loads((queue_dir / "queue.json").read_text(encoding="utf-8"))
    check_shape(queue)
    return queue


def save_queue(queue_dir: Path, queue: dict) -> None:
    path = queue_dir / "queue.json"
    current = load_queue(queue_dir) if path.exists() else {"patches": []}
    check_shape(queue)
    validate_before_write(queue, current)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
