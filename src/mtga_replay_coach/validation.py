from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from mtga_replay_coach.evidence import parser_evidence_payload
from mtga_replay_coach.log_parser import GameSummary


def validation_report_payload(
    games: Iterable[GameSummary],
    review_games: Iterable[GameSummary] | None = None,
) -> dict[str, Any]:
    all_games = list(games)
    selected_games = list(review_games) if review_games is not None else all_games
    game_payloads = [_game_validation_payload(game) for game in selected_games]
    totals = _totals(all_games, game_payloads)
    return {
        "summary": totals,
        "missing_real_log_cases": _missing_real_log_cases(totals),
        "warning_counts": _warning_counts(game_payloads),
        "games": game_payloads,
    }


def _game_validation_payload(game: GameSummary) -> dict[str, Any]:
    evidence = parser_evidence_payload(game)
    return {
        "match_id": game.match_id,
        "result": game.result,
        "turns": game.max_turn,
        "ranked_bo1_standard_candidate": game.ranked_bo1_standard_candidate,
        "coverage_level": evidence["coverage_level"],
        "reduced_timeline_events": evidence["reduced_timeline_events"],
        "snapshots": evidence["snapshots"],
        "combat_events": evidence["combat_events"],
        "combat_snapshot_cards": evidence["combat_snapshot_cards"],
        "damage_assignment_cards": evidence["damage_assignment_cards"],
        "marked_damage_cards": evidence["marked_damage_cards"],
        "multi_blocker_attackers": evidence["multi_blocker_attackers"],
        "non_player_attack_targets": evidence["non_player_attack_targets"],
        "player_decision_events": evidence["player_decision_events"],
        "warnings": evidence["warnings"],
    }


def _totals(
    all_games: list[GameSummary],
    game_payloads: list[dict[str, Any]],
) -> dict[str, Any]:
    coverage_counts = Counter(
        str(game["coverage_level"]) for game in game_payloads
    )
    return {
        "games_scanned": len(all_games),
        "ranked_bo1_standard_games": sum(
            1 for game in all_games
            if game.ranked_bo1_standard_candidate
        ),
        "ranked_bo1_standard_losses": sum(
            1 for game in all_games
            if game.ranked_bo1_standard_candidate and game.result == "lost"
        ),
        "review_games": len(game_payloads),
        "coverage_counts": dict(sorted(coverage_counts.items())),
        "combat_events": _sum(game_payloads, "combat_events"),
        "combat_snapshot_cards": _sum(game_payloads, "combat_snapshot_cards"),
        "damage_assignment_cards": _sum(game_payloads, "damage_assignment_cards"),
        "marked_damage_cards": _sum(game_payloads, "marked_damage_cards"),
        "multi_blocker_attackers": _sum(game_payloads, "multi_blocker_attackers"),
        "non_player_attack_targets": _sum(game_payloads, "non_player_attack_targets"),
        "player_decision_events": _sum(game_payloads, "player_decision_events"),
    }


def _sum(game_payloads: list[dict[str, Any]], key: str) -> int:
    return sum(int(game.get(key) or 0) for game in game_payloads)


def _missing_real_log_cases(totals: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if not totals["review_games"]:
        missing.append("No games matched the validation filters.")
        return missing
    if not totals["damage_assignment_cards"]:
        missing.append(
            "No per-target combat damage assignment examples were found in the scanned review games."
        )
    if not totals["multi_blocker_attackers"]:
        missing.append(
            "No real multi-blocker attacker examples were found in the scanned review games."
        )
    if not totals["non_player_attack_targets"]:
        missing.append(
            "No real battle or planeswalker attack-target examples were found in the scanned review games."
        )
    return missing


def _warning_counts(game_payloads: list[dict[str, Any]]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for game in game_payloads:
        warnings = game.get("warnings")
        if not isinstance(warnings, list):
            continue
        for warning in warnings:
            if isinstance(warning, str):
                counts[warning] += 1
    return dict(sorted(counts.items()))
