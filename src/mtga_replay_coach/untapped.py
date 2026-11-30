from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


UNTAPPED_REPLAY_API = "https://api.mtga.untapped.gg/api/v1/upload-log/{short_id}"
UNTAPPED_REPLAY_URL = "https://mtga.untapped.gg/replay/{short_id}"
SHORT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,}$")
COMPANION_MATCH_RE = re.compile(
    r"^\[(?P<timestamp>[^\]]+)\].*Creating new game with matchId=(?P<match_id>\S+) gameNumber=(?P<game_number>\d+)"
)
COMPANION_SHORT_ID_RE = re.compile(
    r"^\[(?P<timestamp>[^\]]+)\].*Received shortid: (?P<short_id>[A-Za-z0-9_-]{8,})"
)
# Uploads can lag several minutes after match create; allow a generous window.
MAX_COMPANION_PAIR_SECONDS = 3 * 60 * 60


class UntappedReplayError(RuntimeError):
    pass


@dataclass(frozen=True)
class UntappedReplayPayload:
    source_url: str
    short_id: str
    endpoint: str
    payload: dict[str, Any]
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class UntappedCompanionReplayReference:
    match_id: str
    short_id: str
    replay_url: str
    match_timestamp: str | None = None
    upload_timestamp: str | None = None
    game_number: int | None = None
    source_path: str | None = None


@dataclass(frozen=True)
class _UntappedCompanionLogEvent:
    event_type: str
    timestamp: str
    order: int
    source_path: str
    match_id: str | None = None
    short_id: str | None = None
    game_number: int | None = None


@dataclass(frozen=True)
class UntappedCompanionDiscovery:
    paths: list[str]
    scanned_paths: list[str]
    missing_paths: list[str]
    references: list[UntappedCompanionReplayReference]
    warnings: list[str] = field(default_factory=list)

    def by_match_id(self) -> dict[str, UntappedCompanionReplayReference]:
        # First paired reference wins (stable; avoid later overwrites).
        result: dict[str, UntappedCompanionReplayReference] = {}
        for reference in self.references:
            if reference.match_id and reference.match_id not in result:
                result[reference.match_id] = reference
        return result

    def payload(self) -> dict[str, Any]:
        return {
            "paths": self.paths,
            "scanned_paths": self.scanned_paths,
            "missing_paths": self.missing_paths,
            "reference_count": len(self.references),
            "references": [
                {
                    "match_id": reference.match_id,
                    "short_id": reference.short_id,
                    "replay_url": reference.replay_url,
                    "match_timestamp": reference.match_timestamp,
                    "upload_timestamp": reference.upload_timestamp,
                    "game_number": reference.game_number,
                    "source_path": reference.source_path,
                }
                for reference in self.references
            ],
            "warnings": self.warnings,
        }


def replay_short_id_from_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise UntappedReplayError("Untapped replay URL must start with http:// or https://.")
    host = (parsed.hostname or "").lower()
    if host not in {"mtga.untapped.gg", "api.mtga.untapped.gg"}:
        raise UntappedReplayError("Replay URL must be from mtga.untapped.gg.")
    parts = [part for part in parsed.path.split("/") if part]
    short_id = _short_id_from_path_parts(parts)
    if not short_id or not SHORT_ID_RE.match(short_id):
        raise UntappedReplayError("Could not find a valid Untapped replay ID in the URL.")
    return short_id


def fetch_untapped_replay_payload(url: str, timeout: int = 30) -> UntappedReplayPayload:
    short_id = replay_short_id_from_url(url)
    endpoint = UNTAPPED_REPLAY_API.format(short_id=short_id)
    request = urllib.request.Request(
        endpoint,
        headers={
            "Accept": "application/json",
            "User-Agent": "mtga-replay-coach/0.1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise UntappedReplayError(f"Untapped replay fetch failed with HTTP {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise UntappedReplayError(f"Untapped replay fetch failed: {exc.reason}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UntappedReplayError("Untapped replay response was not valid JSON.") from exc
    diagnostics = validate_untapped_replay_payload(payload)
    if diagnostics["errors"]:
        if not isinstance(payload, dict):
            raise UntappedReplayError("Untapped replay response was not a JSON object.")
        if "log" in diagnostics["missing_required_fields"]:
            raise UntappedReplayError("Untapped replay response did not include a usable log payload.")
        raise UntappedReplayError(
            "Untapped replay response schema was not recognized: "
            + "; ".join(str(error) for error in diagnostics["errors"])
        )
    if not isinstance(payload, dict):
        raise UntappedReplayError("Untapped replay response was not a JSON object.")
    return UntappedReplayPayload(
        source_url=url.strip(),
        short_id=short_id,
        endpoint=endpoint,
        payload=payload,
        diagnostics=diagnostics,
    )


def default_untapped_companion_log_paths() -> list[Path]:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    companion_dir = Path(appdata) / "untapped-companion"
    return [
        companion_dir / "log.log",
        companion_dir / "log.old.log",
    ]


def discover_untapped_companion_replays(
    paths: list[str | Path] | None = None,
) -> UntappedCompanionDiscovery:
    requested_paths = [Path(path) for path in (paths if paths is not None else default_untapped_companion_log_paths())]
    scanned_paths: list[str] = []
    missing_paths: list[str] = []
    warnings: list[str] = []
    events: list[_UntappedCompanionLogEvent] = []
    event_order = 0

    for path in requested_paths:
        try:
            exists = path.exists()
        except OSError as exc:
            warnings.append(f"Could not access Untapped Companion log {path}: {exc}")
            continue
        if not exists:
            missing_paths.append(str(path))
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            warnings.append(f"Could not read Untapped Companion log {path}: {exc}")
            continue
        scanned_paths.append(str(path))
        for line in lines:
            match_event = COMPANION_MATCH_RE.match(line)
            if match_event:
                events.append(
                    _UntappedCompanionLogEvent(
                        event_type="match",
                        timestamp=match_event.group("timestamp"),
                        order=event_order,
                        source_path=str(path),
                        match_id=match_event.group("match_id"),
                        game_number=int(match_event.group("game_number")),
                    )
                )
                event_order += 1
                continue

            short_event = COMPANION_SHORT_ID_RE.match(line)
            if not short_event:
                continue
            events.append(
                _UntappedCompanionLogEvent(
                    event_type="short_id",
                    timestamp=short_event.group("timestamp"),
                    order=event_order,
                    source_path=str(path),
                    short_id=short_event.group("short_id"),
                )
            )
            event_order += 1

    references = _pair_companion_match_and_short_id_events(events, warnings)

    return UntappedCompanionDiscovery(
        paths=[str(path) for path in requested_paths],
        scanned_paths=scanned_paths,
        missing_paths=missing_paths,
        references=references,
        warnings=warnings,
    )


def _parse_companion_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _pair_companion_match_and_short_id_events(
    events: list[_UntappedCompanionLogEvent],
    warnings: list[str],
) -> list[UntappedCompanionReplayReference]:
    """Pair short-ids to matches using a queue + nearest-preceding-match score.

    Unlike single-slot pending_match, multiple unmatched matches can wait for their
    uploads. Each short-id claims the most recent unmatched match that started
    before the upload (within MAX_COMPANION_PAIR_SECONDS).
    """
    pending: list[dict[str, Any]] = []
    references: list[UntappedCompanionReplayReference] = []
    for event in sorted(events, key=lambda item: (item.timestamp, item.order)):
        if event.event_type == "match":
            if not event.match_id or event.game_number is None:
                continue
            pending.append(
                {
                    "match_id": event.match_id,
                    "match_timestamp": event.timestamp,
                    "game_number": event.game_number,
                    "source_path": event.source_path,
                    "order": event.order,
                }
            )
            continue
        if event.event_type != "short_id":
            continue
        short_id = event.short_id or ""
        if not short_id:
            continue
        short_dt = _parse_companion_timestamp(event.timestamp)
        best_index: int | None = None
        best_key: tuple[Any, ...] | None = None
        for index, match in enumerate(pending):
            match_dt = _parse_companion_timestamp(str(match.get("match_timestamp") or ""))
            if short_dt is not None and match_dt is not None:
                if match_dt > short_dt:
                    continue
                delta = (short_dt - match_dt).total_seconds()
                if delta > MAX_COMPANION_PAIR_SECONDS:
                    continue
                # Prefer most recent match before this upload (higher match time).
                key = (0, match_dt.timestamp(), int(match["order"]))
            else:
                # Fallback when timestamps are unparsable: order-based, match before short.
                if int(match["order"]) > event.order:
                    continue
                key = (1, int(match["order"]))
            if best_key is None or key > best_key:
                best_key = key
                best_index = index
        if best_index is None:
            warnings.append(
                f"Untapped Companion upload {short_id} in {event.source_path} had no usable preceding match ID."
            )
            continue
        match = pending.pop(best_index)
        references.append(
            UntappedCompanionReplayReference(
                match_id=str(match["match_id"]),
                short_id=short_id,
                replay_url=UNTAPPED_REPLAY_URL.format(short_id=short_id),
                match_timestamp=str(match["match_timestamp"]),
                upload_timestamp=event.timestamp,
                game_number=int(match["game_number"]),
                source_path=str(match["source_path"]),
            )
        )
    return references


def validate_untapped_replay_payload(payload: Any) -> dict[str, Any]:
    diagnostics: dict[str, Any] = {
        "schema_name": "untapped-upload-log-observed-v1",
        "valid": False,
        "payload_type": type(payload).__name__,
        "payload_keys": [],
        "required_fields": ["log"],
        "optional_fields": ["decks", "timestamp", "userId", "playerId", "deckId"],
        "present_optional_fields": [],
        "missing_required_fields": [],
        "missing_optional_fields": [],
        "deck_count": 0,
        "errors": [],
        "warnings": [],
    }
    if not isinstance(payload, dict):
        diagnostics["errors"].append("Expected a top-level JSON object.")
        return diagnostics

    keys = sorted(str(key) for key in payload.keys())
    diagnostics["payload_keys"] = keys
    log_text = payload.get("log")
    if not isinstance(log_text, str) or not log_text.strip():
        diagnostics["missing_required_fields"].append("log")
        diagnostics["errors"].append("Missing required non-empty string field: log.")

    for field_name in diagnostics["optional_fields"]:
        if field_name in payload:
            diagnostics["present_optional_fields"].append(field_name)
        else:
            diagnostics["missing_optional_fields"].append(field_name)

    decks = payload.get("decks")
    if "decks" in payload:
        if isinstance(decks, list):
            diagnostics["deck_count"] = len(decks)
            non_object_count = sum(1 for deck in decks if not isinstance(deck, dict))
            if non_object_count:
                diagnostics["warnings"].append(
                    f"decks contained {non_object_count} non-object item(s)."
                )
        else:
            diagnostics["warnings"].append("decks was present but was not a list.")

    for field_name in ("timestamp", "userId", "playerId", "deckId"):
        if field_name in payload and payload[field_name] is not None and not isinstance(payload[field_name], str):
            diagnostics["warnings"].append(f"{field_name} was present but was not a string.")

    diagnostics["valid"] = not diagnostics["errors"]
    return diagnostics


def untapped_payload_summary(replay: UntappedReplayPayload) -> dict[str, Any]:
    payload = replay.payload
    log_text = payload.get("log") if isinstance(payload.get("log"), str) else ""
    diagnostics = replay.diagnostics or validate_untapped_replay_payload(payload)
    return {
        "short_id": replay.short_id,
        "endpoint": replay.endpoint,
        "payload_keys": sorted(str(key) for key in payload.keys()),
        "schema_name": diagnostics.get("schema_name"),
        "schema_valid": bool(diagnostics.get("valid")),
        "schema_warnings": diagnostics.get("warnings") or [],
        "missing_optional_fields": diagnostics.get("missing_optional_fields") or [],
        "schema_diagnostics": diagnostics,
        "timestamp": payload.get("timestamp"),
        "user_id_present": bool(payload.get("userId")),
        "player_id_present": bool(payload.get("playerId")),
        "deck_id": payload.get("deckId"),
        "deck_count": len(payload.get("decks") or []),
        "deck_names": _deck_names(payload.get("decks")),
        "log_characters": len(log_text),
    }


def untapped_deck_payloads(replay: UntappedReplayPayload) -> list[Any]:
    decks = replay.payload.get("decks")
    return decks if isinstance(decks, list) else []


def untapped_log_text(replay: UntappedReplayPayload) -> str:
    log_text = replay.payload.get("log")
    return log_text if isinstance(log_text, str) else ""


def _short_id_from_path_parts(parts: list[str]) -> str | None:
    for index, part in enumerate(parts):
        if part in {"replay", "upload-log"} and index + 1 < len(parts):
            return parts[index + 1]
    if len(parts) >= 3 and parts[-2:] and parts[-2] == "upload-log":
        return parts[-1]
    return parts[-1] if parts else None


def _deck_names(decks: Any) -> list[str]:
    if not isinstance(decks, list):
        return []
    names = []
    for deck in decks:
        if not isinstance(deck, dict):
            continue
        name = deck.get("name") or deck.get("deckName") or deck.get("Name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names
