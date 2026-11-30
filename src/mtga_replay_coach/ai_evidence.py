from __future__ import annotations

import re
from typing import Any

from mtga_replay_coach.coach_packet import (
    _card_summary_list,
    _deck_manifest,
    _is_low_value_protocol_event,
    _select_turn_events,
    _stack_battlefield_overlap,
)


def coach_evidence_view(packet: dict[str, Any], rules_text: str) -> dict[str, Any]:
    """Build model context from the same redacted evidence as the ZIP export."""
    detail = packet["local_game_detail"]
    game = packet["game"]
    coaching = packet["coaching_evidence"]
    fidelity = coaching["fidelity_index"]
    anchors = coaching["claim_anchors"]
    player = str(game.get("player_seat_id"))
    opponent = str(game.get("opponent_seat_id"))
    turns: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, event in enumerate(detail.get("reduced_timeline") or []):
        if _is_low_value_protocol_event(event) or event.get("kind") in {
            "available_actions", "action_prompt_options",
        }:
            continue
        turns.setdefault(str(event.get("turn") or "opening"), []).append((index, event))

    recorded_snapshots = detail.get("snapshots") or []
    boards = {}
    decisions = []
    for window in coaching["decision_windows"]:
        package = window.get("decision_package") or {}
        index = window["timeline_index"]
        before = window.get("before_snapshot_index")
        snapshot_ref = f"S{before}" if before is not None else None
        if snapshot_ref and snapshot_ref not in boards and (package.get("chosen") or window.get("actor") == "Player"):
            boards[snapshot_ref] = _board(recorded_snapshots[before], player, opponent)
        decisions.append({
            "event": f"E{index}",
            "actor": window.get("actor"),
            "turn": window.get("turn"),
            "phase": window.get("phase"),
            "summary": window.get("summary"),
            "chosen": package.get("chosen"),
            "options_reported_by_arena": package.get("options", []),
            "options_truncated": package.get("options_truncated"),
            "payment_prompt_cost": package.get("payment_cost"),
            "already_committed": [
                row["commitment"] for row in
                (window.get("decision_timing") or {}).get("prior_commitments", [])
            ],
            "before": snapshot_ref if snapshot_ref in boards else None,
        })

    oracle = {
        row["name"]: row["oracle_text"]
        for row in coaching["card_rules_index"] if row.get("name") and row.get("oracle_text")
    }
    turn_reports = {}
    combat_seen = False
    for turn, events in turns.items():
        # Preserve more of the final action/trigger chain, including the result.
        limit = 48 if turn == str(game.get("max_turn")) else 26
        turn_reports[turn] = {
            "events": [_event(index, event) for index, event in _select_turn_events(events, limit)],
            "omitted_event_count": max(0, len(events) - limit),
        }
        combat_seen = combat_seen or any(
            event.get("phase") == "Phase_Combat" or event.get("kind") in {
                "combat_damage", "attack_options", "block_options", "declare_attackers", "declare_blockers",
            }
            for _, event in events
        )
    terminal = None
    if recorded_snapshots:
        index = len(recorded_snapshots) - 1
        terminal = {"snapshot": f"S{index}", **_board(recorded_snapshots[index], player, opponent)}
    return {
        "queue": game.get("queue") or game.get("event_id"),
        "result": game.get("result"),
        "end_reason": game.get("end_reason"),
        "win_type": game.get("win_type"),
        "max_turn": game.get("max_turn"),
        "seats": {"player": player, "opponent": opponent},
        "opening": fidelity.get("opening"),
        "opening_hand": anchors.get("opening_hand_sequence") or anchors.get("opening_hand"),
        "player_deck": _deck_manifest(detail.get("deck")),
        "turns": turn_reports,
        "decisions": decisions,
        "decision_coverage": coaching.get("decision_window_coverage"),
        "before_snapshots": boards,
        "payment_prompts": anchors.get("payments"),
        "interaction_chains": fidelity.get("interaction_chains"),
        "critical_interactions": [
            {key: anchor[key] for key in ("name", "origin_ref", "origin_status", "resolution")}
            for anchor in coaching["interaction_anchors"]
            if anchor["resolution"].get("identity_changed")
            or anchor["resolution"]["status"] in {"countered", "unverified_match_by_name"}
        ][:12],
        "damage_windows": coaching.get("damage_windows"),
        "knowledge_timeline": coaching.get("knowledge_timeline"),
        "observed_opponent_cards": coaching["opponent_evidence"].get("arena_observed"),
        "terminal": {
            "last_snapshot": terminal,
            "result_events": anchors.get("result"),
            "recent_damage_and_result": (coaching["terminal_state"] or {}).get("recent_damage_and_result"),
        },
        "coverage_gaps": fidelity.get("coverage_limits"),
        "mana_costs": {
            row["name"]: row["mana_cost"] for row in coaching["card_rules_index"]
            if row.get("name") and row.get("mana_cost")
        },
        "oracle_text": oracle,
        "relevant_rules": _rules_excerpts(oracle, rules_text, combat_seen=combat_seen),
    }


def _event(index: int, event: dict[str, Any]) -> list[Any]:
    return [
        f"E{index}", event.get("kind"), event.get("summary"),
        event.get("phase"), event.get("step"), event.get("instance_id"), event.get("actor_seat"),
    ]


def _board(snapshot: dict[str, Any], player: str, opponent: str) -> dict[str, Any]:
    def seat_cards(zone: str, seat: str) -> list[dict[str, Any]]:
        return next((rows for key, rows in (snapshot.get(zone) or {}).items() if str(key) == seat), [])

    def cards(zone: str, seat: str) -> list[str]:
        return [row.get("label") or row.get("card_name") or "Unknown card" for row in seat_cards(zone, seat)]

    lands = {"untapped": [], "tapped": [], "unknown": []}
    tap_states = {False: "untapped", True: "tapped"}
    for row in seat_cards("battlefield", player):
        types = re.split(r"[-–—]", row.get("card_type_line") or "", maxsplit=1)[0].split()
        if "Land" in types:
            state = tap_states.get(row.get("is_tapped"), "unknown")
            lands[state].append(row.get("card_name") or row.get("label") or "Unknown land")

    return {
        "turn": snapshot.get("turn"),
        "phase": snapshot.get("phase"),
        "step": snapshot.get("step"),
        "active_seat": snapshot.get("active_player"),
        "life": snapshot.get("life_totals"),
        "hand_counts": snapshot.get("hand_counts"),
        "player_hand": cards("known_hands", player),
        "player_graveyard": cards("graveyards", player),
        "opponent_graveyard": cards("graveyards", opponent),
        "player_board": _card_summary_list(seat_cards("battlefield", player)),
        "opponent_board": _card_summary_list(seat_cards("battlefield", opponent)),
        "player_lands_tap_state": lands,
        "stack": _card_summary_list(snapshot.get("stack")),
        "exile": _card_summary_list(snapshot.get("exile")),
        "stack_battlefield_overlap": _stack_battlefield_overlap(snapshot),
    }


def _rules_excerpts(oracle: dict[str, str], rules_text: str, *, combat_seen: bool = False) -> list[str]:
    corpus = " ".join(oracle.values()).casefold()
    sections = {"117.5", "603.3b"}
    if "enters, if " in corpus or "if you cast" in corpus:
        sections.add("603.4")
    if "enters" in corpus:
        sections.add("603.6a")
    if "as a copy" in corpus:
        sections.update(("614.1c", "707.2", "707.5"))
    if "evoke" in corpus:
        sections.update(("601.2b", "702.74a"))
    if combat_seen:
        sections.update(("510.1a", "510.1b", "510.1c", "510.2", "510.4", "704.5a"))
    if "trample" in corpus:
        sections.add("702.19b")
    if "graveyard" in corpus:
        sections.add("400.7")
    return [
        line for line in rules_text.splitlines()
        if (match := re.match(r"^(\d+\.\d+[a-z]?)\.? ", line)) and match.group(1) in sections
    ]
