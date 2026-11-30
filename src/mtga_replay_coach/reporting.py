from __future__ import annotations

import re
from typing import Any


def report_export_payload(detail: dict[str, Any]) -> dict[str, str]:
    game = detail.get("game", {})
    match_id = str(game.get("match_id") or "game")
    return {
        "filename": f"{_filename_safe(match_id)}-replay-coach.md",
        "markdown": markdown_report_from_detail(detail),
    }


def validation_report_export_payload(import_payload: dict[str, Any]) -> dict[str, str]:
    import_id = str(import_payload.get("import_id") or "import")
    return {
        "filename": f"{_filename_safe(import_id)}-parser-validation.md",
        "markdown": markdown_validation_report_from_import(import_payload),
    }


def markdown_validation_report_from_import(import_payload: dict[str, Any]) -> str:
    report = import_payload.get("validation_report")
    summary = report.get("summary", {}) if isinstance(report, dict) else {}
    lines = [
        f"# MTG Arena Parser Validation - {import_payload.get('import_id', 'unknown import')}",
        "",
        "## Import",
        f"- Source: {import_payload.get('path') or 'unknown'}",
        f"- Log files: {len(import_payload.get('paths') or []) or 1}",
        f"- Entries: {import_payload.get('entries', 'unknown')}",
        f"- JSON entries: {import_payload.get('json_entries', 'unknown')}",
        f"- Detailed logs: {import_payload.get('detailed_logs', 'unknown')}",
        f"- Card records: {import_payload.get('card_records') or 'none'}",
        "",
        "## Summary",
        f"- Games scanned: {summary.get('games_scanned', 0)}",
        f"- Ranked BO1 Standard games: {summary.get('ranked_bo1_standard_games', 0)}",
        f"- Ranked BO1 Standard losses: {summary.get('ranked_bo1_standard_losses', 0)}",
        f"- Review games: {summary.get('review_games', 0)}",
        f"- Coverage: {_coverage_counts_text(summary.get('coverage_counts'))}",
        "- Evidence totals: "
        f"{summary.get('combat_events', 0)} combat events, "
        f"{summary.get('combat_snapshot_cards', 0)} combat-labeled cards, "
        f"{summary.get('damage_assignment_cards', 0)} damage-assignment cards, "
        f"{summary.get('marked_damage_cards', 0)} marked-damage cards, "
        f"{summary.get('multi_blocker_attackers', 0)} multi-blocker attackers, "
        f"{summary.get('non_player_attack_targets', 0)} battle/planeswalker targets",
    ]
    _append_validation_list(
        lines,
        "Missing Real-Log Cases",
        report.get("missing_real_log_cases") if isinstance(report, dict) else [],
    )
    warning_counts = report.get("warning_counts") if isinstance(report, dict) else {}
    lines.extend(["", "## Parser Warnings"])
    if isinstance(warning_counts, dict) and warning_counts:
        for warning, count in sorted(warning_counts.items()):
            lines.append(f"- {count}x {warning}")
    else:
        lines.append("- None.")

    lines.extend(["", "## Game Evidence"])
    games = report.get("games") if isinstance(report, dict) else []
    if isinstance(games, list) and games:
        for game in games:
            if not isinstance(game, dict):
                continue
            lines.append(
                f"- {game.get('match_id', 'unknown match')}: "
                f"{game.get('result', 'unknown')} over {game.get('turns', 'unknown')} turns; "
                f"coverage {game.get('coverage_level', 'unknown')}; "
                f"{game.get('reduced_timeline_events', 0)} reduced events, "
                f"{game.get('snapshots', 0)} snapshots, "
                f"{game.get('damage_assignment_cards', 0)} damage-assignment cards, "
                f"{game.get('multi_blocker_attackers', 0)} multi-blocker attackers, "
                f"{game.get('non_player_attack_targets', 0)} battle/planeswalker targets"
            )
    else:
        lines.append("- No review games matched the validation filters.")
    return "\n".join(lines).rstrip() + "\n"


def markdown_report_from_detail(detail: dict[str, Any]) -> str:
    game = detail.get("game", {})
    analysis = detail.get("analysis", {})
    lines = [
        f"# MTG Arena Replay Coach - {game.get('match_id', 'unknown match')}",
        "",
        "## Game",
        f"- Result: {game.get('result', 'unknown')}",
        f"- Queue: {game.get('queue') or game.get('event_id') or 'unknown'}",
        f"- Turns: {game.get('max_turn', 'unknown')}",
        f"- Ranked BO1 Standard: {_yes_no(game.get('ranked_bo1_standard_candidate'))}",
        "",
    ]
    lines.extend(["## Log-Derived Game Stats", ""])
    _append_log_stats(lines, game.get("log_stats"))
    lines.extend(
        [
            "",
            "## Summary",
            str(analysis.get("game_summary") or "No summary available."),
            "",
        ]
    )

    deck = detail.get("deck", [])
    if isinstance(deck, list) and deck:
        lines.extend(["## Player Deck", ""])
        for card in deck:
            if not isinstance(card, dict):
                continue
            label = card.get("label") or card.get("card_name") or f"card grp {card.get('card_id')}"
            lines.append(f"- {card.get('count', 0)}x {label}")
        lines.append("")

    snapshots = detail.get("snapshots", [])
    if isinstance(snapshots, list) and snapshots:
        lines.extend(["## Final Board Snapshot"])
        lines.extend(_snapshot_lines(snapshots[-1], game))
        lines.append("")

    _append_parser_evidence(lines, detail.get("parser_evidence") or game.get("parser_evidence"))
    lines.extend(["", "## Pivotal Moments"])
    pivots = analysis.get("pivotal_moments", [])
    if pivots:
        for index, pivot in enumerate(pivots, start=1):
            turn = f"T{pivot.get('turn')}" if pivot.get("turn") else "--"
            lines.extend(
                [
                    f"{index}. {turn} [{pivot.get('category', 'pivot')}] {pivot.get('summary', '')}",
                    f"   - Score: {pivot.get('score', 'unknown')}",
                    f"   - Confidence: {pivot.get('confidence', 'unknown')}",
                ]
            )
            evidence = pivot.get("evidence") or []
            for item in evidence:
                lines.append(f"   - Evidence: {item}")
            snapshot = _snapshot_for_pivot(detail, pivot)
            if snapshot is not None:
                for item in _snapshot_lines(snapshot, game):
                    lines.append(f"   - {item}")
    else:
        lines.append("- No pivotal moments were identified.")

    timeline = detail.get("reduced_timeline", [])
    lines.extend(["", "## Reduced Timeline"])
    if timeline:
        for event in timeline:
            turn = f"T{event.get('turn')}" if event.get("turn") else "--"
            lines.append(
                f"- {turn} [{event.get('kind', 'event')}] {event.get('summary', '')}"
            )
    else:
        lines.append("- No reduced timeline events were available.")

    return "\n".join(lines).rstrip() + "\n"


def _append_list(lines: list[str], title: str, items: Any) -> None:
    lines.extend(["", f"## {title}"])
    if isinstance(items, list) and items:
        for item in items:
            lines.append(f"- {item}")
    else:
        lines.append("- None.")


def _append_log_stats(lines: list[str], stats: Any) -> None:
    if not isinstance(stats, dict):
        lines.append("- No log-derived stats were available.")
        return
    if stats.get("first_active_label"):
        lines.append(f"- First active player observed: {stats.get('first_active_label')}")
    if stats.get("winner_label"):
        lines.append(f"- Winner from result evidence: {stats.get('winner_label')}")
    seats = stats.get("seats")
    if isinstance(seats, list) and seats:
        for seat in seats:
            if not isinstance(seat, dict):
                continue
            lines.append(
                "- "
                f"{seat.get('label') or 'Seat'}: "
                f"{seat.get('cards_drawn', 0)} draw(s), "
                f"{seat.get('spells_cast', 0)} spell(s), "
                f"{seat.get('lands_played', 0)} land(s), "
                f"{seat.get('mulligan_choices', 0)} mulligan choice(s), "
                f"life {seat.get('first_life_total', '?')} -> {seat.get('last_life_total', '?')} "
                f"(lost {seat.get('life_lost', 0)}, gained {seat.get('life_gained', 0)})"
            )
    limitations = stats.get("limitations")
    if isinstance(limitations, list) and limitations:
        for limitation in limitations:
            lines.append(f"- Limitation: {limitation}")


def _append_validation_list(lines: list[str], title: str, items: Any) -> None:
    lines.extend(["", f"## {title}"])
    if isinstance(items, list) and items:
        for item in items:
            lines.append(f"- {item}")
    else:
        lines.append("- None.")


def _coverage_counts_text(value: Any) -> str:
    if not isinstance(value, dict) or not value:
        return "none"
    return ", ".join(
        f"{level}={count}"
        for level, count in sorted(value.items(), key=lambda item: str(item[0]))
    )


def _append_parser_evidence(lines: list[str], evidence: Any) -> None:
    lines.extend(["", "## Parser Evidence"])
    if not isinstance(evidence, dict):
        lines.append("- No parser evidence summary was available.")
        return
    lines.append(f"- Coverage: {evidence.get('coverage_level', 'unknown')}")
    lines.append(
        "- Counts: "
        f"{evidence.get('reduced_timeline_events', 0)} reduced events, "
        f"{evidence.get('snapshots', 0)} snapshots, "
        f"{evidence.get('combat_events', 0)} combat events, "
        f"{evidence.get('combat_snapshot_cards', 0)} combat-labeled cards, "
        f"{evidence.get('damage_assignment_cards', 0)} damage-assignment cards"
    )
    warnings = evidence.get("warnings")
    if isinstance(warnings, list) and warnings:
        for warning in warnings:
            lines.append(f"- Warning: {warning}")
    else:
        lines.append("- Warnings: none")


def _snapshot_for_pivot(detail: dict[str, Any], pivot: dict[str, Any]) -> dict[str, Any] | None:
    snapshots = detail.get("snapshots")
    timeline = detail.get("reduced_timeline")
    if not isinstance(snapshots, list) or not snapshots:
        return None
    if not isinstance(timeline, list):
        timeline = []
    event = _event_for_pivot(timeline, pivot)
    entry_index = event.get("entry_index") if isinstance(event, dict) else None
    turn = pivot.get("turn")
    selected = snapshots[0]
    if isinstance(entry_index, int):
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                continue
            snapshot_entry = snapshot.get("entry_index")
            if isinstance(snapshot_entry, int) and snapshot_entry <= entry_index:
                selected = snapshot
            elif isinstance(snapshot_entry, int):
                break
        return selected if isinstance(selected, dict) else None
    if isinstance(turn, int):
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                continue
            snapshot_turn = snapshot.get("turn")
            if isinstance(snapshot_turn, int) and snapshot_turn <= turn:
                selected = snapshot
            elif isinstance(snapshot_turn, int):
                break
    return selected if isinstance(selected, dict) else None


def _event_for_pivot(timeline: list[Any], pivot: dict[str, Any]) -> dict[str, Any] | None:
    summary = pivot.get("summary")
    turn = pivot.get("turn")
    candidates = [
        event
        for event in timeline
        if isinstance(event, dict) and (turn is None or event.get("turn") == turn)
    ]
    for event in candidates:
        if event.get("summary") == summary:
            return event
    if isinstance(summary, str):
        prefix = summary.rstrip(".")
        for event in candidates:
            event_summary = event.get("summary")
            if isinstance(event_summary, str) and event_summary.startswith(prefix):
                return event
    evidence = pivot.get("evidence")
    if isinstance(evidence, list):
        evidence_set = {item for item in evidence if isinstance(item, str)}
        for event in candidates:
            if _event_line(event) in evidence_set:
                return event
    return candidates[-1] if candidates else None


def _snapshot_lines(snapshot: dict[str, Any], game: dict[str, Any]) -> list[str]:
    turn = f"T{snapshot.get('turn')}" if snapshot.get("turn") else "--"
    phase = " ".join(
        str(part)
        for part in (snapshot.get("phase"), snapshot.get("step"))
        if part
    )
    lines = [f"Snapshot: {turn}{f' {phase}' if phase else ''}"]
    life = _seat_number_map(snapshot.get("life_totals"), game)
    if life:
        lines.append(f"Life: {life}")
    hands = _seat_number_map(snapshot.get("hand_counts"), game)
    if hands:
        lines.append(f"Hand counts: {hands}")
    battlefield = _grouped_cards_line(snapshot.get("battlefield"), game)
    if battlefield:
        lines.append(f"Battlefield: {battlefield}")
    stack = _flat_cards_line(snapshot.get("stack"))
    if stack:
        lines.append(f"Stack: {stack}")
    exile = _flat_cards_line(snapshot.get("exile"), limit=4)
    if exile:
        lines.append(f"Exile: {exile}")
    return lines


def _seat_number_map(value: Any, game: dict[str, Any]) -> str:
    if not isinstance(value, dict):
        return ""
    return ", ".join(
        f"{_seat_label(seat, game)} {number}"
        for seat, number in sorted(value.items(), key=lambda item: str(item[0]))
    )


def _grouped_cards_line(value: Any, game: dict[str, Any]) -> str:
    if not isinstance(value, dict):
        return ""
    pieces: list[str] = []
    for seat, cards in sorted(value.items(), key=lambda item: str(item[0])):
        labels = _card_labels(cards)
        if labels:
            pieces.append(f"{_seat_label(seat, game)}: {labels}")
    return "; ".join(pieces)


def _flat_cards_line(value: Any, limit: int = 6) -> str:
    return _card_labels(value, limit=limit)


def _card_labels(value: Any, limit: int = 6) -> str:
    if not isinstance(value, list):
        return ""
    labels = [
        str(card.get("label") or card.get("card_name") or f"card grp {card.get('card_id')}")
        for card in value
        if isinstance(card, dict)
    ]
    if not labels:
        return ""
    if len(labels) > limit:
        return ", ".join(labels[:limit]) + f", and {len(labels) - limit} more"
    return ", ".join(labels)


def _seat_label(seat: Any, game: dict[str, Any]) -> str:
    try:
        seat_id = int(seat)
    except (TypeError, ValueError):
        return f"seat {seat}"
    if seat_id == game.get("player_seat_id"):
        return "Player"
    if seat_id == game.get("opponent_seat_id"):
        return "Opponent"
    return f"seat {seat_id}"


def _event_line(event: dict[str, Any]) -> str:
    turn = f"T{event.get('turn')}" if event.get("turn") else "--"
    return f"{turn} [{event.get('kind')}] {event.get('summary')}"


def _filename_safe(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned or "game"


def _yes_no(value: Any) -> str:
    return "yes" if bool(value) else "no"
