from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mtga_replay_coach.card_catalog import CardCatalog
from mtga_replay_coach.log_parser import (
    CardSnapshot,
    DamageAssignment,
    GameSnapshot,
    GameSummary,
    TimelineEvent,
)
from mtga_replay_coach.reducer import ZONE_NAMES, arena_damage_type


@dataclass
class ZoneState:
    zone_id: int
    type: str | None = None
    owner_seat_id: int | None = None
    visibility: str | None = None
    object_ids: list[int] | None = None


@dataclass
class ObjectState:
    instance_id: int
    card_id: int | None = None
    zone_id: int | None = None
    owner_seat_id: int | None = None
    controller_seat_id: int | None = None
    visibility: str | None = None
    is_tapped: bool | None = None
    power: str | None = None
    toughness: str | None = None
    damage_marked: int | None = None
    attack_target_id: int | None = None
    ordered_blocker_ids: tuple[int, ...] = ()
    ordered_attacker_ids: tuple[int, ...] = ()
    damage_assigned: bool = False
    damage_assignments: tuple[DamageAssignment, ...] = ()


class BoardStateBuilder:
    def __init__(
        self,
        game: GameSummary,
        card_catalog: CardCatalog | None = None,
    ) -> None:
        self.game = game
        self.card_catalog = card_catalog
        self.zones: dict[int, ZoneState] = {}
        self.objects: dict[int, ObjectState] = {}
        self.aliases: dict[int, int] = {}
        self.life_totals: dict[int, int] = {}
        self.current_turn: int | None = None
        self.current_phase: str | None = None
        self.current_step: str | None = None
        self.current_active_player: int | None = None
        self._snapshots: list[GameSnapshot] = []

    def build(self) -> list[GameSnapshot]:
        for event in self.game.timeline:
            if event.kind != "game_state":
                continue
            self._process_game_state(event)
        return self._snapshots

    def _process_game_state(self, event: TimelineEvent) -> None:
        state = event.raw.get("gameStateMessage", {})
        if not isinstance(state, dict):
            return

        self._update_turn_context(event, state)
        if not self._in_combat_context():
            self._clear_combat_metadata()
        self._update_life_totals(state.get("players", []))
        self._update_zones(state.get("zones", []))
        self._update_objects(state.get("gameObjects", []))
        self._apply_object_id_changes(state.get("annotations", []))
        self._apply_tapped_annotations(state.get("annotations", []))
        self._update_combat_damage_assignments(state.get("annotations", []))
        self._snapshots.append(self._snapshot(event))

    def _update_turn_context(self, event: TimelineEvent, state: dict[str, Any]) -> None:
        turn_info = state.get("turnInfo", {})
        if not isinstance(turn_info, dict):
            turn_info = {}

        previous_turn = self.current_turn
        turn = turn_info.get("turnNumber")
        if isinstance(turn, int) and turn > 0:
            if self.current_turn is None or turn >= self.current_turn:
                self.current_turn = turn
        elif isinstance(event.turn, int) and event.turn > 0:
            if self.current_turn is None or event.turn >= self.current_turn:
                self.current_turn = event.turn
        if (
            previous_turn is not None
            and self.current_turn is not None
            and self.current_turn > previous_turn
        ):
            self._clear_damage_marked()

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

    def _update_life_totals(self, players: Any) -> None:
        if not isinstance(players, list):
            return
        for player in players:
            if not isinstance(player, dict):
                continue
            seat = player.get("systemSeatNumber")
            life_total = player.get("lifeTotal")
            if isinstance(seat, int) and isinstance(life_total, int):
                self.life_totals[seat] = life_total

    def _update_zones(self, zones: Any) -> None:
        if not isinstance(zones, list):
            return
        for zone in zones:
            if not isinstance(zone, dict):
                continue
            zone_id = zone.get("zoneId")
            if not isinstance(zone_id, int):
                continue
            existing = self.zones.get(zone_id)
            object_ids = zone.get("objectInstanceIds")
            zone_state = ZoneState(
                zone_id=zone_id,
                type=_string_or_existing(zone.get("type"), existing.type if existing else None),
                owner_seat_id=_int_or_existing(
                    zone.get("ownerSeatId"),
                    existing.owner_seat_id if existing else None,
                ),
                visibility=_string_or_existing(
                    zone.get("visibility"),
                    existing.visibility if existing else None,
                ),
                object_ids=(
                    [
                        resolved_id
                        for instance_id in object_ids
                        if (resolved_id := self._resolve_instance_id(instance_id)) is not None
                    ]
                    if isinstance(object_ids, list)
                    else (existing.object_ids if existing else None)
                ),
            )
            self.zones[zone_id] = zone_state
            if zone_state.object_ids is not None:
                for object_id in zone_state.object_ids:
                    if object_id in self.objects:
                        self.objects[object_id].zone_id = zone_id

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
            inherit_combat = self._in_combat_context()
            attack_info = _dict_value(game_object.get("attackInfo"))
            block_info = _dict_value(game_object.get("blockInfo"))
            card_id = game_object.get("overlayGrpId") or game_object.get("grpId")
            self.objects[instance_id] = ObjectState(
                instance_id=instance_id,
                card_id=_int_or_existing(card_id, existing.card_id if existing else None),
                zone_id=_int_or_existing(
                    game_object.get("zoneId"),
                    existing.zone_id if existing else None,
                ),
                owner_seat_id=_int_or_existing(
                    game_object.get("ownerSeatId"),
                    existing.owner_seat_id if existing else None,
                ),
                controller_seat_id=_int_or_existing(
                    game_object.get("controllerSeatId"),
                    existing.controller_seat_id if existing else None,
                ),
                visibility=_string_or_existing(
                    game_object.get("visibility"),
                    existing.visibility if existing else None,
                ),
                is_tapped=_bool_or_existing(
                    game_object.get("isTapped"),
                    existing.is_tapped if existing else None,
                ),
                power=_stat_or_existing(
                    game_object.get("power"),
                    existing.power if existing else None,
                ),
                toughness=_stat_or_existing(
                    game_object.get("toughness"),
                    existing.toughness if existing else None,
                ),
                damage_marked=_damage_marked_or_existing(
                    game_object.get("damage"),
                    existing.damage_marked if existing else None,
                ),
                attack_target_id=_int_or_existing(
                    _combat_target_id(game_object) or _combat_target_id(attack_info),
                    existing.attack_target_id if existing and inherit_combat else None,
                ),
                ordered_blocker_ids=_combat_order_ids_or_existing(
                    game_object.get("orderedBlockers"),
                    existing.ordered_blocker_ids if existing and inherit_combat else (),
                    fallback=attack_info.get("orderedBlockers"),
                ),
                ordered_attacker_ids=_combat_order_ids_or_existing(
                    game_object.get("orderedAttackers"),
                    existing.ordered_attacker_ids if existing and inherit_combat else (),
                    fallback=(
                        block_info.get("orderedAttackers")
                        or block_info.get("attackerIds")
                        or game_object.get("attackerIds")
                    ),
                ),
                damage_assigned=_bool_or_existing(
                    _first_bool(
                        game_object.get("damageAssigned"),
                        attack_info.get("damageAssigned"),
                    ),
                    existing.damage_assigned if existing and inherit_combat else False,
                ),
                damage_assignments=(
                    existing.damage_assignments if existing and inherit_combat else ()
                ),
            )

    def _apply_object_id_changes(self, annotations: Any) -> None:
        if not isinstance(annotations, list):
            return
        for annotation in annotations:
            if not isinstance(annotation, dict):
                continue
            if "AnnotationType_ObjectIdChanged" not in _annotation_types(annotation):
                continue
            details = _details_map(annotation)
            original = _first_int(details.get("orig_id"))
            new = _first_int(details.get("new_id"))
            if original is None or new is None:
                continue
            self.aliases[original] = new
            old_object = self.objects.get(original)
            new_object = self.objects.get(new)
            if old_object is not None and new_object is None:
                inherit_combat = self._in_combat_context()
                self.objects[new] = ObjectState(
                    instance_id=new,
                    card_id=old_object.card_id,
                    zone_id=old_object.zone_id,
                    owner_seat_id=old_object.owner_seat_id,
                    controller_seat_id=old_object.controller_seat_id,
                    visibility=old_object.visibility,
                    is_tapped=old_object.is_tapped,
                    power=old_object.power,
                    toughness=old_object.toughness,
                    damage_marked=old_object.damage_marked,
                    attack_target_id=old_object.attack_target_id if inherit_combat else None,
                    ordered_blocker_ids=old_object.ordered_blocker_ids if inherit_combat else (),
                    ordered_attacker_ids=old_object.ordered_attacker_ids if inherit_combat else (),
                    damage_assigned=old_object.damage_assigned if inherit_combat else False,
                    damage_assignments=(
                        old_object.damage_assignments if inherit_combat else ()
                    ),
                )
            elif old_object is not None and new_object is not None:
                if new_object.card_id is None:
                    new_object.card_id = old_object.card_id
                if new_object.owner_seat_id is None:
                    new_object.owner_seat_id = old_object.owner_seat_id
                if new_object.damage_marked is None:
                    new_object.damage_marked = old_object.damage_marked
                if new_object.is_tapped is None:
                    new_object.is_tapped = old_object.is_tapped
                if self._in_combat_context():
                    if new_object.attack_target_id is None:
                        new_object.attack_target_id = old_object.attack_target_id
                    if not new_object.ordered_blocker_ids:
                        new_object.ordered_blocker_ids = old_object.ordered_blocker_ids
                    if not new_object.ordered_attacker_ids:
                        new_object.ordered_attacker_ids = old_object.ordered_attacker_ids
                    if not new_object.damage_assigned:
                        new_object.damage_assigned = old_object.damage_assigned
                    if not new_object.damage_assignments:
                        new_object.damage_assignments = old_object.damage_assignments

    def _apply_tapped_annotations(self, annotations: Any) -> None:
        if not isinstance(annotations, list):
            return
        for annotation in annotations:
            if not isinstance(annotation, dict):
                continue
            if "AnnotationType_TappedUntappedPermanent" not in _annotation_types(annotation):
                continue
            details = _details_map(annotation)
            tapped = _first_int(details.get("tapped"))
            if tapped is None:
                continue
            for affected_id in _int_values(annotation.get("affectedIds")):
                resolved_id = self._resolve_instance_id(affected_id)
                if resolved_id is None:
                    continue
                obj = self.objects.get(resolved_id)
                if obj is not None:
                    obj.is_tapped = tapped == 1

    def _update_combat_damage_assignments(self, annotations: Any) -> None:
        if not self._in_combat_context() or not isinstance(annotations, list):
            return
        assignments_by_source: dict[int, list[DamageAssignment]] = {}
        for annotation in annotations:
            if not isinstance(annotation, dict):
                continue
            if "AnnotationType_DamageDealt" not in _annotation_types(annotation):
                continue
            source_id = self._resolve_instance_id(annotation.get("affectorId"))
            if source_id is None or source_id not in self.objects:
                continue
            details = _details_map(annotation)
            if arena_damage_type(details) != "combat":
                continue
            targets = _int_values(annotation.get("affectedIds"))
            amounts = _damage_amounts(details.get("damage"), len(targets))
            for target_id, amount in zip(targets, amounts):
                if amount <= 0:
                    continue
                resolved_target = self._resolve_combat_target_id(target_id)
                assignments_by_source.setdefault(source_id, []).append(
                    DamageAssignment(target_id=resolved_target, amount=amount)
                )

        for source_id, assignments in assignments_by_source.items():
            obj = self.objects.get(source_id)
            if obj is None:
                continue
            obj.damage_assignments = tuple(assignments)
            obj.damage_assigned = True

    def _snapshot(self, event: TimelineEvent) -> GameSnapshot:
        snapshot = GameSnapshot(
            entry_index=event.entry_index,
            timestamp=event.timestamp,
            turn=self.current_turn,
            phase=self.current_phase,
            step=self.current_step,
            active_player=self.current_active_player,
            life_totals=dict(sorted(self.life_totals.items())),
        )

        for zone_id, zone in self.zones.items():
            zone_label = _zone_label(zone)
            object_ids = zone.object_ids
            if object_ids is None:
                object_ids = [
                    object_id
                    for object_id, obj in self.objects.items()
                    if obj.zone_id == zone_id
                ]
            cards = [
                card
                for object_id in object_ids
                if (card := self._card_snapshot(object_id, zone_label)) is not None
            ]
            if not cards and zone_label != "hand":
                continue

            if zone_label == "hand":
                if zone.owner_seat_id is not None:
                    snapshot.hand_counts[zone.owner_seat_id] = len(object_ids)
                    known_cards = [
                        card
                        for card in cards
                        if self._is_known_in_hand(card, zone)
                    ]
                    if known_cards:
                        snapshot.known_hands[zone.owner_seat_id] = known_cards
                continue

            if zone_label == "battlefield":
                self._extend_by_controller(snapshot.battlefield, cards)
            elif zone_label == "graveyard":
                self._extend_by_owner(snapshot.graveyards, cards)
            elif zone_label == "exile":
                snapshot.exile.extend(cards)
            elif zone_label == "stack":
                snapshot.stack.extend(cards)

        _sort_snapshot(snapshot)
        return snapshot

    def _card_snapshot(self, instance_id: int, zone_label: str | None) -> CardSnapshot | None:
        resolved_id = self._resolve_instance_id(instance_id)
        if resolved_id is None:
            return None
        obj = self.objects.get(resolved_id)
        if obj is None:
            return None
        record = self.card_catalog.lookup(obj.card_id) if self.card_catalog else None
        return CardSnapshot(
            instance_id=resolved_id,
            card_id=obj.card_id,
            card_name=record.name if record else None,
            card_type_line=record.type_line if record else None,
            mana_cost=record.mana_cost if record else None,
            mana_value=record.mana_value if record else None,
            oracle_text=record.oracle_text if record else None,
            scryfall_id=record.scryfall_id if record else None,
            colors=record.colors if record else (),
            owner_seat_id=obj.owner_seat_id,
            controller_seat_id=obj.controller_seat_id,
            zone=zone_label,
            visibility=obj.visibility,
            is_tapped=obj.is_tapped,
            power=obj.power,
            toughness=obj.toughness,
            damage_marked=obj.damage_marked if zone_label == "battlefield" else None,
            attack_target_id=obj.attack_target_id,
            ordered_blocker_ids=self._resolve_instance_ids(obj.ordered_blocker_ids),
            ordered_attacker_ids=self._resolve_instance_ids(obj.ordered_attacker_ids),
            damage_assigned=obj.damage_assigned,
            damage_assignments=self._resolve_damage_assignments(obj.damage_assignments),
        )

    def _is_known_in_hand(self, card: CardSnapshot, zone: ZoneState) -> bool:
        if zone.owner_seat_id == self.game.player_seat_id:
            return True
        return zone.visibility not in {"Visibility_Private", "Visibility_Hidden"} and (
            card.visibility not in {"Visibility_Private", "Visibility_Hidden"}
        )

    def _resolve_instance_id(self, instance_id: Any) -> int | None:
        if not isinstance(instance_id, int):
            return None
        seen = set()
        current = instance_id
        while current in self.aliases and current not in seen:
            seen.add(current)
            current = self.aliases[current]
        return current

    def _resolve_instance_ids(self, instance_ids: tuple[int, ...]) -> tuple[int, ...]:
        resolved: list[int] = []
        seen: set[int] = set()
        for instance_id in instance_ids:
            resolved_id = self._resolve_instance_id(instance_id)
            if resolved_id is None or resolved_id in seen:
                continue
            seen.add(resolved_id)
            resolved.append(resolved_id)
        return tuple(resolved)

    def _resolve_combat_target_id(self, target_id: int) -> int:
        if target_id in {1, 2}:
            return target_id
        return self._resolve_instance_id(target_id) or target_id

    def _resolve_damage_assignments(
        self,
        assignments: tuple[DamageAssignment, ...],
    ) -> tuple[DamageAssignment, ...]:
        resolved: list[DamageAssignment] = []
        for assignment in assignments:
            resolved.append(
                DamageAssignment(
                    target_id=self._resolve_combat_target_id(assignment.target_id),
                    amount=assignment.amount,
                )
            )
        return tuple(resolved)

    def _in_combat_context(self) -> bool:
        phase = (self.current_phase or "").lower()
        if phase:
            return "combat" in phase
        return "combat" in (self.current_step or "").lower()

    def _clear_combat_metadata(self) -> None:
        for obj in self.objects.values():
            obj.attack_target_id = None
            obj.ordered_blocker_ids = ()
            obj.ordered_attacker_ids = ()
            obj.damage_assigned = False
            obj.damage_assignments = ()

    def _clear_damage_marked(self) -> None:
        for obj in self.objects.values():
            obj.damage_marked = None

    @staticmethod
    def _extend_by_controller(
        target: dict[int, list[CardSnapshot]],
        cards: list[CardSnapshot],
    ) -> None:
        for card in cards:
            seat = card.controller_seat_id or card.owner_seat_id
            if seat is None:
                continue
            target.setdefault(seat, []).append(card)

    @staticmethod
    def _extend_by_owner(
        target: dict[int, list[CardSnapshot]],
        cards: list[CardSnapshot],
    ) -> None:
        for card in cards:
            if card.owner_seat_id is None:
                continue
            target.setdefault(card.owner_seat_id, []).append(card)


def _sort_snapshot(snapshot: GameSnapshot) -> None:
    for grouped_cards in (
        snapshot.known_hands,
        snapshot.battlefield,
        snapshot.graveyards,
    ):
        for seat in list(grouped_cards):
            grouped_cards[seat] = sorted(grouped_cards[seat], key=_card_sort_key)
    snapshot.exile.sort(key=_card_sort_key)
    snapshot.stack.sort(key=_card_sort_key)


def _card_sort_key(card: CardSnapshot) -> tuple[str, int]:
    return (card.card_name or "", card.instance_id)


def _zone_label(zone: ZoneState | None) -> str | None:
    if zone is None:
        return None
    if zone.type is None:
        return f"zone {zone.zone_id}"
    return ZONE_NAMES.get(zone.type, zone.type)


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
    if isinstance(value, int):
        return value
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, int)), None)
    return None


def _int_values(value: Any) -> list[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, int) and not isinstance(item, bool)]
    return []


def _damage_amounts(value: Any, target_count: int) -> list[int]:
    amounts = _int_values(value)
    if len(amounts) == target_count:
        return amounts
    if len(amounts) == 1 and target_count > 1:
        return amounts * target_count
    return amounts


def _int_or_existing(value: Any, existing: int | None) -> int | None:
    return value if isinstance(value, int) else existing


def _combat_target_id(value: dict[str, Any]) -> int | None:
    for key in (
        "targetId",
        "targetInstanceId",
        "damageRecipientId",
        "battleInstanceId",
        "battleId",
        "planeswalkerInstanceId",
        "planeswalkerId",
        "defenderId",
    ):
        target_id = value.get(key)
        if isinstance(target_id, int) and not isinstance(target_id, bool):
            return target_id
    return None


def _string_or_existing(value: Any, existing: str | None) -> str | None:
    return value if isinstance(value, str) else existing


def _stat_or_existing(value: Any, existing: str | None) -> str | None:
    if isinstance(value, bool):
        return existing
    if isinstance(value, (int, float, str)):
        return str(value)
    if isinstance(value, dict):
        for key in ("value", "modifiedValue", "baseValue"):
            stat = value.get(key)
            if isinstance(stat, bool):
                continue
            if isinstance(stat, (int, float, str)):
                return str(stat)
    return existing


def _damage_marked_or_existing(value: Any, existing: int | None) -> int | None:
    if isinstance(value, bool):
        return existing
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, dict):
        damage = value.get("value")
        if isinstance(damage, int) and not isinstance(damage, bool):
            return damage if damage > 0 else None
    return existing


def _bool_or_existing(value: Any, existing: bool) -> bool:
    return value if isinstance(value, bool) else existing


def _first_bool(*values: Any) -> bool | None:
    for value in values:
        if isinstance(value, bool):
            return value
    return None


def _dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _combat_order_ids_or_existing(
    value: Any,
    existing: tuple[int, ...],
    fallback: Any = None,
) -> tuple[int, ...]:
    ids = _combat_order_ids(value)
    if ids:
        return ids
    fallback_ids = _combat_order_ids(fallback)
    if fallback_ids:
        return fallback_ids
    return existing


def _combat_order_ids(value: Any) -> tuple[int, ...]:
    if isinstance(value, list):
        ids: list[int] = []
        for item in value:
            if isinstance(item, dict):
                instance_id = item.get("instanceId")
                if isinstance(instance_id, int):
                    ids.append(instance_id)
            elif isinstance(item, int) and not isinstance(item, bool):
                ids.append(item)
        return tuple(ids)
    return ()
