from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from mtga_replay_coach.card_catalog import CardCatalog, CardRecord
from mtga_replay_coach.log_parser import (
    GameSummary,
    ReducedTimelineEvent,
    TimelineEvent,
)


ZONE_NAMES = {
    "ZoneType_Battlefield": "battlefield",
    "ZoneType_Command": "command zone",
    "ZoneType_Exile": "exile",
    "ZoneType_Graveyard": "graveyard",
    "ZoneType_Hand": "hand",
    "ZoneType_Library": "library",
    "ZoneType_Limbo": "limbo",
    "ZoneType_Pending": "pending",
    "ZoneType_Revealed": "revealed zone",
    "ZoneType_Stack": "stack",
    "ZoneType_Sideboard": "sideboard",
    "ZoneType_Suppressed": "suppressed zone",
}

ATTACK_MESSAGE_TYPES = {
    "ClientMessageType_DeclareAttackersResp",
    "ClientMessageType_SubmitAttackersReq",
}

BLOCK_MESSAGE_TYPES = {
    "ClientMessageType_DeclareBlockersResp",
    "ClientMessageType_SubmitBlockersReq",
}

ATTACKER_ID_KEYS = {
    "attacker",
    "attackerid",
    "attackerids",
    "attackerinstanceid",
    "attackerinstanceids",
}

ATTACKER_LIST_KEYS = {
    "attackers",
    "attackerids",
    "attackerinstanceids",
}

BLOCKER_ID_KEYS = {
    "blocker",
    "blockerid",
    "blockerids",
    "blockerinstanceid",
    "blockerinstanceids",
    "blockingcreature",
    "blockingcreatureid",
    "blockingcreatureids",
    "blockingcreatureinstanceid",
    "blockingcreatureinstanceids",
}

BLOCKER_LIST_KEYS = {
    "blockers",
    "blockerids",
    "blockerinstanceids",
}

COMBAT_TARGET_ID_KEYS = {
    "battle",
    "battleid",
    "battleids",
    "battleinstanceid",
    "battleinstanceids",
    "defender",
    "defenderid",
    "defendingplayer",
    "defendingplayerid",
    "damagerecipientid",
    "damagerecipientids",
    "planeswalker",
    "planeswalkerid",
    "planeswalkerids",
    "planeswalkerinstanceid",
    "planeswalkerinstanceids",
    "target",
    "targetid",
    "targetids",
    "targetinstanceid",
    "targetinstanceids",
}

COUNTER_TYPE_NAMES = {
    3: "poison",
}

PROMPT_DEDUPE_KINDS = {
    "action_prompt_options",
    "available_actions",
    "attack_options",
    "block_options",
    "casting_options",
    "damage_assignment_options",
    "gre_prompt",
    "group_options",
    "mulligan_options",
    "optional_action_options",
    "payment_options",
    "search_options",
    "selection_options",
    "starting_player_options",
    "targeting",
    "target_options",
}


@dataclass
class ZoneInfo:
    zone_id: int
    type: str | None
    owner_seat_id: int | None
    visibility: str | None


@dataclass
class CardObject:
    instance_id: int
    card_id: int | None = None
    zone_id: int | None = None
    owner_seat_id: int | None = None
    controller_seat_id: int | None = None
    visibility: str | None = None
    is_tapped: bool | None = None
    card_types: tuple[str, ...] = ()


class ReducedTimelineBuilder:
    def __init__(
        self,
        game: GameSummary,
        card_catalog: CardCatalog | None = None,
    ) -> None:
        self.game = game
        self.card_catalog = card_catalog
        self.zones: dict[int, ZoneInfo] = {}
        self.objects: dict[int, CardObject] = {}
        self.aliases: dict[int, int] = {}
        self.life_totals: dict[int, int] = {}
        self.poison_counters: dict[int, int] = {}
        self.current_turn: int | None = None
        self.current_phase: str | None = None
        self.current_step: str | None = None
        self.current_active_player: int | None = None
        self._seen_turns: set[int] = set()
        self._events: list[ReducedTimelineEvent] = []

    def build(self) -> list[ReducedTimelineEvent]:
        for event in self.game.timeline:
            if event.kind == "game_state":
                self._process_game_state(event)
            elif event.kind == "available_actions":
                self._process_available_actions(event)
            elif event.kind == "attack_options":
                self._process_attack_options(event)
            elif event.kind == "block_options":
                self._process_block_options(event)
            elif event.kind == "selection_options":
                self._process_selection_options(event)
            elif event.kind == "target_options":
                self._process_target_options(event)
            elif event.kind == "casting_options":
                self._process_casting_options(event)
            elif event.kind == "group_options":
                self._process_group_options(event)
            elif event.kind == "payment_options":
                self._process_payment_options(event)
            elif event.kind == "damage_assignment_options":
                self._process_damage_assignment_options(event)
            elif event.kind == "mulligan_options":
                self._process_mulligan_options(event)
            elif event.kind == "gre_prompt":
                self._process_gre_prompt(event)
            elif event.kind == "optional_action_options":
                self._process_optional_action_options(event)
            elif event.kind == "search_options":
                self._process_search_options(event)
            elif event.kind == "starting_player_options":
                self._process_starting_player_options(event)
            elif event.kind == "client_action":
                self._process_client_action(event)
            elif event.kind == "result":
                self._append(
                    ReducedTimelineEvent(
                        entry_index=event.entry_index,
                    kind="result",
                    timestamp=event.timestamp,
                    turn=self.game.max_turn or self.current_turn,
                    phase=self.current_phase,
                    step=self.current_step,
                        summary=event.summary,
                        raw=event.raw,
                        confidence="high",
                    )
                )
        return self._events

    def _process_game_state(self, event: TimelineEvent) -> None:
        state = event.raw.get("gameStateMessage", {})
        if not isinstance(state, dict):
            return

        self._update_turn_context(event, state)
        self._update_zones(state.get("zones", []))
        self._update_objects(state.get("gameObjects", []))
        self._update_life_totals(event, state.get("players", []))

        annotations = [
            annotation
            for annotation in state.get("annotations", [])
            if isinstance(annotation, dict)
        ]
        for annotation in annotations:
            if "AnnotationType_ObjectIdChanged" in _annotation_types(annotation):
                self._handle_object_id_changed(annotation)

        for annotation in annotations:
            self._process_annotation(event, annotation)

    def _process_attack_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("declareAttackersReq", {})
        if isinstance(request, dict) and _has_selected_damage_recipient(request.get("attackers")):
            return
        candidates = _combat_option_items(
            request,
            preferred_key="qualifiedAttackers",
            fallback_key="attackers",
        )
        labels = self._attack_option_labels(candidates)
        if not labels:
            return
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="attack_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary="Player could attack with " + _join_phrases(labels) + ".",
                confidence="medium",
                raw=event.raw,
            )
        )

    def _process_block_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("declareBlockersReq", {})
        candidates = _combat_option_items(
            request,
            preferred_key="qualifiedBlockers",
            fallback_key="blockers",
        )
        labels = self._block_option_labels(candidates)
        if not labels:
            return
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="block_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary="Player could block with " + _join_phrases(labels) + ".",
                confidence="medium",
                raw=event.raw,
            )
        )

    def _process_available_actions(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        payload = event.raw.get("actionsAvailableReq", {})
        actions = payload.get("actions", []) if isinstance(payload, dict) else []
        if not isinstance(actions, list):
            return
        available_action_details = [
            detail
            for action in actions
            if isinstance(action, dict)
            if (detail := self._available_action_detail(action, bucket="actions")) is not None
            and detail.get("availability") == "available"
        ]
        prompt_action_details = [
            detail
            for action in actions
            if isinstance(action, dict)
            if (detail := self._available_action_detail(action, bucket="actions")) is not None
            and detail.get("availability") != "available"
        ]
        inactive_actions = payload.get("inactiveActions") if isinstance(payload, dict) else None
        inactive_action_details = [
            detail
            for action in (inactive_actions if isinstance(inactive_actions, list) else [])
            if isinstance(action, dict)
            if (detail := self._available_action_detail(action, bucket="inactiveActions")) is not None
        ]
        labels = _dedupe_strings(
            [
                str(detail.get("label"))
                for detail in available_action_details
                if detail.get("label")
            ]
        )
        if not labels:
            self._append_action_prompt_options(
                event=event,
                prompt_action_details=prompt_action_details,
                inactive_action_details=inactive_action_details,
            )
            return
        total = len(labels)
        visible_labels = labels[:6]
        suffix = f", plus {total - len(visible_labels)} more" if total > len(visible_labels) else ""
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="available_actions",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=f"Arena showed available player actions: {_join_phrases(visible_labels)}{suffix}.",
                confidence="high",
                details={
                    "source": "GREMessageType_ActionsAvailableReq",
                    "available_actions": available_action_details,
                    "excluded_prompt_actions": prompt_action_details,
                    "inactive_actions": inactive_action_details,
                    "availability_note": (
                        "Actions with mana costs are listed here only when Arena supplied payment evidence "
                        "such as autoTapSolution or manaPaymentOptions; this is prompt evidence, not independent rules evaluation."
                    ),
                },
                raw=event.raw,
            )
        )
        self._append_action_prompt_options(
            event=event,
            prompt_action_details=prompt_action_details,
            inactive_action_details=inactive_action_details,
        )

    def _append_action_prompt_options(
        self,
        event: TimelineEvent,
        prompt_action_details: list[dict[str, Any]],
        inactive_action_details: list[dict[str, Any]],
    ) -> None:
        unconfirmed = prompt_action_details + inactive_action_details
        visible = [
            str(detail.get("label"))
            for detail in unconfirmed
            if detail.get("label")
        ][:6]
        if not visible:
            return
        hidden_count = max(0, len(unconfirmed) - len(visible))
        suffix = f", plus {hidden_count} more" if hidden_count else ""
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="action_prompt_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=(
                    "Arena also listed unconfirmed or inactive action prompt options: "
                    f"{_join_phrases(visible)}{suffix}."
                ),
                confidence="low",
                details={
                    "source": "GREMessageType_ActionsAvailableReq",
                    "unconfirmed_prompt_actions": prompt_action_details,
                    "inactive_actions": inactive_action_details,
                    "availability_note": (
                        "These are preserved for context but are not counted in available_actions."
                    ),
                },
                raw=event.raw,
            )
        )

    def _process_selection_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("selectNReq", {})
        if not isinstance(request, dict):
            return
        choices = self._choice_card_payloads(request.get("ids"))
        if not choices:
            return
        source = self._source_card_payload(request)
        min_sel = request.get("minSel")
        max_sel = request.get("maxSel")
        labels = [choice.get("label") or "unknown card" for choice in choices]
        summary = (
            f"Player had a card-selection choice"
            f"{' from ' + source['label'] if source and source.get('label') else ''}: "
            f"select {min_sel if isinstance(min_sel, int) else '?'}"
            f"{'' if min_sel == max_sel else '-' + str(max_sel if isinstance(max_sel, int) else '?')} "
            f"from {_join_phrases(labels[:8])}"
            f"{', plus ' + str(len(labels) - 8) + ' more' if len(labels) > 8 else ''}."
        )
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="selection_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=summary,
                confidence="high",
                details={
                    "source": "GREMessageType_SelectNReq",
                    "source_card": source,
                    "min_selection": min_sel,
                    "max_selection": max_sel,
                    "context": request.get("context"),
                    "option_context": request.get("optionContext"),
                    "id_type": request.get("idType"),
                    "choices": choices,
                    "unfiltered_choices": self._choice_card_payloads(request.get("unfilteredIds")),
                    "allow_cancel": event.raw.get("allowCancel"),
                    "allow_undo": event.raw.get("allowUndo"),
                    "prompt": _prompt_payload(event.raw.get("prompt"), request.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_target_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("selectTargetsReq", {})
        target_groups = request.get("targets") if isinstance(request, dict) else None
        if not isinstance(target_groups, list):
            return
        groups: list[dict[str, Any]] = []
        labels: list[str] = []
        for group in target_groups:
            if not isinstance(group, dict):
                continue
            options = []
            for target in group.get("targets") or []:
                if not isinstance(target, dict):
                    continue
                option = self._target_option_payload(target)
                if option:
                    options.append(option)
                    if option.get("label"):
                        labels.append(str(option["label"]))
            groups.append(
                {
                    "target_index": group.get("targetIdx"),
                    "min_targets": group.get("minTargets"),
                    "max_targets": group.get("maxTargets"),
                    "selected_targets": group.get("selectedTargets"),
                    "targeting_ability_grp_id": group.get("targetingAbilityGrpId"),
                    "targeting_player": group.get("targetingPlayer"),
                    "prompt": _prompt_payload(group.get("prompt")),
                    "options": options,
                }
            )
        if not groups:
            return
        source = self._source_card_payload(request)
        visible = _dedupe_strings(labels)[:8]
        summary = (
            f"Player had target choices"
            f"{' for ' + source['label'] if source and source.get('label') else ''}: "
            f"{_join_phrases(visible) if visible else 'target options were listed'}"
            f"{', plus ' + str(max(0, len(labels) - len(visible))) + ' more' if len(labels) > len(visible) else ''}."
        )
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="target_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=summary,
                confidence="high",
                details={
                    "source": "GREMessageType_SelectTargetsReq",
                    "source_card": source,
                    "ability_grp_id": request.get("abilityGrpId"),
                    "target_groups": groups,
                    "allow_cancel": event.raw.get("allowCancel"),
                    "allow_undo": event.raw.get("allowUndo"),
                    "prompt": _prompt_payload(event.raw.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_casting_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("castingTimeOptionsReq", {})
        options = request.get("castingTimeOptionReq") if isinstance(request, dict) else None
        if not isinstance(options, list):
            return
        option_payloads = [
            payload
            for option in options
            if isinstance(option, dict)
            if (payload := self._casting_option_payload(option)) is not None
        ]
        if not option_payloads:
            return
        labels = [str(option.get("label")) for option in option_payloads if option.get("label")]
        source = next(
            (
                option.get("source_card")
                for option in option_payloads
                if isinstance(option.get("source_card"), dict)
            ),
            None,
        )
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="casting_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=(
                    f"Player had casting option(s)"
                    f"{' for ' + source['label'] if source and source.get('label') else ''}: "
                    f"{_join_phrases(labels[:8])}"
                    f"{', plus ' + str(len(labels) - 8) + ' more' if len(labels) > 8 else ''}."
                ),
                confidence="high",
                details={
                    "source": "GREMessageType_CastingTimeOptionsReq",
                    "options": option_payloads,
                    "allow_cancel": event.raw.get("allowCancel"),
                    "allow_undo": event.raw.get("allowUndo"),
                    "prompt": _prompt_payload(event.raw.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_group_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("groupReq", {})
        if not isinstance(request, dict):
            return
        choices = self._choice_card_payloads(request.get("instanceIds"))
        if not choices:
            return
        destinations = [_group_spec_payload(spec) for spec in request.get("groupSpecs") or [] if isinstance(spec, dict)]
        labels = [choice.get("label") or "unknown card" for choice in choices]
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="group_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=(
                    f"Player had grouping/ordering choices for {_join_phrases(labels[:8])}."
                ),
                confidence="high",
                details={
                    "source": "GREMessageType_GroupReq",
                    "source_card": self._source_card_payload(request),
                    "group_type": request.get("groupType"),
                    "context": request.get("context"),
                    "choices": choices,
                    "destinations": destinations,
                    "allow_cancel": event.raw.get("allowCancel"),
                    "prompt": _prompt_payload(event.raw.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_payment_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("payCostsReq", {})
        if not isinstance(request, dict):
            return
        payment_actions = request.get("paymentActions")
        payment_action_items = (
            payment_actions.get("actions")
            if isinstance(payment_actions, dict)
            else []
        )
        action_details = [
            detail
            for action in (payment_action_items or [])
            if isinstance(action, dict)
            if (detail := self._available_action_detail(action, bucket="paymentActions")) is not None
        ]
        effect_cost = request.get("effectCostReq") if isinstance(request.get("effectCostReq"), dict) else None
        effect_choices = []
        if effect_cost:
            selection = effect_cost.get("costSelection")
            if isinstance(selection, dict):
                effect_choices = self._choice_card_payloads(selection.get("ids"))
        auto_tap_solutions = _auto_tap_solutions_payload(request.get("autoTapActionsReq"))
        mana_cost = _mana_cost_payload(request.get("manaCost"))
        has_payment = bool(
            auto_tap_solutions
            or any(isinstance(item, dict) and item.get("payment_evidence") for item in action_details)
            or mana_cost
        )
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="payment_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary="Player had cost-payment choices.",
                confidence="high",
                details={
                    "source": "GREMessageType_PayCostsReq",
                    "mana_cost": mana_cost,
                    "payment_actions": action_details,
                    "effect_cost_type": effect_cost.get("effectCostType") if effect_cost else None,
                    "effect_cost_choices": effect_choices,
                    "auto_tap_solutions": auto_tap_solutions,
                    "payment_evidence": (
                        {"has_payment_evidence": True, "sources": [{"type": "payCostsReq"}]}
                        if has_payment
                        else None
                    ),
                    "allow_cancel": event.raw.get("allowCancel"),
                    "allow_undo": event.raw.get("allowUndo"),
                    "prompt": _prompt_payload(event.raw.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_mulligan_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("mulliganReq", {})
        if not isinstance(request, dict):
            request = {}
        prompt = _prompt_payload(event.raw.get("prompt"))
        hand_size = None
        if isinstance(prompt, dict):
            for item in prompt.get("prompts") or []:
                if not isinstance(item, dict):
                    continue
                for param in item.get("parameters") or []:
                    if not isinstance(param, dict):
                        continue
                    if param.get("name") == "NumberOfCards" and isinstance(param.get("number_value"), int):
                        hand_size = param["number_value"]
                        break
        options = [
            {"label": "Keep hand", "decision": "MulliganOption_AcceptHand"},
            {"label": "Mulligan", "decision": "MulliganOption_Mulligan"},
        ]
        mulligan_type = request.get("mulliganType")
        summary = "Player was prompted to keep or mulligan"
        if isinstance(hand_size, int):
            summary += f" a {hand_size}-card hand"
        summary += "."
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="mulligan_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=summary,
                confidence="high",
                details={
                    "source": "GREMessageType_MulliganReq",
                    "mulligan_type": mulligan_type,
                    "hand_size": hand_size,
                    "options": options,
                    "prompt": prompt,
                },
                raw=event.raw,
            )
        )

    def _process_gre_prompt(self, event: TimelineEvent) -> None:
        # Compact GRE prompt metadata only (no UI spam dumps).
        prompt = _prompt_payload(event.raw.get("prompt"))
        if not prompt:
            return
        prompt_id = None
        params: list[dict[str, Any]] = []
        for item in prompt.get("prompts") or []:
            if not isinstance(item, dict):
                continue
            if prompt_id is None:
                prompt_id = item.get("prompt_id")
            for param in (item.get("parameters") or [])[:6]:
                if not isinstance(param, dict):
                    continue
                params.append(
                    {
                        key: param.get(key)
                        for key in ("name", "type", "number_value", "string_value")
                        if param.get(key) not in (None, "", [])
                    }
                )
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="gre_prompt",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=f"Arena prompt {prompt_id if prompt_id is not None else 'unknown'}.",
                confidence="medium",
                details={
                    "source": "GREMessageType_PromptReq",
                    "prompt_id": prompt_id,
                    "prompt_parameters": params[:6],
                    "prompt": prompt,
                },
                raw=event.raw,
            )
        )

    def _process_optional_action_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        message = event.raw.get("optionalActionMessage", {})
        if not isinstance(message, dict):
            return
        action_types = [
            str(item)
            for item in (message.get("optionalActionTypes") or [])
            if item
        ][:8]
        recipient_ids = _int_values(message.get("recipientIds"))[:8]
        source_id = message.get("sourceId") if isinstance(message.get("sourceId"), int) else None
        source_label = self._instance_label(source_id) if source_id is not None else None
        options = [
            {"label": "Accept optional action", "decision": "OptionResponse_Allow_Yes"},
            {"label": "Decline optional action", "decision": "OptionResponse_Allow_No"},
        ]
        type_text = _join_phrases(action_types) if action_types else "optional effect"
        summary = f"Player had an optional action prompt ({type_text})"
        if source_label:
            summary += f" from {source_label}"
        summary += "."
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="optional_action_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=summary,
                confidence="high",
                details={
                    "source": "GREMessageType_OptionalActionMessage",
                    "source_id": source_id,
                    "source_label": source_label,
                    "optional_action_types": action_types,
                    "recipient_ids": recipient_ids,
                    "options": options,
                    "allow_cancel": event.raw.get("allowCancel"),
                    "prompt": _prompt_payload(event.raw.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_search_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("searchReq", {})
        if not isinstance(request, dict):
            request = {}
        choices = self._choice_card_payloads(request.get("ids") or request.get("cards"))
        labels = [str(item.get("label") or "card") for item in choices if isinstance(item, dict)]
        min_sel = request.get("minSel")
        max_sel = request.get("maxSel")
        summary = "Player had a library/search selection"
        if labels:
            summary += f": {_join_phrases(labels[:8])}"
            if len(labels) > 8:
                summary += f", plus {len(labels) - 8} more"
        summary += "."
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="search_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=summary,
                confidence="high",
                details={
                    "source": "GREMessageType_SearchReq",
                    "min_selection": min_sel,
                    "max_selection": max_sel,
                    "choices": choices[:12],
                    "options": [{"label": label} for label in labels[:8]],
                    "prompt": _prompt_payload(event.raw.get("prompt"), request.get("prompt")),
                },
                raw=event.raw,
            )
        )

    def _process_starting_player_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("chooseStartingPlayerReq", {})
        if not isinstance(request, dict):
            return
        seat_ids = _int_values(request.get("systemSeatIds"))
        options = []
        for seat_id in seat_ids[:4]:
            options.append(
                {
                    "label": self._seat_label(seat_id),
                    "seat_id": seat_id,
                }
            )
        if not options:
            options = [
                {"label": "Play first"},
                {"label": "Draw first"},
            ]
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="starting_player_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary=(
                    "Player was prompted to choose who starts: "
                    + _join_phrases(
                        [
                            str(item.get("label"))
                            for item in options
                            if item.get("label")
                        ]
                    )
                    + "."
                ),
                confidence="high",
                details={
                    "source": "GREMessageType_ChooseStartingPlayerReq",
                    "team_type": request.get("teamType"),
                    "options": options,
                    "seat_ids": seat_ids,
                },
                raw=event.raw,
            )
        )

    def _process_damage_assignment_options(self, event: TimelineEvent) -> None:
        if event.actor_seat != self.game.player_seat_id:
            return
        request = event.raw.get("assignDamageReq", {})
        assigners = request.get("damageAssigners") if isinstance(request, dict) else None
        if not isinstance(assigners, list):
            return
        details = []
        for assigner in assigners:
            if not isinstance(assigner, dict):
                continue
            details.append(
                {
                    "source": self._card_reference_for_instance(assigner.get("instanceId")),
                    "total_damage": assigner.get("totalDamage"),
                    "assignments": [
                        {
                            "target": self._card_reference_for_instance(item.get("instanceId")),
                            "min_damage": item.get("minDamage"),
                            "assigned_damage": item.get("assignedDamage"),
                        }
                        for item in assigner.get("assignments") or []
                        if isinstance(item, dict)
                    ],
                    "prompt": _prompt_payload(assigner.get("decisionPrompt")),
                }
            )
        if not details:
            return
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="damage_assignment_options",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=event.actor_seat,
                summary="Player had combat damage assignment choices.",
                confidence="high",
                details={
                    "source": "GREMessageType_AssignDamageReq",
                    "damage_assigners": details,
                },
                raw=event.raw,
            )
        )

    def _update_turn_context(self, event: TimelineEvent, state: dict[str, Any]) -> None:
        turn_info = state.get("turnInfo", {})
        if not isinstance(turn_info, dict):
            turn_info = {}

        turn = turn_info.get("turnNumber")
        if isinstance(turn, int) and turn > 0:
            if self.current_turn is None or turn >= self.current_turn:
                self.current_turn = turn
        elif isinstance(event.turn, int) and event.turn > 0:
            if self.current_turn is None or event.turn >= self.current_turn:
                self.current_turn = event.turn

        phase = turn_info.get("phase")
        if isinstance(phase, str):
            self.current_phase = phase
            if "step" not in turn_info:
                self.current_step = None
        elif isinstance(event.phase, str):
            self.current_phase = event.phase
            if event.step is None:
                self.current_step = None

        step = turn_info.get("step")
        if isinstance(step, str):
            self.current_step = step
        elif isinstance(event.step, str):
            self.current_step = event.step

        active_player = turn_info.get("activePlayer")
        if isinstance(active_player, int):
            self.current_active_player = active_player
        elif isinstance(event.actor_seat, int):
            self.current_active_player = event.actor_seat

        if (
            self.current_turn is not None
            and self.current_turn > 0
            and self.current_turn not in self._seen_turns
        ):
            self._seen_turns.add(self.current_turn)
            actor = self._seat_label(self.current_active_player)
            self._append(
                ReducedTimelineEvent(
                    entry_index=event.entry_index,
                    kind="turn_start",
                    timestamp=event.timestamp,
                    turn=self.current_turn,
                    phase=self.current_phase,
                    step=self.current_step,
                    actor_seat=self.current_active_player,
                    summary=f"Turn {self.current_turn} started for {actor}.",
                    confidence="high",
                )
            )

    def _update_zones(self, zones: Any) -> None:
        if not isinstance(zones, list):
            return
        for zone in zones:
            if not isinstance(zone, dict):
                continue
            zone_id = zone.get("zoneId")
            if not isinstance(zone_id, int):
                continue
            zone_info = ZoneInfo(
                zone_id=zone_id,
                type=zone.get("type") if isinstance(zone.get("type"), str) else None,
                owner_seat_id=(
                    zone.get("ownerSeatId")
                    if isinstance(zone.get("ownerSeatId"), int)
                    else None
                ),
                visibility=(
                    zone.get("visibility")
                    if isinstance(zone.get("visibility"), str)
                    else None
                ),
            )
            self.zones[zone_id] = zone_info

            for instance_id in zone.get("objectInstanceIds", []):
                if not isinstance(instance_id, int):
                    continue
                resolved_id = self._resolve_instance_id(instance_id)
                if resolved_id in self.objects:
                    self.objects[resolved_id].zone_id = zone_id

    def _update_objects(self, game_objects: Any) -> None:
        if not isinstance(game_objects, list):
            return
        for game_object in game_objects:
            if not isinstance(game_object, dict):
                continue
            instance_id = game_object.get("instanceId")
            if not isinstance(instance_id, int):
                continue
            existing = self.objects.get(instance_id)
            card_id = game_object.get("overlayGrpId") or game_object.get("grpId")
            card_types = game_object.get("cardTypes", [])
            self.objects[instance_id] = CardObject(
                instance_id=instance_id,
                card_id=card_id if isinstance(card_id, int) else (existing.card_id if existing else None),
                zone_id=(
                    game_object.get("zoneId")
                    if isinstance(game_object.get("zoneId"), int)
                    else (existing.zone_id if existing else None)
                ),
                owner_seat_id=(
                    game_object.get("ownerSeatId")
                    if isinstance(game_object.get("ownerSeatId"), int)
                    else (existing.owner_seat_id if existing else None)
                ),
                controller_seat_id=(
                    game_object.get("controllerSeatId")
                    if isinstance(game_object.get("controllerSeatId"), int)
                    else (existing.controller_seat_id if existing else None)
                ),
                visibility=(
                    game_object.get("visibility")
                    if isinstance(game_object.get("visibility"), str)
                    else (existing.visibility if existing else None)
                ),
                is_tapped=(
                    game_object.get("isTapped")
                    if isinstance(game_object.get("isTapped"), bool)
                    else (existing.is_tapped if existing else None)
                ),
                card_types=tuple(x for x in card_types if isinstance(x, str)),
            )

    def _update_life_totals(self, event: TimelineEvent, players: Any) -> None:
        if not isinstance(players, list):
            return
        for player in players:
            if not isinstance(player, dict):
                continue
            seat = player.get("systemSeatNumber")
            life_total = player.get("lifeTotal")
            if not isinstance(seat, int) or not isinstance(life_total, int):
                continue
            previous = self.life_totals.get(seat)
            self.life_totals[seat] = life_total
            if previous is None or previous == life_total:
                continue
            delta = life_total - previous
            direction = "gained" if delta > 0 else "lost"
            self._append(
                ReducedTimelineEvent(
                    entry_index=event.entry_index,
                    kind="life_change",
                    timestamp=event.timestamp,
                    turn=self.current_turn,
                    phase=self.current_phase,
                    step=self.current_step,
                    actor_seat=seat,
                    summary=f"{self._seat_label(seat)} {direction} {abs(delta)} life ({previous} -> {life_total}).",
                    confidence="high",
                    details={"life_before": previous, "life_after": life_total},
                    raw=player,
                )
            )

    def _handle_object_id_changed(self, annotation: dict[str, Any]) -> None:
        details = _details_map(annotation)
        original = _first_int(details.get("orig_id"))
        new = _first_int(details.get("new_id"))
        if original is None or new is None:
            return
        self.aliases[original] = new
        old_object = self.objects.get(original)
        new_object = self.objects.get(new)
        if old_object is not None and new_object is None:
            self.objects[new] = CardObject(
                instance_id=new,
                card_id=old_object.card_id,
                zone_id=old_object.zone_id,
                owner_seat_id=old_object.owner_seat_id,
                controller_seat_id=old_object.controller_seat_id,
                visibility=old_object.visibility,
                is_tapped=old_object.is_tapped,
                card_types=old_object.card_types,
            )
        elif old_object is not None and new_object is not None:
            if new_object.card_id is None:
                new_object.card_id = old_object.card_id
            if new_object.owner_seat_id is None:
                new_object.owner_seat_id = old_object.owner_seat_id
            if new_object.is_tapped is None:
                new_object.is_tapped = old_object.is_tapped

    def _process_annotation(
        self,
        event: TimelineEvent,
        annotation: dict[str, Any],
    ) -> None:
        types = _annotation_types(annotation)
        if "AnnotationType_ZoneTransfer" in types:
            self._handle_zone_transfer(event, annotation)
        elif "AnnotationType_DamageDealt" in types:
            self._handle_damage(event, annotation)
        elif "AnnotationType_PlayerSelectingTargets" in types:
            self._handle_targeting(
                event,
                annotation,
                action="began selecting targets",
            )
        elif "AnnotationType_PlayerSubmittedTargets" in types:
            self._handle_targeting(
                event,
                annotation,
                action="submitted targets",
            )
        elif "AnnotationType_TokenCreated" in types:
            self._handle_token_created(event, annotation)
        elif "AnnotationType_CounterAdded" in types:
            self._handle_counter_added(event, annotation)

    def _handle_zone_transfer(
        self,
        event: TimelineEvent,
        annotation: dict[str, Any],
    ) -> None:
        details = _details_map(annotation)
        source_zone_id = _first_int(details.get("zone_src"))
        destination_zone_id = _first_int(details.get("zone_dest"))
        category = _zone_transfer_category(_first_string(details.get("category")))
        instance_id = _first_int(annotation.get("affectedIds"))
        resolved_id = self._resolve_instance_id(instance_id) if instance_id is not None else None
        card = self.objects.get(resolved_id) if resolved_id is not None else None

        source_zone = self.zones.get(source_zone_id) if source_zone_id is not None else None
        destination_zone = (
            self.zones.get(destination_zone_id) if destination_zone_id is not None else None
        )
        actor_seat = (
            card.controller_seat_id
            if card and card.controller_seat_id is not None
            else (
                card.owner_seat_id
                if card and card.owner_seat_id is not None
                else (
                    destination_zone.owner_seat_id
                    if destination_zone and destination_zone.owner_seat_id is not None
                    else self.current_active_player
                )
            )
        )

        card_label = self._card_label(card)
        card_record = self._card_record(card)
        source = _zone_label(source_zone)
        destination = _zone_label(destination_zone)
        summary = self._zone_transfer_summary(
            category=category,
            actor_seat=actor_seat,
            card_label=card_label,
            source=source,
            destination=destination,
            card=card,
        )

        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind=f"zone_transfer:{category}",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=actor_seat,
                summary=summary,
                card_id=card.card_id if card else None,
                card_name=card_record.name if card_record else None,
                card_type_line=card_record.type_line if card_record else None,
                oracle_text=card_record.oracle_text if card_record else None,
                scryfall_id=card_record.scryfall_id if card_record else None,
                instance_id=resolved_id,
                from_zone=source,
                to_zone=destination,
                confidence="high" if category in {"Draw", "PlayLand", "CastSpell"} else "medium",
                raw=annotation,
            )
        )

        if card and destination_zone_id is not None:
            card.zone_id = destination_zone_id
            if destination_zone and destination_zone.visibility:
                card.visibility = destination_zone.visibility

    def _zone_transfer_summary(
        self,
        category: str,
        actor_seat: int | None,
        card_label: str,
        source: str | None,
        destination: str | None,
        card: CardObject | None,
    ) -> str:
        actor = self._seat_label(actor_seat)
        card_phrase = "a card" if card_label == "hidden card" else card_label
        if category == "Draw":
            return f"{actor} drew {card_phrase}."
        if category == "PlayLand":
            return f"{actor} played {card_label}."
        if category == "CastSpell":
            return f"{actor} cast {card_label}."
        if category == "Resolve":
            if destination == "battlefield":
                return f"{card_label} resolved onto the battlefield."
            return f"{card_label} resolved to {destination or 'another zone'}."
        if category == "Countered":
            return f"{card_label} was countered and moved to {destination or 'another zone'}."
        if category == "Discard":
            return f"{actor} discarded {card_phrase}."
        if category == "Return":
            return f"{card_label} returned to {destination or 'another zone'}."
        if category == "SBA_Damage":
            return f"{card_label} moved to {destination or 'another zone'} due to damage/state-based actions."
        if category == "Put":
            return f"{actor} put {card_phrase} into {destination or 'another zone'}."
        if category == "Move":
            return f"{card_label} moved from {source or 'unknown zone'} to {destination or 'unknown zone'}."
        return f"{card_label} moved from {source or 'unknown zone'} to {destination or 'unknown zone'} ({category})."

    def _handle_damage(self, event: TimelineEvent, annotation: dict[str, Any]) -> None:
        details = _details_map(annotation)
        target_ids = _int_values(annotation.get("affectedIds"))
        damage_amounts = _damage_amounts(details.get("damage"), len(target_ids))
        source = self.objects.get(self._resolve_instance_id(annotation.get("affectorId")))
        if not target_ids or not damage_amounts:
            return
        card_record = self._card_record(source)
        damage_type = arena_damage_type(details)
        kind = "combat_damage" if damage_type == "combat" else "damage"
        for target, amount in zip(target_ids, damage_amounts):
            target_label = (
                self._seat_label(target)
                if target in {1, 2}
                else self._instance_label(target)
            )
            self._append(
                ReducedTimelineEvent(
                    entry_index=event.entry_index,
                    kind=kind,
                    timestamp=event.timestamp,
                    turn=self.current_turn,
                    phase=self.current_phase,
                    step=self.current_step,
                    actor_seat=source.controller_seat_id if source else None,
                    summary=f"{self._card_label(source)} dealt {amount} damage to {target_label}.",
                    card_id=source.card_id if source else None,
                    card_name=card_record.name if card_record else None,
                    card_type_line=card_record.type_line if card_record else None,
                    oracle_text=card_record.oracle_text if card_record else None,
                    scryfall_id=card_record.scryfall_id if card_record else None,
                    instance_id=source.instance_id if source else None,
                    confidence="medium",
                    details={
                        "damage_type": damage_type,
                        "amount": amount,
                        "source_id": self._resolve_instance_id(annotation.get("affectorId")),
                        "target_id": target,
                        "target_seat_id": target if target in {1, 2} else None,
                    },
                    raw={
                        **annotation,
                        "replayCoachTargetId": target,
                        "replayCoachDamage": amount,
                    },
                )
            )

    def _handle_token_created(self, event: TimelineEvent, annotation: dict[str, Any]) -> None:
        instance_id = _first_int(annotation.get("affectedIds"))
        resolved_id = self._resolve_instance_id(instance_id)
        card = self.objects.get(resolved_id)
        card_record = self._card_record(card)
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="token_created",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=card.controller_seat_id if card else self.current_active_player,
                summary=f"Token created: {self._card_label(card)}.",
                card_id=card.card_id if card else None,
                card_name=card_record.name if card_record else None,
                card_type_line=card_record.type_line if card_record else None,
                oracle_text=card_record.oracle_text if card_record else None,
                scryfall_id=card_record.scryfall_id if card_record else None,
                instance_id=resolved_id,
                confidence="medium",
                raw=annotation,
            )
        )

    def _handle_counter_added(self, event: TimelineEvent, annotation: dict[str, Any]) -> None:
        affected_id = _first_int(annotation.get("affectedIds"))
        card = self.objects.get(self._resolve_instance_id(affected_id))
        details = _details_map(annotation)
        amount = _first_int(details.get("transaction_amount")) or 1
        counter_type = _first_int(details.get("counter_type"))
        counter_phrase = _counter_phrase(amount, counter_type)
        card_record = self._card_record(card)
        if affected_id in {1, 2}:
            target_label = self._seat_label(affected_id)
            actor_seat = affected_id
            if counter_type == 3:
                self.poison_counters[affected_id] = (
                    self.poison_counters.get(affected_id, 0) + amount
                )
                summary = (
                    f"{counter_phrase} added to {target_label} "
                    f"(total {self.poison_counters[affected_id]})."
                )
            else:
                summary = f"{counter_phrase} added to {target_label}."
            instance_id = None
        else:
            actor_seat = card.controller_seat_id if card else self.current_active_player
            summary = f"{counter_phrase} added to {self._card_label(card)}."
            instance_id = card.instance_id if card else affected_id
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind="counter_added",
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=actor_seat,
                summary=summary,
                card_id=card.card_id if card else None,
                card_name=card_record.name if card_record else None,
                card_type_line=card_record.type_line if card_record else None,
                oracle_text=card_record.oracle_text if card_record else None,
                scryfall_id=card_record.scryfall_id if card_record else None,
                instance_id=instance_id,
                confidence="medium" if affected_id in {1, 2} else "low",
                raw=annotation,
            )
        )

    def _handle_targeting(
        self,
        event: TimelineEvent,
        annotation: dict[str, Any],
        action: str,
    ) -> None:
        actor_seat = _first_int(annotation.get("affectorId"))
        confidence = "medium" if actor_seat in {1, 2} else "low"
        if actor_seat not in {1, 2}:
            actor_seat = self.current_active_player
        actor = self._seat_label(actor_seat) if actor_seat in {1, 2} else "A player"
        self._append_annotation_event(
            event,
            annotation,
            kind="targeting",
            summary=f"{actor} {action}.",
            confidence=confidence,
            actor_seat=actor_seat,
        )

    def _append_annotation_event(
        self,
        event: TimelineEvent,
        annotation: dict[str, Any],
        kind: str,
        summary: str,
        confidence: str,
        actor_seat: int | None = None,
    ) -> None:
        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind=kind,
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=actor_seat if actor_seat is not None else self.current_active_player,
                summary=summary,
                confidence=confidence,
                raw=annotation,
            )
        )

    def _process_client_action(self, event: TimelineEvent) -> None:
        payload = event.raw
        message_type = payload.get("type")
        kind = "player_choice"
        actor_seat = self.game.player_seat_id
        details: dict[str, Any] = {"source": message_type}
        if message_type == "ClientMessageType_MulliganResp":
            decision = payload.get("mulliganResp", {}).get("decision")
            summary = (
                "Player kept their opening hand."
                if decision == "MulliganOption_AcceptHand"
                else f"Player made mulligan decision: {decision or 'unknown'}."
            )
            details["decision"] = decision
        elif message_type == "ClientMessageType_ChooseStartingPlayerResp":
            summary = self._choose_starting_player_summary(payload)
            response = payload.get("chooseStartingPlayerResp")
            if isinstance(response, dict):
                details["chosen_seat_id"] = response.get("systemSeatId")
                details["chosen_team_id"] = response.get("teamId")
        elif message_type == "ClientMessageType_ConcedeReq":
            summary = "Player conceded."
        elif message_type == "ClientMessageType_SelectNResp":
            summary = self._select_n_summary(payload)
            details.update(self._select_n_details(payload))
        elif message_type == "ClientMessageType_SelectTargetsResp":
            summary = self._select_targets_summary(payload)
            details.update(self._select_targets_details(payload))
        elif message_type in ATTACK_MESSAGE_TYPES:
            kind = "declare_attackers"
            actor_seat = self.current_active_player or self.game.player_seat_id
            summary = self._declare_attackers_summary(payload, actor_label=self._seat_label(actor_seat))
            if (
                message_type == "ClientMessageType_SubmitAttackersReq"
                and summary == f"{self._seat_label(actor_seat)} declared attackers."
            ):
                return
        elif message_type in BLOCK_MESSAGE_TYPES:
            kind = "declare_blockers"
            actor_seat = self._defending_player_seat() or self.game.player_seat_id
            summary = self._declare_blockers_summary(payload, actor_label=self._seat_label(actor_seat))
            if (
                message_type == "ClientMessageType_SubmitBlockersReq"
                and summary == f"{self._seat_label(actor_seat)} declared blockers."
            ):
                return
        elif message_type == "ClientMessageType_PerformActionResp":
            kind = "performed_action"
            summary = self._perform_action_summary(payload)
            details.update(self._perform_action_details(payload))
            if not details.get("performed_actions"):
                return
        elif message_type == "ClientMessageType_SubmitTargetsReq":
            return
        elif message_type == "ClientMessageType_CastingTimeOptionsResp":
            summary = self._casting_time_response_summary(payload)
            details.update(self._casting_time_response_details(payload))
        elif message_type == "ClientMessageType_CancelActionReq":
            return
        elif message_type == "ClientMessageType_OptionalActionResp":
            summary = "Player answered an optional action prompt."
            # Arena logs use optionalResp; accept optionalActionResp as a fallback.
            response = payload.get("optionalResp")
            if not isinstance(response, dict):
                response = payload.get("optionalActionResp")
            if isinstance(response, dict):
                decision = response.get("response") or response.get("decision") or response.get("option")
                details["response"] = {
                    key: value
                    for key, value in response.items()
                    if key in {"option", "decision", "response", "grpId", "sourceId", "abilityGrpId"}
                }
                if decision in {"OptionResponse_Allow_Yes", "OptionResponse_Yes", "yes", True}:
                    summary = "Player accepted an optional action."
                elif decision in {"OptionResponse_Allow_No", "OptionResponse_No", "no", False}:
                    summary = "Player declined an optional action."
                elif decision:
                    summary = f"Player answered an optional action: {decision}."
        elif message_type == "ClientMessageType_SearchResp":
            summary = "Player submitted a search response."
            response = payload.get("searchResp")
            if isinstance(response, dict):
                selected = self._choice_card_payloads(response.get("ids"))
                details["selected"] = selected
                if selected:
                    labels = [
                        str(item.get("label"))
                        for item in selected
                        if isinstance(item, dict) and item.get("label")
                    ]
                    if labels:
                        summary = "Player searched and selected: " + _join_phrases(labels[:6]) + "."
        elif message_type == "ClientMessageType_PerformAutoTapActionsResp":
            summary = "Player accepted an auto-tap mana payment."
            details["auto_tap_accepted"] = True
            details["payment_evidence"] = {
                "has_payment_evidence": True,
                "sources": [{"type": "PerformAutoTapActionsResp"}],
            }
            response = payload.get("performAutoTapActionsResp")
            if isinstance(response, dict) and response:
                details["auto_tap_response"] = {
                    key: response.get(key)
                    for key in ("actions", "autoTapActions", "solutionIndex")
                    if response.get(key) not in (None, [], {})
                }
        elif message_type == "ClientMessageType_GroupResp":
            summary = self._group_summary(payload)
            details.update(self._group_details(payload))
        else:
            summary = event.summary

        self._append(
            ReducedTimelineEvent(
                entry_index=event.entry_index,
                kind=kind,
                timestamp=event.timestamp,
                turn=self.current_turn,
                phase=self.current_phase,
                step=self.current_step,
                actor_seat=actor_seat,
                summary=summary,
                confidence="medium",
                details={
                    key: value
                    for key, value in details.items()
                    if value not in (None, [], {})
                },
                raw=payload,
            )
        )

    def _declare_attackers_summary(self, payload: dict[str, Any], actor_label: str) -> str:
        pairs = _combat_pairs(
            payload,
            primary_keys=ATTACKER_ID_KEYS,
            secondary_keys=COMBAT_TARGET_ID_KEYS,
        )
        if pairs:
            pieces = []
            for attacker_id, target_id in pairs:
                attacker = self._instance_label(attacker_id)
                if target_id is None:
                    pieces.append(attacker)
                else:
                    pieces.append(f"{attacker} at {self._combat_target_label(target_id)}")
            return f"{actor_label} declared attackers: " + _join_phrases(pieces) + "."

        attacker_ids = _collect_ids_by_key(payload, ATTACKER_ID_KEYS)
        if attacker_ids:
            labels = [self._instance_label(instance_id) for instance_id in attacker_ids]
            return f"{actor_label} declared attackers: " + _join_phrases(labels) + "."

        auto_target = self._auto_declared_attack_target(payload)
        if auto_target is not None:
            return f"{actor_label} declared attackers at {auto_target}."

        if _has_empty_list_key(payload, ATTACKER_LIST_KEYS):
            return f"{actor_label} declared no attackers."

        return f"{actor_label} declared attackers."

    def _declare_blockers_summary(self, payload: dict[str, Any], actor_label: str) -> str:
        pairs = _combat_pairs(
            payload,
            primary_keys=BLOCKER_ID_KEYS,
            secondary_keys=ATTACKER_ID_KEYS,
        )
        if pairs:
            pieces = self._blocker_pair_summary_pieces(pairs)
            return f"{actor_label} declared blockers: " + _join_phrases(pieces) + "."

        blocker_ids = _collect_ids_by_key(payload, BLOCKER_ID_KEYS)
        if blocker_ids:
            labels = [self._instance_label(instance_id) for instance_id in blocker_ids]
            return f"{actor_label} declared blockers: " + _join_phrases(labels) + "."

        if _has_empty_list_key(payload, BLOCKER_LIST_KEYS):
            return f"{actor_label} declared no blockers."

        return f"{actor_label} declared blockers."

    def _blocker_pair_summary_pieces(
        self,
        pairs: list[tuple[int, int | None]],
    ) -> list[str]:
        order: list[tuple[str, int]] = []
        grouped_blockers: dict[int, list[int]] = {}
        for blocker_id, attacker_id in pairs:
            if attacker_id is None:
                order.append(("single", blocker_id))
                continue
            if attacker_id not in grouped_blockers:
                grouped_blockers[attacker_id] = []
                order.append(("group", attacker_id))
            if blocker_id not in grouped_blockers[attacker_id]:
                grouped_blockers[attacker_id].append(blocker_id)

        pieces: list[str] = []
        for kind, instance_id in order:
            if kind == "single":
                pieces.append(self._instance_label(instance_id))
                continue
            blocker_labels = [
                self._instance_label(blocker_id)
                for blocker_id in grouped_blockers.get(instance_id, [])
            ]
            attacker_label = self._instance_label(instance_id)
            if len(blocker_labels) <= 1:
                blocker = blocker_labels[0] if blocker_labels else "unknown blocker"
                pieces.append(f"{blocker} blocked {attacker_label}")
            else:
                pieces.append(
                    f"{_join_ordered_phrases(blocker_labels)} blocked {attacker_label}"
                )
        return pieces

    def _choose_starting_player_summary(self, payload: dict[str, Any]) -> str:
        response = payload.get("chooseStartingPlayerResp", {})
        if not isinstance(response, dict):
            return "Player chose a starting player."
        seat = response.get("systemSeatId")
        if isinstance(seat, int):
            return f"Player chose {self._seat_label(seat)} to take the first turn."
        team_id = response.get("teamId")
        if isinstance(team_id, int):
            return f"Player chose team {team_id} to take the first turn."
        return "Player chose a starting player."

    def _select_n_summary(self, payload: dict[str, Any]) -> str:
        response = payload.get("selectNResp", {})
        ids = response.get("ids") if isinstance(response, dict) else None
        selected_ids = _int_values(ids)
        if not selected_ids:
            return "Player submitted a selection/choice response."
        labels = [self._instance_label(instance_id) for instance_id in selected_ids]
        return "Player selected: " + _join_phrases(labels) + "."

    def _select_n_details(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = payload.get("selectNResp", {})
        if not isinstance(response, dict):
            return {}
        return {
            "selected": self._choice_card_payloads(response.get("ids")),
            "selected_ids": _int_values(response.get("ids")),
        }

    def _group_summary(self, payload: dict[str, Any]) -> str:
        response = payload.get("groupResp", {})
        groups = response.get("groups") if isinstance(response, dict) else None
        if not isinstance(groups, list):
            return "Player grouped or ordered selected cards."
        pieces: list[str] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            labels = [self._instance_label(instance_id) for instance_id in _int_values(group.get("ids"))]
            if not labels:
                continue
            destination = _group_destination_label(group)
            if destination:
                pieces.append(f"{_join_phrases(labels)} to {destination}")
            else:
                pieces.append(_join_phrases(labels))
        if pieces:
            return "Player ordered/grouped: " + "; ".join(pieces) + "."
        return "Player grouped or ordered selected cards."

    def _group_details(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = payload.get("groupResp", {})
        groups = response.get("groups") if isinstance(response, dict) else None
        if not isinstance(groups, list):
            return {}
        return {
            "group_type": response.get("groupType"),
            "groups": [
                {
                    "cards": self._choice_card_payloads(group.get("ids")),
                    "ids": _int_values(group.get("ids")),
                    "destination": _group_spec_payload(group),
                }
                for group in groups
                if isinstance(group, dict)
            ],
        }

    def _select_targets_summary(self, payload: dict[str, Any]) -> str:
        targets = (
            payload.get("selectTargetsResp", {})
            .get("target", {})
            .get("targets", [])
        )
        labels = []
        if isinstance(targets, list):
            for target in targets:
                if not isinstance(target, dict):
                    continue
                labels.append(self._selected_target_label(target))
        if labels:
            return "Player selected target(s): " + ", ".join(labels) + "."
        return "Player selected target(s)."

    def _select_targets_details(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = payload.get("selectTargetsResp", {})
        target_group = response.get("target") if isinstance(response, dict) else None
        targets = target_group.get("targets") if isinstance(target_group, dict) else None
        if not isinstance(targets, list):
            return {}
        return {
            "target_index": target_group.get("targetIdx"),
            "selected_targets": [
                option
                for target in targets
                if isinstance(target, dict)
                if (option := self._target_option_payload(target)) is not None
            ],
        }

    def _selected_target_label(self, target: dict[str, Any]) -> str:
        for key in (
            "playerSystemSeatId",
            "targetPlayerSystemSeatId",
            "targetSystemSeatId",
            "targetPlayerId",
            "targetTeamId",
        ):
            seat_id = target.get(key)
            if isinstance(seat_id, int):
                return self._seat_label(seat_id)

        instance_id = target.get("targetInstanceId")
        if isinstance(instance_id, int):
            card = self.objects.get(self._resolve_instance_id(instance_id))
            return self._card_label(card) if card else self._combat_target_label(instance_id)

        target_id = target.get("targetId")
        if isinstance(target_id, int):
            return self._combat_target_label(target_id)

        return "unknown target"

    def _perform_action_summary(self, payload: dict[str, Any]) -> str:
        details = self._perform_action_details(payload).get("performed_actions") or []
        labels = [str(detail.get("label")) for detail in details if detail.get("label")]
        if labels:
            return "Player performed action(s): " + _join_phrases(labels[:6]) + "."
        return "Player performed an action."

    def _perform_action_details(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = payload.get("performActionResp", {})
        actions = response.get("actions") if isinstance(response, dict) else None
        if not isinstance(actions, list):
            return {}
        action_details = [
            detail
            for action in actions
            if isinstance(action, dict)
            if (detail := self._available_action_detail(action, bucket="performActionResp")) is not None
        ]
        return {
            "performed_actions": action_details,
            "auto_pass_priority": response.get("autoPassPriority"),
        }

    def _casting_time_response_summary(self, payload: dict[str, Any]) -> str:
        response = payload.get("castingTimeOptionsResp", {})
        option = (
            response.get("castingTimeOptionResp")
            if isinstance(response, dict)
            else None
        )
        if isinstance(option, dict):
            option_type = option.get("castingTimeOptionType")
            if isinstance(option_type, str):
                label = option_type.removeprefix("CastingTimeOptionType_").replace("_", " ").lower()
                return f"Player selected casting option: {label}."
        return "Player selected a casting option."

    def _casting_time_response_details(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = payload.get("castingTimeOptionsResp", {})
        option = (
            response.get("castingTimeOptionResp")
            if isinstance(response, dict)
            else None
        )
        if not isinstance(option, dict):
            return {}
        option_payload = self._casting_option_payload(option)
        return {"selected_casting_option": option_payload}

    def _available_action_labels(self, actions: list[Any]) -> list[str]:
        labels: list[str] = []
        seen: set[str] = set()
        for action in actions:
            if not isinstance(action, dict):
                continue
            label = self._available_action_label(action)
            if label is None or label in seen:
                continue
            seen.add(label)
            labels.append(label)
        return labels

    def _available_action_label(self, action: dict[str, Any]) -> str | None:
        action_type = action.get("actionType")
        if action_type in {
            "ActionType_Activate_Mana",
            "ActionType_FloatMana",
            "ActionType_Pass",
        }:
            return None
        card_label = self._action_card_label(action)
        if action_type == "ActionType_Cast":
            return f"cast {card_label}"
        if action_type == "ActionType_Play":
            return f"play {card_label}"
        if action_type == "ActionType_Activate":
            return f"activate {card_label}"
        if isinstance(action_type, str):
            cleaned = action_type.removeprefix("ActionType_").replace("_", " ").lower()
            return f"{cleaned} {card_label}" if card_label else cleaned
        return None

    def _available_action_detail(
        self,
        action: dict[str, Any],
        bucket: str,
    ) -> dict[str, Any] | None:
        label = self._available_action_label(action)
        if label is None:
            return None
        action_type = action.get("actionType")
        availability, reason = self._action_availability(action, bucket=bucket)
        instance_id = _first_int_value(
            action.get("instanceId"),
            action.get("sourceId"),
            action.get("alternativeSourceZcid"),
        )
        resolved_id = self._resolve_instance_id(instance_id)
        card = self.objects.get(resolved_id)
        record = self._action_card_record(action)
        detail = {
            "label": label,
            "action_type": action_type,
            "availability": availability,
            "availability_reason": reason,
            "bucket": bucket,
            "instance_id": resolved_id or instance_id,
            "grp_id": action.get("grpId") if isinstance(action.get("grpId"), int) else None,
            "facet_id": action.get("facetId") if isinstance(action.get("facetId"), int) else None,
            "ability_grp_id": action.get("abilityGrpId") if isinstance(action.get("abilityGrpId"), int) else None,
            "alternative_grp_id": (
                action.get("alternativeGrpId")
                if isinstance(action.get("alternativeGrpId"), int)
                else None
            ),
            "card": self._card_reference_payload(card=card, record=record, instance_id=resolved_id or instance_id),
            "mana_cost": _mana_cost_payload(action.get("manaCost")),
            "payment_evidence": _payment_evidence_payload(action),
        }
        return {key: value for key, value in detail.items() if value not in (None, [], {})}

    def _action_availability(self, action: dict[str, Any], bucket: str) -> tuple[str, str]:
        if bucket == "inactiveActions":
            return "inactive", "Arena listed this under inactiveActions."
        action_type = action.get("actionType")
        if action_type in {
            "ActionType_Activate_Mana",
            "ActionType_FloatMana",
            "ActionType_Pass",
        }:
            return "not_counted", "Mana activation, float-mana, and pass prompts are not strategic action lines."
        if _mana_cost_requires_payment(action.get("manaCost")) and not _has_payment_evidence(action):
            return (
                "unverified_payment",
                "Arena did not include payment evidence for this mana cost.",
            )
        return "available", "Arena listed this action with payment/prompt evidence."

    def _action_card_record(self, action: dict[str, Any]) -> CardRecord | None:
        instance_id = _first_int_value(
            action.get("instanceId"),
            action.get("sourceId"),
            action.get("alternativeSourceZcid"),
        )
        card = self.objects.get(self._resolve_instance_id(instance_id))
        if card is not None:
            return self._card_record(card)
        group_id = action.get("grpId")
        if isinstance(group_id, int) and self.card_catalog:
            return self.card_catalog.lookup(group_id)
        return None

    def _action_card_label(self, action: dict[str, Any]) -> str:
        instance_id = (
            action.get("instanceId")
            if isinstance(action.get("instanceId"), int)
            else action.get("sourceId")
        )
        card = self.objects.get(self._resolve_instance_id(instance_id))
        if card is not None:
            return self._card_label(card)
        group_id = action.get("grpId")
        if isinstance(group_id, int):
            record = self.card_catalog.lookup(group_id) if self.card_catalog else None
            return record.name if record else _card_id_label(group_id)
        ability_group_id = action.get("abilityGrpId")
        if isinstance(ability_group_id, int):
            return f"ability {ability_group_id}"
        if isinstance(instance_id, int):
            return f"object {instance_id}"
        return "unknown card"

    def _choice_card_payloads(self, ids: Any) -> list[dict[str, Any]]:
        choices = []
        for instance_id in _int_values(ids):
            choice = self._card_reference_for_instance(instance_id)
            if choice:
                choices.append(choice)
        return choices

    def _source_card_payload(self, request: dict[str, Any]) -> dict[str, Any] | None:
        return self._card_reference_for_instance(
            _first_int_value(
                request.get("sourceId"),
                request.get("affectedId"),
                request.get("affectorId"),
                request.get("objectId"),
            )
        )

    def _card_reference_for_instance(self, instance_id: Any) -> dict[str, Any] | None:
        resolved_id = self._resolve_instance_id(instance_id)
        card = self.objects.get(resolved_id)
        if card is not None:
            return self._card_reference_payload(
                card=card,
                record=self._card_record(card),
                instance_id=resolved_id,
            )
        if isinstance(instance_id, int):
            return {
                "instance_id": instance_id,
                "label": self._combat_target_label(instance_id),
            }
        return None

    def _card_reference_payload(
        self,
        card: CardObject | None,
        record: CardRecord | None,
        instance_id: int | None,
    ) -> dict[str, Any] | None:
        if card is None and record is None and instance_id is None:
            return None
        card_id = card.card_id if card else (record.arena_id if record else None)
        label = self._card_label(card) if card else (record.name if record else None)
        payload = {
            "instance_id": instance_id,
            "card_id": card_id,
            "label": label or (_card_id_label(card_id) if card_id is not None else None),
            "card_name": record.name if record else None,
            "card_type_line": record.type_line if record else None,
            "mana_cost": record.mana_cost if record else None,
            "mana_value": record.mana_value if record else None,
            "oracle_text": record.oracle_text if record else None,
            "colors": list(record.colors) if record else [],
            "scryfall_id": record.scryfall_id if record else None,
            "scryfall_oracle_id": record.scryfall_oracle_id if record else None,
            "legalities": record.legalities if record else {},
            "set_code": record.set_code if record else None,
            "collector_number": record.collector_number if record else None,
            "owner_seat_id": card.owner_seat_id if card else None,
            "controller_seat_id": card.controller_seat_id if card else None,
            "zone": _zone_label(self.zones.get(card.zone_id)) if card and card.zone_id is not None else None,
            "visibility": card.visibility if card else None,
            "is_tapped": card.is_tapped if card else None,
        }
        return {key: value for key, value in payload.items() if value not in (None, [], {})}

    def _target_option_payload(self, target: dict[str, Any]) -> dict[str, Any] | None:
        for key in (
            "playerSystemSeatId",
            "targetPlayerSystemSeatId",
            "targetSystemSeatId",
            "targetPlayerId",
            "targetTeamId",
        ):
            seat_id = target.get(key)
            if isinstance(seat_id, int):
                return {
                    "target_type": "player",
                    "seat_id": seat_id,
                    "label": self._seat_label(seat_id),
                    "legal_action": target.get("legalAction"),
                    "highlight": target.get("highlight"),
                }
        instance_id = _first_int_value(
            target.get("targetInstanceId"),
            target.get("targetId"),
            target.get("damageRecipientId"),
            target.get("battleInstanceId"),
            target.get("battleId"),
            target.get("planeswalkerInstanceId"),
            target.get("planeswalkerId"),
        )
        if instance_id is None:
            return None
        payload = self._card_reference_for_instance(instance_id) or {
            "instance_id": instance_id,
            "label": self._combat_target_label(instance_id),
        }
        payload.update(
            {
                "target_type": target.get("type") or "object",
                "legal_action": target.get("legalAction"),
                "highlight": target.get("highlight"),
            }
        )
        return {key: value for key, value in payload.items() if value not in (None, [], {})}

    def _casting_option_payload(self, option: dict[str, Any]) -> dict[str, Any] | None:
        option_type = option.get("castingTimeOptionType")
        source = self._source_card_payload(option)
        modal_req = option.get("modalReq") if isinstance(option.get("modalReq"), dict) else None
        modal_options = []
        excluded_options = []
        if modal_req:
            modal_options = [
                _ability_reference_payload(item)
                for item in modal_req.get("modalOptions") or []
                if isinstance(item, dict)
            ]
            excluded_options = [
                _ability_reference_payload(item)
                for item in modal_req.get("excludedOptions") or []
                if isinstance(item, dict)
            ]
        label = _casting_option_label(option_type, modal_options)
        payload = {
            "label": label,
            "casting_time_option_type": option_type,
            "cto_id": option.get("ctoId"),
            "is_required": option.get("isRequired"),
            "source_card": source,
            "grp_id": option.get("grpId") if isinstance(option.get("grpId"), int) else None,
            "mana_cost": _mana_cost_payload(option.get("manaCost")),
            "payment_evidence": _payment_evidence_payload(option),
            "modal": (
                {
                    "ability_grp_id": modal_req.get("abilityGrpId"),
                    "min_selection": modal_req.get("minSel"),
                    "max_selection": modal_req.get("maxSel"),
                    "options": modal_options,
                    "excluded_options": excluded_options,
                }
                if modal_req
                else None
            ),
        }
        return {key: value for key, value in payload.items() if value not in (None, [], {})}

    def _attack_option_labels(self, candidates: list[Any]) -> list[str]:
        labels: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            attacker_ids = _direct_ids_for_keys(candidate, ATTACKER_ID_KEYS)
            if not attacker_ids:
                continue
            target_labels = self._legal_damage_recipient_labels(candidate)
            for attacker_id in attacker_ids:
                attacker = self._instance_label(attacker_id)
                if target_labels:
                    for target in target_labels:
                        label = f"{attacker} at {target}"
                        if label not in seen:
                            seen.add(label)
                            labels.append(label)
                elif attacker not in seen:
                    seen.add(attacker)
                    labels.append(attacker)
        return labels[:8]

    def _block_option_labels(self, candidates: list[Any]) -> list[str]:
        labels: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            blocker_ids = _direct_ids_for_keys(candidate, BLOCKER_ID_KEYS)
            if not blocker_ids:
                continue
            attacker_ids = _candidate_attacker_ids(candidate)
            for blocker_id in blocker_ids:
                blocker = self._instance_label(blocker_id)
                if attacker_ids:
                    for attacker_id in attacker_ids:
                        label = f"{blocker} on {self._instance_label(attacker_id)}"
                        if label not in seen:
                            seen.add(label)
                            labels.append(label)
                elif blocker not in seen:
                    seen.add(blocker)
                    labels.append(blocker)
        return labels[:8]

    def _legal_damage_recipient_labels(self, candidate: dict[str, Any]) -> list[str]:
        recipients = candidate.get("legalDamageRecipients")
        if not isinstance(recipients, list):
            recipients = []
        labels: list[str] = []
        for recipient in recipients:
            if not isinstance(recipient, dict):
                continue
            player_seat = recipient.get("playerSystemSeatId")
            if isinstance(player_seat, int):
                labels.append(self._seat_label(player_seat))
                continue
            target_instance_id = (
                recipient.get("targetInstanceId")
                or recipient.get("targetId")
                or recipient.get("damageRecipientId")
                or recipient.get("battleInstanceId")
                or recipient.get("battleId")
                or recipient.get("battle")
                or recipient.get("planeswalkerInstanceId")
                or recipient.get("planeswalkerId")
            )
            if isinstance(target_instance_id, int):
                labels.append(self._combat_target_label(target_instance_id))
        if not labels:
            selected = candidate.get("selectedDamageRecipient")
            if isinstance(selected, dict):
                labels = self._legal_damage_recipient_labels(
                    {"legalDamageRecipients": [selected]}
                )
        return _dedupe_strings(labels)

    def _instance_label(self, instance_id: Any) -> str:
        resolved_id = self._resolve_instance_id(instance_id)
        card = self.objects.get(resolved_id)
        if card is not None:
            return self._card_label(card)
        if isinstance(instance_id, int):
            return f"object {instance_id}"
        return "unknown object"

    def _combat_target_label(self, target_id: Any) -> str:
        if isinstance(target_id, int) and target_id in {1, 2}:
            return self._seat_label(target_id)
        return self._instance_label(target_id)

    def _auto_declared_attack_target(self, payload: dict[str, Any]) -> str | None:
        recipient = _find_key(payload, "autoDeclareDamageRecipient")
        if not isinstance(recipient, dict):
            return None
        player_seat = recipient.get("playerSystemSeatId")
        if isinstance(player_seat, int):
            return self._seat_label(player_seat)
        target_instance_id = (
            recipient.get("targetInstanceId")
            or recipient.get("targetId")
            or recipient.get("damageRecipientId")
            or recipient.get("battleInstanceId")
            or recipient.get("battleId")
            or recipient.get("battle")
            or recipient.get("planeswalkerInstanceId")
            or recipient.get("planeswalkerId")
        )
        if isinstance(target_instance_id, int):
            return self._combat_target_label(target_instance_id)
        return None

    def _card_label(self, card: CardObject | None) -> str:
        if card is None:
            return "unknown card"
        zone = self.zones.get(card.zone_id) if card.zone_id is not None else None
        hidden_from_player = (
            self.game.player_seat_id is not None
            and card.owner_seat_id is not None
            and card.owner_seat_id != self.game.player_seat_id
            and (
                card.visibility == "Visibility_Private"
                or (zone is not None and zone.visibility == "Visibility_Private")
            )
        )
        if hidden_from_player:
            return "hidden card"
        card_record = self._card_record(card)
        if card_record is not None:
            return card_record.name
        return _card_id_label(card.card_id)

    def _card_record(self, card: CardObject | None) -> CardRecord | None:
        if card is None or self.card_catalog is None:
            return None
        return self.card_catalog.lookup(card.card_id)

    def _seat_label(self, seat_id: int | None) -> str:
        if seat_id is None:
            return "unknown seat"
        if seat_id == self.game.player_seat_id:
            return "Player"
        if seat_id == self.game.opponent_seat_id:
            return "Opponent"
        return f"seat {seat_id}"

    def _defending_player_seat(self) -> int | None:
        if self.current_active_player == self.game.player_seat_id:
            return self.game.opponent_seat_id
        if self.current_active_player == self.game.opponent_seat_id:
            return self.game.player_seat_id
        return self.game.player_seat_id

    def _resolve_instance_id(self, instance_id: Any) -> int | None:
        if not isinstance(instance_id, int):
            return None
        seen = set()
        current = instance_id
        while current in self.aliases and current not in seen:
            seen.add(current)
            current = self.aliases[current]
        return current

    def _append(self, event: ReducedTimelineEvent) -> None:
        if self._events and _merge_hidden_card_repeat(self._events[-1], event):
            return
        if (
            self._events
            and event.kind in PROMPT_DEDUPE_KINDS
            and self._events[-1].kind == event.kind
            and self._events[-1].summary == event.summary
        ):
            return
        if (
            self._events
            and self._events[-1].kind == event.kind
            and self._events[-1].summary == event.summary
            and self._events[-1].raw == event.raw
        ):
            return
        self._events.append(event)


def _first_int_value(*values: Any) -> int | None:
    for value in values:
        result = _first_int(value)
        if result is not None:
            return result
    return None


def _mana_cost_requires_payment(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            continue
        count = item.get("count")
        if isinstance(count, int) and count > 0:
            return True
        if count is None:
            return True
    return False


def _has_payment_evidence(action: dict[str, Any]) -> bool:
    if _auto_tap_actions(action.get("autoTapSolution")):
        return True
    if _auto_tap_actions(action.get("autoTapActionsReq")):
        return True
    if isinstance(action.get("manaPaymentOptions"), list) and action.get("manaPaymentOptions"):
        return True
    if isinstance(action.get("manaSelections"), list) and action.get("manaSelections"):
        return True
    if isinstance(action.get("autoTapActions"), list) and action.get("autoTapActions"):
        return True
    return False


def _payment_evidence_payload(action: dict[str, Any]) -> dict[str, Any] | None:
    sources = []
    auto_tap = _auto_tap_actions(action.get("autoTapSolution"))
    if auto_tap:
        sources.append({"type": "autoTapSolution", "actions": auto_tap})
    auto_tap_req = _auto_tap_solutions_payload(action.get("autoTapActionsReq"))
    if auto_tap_req:
        sources.append({"type": "autoTapActionsReq", "solutions": auto_tap_req})
    mana_payment_options = action.get("manaPaymentOptions")
    if isinstance(mana_payment_options, list) and mana_payment_options:
        sources.append(
            {
                "type": "manaPaymentOptions",
                "options": [_mana_payment_option_payload(item) for item in mana_payment_options if isinstance(item, dict)],
            }
        )
    mana_selections = action.get("manaSelections")
    if isinstance(mana_selections, list) and mana_selections:
        sources.append(
            {
                "type": "manaSelections",
                "selections": [
                    {
                        "instance_id": item.get("instanceId"),
                        "ability_grp_id": item.get("abilityGrpId"),
                        "options": [
                            _mana_payment_option_payload(option)
                            for option in item.get("options") or []
                            if isinstance(option, dict)
                        ],
                    }
                    for item in mana_selections
                    if isinstance(item, dict)
                ],
            }
        )
    if not sources:
        return None
    return {"has_payment_evidence": True, "sources": sources}


def _auto_tap_solutions_payload(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    solutions = value.get("autoTapSolutions")
    if not isinstance(solutions, list):
        actions = _auto_tap_actions(value)
        return [{"auto_tap_actions": actions}] if actions else []
    payloads = []
    for solution in solutions:
        actions = _auto_tap_actions(solution)
        if actions:
            payloads.append({"auto_tap_actions": actions})
    return payloads


def _auto_tap_actions(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    actions = value.get("autoTapActions")
    if not isinstance(actions, list):
        return []
    payloads = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        payloads.append(
            {
                "instance_id": action.get("instanceId"),
                "ability_grp_id": action.get("abilityGrpId"),
                "mana_payment_option": _mana_payment_option_payload(
                    action.get("manaPaymentOption")
                ),
            }
        )
    return [
        {key: value for key, value in payload.items() if value not in (None, [], {})}
        for payload in payloads
    ]


def _mana_payment_option_payload(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    mana = value.get("mana")
    if not isinstance(mana, list):
        return None
    return {
        "mana": [
            {
                "mana_id": item.get("manaId"),
                "color": item.get("color"),
                "source_instance_id": item.get("srcInstanceId"),
                "ability_grp_id": item.get("abilityGrpId"),
                "count": item.get("count"),
            }
            for item in mana
            if isinstance(item, dict)
        ]
    }


def _mana_cost_payload(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, list) or not value:
        return None
    items = []
    for item in value:
        if not isinstance(item, dict):
            continue
        colors = item.get("color")
        color_labels = [_mana_color_label(color) for color in colors] if isinstance(colors, list) else []
        count = item.get("count")
        items.append(
            {
                "colors": color_labels,
                "count": count,
                "object_id": item.get("objectId"),
                "ability_grp_id": item.get("abilityGrpId"),
            }
        )
    if not items:
        return None
    return {
        "text": mana_cost_display(items),
        "items": [
            {key: value for key, value in item.items() if value not in (None, [], {})}
            for item in items
        ],
    }


def mana_cost_display(items: list[dict[str, Any]]) -> str | None:
    """Each GRE cost item lists alternatives for one symbol, repeated by count."""
    text_parts = []
    for item in items:
        if not isinstance(item, dict):
            continue
        colors = item.get("colors")
        count = item.get("count")
        if not isinstance(colors, list) or not all(isinstance(color, str) for color in colors):
            continue
        if not isinstance(count, int) or not colors:
            continue
        if colors == ["Generic"]:
            text_parts.append(f"{{{count}}}")
        else:
            symbol = "/".join(_mana_symbol(color) for color in colors)
            text_parts.append(f"{{{symbol}}}" * max(1, count))
    return "".join(text_parts) or None


def _mana_color_label(value: Any) -> str:
    if not isinstance(value, str):
        return str(value)
    return value.removeprefix("ManaColor_")


def _mana_symbol(value: str) -> str:
    mapping = {
        "White": "W",
        "Blue": "U",
        "Black": "B",
        "Red": "R",
        "Green": "G",
        "Colorless": "C",
    }
    return mapping.get(value, value)


def _prompt_payload(*prompts: Any) -> dict[str, Any] | None:
    payloads = []
    for prompt in prompts:
        if not isinstance(prompt, dict):
            continue
        payloads.append(
            {
                "prompt_id": prompt.get("promptId"),
                "parameters": [
                    {
                        "name": item.get("parameterName"),
                        "type": item.get("type"),
                        "number_value": item.get("numberValue"),
                        "string_value": item.get("stringValue"),
                        "prompt_id": item.get("promptId"),
                        "reference": item.get("reference"),
                    }
                    for item in prompt.get("parameters") or []
                    if isinstance(item, dict)
                ],
            }
        )
    if not payloads:
        return None
    return {"prompts": payloads}


def _group_spec_payload(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "upper_bound": spec.get("upperBound"),
        "zone_type": spec.get("zoneType"),
        "sub_zone_type": spec.get("subZoneType"),
    }


def _ability_reference_payload(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "grp_id": value.get("grpId"),
        "label": f"ability grp {value.get('grpId')}" if value.get("grpId") is not None else None,
    }


def _casting_option_label(option_type: Any, modal_options: list[dict[str, Any]]) -> str:
    if isinstance(option_type, str):
        label = option_type.removeprefix("CastingTimeOptionType_").replace("_", " ").lower()
    else:
        label = "casting option"
    if modal_options:
        option_labels = [
            str(option.get("label"))
            for option in modal_options
            if option.get("label")
        ]
        if option_labels:
            return f"{label} ({_join_phrases(option_labels)})"
    return label


def _combat_pairs(
    value: Any,
    primary_keys: set[str],
    secondary_keys: set[str],
) -> list[tuple[int, int | None]]:
    pairs: list[tuple[int, int | None]] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            primary_ids = _direct_ids_for_keys(node, primary_keys)
            if primary_ids:
                pairs.extend(_paired_ids(primary_ids, _direct_ids_for_keys(node, secondary_keys)))
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(value)
    return _dedupe_pairs(pairs)


def _combat_option_items(
    request: Any,
    preferred_key: str,
    fallback_key: str,
) -> list[Any]:
    if not isinstance(request, dict):
        return []
    preferred = request.get(preferred_key)
    if isinstance(preferred, list):
        return preferred
    fallback = request.get(fallback_key)
    if isinstance(fallback, list):
        return fallback
    return []


def _has_selected_damage_recipient(value: Any) -> bool:
    if isinstance(value, dict):
        if "selectedDamageRecipient" in value:
            return True
        return any(_has_selected_damage_recipient(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_selected_damage_recipient(child) for child in value)
    return False


def _candidate_attacker_ids(candidate: dict[str, Any]) -> list[int]:
    direct = _direct_ids_for_keys(candidate, ATTACKER_ID_KEYS)
    if direct:
        return direct
    for key in ("legalAttackers", "attackers", "attackerCandidates"):
        value = candidate.get(key)
        if isinstance(value, list):
            ids: list[int] = []
            for item in value:
                if isinstance(item, dict):
                    ids.extend(_direct_ids_for_keys(item, ATTACKER_ID_KEYS))
                else:
                    ids.extend(_int_values(item))
            if ids:
                return _dedupe_ids(ids)
    return []


def _collect_ids_by_key(value: Any, keys: set[str]) -> list[int]:
    ids: list[int] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                if _normalized_key(key) in keys:
                    ids.extend(_int_values(child))
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(value)
    return _dedupe_ids(ids)


def _direct_ids_for_keys(value: dict[str, Any], keys: set[str]) -> list[int]:
    ids: list[int] = []
    for key, child in value.items():
        if _normalized_key(key) not in keys:
            continue
        ids.extend(_int_values(child))
    return _dedupe_ids(ids)


def _paired_ids(primary_ids: list[int], secondary_ids: list[int]) -> list[tuple[int, int | None]]:
    if not secondary_ids:
        return [(primary_id, None) for primary_id in primary_ids]
    if len(primary_ids) == len(secondary_ids):
        return list(zip(primary_ids, secondary_ids))
    if len(secondary_ids) == 1:
        return [(primary_id, secondary_ids[0]) for primary_id in primary_ids]
    if len(primary_ids) == 1:
        return [(primary_ids[0], secondary_id) for secondary_id in secondary_ids]
    return [(primary_id, secondary_ids[0]) for primary_id in primary_ids]


def _int_values(value: Any) -> list[int]:
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, list):
        ids: list[int] = []
        for item in value:
            ids.extend(_int_values(item))
        return ids
    if isinstance(value, dict):
        ids = []
        for child in value.values():
            ids.extend(_int_values(child))
        return ids
    return []


def _damage_amounts(value: Any, target_count: int) -> list[int]:
    amounts = _int_values(value)
    if target_count > 1 and len(amounts) == 1:
        return amounts * target_count
    return amounts


def arena_damage_type(details: dict[str, Any]) -> str:
    """Read the GRE DamageDealt type, independent of the current turn step."""
    values = set(_int_values(details.get("type")))
    return "combat" if values == {1} else "noncombat" if values == {2} else "unknown"


def _has_empty_list_key(value: Any, keys: set[str]) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            if _normalized_key(key) in keys and child == []:
                return True
            if _has_empty_list_key(child, keys):
                return True
    elif isinstance(value, list):
        return any(_has_empty_list_key(child, keys) for child in value)
    return False


def _find_key(value: Any, key_name: str) -> Any:
    if isinstance(value, dict):
        for key, child in value.items():
            if key == key_name:
                return child
            found = _find_key(child, key_name)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_key(child, key_name)
            if found is not None:
                return found
    return None


def _dedupe_pairs(pairs: list[tuple[int, int | None]]) -> list[tuple[int, int | None]]:
    deduped: list[tuple[int, int | None]] = []
    seen: set[tuple[int, int | None]] = set()
    for pair in pairs:
        if pair in seen:
            continue
        seen.add(pair)
        deduped.append(pair)
    return deduped


def _dedupe_ids(ids: list[int]) -> list[int]:
    deduped: list[int] = []
    seen: set[int] = set()
    for instance_id in ids:
        if instance_id in seen:
            continue
        seen.add(instance_id)
        deduped.append(instance_id)
    return deduped


def _dedupe_strings(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        deduped.append(value)
    return deduped


def _normalized_key(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("_", "").replace("-", "").lower()


def _join_phrases(values: list[str]) -> str:
    if not values:
        return ""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]} and {values[1]}"
    return ", ".join(values[:-1]) + f", and {values[-1]}"


def _join_ordered_phrases(values: list[str]) -> str:
    if not values:
        return ""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]} then {values[1]}"
    return ", ".join(values[:-1]) + f", then {values[-1]}"


def _zone_transfer_category(value: str | None) -> str:
    if value is None:
        return "Move"
    if value.strip().lower() in {"", "nil", "none"}:
        return "Move"
    return value


def _merge_hidden_card_repeat(
    previous: ReducedTimelineEvent,
    event: ReducedTimelineEvent,
) -> bool:
    if previous.entry_index != event.entry_index:
        return False
    if previous.kind != event.kind:
        return False
    if previous.actor_seat != event.actor_seat:
        return False
    if previous.turn != event.turn:
        return False
    merged = _merged_hidden_card_summary(previous.summary, event.summary)
    if merged is None:
        return False
    previous.summary = merged
    return True


def _merged_hidden_card_summary(previous: str, current: str) -> str | None:
    patterns = [
        (
            r"^(?P<actor>.+?) put (?:(?P<count>\d+) )?(?P<label>unknown cards?|a card) into (?P<zone>.+)\.$",
            "{actor} put {count} {label} into {zone}.",
        ),
        (
            r"^(?P<actor>.+?) drew (?:(?P<count>\d+) )?(?P<label>unknown cards?|a card)\.$",
            "{actor} drew {count} {label}.",
        ),
    ]
    for pattern, template in patterns:
        previous_match = re.match(pattern, previous)
        current_match = re.match(pattern, current)
        if previous_match is None or current_match is None:
            continue
        if (
            previous_match.group("actor") != current_match.group("actor")
            or _plural_card_label(previous_match.group("label"))
            != _plural_card_label(current_match.group("label"))
            or previous_match.groupdict().get("zone") != current_match.groupdict().get("zone")
        ):
            continue
        count = int(previous_match.group("count") or 1) + int(
            current_match.group("count") or 1
        )
        label = _plural_card_label(previous_match.group("label"))
        return template.format(
            actor=previous_match.group("actor"),
            count=count,
            label=label,
            zone=previous_match.groupdict().get("zone"),
        )
    return None


def _plural_card_label(label: str) -> str:
    if label == "a card":
        return "cards"
    if label == "unknown card":
        return "unknown cards"
    return label


def _counter_phrase(amount: int, counter_type: int | None) -> str:
    label = COUNTER_TYPE_NAMES.get(counter_type)
    noun = f"{label} counter" if label else "counter"
    suffix = "" if amount == 1 else "s"
    return f"{amount} {noun}{suffix}"


def _annotation_types(annotation: dict[str, Any]) -> set[str]:
    value = annotation.get("type")
    if isinstance(value, str):
        return {value}
    if isinstance(value, list):
        return {item for item in value if isinstance(item, str)}
    return set()


def _details_map(annotation: dict[str, Any]) -> dict[str, Any]:
    details: dict[str, Any] = {}
    for detail in annotation.get("details", []):
        if not isinstance(detail, dict):
            continue
        key = detail.get("key")
        if not isinstance(key, str):
            continue
        if "valueInt32" in detail:
            details[key] = detail.get("valueInt32")
        elif "valueString" in detail:
            details[key] = detail.get("valueString")
        elif "valueBool" in detail:
            details[key] = detail.get("valueBool")
    return details


def _first_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, int) and not isinstance(item, bool)), None)
    return None


def _first_string(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, str)), None)
    return None


def _zone_label(zone: ZoneInfo | None) -> str | None:
    if zone is None:
        return None
    if zone.type is None:
        return f"zone {zone.zone_id}"
    return ZONE_NAMES.get(zone.type, zone.type)


def _group_destination_label(group: dict[str, Any]) -> str | None:
    zone_type = group.get("zoneType")
    sub_zone_type = group.get("subZoneType")
    zone = ZONE_NAMES.get(zone_type, zone_type) if isinstance(zone_type, str) else None
    sub_zone = _sub_zone_label(sub_zone_type)
    if zone and sub_zone:
        return f"{sub_zone} of {zone}"
    return zone or sub_zone


def _sub_zone_label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if value == "SubZoneType_Top":
        return "top"
    if value == "SubZoneType_Bottom":
        return "bottom"
    return value


def _card_id_label(card_id: Any) -> str:
    if isinstance(card_id, int):
        return f"card grp {card_id}"
    return "unknown card"
