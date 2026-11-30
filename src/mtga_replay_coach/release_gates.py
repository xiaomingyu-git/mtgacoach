from __future__ import annotations

import hashlib
import json
import zipfile
from io import BytesIO
from typing import Any

from mtga_replay_coach.card_catalog import CardCatalog
from mtga_replay_coach.coach_packet import (
    ARENA_REPLAY_FILENAME,
    PACKET_MANIFEST_FILENAME,
    START_HERE_FILENAME,
    _decode_snapshot_table,
    _packet_game_detail,
    _sanitize_packet_value,
    build_coach_packet,
    build_coach_packet_bundle,
)


def validate_coach_packet_release(
    import_payload: dict[str, Any],
    game_detail: dict[str, Any],
    external_artifacts: list[dict[str, Any]],
    *,
    meta_snapshot: dict[str, Any] | None = None,
    removal_snapshot: dict[str, Any] | None = None,
    card_catalog: CardCatalog | None = None,
) -> dict[str, Any]:
    """Fail-closed packet gate for evidence, privacy, and repeatability.

    This deliberately evaluates transport/evidence invariants only. It does not
    claim to analyze gameplay or replace the repeated blind coaching benchmark.
    """
    first_packet = build_coach_packet(
        import_payload,
        game_detail,
        external_artifacts,
        meta_snapshot=meta_snapshot,
        removal_snapshot=removal_snapshot,
        card_catalog=card_catalog,
    )
    first_bundle = build_coach_packet_bundle(first_packet)
    second_packet = build_coach_packet(
        import_payload,
        game_detail,
        external_artifacts,
        meta_snapshot=meta_snapshot,
        removal_snapshot=removal_snapshot,
        card_catalog=card_catalog,
    )
    second_bundle = build_coach_packet_bundle(second_packet)

    with zipfile.ZipFile(BytesIO(first_bundle["bytes"])) as archive:
        names = set(archive.namelist())
        raw_by_name = {name: archive.read(name) for name in names}
    start = json.loads(raw_by_name[START_HERE_FILENAME])
    arena = json.loads(raw_by_name[ARENA_REPLAY_FILENAME])
    manifest = json.loads(raw_by_name[PACKET_MANIFEST_FILENAME])
    decoded_detail = _decoded_arena_detail(arena["local_game_detail"])
    original_game = game_detail.get("game") if isinstance(game_detail.get("game"), dict) else {}
    player_name = str(original_game.get("player_name") or "").strip()
    opponent_name = str(original_game.get("opponent_name") or "").strip()
    known_names = {
        name: role
        for name, role in ((player_name, "Player"), (opponent_name, "Opponent"))
        if name and name.casefold() not in {"player", "opponent", "redacted"}
    }
    safe_detail = _sanitize_packet_value(game_detail, known_names)
    # Compare against the documented export-time privacy transform and the exact
    # key semantics a JSON attachment exposes (integer seat keys become strings).
    expected_detail = json.loads(json.dumps(_packet_game_detail(safe_detail)))
    coverage = start.get("decision_window_coverage") or {}

    manifest_files = {
        str(item.get("path") or ""): item
        for item in manifest.get("files") or []
        if isinstance(item, dict) and item.get("path")
    }
    manifest_payload_names = names - {PACKET_MANIFEST_FILENAME}
    manifest_entries_exact = set(manifest_files) == manifest_payload_names
    manifest_hashes_exact = manifest_entries_exact and all(
        int(manifest_files[name].get("size_bytes") or -1) == len(raw_by_name[name])
        and str(manifest_files[name].get("sha256") or "")
        == hashlib.sha256(raw_by_name[name]).hexdigest()
        for name in manifest_payload_names
    )
    selected_turns = set(coverage.get("selected_turns") or [])
    decision_turns = set(coverage.get("turns_with_candidates") or [])
    checks = {
        "deterministic_zip_bytes": first_bundle["bytes"] == second_bundle["bytes"],
        "deterministic_content_id": (
            first_bundle.get("content_id") == second_bundle.get("content_id")
            and first_packet.get("content_id") == second_packet.get("content_id")
        ),
        "privacy_gate_safe": bool((first_bundle.get("privacy") or {}).get("safe")),
        "manifest_entries_exact": manifest_entries_exact,
        "manifest_hashes_exact": manifest_hashes_exact,
        "arena_detail_lossless": decoded_detail == expected_detail,
        "mandatory_decisions_preserved": int(coverage.get("mandatory_omitted_count") or 0) == 0,
        "decision_turns_preserved": decision_turns <= selected_turns,
        "full_decision_fallback_present": bool(coverage.get("full_evidence_ref")),
    }
    failures = [name for name, passed in checks.items() if not passed]
    return {
        "schema": "replaycoach.coach-packet-release-gate.v1",
        "status": "passed" if not failures else "failed",
        "passed": not failures,
        "failures": failures,
        "checks": checks,
        "packet_version": first_packet.get("packet_version"),
        "content_id": first_bundle.get("content_id"),
        "file_count": len(names),
        "zip_size_bytes": len(first_bundle["bytes"]),
        "estimated_tokens": first_bundle.get("estimated_tokens"),
        "decision_turn_count": len(decision_turns),
        "selected_decision_turn_count": len(selected_turns),
        "mandatory_decision_count": int(coverage.get("mandatory_candidate_count") or 0),
        "privacy": first_bundle.get("privacy"),
    }


def _decoded_arena_detail(encoded: dict[str, Any]) -> dict[str, Any]:
    result = dict(encoded)
    result["snapshots"] = _decode_snapshot_table(result)
    for key in (
        "snapshot_states",
        "snapshot_card_catalog",
        "snapshot_card_states",
        "snapshot_encoding",
    ):
        result.pop(key, None)
    return result
