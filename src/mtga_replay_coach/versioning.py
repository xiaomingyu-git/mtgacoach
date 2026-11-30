from __future__ import annotations

from typing import Any


PARSER_CONTRACT_VERSION = "replaycoach.parser-evidence.v3"
GAME_PROVENANCE_SCHEMA = "replaycoach.game-provenance.v1"
EVIDENCE_METRICS_SCHEMA = "replaycoach.evidence-metrics.v1"

# Reprocessing may improve interpretation or causal attribution without increasing
# every count. These are the dimensions in which losing rows would mean losing
# source evidence available to a future coach.
CORE_EVIDENCE_METRICS = (
    "raw_event_count",
    "timeline_events",
    "reduced_timeline_events",
    "snapshots",
    "deck_entries",
    "deck_copies",
    "named_reduced_events",
    "player_choice_events",
    "combat_events",
    "opening_fact_count",
)


def evidence_metrics(detail: dict[str, Any]) -> dict[str, int | str]:
    game = detail.get("game") if isinstance(detail.get("game"), dict) else {}
    timeline = [item for item in detail.get("timeline") or [] if isinstance(item, dict)]
    reduced = [item for item in detail.get("reduced_timeline") or [] if isinstance(item, dict)]
    snapshots = [item for item in detail.get("snapshots") or [] if isinstance(item, dict)]
    deck = [item for item in detail.get("deck") or [] if isinstance(item, dict)]
    opening = game.get("log_stats", {}).get("opening_facts") or detail.get("opening_facts") or {}
    parser_evidence = detail.get("parser_evidence") or game.get("parser_evidence") or {}

    interaction_links = 0
    named_reduced = 0
    player_choices = 0
    combat_events = 0
    available_action_events = 0
    for event in reduced:
        kind = str(event.get("kind") or "").casefold()
        if event.get("card_name") or event.get("source_card_name"):
            named_reduced += 1
        if "choice" in kind or kind == "performed_action":
            player_choices += 1
        # A noncombat damage event during combat still contributes evidence about that window.
        phase = str(event.get("phase") or "").casefold()
        step = str(event.get("step") or "").casefold()
        damage_during_combat = kind == "damage" and (
            "combat" in phase or (not phase and ("combat" in step or "damage" in step))
        )
        if damage_during_combat or any(marker in kind for marker in ("attack", "block", "combat", "damage_assignment")):
            combat_events += 1
        if "available" in kind or kind in {"performed_action", "player_choice"}:
            available_action_events += 1
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        chain = details.get("resolution_chain") if isinstance(details.get("resolution_chain"), dict) else {}
        interaction_links += len([item for item in chain.get("links") or [] if isinstance(item, dict)])

    snapshot_zone_observations = 0
    for snapshot in snapshots:
        for key in ("battlefield", "graveyards", "known_hands", "stack", "exile"):
            value = snapshot.get(key)
            if isinstance(value, list):
                snapshot_zone_observations += len(value)
            elif isinstance(value, dict):
                snapshot_zone_observations += sum(
                    len(items) for items in value.values() if isinstance(items, list)
                )

    return {
        "schema": EVIDENCE_METRICS_SCHEMA,
        "raw_event_count": _nonnegative_int(game.get("raw_event_count")),
        "timeline_events": len(timeline),
        "reduced_timeline_events": len(reduced),
        "snapshots": len(snapshots),
        "snapshot_zone_observations": snapshot_zone_observations,
        "deck_entries": len(deck),
        "deck_copies": sum(_nonnegative_int(item.get("count")) for item in deck),
        "named_reduced_events": named_reduced,
        "player_choice_events": player_choices,
        "combat_events": combat_events,
        "available_action_events": available_action_events,
        "opening_fact_count": _nonempty_leaf_count(opening),
        "parser_evidence_fact_count": _nonempty_leaf_count(parser_evidence),
        "interaction_chain_links": interaction_links,
    }


def evidence_quality_score(metrics_or_detail: dict[str, Any]) -> int:
    metrics = (
        metrics_or_detail
        if metrics_or_detail.get("schema") == EVIDENCE_METRICS_SCHEMA
        else evidence_metrics(metrics_or_detail)
    )
    # Completeness score only. It must never be treated as gameplay analysis.
    weights = {
        "raw_event_count": 1,
        "timeline_events": 2,
        "reduced_timeline_events": 6,
        "snapshots": 12,
        "snapshot_zone_observations": 1,
        "deck_entries": 10,
        "deck_copies": 2,
        "named_reduced_events": 8,
        "player_choice_events": 16,
        "combat_events": 12,
        "available_action_events": 10,
        "opening_fact_count": 20,
        "parser_evidence_fact_count": 4,
        "interaction_chain_links": 8,
    }
    return sum(_nonnegative_int(metrics.get(key)) * weight for key, weight in weights.items())


def compare_game_evidence(
    current_detail: dict[str, Any],
    candidate_detail: dict[str, Any],
    *,
    current_parser_version: str | None = None,
    candidate_parser_version: str | None = None,
) -> dict[str, Any]:
    current = evidence_metrics(current_detail)
    candidate = evidence_metrics(candidate_detail)
    improvements = {
        key: {"before": _nonnegative_int(current.get(key)), "after": _nonnegative_int(candidate.get(key))}
        for key in current
        if key != "schema" and _nonnegative_int(candidate.get(key)) > _nonnegative_int(current.get(key))
    }
    regressions = {
        key: {"before": _nonnegative_int(current.get(key)), "after": _nonnegative_int(candidate.get(key))}
        for key in CORE_EVIDENCE_METRICS
        if _nonnegative_int(candidate.get(key)) < _nonnegative_int(current.get(key))
    }
    parser_upgrade = bool(
        candidate_parser_version
        and candidate_parser_version != current_parser_version
        and candidate_parser_version == PARSER_CONTRACT_VERSION
    )
    promote = not regressions and bool(improvements or parser_upgrade)
    return {
        "schema": "replaycoach.evidence-comparison.v1",
        "promote": promote,
        "reason": (
            "core_evidence_regression"
            if regressions
            else "strict_evidence_improvement"
            if improvements
            else "lossless_parser_contract_upgrade"
            if parser_upgrade
            else "no_material_change"
        ),
        "current_metrics": current,
        "candidate_metrics": candidate,
        "current_score": evidence_quality_score(current),
        "candidate_score": evidence_quality_score(candidate),
        "improvements": improvements,
        "core_regressions": regressions,
        "core_metrics": list(CORE_EVIDENCE_METRICS),
    }


def game_provenance(
    *,
    catalog_fingerprint: str | None,
    archives: list[dict[str, Any]],
    parser_contract_version: str = PARSER_CONTRACT_VERSION,
) -> dict[str, Any]:
    sources = sorted(
        (
            {
                "archive_id": str(item.get("archive_id") or ""),
                "sha256": str(item.get("sha256") or ""),
                "capture_version": item.get("capture_version"),
                "capture_consistent": (
                    bool(item.get("capture_consistent"))
                    if item.get("capture_consistent") is not None
                    else None
                ),
            }
            for item in archives
            if item.get("archive_id") or item.get("sha256")
        ),
        key=lambda item: (item["sha256"], item["archive_id"]),
    )
    return {
        "schema": GAME_PROVENANCE_SCHEMA,
        "parser_contract_version": parser_contract_version,
        "catalog_fingerprint": catalog_fingerprint or "none",
        "source_archives": sources,
        "source_archive_sha256s": sorted({item["sha256"] for item in sources if item["sha256"]}),
    }


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _nonempty_leaf_count(value: Any) -> int:
    if isinstance(value, dict):
        return sum(_nonempty_leaf_count(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_nonempty_leaf_count(item) for item in value)
    return 0 if value in (None, "", False, [], {}) else 1
