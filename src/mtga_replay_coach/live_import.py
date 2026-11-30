from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from typing import BinaryIO

from mtga_replay_coach.log_parser import split_log_entries


LOGGER = logging.getLogger(__name__)
RECORD_START = re.compile(rb"(?m)^\[(?:UnityCrossThreadLogger|Client GRE)\]")
CHECKPOINT_SIZE = 128


@dataclass
class LogCursor:
    identity: tuple[int, int]
    offset: int
    checkpoint: bytes
    tail: bytes = b""

    def matches(self, stream: BinaryIO, file_size: int) -> bool:
        if self.offset > file_size:
            return False
        stream.seek(self.offset - len(self.checkpoint))
        return stream.read(len(self.checkpoint)) == self.checkpoint


class LiveLogImport:
    def __init__(
        self,
        paths: list[Path],
        import_matches: Callable[[set[str]], tuple[set[str], bool]],
        interval: float = 2.0,
    ) -> None:
        self.paths = paths
        self.import_matches = import_matches
        self.interval = interval
        self.cursors: dict[Path, LogCursor] = {}
        self.pending: set[str] = set()
        self.handled: set[str] = set()
        self.status = "inactive"
        self.revision = 0

    @contextmanager
    def running(self) -> Iterator[None]:
        self._poll(baseline=True)
        stop = Event()

        def run() -> None:
            while not stop.wait(self.interval):
                self._poll()

        worker = Thread(target=run, name="arena-live-import", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()

    def _poll(self, *, baseline: bool = False) -> None:
        previous_status = self.status
        try:
            primary = self.paths[0]
            previous_primary = self.cursors.get(primary)
            primary_exists = False
            for path in reversed(self.paths):
                try:
                    with path.open("rb") as stream:
                        self._scan(path, stream, baseline, previous_primary)
                        primary_exists |= path == primary
                except FileNotFoundError:
                    continue

            self.status = "watching" if primary_exists else "waiting"
            if self.pending:
                processed, changed = self.import_matches(self.pending.copy())
                self.pending.difference_update(processed)
                self.handled.update(processed)
                self.revision += int(changed)
                if self.pending:
                    self.status = "retrying"
        except Exception:
            if previous_status != "retrying":
                LOGGER.exception("Automatic Arena log import failed")
            self.status = "retrying"

    def _scan(
        self,
        path: Path,
        stream: BinaryIO,
        baseline: bool,
        previous_primary: LogCursor | None,
    ) -> None:
        stat = os.fstat(stream.fileno())
        identity = (stat.st_dev, stat.st_ino)
        primary = path == self.paths[0]
        cursor = self.cursors.get(path)
        if cursor is None or cursor.identity != identity or not cursor.matches(stream, stat.st_size):
            cursor = None
            if (
                not baseline and not primary and previous_primary is not None
                and (previous_primary.identity == identity or previous_primary.checkpoint)
                and previous_primary.matches(stream, stat.st_size)
            ):
                cursor = previous_primary
        if baseline or (cursor is None and not primary):
            stream.seek(max(0, stat.st_size - CHECKPOINT_SIZE))
            checkpoint = stream.read(min(stat.st_size, CHECKPOINT_SIZE))
            self.cursors[path] = LogCursor(identity, stream.tell(), checkpoint)
            return

        if cursor is None:
            cursor = LogCursor(identity, 0, b"")
        stream.seek(cursor.offset)
        chunk = stream.read(stat.st_size - cursor.offset)
        if not chunk:
            self.cursors[path] = LogCursor(identity, cursor.offset, cursor.checkpoint, cursor.tail)
            return

        data = cursor.tail + chunk
        if b"finalMatchResult" in data:
            for entry in split_log_entries(data.decode("utf-8", errors="replace")):
                if not isinstance(entry.payload, dict):
                    continue
                event = entry.payload.get("matchGameRoomStateChangedEvent") or {}
                room = event.get("gameRoomInfo") or {}
                final = room.get("finalMatchResult") or {}
                config = room.get("gameRoomConfig") or {}
                match_id = config.get("matchId") or final.get("matchId")
                if (
                    room.get("stateType") == "MatchGameRoomStateType_MatchCompleted"
                    and final.get("resultList")
                    and isinstance(match_id, str)
                    and not match_id.startswith("unknown-")
                    and match_id not in self.handled
                ):
                    self.pending.add(match_id)

        # Keep the last record, since Arena can append a JSON payload in several writes.
        last_start = 0
        for record in RECORD_START.finditer(data):
            last_start = record.start()
        self.cursors[path] = LogCursor(
            identity,
            stream.tell(),
            (cursor.checkpoint + chunk)[-CHECKPOINT_SIZE:],
            data[last_start:],
        )
