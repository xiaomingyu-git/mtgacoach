from __future__ import annotations

from typing import Any, Iterable

from mtga_replay_coach.fidelity import evidence_gaps_payload
from mtga_replay_coach.log_parser import CardSnapshot, GameSummary


COMBAT_EVENT_KINDS = {
    "attack_options",
    "block_options",
    "combat_damage",
    "declare_attackers",
    "declare_blockers",
}

PLAYER_DECISION_EVENT_KINDS = {
    "action_prompt_options",
    "attack_options",
    "block_options",
    "casting_options",
    "damage_assignment_options",
    "declare_attackers",
    "declare_blockers",
    "group_options",
    "mulligan_options",
    "optional_action_options",
    "payment_options",
    "player_choice",
    "search_options",
    "selection_options",
    "starting_player_options",
    "target_options",
}


def parser_evidence_payload(game: GameSummary) -> dict[str, Any]:
    snapshot_cards = list(_snapshot_cards(game))
    combat_cards = [card for card in snapshot_cards if _card_has_combat_metadata(card)]
    damage_assignment_cards = [card for card in snapshot_cards if card.damage_assignments]
    marked_damage_cards = [
        card for card in snapshot_cards
        if card.damage_marked is not None
    ]
    combat_events = [
        event for event in game.reduced_timeline
        if event.kind in COMBAT_EVENT_KINDS
    ]
    player_decision_events = [
        event for event in game.reduced_timeline
        if event.kind in PLAYER_DECISION_EVENT_KINDS
        and event.actor_seat == game.player_seat_id
    ]
    reduced_card_refs = [
        event for event in game.reduced_timeline
        if event.card_id is not None or event.card_name
    ]
    snapshot_card_refs = [
        card for card in snapshot_cards
        if card.card_id is not None or card.card_name
    ]
    deck_total = sum(entry.count for entry in game.deck)
    named_deck_cards = sum(entry.count for entry in game.deck if entry.card_name)
    card_reference_count = len(reduced_card_refs) + len(snapshot_card_refs) + deck_total
    named_card_reference_count = (
        sum(1 for event in reduced_card_refs if event.card_name)
        + sum(1 for card in snapshot_card_refs if card.card_name)
        + named_deck_cards
    )
    structure_level = _structure_coverage_level(
        game=game,
        combat_events=len(combat_events),
        combat_snapshot_cards=len(combat_cards),
        player_decision_events=len(player_decision_events),
    )
    naming_level = _naming_coverage_level(
        card_reference_count=card_reference_count,
        named_card_reference_count=named_card_reference_count,
    )
    payload = {
        "coverage_level": _coverage_level(
            structure_level=structure_level,
            naming_level=naming_level,
        ),
        # Additive split: structure richness vs card-name enrichment.
        "structure_level": structure_level,
        "naming_level": naming_level,
        "timeline_events": len(game.timeline),
        "reduced_timeline_events": len(game.reduced_timeline),
        "snapshots": len(game.snapshots),
        "snapshot_turns": sorted(
            {snapshot.turn for snapshot in game.snapshots if snapshot.turn is not None}
        ),
        "deck_cards": deck_total,
        "deck_unique_cards": len(game.deck),
        "card_references": card_reference_count,
        "named_card_references": named_card_reference_count,
        "combat_events": len(combat_events),
        "combat_snapshot_cards": len(combat_cards),
        "damage_assignment_cards": len(damage_assignment_cards),
        "marked_damage_cards": len(marked_damage_cards),
        "multi_blocker_attackers": sum(
            1 for card in combat_cards
            if len(card.ordered_blocker_ids) > 1
        ),
        "non_player_attack_targets": sum(
            1 for card in combat_cards
            if card.attack_target_id is not None and card.attack_target_id not in {1, 2}
        ),
        "player_decision_events": len(player_decision_events),
        "combat_option_events": sum(
            1 for event in player_decision_events
            if event.kind in {"attack_options", "block_options"}
        ),
    }
    payload["warnings"] = _parser_warnings(game, payload)
    payload["evidence_gaps"] = evidence_gaps_payload(game)
    return payload


def _structure_coverage_level(
    game: GameSummary,
    combat_events: int,
    combat_snapshot_cards: int,
    player_decision_events: int,
) -> str:
    """How rich the decision/combat structure is, independent of card names."""
    if not game.reduced_timeline or not game.snapshots:
        return "limited"
    if combat_events and combat_snapshot_cards == 0:
        return "partial"
    if game.result == "lost" and not player_decision_events:
        return "partial"
    if player_decision_events or combat_events or len(game.reduced_timeline) >= 3:
        return "strong"
    return "partial"


def _naming_coverage_level(
    card_reference_count: int,
    named_card_reference_count: int,
) -> str:
    """How well card references are name-enriched (card DB / grpId resolution)."""
    if card_reference_count <= 0:
        return "none"
    if named_card_reference_count <= 0:
        return "none"
    if named_card_reference_count < max(1, card_reference_count // 3):
        return "partial"
    return "strong"


def _coverage_level(
    *,
    structure_level: str,
    naming_level: str,
) -> str:
    """Overall coverage: structure can stay strong even when names are missing."""
    if structure_level == "limited":
        return "limited"
    if structure_level == "partial":
        return "partial"
    # structure strong
    if naming_level in {"strong", "partial"}:
        return "strong"
    # Strong structure without names: still report strong structure overall;
    # naming weakness is surfaced via naming_level + warnings.
    return "strong"


def _parser_warnings(game: GameSummary, payload: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    if not game.reduced_timeline:
        warnings.append(
            "No reduced timeline events were reconstructed; review is limited to raw game metadata."
        )
    if not game.snapshots:
        warnings.append(
            "No board snapshots were reconstructed; board-state review is unavailable."
        )
    if payload["combat_events"] and not payload["combat_snapshot_cards"]:
        warnings.append(
            "Combat events were extracted, but Arena did not expose combat assignment metadata in snapshots."
        )
    if payload["combat_events"] and not payload["damage_assignment_cards"]:
        warnings.append(
            "Combat damage was logged, but per-target damage assignment amounts were not exposed."
        )
    if game.result == "lost" and not payload["player_decision_events"]:
        warnings.append(
            "No explicit player decisions or options were extracted; exact alternative lines may be uncertain."
        )
    if not payload["deck_cards"]:
        warnings.append("Player deck list was not recovered from the log.")
    if payload["card_references"] and not payload["named_card_references"]:
        warnings.append(
            "Card-name enrichment was unavailable; some cards are shown by Arena group id."
        )
    return warnings


def _snapshot_cards(game: GameSummary) -> Iterable[CardSnapshot]:
    for snapshot in game.snapshots:
        for grouped_cards in (
            snapshot.known_hands,
            snapshot.battlefield,
            snapshot.graveyards,
        ):
            for cards in grouped_cards.values():
                yield from cards
        yield from snapshot.exile
        yield from snapshot.stack


def _card_has_combat_metadata(card: CardSnapshot) -> bool:
    return bool(
        card.attack_target_id is not None
        or card.ordered_blocker_ids
        or card.ordered_attacker_ids
        or card.damage_assigned
        or card.damage_assignments
    )
