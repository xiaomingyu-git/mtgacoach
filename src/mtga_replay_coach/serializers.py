from __future__ import annotations

from typing import Any

from mtga_replay_coach.analysis import GameAnalysis, PivotCandidate, analyze_game
from mtga_replay_coach.evidence import parser_evidence_payload
from mtga_replay_coach.fidelity import opening_facts_payload
from mtga_replay_coach.log_parser import (
    CardSnapshot,
    DeckEntry,
    GameSnapshot,
    GameSummary,
    ReducedTimelineEvent,
    TimelineEvent,
    game_timestamp_bounds,
)


def game_summary_payload(
    index: int,
    game: GameSummary,
    redact_names: bool = False,
) -> dict[str, Any]:
    first_timestamp, last_timestamp = game_timestamp_bounds(game)
    return {
        "index": index,
        "match_id": game.match_id,
        "event_id": game.event_id,
        "queue": game.queue,
        "player_seat_id": game.player_seat_id,
        "opponent_seat_id": game.opponent_seat_id,
        "player_name": _redacted(game.player_name, redact_names),
        "opponent_name": _redacted(game.opponent_name, redact_names),
        "result": game.result,
        "win_type": game.win_type,
        "end_reason": game.end_reason,
        "max_turn": game.max_turn,
        "first_timestamp": first_timestamp,
        "last_timestamp": last_timestamp,
        "raw_event_count": game.raw_event_count,
        "timeline_count": len(game.timeline),
        "reduced_timeline_count": len(game.reduced_timeline),
        "snapshot_count": len(game.snapshots),
        "deck_card_count": sum(entry.count for entry in game.deck),
        "deck_unique_card_count": len(game.deck),
        "ranked_bo1_standard_candidate": game.ranked_bo1_standard_candidate,
        "parser_evidence": parser_evidence_payload(game),
        "log_stats": game_log_stats_payload(game, redact_names=redact_names),
    }


def game_detail_payload(
    index: int,
    game: GameSummary,
    max_pivots: int = 6,
    redact_names: bool = False,
) -> dict[str, Any]:
    return {
        "game": game_summary_payload(index, game, redact_names=redact_names),
        "timeline": [_timeline_event_payload(event) for event in game.timeline],
        "reduced_timeline": [
            _reduced_event_payload(event) for event in game.reduced_timeline
        ],
        "snapshots": [
            snapshot_payload(snapshot, index=snapshot_index)
            for snapshot_index, snapshot in enumerate(game.snapshots)
        ],
        "deck": [_deck_entry_payload(entry) for entry in game.deck],
        "parser_evidence": parser_evidence_payload(game),
        "analysis": analysis_payload(analyze_game(game, max_pivots=max_pivots)),
    }


def compact_review_payload(detail: dict[str, Any]) -> dict[str, Any]:
    """Preserve Review semantics while deferring heavyweight board states."""
    snapshots = [item for item in detail.get("snapshots") or [] if isinstance(item, dict)]
    payload = {
        key: value
        for key, value in detail.items()
        if key not in {"timeline", "snapshots"}
    }
    payload["snapshot_index"] = [
        {
            "index": snapshot.get("index", index),
            "entry_index": snapshot.get("entry_index"),
            "timestamp": snapshot.get("timestamp"),
            "turn": snapshot.get("turn"),
            "phase": snapshot.get("phase"),
            "step": snapshot.get("step"),
            "active_player": snapshot.get("active_player"),
        }
        for index, snapshot in enumerate(snapshots)
    ]
    payload["snapshots"] = snapshots[-1:] if snapshots else []
    payload["transport"] = {
        "version": 2,
        "lazy_snapshots": True,
        "snapshot_count": len(snapshots),
        "full_evidence_preserved": True,
        "omitted_initial_sections": ["timeline", "all_but_latest_snapshot"],
    }
    return payload


def analysis_payload(analysis: GameAnalysis) -> dict[str, Any]:
    return {
        "match_id": analysis.match_id,
        "result": analysis.result,
        "max_turn": analysis.max_turn,
        "game_summary": analysis.game_summary,
        "loss_causes": analysis.loss_causes,
        "pivotal_moments": [
            pivot_payload(pivot) for pivot in analysis.pivotal_moments
        ],
        "decision_reviews": analysis.decision_reviews,
        "uncertainties": analysis.uncertainties,
        "practice_takeaways": analysis.practice_takeaways,
    }


def game_log_stats_payload(
    game: GameSummary,
    redact_names: bool = False,
) -> dict[str, Any]:
    seats = _known_seats(game)
    seat_stats = {
        seat: {
            "seat_id": seat,
            "label": _seat_label(seat, game),
            "name": _redacted(_seat_name(seat, game), redact_names),
            "cards_drawn": 0,
            "spells_cast": 0,
            "lands_played": 0,
            "mulligan_choices": 0,
            "first_life_total": None,
            "last_life_total": None,
            "life_lost": 0,
            "life_gained": 0,
            "net_life_change": None,
        }
        for seat in seats
    }
    for event in game.reduced_timeline:
        seat = event.actor_seat
        if seat not in seat_stats:
            continue
        if event.kind == "zone_transfer:Draw":
            seat_stats[seat]["cards_drawn"] += 1
        elif event.kind == "zone_transfer:CastSpell":
            seat_stats[seat]["spells_cast"] += 1
        elif event.kind == "zone_transfer:PlayLand":
            seat_stats[seat]["lands_played"] += 1
        elif event.kind == "player_choice" and _is_mulligan_summary(event.summary):
            seat_stats[seat]["mulligan_choices"] += 1

    previous_life: dict[int, int] = {}
    for snapshot in game.snapshots:
        for seat, life_total in sorted(snapshot.life_totals.items()):
            if seat not in seat_stats or not isinstance(life_total, int):
                continue
            stats = seat_stats[seat]
            if stats["first_life_total"] is None:
                stats["first_life_total"] = life_total
            if seat in previous_life:
                delta = life_total - previous_life[seat]
                if delta > 0:
                    stats["life_gained"] += delta
                elif delta < 0:
                    stats["life_lost"] += abs(delta)
            previous_life[seat] = life_total
            stats["last_life_total"] = life_total

    for stats in seat_stats.values():
        first_life = stats["first_life_total"]
        last_life = stats["last_life_total"]
        if isinstance(first_life, int) and isinstance(last_life, int):
            stats["net_life_change"] = last_life - first_life

    opening_facts = opening_facts_payload(game)
    return {
        "source": "arena_log_derived",
        "first_active_seat": _first_active_seat(game) or opening_facts.get("first_active_seat"),
        "first_active_label": _seat_label(
            _first_active_seat(game) or opening_facts.get("first_active_seat"),
            game,
        ),
        "winner_seat": _winner_seat(game),
        "winner_label": _seat_label(_winner_seat(game), game),
        "seats": [seat_stats[seat] for seat in seats],
        "opening_facts": opening_facts,
        "limitations": [
            "Counts are derived from parsed Arena log events and may omit actions Arena did not expose.",
            "Mulligan choices are counted only when the local client logged a mulligan response.",
        ],
    }


def pivot_payload(pivot: PivotCandidate) -> dict[str, Any]:
    return {
        "turn": pivot.turn,
        "score": pivot.score,
        "category": pivot.category,
        "summary": pivot.summary,
        "evidence": pivot.evidence,
        "confidence": pivot.confidence,
    }


def snapshot_payload(snapshot: GameSnapshot, index: int) -> dict[str, Any]:
    card_labels = _snapshot_card_labels(snapshot)
    return {
        "index": index,
        "entry_index": snapshot.entry_index,
        "timestamp": snapshot.timestamp,
        "turn": snapshot.turn,
        "phase": snapshot.phase,
        "step": snapshot.step,
        "active_player": snapshot.active_player,
        "life_totals": snapshot.life_totals,
        "hand_counts": snapshot.hand_counts,
        "known_hands": _card_groups_payload(snapshot.known_hands, card_labels),
        "battlefield": _card_groups_payload(snapshot.battlefield, card_labels),
        "graveyards": _card_groups_payload(snapshot.graveyards, card_labels),
        "exile": [_card_payload(card, card_labels) for card in snapshot.exile],
        "stack": [_card_payload(card, card_labels) for card in snapshot.stack],
    }


def _timeline_event_payload(event: TimelineEvent) -> dict[str, Any]:
    return {
        "entry_index": event.entry_index,
        "kind": event.kind,
        "timestamp": event.timestamp,
        "turn": event.turn,
        "phase": event.phase,
        "step": event.step,
        "actor_seat": event.actor_seat,
        "summary": event.summary,
    }


def _reduced_event_payload(event: ReducedTimelineEvent) -> dict[str, Any]:
    return {
        "entry_index": event.entry_index,
        "kind": event.kind,
        "timestamp": event.timestamp,
        "turn": event.turn,
        "phase": event.phase,
        "step": event.step,
        "actor_seat": event.actor_seat,
        "summary": event.summary,
        "card_id": event.card_id,
        "card_name": event.card_name,
        "card_type_line": event.card_type_line,
        "oracle_text": event.oracle_text,
        "scryfall_id": event.scryfall_id,
        "instance_id": event.instance_id,
        "from_zone": event.from_zone,
        "to_zone": event.to_zone,
        "confidence": event.confidence,
        "details": event.details,
    }


def _snapshot_card_labels(snapshot: GameSnapshot) -> dict[int, str]:
    cards: list[CardSnapshot] = []
    for grouped_cards in (
        snapshot.known_hands,
        snapshot.battlefield,
        snapshot.graveyards,
    ):
        for group in grouped_cards.values():
            cards.extend(group)
    cards.extend(snapshot.exile)
    cards.extend(snapshot.stack)
    return {card.instance_id: _base_card_label(card) for card in cards}


def _card_groups_payload(
    groups: dict[int, list[CardSnapshot]],
    card_labels: dict[int, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    return {
        str(seat): [_card_payload(card, card_labels) for card in cards]
        for seat, cards in sorted(groups.items())
    }


def _card_payload(
    card: CardSnapshot,
    card_labels: dict[int, str] | None = None,
) -> dict[str, Any]:
    return {
        "instance_id": card.instance_id,
        "card_id": card.card_id,
        "card_name": card.card_name,
        "label": _card_label(card, card_labels),
        "card_type_line": card.card_type_line,
        "mana_cost": card.mana_cost,
        "mana_value": card.mana_value,
        "oracle_text": card.oracle_text,
        "scryfall_id": card.scryfall_id,
        "colors": list(card.colors),
        "owner_seat_id": card.owner_seat_id,
        "controller_seat_id": card.controller_seat_id,
        "zone": card.zone,
        "visibility": card.visibility,
        "is_tapped": card.is_tapped,
        "power": card.power,
        "toughness": card.toughness,
        "damage_marked": card.damage_marked,
        "attack_target_id": card.attack_target_id,
        "ordered_blocker_ids": list(card.ordered_blocker_ids),
        "ordered_attacker_ids": list(card.ordered_attacker_ids),
        "damage_assigned": card.damage_assigned,
        "damage_assignments": [
            {
                "target_id": assignment.target_id,
                "amount": assignment.amount,
            }
            for assignment in card.damage_assignments
        ],
    }


def _deck_entry_payload(entry: DeckEntry) -> dict[str, Any]:
    return {
        "card_id": entry.card_id,
        "count": entry.count,
        "card_name": entry.card_name,
        "label": entry.card_name or f"card grp {entry.card_id}",
        "card_type_line": entry.card_type_line,
        "mana_cost": entry.mana_cost,
        "mana_value": entry.mana_value,
        "oracle_text": entry.oracle_text,
        "colors": list(entry.colors),
        "scryfall_id": entry.scryfall_id,
    }


def _known_seats(game: GameSummary) -> list[int]:
    seats: set[int] = set()
    for seat in (game.player_seat_id, game.opponent_seat_id):
        if isinstance(seat, int):
            seats.add(seat)
    for snapshot in game.snapshots:
        seats.update(seat for seat in snapshot.life_totals if isinstance(seat, int))
    for event in game.reduced_timeline:
        if isinstance(event.actor_seat, int):
            seats.add(event.actor_seat)
    return sorted(seats)


def _seat_label(seat: int | None, game: GameSummary) -> str | None:
    if seat is None:
        return None
    if seat == game.player_seat_id:
        return "Player"
    if seat == game.opponent_seat_id:
        return "Opponent"
    return f"Seat {seat}"


def _seat_name(seat: int, game: GameSummary) -> str | None:
    if seat == game.player_seat_id:
        return game.player_name
    if seat == game.opponent_seat_id:
        return game.opponent_name
    return None


def _first_active_seat(game: GameSummary) -> int | None:
    for snapshot in game.snapshots:
        if isinstance(snapshot.active_player, int):
            return snapshot.active_player
    for event in game.timeline:
        raw = event.raw if isinstance(event.raw, dict) else {}
        active_player = raw.get("active_player")
        if isinstance(active_player, int):
            return active_player
    return None


def _winner_seat(game: GameSummary) -> int | None:
    if game.result == "won":
        return game.player_seat_id
    if game.result == "lost":
        return game.opponent_seat_id
    return None


def _is_mulligan_summary(summary: str) -> bool:
    normalized = summary.lower()
    return "mulligan" in normalized or "opening hand" in normalized


def _card_label(
    card: CardSnapshot,
    card_labels: dict[int, str] | None = None,
) -> str:
    name = _base_card_label(card)
    combat_label = _combat_label(card, card_labels or {})
    if combat_label:
        return f"{name} [{combat_label}]"
    return name


def _base_card_label(card: CardSnapshot) -> str:
    if card.card_name:
        name = card.card_name
    elif card.card_id is not None:
        name = f"card grp {card.card_id}"
    else:
        name = "unknown card"
    if card.power is not None or card.toughness is not None:
        name = f"{name} ({card.power or '?'}/{card.toughness or '?'})"
    if card.damage_marked is not None:
        damage_text = f"{card.damage_marked} damage marked"
        if card.power is not None or card.toughness is not None:
            name = name.removesuffix(")") + f", {damage_text})"
        else:
            name = f"{name} ({damage_text})"
    if card.is_tapped is True:
        name = f"{name} (tapped)"
    elif card.is_tapped is False and card.zone == "battlefield":
        name = f"{name} (untapped)"
    return name


def _combat_label(card: CardSnapshot, card_labels: dict[int, str]) -> str:
    pieces: list[str] = []
    if card.attack_target_id is not None:
        pieces.append(f"attacking {_combat_target_label(card.attack_target_id, card_labels)}")
    if card.ordered_blocker_ids:
        pieces.append(
            "blocked by " + ", ".join(
                _combat_target_label(instance_id, card_labels)
                for instance_id in card.ordered_blocker_ids
            )
        )
    if card.ordered_attacker_ids:
        pieces.append(
            "blocking " + ", ".join(
                _combat_target_label(instance_id, card_labels)
                for instance_id in card.ordered_attacker_ids
            )
        )
    if card.damage_assignments:
        pieces.append(
            "assigned "
            + _joined_phrases(
                [
                    f"{_damage_text(assignment.amount)} to "
                    f"{_combat_target_label(assignment.target_id, card_labels)}"
                    for assignment in card.damage_assignments
                ]
            )
        )
    elif card.damage_assigned:
        pieces.append("damage assigned")
    return "; ".join(pieces)


def _damage_text(amount: int) -> str:
    return f"{amount} damage"


def _joined_phrases(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + f" and {items[-1]}"


def _combat_target_label(target_id: int, card_labels: dict[int, str]) -> str:
    if target_id in {1, 2}:
        return f"seat {target_id}"
    return card_labels.get(target_id, f"object {target_id}")


def _redacted(value: str | None, redact: bool) -> str | None:
    if value is None:
        return None
    return "redacted" if redact else value
