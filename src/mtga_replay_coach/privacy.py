from __future__ import annotations

import json
from typing import Any


def privacy_preview_payload(
    game_detail: dict[str, Any],
    external_artifacts: list[dict[str, Any]],
    meta_snapshot: dict[str, Any] | None,
    import_payload: dict[str, Any] | None = None,
    packet_preview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    external_preview = _artifact_preview(external_artifacts)
    meta_preview = _meta_preview(meta_snapshot)
    section_values = [
        (
            "game",
            "Game summary",
            game_detail.get("game"),
            "match metadata, result, seat labels, and log-derived stats",
            None,
        ),
        (
            "deck",
            "Player deck",
            game_detail.get("deck"),
            "parsed main-deck cards when Arena exposed them",
            _count_items(game_detail.get("deck")),
        ),
        (
            "analysis",
            "Deterministic analysis",
            game_detail.get("analysis"),
            "local summary and pivotal-turn candidates",
            None,
        ),
        (
            "parser_evidence",
            "Parser confidence",
            game_detail.get("parser_evidence"),
            "coverage warnings and parsed-evidence diagnostics",
            None,
        ),
        (
            "snapshots",
            "Board snapshots",
            _snapshot_preview(game_detail.get("snapshots")),
            "final and pivot-near battlefield snapshots",
            _count_items(game_detail.get("snapshots")),
        ),
        (
            "timeline",
            "Reduced timeline",
            _timeline_preview(game_detail.get("reduced_timeline")),
            "compact chronological game events",
            _count_items(game_detail.get("reduced_timeline")),
        ),
        (
            "external_replay_artifacts",
            "Untapped/replay evidence",
            external_preview,
            "attached public replay summaries and corroboration",
            len(external_artifacts),
        ),
        (
            "meta_snapshot",
            "Current meta context",
            meta_preview,
            "BO1 Standard meta snapshot and closest deck matches",
            1 if meta_preview else 0,
        ),
    ]
    sections = [
        _section_estimate(section_id, label, value, detail, count)
        for section_id, label, value, detail, count in section_values
    ]
    prompt_like_payload = {
        section_id: value
        for section_id, _label, value, _detail, _count in section_values
        if _has_content(value)
    }
    text = _json_text(prompt_like_payload)
    exact_preview = packet_preview if isinstance(packet_preview, dict) else {}
    packet_privacy = exact_preview.get("privacy") if isinstance(exact_preview.get("privacy"), dict) else {}
    result = {
        "estimated_tokens": exact_preview.get("estimated_tokens") or _estimate_tokens(text),
        "estimated_characters": exact_preview.get("estimated_characters") or len(text),
        "estimate_method": exact_preview.get("estimate_method") or "Approximate tokens use compact JSON character count / 4; exact model tokenization will vary.",
        "sections": sections,
        "redaction": {
            "player_names_redacted": bool(packet_privacy.get("export_time_redaction")) or _names_redacted(game_detail.get("game")),
            "raw_logs_included": bool(packet_privacy.get("raw_logs_included", False)),
            "api_key_included": False,
            "third_party_credentials_included": bool(packet_privacy.get("credentials_included", False)),
            "privacy_gate_passed": packet_privacy.get("safe") if packet_privacy else None,
        },
        "content_id": exact_preview.get("content_id"),
        "bundle_files": exact_preview.get("files") or [],
        "provenance": exact_preview.get("provenance") or {},
        "meta_snapshot": meta_preview,
        "included_sections": [
            "game summary",
            "player deck when parsed",
            "deterministic analysis",
            "parser confidence",
            "final and pivot-near board snapshots",
            "reduced timeline",
            "attached Untapped replay summaries",
            "current BO1 Standard meta snapshot",
        ],
        "counts": {
            "timeline_events": len(game_detail.get("reduced_timeline") or []),
            "snapshots": len(game_detail.get("snapshots") or []),
            "external_artifacts": len(external_artifacts),
            "meta_snapshot": 1 if meta_snapshot else 0,
        },
        "notes": [
            "Raw Arena logs are archived locally but are not sent by default.",
            "Untapped replay payloads are summarized with provenance; fetched raw replay logs are not sent by default.",
            "Meta context is matchup context, not replay evidence.",
        ],
    }
    return result


def _section_estimate(
    section_id: str,
    label: str,
    value: Any,
    detail: str,
    count: int | None,
) -> dict[str, Any]:
    included = _has_content(value)
    text = _json_text(value) if included else ""
    section: dict[str, Any] = {
        "id": section_id,
        "label": label,
        "included": included,
        "estimated_tokens": _estimate_tokens(text) if included else 0,
        "estimated_characters": len(text),
        "detail": detail,
    }
    if count is not None:
        section["count"] = count
    return section


def _json_text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _has_content(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, tuple, set, dict, str, bytes)):
        return bool(value)
    return True


def _count_items(value: Any) -> int | None:
    if isinstance(value, (list, tuple, set, dict)):
        return len(value)
    return None


def _snapshot_preview(value: Any) -> list[Any]:
    if not isinstance(value, list):
        return []
    if len(value) <= 4:
        return value
    return [value[0], *value[-3:]]


def _timeline_preview(value: Any) -> list[Any]:
    if not isinstance(value, list):
        return []
    return value[:220]


def _artifact_preview(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    preview = []
    for artifact in artifacts:
        parsed = artifact.get("parsed_payload") if isinstance(artifact, dict) else {}
        if not isinstance(parsed, dict):
            parsed = {}
        preview.append(
            {
                "source_type": artifact.get("source_type"),
                "source_url": artifact.get("source_url"),
                "confidence": artifact.get("confidence"),
                "summary": parsed.get("summary"),
                "corroboration": parsed.get("corroboration"),
                "comparison": parsed.get("comparison"),
            }
        )
    return preview


def _meta_preview(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    return {
        "source_name": snapshot.get("source_name"),
        "source_url": snapshot.get("source_url"),
        "captured_at": snapshot.get("captured_at"),
        "summary": snapshot.get("summary"),
        "matches": snapshot.get("matches"),
        "decklists": (snapshot.get("decklists") or [])[:10],
    }

def _names_redacted(game: Any) -> bool:
    if not isinstance(game, dict):
        return False
    names = [game.get("player_name"), game.get("opponent_name")]
    return all(name in (None, "", "redacted") for name in names)
