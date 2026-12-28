"""Exchange maker names between cashier queues through synchronized OneDrive files."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile

from .detection import maker_key


MakerPairs = set[tuple[str, str]]
_FILENAME = re.compile(r"check_makers\.[0-9a-f]{32}\.json")


def _valid_pair(detected: object, approved: object) -> bool:
    return (
        isinstance(detected, str) and isinstance(approved, str)
        and detected.isprintable() and approved.isprintable()
        and len(detected) <= 210 and len(approved) <= 210
        and detected == maker_key(detected)
        and approved == approved.strip() and bool(maker_key(approved))
    )


def _read(path: Path) -> MakerPairs:
    if path.is_symlink():
        raise ValueError("Unexpected maker file link.")
    data = json.loads(path.read_bytes())
    if (not isinstance(data, dict) or set(data) != {"version", "corrections"}
            or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data["corrections"], list)):
        raise ValueError("Unrecognized maker file.")
    pairs = set()
    for entry in data["corrections"]:
        if (not isinstance(entry, dict) or set(entry) != {"detected", "approved"}
                or not _valid_pair(entry["detected"], entry["approved"])):
            raise ValueError("Invalid maker correction.")
        pairs.add((entry["detected"], entry["approved"]))
    return pairs


def _publish(path: Path, local: MakerPairs) -> None:
    pairs = {(key, name) for key, name in local if _valid_pair(key, name)}
    # Do not replace an unreadable or newer-format file, or generate sync
    # traffic when nothing changed. An empty list withdraws the last correction.
    previous = _read(path) if path.exists() else None
    if (previous or set()) == pairs:
        return
    payload = {
        "version": 1,
        "corrections": [{"detected": key, "approved": name} for key, name in sorted(pairs)],
    }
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
        if path.is_symlink() or (_read(path) if path.exists() else None) != previous:
            raise ValueError("The maker file changed during publication.")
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

    def other_corrections(self) -> MakerPairs:
        pairs = set()
        self._read_warning = ""
        try:
            for path in self.path.parent.iterdir():
                # The local queue always wins over its own possibly stale snapshot.
                if path == self.path or not _FILENAME.fullmatch(path.name):
                    continue
                try:
                    pairs.update(_read(path))
                except (OSError, ValueError, RecursionError):
                    self._read_warning = "Some shared maker names could not be read. Check OneDrive and the maker files."
        except OSError:
            self._read_warning = "Shared maker names are unavailable. Check OneDrive sync and permissions."
        return pairs
