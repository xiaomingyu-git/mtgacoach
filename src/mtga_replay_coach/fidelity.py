"""Backend fidelity enrichments for reduced evidence (additive, size-capped).

Pure transforms on GameSummary after reduce/snapshot. Existing event kinds stay;
new data lives under event.details and game-level opening_facts / evidence gaps.
"""

from __future__ import annotations

import re
from typing import Any

from mtga_replay_coach.log_parser import GameSummary, ReducedTimelineEvent

MAX_OPTIONS = 8
MAX_AFFECTED = 6
MAX_STACK_NOTES = 4
MAX_RESOLUTION_LINKS = 3

DECISION_KINDS = {
    "action_prompt_options",
    "available_actions",
    "attack_options",
    "block_options",
    "casting_options",
    "damage_assignment_options",
    "group_options",
    "mulligan_options",
    "optional_action_options",
    "payment_options",
    "search_options",
    "selection_options",
    "starting_player_options",
    "target_options",
    "player_choice",
}

# Prompt/option kinds that pair with later choice/response kinds.
OPTION_LIST_KINDS = DECISION_KINDS - {"player_choice", "action_prompt_options"}

# Choice-like events that can close a prior option list.
CHOICE_LIKE_KINDS = {
    "player_choice",
    "performed_action",
    "declare_attackers",
    "declare_blockers",
}

# Preferred pairing between option-list kinds and choice-like kinds.
OPTION_TO_CHOICE_KINDS: dict[str, set[str]] = {
    "available_actions": {"performed_action", "player_choice"},
    "action_prompt_options": {"performed_action", "player_choice"},
    "attack_options": {"declare_attackers", "player_choice"},
    "block_options": {"declare_blockers", "player_choice"},
    "mulligan_options": {"player_choice"},
    "optional_action_options": {"player_choice"},
    "payment_options": {"player_choice", "performed_action"},
    "search_options": {"player_choice"},
    "selection_options": {"player_choice"},
    "starting_player_options": {"player_choice"},
    "target_options": {"player_choice"},
    "casting_options": {"player_choice", "performed_action"},
    "group_options": {"player_choice"},
    "damage_assignment_options": {"player_choice"},
}

CAST_KINDS = {"zone_transfer:CastSpell", "performed_action"}
CAUSAL_EFFECT_KINDS = {
    "counter_added",
    "damage",
    "zone_transfer:Destroy",
    "zone_transfer:Exile",
    "zone_transfer:Put",
    "zone_transfer:Return",
    "zone_transfer:Countered",
    "zone_transfer:Resolve",
    "zone_transfer:Sacrifice",
    "token_created",
    "targeting",
}


def enrich_game(game: GameSummary) -> None:
    """Mutate game in place with compact additive fidelity fields."""
    if not game.reduced_timeline:
        game.opening_facts = _opening_facts(game)
        game.evidence_gaps = _evidence_gaps(game)
        return
    # Identity first so decision packages / chains use resolved names.
    _improve_object_identity(game)
    _attach_evidence_event_ids(game)
    _attach_decision_packages(game)
    _attach_resolution_chains(game)
    _attach_interactive_stack_notes(game)
    game.opening_facts = _opening_facts(game)
    game.evidence_gaps = _evidence_gaps(game)


def opening_facts_payload(game: GameSummary) -> dict[str, Any]:
    facts = getattr(game, "opening_facts", None)
    if isinstance(facts, dict) and facts:
        return facts
    return _opening_facts(game)


def evidence_gaps_payload(game: GameSummary) -> list[str]:
    gaps = getattr(game, "evidence_gaps", None)
    if isinstance(gaps, list) and gaps:
        return [str(item) for item in gaps if item]
    return _evidence_gaps(game)


def _attach_decision_packages(game: GameSummary) -> None:
    events = game.reduced_timeline

    for index, event in enumerate(events):
        if event.kind not in DECISION_KINDS:
            continue
        if event.kind == "player_choice":
            # Prefer linking prior option lists when both exist in the same window.
            prior_options, prior_kind = _find_prior_option_list(events, index, event)
            payment = _payment_from_event(event) or _payment_near(events, index, event, direction="prior")
            package = {
                "kind": "choice",
                "options": prior_options[:MAX_OPTIONS],
                "options_truncated": max(0, len(prior_options) - MAX_OPTIONS),
                "chosen": _trim_text(event.summary, 160),
                "payment": payment,
                "linked_option_kind": prior_kind,
                "board_context": _board_context_near(game, event),
            }
            event.details = {**event.details, "decision_package": package}
            continue

        options = _options_from_event(event)
        chosen = _find_nearby_choice(events, index, event)
        payment = _payment_from_event(event) or _payment_near(events, index, event, direction="next")
        package = {
            "kind": event.kind,
            "options": options[:MAX_OPTIONS],
            "options_truncated": max(0, len(options) - MAX_OPTIONS),
            "chosen": chosen,
            "payment": payment,
            "board_context": _board_context_near(game, event),
        }
        event.details = {**event.details, "decision_package": package}


def _options_from_event(event: ReducedTimelineEvent) -> list[dict[str, Any]]:
    details = event.details if isinstance(event.details, dict) else {}
    collected: list[dict[str, Any]] = []
    for key in (
        "available_actions",
        "unconfirmed_prompt_actions",
        "excluded_prompt_actions",
        "inactive_actions",
        "options",
        "choices",
        "payment_actions",
        "attackers",
        "blockers",
        "targets",
        "candidates",
        "selected",
        "selected_targets",
    ):
        value = details.get(key)
        if not isinstance(value, list):
            continue
        for item in value:
            if isinstance(item, dict):
                label = (
                    item.get("label")
                    or item.get("name")
                    or item.get("summary")
                    or item.get("card_name")
                )
                if label:
                    collected.append(
                        {
                            "label": _trim_text(str(label), 120),
                            "availability": item.get("availability"),
                        }
                    )
            elif isinstance(item, str) and item.strip():
                collected.append({"label": _trim_text(item, 120)})
    if not collected:
        collected.extend(_options_from_raw(event))
    if collected:
        return _dedupe_options(collected)
    # Fall back to summary-derived short labels (combat/option prose).
    summary = event.summary or ""
    for marker in (
        "could attack with ",
        "could block with ",
        "available player actions: ",
        "selected: ",
        ": ",
    ):
        lower = summary.lower()
        idx = lower.find(marker)
        if idx < 0:
            continue
        tail = summary[idx + len(marker) :].strip().rstrip(".")
        parts = [part.strip() for part in re.split(r",| and ", tail) if part.strip()]
        if parts:
            return [{"label": _trim_text(part, 120)} for part in parts[:MAX_OPTIONS]]
    return []


def _options_from_raw(event: ReducedTimelineEvent) -> list[dict[str, Any]]:
    raw = event.raw if isinstance(event.raw, dict) else {}
    collected: list[dict[str, Any]] = []
    for req_key, list_keys in (
        ("declareAttackersReq", ("qualifiedAttackers", "attackers")),
        ("declareBlockersReq", ("qualifiedBlockers", "blockers")),
        ("actionsAvailableReq", ("actions",)),
    ):
        request = raw.get(req_key)
        if not isinstance(request, dict):
            continue
        for list_key in list_keys:
            value = request.get(list_key)
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict):
                    continue
                label = (
                    item.get("label")
                    or item.get("name")
                    or item.get("card_name")
                    or item.get("summary")
                )
                if not label:
                    instance_id = (
                        item.get("attackerInstanceId")
                        or item.get("blockerInstanceId")
                        or item.get("instanceId")
                        or item.get("instance_id")
                    )
                    if instance_id is not None:
                        label = f"object {instance_id}"
                if label:
                    collected.append({"label": _trim_text(str(label), 120)})
    return collected


def _payment_from_event(event: ReducedTimelineEvent) -> dict[str, Any] | None:
    """Compact payment flag only — never embed full mana graphs."""
    details = event.details if isinstance(event.details, dict) else {}
    for key in (
        "payment",
        "payment_evidence",
        "auto_tap_solutions",
        "autoTapSolution",
        "manaPaymentOptions",
        "auto_tap_accepted",
    ):
        value = details.get(key)
        if value:
            return {"present": True, "source_key": key}

    mana_cost = details.get("mana_cost")
    if isinstance(mana_cost, dict) and mana_cost:
        return {"present": True, "source_key": "mana_cost"}

    for list_key in (
        "available_actions",
        "payment_actions",
        "excluded_prompt_actions",
        "inactive_actions",
        "unconfirmed_prompt_actions",
        "options",
    ):
        items = details.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("payment_evidence") or item.get("autoTapSolution") or item.get("manaPaymentOptions"):
                return {"present": True, "source_key": f"{list_key}.payment"}
            nested_cost = item.get("mana_cost")
            if isinstance(nested_cost, dict) and nested_cost and item.get("availability") == "available":
                # Available actions with mana costs only count when payment evidence was verified.
                continue

    raw = event.raw if isinstance(event.raw, dict) else {}
    if isinstance(raw.get("payCostsReq"), dict):
        return {"present": True, "source_key": "payCostsReq"}
    if any(key in raw for key in ("autoTapSolution", "manaPaymentOptions", "payment", "autoTapActionsReq")):
        return {"present": True, "source_key": "raw"}
    message_type = raw.get("type")
    if message_type == "ClientMessageType_PerformAutoTapActionsResp":
        return {"present": True, "source_key": "PerformAutoTapActionsResp"}
    return None


def _payment_near(
    events: list[ReducedTimelineEvent],
    index: int,
    anchor: ReducedTimelineEvent,
    *,
    direction: str,
) -> dict[str, Any] | None:
    """Look a few events prior/next for compact payment evidence."""
    if direction == "prior":
        window = reversed(events[max(0, index - 8) : index])
    else:
        window = events[index + 1 : index + 8]
    for event in window:
        if anchor.turn is not None and event.turn is not None and event.turn != anchor.turn:
            break
        if anchor.actor_seat is not None and event.actor_seat not in (None, anchor.actor_seat):
            continue
        payment = _payment_from_event(event)
        if payment:
            return payment
    return None


def _find_nearby_choice(
    events: list[ReducedTimelineEvent],
    index: int,
    prompt: ReducedTimelineEvent,
) -> str | None:
    prompt_entry = prompt.entry_index
    allowed = OPTION_TO_CHOICE_KINDS.get(prompt.kind, CHOICE_LIKE_KINDS)
    for event in events[index + 1 : index + 20]:
        if event.kind in OPTION_LIST_KINDS and event.kind != prompt.kind:
            # A later, different option menu closes this decision window.
            break
        if event.kind == "gre_prompt":
            continue
        if event.kind not in allowed:
            continue
        if prompt.turn is not None and event.turn is not None and event.turn != prompt.turn:
            # Allow opening mulligan/start prompts before turn tracking settles.
            if prompt.kind not in {"mulligan_options", "starting_player_options"}:
                break
        if event.entry_index < prompt_entry:
            continue
        if prompt.actor_seat is not None and event.actor_seat not in (None, prompt.actor_seat):
            continue
        return _trim_text(event.summary, 160)
    return None


def _find_prior_option_list(
    events: list[ReducedTimelineEvent],
    index: int,
    choice: ReducedTimelineEvent,
) -> tuple[list[dict[str, Any]], str | None]:
    """Walk backward for the closest compatible option-list event."""
    for event in reversed(events[max(0, index - 20) : index]):
        if event.kind not in OPTION_LIST_KINDS:
            continue
        if choice.turn is not None and event.turn is not None and event.turn != choice.turn:
            if event.kind not in {"mulligan_options", "starting_player_options"}:
                break
        if choice.actor_seat is not None and event.actor_seat not in (None, choice.actor_seat):
            continue
        allowed = OPTION_TO_CHOICE_KINDS.get(event.kind, CHOICE_LIKE_KINDS)
        if choice.kind not in allowed and choice.kind != "player_choice":
            continue
        options = _options_from_event(event)
        if options:
            return options, event.kind
        # Even without extractable option labels, record the link kind.
        return [], event.kind
    return [], None


def _board_context_near(game: GameSummary, event: ReducedTimelineEvent) -> dict[str, Any]:
    snapshot = _nearest_snapshot(game, event.entry_index)
    if snapshot is None:
        return {"turn": event.turn, "phase": event.phase, "step": event.step}
    stack_names = [
        card.card_name or f"object {card.instance_id}"
        for card in (snapshot.stack or [])[:MAX_STACK_NOTES]
    ]
    return {
        "turn": snapshot.turn if snapshot.turn is not None else event.turn,
        "phase": snapshot.phase or event.phase,
        "step": snapshot.step or event.step,
        "active_player": snapshot.active_player,
        "life_totals": dict(snapshot.life_totals or {}),
        "stack_top": stack_names,
    }


def _nearest_snapshot(game: GameSummary, entry_index: int):
    best = None
    for snapshot in game.snapshots:
        if snapshot.entry_index <= entry_index:
            best = snapshot
        else:
            break
    return best


def _attach_resolution_chains(game: GameSummary) -> None:
    """Attach only raw-reference-backed spell/effect relationships.

    Arena often emits many unrelated annotations close together.  Event
    proximity, turn number, and card-name similarity are therefore not causal
    evidence.  A link is accepted only when the later annotation explicitly
    names the cast spell as its affector, or when the same spell instance is
    itself moved off the stack as resolved/countered.
    """
    events = game.reduced_timeline
    for index, event in enumerate(events):
        if event.kind == "zone_transfer:CastSpell":
            pass
        elif event.kind == "performed_action" and "cast" in (event.summary or "").lower():
            pass
        else:
            continue

        links: list[dict[str, Any]] = []
        outcome = "cast_only"
        cast_instance_ids = _cast_instance_ids(event)
        explicit_targets = _targets_from_event(event)
        for later in events[index + 1 : index + 20]:
            if event.turn is not None and later.turn is not None and later.turn > event.turn + 1:
                break
            causal_basis = _causal_basis(cast_instance_ids, later)
            if causal_basis is None:
                continue

            role = "resolved_effect"
            if later.kind == "zone_transfer:Countered" and causal_basis == "same_spell_instance":
                role = "countered"
                outcome = "countered"
            elif later.kind == "zone_transfer:Resolve" and causal_basis == "same_spell_instance":
                role = "resolved"
                outcome = "resolved"
            elif later.kind in CAUSAL_EFFECT_KINDS:
                outcome = "resolved"
            else:
                continue

            link = {
                "event_id": _event_id(later),
                "kind": later.kind,
                "entry_index": later.entry_index,
                "summary": _trim_text(later.summary, 140),
                "card_name": later.card_name,
                "role": role,
                "causal_basis": causal_basis,
            }
            links.append(link)
            if later.kind == "targeting":
                explicit_targets.extend(_raw_target_refs(later))
            if role == "countered" or len(links) >= MAX_RESOLUTION_LINKS:
                break

        targets = _dedupe_target_refs(explicit_targets)
        chain = {
            "chain_version": 2,
            "cast_event_id": _event_id(event),
            "cast_entry_index": event.entry_index,
            "card_name": event.card_name,
            "spell_instance_ids": sorted(cast_instance_ids),
            "targets": targets[:MAX_AFFECTED],
            "outcome": outcome,
            "links": links[:MAX_RESOLUTION_LINKS],
            "attribution": "explicit_instance_refs" if links else "cast_observed_only",
        }
        event.details = {**event.details, "resolution_chain": chain}


def _attach_evidence_event_ids(game: GameSummary) -> None:
    """Give every reduced event a deterministic, fine-grained evidence ID."""
    per_entry: dict[int, int] = {}
    for event in game.reduced_timeline:
        ordinal = per_entry.get(event.entry_index, 0)
        per_entry[event.entry_index] = ordinal + 1
        event_id = f"evt-{event.entry_index}-{ordinal}"
        event.details = {**event.details, "evidence_event_id": event_id}


def _event_id(event: ReducedTimelineEvent) -> str:
    details = event.details if isinstance(event.details, dict) else {}
    value = details.get("evidence_event_id")
    return str(value) if value else f"evt-{event.entry_index}-0"


def _cast_instance_ids(event: ReducedTimelineEvent) -> set[int]:
    values: set[int] = set()
    if isinstance(event.instance_id, int):
        values.add(event.instance_id)
    raw = event.raw if isinstance(event.raw, dict) else {}
    values.update(_top_level_ints(raw.get("affectedIds")))
    details = event.details if isinstance(event.details, dict) else {}
    for key in ("instance_id", "spell_instance_id", "object_id"):
        values.update(_top_level_ints(details.get(key)))
    return values


def _causal_basis(cast_instance_ids: set[int], later: ReducedTimelineEvent) -> str | None:
    if not cast_instance_ids:
        return None
    raw = later.raw if isinstance(later.raw, dict) else {}
    affector_ids = set(_top_level_ints(raw.get("affectorId")))
    if cast_instance_ids & affector_ids:
        return "raw_affector_id"
    if later.kind in {"zone_transfer:Countered", "zone_transfer:Resolve"}:
        moved_ids: set[int] = set(_top_level_ints(raw.get("affectedIds")))
        if isinstance(later.instance_id, int):
            moved_ids.add(later.instance_id)
        if cast_instance_ids & moved_ids:
            return "same_spell_instance"
    return None


def _raw_target_refs(event: ReducedTimelineEvent) -> list[dict[str, Any]]:
    raw = event.raw if isinstance(event.raw, dict) else {}
    return [
        {"instance_id": value, "source": "raw_affected_id"}
        for value in _top_level_ints(raw.get("affectedIds"))
        if value not in {1, 2}
    ]


def _top_level_ints(value: Any) -> list[int]:
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, int) and not isinstance(item, bool)]
    return []


def _dedupe_target_refs(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for value in values:
        if not isinstance(value, dict):
            continue
        identity = (
            str(value.get("instance_id") or ""),
            str(value.get("name") or "").casefold(),
        )
        if identity in seen:
            continue
        seen.add(identity)
        result.append(value)
    return result


def _targets_from_event(event: ReducedTimelineEvent) -> list[dict[str, Any]]:
    details = event.details if isinstance(event.details, dict) else {}
    targets: list[dict[str, Any]] = []
    for key in ("targets", "target_ids", "affected_cards", "selected"):
        value = details.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    name = item.get("card_name") or item.get("name") or item.get("label")
                    if name:
                        targets.append({"name": _trim_text(str(name), 100)})
                elif isinstance(item, str) and item.strip():
                    targets.append({"name": _trim_text(item, 100)})
    # Summary patterns: "targeting X" / "target: X"
    summary = event.summary or ""
    match = re.search(r"target(?:ing|s)?[:\s]+(.+)$", summary, re.IGNORECASE)
    if match and not targets:
        targets.append({"name": _trim_text(match.group(1).rstrip("."), 100)})
    return targets


def _improve_object_identity(game: GameSummary) -> None:
    """Prefer named cards over raw object ids using snapshot/catalog maps."""
    name_by_instance: dict[int, str] = {}
    for snapshot in game.snapshots:
        for groups in (snapshot.battlefield, snapshot.graveyards, snapshot.known_hands):
            for cards in groups.values():
                for card in cards:
                    if card.card_name and card.instance_id is not None:
                        name_by_instance[card.instance_id] = card.card_name
        for card in list(snapshot.exile) + list(snapshot.stack):
            if card.card_name and card.instance_id is not None:
                name_by_instance[card.instance_id] = card.card_name

    object_pattern = re.compile(r"\bobject\s+(\d+)\b", re.IGNORECASE)
    for event in game.reduced_timeline:
        if event.instance_id is not None and not event.card_name:
            named = name_by_instance.get(event.instance_id)
            if named:
                event.card_name = named
                event.details = {
                    **event.details,
                    "identity": {
                        "instance_id": event.instance_id,
                        "resolved_name": named,
                        "source": "snapshot_map",
                    },
                }
        summary = event.summary or ""
        if "object " not in summary.lower():
            continue

        def _replace(match: re.Match[str]) -> str:
            instance_id = int(match.group(1))
            named = name_by_instance.get(instance_id)
            if named:
                return named
            return match.group(0)

        new_summary = object_pattern.sub(_replace, summary)
        if new_summary != summary:
            event.summary = new_summary
            event.details = {
                **event.details,
                "identity": {
                    **(event.details.get("identity") if isinstance(event.details.get("identity"), dict) else {}),
                    "summary_rewritten": True,
                },
            }


def _attach_interactive_stack_notes(game: GameSummary) -> None:
    """Mark multi-party interactive stack moments without dumping full GRE stack."""
    for event in game.reduced_timeline:
        snapshot = _nearest_snapshot(game, event.entry_index)
        if snapshot is None or not snapshot.stack:
            continue
        if len(snapshot.stack) < 2:
            continue
        # Only annotate decision/cast/target moments.
        if event.kind not in DECISION_KINDS | CAST_KINDS and "CastSpell" not in event.kind:
            continue
        controllers = {
            card.controller_seat_id
            for card in snapshot.stack
            if card.controller_seat_id is not None
        }
        # Multi-party only: same-controller multi-object stacks are not interactive.
        if len(controllers) < 2:
            continue
        stack_note = {
            "interactive": True,
            "stack_depth": len(snapshot.stack),
            "distinct_controllers": len(controllers),
            "top": [
                {
                    "name": card.card_name or f"object {card.instance_id}",
                    "controller_seat_id": card.controller_seat_id,
                }
                for card in snapshot.stack[:MAX_STACK_NOTES]
            ],
        }
        event.details = {**event.details, "interactive_stack": stack_note}


def _opening_facts(game: GameSummary) -> dict[str, Any]:
    first_active = None
    on_the_play_seat = None
    if game.snapshots:
        for snapshot in game.snapshots:
            if snapshot.active_player is not None:
                first_active = snapshot.active_player
                break
    if first_active is None:
        for event in game.timeline:
            if event.actor_seat is not None and event.kind in {"game_state", "turn_change"}:
                # fall through — prefer snapshot
                break
        for event in game.reduced_timeline:
            if event.kind == "turn_start" and event.turn == 1 and event.actor_seat is not None:
                first_active = event.actor_seat
                break

    on_the_play_seat = first_active
    player_on_play = None
    if game.player_seat_id is not None and on_the_play_seat is not None:
        player_on_play = game.player_seat_id == on_the_play_seat

    mulligan_events: list[dict[str, Any]] = []
    keep_events: list[dict[str, Any]] = []
    for event in game.reduced_timeline:
        if event.kind != "player_choice":
            continue
        outcome = _opening_hand_outcome(event.summary or "")
        if outcome is None:
            continue
        payload = {
            "entry_index": event.entry_index,
            "actor_seat": event.actor_seat,
            "summary": _trim_text(event.summary, 140),
            "outcome": outcome,
        }
        if outcome == "mulligan":
            mulligan_events.append(payload)
        else:
            keep_events.append(payload)
        if len(mulligan_events) + len(keep_events) >= 8:
            break

    return {
        "first_active_seat": first_active,
        "on_the_play_seat": on_the_play_seat,
        "player_on_the_play": player_on_play,
        "player_on_the_draw": (
            (not player_on_play) if isinstance(player_on_play, bool) else None
        ),
        "mulligan_events": mulligan_events[:6],
        "keep_events": keep_events[:4],
        "mulligan_count_player": sum(
            1
            for item in mulligan_events
            if item.get("actor_seat") == game.player_seat_id
        ),
        "keep_count_player": sum(
            1 for item in keep_events if item.get("actor_seat") == game.player_seat_id
        ),
        "source": "arena_log_derived",
    }


def _opening_hand_outcome(summary: str) -> str | None:
    """Classify opening-hand choice as mulligan vs keep; ignore unrelated choices."""
    text = " ".join(str(summary or "").lower().split())
    if not text:
        return None
    # Explicit keep phrasing (keep / keeps / keeping / kept opening hand).
    if re.search(r"\b(keep(?:s|ing)?|kept)\b", text) and (
        "hand" in text or "opening" in text or "mulligan" in text
    ):
        return "keep"
    if "opening hand" in text and "mulligan" not in text:
        # "selected opening hand" / "accepted opening hand" without mulligan verb.
        if re.search(r"\b(accept|accepted|select|selected|confirm|confirmed)\b", text):
            return "keep"
    if re.search(r"\bmulligan(?:s|ed|ing)?\b", text):
        return "mulligan"
    return None


def _evidence_gaps(game: GameSummary) -> list[str]:
    gaps: list[str] = []
    if game.player_seat_id is None:
        gaps.append("local_seat_unknown")
    if not game.deck:
        gaps.append("player_deck_missing")
    if not game.snapshots:
        gaps.append("board_snapshots_missing")
    if not game.reduced_timeline:
        gaps.append("reduced_timeline_empty")
        return gaps

    has_combat_event = any(
        event.kind in {"declare_attackers", "declare_blockers", "combat_damage", "attack_options", "block_options"}
        for event in game.reduced_timeline
    )
    has_combat_meta = False
    for snapshot in game.snapshots:
        for cards in snapshot.battlefield.values():
            for card in cards:
                if card.damage_assignments or card.ordered_blocker_ids or card.attack_target_id is not None:
                    has_combat_meta = True
                    break
    if has_combat_event and not has_combat_meta:
        gaps.append("combat_assignment_not_logged")

    has_attack = any(event.kind == "declare_attackers" for event in game.reduced_timeline)
    has_attack_options = any(event.kind == "attack_options" for event in game.reduced_timeline)
    if has_attack and not has_attack_options:
        gaps.append("attack_options_not_logged")

    has_block = any(event.kind == "declare_blockers" for event in game.reduced_timeline)
    has_block_options = any(event.kind == "block_options" for event in game.reduced_timeline)
    if has_block and not has_block_options:
        gaps.append("block_options_not_logged")

    player_decisions = [
        event
        for event in game.reduced_timeline
        if event.kind in DECISION_KINDS and event.actor_seat == game.player_seat_id
    ]
    if game.result == "lost" and not player_decisions:
        gaps.append("player_decisions_not_logged")

    choice_without_options = 0
    for event in game.reduced_timeline:
        package = event.details.get("decision_package") if isinstance(event.details, dict) else None
        if not isinstance(package, dict):
            continue
        if package.get("kind") != "choice" and not package.get("options") and package.get("chosen"):
            choice_without_options += 1
    if choice_without_options:
        gaps.append("choice_without_option_list")

    return gaps


def _dedupe_options(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in options:
        label = str(item.get("label") or "")
        if not label or label in seen:
            continue
        seen.add(label)
        result.append(item)
    return result


def _trim_text(value: str, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"
