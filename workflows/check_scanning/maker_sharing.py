"""Exchange maker names between cashier queues through synchronized OneDrive files."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import tempfile

from .detection import maker_key


MakerPair = tuple[str, str]
MakerPairs = set[MakerPair]
MakerChanges = dict[MakerPair, str | None]
_FILENAME = re.compile(r"check_makers\.[0-9a-f]{32}\.json")
_ADMIN_FILE = "check_makers.admin.json"


def valid_maker_pair(detected: object, approved: object) -> bool:
    return (
        isinstance(detected, str) and isinstance(approved, str)
        and detected.isprintable() and approved.isprintable()
        and len(detected) <= 210 and len(approved) <= 210
        and detected == maker_key(detected)
        and approved == approved.strip() and bool(maker_key(approved))
    )


def _entries(path: Path, field: str) -> list[dict]:
    if path.is_symlink():
        raise ValueError("Unexpected maker file link.")
    data = json.loads(path.read_bytes())
    if (not isinstance(data, dict) or set(data) != {"version", field}
            or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data[field], list)):
        raise ValueError("Unrecognized maker file.")
    fields = {"detected", "approved"}
    if field == "changes":
        fields.add("replacement")
    for entry in data[field]:
        if (not isinstance(entry, dict) or set(entry) != fields
                or not valid_maker_pair(entry["detected"], entry["approved"])):
            raise ValueError("Invalid maker correction.")
    return data[field]


def _read(path: Path) -> MakerPairs:
    return {(row["detected"], row["approved"]) for row in _entries(path, "corrections")}


def shared_makers(directory: Path, *, exclude: Path | None = None) -> tuple[MakerPairs, str]:
    pairs = set()
    warning = ""
    for path in directory.iterdir():
        if path == exclude or not _FILENAME.fullmatch(path.name):
            continue
        try:
            pairs.update(_read(path))
        except (OSError, ValueError, RecursionError):
            warning = "Some shared maker names could not be read. Check OneDrive and the maker files."
    return pairs, warning


def read_maker_changes(directory: Path) -> MakerChanges:
    """A replacement applies only to its original pair. A null replacement suppresses it."""
    try:
        entries = _entries(directory / _ADMIN_FILE, "changes")
    except FileNotFoundError:
        return {}
    changes = {}
    for entry in entries:
        pair = (entry["detected"], entry["approved"])
        name = entry["replacement"]
        if pair in changes or (name is not None and not valid_maker_pair(pair[0], name)):
            raise ValueError("Invalid administrator change.")
        changes[pair] = name
    return changes


def write_maker_changes(directory: Path, changes: MakerChanges, verify: Callable[[], None]) -> None:
    payload = {
        "version": 1,
        "changes": [
            {"detected": key, "approved": name, "replacement": replacement}
            for (key, name), replacement in sorted(changes.items())
        ],
    }
    _replace(directory / _ADMIN_FILE, payload, verify)


def _publish(path: Path, local: MakerPairs) -> None:
    pairs = {(key, name) for key, name in local if valid_maker_pair(key, name)}
    # Do not replace an unreadable or newer-format file, or generate sync
    # traffic when nothing changed. An empty list withdraws the last correction.
    previous = _read(path) if path.exists() else None
    if (previous or set()) == pairs:
        return
    payload = {
        "version": 1,
        "corrections": [{"detected": key, "approved": name} for key, name in sorted(pairs)],
    }

    def verify() -> None:
        if (_read(path) if path.exists() else None) != previous:
            raise ValueError("The maker file changed during publication.")

    _replace(path, payload, verify)


def _replace(path: Path, payload: dict, verify: Callable[[], None]) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=".check_makers.", suffix=".tmp", dir=path.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        verify()
        if path.is_symlink():
            raise ValueError("Unexpected maker file link.")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class MakerShare:
    """One writer per file avoids competing edits on independently synced PCs."""

    def __init__(self, directory: Path, publisher: str):
        self.path = directory / f"check_makers.{publisher}.json"
        self.write_warning = ""
        self._read_warning = ""

    @property
    def warning(self) -> str:
        return self.write_warning or self._read_warning

    def publish(self, local: MakerPairs) -> None:
        try:
            if not self.path.parent.is_dir():
                raise FileNotFoundError
            _publish(self.path, local)
        except (OSError, ValueError, RecursionError):
            self.write_warning = "Maker corrections saved locally. Check OneDrive sync and sharing permissions."
        else:
            self.write_warning = ""

    def suggestions(self, local: MakerPairs) -> MakerPairs:
        # Use live local evidence instead of this queue's possibly stale snapshot.
        try:
            others, self._read_warning = shared_makers(self.path.parent, exclude=self.path)
        except OSError:
            others = set()
            self._read_warning = "Shared maker names are unavailable. Check OneDrive sync and permissions."
        try:
            changes = read_maker_changes(self.path.parent)
        except (OSError, ValueError, RecursionError):
            self._read_warning = "Maker suggestions paused. Ask an administrator to check the shared changes."
            return set()
        # Apply each decision once, after merging, so local learning cannot
        # bring a deleted suggestion back or turn an edit into new evidence.
        suggestions = set()
        for pair in local | others:
            name = changes.get(pair, pair[1])
            if name is not None:
                suggestions.add((pair[0], name))
        return suggestions
