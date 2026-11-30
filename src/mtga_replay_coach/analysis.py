from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

from mtga_replay_coach.evidence import parser_evidence_payload
from mtga_replay_coach.log_parser import GameSummary, ReducedTimelineEvent


LIFE_CHANGE_RE = re.compile(r"\((?P<before>-?\d+)\s*->\s*(?P<after>-?\d+)\)")


@dataclass
class PivotCandidate:
    turn: int | None
    score: int
    category: str
    summary: str
    evidence: list[str] = field(default_factory=list)
    confidence: str = "medium"


@dataclass
class GameAnalysis:
    match_id: str
    result: str
    max_turn: int
    game_summary: str
    loss_causes: list[str]
    pivotal_moments: list[PivotCandidate]
    decision_reviews: list[str]
    uncertainties: list[str]
    practice_takeaways: list[str]


def analyze_game(game: GameSummary, max_pivots: int = 6) -> GameAnalysis:
    candidates = _dedupe_candidates(_pivot_candidates(game))
    pivots = candidates[: max(max_pivots, 0)]
    loss_causes = _loss_causes(game, candidates)
    decision_reviews = _decision_reviews(game)
    takeaways = _practice_takeaways(game, pivots, decision_reviews)
    return GameAnalysis(
        match_id=game.match_id,
        result=game.result,
        max_turn=game.max_turn,
        game_summary=_game_summary(game),
        loss_causes=loss_causes,
        pivotal_moments=pivots,
        decision_reviews=decision_reviews,
        uncertainties=_uncertainties(game),
        practice_takeaways=takeaways,
    )


def _game_summary(game: GameSummary) -> str:
    queue = game.queue or game.event_id or "unknown queue"
    if game.result == "lost":
        return f"Player lost a {queue} game that reached turn {game.max_turn}."
    if game.result == "won":
        return f"Player won a {queue} game that reached turn {game.max_turn}."
    return f"Parsed a {queue} game that reached turn {game.max_turn}; result is unknown."


def _pivot_candidates(game: GameSummary) -> list[PivotCandidate]:
    candidates: list[PivotCandidate] = []
    events = game.reduced_timeline
    for index, event in enumerate(events):
        candidate = _candidate_from_event(game, event, index)
        if candidate is not None:
            candidates.append(candidate)

    candidates.extend(_final_turn_candidates(game, events))
    return sorted(
        candidates,
        key=lambda candidate: (
            -candidate.score,
            candidate.turn is None,
            candidate.turn or 0,
            candidate.summary,
        ),
    )


def _candidate_from_event(
    game: GameSummary,
    event: ReducedTimelineEvent,
    index: int,
) -> PivotCandidate | None:
    if event.kind == "life_change":
        delta = _life_delta(event)
        if delta is None:
            return None
        if event.actor_seat == game.player_seat_id and delta < 0:
            magnitude = abs(delta)
            return PivotCandidate(
                turn=event.turn,
                score=65 + min(magnitude * 8, 40),
                category="life_pressure",
                summary=f"Player lost {magnitude} life.",
                evidence=_nearby_evidence(game.reduced_timeline, index),
                confidence="high",
            )
        if event.actor_seat == game.opponent_seat_id and delta > 0:
            magnitude = abs(delta)
            return PivotCandidate(
                turn=event.turn,
                score=48 + min(magnitude * 6, 30),
                category="opponent_life_gain",
                summary=f"Opponent gained {magnitude} life.",
                evidence=_nearby_evidence(game.reduced_timeline, index),
                confidence="high",
            )

    if event.kind in {"damage", "combat_damage"} and "to Player" in event.summary:
        amount = _first_number(event.summary)
        is_combat = event.kind == "combat_damage"
        return PivotCandidate(
            turn=event.turn,
            score=(76 if is_combat else 68) + min((amount or 0) * 7, 35),
            category="combat_damage_to_player" if is_combat else "damage_to_player",
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    if event.kind == "counter_added" and "poison counter" in event.summary and "to Player" in event.summary:
        amount = _first_number(event.summary) or 1
        return PivotCandidate(
            turn=event.turn,
            score=72 + min(amount * 8, 32),
            category="poison_counters",
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    if event.kind in {"declare_attackers", "declare_blockers"} and event.actor_seat == game.opponent_seat_id:
        return PivotCandidate(
            turn=event.turn,
            score=57 if event.kind == "declare_attackers" else 53,
            category="opponent_combat",
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    if event.kind in {"attack_options", "block_options"} and event.actor_seat == game.player_seat_id:
        return PivotCandidate(
            turn=event.turn,
            score=57 if event.kind == "block_options" else 55,
            category="combat_options",
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    if event.kind in {"player_choice", "declare_attackers", "declare_blockers"}:
        score = 52
        category = "player_decision"
        if event.summary == "Player kept their opening hand.":
            score = 60
        elif "target" in event.summary.lower():
            score = 58
        elif "search response" in event.summary.lower():
            score = 56
        elif event.kind == "declare_attackers":
            score = 59
            category = "combat_decision"
        elif event.kind == "declare_blockers":
            score = 63
            category = "combat_decision"
        return PivotCandidate(
            turn=event.turn,
            score=score,
            category=category,
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    if event.kind.startswith("zone_transfer:CastSpell") and event.actor_seat == game.player_seat_id:
        return PivotCandidate(
            turn=event.turn,
            score=46,
            category="player_spell",
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    if (
        event.kind.startswith("zone_transfer:Resolve")
        and event.actor_seat == game.opponent_seat_id
        and event.to_zone == "battlefield"
    ):
        return PivotCandidate(
            turn=event.turn,
            score=54,
            category="opponent_permanent",
            summary=event.summary,
            evidence=_nearby_evidence(game.reduced_timeline, index),
            confidence=event.confidence,
        )

    return None


def _final_turn_candidates(
    game: GameSummary,
    events: Iterable[ReducedTimelineEvent],
) -> list[PivotCandidate]:
    if game.result != "lost" or game.max_turn <= 0:
        return []
    event_list = list(events)
    final_window = {
        event.turn
        for event in event_list
        if event.turn is not None and event.turn >= max(1, game.max_turn - 2)
    }
    candidates: list[PivotCandidate] = []
    for turn in sorted(final_window):
        evidence = [
            _event_line(event)
            for event in event_list
            if event.turn == turn and event.kind != "turn_start"
        ][:5]
        if not evidence:
            continue
        candidates.append(
            PivotCandidate(
                turn=turn,
                score=62 + (turn == game.max_turn) * 15,
                category="closing_turn",
                summary=f"Closing turn {turn} before the loss.",
                evidence=evidence,
                confidence="medium",
            )
        )
    return candidates


def _dedupe_candidates(candidates: list[PivotCandidate]) -> list[PivotCandidate]:
    deduped: list[PivotCandidate] = []
    seen: set[tuple[int | None, str, str]] = set()
    for candidate in candidates:
        key = (candidate.turn, candidate.category, candidate.summary)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(candidate)
    return deduped


def _loss_causes(game: GameSummary, pivots: list[PivotCandidate]) -> list[str]:
    causes: list[str] = []
    categories = {pivot.category for pivot in pivots}
    if (
        "life_pressure" in categories
        or "damage_to_player" in categories
        or "combat_damage_to_player" in categories
    ):
        causes.append("Life-total pressure was a major logged factor.")
    if "poison_counters" in categories:
        causes.append("Poison counters were a major logged factor.")
    if "player_decision" in categories or "combat_decision" in categories or "combat_options" in categories:
        causes.append("Several player choices happened near high-impact turns and need review.")
    if "closing_turn" in categories:
        causes.append("The last two to three turns contain the clearest evidence for how the game ended.")
    if any(pivot.category == "opponent_permanent" for pivot in pivots):
        causes.append("An opponent permanent resolving onto the battlefield appears important.")
    if not causes:
        causes.append("The current reduced timeline did not expose a single dominant loss cause.")
    return causes


def _decision_reviews(game: GameSummary) -> list[str]:
    reviews = [
        _event_line(event)
        for event in game.reduced_timeline
        if event.kind
        in {
            "action_prompt_options",
            "player_choice",
            "attack_options",
            "block_options",
            "casting_options",
            "damage_assignment_options",
            "declare_attackers",
            "declare_blockers",
            "group_options",
            "payment_options",
            "selection_options",
            "target_options",
        }
        and event.actor_seat == game.player_seat_id
    ]
    if not reviews:
        return ["No explicit player decisions were extracted from the reduced timeline."]
    return reviews[:8]


def _practice_takeaways(
    game: GameSummary,
    pivots: list[PivotCandidate],
    decision_reviews: list[str],
) -> list[str]:
    takeaways: list[str] = []
    if any(pivot.category in {"player_decision", "combat_decision", "combat_options"} for pivot in pivots):
        takeaways.append("Review each logged choice with the visible board state before judging the line.")
    if any(
        pivot.category
        in {"life_pressure", "damage_to_player", "combat_damage_to_player"}
        for pivot in pivots
    ):
        takeaways.append("Track the first turn where life-total pressure became hard to recover from.")
    if any(pivot.category == "poison_counters" for pivot in pivots):
        takeaways.append("Track poison counters as a separate clock from life total.")
    if game.result == "lost":
        takeaways.append("Start detailed review from the final three turns, then work backward to the first pivot.")
    if not decision_reviews:
        takeaways.append("Improve extraction of player choices before trusting strategic conclusions.")
    if not takeaways:
        takeaways.append("Select a parsed loss with timeline events before reviewing strategic takeaways.")
    return takeaways


def _uncertainties(game: GameSummary) -> list[str]:
    uncertainties = [
        "This is deterministic log analysis, not full strategic AI coaching yet.",
        "Opponent hidden hand information is intentionally not inferred.",
    ]
    if _has_combat_assignment_metadata(game):
        uncertainties.append(
            "Combat assignment metadata was logged in snapshots where Arena exposed it; priority-pass detail is limited to prompts and responses present in the Arena log."
        )
    else:
        uncertainties.append(
            "Damage assignment metadata may be missing unless Arena exposes it; priority-pass detail is limited to prompts and responses present in the Arena log."
        )
    if not any(event.card_name for event in game.reduced_timeline):
        uncertainties.append("No card-name enrichment was available for this game.")
    for warning in parser_evidence_payload(game)["warnings"]:
        if warning not in uncertainties:
            uncertainties.append(warning)
    return uncertainties


def _has_combat_assignment_metadata(game: GameSummary) -> bool:
    for snapshot in game.snapshots:
        for grouped_cards in (
            snapshot.known_hands,
            snapshot.battlefield,
            snapshot.graveyards,
        ):
            for cards in grouped_cards.values():
                if any(_card_has_combat_assignment(card) for card in cards):
                    return True
        if any(_card_has_combat_assignment(card) for card in snapshot.exile):
            return True
        if any(_card_has_combat_assignment(card) for card in snapshot.stack):
            return True
    return False


def _card_has_combat_assignment(card: object) -> bool:
    return bool(
        getattr(card, "attack_target_id", None) is not None
        or getattr(card, "ordered_blocker_ids", ())
        or getattr(card, "ordered_attacker_ids", ())
        or getattr(card, "damage_assigned", False)
        or getattr(card, "damage_assignments", ())
    )


def _nearby_evidence(
    events: list[ReducedTimelineEvent],
    index: int,
    radius: int = 2,
) -> list[str]:
    start = max(0, index - radius)
    end = min(len(events), index + radius + 1)
    return [_event_line(event) for event in events[start:end]]


def _event_line(event: ReducedTimelineEvent) -> str:
    turn = f"T{event.turn}" if event.turn else "--"
    return f"{turn} [{event.kind}] {event.summary}"


def _life_delta(event: ReducedTimelineEvent) -> int | None:
    match = LIFE_CHANGE_RE.search(event.summary)
    if match is None:
        return None
    return int(match.group("after")) - int(match.group("before"))


def _first_number(value: str) -> int | None:
    match = re.search(r"\d+", value)
    return int(match.group(0)) if match else None
