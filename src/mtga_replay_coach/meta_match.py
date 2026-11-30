from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any


BASIC_LANDS = {
    "forest",
    "island",
    "mountain",
    "plains",
    "swamp",
    "wastes",
    "snow-covered forest",
    "snow-covered island",
    "snow-covered mountain",
    "snow-covered plains",
    "snow-covered swamp",
}


def meta_match_context(
    game_detail: dict[str, Any],
    meta_snapshot: dict[str, Any] | None,
    limit: int = 5,
) -> dict[str, Any]:
    if not isinstance(meta_snapshot, dict):
        return {"player_deck_matches": [], "opponent_archetype_matches": []}
    decklists = meta_snapshot.get("decklists")
    if not isinstance(decklists, list):
        return {"player_deck_matches": [], "opponent_archetype_matches": []}
    player_cards = _cards_from_game_detail(game_detail)
    opponent_cards = _opponent_cards_from_game_detail(game_detail)
    player_matches = _rank_matches(player_cards, decklists, limit=limit, evidence_role="player_deck")
    opponent_matches = _rank_matches(
        opponent_cards,
        decklists,
        limit=limit,
        evidence_role="observed_opponent_cards",
    )
    summary = meta_snapshot.get("summary") if isinstance(meta_snapshot.get("summary"), dict) else {}
    return {
        "player_deck_matches": player_matches,
        "opponent_archetype_matches": opponent_matches,
        "player_match_status": "matched" if player_matches else "insufficient_evidence",
        "opponent_match_status": "matched" if opponent_matches else "insufficient_evidence",
        "opponent_evidence": {
            "unique_card_names": len(opponent_cards),
            "estimated_distinct_copies": sum(opponent_cards.values()),
            "counting_method": "unique_arena_instance_ids_with_max_concurrent_copy_fallback",
        },
        "meta_scope": {
            "source_name": meta_snapshot.get("source_name"),
            "captured_at": meta_snapshot.get("captured_at"),
            "rank_scope_note": summary.get("rank_scope_note"),
            "decklist_count": len([item for item in decklists if isinstance(item, dict)]),
        },
    }


def _rank_matches(
    cards: Counter[str],
    decklists: list[Any],
    limit: int,
    evidence_role: str,
) -> list[dict[str, Any]]:
    if not cards:
        return []
    normalized_decks = [
        (decklist, _cards_from_decklist(decklist))
        for decklist in decklists
        if isinstance(decklist, dict)
    ]
    normalized_decks = [(decklist, deck_cards) for decklist, deck_cards in normalized_decks if deck_cards]
    deck_count = len(normalized_decks)
    document_frequency: Counter[str] = Counter()
    for _decklist, deck_cards in normalized_decks:
        document_frequency.update(deck_cards.keys())
    matches = []
    for decklist, deck_cards in normalized_decks:
        overlap = sorted(set(cards) & set(deck_cards))
        if not overlap:
            continue
        weighted_overlap = sum(min(cards[card], deck_cards[card]) for card in overlap)
        evidence_weight = sum(
            _match_card_weight(card, document_frequency[card], deck_count)
            for card in overlap
        )
        discriminative = [
            card
            for card in overlap
            if card not in BASIC_LANDS and document_frequency[card] <= max(1, math.ceil(deck_count * 0.6))
        ]
        weighted_score_overlap = sum(
            min(cards[card], deck_cards[card])
            * _match_card_weight(card, document_frequency[card], deck_count)
            for card in overlap
        )
        source_weight = sum(
            count * _match_card_weight(card, document_frequency[card], deck_count)
            for card, count in cards.items()
        )
        deck_weight = sum(
            count * _match_card_weight(card, document_frequency[card], deck_count)
            for card, count in deck_cards.items()
        )
        score = weighted_score_overlap / math.sqrt(max(0.001, source_weight) * max(0.001, deck_weight))
        confidence = _match_confidence(
            score=score,
            evidence_weight=evidence_weight,
            discriminative_count=len(discriminative),
        )
        if confidence == "low":
            continue
        matches.append(
            {
                "name": decklist.get("name") or decklist.get("archetype") or "Unknown archetype",
                "source": decklist.get("source") or decklist.get("source_name"),
                "score": round(score, 3),
                "confidence": confidence,
                "evidence_role": evidence_role,
                "evidence_weight": round(evidence_weight, 3),
                "overlap_count": len(overlap),
                "discriminative_overlap_count": len(discriminative),
                "overlap_cards": [_display_name(card) for card in overlap[:20]],
                "observed_copy_count": weighted_overlap,
                "meta_share": decklist.get("meta_share") or decklist.get("winrate") or decklist.get("share"),
                "caveat": "Similarity context, not proof of the opponent's full decklist.",
            }
        )
    matches.sort(key=lambda item: (item["score"], item["overlap_count"]), reverse=True)
    return matches[:limit]


def _cards_from_game_detail(game_detail: dict[str, Any]) -> Counter[str]:
    cards: Counter[str] = Counter()
    for entry in game_detail.get("deck") or []:
        if not isinstance(entry, dict):
            continue
        name = _normalize_card_name(entry.get("card_name") or entry.get("label"))
        if name:
            cards[name] += int(entry.get("count") or 1)
    return cards


def _opponent_cards_from_game_detail(game_detail: dict[str, Any]) -> Counter[str]:
    game = game_detail.get("game") or {}
    opponent_seat = str(game.get("opponent_seat_id") or "")
    instance_ids: dict[str, set[int]] = {}
    max_concurrent: Counter[str] = Counter()
    for snapshot in game_detail.get("snapshots") or []:
        if not isinstance(snapshot, dict):
            continue
        concurrent: Counter[str] = Counter()
        seen_instances_in_snapshot: set[int] = set()
        for zone_name in ("battlefield", "graveyards", "known_hands"):
            zone = snapshot.get(zone_name)
            if not isinstance(zone, dict):
                continue
            for card in zone.get(opponent_seat, []) if opponent_seat else []:
                if not isinstance(card, dict):
                    continue
                name = _normalize_card_name(card.get("card_name") or card.get("label"))
                if name:
                    instance_id = card.get("instance_id")
                    if isinstance(instance_id, int):
                        instance_ids.setdefault(name, set()).add(instance_id)
                        if instance_id in seen_instances_in_snapshot:
                            continue
                        seen_instances_in_snapshot.add(instance_id)
                    concurrent[name] += 1
        for name, count in concurrent.items():
            max_concurrent[name] = max(max_concurrent[name], count)
    cards: Counter[str] = Counter()
    for name in set(instance_ids) | set(max_concurrent):
        cards[name] = max(len(instance_ids.get(name, set())), max_concurrent[name], 1)
    return cards


def _match_card_weight(card: str, document_frequency: int, deck_count: int) -> float:
    if card in BASIC_LANDS:
        return 0.03
    return max(0.08, math.log((deck_count + 1.0) / (document_frequency + 0.5)))


def _match_confidence(
    *,
    score: float,
    evidence_weight: float,
    discriminative_count: int,
) -> str:
    if discriminative_count >= 3 and evidence_weight >= 3.0 and score >= 0.12:
        return "high"
    if discriminative_count >= 2 and evidence_weight >= 1.2 and score >= 0.06:
        return "medium"
    if discriminative_count >= 1 and evidence_weight >= 2.0 and score >= 0.08:
        return "medium"
    return "low"


def _cards_from_decklist(decklist: dict[str, Any]) -> Counter[str]:
    cards: Counter[str] = Counter()
    for key in ("cards", "mainboard", "deck", "decklist"):
        _collect_cards(decklist.get(key), cards)
    # Some sources store card names as top-level keys under "card_counts".
    _collect_cards(decklist.get("card_counts"), cards)
    return cards


def _collect_cards(value: Any, cards: Counter[str]) -> None:
    if value is None:
        return
    if isinstance(value, str):
        for line in value.splitlines():
            match = re.match(r"^\s*(?:(\d+)x?\s+)?(.+?)\s*$", line)
            if not match:
                continue
            count = int(match.group(1) or 1)
            name = _normalize_card_name(match.group(2))
            if name:
                cards[name] += count
        return
    if isinstance(value, dict):
        name = _normalize_card_name(
            value.get("name")
            or value.get("card_name")
            or value.get("cardName")
            or value.get("label")
        )
        if name:
            cards[name] += int(value.get("count") or value.get("quantity") or value.get("qty") or 1)
            return
        for key, item in value.items():
            key_name = _normalize_card_name(key)
            if key_name and isinstance(item, (int, float)):
                cards[key_name] += int(item)
            else:
                _collect_cards(item, cards)
        return
    if isinstance(value, list):
        for item in value:
            _collect_cards(item, cards)


def _normalize_card_name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    name = re.sub(r"\s+\[[^\]]+\]$", "", value)
    name = re.sub(r"^\d+x?\s+", "", name, flags=re.IGNORECASE)
    name = re.sub(r"\s+", " ", name).strip().lower()
    if name.startswith("card grp ") or name == "unknown card":
        return ""
    return name


def _display_name(value: str) -> str:
    return " ".join(part.capitalize() for part in value.split())
