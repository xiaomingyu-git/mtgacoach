from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from typing import Any

from mtga_replay_coach.card_catalog import CardCatalog



START_HERE_FILENAME = "START-HERE.json"
ARENA_REPLAY_FILENAME = "arena-log-replay.json"
UNTAPPED_REPLAY_FILENAME = "untapped-replay.json"
UNTAPPED_META_FILENAME = "untapped-meta.json"
REMOVAL_SNAPSHOT_FILENAME = "removal-snapshot.json"
PACKET_MANIFEST_FILENAME = "packet-manifest.json"

# Hard caps for chatbot-facing indexes (conservative size budget).
MAX_DECISION_WINDOWS = 24
MAX_DECISION_WINDOWS_HARD = 80
MAX_INTERACTION_CHAINS = 12
MAX_THIS_GAME_REMOVAL = 24
MAX_PLAY_AROUND_CARDS = 12
MAX_TIMING_NOTES = 10
MAX_OPPONENT_CARDS = 40
MAX_MANA_TURN_NOTES = 40
MAX_TURN_INDEX_EVENTS = 5
MAX_INTERACTION_ANCHORS = 48
MAX_MECHANIC_WATCHLIST = 48
MAX_TOKEN_CLAIM_ANCHORS = 32
MAX_PAYMENT_CLAIM_ANCHORS = 16
MAX_RULE_GAP_NAMES = 24

_MECHANIC_KEYWORDS = (
    "prowess",
    "deathtouch",
    "defender",
    "double strike",
    "first strike",
    "flash",
    "lifelink",
    "menace",
    "vigilance",
    "indestructible",
    "protection from",
    "whenever you cast",
    "whenever this",
    "whenever a",
    "whenever one or more",
    "when this",
    "at the beginning",
    "gets +",
    "gets -",
    "enters",
    "haste",
    "flying",
    "reach",
    "trample",
    "ward",
    "hexproof",
    "counter on",
    "counter from",
    "enchantment you control",
    "creatures you control",
    "other creatures",
    "base power and toughness",
    "power and toughness",
    "can't attack",
    "can’t attack",
    "can't block",
    "can’t block",
    "must be blocked",
    "additional cost",
    "costs {",
    "rather than pay",
    "instead",
    "prevent",
    "loses life",
    "gain life",
    "deals damage",
    "sacrifice",
    "create a token",
    "create a tapped",
    "return target",
    "exile target",
    "draw a card",
    "discard a card",
)

_SNAPSHOT_META_KEYS = frozenset(
    {"index", "entry_index", "timestamp", "turn", "phase", "step", "active_player"}
)
_SNAPSHOT_ZONE_KEYS = frozenset(
    {"battlefield", "graveyards", "known_hands", "stack", "exile"}
)
_SNAPSHOT_STATIC_CARD_KEYS = frozenset(
    {
        "card_id",
        "card_name",
        "card_type_line",
        "colors",
        "label",
        "mana_cost",
        "mana_value",
        "oracle_text",
        "scryfall_id",
    }
)
_JSON_DELTA_SAME = object()


def coach_packet_export_payload(
    import_payload: dict[str, Any],
    game_detail: dict[str, Any],
    external_artifacts: list[dict[str, Any]],
    meta_snapshot: dict[str, Any] | None = None,
    removal_snapshot: dict[str, Any] | None = None,
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    packet = build_coach_packet(
        import_payload,
        game_detail,
        external_artifacts,
        meta_snapshot=meta_snapshot,
        removal_snapshot=removal_snapshot,
        card_catalog=card_catalog,
    )
    assembled = _assembled_packet_files(packet)
    by_path = {item["path"]: item for item in assembled}
    markdown = by_path[START_HERE_FILENAME]["text"]
    json_text = by_path[ARENA_REPLAY_FILENAME]["text"]
    auxiliary_files = [
        {
            "filename": item["path"],
            "description": item["description"],
            "json": item["text"],
            "sha256": item["sha256"],
            "size_bytes": item["size_bytes"],
        }
        for item in assembled
        if item["path"] not in {START_HERE_FILENAME, ARENA_REPLAY_FILENAME, PACKET_MANIFEST_FILENAME}
    ]
    combined_text = "\n".join(item["text"] for item in assembled)
    return {
        "packet_version": packet.get("packet_version"),
        "markdown_filename": START_HERE_FILENAME,
        "json_filename": ARENA_REPLAY_FILENAME,
        "markdown": markdown,
        "json": json_text,
        "auxiliary_files": auxiliary_files,
        "files": [_public_file_row(item) for item in assembled],
        "content_id": packet.get("content_id"),
        "privacy": packet.get("privacy"),
        "provenance": packet.get("provenance"),
        "estimated_tokens": _estimate_tokens(combined_text),
        "estimated_characters": len(combined_text),
    }


def coach_packet_bundle_payload(
    import_payload: dict[str, Any],
    game_detail: dict[str, Any],
    external_artifacts: list[dict[str, Any]],
    meta_snapshot: dict[str, Any] | None = None,
    removal_snapshot: dict[str, Any] | None = None,
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    game = game_detail.get("game", {})
    match_id = str(game.get("match_id") or "game")
    packet = build_coach_packet(
        import_payload,
        game_detail,
        external_artifacts,
        meta_snapshot=meta_snapshot,
        removal_snapshot=removal_snapshot,
        card_catalog=card_catalog,
    )
    bundle = build_coach_packet_bundle(packet)
    return {
        "zip_filename": f"{_filename_safe(match_id)}-coach-packet.zip",
        "zip_base64": base64.b64encode(bundle["bytes"]).decode("ascii"),
        "zip_size_bytes": len(bundle["bytes"]),
        "files": bundle["files"],
        "content_id": bundle["content_id"],
        "privacy": bundle["privacy"],
        "provenance": bundle["provenance"],
        "manifest": bundle["manifest"],
        "estimated_tokens": bundle["estimated_tokens"],
        "estimated_characters": bundle["estimated_characters"],
    }


def build_coach_packet_bundle(packet: dict[str, Any]) -> dict[str, Any]:
    assembled = _assembled_packet_files(packet)
    combined_text = "\n".join(item["text"] for item in assembled)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in assembled:
            info = zipfile.ZipInfo(item["path"], date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, item["text"].encode("utf-8"))
    manifest = json.loads(
        next(item["text"] for item in assembled if item["path"] == PACKET_MANIFEST_FILENAME)
    )
    return {
        "bytes": buffer.getvalue(),
        "files": [_public_file_row(item) for item in assembled],
        "content_id": packet.get("content_id"),
        "privacy": packet.get("privacy"),
        "provenance": packet.get("provenance"),
        "manifest": manifest,
        "estimated_tokens": _estimate_tokens(combined_text),
        "estimated_characters": len(combined_text),
    }


def coach_packet_preview_payload(
    import_payload: dict[str, Any],
    game_detail: dict[str, Any],
    external_artifacts: list[dict[str, Any]],
    meta_snapshot: dict[str, Any] | None = None,
    removal_snapshot: dict[str, Any] | None = None,
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    packet = build_coach_packet(
        import_payload,
        game_detail,
        external_artifacts,
        meta_snapshot=meta_snapshot,
        removal_snapshot=removal_snapshot,
        card_catalog=card_catalog,
    )
    assembled = _assembled_packet_files(packet)
    combined_text = "\n".join(item["text"] for item in assembled)
    return {
        "content_id": packet.get("content_id"),
        "privacy": packet.get("privacy"),
        "provenance": packet.get("provenance"),
        "files": [_public_file_row(item) for item in assembled],
        "estimated_tokens": _estimate_tokens(combined_text),
        "estimated_characters": len(combined_text),
        "estimate_method": "Exact compact UTF-8 packet files; token estimate is exact character count / 4.",
    }


def _assembled_packet_files(packet: dict[str, Any]) -> list[dict[str, Any]]:
    start_manifest = _start_here_manifest(packet)
    arena_payload = _arena_replay_payload(packet)
    auxiliary_payloads = _auxiliary_packet_files(packet)
    _validate_payload_references(
        {
            START_HERE_FILENAME: start_manifest,
            ARENA_REPLAY_FILENAME: arena_payload,
            **{path: value for path, value, _description in auxiliary_payloads},
        }
    )
    files = [
        _file_row(
            START_HERE_FILENAME,
            _compact_json(start_manifest) + "\n",
            "LLM-first manifest, prompt, compact turn index, and evidence references.",
        ),
        _file_row(
            ARENA_REPLAY_FILENAME,
            _compact_json(arena_payload),
            "Local parsed Arena evidence, snapshots, timeline, and compact coaching indexes.",
        ),
    ]
    files.extend(
        _file_row(path, _compact_json(value), description)
        for path, value, description in auxiliary_payloads
    )
    content_rows = [_public_file_row(item) for item in files]
    manifest = {
        "schema": "replaycoach.packet_manifest.v1",
        "packet_version": packet.get("packet_version"),
        "content_id": packet.get("content_id"),
        "privacy": packet.get("privacy"),
        "provenance": packet.get("provenance"),
        "files": content_rows,
    }
    files.append(
        _file_row(
            PACKET_MANIFEST_FILENAME,
            _compact_json(manifest),
            "Deterministic file hashes, exact sizes, privacy audit, and source provenance.",
        )
    )
    return files


def _file_row(path: str, text: str, description: str) -> dict[str, Any]:
    raw = text.encode("utf-8")
    return {
        "path": path,
        "description": description,
        "text": text,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "estimated_tokens": _estimate_tokens(text),
    }


def _public_file_row(item: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in item.items() if key != "text"}


def _compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


_PACKET_PATH_FIELDS = {
    "path",
    "paths",
    "sourcepath",
    "filepath",
    "localpath",
    "contentpath",
}
_PACKET_SECRET_FIELDS = {
    "accountid",
    "displayname",
    "log",
    "playerid",
    "rawtext",
    "screenname",
    "userid",
}
_WINDOWS_HOME_PATH = re.compile(r"(?i)[a-z]:\\users\\[^\r\n]+")
_UNIX_HOME_PATH = re.compile(r"/(?:Users|home)/[^\s]+")


def _normalized_field_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _portable_path_label(value: Any) -> Any:
    if isinstance(value, list):
        return [_portable_path_label(item) for item in value]
    if not isinstance(value, str):
        return value
    normalized = value.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1] if normalized else ""


def _sanitize_packet_value(value: Any, known_names: dict[str, str]) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            normalized = _normalized_field_name(key)
            if normalized in _PACKET_SECRET_FIELDS:
                continue
            if normalized in {"playername", "opponentname"}:
                result[key] = "redacted" if item not in (None, "") else item
                continue
            if normalized in _PACKET_PATH_FIELDS:
                result[key] = _portable_path_label(item)
                continue
            result[key] = _sanitize_packet_value(item, known_names)
        return result
    if isinstance(value, list):
        return [_sanitize_packet_value(item, known_names) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_packet_value(item, known_names) for item in value]
    if not isinstance(value, str):
        return value
    text = value
    for name, role in known_names.items():
        text = text.replace(name, role)
    text = _WINDOWS_HOME_PATH.sub("<redacted-path>", text)
    text = _UNIX_HOME_PATH.sub("<redacted-path>", text)
    return text


def _packet_privacy_scan(value: Any, known_names: dict[str, str]) -> dict[str, Any]:
    text = _compact_json(value)
    path_matches = len(_WINDOWS_HOME_PATH.findall(text)) + len(_UNIX_HOME_PATH.findall(text))
    name_matches = sum(text.count(name) for name in known_names)
    forbidden_fields = 0

    def visit(item: Any) -> None:
        nonlocal forbidden_fields
        if isinstance(item, dict):
            for key, child in item.items():
                if _normalized_field_name(key) in _PACKET_SECRET_FIELDS:
                    forbidden_fields += 1
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    safe = path_matches == 0 and name_matches == 0 and forbidden_fields == 0
    return {
        "schema": "replaycoach.packet_privacy.v1",
        "safe": safe,
        "export_time_redaction": True,
        "absolute_home_path_matches": path_matches,
        "known_player_name_matches": name_matches,
        "forbidden_raw_or_account_fields": forbidden_fields,
        "raw_logs_included": False,
        "credentials_included": False,
    }


def _stable_packet_timestamp(import_payload: dict[str, Any], game: dict[str, Any]) -> str:
    for value in (
        import_payload.get("created_at"),
        game.get("last_timestamp"),
        game.get("first_timestamp"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "evidence-time-unavailable"


def _source_archive_provenance(import_payload: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in import_payload.get("archives") or []:
        if not isinstance(item, dict):
            continue
        result.append(
            _drop_empty(
                {
                    "archive_id": item.get("archive_id"),
                    "source_label": _portable_path_label(item.get("source_path")),
                    "sha256": item.get("sha256"),
                    "captured_at": item.get("captured_at"),
                    "uncompressed_size": item.get("uncompressed_size") or item.get("file_size"),
                    "capture_version": item.get("capture_version"),
                    "capture_consistent": item.get("capture_consistent"),
                }
            )
        )
    return result


def _json_sha256(value: Any) -> str:
    return hashlib.sha256(_compact_json(value).encode("utf-8")).hexdigest()


def _json_round_trip(value: Any) -> Any:
    """Match the exact key/value semantics a JSON attachment exposes."""
    return json.loads(json.dumps(value, separators=(",", ":")))


def _encoded_game_detail(game_detail: dict[str, Any]) -> dict[str, Any]:
    """Normalize repeated snapshot states without discarding any JSON fields."""
    detail = dict(game_detail)
    snapshots = [item for item in detail.get("snapshots") or [] if isinstance(item, dict)]
    table = _encode_snapshot_table(snapshots)
    detail["snapshots"] = table["snapshots"]
    detail["snapshot_states"] = table["states"]
    detail["snapshot_card_catalog"] = table["card_catalog"]
    detail["snapshot_card_states"] = table["card_states"]
    detail["snapshot_encoding"] = table["encoding"]
    return detail


def _encode_snapshot_table(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    card_catalog: list[dict[str, Any]] = []
    card_ids: dict[str, int] = {}
    card_states: list[dict[str, Any]] = []
    card_state_ids: dict[str, int] = {}

    def encode_card(card: dict[str, Any]) -> dict[str, Any]:
        static = {
            key: value
            for key, value in card.items()
            if key in _SNAPSHOT_STATIC_CARD_KEYS
        }
        signature = _compact_json(static)
        if signature not in card_ids:
            card_ids[signature] = len(card_catalog)
            card_catalog.append(static)
        dynamic = {
            key: value
            for key, value in card.items()
            if key not in _SNAPSHOT_STATIC_CARD_KEYS
        }
        dynamic["__card_ref"] = card_ids[signature]
        return dynamic

    def encode_card_state(item: Any) -> Any:
        if not isinstance(item, dict):
            return {"__raw_zone_item": item}
        encoded = encode_card(item)
        signature = _compact_json(encoded)
        if signature not in card_state_ids:
            card_state_ids[signature] = len(card_states)
            card_states.append(encoded)
        return card_state_ids[signature]

    def encode_zone(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: [encode_card_state(item) for item in (items or [])]
                for key, items in value.items()
            }
        if isinstance(value, list):
            return [encode_card_state(item) for item in value]
        return value

    normalized: list[dict[str, Any]] = []
    for snapshot in snapshots:
        normalized.append(
            {
                key: encode_zone(value) if key in _SNAPSHOT_ZONE_KEYS else value
                for key, value in snapshot.items()
            }
        )

    states: list[dict[str, Any]] = []
    state_ids: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    for snapshot in normalized:
        state = {
            key: value
            for key, value in snapshot.items()
            if key not in _SNAPSHOT_META_KEYS
        }
        signature = _compact_json(state)
        if signature not in state_ids:
            state_ids[signature] = len(states)
            states.append(state)
        row = {
            key: value
            for key, value in snapshot.items()
            if key in _SNAPSHOT_META_KEYS
        }
        row["state_ref"] = state_ids[signature]
        rows.append(row)

    return {
        "encoding": {
            "schema": "replaycoach.snapshot_table.v2",
            "lossless": True,
            "snapshot_count": len(rows),
            "unique_state_count": len(states),
            "card_catalog_count": len(card_catalog),
            "card_state_count": len(card_states),
            "original_snapshots_sha256": _json_sha256(snapshots),
            "reconstruction": (
                "For each snapshots row, merge snapshot_states[state_ref] into the row after removing "
                "state_ref. Each integer in a state zone refers to snapshot_card_states[index]. Merge "
                "snapshot_card_catalog[__card_ref] into that card-state record after removing __card_ref."
            ),
        },
        "card_catalog": card_catalog,
        "card_states": card_states,
        "states": states,
        "snapshots": rows,
    }


def _decode_snapshot_table(game_detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Reconstruct the original snapshot array from V4 or V5 normalized tables."""
    catalog = game_detail.get("snapshot_card_catalog") or []
    card_states = game_detail.get("snapshot_card_states") or []
    states = game_detail.get("snapshot_states") or []

    def decode_card(value: Any) -> Any:
        if isinstance(value, dict) and "__raw_zone_item" in value:
            return value.get("__raw_zone_item")
        encoded = value
        if card_states and isinstance(value, int) and 0 <= value < len(card_states):
            encoded = card_states[value]
        if not isinstance(encoded, dict) or "__card_ref" not in encoded:
            return value
        card_ref = encoded.get("__card_ref")
        static = catalog[card_ref] if isinstance(card_ref, int) and 0 <= card_ref < len(catalog) else {}
        return {
            **static,
            **{key: item for key, item in encoded.items() if key != "__card_ref"},
        }

    def decode_zone(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: [decode_card(item) for item in (items or [])]
                for key, items in value.items()
            }
        if isinstance(value, list):
            return [decode_card(item) for item in value]
        return value

    result: list[dict[str, Any]] = []
    for row in game_detail.get("snapshots") or []:
        if not isinstance(row, dict):
            continue
        state_ref = row.get("state_ref")
        state = states[state_ref] if isinstance(state_ref, int) and 0 <= state_ref < len(states) else {}
        snapshot = {
            **{key: value for key, value in row.items() if key != "state_ref"},
            **state,
        }
        result.append(
            {
                key: decode_zone(value) if key in _SNAPSHOT_ZONE_KEYS else value
                for key, value in snapshot.items()
            }
        )
    return result


def _json_delta(base: Any, target: Any) -> Any:
    """Return a lossless compact patch that reconstructs target from base."""
    if base == target:
        return _JSON_DELTA_SAME
    if isinstance(base, dict) and isinstance(target, dict):
        changes: dict[str, Any] = {}
        for key in sorted(set(base) | set(target), key=lambda item: str(item)):
            if key not in target:
                changes[key] = {"$delete": True}
            elif key not in base:
                changes[key] = {"$set": target[key]}
            else:
                change = _json_delta(base[key], target[key])
                if change is not _JSON_DELTA_SAME:
                    changes[key] = change
        return {"$object": changes}
    if isinstance(base, list) and isinstance(target, list) and len(base) == len(target):
        changes = []
        for index, (left, right) in enumerate(zip(base, target)):
            change = _json_delta(left, right)
            if change is not _JSON_DELTA_SAME:
                changes.append([index, change])
        patch = {"$array": changes}
        replacement = {"$set": target}
        return patch if len(_compact_json(patch)) <= len(_compact_json(replacement)) else replacement
    return {"$set": target}


def _apply_json_delta(base: Any, patch: Any) -> Any:
    """Apply replaycoach.json_delta.v1; used for integrity tests and migrations."""
    if not isinstance(patch, dict):
        raise ValueError("Invalid JSON delta patch.")
    if patch.get("$same") is True:
        return base
    if "$set" in patch:
        return patch["$set"]
    if "$object" in patch:
        if not isinstance(base, dict):
            raise ValueError("Object delta requires an object base.")
        result = dict(base)
        for key, change in (patch.get("$object") or {}).items():
            if isinstance(change, dict) and change.get("$delete") is True:
                result.pop(key, None)
            else:
                result[key] = _apply_json_delta(result.get(key), change)
        return result
    if "$array" in patch:
        if not isinstance(base, list):
            raise ValueError("Array delta requires an array base.")
        result = list(base)
        for index, change in patch.get("$array") or []:
            result[index] = _apply_json_delta(result[index], change)
        return result
    raise ValueError("Unknown JSON delta operation.")


def _matched_detail_delta(base: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    base = _json_round_trip(base)
    target = _json_round_trip(target)
    delta = _json_delta(base, target)
    if delta is _JSON_DELTA_SAME:
        delta = {"$same": True}
    return {
        "schema": "replaycoach.json_delta.v1",
        "lossless": True,
        "base_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail",
        "base_sha256": _json_sha256(base),
        "target_sha256": _json_sha256(target),
        "target_characters": len(_compact_json(target)),
        "delta_characters": len(_compact_json(delta)),
        "reconstruction": (
            "Decode arena snapshot_encoding to reconstruct the base local_game_detail, then apply delta: "
            "$set replaces, $delete removes an object key, $object patches named keys, and $array patches "
            "listed numeric indices."
        ),
        "delta": delta,
    }


def _untapped_artifacts_payload(packet: dict[str, Any]) -> list[dict[str, Any]]:
    local_detail = packet.get("local_game_detail") or {}
    result: list[dict[str, Any]] = []
    for artifact in (packet.get("untapped_replay") or {}).get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        exported = {
            key: value
            for key, value in artifact.items()
            if value not in (None, [], {}) and key != "parsed_payload"
        }
        parsed = artifact.get("parsed_payload") if isinstance(artifact.get("parsed_payload"), dict) else {}
        parsed_export = dict(parsed)
        corroboration = parsed_export.get("corroboration") if isinstance(parsed_export.get("corroboration"), dict) else {}
        if str(corroboration.get("status") or "").lower() not in {"", "matched"}:
            parsed_export = {
                key: parsed_export.get(key)
                for key in (
                    "summary",
                    "schema_diagnostics",
                    "parse_diagnostics",
                    "corroboration",
                    "comparison",
                    "quarantined_from_coaching",
                )
                if parsed_export.get(key) not in (None, [], {})
            }
        matched_detail = parsed_export.pop("matched_game_detail", None)
        if isinstance(matched_detail, dict):
            parsed_export["matched_game_detail_delta"] = _matched_detail_delta(local_detail, matched_detail)
        exported["parsed_payload"] = parsed_export
        result.append(exported)
    return result


def _resolve_json_pointer(value: Any, pointer: str) -> Any:
    if pointer in ("", "/"):
        return value
    current = value
    for raw_token in pointer.lstrip("/").split("/"):
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            current = current[int(token)]
        elif isinstance(current, dict):
            current = current[token]
        else:
            raise KeyError(token)
    return current


def _first_existing_reference(
    filename: str,
    value: Any,
    *paths: tuple[str, ...],
) -> str | None:
    for path in paths:
        current = value
        found = True
        for key in path:
            if not isinstance(current, dict) or key not in current:
                found = False
                break
            current = current[key]
        if found:
            pointer = "/".join(path)
            return f"{filename}#/{pointer}"
    return None


def _iter_packet_references(value: Any) -> list[str]:
    references: list[str] = []
    if isinstance(value, dict):
        for item in value.values():
            references.extend(_iter_packet_references(item))
    elif isinstance(value, list):
        for item in value:
            references.extend(_iter_packet_references(item))
    elif isinstance(value, str) and ".json#/" in value:
        references.append(value)
    return references


def _validate_payload_references(payloads: dict[str, Any]) -> None:
    errors = []
    for source_filename, source_payload in payloads.items():
        for reference in _iter_packet_references(source_payload):
            filename, pointer = reference.split("#", 1)
            if filename not in payloads:
                errors.append(f"{source_filename} -> {reference}: file missing")
                continue
            try:
                _resolve_json_pointer(payloads[filename], pointer)
            except (KeyError, IndexError, TypeError, ValueError):
                errors.append(f"{source_filename} -> {reference}: pointer missing")
    if errors:
        raise ValueError("Broken coach-packet evidence reference(s): " + "; ".join(errors[:8]))


def _validate_packet_references(packet: dict[str, Any]) -> None:
    payloads: dict[str, Any] = {
        START_HERE_FILENAME: _start_here_manifest(packet),
        ARENA_REPLAY_FILENAME: _arena_replay_payload(packet),
    }
    for path, value, _description in _auxiliary_packet_files(packet):
        payloads[path] = value
    _validate_payload_references(payloads)


def _auxiliary_packet_files(packet: dict[str, Any]) -> list[tuple[str, Any, str]]:
    files: list[tuple[str, Any, str]] = []
    artifacts = (packet.get("untapped_replay") or {}).get("artifacts") or []
    if artifacts:
        files.append(
            (
                UNTAPPED_REPLAY_FILENAME,
                _untapped_artifacts_payload(packet),
                (
                    "Stored source-labeled Untapped replay evidence, including parsed games, corroboration, "
                    "and a lossless delta for matched replay detail."
                ),
            )
        )
    meta = packet.get("untapped_meta")
    if isinstance(meta, dict):
        files.append(
            (
                UNTAPPED_META_FILENAME,
                meta,
                "Current Untapped Standard BO1 tier/deck snapshot and matches.",
            )
        )
    removal = packet.get("removal_snapshot")
    if isinstance(removal, dict):
        files.append(
            (
                REMOVAL_SNAPSHOT_FILENAME,
                removal,
                "Compact Removal Radar snapshot for cards used in this game plus broader local and Untapped play-around context.",
            )
        )
    return files


def _arena_coaching_index(coaching: dict[str, Any]) -> dict[str, Any]:
    """Keep one canonical chatbot index in START-HERE; Arena remains raw evidence."""
    return {
        "schema": "replaycoach.coaching_index_refs.v1",
        "canonical_manifest_ref": f"{START_HERE_FILENAME}#/",
        "decision_windows_ref": f"{START_HERE_FILENAME}#/decision_windows",
        "decision_window_coverage_ref": f"{START_HERE_FILENAME}#/decision_window_coverage",
        "fidelity_index_ref": f"{START_HERE_FILENAME}#/fidelity_index",
        "claim_anchors_ref": f"{START_HERE_FILENAME}#/claim_anchors",
        "knowledge_timeline_ref": f"{START_HERE_FILENAME}#/knowledge_timeline",
        "interaction_anchors_ref": f"{START_HERE_FILENAME}#/interaction_anchors",
        "terminal_state_ref": f"{START_HERE_FILENAME}#/terminal_state",
        "card_rules_index_ref": f"{START_HERE_FILENAME}#/card_rules_index",
        "mechanic_watchlist_ref": f"{START_HERE_FILENAME}#/mechanic_watchlist",
        "index_coverage_ref": f"{START_HERE_FILENAME}#/index_coverage",
        "coach_claim_contract_ref": f"{START_HERE_FILENAME}#/coach_claim_contract",
        "verification_guardrails_ref": f"{START_HERE_FILENAME}#/verification_guardrails",
        "turn_index_ref": f"{START_HERE_FILENAME}#/turn_index",
        "final_board": coaching.get("final_board") or {},
    }


def _arena_replay_payload(packet: dict[str, Any]) -> dict[str, Any]:
    untapped_replay = packet.get("untapped_replay") or {}
    meta = packet.get("untapped_meta")
    removal = packet.get("removal_snapshot")
    return {
        "schema": "replaycoach.arena_evidence.v3",
        "packet_version": packet.get("packet_version"),
        "content_id": packet.get("content_id"),
        "created_at": packet.get("created_at"),
        "privacy": packet.get("privacy") or {},
        "provenance": packet.get("provenance") or {},
        "task": packet.get("task"),
        "instructions": packet.get("instructions") or [],
        "privacy_notes": packet.get("privacy_notes") or [],
        "import": packet.get("import") or {},
        "game": packet.get("game") or {},
        "local_game_detail": _encoded_game_detail(packet.get("local_game_detail") or {}),
        "coaching_evidence": _arena_coaching_index(packet.get("coaching_evidence") or {}),
        "evidence_files": {
            "untapped_replay": UNTAPPED_REPLAY_FILENAME if (untapped_replay.get("artifacts") or []) else None,
            "untapped_meta": UNTAPPED_META_FILENAME if isinstance(meta, dict) else None,
            "removal_snapshot": REMOVAL_SNAPSHOT_FILENAME if isinstance(removal, dict) else None,
        },
    }


def build_coach_packet(
    import_payload: dict[str, Any],
    game_detail: dict[str, Any],
    external_artifacts: list[dict[str, Any]],
    meta_snapshot: dict[str, Any] | None = None,
    removal_snapshot: dict[str, Any] | None = None,
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    original_game = game_detail.get("game") if isinstance(game_detail.get("game"), dict) else {}
    player_name = str(original_game.get("player_name") or "").strip()
    opponent_name = str(original_game.get("opponent_name") or "").strip()
    known_names = {
        name: role
        for name, role in ((player_name, "Player"), (opponent_name, "Opponent"))
        if name and name.casefold() not in {"player", "opponent", "redacted"}
    }
    safe_import = _sanitize_packet_value(import_payload, known_names)
    safe_detail = _sanitize_packet_value(game_detail, known_names)
    safe_artifacts = _sanitize_packet_value(external_artifacts, known_names)
    safe_meta = _sanitize_packet_value(meta_snapshot, known_names)
    safe_removal = _sanitize_packet_value(removal_snapshot, known_names)
    game = safe_detail.get("game", {})
    if isinstance(safe_removal, dict):
        safe_removal = {
            **safe_removal,
            "context_scope": {
                "selected_game_time": game.get("last_timestamp") or game.get("first_timestamp"),
                "analytics_as_of": safe_removal.get("generated_at"),
                "this_game_is_observed_evidence": True,
                "play_around_context_is_broader_sample": True,
                "note": (
                    "Only this_game/game_relevant_events describe the selected match. "
                    "Broader counts are contextual and may postdate it."
                ),
            },
        }
    local_game_detail = _packet_game_detail(safe_detail)
    untapped_replay = _untapped_replay_packet(safe_artifacts)
    outcome = _coaching_outcome(game)
    packet = {
        "packet_version": 5,
        "created_at": _stable_packet_timestamp(safe_import, game),
        "task": _packet_task(outcome),
        "instructions": _packet_instructions(outcome),
        "privacy_notes": [
            "Raw Arena log text is not included by default.",
            "API keys and third-party credentials are not included.",
            "Untapped replay evidence is included only as stored parsed/provenance data.",
        ],
        "import": {
            "import_id": safe_import.get("import_id"),
            "paths": safe_import.get("paths") or [],
            "entries": safe_import.get("entries"),
            "json_entries": safe_import.get("json_entries"),
            "detailed_logs": safe_import.get("detailed_logs"),
            "card_records": safe_import.get("card_records"),
            "source_archives": _source_archive_provenance(safe_import),
        },
        "game": game,
        "local_game_detail": local_game_detail,
        "coaching_evidence": _coaching_evidence(
            local_game_detail,
            untapped_replay,
            safe_meta,
            card_catalog=card_catalog,
        ),
        "untapped_replay": untapped_replay,
        "untapped_meta": safe_meta,
        "removal_snapshot": safe_removal,
    }
    privacy = _packet_privacy_scan(packet, known_names)
    if not privacy["safe"]:
        raise ValueError(f"Coach packet privacy validation failed: {privacy}")
    packet["privacy"] = privacy
    packet["content_id"] = _json_sha256(packet)
    packet["provenance"] = {
        "schema": "replaycoach.packet_provenance.v1",
        "content_id": packet["content_id"],
        "packet_version": packet["packet_version"],
        "source_archive_count": len(packet["import"].get("source_archives") or []),
        "parser_evidence_schema": (
            (local_game_detail.get("parser_evidence") or {}).get("schema")
            if isinstance(local_game_detail.get("parser_evidence"), dict)
            else None
        ),
    }
    return packet


def markdown_from_coach_packet(packet: dict[str, Any]) -> str:
    manifest = _start_here_manifest(packet)
    return _compact_json(manifest) + "\n"


def _start_here_manifest(packet: dict[str, Any]) -> dict[str, Any]:
    detail = packet.get("local_game_detail") or {}
    game = packet.get("game") or {}
    coaching = packet.get("coaching_evidence") or {}
    untapped_replay = packet.get("untapped_replay") or {}
    meta = packet.get("untapped_meta")
    removal = packet.get("removal_snapshot")
    removal_event_count = int((removal or {}).get("game_relevant_event_count") or 0) if isinstance(removal, dict) else 0
    removal_this_game_ref = _first_existing_reference(
        REMOVAL_SNAPSHOT_FILENAME,
        removal,
        ("this_game",),
        ("game_relevant_events",),
    )
    removal_play_around_ref = _first_existing_reference(
        REMOVAL_SNAPSHOT_FILENAME,
        removal,
        ("play_around_context",),
        ("top_cards_to_play_around",),
    )
    fidelity = coaching.get("fidelity_index") or _fidelity_index(detail)
    opponent_walls = coaching.get("opponent_evidence") or _opponent_evidence_walls(detail, untapped_replay, meta)
    outcome = _coaching_outcome(game)
    return {
        "schema": "replaycoach.start_here.v4",
        "packet_version": packet.get("packet_version"),
        "content_id": packet.get("content_id"),
        "privacy": packet.get("privacy") or {},
        "provenance": packet.get("provenance") or {},
        "outcome": outcome,
        "task": _start_here_task(outcome),
        "chatbot_command": _start_here_chatbot_command(outcome),
        "answer_skeleton": _answer_skeleton(outcome),
        "read_order": [
            {"file": START_HERE_FILENAME, "purpose": "routing manifest, fidelity index, and compact game index"},
            {
                "file": ARENA_REPLAY_FILENAME,
                "purpose": "exact parsed Arena log evidence with losslessly normalized snapshots",
            },
            {"file": REMOVAL_SNAPSHOT_FILENAME, "purpose": "compact removal/board-wipe context, if present"},
            {"file": UNTAPPED_REPLAY_FILENAME, "purpose": "replay-confirmed opponent/replay evidence, if present"},
            {"file": UNTAPPED_META_FILENAME, "purpose": "BO1 Standard matchup/meta context, if present"},
        ],
        "files": {
            "start_here": START_HERE_FILENAME,
            "arena_log_replay": ARENA_REPLAY_FILENAME,
            "removal_snapshot": REMOVAL_SNAPSHOT_FILENAME if isinstance(removal, dict) else None,
            "untapped_replay": UNTAPPED_REPLAY_FILENAME if (untapped_replay.get("artifacts") or []) else None,
            "untapped_meta": UNTAPPED_META_FILENAME if isinstance(meta, dict) else None,
        },
        "game": _game_manifest(game),
        "import": packet.get("import") or {},
        "evidence_quality": {
            "parser_evidence": detail.get("parser_evidence") or game.get("parser_evidence"),
            "log_stats": game.get("log_stats"),
            "coverage_limits": fidelity.get("coverage_limits") or [],
            "external_replay_artifact_count": untapped_replay.get("artifact_count", 0),
            "meta_snapshot_attached": isinstance(meta, dict),
            "removal_snapshot_attached": isinstance(removal, dict),
            "removal_game_relevant_event_count": removal_event_count,
            "card_name_quality": fidelity.get("card_name_quality"),
        },
        "fidelity_index": fidelity,
        "claim_anchors": coaching.get("claim_anchors") or {},
        "knowledge_timeline": coaching.get("knowledge_timeline") or [],
        "interaction_anchors": coaching.get("interaction_anchors") or [],
        "terminal_state": coaching.get("terminal_state") or {},
        "card_rules_index": coaching.get("card_rules_index") or [],
        "mechanic_watchlist": coaching.get("mechanic_watchlist") or [],
        "index_coverage": coaching.get("index_coverage") or {},
        "coach_claim_contract": _coach_claim_contract(),
        "verification_guardrails": _verification_guardrails(),
        "decision_windows": coaching.get("decision_windows") or [],
        "decision_window_coverage": coaching.get("decision_window_coverage") or {},
        "removal": _removal_manifest(removal),
        "player_deck": _deck_manifest(detail.get("deck")),
        "opponent": opponent_walls,
        "matchup": coaching.get("matchup_one_pager") or _matchup_one_pager(detail, untapped_replay, meta),
        "turn_index": _turn_index_manifest(detail),
        "reference_index": {
            "full_timeline": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline",
            "full_snapshots": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots",
            "snapshot_states": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshot_states",
            "snapshot_card_catalog": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshot_card_catalog",
            "snapshot_card_states": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshot_card_states",
            "snapshot_encoding": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshot_encoding",
            "coaching_evidence": f"{START_HERE_FILENAME}#/",
            "fidelity_index": f"{START_HERE_FILENAME}#/fidelity_index",
            "claim_anchors": f"{START_HERE_FILENAME}#/claim_anchors",
            "knowledge_timeline": f"{START_HERE_FILENAME}#/knowledge_timeline",
            "interaction_anchors": f"{START_HERE_FILENAME}#/interaction_anchors",
            "terminal_state": f"{START_HERE_FILENAME}#/terminal_state",
            "card_rules_index": f"{START_HERE_FILENAME}#/card_rules_index",
            "mechanic_watchlist": f"{START_HERE_FILENAME}#/mechanic_watchlist",
            "index_coverage": f"{START_HERE_FILENAME}#/index_coverage",
            "coach_claim_contract": f"{START_HERE_FILENAME}#/coach_claim_contract",
            "verification_guardrails": f"{START_HERE_FILENAME}#/verification_guardrails",
            "removal_snapshot": f"{REMOVAL_SNAPSHOT_FILENAME}#/" if isinstance(removal, dict) else None,
            "removal_this_game": removal_this_game_ref if removal_event_count else None,
            "removal_play_around": removal_play_around_ref,
            "untapped_replay": f"{UNTAPPED_REPLAY_FILENAME}#/" if (untapped_replay.get("artifacts") or []) else None,
            "untapped_meta": f"{UNTAPPED_META_FILENAME}#/" if isinstance(meta, dict) else None,
        },
    }


def _coaching_outcome(game: dict[str, Any] | None) -> str:
    result = str((game or {}).get("result") or "").strip().lower()
    if result == "won":
        return "won"
    if result == "lost":
        return "lost"
    return "unknown"


def _packet_task(outcome: str) -> str:
    if outcome == "won":
        return "Analyze this ranked BO1 Standard MTG Arena win and coach the player."
    if outcome == "lost":
        return "Analyze this ranked BO1 Standard MTG Arena loss and coach the player."
    return "Analyze this ranked BO1 Standard MTG Arena game and coach the player."


def _packet_instructions(outcome: str) -> list[str]:
    shared = [
        "Use observed facts as facts and label interpretation separately.",
        "Do not present inferred opponent cards as observed.",
        "Use Untapped replay evidence only where untapped-replay.json or the untapped_replay section says it was observed or parsed.",
        "Call out uncertainty when the log or replay evidence is incomplete.",
    ]
    if outcome == "won":
        return [
            *shared,
            "This game was a win — do not analyze it as a loss.",
            "Focus on what decided the game, lines that were close, and what to repeat or tighten next time.",
        ]
    if outcome == "lost":
        return [
            *shared,
            "This game was a loss — explain why the loss happened with evidence.",
            "Focus on actionable decisions, sequencing, role assignment, combat, mulligan, and closing-turn lessons.",
        ]
    return [
        *shared,
        "Result is unknown — do not invent a win or loss narrative.",
        "Focus on actionable decisions, sequencing, role assignment, combat, mulligan, and end-game lessons.",
    ]


def _start_here_task(outcome: str) -> str:
    if outcome == "won":
        return "Coach this ranked BO1 Standard MTG Arena win."
    if outcome == "lost":
        return "Coach this ranked BO1 Standard MTG Arena loss."
    return "Coach this ranked BO1 Standard MTG Arena game."


def _start_here_chatbot_command(outcome: str) -> str:
    shared_prefix = (
        "Use this manifest as the routing and verification layer; do not parse attachments linearly. "
        "Follow answer_skeleton and rank only the two to four decisions that most changed the player's chances. "
        "Use decision_window_coverage, decision_windows, and turn_index first. turn_index touches every recorded turn "
        "but samples events, and decision_windows sample high-signal decisions rather than every decision. If either "
        "reports omissions on a turn material to a conclusion, inspect its full_evidence_ref before making that claim. "
        "Use card_rules_index for exact indexed card text and mechanic_watchlist only as a compact math/timing alert. "
        "Check index_coverage and inspect an incomplete index's full_evidence_ref before a categorical claim. "
        "Use claim_anchors, knowledge_timeline, interaction_anchors, and terminal_state to verify opening state, public "
        "knowledge, cast/target/response/resolution order, and closing math. A response spell does not prove it changed "
        "the preceding spell. Honor decision_timing and never reverse an action already marked committed. "
        "Apply only the verification_guardrails relevant to claims you will actually make. Deeply simulate alternatives "
        "only for material best-line, main-mistake, lethal, stabilization, out, probability, or would-not-matter claims. "
        "Do not reconstruct snapshot tables or Untapped deltas unless a material claim remains unresolved by this manifest. "
        "Perform preflight_self_audit silently, then revise, narrow, or remove unsupported claims. Use evidence_refs only "
        "for internal source inspection. In the final answer identify moments naturally by turn, phase, card, and action; "
        "do not print filenames, JSON pointers, evidence_refs, or a citation appendix unless the user explicitly asks. "
    )
    shared_suffix = (
        "Include removal.this_game interactions only when they materially affect the result or a reusable lesson, "
        "including cast-only or countered non-effects. Treat play_around_context as broader BO1 context only - not "
        "cards proven in this game's hand. Never merge Arena-observed, Untapped-observed, and inferred/meta opponent "
        "cards. Honor opponent.corroboration_constraints and coverage_limits. Label interpretation separately from "
        "facts. Prioritize in-game coaching; do not drift into deckbuilding unless the user asks."
    )
    if outcome == "won":
        middle = (
            "This game is a win — do not coach it as a loss. "
            "Explain what happened, why the player won, which choices were high leverage, "
            "where the game was still close or risky, and what to repeat or improve next time. "
        )
    elif outcome == "lost":
        middle = (
            "Explain what happened, why the loss happened, which choices the evidence suggests are worth reviewing, "
            "and what to do differently next time. "
        )
    else:
        middle = (
            "Result is unknown — do not invent a win or loss. "
            "Explain what happened, which choices matter, and what to do next time. "
        )
    return shared_prefix + middle + shared_suffix


def _answer_skeleton(outcome: str = "lost") -> dict[str, Any]:
    shared_guidance = {
        "what_happened": "Give a two-to-four sentence turning-point recap, not a turn-by-turn transcript.",
        "key_decisions": (
            "Rank the two-to-four highest-leverage decisions. For each, state the recorded choice, a verified alternative, "
            "why it changes the position, and confidence. Do not discuss low-impact windows for completeness."
        ),
        "removal_interactions": (
            "Include only interactions material to the result or a reusable lesson; integrate them into key_decisions "
            "unless a separate section is clearer."
        ),
        "next_time": "Give concise, actionable in-game habits from the reviewed decisions and matchup context.",
        "uncertainty": (
            "State only uncertainty that materially limits a conclusion, preferably beside that conclusion rather than "
            "as a generic coverage dump."
        ),
    }
    if outcome == "won":
        return {
            "required_sections": [
                "what_happened",
                "why_won",
                "key_decisions",
                "next_time",
            ],
            "optional_sections": ["close_calls_or_risks", "removal_interactions", "uncertainty"],
            "section_guidance": {
                **shared_guidance,
                "why_won": "Explain the main causal reasons for the win; separate interpretation from recorded facts.",
                "close_calls_or_risks": "Lines that were still close, inefficient, or could have lost under small changes.",
            },
            "uncertainty_rules": _shared_uncertainty_rules(),
        }
    if outcome == "unknown":
        return {
            "required_sections": [
                "what_happened",
                "key_decisions",
                "next_time",
            ],
            "optional_sections": ["removal_interactions", "uncertainty"],
            "section_guidance": {
                **shared_guidance,
            },
            "uncertainty_rules": _shared_uncertainty_rules(),
        }
    return {
        "required_sections": [
            "what_happened",
            "why_lost",
            "key_decisions",
            "next_time",
        ],
        "optional_sections": ["removal_interactions", "uncertainty"],
        "section_guidance": {
            **shared_guidance,
            "why_lost": "Give an evidence-grounded causal explanation; separate interpretation from recorded facts.",
        },
        "uncertainty_rules": _shared_uncertainty_rules(),
    }


def _shared_uncertainty_rules() -> list[str]:
    return [
        "Never invent combat options, opponent hand, or mana posture when coverage_limits say they were not logged.",
        "Never treat play_around_context or meta lists as cards the opponent had this game unless this_game evidence shows them.",
        "Keep arena_observed, untapped_observed, and inferred_meta opponent lists separate.",
        "If opponent.corroboration_constraints are present, do not treat Untapped decks as confirmed for this match.",
        "Prefer resolved card names; do not invent names for card-grp / object placeholders.",
    ]


def _game_manifest(game: dict[str, Any]) -> dict[str, Any]:
    return {
        "match_id": game.get("match_id"),
        "result": game.get("result"),
        "queue": game.get("queue") or game.get("event_id"),
        "turns": game.get("max_turn"),
        "ranked_bo1_standard_candidate": game.get("ranked_bo1_standard_candidate"),
        "player_seat_id": game.get("player_seat_id"),
        "opponent_seat_id": game.get("opponent_seat_id"),
        "first_timestamp": game.get("first_timestamp"),
        "last_timestamp": game.get("last_timestamp"),
    }


def _deck_manifest(deck: Any) -> list[dict[str, Any]]:
    result = []
    for entry in deck or []:
        if not isinstance(entry, dict):
            continue
        name = _clean_card_name(entry.get("card_name") or entry.get("label"))
        if not name:
            continue
        result.append(
            _drop_empty(
                {
                    "count": entry.get("count"),
                    "name": name,
                    "mana_cost": entry.get("mana_cost"),
                    "mana_value": entry.get("mana_value"),
                    "type_line": entry.get("card_type_line"),
                    "colors": entry.get("colors"),
                }
            )
        )
    return result


def _untapped_summary_manifest(untapped_replay: dict[str, Any]) -> list[dict[str, Any]]:
    summaries = []
    for artifact in untapped_replay.get("summary") or []:
        if not isinstance(artifact, dict):
            continue
        summary = artifact.get("summary") if isinstance(artifact.get("summary"), dict) else {}
        corroboration = artifact.get("corroboration") if isinstance(artifact.get("corroboration"), dict) else {}
        summaries.append(
            _drop_empty(
                {
                    "source_type": artifact.get("source_type"),
                    "source_url": artifact.get("source_url"),
                    "confidence": artifact.get("confidence"),
                    "deck_names": summary.get("deck_names"),
                    "deck_count": summary.get("deck_count"),
                    "corroboration_status": corroboration.get("status"),
                    "corroboration_notes": corroboration.get("notes"),
                }
            )
        )
    return summaries


def _compact_meta_match(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    overlap_cards = [str(name) for name in (item.get("overlap_cards") or []) if name]
    return _drop_empty(
        {
            "name": item.get("name") or item.get("archetype") or item.get("deck_name"),
            "score": item.get("score") or item.get("overlap") or item.get("confidence"),
            "overlap_count": item.get("overlap_count") or len(overlap_cards),
            "overlap_cards": overlap_cards[:8],
            "overlap_cards_omitted": max(0, len(overlap_cards) - 8),
            "meta_share": item.get("meta_share") or item.get("metagame_share"),
            "source": item.get("source"),
        }
    )


def _compact_meta_archetype(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    key_cards = []
    for card in item.get("key_cards") or []:
        if isinstance(card, dict) and card.get("name"):
            key_cards.append(str(card["name"]))
        elif isinstance(card, str) and card:
            key_cards.append(card)
    return _drop_empty(
        {
            "name": item.get("name") or item.get("archetype"),
            "tier": item.get("tier"),
            "colors": item.get("colors") or [],
            "winrate": item.get("winrate"),
            "metagame_share": item.get("metagame_share") or item.get("meta_share"),
            "matches": item.get("matches"),
            "key_cards": key_cards[:6],
        }
    )


def _meta_matches_manifest(meta: Any) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return None
    matches = meta.get("matches") if isinstance(meta.get("matches"), dict) else {}
    summary = meta.get("summary") if isinstance(meta.get("summary"), dict) else {}
    top_archetypes = summary.get("top_archetypes") if isinstance(summary.get("top_archetypes"), list) else summary.get("tier_list")
    player_matches = [
        compact
        for compact in (_compact_meta_match(item) for item in (matches.get("player_deck_matches") or [])[:3])
        if compact
    ]
    opponent_matches = [
        compact
        for compact in (
            _compact_meta_match(item) for item in (matches.get("opponent_archetype_matches") or [])[:3]
        )
        if compact
    ]
    compact_top = [
        compact
        for compact in (_compact_meta_archetype(item) for item in (top_archetypes or [])[:3])
        if compact
    ] if isinstance(top_archetypes, list) else []
    return _drop_empty(
        {
            "source_name": meta.get("source_name"),
            "source_url": meta.get("source_url"),
            "captured_at": meta.get("captured_at"),
            "rank_scope_used": summary.get("rank_scope_used"),
            "player_deck_matches": player_matches,
            "opponent_archetype_matches": opponent_matches,
            "top_archetypes": compact_top,
            "full_meta_ref": f"{UNTAPPED_META_FILENAME}#/",
        }
    )


def _removal_manifest(removal: Any) -> dict[str, Any] | None:
    if not isinstance(removal, dict):
        return None
    # Always rebuild capped compact slices for START-HERE — even when removal_coach_packet_snapshot
    # already attached this_game / play_around_context (those may carry oracle_text, histograms, etc.).
    raw_this_game = removal.get("this_game") if isinstance(removal.get("this_game"), dict) else None
    raw_play_around = (
        removal.get("play_around_context") if isinstance(removal.get("play_around_context"), dict) else None
    )
    events_ref = _first_existing_reference(
        REMOVAL_SNAPSHOT_FILENAME,
        removal,
        ("this_game", "events"),
        ("game_relevant_events",),
    )
    cards_ref = _first_existing_reference(
        REMOVAL_SNAPSHOT_FILENAME,
        removal,
        ("this_game", "cards"),
        ("game_relevant_cards",),
    )
    top_cards_ref = _first_existing_reference(
        REMOVAL_SNAPSHOT_FILENAME,
        removal,
        ("play_around_context", "top_cards"),
        ("top_cards_to_play_around",),
    )
    raw_events = []
    if raw_this_game is not None:
        raw_events = [event for event in (raw_this_game.get("events") or []) if isinstance(event, dict)]
    if not raw_events:
        raw_events = [event for event in (removal.get("game_relevant_events") or []) if isinstance(event, dict)]
    event_count = int(
        (raw_this_game or {}).get("event_count")
        or removal.get("game_relevant_event_count")
        or len(raw_events)
        or 0
    )
    compact_events = [
        _compact_this_game_removal_event(event) for event in raw_events[:MAX_THIS_GAME_REMOVAL]
    ]
    this_game = {
        "source": (raw_this_game or {}).get("source") or "this_reviewed_game",
        "note": (raw_this_game or {}).get("note")
        or "Removal/interaction events observed in this reviewed game only.",
        "event_count": event_count,
        "events": compact_events,
        "omitted_event_count": max(0, event_count - len(compact_events)),
        "events_ref": events_ref,
    }

    raw_top: list[dict[str, Any]] = []
    if raw_play_around is not None:
        raw_top = [card for card in (raw_play_around.get("top_cards") or []) if isinstance(card, dict)]
    if not raw_top:
        raw_top = [card for card in (removal.get("top_cards_to_play_around") or []) if isinstance(card, dict)]
    cards = raw_top[:MAX_PLAY_AROUND_CARDS]
    compact_top = [
        row
        for row in (_compact_play_around_card(card) for card in cards)
        if row.get("name")
    ]
    play_around = {
        "source": (raw_play_around or {}).get("source") or "broader_ranked_bo1_context",
        "note": (raw_play_around or {}).get("note")
        or (
            "Broader stored local + Untapped BO1 context for play-around. "
            "Not proof these cards were in this game's opponent hand or deck."
        ),
        "top_cards": compact_top,
        "timing_notes": _timing_notes_from_cards(cards),
        "top_cards_ref": top_cards_ref,
    }
    return _drop_empty(
        {
            "ready": removal.get("ready"),
            "game_relevant_event_count": removal.get("game_relevant_event_count"),
            "omitted_game_relevant_event_count": removal.get("omitted_game_relevant_event_count"),
            "summary": removal.get("summary"),
            "this_game": this_game,
            "play_around_context": play_around,
            "interpretation_note": removal.get("interpretation_note")
            or (
                "Use this_game for interactions seen in this reviewed game. "
                "Use play_around_context only as broader BO1 play-around context."
            ),
            "game_relevant_events_ref": events_ref,
            "game_relevant_cards_ref": cards_ref,
            "top_cards_to_play_around_ref": top_cards_ref,
        }
    )


def _compact_this_game_removal_event(event: dict[str, Any]) -> dict[str, Any]:
    effect = event.get("effect_evidence") if isinstance(event.get("effect_evidence"), dict) else {}
    outcome = event.get("effect_outcome") or _effect_outcome_label(
        effect_confirmed=event.get("effect_confirmed"),
        evidence_tier=event.get("evidence_tier"),
        effect_evidence=effect,
    )
    affected = event.get("affected_cards") or []
    named_affected = []
    for item in affected[:6]:
        if isinstance(item, dict):
            name = _prefer_card_name(item.get("card_name") or item.get("name"))
            if name:
                named_affected.append(name)
    return _drop_empty(
        {
            "turn": event.get("turn"),
            "actor": event.get("actor"),
            "card_name": _prefer_card_name(event.get("card_name")),
            "group": event.get("card_group") or event.get("group"),
            "event_kind": event.get("event_kind"),
            "effect_outcome": outcome,
            "effect_confirmed": event.get("effect_confirmed"),
            "target_text": event.get("target_text"),
            "affected_names": named_affected,
            "mode_text": event.get("mode_text"),
            "summary": event.get("summary"),
            "entry_index": event.get("entry_index"),
        }
    )


def _compact_play_around_card(card: dict[str, Any]) -> dict[str, Any]:
    had_access = card.get("had_access") if isinstance(card.get("had_access"), dict) else None
    cast = card.get("cast") if isinstance(card.get("cast"), dict) else None
    return _drop_empty(
        {
            "name": _prefer_card_name(card.get("name")),
            "group": card.get("group"),
            "mana_value": card.get("mana_value"),
            "uses": card.get("uses"),
            "opponent_uses": card.get("opponent_uses"),
            "first_respect_turn": card.get("first_respect_turn"),
            "observed_turn_range": card.get("observed_turn_range"),
            "had_access": had_access,
            "cast": cast,
            "meta_deck_count": card.get("meta_deck_count"),
        }
    )


def _timing_notes_from_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    for card in cards:
        if len(notes) >= MAX_TIMING_NOTES:
            break
        name = _prefer_card_name(card.get("name"))
        if not name:
            continue
        turn_range = card.get("observed_turn_range") if isinstance(card.get("observed_turn_range"), dict) else {}
        had_access = card.get("had_access") if isinstance(card.get("had_access"), dict) else {}
        cast = card.get("cast") if isinstance(card.get("cast"), dict) else {}
        note = _drop_empty(
            {
                "name": name,
                "first_respect_turn": card.get("first_respect_turn"),
                "observed_turn_range": turn_range.get("label") or turn_range,
                "had_access_total": had_access.get("total"),
                "cast_total": cast.get("total") if cast else card.get("uses"),
                "meta_deck_count": card.get("meta_deck_count"),
                "note": (
                    "had_access is deck/meta presence; cast is observed uses. "
                    "Do not treat had_access as a cast this game."
                ),
            }
        )
        if (
            note.get("first_respect_turn") is not None
            or note.get("observed_turn_range")
            or note.get("cast_total") is not None
            or note.get("had_access_total") is not None
        ):
            notes.append(note)
    return notes


def _effect_outcome_label(
    *,
    effect_confirmed: Any,
    evidence_tier: Any,
    effect_evidence: dict[str, Any],
) -> str:
    confirmation = str(effect_evidence.get("confirmation") or "")
    if effect_evidence.get("source_countered") or effect_evidence.get("non_effect") or confirmation == "source_spell_countered":
        return "source_spell_countered_non_effect"
    if effect_confirmed:
        return "confirmed_effect"
    if str(evidence_tier or "") == "confirmed_cast" or confirmation == "cast_only":
        return "confirmed_cast_only"
    return str(evidence_tier or confirmation or "unknown")


def _turn_index_manifest(
    game_detail: dict[str, Any],
    max_events_per_turn: int = MAX_TURN_INDEX_EVENTS,
) -> list[dict[str, Any]]:
    events = [event for event in game_detail.get("reduced_timeline") or [] if isinstance(event, dict)]
    snapshots = [snapshot for snapshot in game_detail.get("snapshots") or [] if isinstance(snapshot, dict)]
    events_by_turn: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, event in enumerate(events):
        key = str(event.get("turn")) if event.get("turn") is not None else "unknown"
        events_by_turn.setdefault(key, []).append((index, event))

    turns = sorted(set(events_by_turn) | {str(snapshot.get("turn")) for snapshot in snapshots if snapshot.get("turn") is not None}, key=_turn_sort_key)
    result = []
    for key in turns:
        turn = None if key == "unknown" else int(key)
        turn_snapshots = [snapshot for snapshot in snapshots if (snapshot.get("turn") if snapshot.get("turn") is not None else None) == turn]
        turn_events = events_by_turn.get(key, [])
        selected_events = _select_turn_events(turn_events, max_events_per_turn)
        first_timeline_index = turn_events[0][0] if turn_events else None
        last_timeline_index = turn_events[-1][0] if turn_events else None
        compact_events = [
            _event_manifest(index, event)
            for index, event in selected_events
        ]
        result.append(
            _drop_empty(
                {
                    "turn": turn,
                    "event_count": len(turn_events),
                    "omitted_event_count": max(0, len(turn_events) - len(compact_events)),
                    "event_selection": "salience_across_turn",
                    "timeline_index_range": (
                        {"start": first_timeline_index, "end": last_timeline_index}
                        if first_timeline_index is not None
                        else None
                    ),
                    "first_event_ref": (
                        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{first_timeline_index}"
                        if first_timeline_index is not None
                        else None
                    ),
                    "last_event_ref": (
                        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{last_timeline_index}"
                        if last_timeline_index is not None
                        else None
                    ),
                    "full_evidence_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline",
                    "omission_rule": (
                        "Sample only; inspect full_evidence_ref within timeline_index_range before a categorical claim "
                        "about this turn."
                        if len(turn_events) > len(compact_events)
                        else "Every reduced event on this turn is indexed."
                    ),
                    "snapshot_count": len(turn_snapshots),
                    "snapshot_refs": _turn_snapshot_refs(turn_snapshots),
                    "visible_state_end": _snapshot_manifest(turn_snapshots[-1], game_detail) if turn_snapshots else None,
                    "events": compact_events,
                }
            )
        )
    return result


def _is_low_value_protocol_event(event: dict[str, Any]) -> bool:
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    source = str(details.get("source") or "")
    return (
        str(event.get("kind") or "") == "player_choice"
        and source in {
            "ClientMessageType_PerformAutoTapActionsResp",
            "ClientMessageType_PerformAutoTapActionsRequest",
        }
    )


def _turn_event_score(event: dict[str, Any]) -> int:
    if _is_low_value_protocol_event(event):
        return -100
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    package = details.get("decision_package") if isinstance(details.get("decision_package"), dict) else {}
    text = " ".join(
        str(value or "")
        for value in (event.get("kind"), event.get("summary"), package.get("kind"))
    ).lower()
    score = 10
    priorities = (
        ("damage_assignment", 150),
        ("block", 145),
        ("attack", 140),
        ("mulligan", 135),
        ("target", 130),
        ("player_choice", 125),
        ("choice", 120),
        ("counter", 115),
        ("destroy", 110),
        ("exile", 105),
        ("castspell", 100),
        ("zone_transfer", 90),
        ("payment", 80),
        ("available_actions", 30),
        ("action_prompt", 25),
    )
    for marker, value in priorities:
        if marker in text:
            score = max(score, value)
    if package.get("chosen"):
        score += 20
    if event.get("card_name"):
        score += 8
    return score


def _select_turn_events(
    turn_events: list[tuple[int, dict[str, Any]]],
    limit: int,
) -> list[tuple[int, dict[str, Any]]]:
    if len(turn_events) <= limit:
        return turn_events
    ranked = sorted(
        turn_events,
        key=lambda item: (_turn_event_score(item[1]), item[0]),
        reverse=True,
    )[:limit]
    return sorted(ranked, key=lambda item: item[0])


def _event_manifest(timeline_index: int, event: dict[str, Any]) -> dict[str, Any]:
    return _drop_empty(
        {
            "timeline_index": timeline_index,
            "entry_index": event.get("entry_index"),
            "turn": event.get("turn"),
            "phase": event.get("phase"),
            "step": event.get("step"),
            "actor": event.get("actor_label") or event.get("actor") or event.get("actor_seat"),
            "kind": event.get("kind"),
            "card_name": event.get("card_name"),
            "summary": event.get("summary"),
            "details": _index_event_details(event.get("details")),
            "evidence_refs": [f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"],
        }
    )


def _index_event_details(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    keep: dict[str, Any] = {}
    package = value.get("decision_package")
    if isinstance(package, dict):
        keep["decision_package"] = _compact_decision_package(package, value)
    chain = value.get("resolution_chain")
    if isinstance(chain, dict):
        keep["resolution_chain"] = _drop_empty(
            {
                "card_name": _prefer_card_name(chain.get("card_name")),
                "outcome": chain.get("outcome"),
                "targets": (chain.get("targets") or [])[:4],
                "links": (chain.get("links") or [])[:3],
            }
        )
    for key in (
        "target_text",
        "targets",
        "damage_assignment",
        "damage_assignments",
        "affected_cards",
        "effect_outcome",
        "from_zone",
        "to_zone",
        "mode_text",
    ):
        item = value.get(key)
        if item not in (None, [], {}):
            keep[key] = _compact_event_details(item, max_list_items=6)
    return keep


def _turn_snapshot_refs(snapshots: list[dict[str, Any]]) -> list[str]:
    indexed = [snapshot for snapshot in snapshots if snapshot.get("index") is not None]
    if not indexed:
        return []
    boundary = [indexed[0]] if len(indexed) == 1 else [indexed[0], indexed[-1]]
    return [
        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{snapshot.get('index')}"
        for snapshot in boundary
    ]


def _snapshot_manifest(snapshot: dict[str, Any], game_detail: dict[str, Any]) -> dict[str, Any]:
    game = game_detail.get("game") or {}
    battlefield = snapshot.get("battlefield")
    return _drop_empty(
        {
            "snapshot_index": snapshot.get("index"),
            "entry_index": snapshot.get("entry_index"),
            "phase": snapshot.get("phase"),
            "step": snapshot.get("step"),
            "active_player": _seat_role(snapshot.get("active_player"), game_detail),
            "life_totals": _seat_map(snapshot.get("life_totals"), game),
            "hand_counts": _seat_map(snapshot.get("hand_counts"), game),
            "known_hands": _zone_card_summary(snapshot.get("known_hands"), game),
            "battlefield": _zone_card_summary(battlefield, game),
            "visible_mana_sources": _visible_mana_sources(battlefield, game),
            "graveyards": _zone_card_summary(snapshot.get("graveyards"), game),
            "stack": _card_summary_list(snapshot.get("stack")),
            "exile": _card_summary_list(snapshot.get("exile")),
            "evidence_refs": [f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{snapshot.get('index')}"],
        }
    )


def _zone_card_summary(value: Any, game: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for seat, cards in value.items():
        label = "Player" if str(seat) == str(game.get("player_seat_id")) else "Opponent" if str(seat) == str(game.get("opponent_seat_id")) else f"Seat {seat}"
        result[label] = _card_summary_list(cards)
    return {key: cards for key, cards in result.items() if cards}


def _card_summary_list(cards: Any) -> list[dict[str, Any]]:
    result = []
    for card in cards or []:
        if isinstance(card, dict):
            summary = _card_summary(card)
            if summary:
                result.append(summary)
    return result


def _card_summary(card: dict[str, Any]) -> dict[str, Any]:
    name = _clean_card_name(card.get("card_name") or card.get("label"))
    if not name:
        return {}
    return _drop_empty(
        {
            "name": name,
            "mana_cost": card.get("mana_cost"),
            "mana_value": card.get("mana_value"),
            "type_line": card.get("card_type_line"),
            "power": card.get("power"),
            "toughness": card.get("toughness"),
            "damage_marked": card.get("damage_marked"),
            "tapped": card.get("is_tapped") if card.get("is_tapped") is not None else card.get("tapped"),
            "attack_target_id": card.get("attack_target_id"),
            "blocked_by": card.get("blocked_by") or card.get("blockers"),
            "blocking": card.get("blocking") or card.get("attackers"),
            "damage_assigned": card.get("damage_assigned"),
            "damage_assignment_amount": card.get("damage_assignment_amount"),
            "damage_assignments": card.get("damage_assignments"),
        }
    )


def _visible_mana_sources(value: Any, game: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for seat, cards in value.items():
        sources = []
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            type_line = str(card.get("card_type_line") or "")
            oracle_text = str(card.get("oracle_text") or "")
            if "land" in type_line.lower() or "add {" in oracle_text.lower() or "add one mana" in oracle_text.lower():
                summary = _card_summary(card)
                if summary:
                    sources.append(summary)
        if sources:
            label = "Player" if str(seat) == str(game.get("player_seat_id")) else "Opponent" if str(seat) == str(game.get("opponent_seat_id")) else f"Seat {seat}"
            result[label] = sources
    return result


def _drop_empty(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: item
        for key, item in value.items()
        if item not in (None, [], {})
    }


def _untapped_replay_packet(external_artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    summaries = []
    for artifact in external_artifacts:
        if not isinstance(artifact, dict):
            continue
        parsed = artifact.get("parsed_payload") if isinstance(artifact.get("parsed_payload"), dict) else {}
        summaries.append(
            {
                "source_type": artifact.get("source_type"),
                "source_url": artifact.get("source_url"),
                "confidence": artifact.get("confidence"),
                "captured_at": artifact.get("captured_at"),
                "summary": parsed.get("summary") if isinstance(parsed, dict) else None,
                "corroboration": parsed.get("corroboration") if isinstance(parsed, dict) else None,
                "comparison": parsed.get("comparison") if isinstance(parsed, dict) else None,
            }
        )
    return {
        "artifact_count": len(external_artifacts),
        "summary": summaries,
        "artifacts": external_artifacts,
    }


def _coaching_evidence(
    game_detail: dict[str, Any],
    untapped_replay: dict[str, Any],
    meta_snapshot: dict[str, Any] | None,
    *,
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    decision_windows, decision_coverage = _decision_windows_with_coverage(game_detail)
    fidelity = _fidelity_index(game_detail)
    opponent_evidence = _opponent_evidence_walls(game_detail, untapped_replay, meta_snapshot)
    claim_anchors = _claim_anchors(game_detail)
    knowledge_timeline = _knowledge_timeline(game_detail)
    interaction_anchors = _interaction_anchors(game_detail)
    card_rules_index = _card_rules_index(game_detail, card_catalog=card_catalog)
    mechanic_watchlist = _mechanic_watchlist(card_rules_index)
    return {
        "decision_windows": decision_windows,
        "decision_window_coverage": decision_coverage,
        "fidelity_index": fidelity,
        "claim_anchors": claim_anchors,
        "knowledge_timeline": knowledge_timeline,
        "interaction_anchors": interaction_anchors,
        "terminal_state": _terminal_state_anchor(game_detail),
        "card_rules_index": card_rules_index,
        "mechanic_watchlist": mechanic_watchlist,
        "index_coverage": _compact_index_coverage(
            game_detail,
            claim_anchors=claim_anchors,
            knowledge_timeline=knowledge_timeline,
            interaction_anchors=interaction_anchors,
            card_rules_index=card_rules_index,
            mechanic_watchlist=mechanic_watchlist,
            card_catalog=card_catalog,
        ),
        "opponent_evidence": opponent_evidence,
        "matchup_one_pager": _matchup_one_pager(game_detail, untapped_replay, meta_snapshot),
        "final_board": _final_board_summary(game_detail),
    }


def _claim_anchors(game_detail: dict[str, Any]) -> dict[str, Any]:
    """Small exact-reference map for claims models commonly cite imprecisely."""
    game = game_detail.get("game") if isinstance(game_detail.get("game"), dict) else {}
    player_seat = str(game.get("player_seat_id") or "")
    opponent_seat = str(game.get("opponent_seat_id") or "")
    snapshots = [item for item in game_detail.get("snapshots") or [] if isinstance(item, dict)]
    events = [item for item in game_detail.get("reduced_timeline") or [] if isinstance(item, dict)]

    opening_candidates: list[tuple[int, dict[str, Any], list[dict[str, Any]]]] = []
    for array_index, snapshot in enumerate(snapshots):
        if snapshot.get("turn") is not None:
            continue
        hands = snapshot.get("known_hands") if isinstance(snapshot.get("known_hands"), dict) else {}
        cards = next(
            (items for seat, items in hands.items() if str(seat) == player_seat and isinstance(items, list)),
            [],
        )
        if cards:
            opening_candidates.append((array_index, snapshot, cards))
    opening = None
    opening_sequence = []
    if opening_candidates:
        array_index, snapshot, cards = max(
            opening_candidates,
            key=lambda item: (len(item[2]), -int(item[1].get("index") or item[0])),
        )
        opening = {
            "cards": _card_names(cards),
            "card_count": len(cards),
            "snapshot_index": snapshot.get("index", array_index),
            "role": "first_complete_recorded_hand",
            "evidence_refs": [f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{array_index}"],
        }
        seen_opening_states: set[tuple[str, ...]] = set()
        for candidate_index, candidate_snapshot, candidate_cards in sorted(
            opening_candidates, key=lambda item: item[0]
        ):
            names = _card_names(candidate_cards)
            identity = tuple(sorted(name.casefold() for name in names))
            if identity in seen_opening_states:
                continue
            seen_opening_states.add(identity)
            opening_sequence.append(
                {
                    "cards": names,
                    "card_count": len(candidate_cards),
                    "snapshot_index": candidate_snapshot.get("index", candidate_index),
                    "sequence_role": (
                        "first_recorded_hand" if not opening_sequence else "later_pregame_hand_state"
                    ),
                    "evidence_refs": [
                        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{candidate_index}"
                    ],
                }
            )

    def life_at(snapshot: dict[str, Any], seat: str) -> int | None:
        totals = snapshot.get("life_totals") if isinstance(snapshot.get("life_totals"), dict) else {}
        for key, value in totals.items():
            if str(key) == seat and isinstance(value, int):
                return value
        return None

    life_rows = []
    for array_index, snapshot in enumerate(snapshots):
        life_rows.append(
            (
                array_index,
                snapshot,
                life_at(snapshot, player_seat),
                life_at(snapshot, opponent_seat),
            )
        )

    life_extrema: dict[str, Any] = {}
    player_rows = [row for row in life_rows if row[2] is not None]
    opponent_rows = [row for row in life_rows if row[3] is not None]
    if player_rows:
        peak = max(player_rows, key=lambda row: (int(row[2]), -row[0]))
        life_extrema["player_peak"] = {
            "life": peak[2],
            "turn": peak[1].get("turn"),
            "evidence_refs": [f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{peak[0]}"],
        }
    if opponent_rows:
        low = min(opponent_rows, key=lambda row: (int(row[3]), row[0]))
        life_extrema["opponent_low"] = {
            "life": low[3],
            "turn": low[1].get("turn"),
            "evidence_refs": [f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{low[0]}"],
        }

    token_events = []
    payment_events = []
    result_events = []
    for timeline_index, event in enumerate(events):
        kind = str(event.get("kind") or "")
        summary = str(event.get("summary") or "")
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        evidence_refs = [f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"]
        if kind == "token_created" and len(token_events) < MAX_TOKEN_CLAIM_ANCHORS:
            token_events.append(
                _drop_empty(
                    {
                        "turn": event.get("turn"),
                        "name": _prefer_card_name(event.get("card_name")),
                        "summary": _prefer_named_text(summary),
                        "evidence_refs": evidence_refs,
                    }
                )
            )
        mana_cost = details.get("mana_cost") if isinstance(details.get("mana_cost"), dict) else {}
        cost_text = mana_cost.get("text") if isinstance(mana_cost.get("text"), str) else None
        if (
            (kind == "payment_options" or cost_text)
            and cost_text
            and len(payment_events) < MAX_PAYMENT_CLAIM_ANCHORS
        ):
            package = details.get("decision_package") if isinstance(details.get("decision_package"), dict) else {}
            board = package.get("board_context") if isinstance(package.get("board_context"), dict) else {}
            payment_events.append(
                _drop_empty(
                    {
                        "turn": event.get("turn"),
                        "cost": cost_text,
                        "stack_top": board.get("stack_top") or [],
                        "summary": _prefer_named_text(summary),
                        "evidence_refs": evidence_refs,
                    }
                )
            )
        lower = summary.lower()
        if kind == "result" or "conceded" in lower or "game result" in lower:
            result_events.append(
                _drop_empty(
                    {
                        "turn": event.get("turn"),
                        "kind": kind,
                        "summary": _prefer_named_text(summary),
                        "evidence_refs": evidence_refs,
                    }
                )
            )

    return _drop_empty(
        {
            "opening_hand": opening,
            "opening_hand_sequence": opening_sequence,
            "opening_hand_rule": (
                "Use opening_hand_sequence to distinguish the original hand, redraw, and post-bottom states. "
                "Do not call an earlier hand unavailable when it is listed, and never invent a retained or "
                "replacement card to force a seven-card keep."
                if opening_sequence
                else None
            ),
            "life_extrema": life_extrema,
            "token_creation": token_events,
            "payments": payment_events,
            "result": result_events[-3:],
        }
    )


def _index_coverage_record(
    *,
    total: int,
    selected: int,
    limit: int,
    full_evidence_ref: str,
) -> dict[str, Any]:
    omitted = max(0, total - selected)
    return {
        "candidate_count": total,
        "selected_count": selected,
        "omitted_count": omitted,
        "selection_limit": limit,
        "complete": omitted == 0,
        "full_evidence_ref": full_evidence_ref,
        "omission_rule": (
            "Compact index is incomplete; scan the full referenced evidence before making a categorical claim."
            if omitted
            else "Compact index covers every detected candidate."
        ),
    }


def _compact_index_coverage(
    game_detail: dict[str, Any],
    *,
    claim_anchors: dict[str, Any],
    knowledge_timeline: list[dict[str, Any]],
    interaction_anchors: list[dict[str, Any]],
    card_rules_index: list[dict[str, Any]],
    mechanic_watchlist: list[dict[str, Any]],
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    """Declare every compact-index omission so compression cannot silently become evidence loss."""
    timeline = [event for event in game_detail.get("reduced_timeline") or [] if isinstance(event, dict)]
    game = game_detail.get("game") if isinstance(game_detail.get("game"), dict) else {}
    opponent_seat = str(game.get("opponent_seat_id") or "")
    public_names: set[str] = set()
    interaction_count = 0
    token_count = 0
    payment_count = 0
    for event in timeline:
        name = _prefer_card_name(event.get("card_name")) or _event_source_card_name(event)
        kind = str(event.get("kind") or "")
        kind_lower = kind.lower()
        if (
            str(event.get("actor_seat") or "") == opponent_seat
            and name
            and _is_public_opponent_observation(event)
        ):
            public_names.add(name.casefold())
        if name and ("castspell" in kind_lower or "copy" in kind_lower):
            interaction_count += 1
        if kind == "token_created":
            token_count += 1
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        mana_cost = details.get("mana_cost") if isinstance(details.get("mana_cost"), dict) else {}
        cost_text = mana_cost.get("text") if isinstance(mana_cost.get("text"), str) else None
        if (kind == "payment_options" or cost_text) and cost_text:
            payment_count += 1

    card_facts = _card_fact_index(game_detail, card_catalog=card_catalog)
    mechanic_count = sum(
        1
        for card in card_facts.values()
        if str(card.get("oracle_text") or "").strip()
        and any(
            keyword in str(card.get("oracle_text") or "").lower()
            for keyword in _MECHANIC_KEYWORDS
        )
    )
    timeline_ref = f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline"
    detail_ref = f"{ARENA_REPLAY_FILENAME}#/local_game_detail"
    basic_lands = {"plains", "island", "swamp", "mountain", "forest", "wastes"}
    missing_rules = sorted(
        str(card.get("name"))
        for card in card_facts.values()
        if card.get("name")
        and not str(card.get("oracle_text") or "").strip()
        and "token" not in str(card.get("card_type_line") or "").lower()
        and str(card.get("name") or "").casefold() not in basic_lands
    )
    missing_token_rules = sorted(
        str(card.get("name"))
        for card in card_facts.values()
        if card.get("name")
        and not str(card.get("oracle_text") or "").strip()
        and "token" in str(card.get("card_type_line") or "").lower()
    )
    return {
        "knowledge_timeline": _index_coverage_record(
            total=len(public_names),
            selected=len(knowledge_timeline),
            limit=MAX_OPPONENT_CARDS,
            full_evidence_ref=timeline_ref,
        ),
        "interaction_anchors": _index_coverage_record(
            total=interaction_count,
            selected=len(interaction_anchors),
            limit=MAX_INTERACTION_ANCHORS,
            full_evidence_ref=timeline_ref,
        ),
        "card_rules_index": {
            **_index_coverage_record(
                total=len(card_rules_index),
                selected=len(card_rules_index),
                limit=len(card_rules_index),
                full_evidence_ref=detail_ref,
            ),
            "scope": "every distinct card with exact available rules text",
        },
        "mechanic_watchlist": {
            **_index_coverage_record(
                total=mechanic_count,
                selected=len(mechanic_watchlist),
                limit=MAX_MECHANIC_WATCHLIST,
                full_evidence_ref=detail_ref,
            ),
            "scope": "math/timing alerts only; use card_rules_index for complete exact card text",
        },
        "claim_token_creation": _index_coverage_record(
            total=token_count,
            selected=len(claim_anchors.get("token_creation") or []),
            limit=MAX_TOKEN_CLAIM_ANCHORS,
            full_evidence_ref=timeline_ref,
        ),
        "claim_payments": _index_coverage_record(
            total=payment_count,
            selected=len(claim_anchors.get("payments") or []),
            limit=MAX_PAYMENT_CLAIM_ANCHORS,
            full_evidence_ref=timeline_ref,
        ),
        "card_rules_text": {
            "known_card_count": len(card_facts),
            "rules_text_present_count": sum(
                bool(str(card.get("oracle_text") or "").strip()) for card in card_facts.values()
            ),
            "missing_nonland_rules_text_count": len(missing_rules),
            "missing_nonland_rules_text_names": missing_rules[:MAX_RULE_GAP_NAMES],
            "names_truncated": len(missing_rules) > MAX_RULE_GAP_NAMES,
            "missing_token_rules_text_count": len(missing_token_rules),
            "missing_token_rules_text_names": missing_token_rules[:MAX_RULE_GAP_NAMES],
            "token_names_truncated": len(missing_token_rules) > MAX_RULE_GAP_NAMES,
            "full_evidence_ref": detail_ref,
            "handling_rule": (
                "Rules text was not recorded for these cards. Do not invent special abilities; use recorded actions "
                "for factual claims and label any model-memory rules interpretation as unverified."
                if missing_rules
                else "Every detected nonbasic card fact with available rules text is present in card_rules_index."
            ),
            "token_handling_rule": (
                "Rules text was not recorded for these token records. Use only recorded name, type, stats, counters, "
                "actions, and source-card text; do not invent token abilities."
                if missing_token_rules
                else "No token rules-text gaps were detected."
            ),
        },
    }


def _is_action_card_label(name: str | None) -> bool:
    return bool(
        name
        and (
            re.match(r"^(?:cast|play|activate)\s+", name, re.IGNORECASE)
            or name.casefold() in {"player", "opponent", "selection", "done", "kicker", "modal"}
            or name.casefold().startswith("ability grp ")
            or name.casefold().startswith("modal (ability grp ")
        )
    )


def _iter_card_records(value: Any):
    """Yield nested card-shaped records without copying large action graphs."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            card_name = _prefer_card_name(item.get("card_name"))
            has_card_name = card_name and not _is_action_card_label(card_name)
            label_name = _prefer_card_name(item.get("label"))
            label_is_card_shaped = label_name and not _is_action_card_label(label_name) and any(
                key in item
                for key in (
                    "card_id",
                    "instance_id",
                    "card_type_line",
                    "oracle_text",
                    "mana_cost",
                    "mana_value",
                    "power",
                    "toughness",
                    "zone",
                )
            )
            if has_card_name or label_is_card_shaped:
                yield item
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def _card_fact_index(
    game_detail: dict[str, Any],
    *,
    card_catalog: CardCatalog | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect each distinct card fact, including fields stored directly on timeline events."""
    facts: dict[str, dict[str, Any]] = {}
    sources: list[tuple[Any, str]] = []
    for deck_index, card in enumerate(game_detail.get("deck") or []):
        sources.append((card, f"{ARENA_REPLAY_FILENAME}#/local_game_detail/deck/{deck_index}"))
    for snapshot_index, snapshot in enumerate(game_detail.get("snapshots") or []):
        sources.append((snapshot, f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{snapshot_index}"))
    for timeline_index, event in enumerate(game_detail.get("reduced_timeline") or []):
        if isinstance(event, dict):
            # Scan the full event, not only details: some Arena records keep exact card fields at top level.
            sources.append((event, f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"))
    for source, source_ref in sources:
        for card in _iter_card_records(source):
            name = _prefer_card_name(card.get("card_name") or card.get("label"))
            if not name:
                continue
            row = facts.setdefault(name.casefold(), {"name": name})
            card_id = card.get("card_id")
            if isinstance(card_id, int):
                arena_ids = row.setdefault("_arena_ids", [])
                if card_id not in arena_ids:
                    arena_ids.append(card_id)
            for key in ("mana_cost", "oracle_text", "card_type_line"):
                value = card.get(key)
                if key == "mana_cost" and isinstance(value, dict):
                    value = value.get("text")
                if value not in (None, "", [], {}) and row.get(key) in (None, "", [], {}):
                    row[key] = value
            refs = row.setdefault("_source_refs", [])
            if (
                str(card.get("oracle_text") or "").strip()
                and source_ref not in refs
                and len(refs) < 3
            ):
                refs.append(source_ref)
    if card_catalog is not None:
        for identity, row in facts.items():
            for arena_id in row.get("_arena_ids") or []:
                record = card_catalog.lookup(arena_id)
                if record is None or record.name.casefold() != identity:
                    continue
                for key, value in (
                    ("mana_cost", record.mana_cost),
                    ("oracle_text", record.oracle_text),
                    ("card_type_line", record.type_line),
                ):
                    if value not in (None, "") and row.get(key) in (None, ""):
                        row[key] = value
                        row["_catalog_enriched"] = True
                break
    return facts


def _card_rules_index(
    game_detail: dict[str, Any],
    *,
    card_catalog: CardCatalog | None = None,
) -> list[dict[str, Any]]:
    """Exact deduplicated rules for every known card; raw evidence remains in Arena detail."""
    rows = []
    for card in _card_fact_index(game_detail, card_catalog=card_catalog).values():
        oracle = str(card.get("oracle_text") or "").strip()
        if not oracle:
            continue
        rows.append(
            _drop_empty(
                {
                    "name": card.get("name"),
                    "mana_cost": card.get("mana_cost"),
                    "type_line": card.get("card_type_line"),
                    "oracle_text": oracle,
                    "source_refs": card.get("_source_refs") or [],
                    "rules_provenance": (
                        "local_card_catalog"
                        if card.get("_catalog_enriched") and not card.get("_source_refs")
                        else None
                    ),
                }
            )
        )
    return sorted(rows, key=lambda row: str(row.get("name") or "").casefold())


def _mechanic_watchlist(card_rules_index: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Point to exact indexed rules that change combat math, timing, or out counting."""
    rows: list[dict[str, Any]] = []
    for rules_index, card in enumerate(card_rules_index):
        oracle = str(card.get("oracle_text") or "").strip()
        if not oracle:
            continue
        lower = oracle.lower()
        matched = [keyword for keyword in _MECHANIC_KEYWORDS if keyword in lower]
        if not matched:
            continue
        rows.append(
            {
                "name": card.get("name"),
                "math_keywords": matched,
                "rules_ref": f"{START_HERE_FILENAME}#/card_rules_index/{rules_index}",
                "coaching_rule": (
                    "Read the exact indexed rules and apply every relevant trigger or static modifier when simulating "
                    "combat, life, mana, timing, or outs."
                ),
                "_selection_score": len(matched),
            }
        )
    selected = sorted(
        rows,
        key=lambda row: (int(row.get("_selection_score") or 0), str(row.get("name") or "")),
        reverse=True,
    )[:MAX_MECHANIC_WATCHLIST]
    return [
        {key: value for key, value in row.items() if key != "_selection_score"}
        for row in sorted(selected, key=lambda row: str(row.get("name") or ""))
    ]


def _coach_claim_contract() -> dict[str, Any]:
    return {
        "applies_to": [
            "best line or main mistake",
            "lethal or stabilization",
            "an out or class of outs",
            "draw probability",
            "claim that an alternative would not matter",
        ],
        "required_support": [
            "Internal verification from exact evidence refs for the starting state and decision window.",
            "Mana/cards spent and remaining after the proposed line.",
            "Exact card text from card_rules_index plus every relevant mechanic_watchlist alert.",
            "All remaining threats, blockers, scheduled damage, and resulting life/board.",
            "For outs/probability: named qualifying cards, remaining copies by zone, library size, and exclusions.",
        ],
        "failure_action": (
            "If any required support is missing, narrow the claim to uncertainty or omit it; never fill the gap with "
            "a categorical conclusion."
        ),
    }


def _event_source_card_name(event: dict[str, Any]) -> str | None:
    name = _prefer_card_name(event.get("card_name"))
    if name:
        return name
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    source = details.get("source_card") if isinstance(details.get("source_card"), dict) else {}
    name = _prefer_card_name(source.get("card_name") or source.get("label"))
    if name:
        return name
    package = details.get("decision_package") if isinstance(details.get("decision_package"), dict) else {}
    name = _prefer_card_name(package.get("card_name") or package.get("source_card_name"))
    if name:
        return name
    # Some target-choice records only preserve the source in prose ("... for Card Name:").
    # Keep this deliberately narrow so target names elsewhere in the sentence are not misattributed.
    if "target" in str(event.get("kind") or "").lower():
        summary = str(event.get("summary") or "")
        match = re.search(r"\bfor\s+([^:\n]+?)\s*:", summary, re.IGNORECASE)
        if match:
            return _prefer_card_name(match.group(1))
    return None


def _cost_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return value.get("text").strip() or None
    return None


def _interaction_anchors(game_detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact cast/target/response/resolution chains for interaction claims."""
    timeline = [event for event in game_detail.get("reduced_timeline") or [] if isinstance(event, dict)]
    card_facts = _card_fact_index(game_detail)
    anchors: list[dict[str, Any]] = []
    for cast_index, cast_event in enumerate(timeline):
        cast_kind = str(cast_event.get("kind") or "").lower()
        is_cast = "castspell" in cast_kind
        is_copy = "copy" in cast_kind
        if not (is_cast or is_copy):
            continue
        name = _prefer_card_name(cast_event.get("card_name")) or _event_source_card_name(cast_event)
        if not name:
            continue
        identity = name.casefold()
        cast_turn = cast_event.get("turn")
        target_refs: list[str] = []
        effect_refs: list[str] = []
        responses: list[dict[str, Any]] = []
        resolution: dict[str, Any] | None = None
        same_name_nested_cast = False
        for later_index in range(cast_index + 1, len(timeline)):
            later = timeline[later_index]
            later_kind = str(later.get("kind") or "").lower()
            if (
                cast_turn is not None
                and later.get("turn") is not None
                and later.get("turn") != cast_turn
            ):
                break
            later_name = _prefer_card_name(later.get("card_name"))
            later_identity = later_name.casefold() if later_name else ""
            reference = f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{later_index}"
            if "castspell" in later_kind and later_identity:
                responses.append(
                    _drop_empty(
                        {
                            "name": later_name,
                            "actor": _seat_role(later.get("actor_seat"), game_detail),
                            "same_name_as_origin": later_identity == identity or None,
                            "evidence_ref": reference,
                        }
                    )
                )
                if later_identity == identity:
                    same_name_nested_cast = True
            source_name = _event_source_card_name(later)
            source_identity = source_name.casefold() if source_name else ""
            if "target" in later_kind and source_name and source_name.casefold() == identity:
                target_refs.append(reference)
            if (later_identity == identity or source_identity == identity) and any(
                marker in later_kind
                for marker in ("damage", "destroy", "exile", "sacrifice", "counter")
            ):
                effect_refs.append(reference)
            if later_identity == identity and "resolve" in later_kind:
                resolution = (
                    {
                        "status": "ambiguous_same_name_nested_cast",
                        "summary": _prefer_named_text(str(later.get("summary") or "")),
                        "evidence_ref": reference,
                        "rule": (
                            "A same-name spell was cast before this resolution; without a stable instance link, "
                            "do not attribute this resolution to either copy/cast categorically."
                        ),
                    }
                    if same_name_nested_cast
                    else {
                        "status": "resolved",
                        "summary": _prefer_named_text(str(later.get("summary") or "")),
                        "evidence_ref": reference,
                    }
                )
                break

        facts = card_facts.get(identity) or {}
        printed_cost = _cost_text(facts.get("mana_cost"))
        cast_details = cast_event.get("details") if isinstance(cast_event.get("details"), dict) else {}
        recorded_cost = _cost_text(cast_details.get("mana_cost"))
        variable_cost = bool(
            re.search(r"(?:\{X\}|o\(?X\)?)", printed_cost or "", re.IGNORECASE)
        )
        score = (
            (140 if same_name_nested_cast else 0)
            + (120 if responses else 0)
            + (100 if variable_cost else 0)
            + (80 if target_refs else 0)
            + (60 if effect_refs else 0)
            + (30 if _seat_role(cast_event.get("actor_seat"), game_detail) == "Opponent" else 0)
        )
        anchors.append(
            _drop_empty(
                {
                    "name": name,
                    "turn": cast_turn,
                    "actor": _seat_role(cast_event.get("actor_seat"), game_detail),
                    "origin_status": "cast" if is_cast else "copy_not_cast",
                    "origin_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{cast_index}",
                    "cast_ref": (
                        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{cast_index}"
                        if is_cast
                        else None
                    ),
                    "printed_mana_cost": printed_cost,
                    "recorded_payment_cost": recorded_cost,
                    "variable_cost": variable_cost or None,
                    "payment_status": "recorded" if recorded_cost else "not_recorded_for_this_cast",
                    "target_status": (
                        "recorded_for_this_spell"
                        if target_refs
                        else "no_target_selection_attributed_to_this_spell"
                    ),
                    "target_refs": target_refs,
                    "response_casts": responses,
                    "resolution": resolution or {"status": "not_recorded_in_scan_window"},
                    "effect_status": (
                        "recorded_effect_events"
                        if effect_refs
                        else "no_separate_effect_event_attributed_to_this_spell"
                    ),
                    "effect_refs": effect_refs,
                    "interpretation_rule": (
                        "Do not infer that a response changed this spell, or infer X/targets/effects, unless the "
                        "corresponding recorded fields and evidence refs support that claim."
                    ),
                    "_selection_score": score,
                }
            )
        )

    selected = sorted(
        anchors,
        key=lambda row: (
            int(row.get("_selection_score") or 0),
            int(row.get("turn") or -1),
        ),
        reverse=True,
    )[:MAX_INTERACTION_ANCHORS]
    selected = sorted(selected, key=lambda row: int(str(row.get("origin_ref") or "").rsplit("/", 1)[-1]))
    return [
        {key: value for key, value in row.items() if key != "_selection_score"}
        for row in selected
    ]


def _terminal_state_anchor(game_detail: dict[str, Any]) -> dict[str, Any] | None:
    snapshots = [snapshot for snapshot in game_detail.get("snapshots") or [] if isinstance(snapshot, dict)]
    if not snapshots:
        return None
    recent_events = []
    timeline = [event for event in game_detail.get("reduced_timeline") or [] if isinstance(event, dict)]
    for timeline_index, event in enumerate(timeline):
        kind = str(event.get("kind") or "").lower()
        summary = str(event.get("summary") or "")
        if any(marker in kind for marker in ("damage", "life_change", "result")) or "conceded" in summary.lower():
            recent_events.append(
                {
                    "turn": event.get("turn"),
                    "kind": event.get("kind"),
                    "summary": _prefer_named_text(summary),
                    "evidence_refs": [
                        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"
                    ],
                }
            )
    return {
        "visible_state": _snapshot_manifest(snapshots[-1], game_detail),
        "recent_damage_and_result": recent_events[-10:],
        "validation_rule": (
            "For any proposed closing-turn answer, subtract scheduled damage, apply that action, then recompute "
            "every other visible threat and the resulting life/board before calling the line an out or stabilization."
        ),
    }


def _verification_guardrails() -> dict[str, Any]:
    """Compact checks for failure modes that remain easy to overstate in prose."""
    return {
        "knowledge": (
            "Treat knowledge_timeline as the earliest recorded public observation. A reveal, public exile, "
            "discard, or battlefield appearance can make a card known before it is cast."
        ),
        "combat": (
            "Verify attacker eligibility against the recorded attack options. A creature created this turn "
            "cannot attack unless haste or exact eligibility evidence says otherwise."
        ),
        "arithmetic": (
            "Before claiming available mana, cards seen, or lethal damage, count the relevant recorded snapshot and action "
            "evidence explicitly; do not rely on prose summaries alone."
        ),
        "availability_is_not_legality": (
            "An available_actions or option label is parser evidence, not proof the action was legally payable. "
            "Before recommending it, verify printed/recorded cost, colored mana, every cost reduction/condition, "
            "timing, targets, and the recorded board. If those conflict, report the conflict and do not call it legal."
        ),
        "interaction": (
            "A response cast does not prove it targeted, countered, protected against, or otherwise changed the "
            "preceding spell. Use interaction_anchors and claim only the recorded target, resolution, and effect."
        ),
        "same_name_instances": (
            "Two cards with the same name are not automatically the same physical instance. Before claiming that a "
            "revealed, exiled, cast, or resolved card is the earlier copy, trace stable instance/zone evidence."
        ),
        "null_and_omitted_state": (
            "A null or omitted state is unknown, not false. In particular, is_tapped:false proves untapped; "
            "is_tapped:null or a missing tap field does not. Use only explicitly usable sources in guaranteed mana "
            "totals and label any additional source as uncertain."
        ),
        "stack_state": (
            "No legal target for a spell does not prove the stack is empty. Before claiming an empty stack or no "
            "response window, inspect the relevant snapshot stack plus nearby cast, trigger, resolve, and target events; "
            "a triggered ability can remain on the stack without a spell card there."
        ),
        "trigger_source_independence": (
            "Once a triggered ability is recorded on the stack, destroying, bouncing, or otherwise removing its "
            "source does not remove that ability. Preserve the recorded order of source removal and later trigger "
            "resolution; do not describe the effect as occurring before the source left unless events prove it."
        ),
        "rules_text_timing_and_targets": (
            "Read the recorded rules text literally before claiming target restrictions or trigger timing. Distinguish "
            "'when you cast', 'enters if cast', and static text; never add 'you control' to a target clause unless it "
            "is recorded. Count stacked ward, Aura, and continuous modifiers separately."
        ),
        "counterfactual": {
            "required_checks": [
                "Starting life totals and already-scheduled noncombat damage.",
                "Mana/cards spent and resources remaining after the proposed action.",
                "Every visible mana-producing permanent or ability, not just lands; count all copies and whether each "
                "remains usable after replaying or recasting the first spell.",
                "Every remaining attacker, blocker, trigger, and other visible damage source.",
                "Resulting life total and board state, not merely the threat the action answered.",
                "For bounce/delay lines, the opponent's untapped mana and ability to replay the bounced card before "
                "the recorded follow-up.",
                "Every card/copy consumed by the alternative carried forward through later known interaction windows.",
                "Every characteristic or condition changed by the alternative (land count, zone count, counters, "
                "Auras, power/toughness, cost reduction, survival), propagated through later actions.",
            ],
            "rejection_rule": (
                "If another visible threat or scheduled damage still makes the line lose, do not call it an out, "
                "stabilization, best chance to survive, or the main missed decision."
            ),
        },
        "outs": (
            "Do not say 'any creature', 'any answer', or give an out probability until every named qualifying card "
            "has been checked against mana, targets, rules text, remaining copies by zone, and library size. State "
            "the exclusions; if the complete count is unavailable, do not give a numeric probability."
        ),
        "trigger_math": (
            "For a hypothetical cast or attack, apply prowess and every other whenever-you-cast, enters, counter, "
            "Aura/static, double-strike, lifelink, flying/reach, ward, and similar modifier from card_rules_index; "
            "mechanic_watchlist is only the compact alert layer."
        ),
        "cost_choices": (
            "For discard, sacrifice, bargain, gift, or other optional/additional costs, verify the recorded legal option "
            "and pay the minimum resources that option requires; do not add an extra discarded or sacrificed card."
        ),
        "choice_branch_effects": (
            "When comparing modal, explore, top-or-graveyard, or other branching choices, separate effects that "
            "happen before the branch from effects caused by the selected branch. Do not claim a different choice "
            "removes a shared counter/draw/trigger unless the exact recorded rules text says so."
        ),
        "response_sequence_exhaustion": (
            "Before claiming no different response could work, enumerate the legal orderings of every recorded "
            "available response, including using one spell first and preserving another for the next stack object. "
            "Carry mana, targets, protection, and resolution order through each sequence."
        ),
        "combat_lethal_sweep": (
            "Before naming any later turn as the main or highest-leverage mistake, inspect every earlier combat turn. "
            "At the last legal priority before damage, enumerate every distinct available copy in hand/zone—not just "
            "one card name—then recompute unblocked power plus all pumps, Auras, prowess/triggers, first/double strike, "
            "and life-total changes. Explicitly rule out earlier lethal with the maximum legal ceiling."
        ),
        "preflight_self_audit": [
            "Search the draft for lethal, out, stabilize, survive, best, main mistake, any, probability, and would not matter.",
            "For each hit, fill every coach_claim_contract requirement using exact evidence.",
            "Recompute combat power, damage, life gain/loss, mana, targets, and remaining threats from scratch.",
            "For every claimed main/highest-leverage pivot, rule out earlier lethal and carry alternative resource "
            "spending through later known turns.",
            "For bounce or tempo recommendations, test whether visible opponent mana can replay the permanent and "
            "still execute the recorded follow-up; include nonland mana sources and all visible copies.",
            "When an alternative changes land/zone/counter/Aura counts, recompute continuous power/toughness, costs, "
            "survival, and every later dependent action.",
            "For cost-choice recommendations, confirm no extra card/permanent is paid beyond the chosen legal option.",
            "Treat available_actions/options as unverified until exact mana, conditions, timing, and targets prove legality.",
            "For opening-hand claims, reconcile every state in claim_anchors.opening_hand_sequence.",
            "For same-name cards, trigger timing, target restrictions, and stacked wards/modifiers, verify exact "
            "instance/zone evidence and recorded rules text.",
            "Treat null/omitted state as unknown; count a mana source as guaranteed untapped only when explicitly recorded.",
            "Do not infer an empty stack from target legality; verify snapshot stack and nearby trigger/resolve events.",
            "For every target, cost, and resolution-order statement, require an exact interaction/stack evidence ref; "
            "delete the statement if the target or ordering is merely nearby rather than attributed.",
            "If a source leaves after triggering, keep its ability on the stack and preserve the recorded resolution order.",
            "For choice branches, separate shared pre-branch effects from branch-specific effects using exact rules text.",
            "Before dismissing all response lines, enumerate legal orderings of every recorded available response.",
            "Check terminal_state combat fields before saying attackers or blockers were not declared.",
            "Silently revise, narrow, or delete every claim that fails any check before returning the answer.",
        ],
    }


def _is_public_opponent_observation(event: dict[str, Any]) -> bool:
    """Return whether a named opponent event exposes that card to the player."""
    kind = str(event.get("kind") or "").lower()
    summary = str(event.get("summary") or "").lower()
    if "playland" in kind or kind == "token_created":
        return False
    public_kind_markers = (
        "castspell",
        "exile",
        "reveal",
        "discard",
        "mill",
        "resolve",
        "counter",
        "destroy",
        "sacrifice",
        "ability",
        "trigger",
        "attack",
        "block",
        "damage",
        "zone_transfer:put",
    )
    if any(marker in kind for marker in public_kind_markers):
        return True
    return bool(
        re.search(
            r"\b(opponent cast|revealed|discarded|attacked|blocked|resolved|moved from hand to exile)\b",
            summary,
            re.IGNORECASE,
        )
    )


def _knowledge_timeline(game_detail: dict[str, Any]) -> list[dict[str, Any]]:
    """First public observation of opposing nonland cards, for hindsight-safe coaching."""
    game = game_detail.get("game") if isinstance(game_detail.get("game"), dict) else {}
    opponent_seat = str(game.get("opponent_seat_id") or "")
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for timeline_index, event in enumerate(game_detail.get("reduced_timeline") or []):
        if not isinstance(event, dict) or str(event.get("actor_seat") or "") != opponent_seat:
            continue
        kind = str(event.get("kind") or "")
        if not _is_public_opponent_observation(event):
            continue
        name = _prefer_card_name(event.get("card_name")) or _event_source_card_name(event)
        identity = name.casefold() if name else ""
        if not name or identity in seen:
            continue
        seen.add(identity)
        result.append(
            {
                "name": name,
                "first_seen_turn": event.get("turn"),
                "timeline_index": timeline_index,
                "kind": kind,
                "first_seen_summary": _prefer_named_text(str(event.get("summary") or "")),
                "evidence_refs": [
                    f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"
                ],
                "coaching_rule": (
                    "This is the earliest recorded public observation; do not treat the card as known before "
                    "this event, and do not replace it with a later cast date."
                ),
            }
        )
        if len(result) >= MAX_OPPONENT_CARDS:
            break
    return result


def _fidelity_index(game_detail: dict[str, Any]) -> dict[str, Any]:
    game = game_detail.get("game") if isinstance(game_detail.get("game"), dict) else {}
    log_stats = game.get("log_stats") if isinstance(game.get("log_stats"), dict) else {}
    opening = log_stats.get("opening_facts") if isinstance(log_stats.get("opening_facts"), dict) else {}
    if not opening:
        opening = game_detail.get("opening_facts") if isinstance(game_detail.get("opening_facts"), dict) else {}
    parser_evidence = (
        game_detail.get("parser_evidence")
        if isinstance(game_detail.get("parser_evidence"), dict)
        else game.get("parser_evidence") if isinstance(game.get("parser_evidence"), dict) else {}
    )
    coverage_limits = []
    for gap in parser_evidence.get("evidence_gaps") or game_detail.get("evidence_gaps") or []:
        if gap:
            coverage_limits.append(str(gap))
    # Also surface classic parser warnings as soft coverage limits (capped).
    for warning in (parser_evidence.get("warnings") or [])[:6]:
        text = str(warning)
        if text and text not in coverage_limits:
            coverage_limits.append(text)

    pivot_turns = {
        pivot.get("turn")
        for pivot in (game_detail.get("analysis") or {}).get("pivotal_moments") or []
        if isinstance(pivot, dict)
    }
    chain_candidates: list[dict[str, Any]] = []
    for timeline_index, event in enumerate(game_detail.get("reduced_timeline") or []):
        if not isinstance(event, dict):
            continue
        if _is_low_value_protocol_event(event):
            continue
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        chain = details.get("resolution_chain") if isinstance(details.get("resolution_chain"), dict) else None
        if chain:
            record = _drop_empty(
                {
                    "timeline_index": timeline_index,
                    "entry_index": event.get("entry_index"),
                    "turn": event.get("turn"),
                    "actor": _seat_role(event.get("actor_seat"), game_detail),
                    "card_name": _prefer_card_name(chain.get("card_name") or event.get("card_name")),
                    "outcome": chain.get("outcome"),
                    "targets": chain.get("targets") or [],
                    "links": (chain.get("links") or [])[:3],
                    "summary": _prefer_named_text(event.get("summary")),
                    "evidence_refs": [
                        f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"
                    ],
                }
            )
            record["_selection_score"] = 100 + (30 if event.get("turn") in pivot_turns else 0)
            chain_candidates.append(record)

    chains = _select_records_across_turns(chain_candidates, MAX_INTERACTION_CHAINS)

    return _drop_empty(
        {
            "opening": _opening_index(opening, game),
            "decision_windows_ref": f"{START_HERE_FILENAME}#/decision_windows",
            "interaction_chains": chains,
            "coverage_limits": coverage_limits[:16],
            "mana_land_notes": _mana_land_notes(game_detail),
            "card_name_quality": _card_name_quality(game_detail),
        }
    )


def _opening_index(opening: dict[str, Any], game: dict[str, Any]) -> dict[str, Any]:
    log_stats = game.get("log_stats") if isinstance(game.get("log_stats"), dict) else {}
    if not opening:
        return _drop_empty(
            {
                "first_active_seat": log_stats.get("first_active_seat"),
                "source": "sparse",
            }
        )
    return _drop_empty(
        {
            "first_active_seat": opening.get("first_active_seat"),
            "on_the_play_seat": opening.get("on_the_play_seat"),
            "player_on_the_play": opening.get("player_on_the_play"),
            "player_on_the_draw": opening.get("player_on_the_draw"),
            "mulligan_count_player": opening.get("mulligan_count_player"),
            "keep_count_player": opening.get("keep_count_player"),
            "mulligan_events": (opening.get("mulligan_events") or [])[:4],
            "keep_events": (opening.get("keep_events") or [])[:3],
            "source": opening.get("source") or "arena_log_derived",
        }
    )


def _compact_decision_package(
    package: dict[str, Any],
    event_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    options = package.get("options") if isinstance(package.get("options"), list) else []
    compact_options = []
    for item in options[:8]:
        if isinstance(item, dict):
            label = _prefer_named_text(item.get("label") or item.get("name"))
            if label:
                compact_options.append(_drop_empty({"label": label, "availability": item.get("availability")}))
        elif isinstance(item, str) and item.strip():
            compact_options.append({"label": _prefer_named_text(item)})
    board = package.get("board_context") if isinstance(package.get("board_context"), dict) else {}
    payment = package.get("payment")
    details = event_details if isinstance(event_details, dict) else {}
    mana_cost = details.get("mana_cost") if isinstance(details.get("mana_cost"), dict) else {}
    payment_cost = mana_cost.get("text") if isinstance(mana_cost.get("text"), str) else None
    # Keep payment compact: flag only (never expand mana graphs into START-HERE).
    if isinstance(payment, dict):
        payment = {
            key: payment.get(key)
            for key in ("present", "source_key")
            if payment.get(key) not in (None, "", [])
        } or None
    if payment_cost and payment is None:
        payment = {"present": True}
    chosen = _prefer_named_text(package.get("chosen"))
    if chosen and "ClientMessageType_PerformAutoTapActionsResp" in chosen:
        chosen = (
            f"Player accepted automatic payment of {payment_cost}."
            if payment_cost
            else "Player accepted automatic payment."
        )
    return _drop_empty(
        {
            "kind": package.get("kind"),
            "options": compact_options,
            "options_truncated": package.get("options_truncated"),
            "chosen": chosen,
            "payment": payment,
            "payment_cost": payment_cost,
            "linked_option_kind": package.get("linked_option_kind"),
            "board_context": _drop_empty(
                {
                    "turn": board.get("turn"),
                    "phase": board.get("phase"),
                    "step": board.get("step"),
                    "active_player": board.get("active_player"),
                    "life_totals": board.get("life_totals"),
                    "stack_top": board.get("stack_top") or [],
                }
            ),
        }
    )


def _mana_land_notes(game_detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Conservative per-turn land/payment cues from reduced events + snapshots only."""
    notes_by_turn: dict[int, dict[str, Any]] = {}
    for event in game_detail.get("reduced_timeline") or []:
        if not isinstance(event, dict):
            continue
        turn = event.get("turn")
        if not isinstance(turn, int):
            continue
        note = notes_by_turn.setdefault(
            turn,
            {
                "turn": turn,
                "land_drop_evidence": "unknown",
                "payment_evidence_present": False,
                "cast_events": 0,
            },
        )
        kind = str(event.get("kind") or "")
        summary = str(event.get("summary") or "").lower()
        type_line = str(event.get("card_type_line") or "").lower()
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        package = details.get("decision_package") if isinstance(details.get("decision_package"), dict) else {}
        if package.get("payment"):
            note["payment_evidence_present"] = True
        if "CastSpell" in kind or (kind == "performed_action" and "cast" in summary):
            note["cast_events"] = int(note["cast_events"]) + 1
        if "land" in type_line or re.search(r"\b(played|dropped|put into play).*\bland\b|\bland drop\b", summary):
            note["land_drop_evidence"] = "observed"
        if "zone_transfer" in kind and "land" in type_line and event.get("to_zone") in {"battlefield", "Battlefield", "ZoneType_Battlefield"}:
            note["land_drop_evidence"] = "observed"

    # Snapshot battlefield land counts as soft context only (not land-drop claims).
    for snapshot in game_detail.get("snapshots") or []:
        if not isinstance(snapshot, dict):
            continue
        turn = snapshot.get("turn")
        if not isinstance(turn, int) or turn not in notes_by_turn:
            continue
        battlefield = snapshot.get("battlefield")
        if not isinstance(battlefield, dict):
            continue
        land_counts: dict[str, int] = {}
        for seat, cards in battlefield.items():
            count = 0
            for card in cards or []:
                if isinstance(card, dict) and "land" in str(card.get("card_type_line") or "").lower():
                    count += 1
            if count:
                land_counts[str(seat)] = count
        if land_counts:
            notes_by_turn[turn]["visible_lands_by_seat"] = land_counts

    ordered = [notes_by_turn[key] for key in sorted(notes_by_turn)]
    if len(ordered) <= MAX_MANA_TURN_NOTES:
        return ordered
    # Long-game guard: retain evenly spaced checkpoints and always include the terminal turn.
    selected_indices = {
        round(index * (len(ordered) - 1) / (MAX_MANA_TURN_NOTES - 1))
        for index in range(MAX_MANA_TURN_NOTES)
    }
    return [item for index, item in enumerate(ordered) if index in selected_indices]


def _card_name_quality(game_detail: dict[str, Any]) -> dict[str, Any]:
    named = 0
    placeholder = 0
    for event in game_detail.get("reduced_timeline") or []:
        if not isinstance(event, dict):
            continue
        for value in (event.get("card_name"), event.get("summary")):
            text = str(value or "")
            if not text:
                continue
            lower = text.lower()
            if "object " in lower or "card grp " in lower:
                placeholder += 1
            elif event.get("card_name") and _prefer_card_name(event.get("card_name")):
                named += 1
                break
    total = named + placeholder
    return {
        "named_event_labels": named,
        "placeholder_event_labels": placeholder,
        "named_ratio": round(named / total, 3) if total else None,
    }


def _prefer_card_name(value: Any) -> str | None:
    """Return a real card name only — never object N / card grp placeholders."""
    return _clean_card_name(value)


def _prefer_named_text(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    lower = text.lower()
    # Pure placeholder labels (not mixed prose summaries) are omitted.
    if lower.startswith("object ") or lower.startswith("card grp ") or lower == "unknown card":
        return None
    if re.fullmatch(r"object\s+\d+", lower) or re.fullmatch(r"card\s+grp\s+\d+", lower):
        return None
    return text


def _turn_summaries(game_detail: dict[str, Any], max_events_per_turn: int = 14) -> list[dict[str, Any]]:
    events_by_turn: dict[str, list[dict[str, Any]]] = {}
    for event in game_detail.get("reduced_timeline") or []:
        if not isinstance(event, dict):
            continue
        turn = event.get("turn")
        key = str(turn) if turn is not None else "unknown"
        events_by_turn.setdefault(key, []).append(event)
    summaries = []
    for key, events in sorted(events_by_turn.items(), key=lambda item: _turn_sort_key(item[0])):
        compact_events = []
        for event in events[:max_events_per_turn]:
            compact_events.append(
                {
                    "entry_index": event.get("entry_index"),
                    "phase": event.get("phase"),
                    "step": event.get("step"),
                    "actor": _seat_role(event.get("actor_seat"), game_detail),
                    "kind": event.get("kind"),
                    "card_name": event.get("card_name"),
                    "summary": event.get("summary"),
                    "details": _compact_event_details(event.get("details")),
                }
            )
        summaries.append(
            {
                "turn": None if key == "unknown" else int(key),
                "event_count": len(events),
                "events": compact_events,
                "omitted_event_count": max(0, len(events) - len(compact_events)),
            }
        )
    return summaries


def _decision_record_score(record: dict[str, Any], pivot_turns: set[Any]) -> int:
    package = record.get("decision_package") if isinstance(record.get("decision_package"), dict) else {}
    text = " ".join(
        str(value or "")
        for value in (
            record.get("kind"),
            record.get("summary"),
            package.get("kind"),
            package.get("chosen"),
        )
    ).lower()
    score = 10
    priorities = (
        ("damage_assignment", 160),
        ("block", 150),
        ("attack", 145),
        ("mulligan", 140),
        ("keep", 138),
        ("target", 135),
        ("player_choice", 130),
        ("choice", 125),
        ("concede", 122),
        ("counter", 118),
        ("destroy", 115),
        ("exile", 112),
        ("payment", 95),
        ("cast", 85),
        ("activate", 80),
        ("available_actions", 35),
        ("action_prompt", 30),
    )
    for marker, value in priorities:
        if marker in text:
            score = max(score, value)
    if package.get("chosen"):
        score += 20
    if record.get("card_name"):
        score += 8
    if record.get("actor") == "Player":
        score += 5
    turn = record.get("turn")
    if turn in pivot_turns:
        score += 35
    if isinstance(turn, int):
        score += min(turn, 30)
    return score


def _turn_group_key(record: dict[str, Any]) -> str:
    turn = record.get("turn")
    return str(turn) if turn is not None else "opening"


def _decision_cluster_key(record: dict[str, Any]) -> tuple[str, str, str, str]:
    package = record.get("decision_package") if isinstance(record.get("decision_package"), dict) else {}
    package_kind = str(package.get("kind") or record.get("kind") or "event").lower()
    if package_kind in {"available_actions", "action_prompt_options"}:
        package_kind = "action_menu"
    chosen = " ".join(str(package.get("chosen") or "").lower().split())
    if chosen:
        if not any(marker in package_kind for marker in ("attack", "block", "damage_assignment")):
            package_kind = "resolved_choice"
        subject = chosen
    else:
        subject = " ".join(
            str(record.get("card_name") or record.get("summary") or "").lower().split()
        )[:160]
    return (
        _turn_group_key(record),
        str(record.get("phase") or ""),
        package_kind,
        subject,
    )


def _is_mandatory_decision_record(record: dict[str, Any]) -> bool:
    """Retain committed semantic choices before repeated availability/protocol prompts."""
    package = record.get("decision_package") if isinstance(record.get("decision_package"), dict) else {}
    package_kind = str(package.get("kind") or "").lower()
    event_kind = str(record.get("kind") or "").lower()
    chosen = str(package.get("chosen") or "").strip()
    if event_kind == "player_choice" or any(
        marker in event_kind
        for marker in ("declare_attack", "declare_block", "damage_assignment", "mulligan", "concede")
    ):
        return True
    if not chosen or package_kind in {"available_actions", "action_prompt_options"}:
        return False
    return any(
        marker in package_kind
        for marker in ("choice", "mulligan", "keep", "target", "selection", "group", "modal", "attack", "block", "damage")
    )


def _select_records_across_turns(
    records: list[dict[str, Any]],
    limit: int,
    *,
    preserve_mandatory: bool = False,
) -> list[dict[str, Any]]:
    if not records or limit <= 0:
        return []
    clustered: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for record in records:
        key = _decision_cluster_key(record)
        existing = clustered.get(key)
        record_rank = (
            int(preserve_mandatory and _is_mandatory_decision_record(record)),
            int(record.get("_selection_score") or 0),
            int(record.get("timeline_index") or -1),
        )
        existing_rank = (
            int(preserve_mandatory and existing is not None and _is_mandatory_decision_record(existing)),
            int((existing or {}).get("_selection_score") or 0),
            int((existing or {}).get("timeline_index") or -1),
        )
        if existing is None or record_rank > existing_rank:
            clustered[key] = record
    records = list(clustered.values())
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        groups.setdefault(_turn_group_key(record), []).append(record)
    anchors = [
        max(group, key=lambda item: (int(item.get("_selection_score") or 0), int(item.get("timeline_index") or -1)))
        for group in groups.values()
    ]
    selected: list[dict[str, Any]] = []
    if preserve_mandatory:
        mandatory = [record for record in records if _is_mandatory_decision_record(record)]
        if len(mandatory) > limit:
            ordered = sorted(mandatory, key=lambda item: int(item.get("timeline_index") or -1))
            selected.extend([ordered[0], ordered[-1]])
            selected_ids = {id(item) for item in selected}
            for item in sorted(
                mandatory,
                key=lambda record: (
                    int(record.get("_selection_score") or 0),
                    int(record.get("timeline_index") or -1),
                ),
                reverse=True,
            ):
                if len(selected) >= limit:
                    break
                if id(item) not in selected_ids:
                    selected.append(item)
                    selected_ids.add(id(item))
        else:
            selected.extend(mandatory)

    selected_ids = {id(item) for item in selected}
    represented_turns = {_turn_group_key(item) for item in selected}
    missing_anchors = [anchor for anchor in anchors if _turn_group_key(anchor) not in represented_turns]
    if len(selected) + len(missing_anchors) <= limit:
        selected.extend(missing_anchors)
    else:
        ordered_anchors = sorted(missing_anchors, key=lambda item: int(item.get("timeline_index") or -1))
        edge_anchors = ordered_anchors[:1] + ordered_anchors[-1:] if ordered_anchors else []
        for item in edge_anchors + sorted(
            missing_anchors,
            key=lambda record: (int(record.get("_selection_score") or 0), int(record.get("timeline_index") or -1)),
            reverse=True,
        ):
            if len(selected) >= limit:
                break
            if id(item) not in selected_ids:
                selected.append(item)
                selected_ids.add(id(item))

    selected_ids = {id(item) for item in selected}
    selected_by_turn: dict[str, int] = {}
    for item in selected:
        key = _turn_group_key(item)
        selected_by_turn[key] = selected_by_turn.get(key, 0) + 1
    for item in sorted(
        records,
        key=lambda record: (int(record.get("_selection_score") or 0), int(record.get("timeline_index") or -1)),
        reverse=True,
    ):
        if len(selected) >= limit:
            break
        if id(item) in selected_ids:
            continue
        turn_key = _turn_group_key(item)
        if selected_by_turn.get(turn_key, 0) >= 3:
            continue
        # Do not refill the index with low-value duplicate availability prompts.
        if int(item.get("_selection_score") or 0) < 70:
            continue
        selected.append(item)
        selected_ids.add(id(item))
        selected_by_turn[turn_key] = selected_by_turn.get(turn_key, 0) + 1

    cleaned = [
        {key: value for key, value in item.items() if key != "_selection_score"}
        for item in selected
    ]
    return sorted(cleaned, key=lambda item: int(item.get("timeline_index") or -1))


def _decision_windows_with_coverage(
    game_detail: dict[str, Any],
    limit: int = MAX_DECISION_WINDOWS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select high-signal decision evidence across the full game, not the first N prompts."""
    candidates: list[dict[str, Any]] = []
    timeline = [event for event in game_detail.get("reduced_timeline") or []]
    attack_declarations: dict[Any, int] = {}
    block_declarations: dict[Any, int] = {}
    for timeline_index, event in enumerate(timeline):
        if not isinstance(event, dict):
            continue
        kind = str(event.get("kind") or "").lower()
        turn = event.get("turn")
        if "declare_attackers" in kind and turn not in attack_declarations:
            attack_declarations[turn] = timeline_index
        if "declare_blockers" in kind and turn not in block_declarations:
            block_declarations[turn] = timeline_index
    pivot_turns = {
        pivot.get("turn")
        for pivot in (game_detail.get("analysis") or {}).get("pivotal_moments") or []
        if isinstance(pivot, dict)
    }
    decision_pattern = re.compile(
        r"\b(choice|choose|target|mulligan|attack|block|combat|cast|activate|pass|priority)\b",
        re.IGNORECASE,
    )
    for timeline_index, event in enumerate(timeline):
        if not isinstance(event, dict):
            continue
        if _is_low_value_protocol_event(event):
            continue
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        package = details.get("decision_package") if isinstance(details.get("decision_package"), dict) else None
        summary = str(event.get("summary") or "")
        kind = str(event.get("kind") or "")
        nearest_snapshot = _nearest_snapshot_index(game_detail, event.get("entry_index"))
        evidence_refs = [
            f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{timeline_index}"
        ]
        if nearest_snapshot is not None:
            evidence_refs.append(
                f"{ARENA_REPLAY_FILENAME}#/local_game_detail/snapshots/{nearest_snapshot}"
            )
        prior_commitments = []
        attack_index = attack_declarations.get(event.get("turn"))
        if isinstance(attack_index, int) and attack_index < timeline_index:
            prior_commitments.append(
                {
                    "commitment": "attackers_already_declared",
                    "evidence_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{attack_index}",
                }
            )
        block_index = block_declarations.get(event.get("turn"))
        if isinstance(block_index, int) and block_index < timeline_index:
            prior_commitments.append(
                {
                    "commitment": "blockers_already_declared",
                    "evidence_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline/{block_index}",
                }
            )
        base = {
            "timeline_index": timeline_index,
            "entry_index": event.get("entry_index"),
            "turn": event.get("turn"),
            "phase": event.get("phase"),
            "step": event.get("step"),
            "actor": _seat_role(event.get("actor_seat"), game_detail),
            "kind": event.get("kind"),
            "card_name": _prefer_card_name(event.get("card_name")),
            "summary": _prefer_named_text(summary),
            "nearest_snapshot_index": nearest_snapshot,
            "evidence_refs": evidence_refs,
            "decision_timing": _drop_empty(
                {
                    "status": "prompt_or_evidence_at_timeline_index",
                    "prior_commitments": prior_commitments,
                    "rule": (
                        "Do not propose reversing a listed prior commitment."
                        if prior_commitments
                        else None
                    ),
                }
            ),
        }
        if package:
            # Prefer the already-capped decision_package; only forward tiny metadata keys
            # so PayCosts auto-tap / mana graphs never inflate START-HERE windows.
            window = _drop_empty(
                {
                    **base,
                    "source": "decision_package",
                    "decision_package": _compact_decision_package(package, details),
                    "details": _compact_event_details(
                        _decision_window_meta_details(details)
                    ),
                }
            )
            window["_selection_score"] = _decision_record_score(window, pivot_turns)
            candidates.append(window)
            continue
        if (
            event.get("turn") in pivot_turns
            or "choice" in kind.lower()
            or "action" in kind.lower()
            or decision_pattern.search(summary)
        ):
            window = _drop_empty(
                {
                    **base,
                    "source": "keyword_or_pivot",
                    "details": _index_event_details(details),
                }
            )
            window["_selection_score"] = _decision_record_score(window, pivot_turns)
            candidates.append(window)

    decision_turns = {_turn_group_key(item) for item in candidates}
    decision_turn_count = len(decision_turns)
    mandatory_clusters = {
        _decision_cluster_key(item): item
        for item in candidates
        if _is_mandatory_decision_record(item)
    }
    mandatory_turns = {_turn_group_key(item) for item in mandatory_clusters.values()}
    minimum_semantic_limit = len(mandatory_clusters) + len(decision_turns - mandatory_turns)
    effective_limit = max(
        1,
        min(MAX_DECISION_WINDOWS_HARD, max(limit, decision_turn_count, minimum_semantic_limit)),
    )
    selected = _select_records_across_turns(
        candidates,
        effective_limit,
        preserve_mandatory=True,
    )
    candidate_counts: dict[str, int] = {}
    selected_counts: dict[str, int] = {}
    for item in candidates:
        key = _turn_group_key(item)
        candidate_counts[key] = candidate_counts.get(key, 0) + 1
    for item in selected:
        key = _turn_group_key(item)
        selected_counts[key] = selected_counts.get(key, 0) + 1
    selected_mandatory_clusters = {
        _decision_cluster_key(item)
        for item in selected
        if _is_mandatory_decision_record(item)
    }
    ordered_keys = sorted(candidate_counts, key=_turn_sort_key)
    coverage = {
        "strategy": "one_or_more_high_signal_windows_per_decision_turn_then_global_salience_fill",
        "base_limit": limit,
        "effective_limit": effective_limit,
        "hard_limit": MAX_DECISION_WINDOWS_HARD,
        "decision_turn_count": decision_turn_count,
        "candidate_count": len(candidates),
        "selected_count": len(selected),
        "omitted_candidate_count": max(0, len(candidates) - len(selected)),
        "mandatory_candidate_count": len(mandatory_clusters),
        "mandatory_selected_count": len(selected_mandatory_clusters),
        "mandatory_omitted_count": max(0, len(mandatory_clusters) - len(selected_mandatory_clusters)),
        "full_evidence_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline",
        "fallback_rule": (
            "decision_windows are a semantic sample. For any turn material to a categorical conclusion, inspect "
            "full_evidence_ref when omitted_candidate_count or that turn's omitted_count is nonzero."
        ),
        "turns_with_candidates": [None if key == "opening" else int(key) for key in ordered_keys],
        "selected_turns": [
            None if key == "opening" else int(key)
            for key in ordered_keys
            if selected_counts.get(key)
        ],
        "per_turn": [
            {
                "turn": None if key == "opening" else int(key),
                "candidate_count": candidate_counts[key],
                "selected_count": selected_counts.get(key, 0),
                "omitted_count": candidate_counts[key] - selected_counts.get(key, 0),
                "timeline_index_range": {
                    "start": min(
                        int(item.get("timeline_index") or 0)
                        for item in candidates
                        if _turn_group_key(item) == key
                    ),
                    "end": max(
                        int(item.get("timeline_index") or 0)
                        for item in candidates
                        if _turn_group_key(item) == key
                    ),
                },
                "full_evidence_ref": f"{ARENA_REPLAY_FILENAME}#/local_game_detail/reduced_timeline",
            }
            for key in ordered_keys
        ],
    }
    return selected, coverage


def _decision_windows(game_detail: dict[str, Any], limit: int = MAX_DECISION_WINDOWS) -> list[dict[str, Any]]:
    windows, _coverage = _decision_windows_with_coverage(game_detail, limit)
    return windows


def _opponent_evidence_walls(
    game_detail: dict[str, Any],
    untapped_replay: dict[str, Any],
    meta_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    arena_observed = [
        {**card, "source": "arena_log", "confidence": "observed"}
        for card in _observed_opponent_cards(game_detail)[:MAX_OPPONENT_CARDS]
    ]
    untapped_observed = _untapped_opponent_cards(untapped_replay)[:MAX_OPPONENT_CARDS]
    inferred_meta = _inferred_meta_opponent(meta_snapshot)[:8]
    constraints = _corroboration_constraints(untapped_replay)
    # Keep empty source lists present so chatbots see explicit walls, not omitted keys.
    payload = {
        "arena_observed": arena_observed,
        "untapped_observed": untapped_observed,
        "inferred_meta": inferred_meta,
        "corroboration_constraints": constraints,
        "untapped_replay_summary": _untapped_summary_manifest(untapped_replay),
        "matchup_summary_ref": f"{START_HERE_FILENAME}#/matchup" if isinstance(meta_snapshot, dict) else None,
        "source_wall_note": (
            "Keep arena_observed, untapped_observed, and inferred_meta separate. "
            "Do not present inferred or uncorroborated Untapped cards as Arena-observed facts."
        ),
    }
    return {
        key: value
        for key, value in payload.items()
        if value is not None and value != {}
    }


def _untapped_opponent_cards(untapped_replay: dict[str, Any]) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for artifact in untapped_replay.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        parsed = artifact.get("parsed_payload") if isinstance(artifact.get("parsed_payload"), dict) else {}
        corroboration = parsed.get("corroboration") if isinstance(parsed.get("corroboration"), dict) else {}
        if str(corroboration.get("status") or "").lower() not in {"", "matched"}:
            continue
        for deck in parsed.get("decks") or []:
            if not isinstance(deck, dict):
                continue
            role = str(deck.get("role") or deck.get("seat_role") or deck.get("owner") or "").lower()
            if role and role not in {"opponent", "opposing", "enemy"}:
                # If role is player/local, skip; if unknown, still include under untapped with low confidence.
                if "player" in role or "you" in role or "self" in role:
                    continue
            for entry in deck.get("cards") or deck.get("mainboard") or []:
                if not isinstance(entry, dict):
                    continue
                name = _prefer_card_name(entry.get("name") or entry.get("card_name"))
                if not name or name in seen:
                    continue
                seen.add(name)
                cards.append(
                    {
                        "name": name,
                        "count": entry.get("count"),
                        "source": "untapped_replay",
                        "confidence": "observed" if role in {"opponent", "opposing", "enemy"} else "unknown",
                        "deck_name": deck.get("name"),
                    }
                )
                if len(cards) >= MAX_OPPONENT_CARDS:
                    return cards
        # Some payloads expose opponent cards only in summary deck_names / comparison.
        summary = parsed.get("summary") if isinstance(parsed.get("summary"), dict) else {}
        for name in summary.get("opponent_card_names") or []:
            cleaned = _prefer_card_name(name)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                cards.append(
                    {
                        "name": cleaned,
                        "source": "untapped_replay",
                        "confidence": "observed",
                    }
                )
    return cards


def _inferred_meta_opponent(meta_snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(meta_snapshot, dict):
        return []
    matches = meta_snapshot.get("matches") if isinstance(meta_snapshot.get("matches"), dict) else {}
    result = []
    for item in (matches.get("opponent_archetype_matches") or [])[:5]:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("archetype") or item.get("deck_name")
        if not name:
            continue
        result.append(
            {
                "name": str(name),
                "source": "meta_inferred",
                "confidence": "inferred",
                "score": item.get("score") or item.get("overlap") or item.get("confidence"),
                "note": "Archetype/meta match — not proof of this game's list.",
            }
        )
    return result


def _corroboration_constraints(untapped_replay: dict[str, Any]) -> list[dict[str, Any]]:
    constraints: list[dict[str, Any]] = []
    for artifact in untapped_replay.get("summary") or []:
        if not isinstance(artifact, dict):
            continue
        corroboration = artifact.get("corroboration") if isinstance(artifact.get("corroboration"), dict) else {}
        status = str(corroboration.get("status") or "").lower()
        if not status:
            continue
        if status in {"matched", "match", "ok", "confirmed"}:
            continue
        constraints.append(
            _drop_empty(
                {
                    "status": corroboration.get("status"),
                    "source_url": artifact.get("source_url"),
                    "notes": corroboration.get("notes") or [],
                    "constraint": (
                        "Untapped replay is not fully corroborated with the Arena log for this game. "
                        "Do not treat Untapped decks/cards as confirmed for this match."
                    ),
                }
            )
        )
    # Also scan full artifacts if summary omitted status.
    if not constraints:
        for artifact in untapped_replay.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            parsed = artifact.get("parsed_payload") if isinstance(artifact.get("parsed_payload"), dict) else {}
            corroboration = parsed.get("corroboration") if isinstance(parsed.get("corroboration"), dict) else {}
            status = str(corroboration.get("status") or "").lower()
            if status and status not in {"matched", "match", "ok", "confirmed", ""}:
                constraints.append(
                    _drop_empty(
                        {
                            "status": corroboration.get("status"),
                            "source_url": artifact.get("source_url"),
                            "notes": corroboration.get("notes") or [],
                            "constraint": (
                                "Untapped replay is not fully corroborated with the Arena log for this game. "
                                "Do not treat Untapped decks/cards as confirmed for this match."
                            ),
                        }
                    )
                )
    return constraints[:6]


def _matchup_one_pager(
    game_detail: dict[str, Any],
    untapped_replay: dict[str, Any],
    meta_snapshot: dict[str, Any] | None,
) -> dict[str, Any] | None:
    meta = _meta_matches_manifest(meta_snapshot) if meta_snapshot else None
    player_matches = (meta or {}).get("player_deck_matches") or []
    opponent_matches = (meta or {}).get("opponent_archetype_matches") or []
    untapped_decks = []
    for item in (untapped_replay.get("summary") or []):
        if not isinstance(item, dict):
            continue
        corroboration = item.get("corroboration") if isinstance(item.get("corroboration"), dict) else {}
        if str(corroboration.get("status") or "").lower() not in {"", "matched"}:
            continue
        summary = item.get("summary") if isinstance(item.get("summary"), dict) else {}
        for name in summary.get("deck_names") or []:
            if name and name not in untapped_decks:
                untapped_decks.append(name)
    if not meta and not untapped_decks:
        return None
    quality = (meta_snapshot or {}).get("quality") if isinstance(meta_snapshot, dict) else None
    stale = False
    if isinstance(quality, dict):
        stale = bool(quality.get("stale") or quality.get("status") == "stale")
    elif isinstance(quality, str):
        stale = quality.lower() == "stale"
    player_shell = None
    if player_matches and isinstance(player_matches[0], dict):
        player_shell = player_matches[0].get("name") or player_matches[0].get("archetype")
    opponent_shell = None
    if opponent_matches and isinstance(opponent_matches[0], dict):
        opponent_shell = opponent_matches[0].get("name") or opponent_matches[0].get("archetype")
    elif untapped_decks:
        opponent_shell = untapped_decks[0]
    return _drop_empty(
        {
            "format": "ranked_bo1_standard",
            "player_shell_guess": player_shell,
            "opponent_shell_guess": opponent_shell,
            "player_deck_matches": player_matches[:3],
            "opponent_archetype_matches": opponent_matches[:3],
            "untapped_deck_names": untapped_decks[:6],
            "top_meta_archetypes": ((meta or {}).get("top_archetypes") or [])[:3],
            "full_meta_ref": (meta or {}).get("full_meta_ref"),
            "meta_stale": stale,
            "meta_captured_at": (meta or {}).get("captured_at"),
            "sources": _drop_empty(
                {
                    "meta": bool(meta),
                    "untapped_replay": bool(untapped_decks or (untapped_replay.get("artifact_count") or 0)),
                    "arena_log": True,
                }
            ),
            "note": (
                "Light matchup context only. Shell guesses are inferred from meta/replay overlap, "
                "not guaranteed for this game unless corroborated."
            ),
        }
    )


# Nested GRE payment/mana graphs — never forward full structures into START-HERE.
_PAYMENT_GRAPH_KEYS = frozenset(
    {
        "auto_tap_solutions",
        "autoTapSolution",
        "autoTapActionsReq",
        "autoTapActions",
        "auto_tap_actions",
        "auto_tap_response",
        "manaPaymentOptions",
        "manaPaymentOption",
        "mana_payment_option",
        "mana_payment_options",
        "manaSelections",
        "mana_selections",
        "paymentActions",
        "payment_actions",
        "paymentSelection",
        "payment_selection",
    }
)

# Safe meta keys for decision_windows when a decision_package is already present.
_DECISION_WINDOW_META_KEYS = frozenset(
    {
        "source",
        "prompt",
        "allow_cancel",
        "allow_undo",
        "mulligan_type",
        "hand_size",
        "context",
        "option_context",
        "min_selection",
        "max_selection",
        "group_type",
        "effect_cost_type",
        "optional_action_types",
        "linked_option_kind",
        "auto_tap_accepted",
    }
)


def _decision_window_meta_details(details: dict[str, Any]) -> dict[str, Any]:
    """Tiny metadata only — payment graphs live as decision_package.payment flags."""
    meta: dict[str, Any] = {}
    for key in _DECISION_WINDOW_META_KEYS:
        value = details.get(key)
        if value not in (None, [], {}):
            meta[key] = value
    payment_flag = _compact_payment_flag(details.get("payment") or details.get("payment_evidence"))
    if payment_flag:
        meta["payment"] = payment_flag
    return meta


def _compact_payment_flag(value: Any) -> dict[str, Any] | None:
    """Collapse any payment evidence to {present, source_key?} only."""
    if value in (None, False, [], {}):
        return None
    if value is True:
        return {"present": True}
    if isinstance(value, dict):
        if value.get("present") is False and not value.get("has_payment_evidence"):
            return None
        payload: dict[str, Any] = {"present": True}
        source_key = value.get("source_key")
        if isinstance(source_key, str) and source_key:
            payload["source_key"] = source_key
        elif value.get("has_payment_evidence"):
            payload["source_key"] = "payment_evidence"
        return payload
    return {"present": True}


def _compact_action_list_item(item: dict[str, Any]) -> dict[str, Any]:
    """Label/availability only — strip nested mana graphs from action rows."""
    compact = {
        "label": item.get("label") or item.get("name") or item.get("card_name"),
        "availability": item.get("availability"),
        "action_type": item.get("action_type") or item.get("actionType"),
    }
    if item.get("payment_evidence") or item.get("autoTapSolution") or item.get("manaPaymentOptions"):
        compact["payment"] = {"present": True}
    mana_cost = item.get("mana_cost")
    if isinstance(mana_cost, dict) and mana_cost.get("text"):
        compact["mana_cost_text"] = str(mana_cost.get("text"))[:32]
    return {key: value for key, value in compact.items() if value not in (None, "", [], {})}


def _compact_event_details(value: Any, max_list_items: int = 12) -> Any:
    if not isinstance(value, (dict, list)):
        return value
    if isinstance(value, list):
        compact = [
            _compact_event_details(item, max_list_items=max_list_items) for item in value[:max_list_items]
        ]
        if len(value) > max_list_items:
            compact.append({"omitted_count": len(value) - max_list_items})
        return compact
    keep: dict[str, Any] = {}
    for key, item in value.items():
        if key in {"raw", "payload"}:
            continue
        if key == "oracle_text" and isinstance(item, str) and len(item) > 500:
            keep[key] = item[:500].rstrip() + "..."
            continue
        if key == "decision_package" and isinstance(item, dict):
            keep[key] = _compact_decision_package(item)
            continue
        if key in {"payment", "payment_evidence"}:
            flag = _compact_payment_flag(item)
            if flag:
                keep["payment"] = flag
            continue
        if key in _PAYMENT_GRAPH_KEYS:
            if item not in (None, [], {}, False):
                keep["payment"] = keep.get("payment") or {"present": True, "source_key": key}
            continue
        if key in {
            "available_actions",
            "excluded_prompt_actions",
            "inactive_actions",
            "unconfirmed_prompt_actions",
            "payment_actions",
        } and isinstance(item, list):
            rows = [
                _compact_action_list_item(row)
                for row in item[:max_list_items]
                if isinstance(row, dict)
            ]
            rows = [row for row in rows if row]
            if len(item) > max_list_items:
                rows.append({"omitted_count": len(item) - max_list_items})
            if rows:
                keep[key] = rows
            continue
        if key == "mana_cost" and isinstance(item, dict):
            # Keep short text cost only (e.g. "{U}"), never full color arrays/object graphs.
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                keep[key] = {"text": text.strip()[:32]}
            continue
        keep[key] = _compact_event_details(item, max_list_items=max_list_items)
    return {
        key: item
        for key, item in keep.items()
        if item not in (None, [], {})
    }


def _observed_opponent_cards(game_detail: dict[str, Any]) -> list[dict[str, Any]]:
    game = game_detail.get("game") or {}
    opponent_seat = str(game.get("opponent_seat_id") or "")
    observed: dict[str, dict[str, Any]] = {}
    for snapshot in game_detail.get("snapshots") or []:
        if not isinstance(snapshot, dict):
            continue
        for zone_name in ("battlefield", "graveyards", "known_hands"):
            zone = snapshot.get(zone_name)
            if not isinstance(zone, dict) or not opponent_seat:
                continue
            for card in zone.get(opponent_seat, []) or []:
                _record_observed_card(observed, card, zone_name, snapshot)
        for card in snapshot.get("stack") or []:
            if isinstance(card, dict) and str(card.get("controller_seat_id") or card.get("owner_seat_id") or "") == opponent_seat:
                _record_observed_card(observed, card, "stack", snapshot)
    return sorted(observed.values(), key=lambda item: (item["name"], item["first_turn"] or 999))


def _record_observed_card(
    observed: dict[str, dict[str, Any]],
    card: Any,
    zone_name: str,
    snapshot: dict[str, Any],
) -> None:
    if not isinstance(card, dict):
        return
    name = _clean_card_name(card.get("card_name") or card.get("label"))
    if not name:
        return
    item = observed.setdefault(
        name,
        {
            "name": name,
            "zones": [],
            "first_turn": snapshot.get("turn"),
            "first_snapshot_index": snapshot.get("index"),
        },
    )
    if zone_name not in item["zones"]:
        item["zones"].append(zone_name)
    turn = snapshot.get("turn")
    if turn is not None and (item.get("first_turn") is None or turn < item["first_turn"]):
        item["first_turn"] = turn
        item["first_snapshot_index"] = snapshot.get("index")


def _final_board_summary(game_detail: dict[str, Any]) -> dict[str, Any] | None:
    snapshots = [snapshot for snapshot in game_detail.get("snapshots") or [] if isinstance(snapshot, dict)]
    if not snapshots:
        return None
    snapshot = snapshots[-1]
    game = game_detail.get("game") or {}
    return {
        "snapshot_index": snapshot.get("index"),
        "entry_index": snapshot.get("entry_index"),
        "turn": snapshot.get("turn"),
        "turn_label": f"T{snapshot.get('turn')}" if snapshot.get("turn") is not None else None,
        "phase": snapshot.get("phase"),
        "step": snapshot.get("step"),
        "active_player": _seat_role(snapshot.get("active_player"), game_detail),
        "life_totals": _seat_map(snapshot.get("life_totals"), game),
        "hand_counts": _seat_map(snapshot.get("hand_counts"), game),
        "battlefield": _zone_summary(snapshot.get("battlefield"), game),
        "graveyards": _zone_summary(snapshot.get("graveyards"), game),
        "stack": _flat_zone_summary(snapshot.get("stack")),
        "exile": _flat_zone_summary(snapshot.get("exile")),
    }


def _seat_role(seat: Any, game_detail: dict[str, Any]) -> str | None:
    game = game_detail.get("game") or {}
    if seat == game.get("player_seat_id"):
        return "Player"
    if seat == game.get("opponent_seat_id"):
        return "Opponent"
    if seat is None:
        return None
    return f"Seat {seat}"


def _seat_map(value: Any, game: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for seat, item in value.items():
        label = "Player" if str(seat) == str(game.get("player_seat_id")) else "Opponent" if str(seat) == str(game.get("opponent_seat_id")) else f"Seat {seat}"
        result[label] = item
    return result


def _zone_summary(value: Any, game: dict[str, Any]) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for seat, cards in value.items():
        label = "Player" if str(seat) == str(game.get("player_seat_id")) else "Opponent" if str(seat) == str(game.get("opponent_seat_id")) else f"Seat {seat}"
        result[label] = _card_names(cards)
    return result


def _flat_zone_summary(value: Any) -> list[str]:
    return _card_names(value if isinstance(value, list) else [])


def _card_names(cards: Any) -> list[str]:
    names = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        name = _clean_card_name(card.get("card_name") or card.get("label"))
        if name:
            names.append(name)
    return names


def _clean_card_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    name = re.sub(r"\s+\[[^\]]+\]$", "", value).strip()
    lower = name.lower()
    if (
        lower.startswith("card grp ")
        or lower.startswith("object ")
        or lower == "unknown card"
        or re.fullmatch(r"object\s+\d+", lower)
        or re.fullmatch(r"card\s+grp\s+\d+", lower)
    ):
        return None
    return name


def _nearest_snapshot_index(game_detail: dict[str, Any], entry_index: Any) -> int | None:
    if not isinstance(entry_index, int):
        return None
    selected = None
    for snapshot in game_detail.get("snapshots") or []:
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("entry_index"), int):
            continue
        if snapshot["entry_index"] <= entry_index:
            selected = snapshot.get("index")
        else:
            break
    return selected


def _turn_sort_key(value: str) -> tuple[int, int]:
    if value == "opening":
        return (-1, 0)
    if value == "unknown":
        return (1, 0)
    try:
        return (0, int(value))
    except ValueError:
        return (1, 0)


def _packet_game_detail(game_detail: dict[str, Any]) -> dict[str, Any]:
    detail = {
        key: game_detail[key]
        for key in (
            "game",
            "timeline",
            "reduced_timeline",
            "snapshots",
            "deck",
            "parser_evidence",
            "analysis",
        )
        if key in game_detail
    }
    analysis = detail.get("analysis")
    if isinstance(analysis, dict):
        detail["analysis"] = {
            key: value
            for key, value in analysis.items()
            if key
            not in {
                "loss_causes",
                "decision_reviews",
                "uncertainties",
                "practice_takeaways",
            }
        }
    return detail


def _filename_safe(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")
    return safe or "game"


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
