from __future__ import annotations

import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mtga_replay_coach.card_catalog import CardCatalog


LOG_START_RE = re.compile(
    r"^\[(?P<source>UnityCrossThreadLogger|Client GRE)\](?P<time>\d[\d:/ .-]*(?:AM|PM)?)?"
)
JSON_START_RE = re.compile(r"[\[{]")

MEANINGFUL_CLIENT_MESSAGE_TYPES = {
    "ClientMessageType_CancelActionReq",
    "ClientMessageType_CastingTimeOptionsResp",
    "ClientMessageType_ChooseStartingPlayerResp",
    "ClientMessageType_ConcedeReq",
    "ClientMessageType_DeclareAttackersResp",
    "ClientMessageType_DeclareBlockersResp",
    "ClientMessageType_GroupResp",
    "ClientMessageType_MulliganResp",
    "ClientMessageType_OptionalActionResp",
    "ClientMessageType_PerformActionResp",
    "ClientMessageType_PerformAutoTapActionsResp",
    "ClientMessageType_SearchResp",
    "ClientMessageType_SelectNResp",
    "ClientMessageType_SelectTargetsResp",
    "ClientMessageType_SubmitAttackersReq",
    "ClientMessageType_SubmitBlockersReq",
    "ClientMessageType_SubmitDeckResp",
    "ClientMessageType_SubmitTargetsReq",
}


@dataclass(frozen=True)
class LogEntry:
    index: int
    source: str | None
    raw_time: str | None
    body: str
    payload: Any | None


@dataclass
class TimelineEvent:
    entry_index: int
    kind: str
    timestamp: str | None = None
    turn: int | None = None
    phase: str | None = None
    step: str | None = None
    actor_seat: int | None = None
    summary: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ReducedTimelineEvent:
    entry_index: int
    kind: str
    timestamp: str | None = None
    turn: int | None = None
    phase: str | None = None
    step: str | None = None
    actor_seat: int | None = None
    summary: str = ""
    card_id: int | None = None
    card_name: str | None = None
    card_type_line: str | None = None
    oracle_text: str | None = None
    scryfall_id: str | None = None
    instance_id: int | None = None
    from_zone: str | None = None
    to_zone: str | None = None
    confidence: str = "medium"
    details: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class CardSnapshot:
    instance_id: int
    card_id: int | None = None
    card_name: str | None = None
    card_type_line: str | None = None
    mana_cost: str | None = None
    mana_value: float | None = None
    oracle_text: str | None = None
    scryfall_id: str | None = None
    colors: tuple[str, ...] = ()
    owner_seat_id: int | None = None
    controller_seat_id: int | None = None
    zone: str | None = None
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


@dataclass(frozen=True)
class DamageAssignment:
    target_id: int
    amount: int


@dataclass
class GameSnapshot:
    entry_index: int
    timestamp: str | None = None
    turn: int | None = None
    phase: str | None = None
    step: str | None = None
    active_player: int | None = None
    life_totals: dict[int, int] = field(default_factory=dict)
    hand_counts: dict[int, int] = field(default_factory=dict)
    known_hands: dict[int, list[CardSnapshot]] = field(default_factory=dict)
    battlefield: dict[int, list[CardSnapshot]] = field(default_factory=dict)
    graveyards: dict[int, list[CardSnapshot]] = field(default_factory=dict)
    exile: list[CardSnapshot] = field(default_factory=list)
    stack: list[CardSnapshot] = field(default_factory=list)


@dataclass
class DeckEntry:
    card_id: int
    count: int
    card_name: str | None = None
    card_type_line: str | None = None
    mana_cost: str | None = None
    mana_value: float | None = None
    oracle_text: str | None = None
    colors: tuple[str, ...] = ()
    scryfall_id: str | None = None


@dataclass
class GameSummary:
    match_id: str
    event_id: str | None = None
    queue: str | None = None
    player_seat_id: int | None = None
    opponent_seat_id: int | None = None
    player_name: str | None = None
    opponent_name: str | None = None
    result: str = "unknown"
    win_type: str | None = None
    end_reason: str | None = None
    max_turn: int = 0
    raw_event_count: int = 0
    timeline: list[TimelineEvent] = field(default_factory=list)
    reduced_timeline: list[ReducedTimelineEvent] = field(default_factory=list)
    snapshots: list[GameSnapshot] = field(default_factory=list)
    deck: list[DeckEntry] = field(default_factory=list)
    # Additive backend fidelity (not UI-facing contracts).
    opening_facts: dict[str, Any] = field(default_factory=dict)
    evidence_gaps: list[str] = field(default_factory=list)

    @property
    def ranked_bo1_standard_candidate(self) -> bool:
        haystack = " ".join(
            part.lower()
            for part in (self.event_id, self.queue)
            if part is not None
        )
        if "standard" not in haystack:
            return False
        if "rank" not in haystack and "ladder" not in haystack:
            return False
        compact = re.sub(r"[^a-z0-9]+", "", haystack)
        if (
            "traditional" in compact
            or "bestof3" in compact
            or "bestofthree" in compact
            or "bo3" in compact
            or "sideboard" in compact
        ):
            return False
        return True


@dataclass
class ParsedLog:
    path: Path
    entries: list[LogEntry]
    json_entry_count: int
    detailed_logs: str
    games: list[GameSummary]


class ArenaLogParser:
    def __init__(self, card_catalog: CardCatalog | None = None) -> None:
        self.card_catalog = card_catalog

    def parse_file(self, path: str | Path) -> ParsedLog:
        path = Path(path)
        text = path.read_text(encoding="utf-8", errors="replace")
        return self.parse_text(text, path=path)

    def parse_text(
        self, text: str, path: str | Path = "<memory>", *, match_ids: set[str] | None = None,
    ) -> ParsedLog:
        entries = split_log_entries(text)
        detailed_logs = detect_detailed_logs(text)
        games = GameGrouper(card_catalog=self.card_catalog).group(entries, match_ids=match_ids)
        return ParsedLog(
            path=Path(path),
            entries=entries,
            json_entry_count=sum(1 for entry in entries if entry.payload is not None),
            detailed_logs=detailed_logs,
            games=games,
        )


def newest_games_first(games: list[GameSummary]) -> list[GameSummary]:
    indexed_games = list(enumerate(games))
    return [
        game
        for _index, game in sorted(
            indexed_games,
            key=lambda item: _game_recency_key(item[1], item[0]),
            reverse=True,
        )
    ]


def game_timestamp_bounds(game: GameSummary) -> tuple[str | None, str | None]:
    timestamps = [
        timestamp
        for timestamp in _game_timestamps(game)
        if timestamp is not None
    ]
    if not timestamps:
        return None, None
    parsed_timestamps = [
        (_timestamp_sort_key(timestamp), timestamp)
        for timestamp in timestamps
        if _timestamp_sort_key(timestamp)[0] == 1
    ]
    if parsed_timestamps:
        return (
            min(parsed_timestamps, key=lambda item: item[0])[1],
            max(parsed_timestamps, key=lambda item: item[0])[1],
        )
    return min(timestamps), max(timestamps)


def _game_recency_key(game: GameSummary, original_index: int) -> tuple[int, str, int, int, int]:
    _first_timestamp, last_timestamp = game_timestamp_bounds(game)
    timestamp_key = _timestamp_sort_key(last_timestamp)
    return (
        timestamp_key[0],
        timestamp_key[1],
        _max_game_entry_index(game),
        game.max_turn,
        -original_index,
    )


def _game_timestamps(game: GameSummary) -> list[str | None]:
    return (
        [event.timestamp for event in game.timeline]
        + [event.timestamp for event in game.reduced_timeline]
        + [snapshot.timestamp for snapshot in game.snapshots]
    )


def _max_game_entry_index(game: GameSummary) -> int:
    entry_indices = (
        [event.entry_index for event in game.timeline]
        + [event.entry_index for event in game.reduced_timeline]
        + [snapshot.entry_index for snapshot in game.snapshots]
    )
    return max(entry_indices, default=-1)


def _timestamp_sort_key(value: str | None) -> tuple[int, str]:
    if not value:
        return 0, ""
    text = value.strip()
    parsed = parse_arena_timestamp(text)
    return (1, parsed.isoformat(timespec="microseconds")) if parsed else (0, text)


def parse_arena_timestamp(text: str) -> datetime | None:
    for timestamp_format in (
        "%m/%d/%Y %I:%M:%S.%f %p",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(text, timestamp_format)
        except ValueError:
            continue
    return None


class GameGrouper:
    def __init__(self, card_catalog: CardCatalog | None = None) -> None:
        self.card_catalog = card_catalog
        self._games: dict[str, GameSummary] = {}
        self._current_match_id: str | None = None
        self._current_event_name: str | None = None
        self._current_constructed_format: str | None = None
        self._unknown_counter = 0
        self._pending_local_seat_id: int | None = None
        self._pending_deck_cards: list[int] | None = None
        self._pending_connection_events = 0

    def group(self, entries: list[LogEntry], *, match_ids: set[str] | None = None) -> list[GameSummary]:
        for entry in entries:
            payload = entry.payload
            if payload is None:
                continue
            self._handle_payload(entry, payload)

        from mtga_replay_coach.reducer import ReducedTimelineBuilder
        from mtga_replay_coach.snapshots import BoardStateBuilder

        from mtga_replay_coach.fidelity import enrich_game

        games = [game for match_id, game in self._games.items() if match_ids is None or match_id in match_ids]
        for game in games:
            game.reduced_timeline = ReducedTimelineBuilder(
                game,
                card_catalog=self.card_catalog,
            ).build()
            game.snapshots = BoardStateBuilder(
                game,
                card_catalog=self.card_catalog,
            ).build()
            enrich_game(game)

        return games

    def _handle_payload(self, entry: LogEntry, payload: Any) -> None:
        if not isinstance(payload, dict):
            return

        self._update_context(payload)

        if "matchGameRoomStateChangedEvent" in payload:
            self._handle_match_state_changed(entry, payload)
            return

        if "greToClientEvent" in payload:
            for message in payload.get("greToClientEvent", {}).get("greToClientMessages", []):
                if isinstance(message, dict):
                    self._handle_gre_message(entry, message)
            return

        if payload.get("clientToMatchServiceMessageType") in {
            "ClientToMatchServiceMessageType_ClientToGREMessage",
            "ClientToMatchServiceMessageType_ClientToGREUIMessage",
        }:
            client_payload = extract_payload(payload.get("payload"))
            if isinstance(client_payload, dict):
                self._handle_client_message(entry, client_payload)

    def _handle_match_state_changed(self, entry: LogEntry, payload: dict[str, Any]) -> None:
        event = payload.get("matchGameRoomStateChangedEvent", {})
        room = event.get("gameRoomInfo", {})
        config = room.get("gameRoomConfig", {})
        final_result = room.get("finalMatchResult") or {}
        match_id = config.get("matchId") or final_result.get("matchId")
        if not match_id:
            match_id = self._current_match_id or self._next_unknown_match_id()
        self._current_match_id = match_id

        game = self._game(match_id)
        self._apply_pending_connection(game)
        game.raw_event_count += 1
        reserved_event_ids = [
            player.get("eventId")
            for player in config.get("reservedPlayers", [])
            if isinstance(player, dict) and player.get("eventId")
        ]
        event_id = config.get("eventId") or (reserved_event_ids[0] if reserved_event_ids else None)
        game.event_id = event_id or game.event_id or self._current_event_name
        game.queue = (
            config.get("queueName")
            or game.queue
            or self._inferred_queue_label(game.event_id)
        )

        self._apply_reserved_players(game, config.get("reservedPlayers", []))

        result_list = final_result.get("resultList", [])
        if result_list:
            self._apply_results(game, result_list)
            game.timeline.append(
                TimelineEvent(
                    entry_index=entry.index,
                    kind="result",
                    timestamp=entry.raw_time,
                    summary=f"Game result: {game.result}",
                    raw=final_result,
                )
            )

    def _handle_gre_message(self, entry: LogEntry, message: dict[str, Any]) -> None:
        message_type = message.get("type")
        if message_type == "GREMessageType_ConnectResp":
            self._handle_connect_response(message)
            return

        if message_type not in {
            "GREMessageType_ActionsAvailableReq",
            "GREMessageType_AssignDamageReq",
            "GREMessageType_CastingTimeOptionsReq",
            "GREMessageType_ChooseStartingPlayerReq",
            "GREMessageType_DeclareAttackersReq",
            "GREMessageType_DeclareBlockersReq",
            "GREMessageType_GroupReq",
            "GREMessageType_MulliganReq",
            "GREMessageType_OptionalActionMessage",
            "GREMessageType_PayCostsReq",
            "GREMessageType_PromptReq",
            "GREMessageType_QueuedGameStateMessage",
            "GREMessageType_GameStateMessage",
            "GREMessageType_SearchReq",
            "GREMessageType_SelectNReq",
            "GREMessageType_SelectTargetsReq",
            "GREMessageType_UIMessage",
        }:
            return

        match_id = self._match_id_from_gre_message(message)
        game = self._game(match_id)
        game.raw_event_count += 1

        if message_type in {
            "GREMessageType_QueuedGameStateMessage",
            "GREMessageType_GameStateMessage",
        }:
            local_seat_id = _first_int(message.get("systemSeatIds", []))
            if local_seat_id is not None:
                self._set_player_seat(game, local_seat_id)
            self._add_game_state_event(entry, game, message)
        elif message_type == "GREMessageType_ActionsAvailableReq":
            self._add_available_actions_event(entry, game, message)
        elif message_type in {
            "GREMessageType_DeclareAttackersReq",
            "GREMessageType_DeclareBlockersReq",
        }:
            self._add_combat_options_event(entry, game, message)
        elif message_type in {
            "GREMessageType_AssignDamageReq",
            "GREMessageType_CastingTimeOptionsReq",
            "GREMessageType_ChooseStartingPlayerReq",
            "GREMessageType_GroupReq",
            "GREMessageType_MulliganReq",
            "GREMessageType_OptionalActionMessage",
            "GREMessageType_PayCostsReq",
            "GREMessageType_PromptReq",
            "GREMessageType_SearchReq",
            "GREMessageType_SelectNReq",
            "GREMessageType_SelectTargetsReq",
        }:
            self._add_prompt_options_event(entry, game, message)
        elif message_type == "GREMessageType_UIMessage":
            self._add_ui_event(entry, game, message)

    def _handle_connect_response(self, message: dict[str, Any]) -> None:
        local_seat_id = _first_int(message.get("systemSeatIds", []))
        if local_seat_id is not None:
            self._pending_local_seat_id = local_seat_id

        deck_cards = (
            message.get("connectResp", {})
            .get("deckMessage", {})
            .get("deckCards", [])
        )
        card_ids = [card_id for card_id in deck_cards if isinstance(card_id, int)]
        if card_ids:
            self._pending_deck_cards = card_ids
        self._pending_connection_events += 1

    def _apply_pending_connection(self, game: GameSummary) -> None:
        if self._pending_connection_events:
            game.raw_event_count += self._pending_connection_events
        if self._pending_local_seat_id is not None:
            self._set_player_seat(game, self._pending_local_seat_id)
        if self._pending_deck_cards and not game.deck:
            game.deck = self._deck_entries(self._pending_deck_cards)

        self._pending_local_seat_id = None
        self._pending_deck_cards = None
        self._pending_connection_events = 0

    def _apply_reserved_players(
        self,
        game: GameSummary,
        reserved_players: Any,
    ) -> None:
        if not isinstance(reserved_players, list):
            return
        seats: list[tuple[int, str | None]] = []
        for player in reserved_players:
            if not isinstance(player, dict):
                continue
            seat_id = player.get("systemSeatId")
            if not isinstance(seat_id, int):
                continue
            name = str(player.get("playerName", "")).split("#", 1)[0] or None
            seats.append((seat_id, name))

        if game.player_seat_id is None and seats:
            self._set_player_seat(game, seats[0][0])

        for seat_id, name in seats:
            if seat_id == game.player_seat_id:
                game.player_name = name
            elif seat_id != game.player_seat_id:
                game.opponent_seat_id = seat_id
                game.opponent_name = name

        if game.opponent_seat_id is None and game.player_seat_id in {1, 2}:
            game.opponent_seat_id = 2 if game.player_seat_id == 1 else 1

    def _set_player_seat(self, game: GameSummary, seat_id: int) -> None:
        previous = game.player_seat_id
        if previous == seat_id:
            return
        game.player_seat_id = seat_id
        if seat_id in {1, 2}:
            game.opponent_seat_id = 2 if seat_id == 1 else 1
        if previous is not None and previous != seat_id:
            game.player_name, game.opponent_name = game.opponent_name, game.player_name

    def _deck_entries(self, card_ids: list[int]) -> list[DeckEntry]:
        entries: list[DeckEntry] = []
        for card_id, count in sorted(Counter(card_ids).items()):
            record = self.card_catalog.lookup(card_id) if self.card_catalog else None
            entries.append(
                DeckEntry(
                    card_id=card_id,
                    count=count,
                    card_name=record.name if record else None,
                    card_type_line=record.type_line if record else None,
                    mana_cost=record.mana_cost if record else None,
                    mana_value=record.mana_value if record else None,
                    oracle_text=record.oracle_text if record else None,
                    colors=record.colors if record else (),
                    scryfall_id=record.scryfall_id if record else None,
                )
            )
        return entries

    def _handle_client_message(self, entry: LogEntry, payload: dict[str, Any]) -> None:
        match_id = self._current_match_id or self._next_unknown_match_id()
        game = self._game(match_id)
        game.raw_event_count += 1

        message_type = payload.get("type", "ClientMessage")
        if message_type not in MEANINGFUL_CLIENT_MESSAGE_TYPES:
            return

        if message_type == "ClientMessageType_SelectNResp":
            summary = "Player submitted a selection/choice response."
        elif message_type == "ClientMessageType_PerformActionResp":
            summary = "Player performed an available action."
        elif message_type == "ClientMessageType_SelectTargetsResp":
            summary = "Player selected targets."
        elif message_type in {
            "ClientMessageType_DeclareAttackersResp",
            "ClientMessageType_SubmitAttackersReq",
        }:
            summary = "Player declared attackers."
        elif message_type in {
            "ClientMessageType_DeclareBlockersResp",
            "ClientMessageType_SubmitBlockersReq",
        }:
            summary = "Player declared blockers."
        elif message_type == "ClientMessageType_MulliganResp":
            summary = "Player made a mulligan decision."
        elif message_type == "ClientMessageType_OptionalActionResp":
            summary = "Player answered an optional action prompt."
        elif message_type == "ClientMessageType_SearchResp":
            summary = "Player submitted a search response."
        elif message_type == "ClientMessageType_PerformAutoTapActionsResp":
            summary = "Player accepted an auto-tap mana payment."
        elif message_type == "ClientMessageType_ConcedeReq":
            summary = "Player conceded."
        elif message_type == "ClientMessageType_SubmitDeckResp":
            summary = "Player submitted deck information."
        else:
            summary = f"Client message: {message_type}"

        game.timeline.append(
            TimelineEvent(
                entry_index=entry.index,
                kind="client_action",
                timestamp=entry.raw_time,
                summary=summary,
                raw=payload,
            )
        )

    def _add_game_state_event(
        self,
        entry: LogEntry,
        game: GameSummary,
        message: dict[str, Any],
    ) -> None:
        state = message.get("gameStateMessage", {})
        game_info = state.get("gameInfo", {})
        super_format = game_info.get("superFormat")
        if game.queue is None and isinstance(super_format, str):
            game.queue = self._inferred_queue_label(game.event_id) or super_format

        turn_info = state.get("turnInfo", {})
        players = state.get("players", [])

        turn = turn_info.get("turnNumber")
        if not isinstance(turn, int):
            turn = max(
                (player.get("turnNumber", 0) for player in players if isinstance(player, dict)),
                default=0,
            )
        game.max_turn = max(game.max_turn, turn or 0)

        phase = turn_info.get("phase")
        step = turn_info.get("step")
        active_player = turn_info.get("activePlayer")
        life_summary = _life_summary(players)
        summary_parts = [f"Turn {turn or '?'}"]
        if phase or step:
            summary_parts.append(" ".join(part for part in (phase, step) if part))
        if isinstance(active_player, int):
            summary_parts.append(f"active seat {active_player}")
        if life_summary:
            summary_parts.append(life_summary)

        game.timeline.append(
            TimelineEvent(
                entry_index=entry.index,
                kind="game_state",
                timestamp=entry.raw_time,
                turn=turn,
                phase=phase,
                step=step,
                actor_seat=active_player if isinstance(active_player, int) else None,
                summary="; ".join(summary_parts),
                raw=message,
            )
        )

    def _add_ui_event(
        self,
        entry: LogEntry,
        game: GameSummary,
        message: dict[str, Any],
    ) -> None:
        ui_message = message.get("uiMessage", {})
        if "onChat" not in ui_message:
            return
        game.timeline.append(
            TimelineEvent(
                entry_index=entry.index,
                kind="ui",
                timestamp=entry.raw_time,
                summary="UI chat/event message.",
                raw=message,
            )
        )

    def _add_available_actions_event(
        self,
        entry: LogEntry,
        game: GameSummary,
        message: dict[str, Any],
    ) -> None:
        actions = message.get("actionsAvailableReq", {}).get("actions", [])
        if not isinstance(actions, list) or not actions:
            return
        seat_id = _first_int(message.get("systemSeatIds", []))
        game.timeline.append(
            TimelineEvent(
                entry_index=entry.index,
                kind="available_actions",
                timestamp=entry.raw_time,
                actor_seat=seat_id,
                summary=f"Actions available for seat {seat_id or 'unknown'}.",
                raw=message,
            )
        )

    def _add_combat_options_event(
        self,
        entry: LogEntry,
        game: GameSummary,
        message: dict[str, Any],
    ) -> None:
        message_type = message.get("type")
        seat_id = _first_int(message.get("systemSeatIds", []))
        if message_type == "GREMessageType_DeclareAttackersReq":
            request = message.get("declareAttackersReq", {})
            items = request.get("qualifiedAttackers") if isinstance(request, dict) else None
            kind = "attack_options"
            summary = f"Attack options available for seat {seat_id or 'unknown'}."
        else:
            request = message.get("declareBlockersReq", {})
            items = request.get("qualifiedBlockers") if isinstance(request, dict) else None
            kind = "block_options"
            summary = f"Block options available for seat {seat_id or 'unknown'}."
        if not isinstance(items, list):
            items = request.get("attackers" if kind == "attack_options" else "blockers") if isinstance(request, dict) else None
        if not isinstance(items, list):
            return
        game.timeline.append(
            TimelineEvent(
                entry_index=entry.index,
                kind=kind,
                timestamp=entry.raw_time,
                actor_seat=seat_id,
                summary=summary,
                raw=message,
            )
        )

    def _add_prompt_options_event(
        self,
        entry: LogEntry,
        game: GameSummary,
        message: dict[str, Any],
    ) -> None:
        message_type = message.get("type")
        seat_id = _first_int(message.get("systemSeatIds", []))
        kind_by_message = {
            "GREMessageType_AssignDamageReq": "damage_assignment_options",
            "GREMessageType_CastingTimeOptionsReq": "casting_options",
            "GREMessageType_ChooseStartingPlayerReq": "starting_player_options",
            "GREMessageType_GroupReq": "group_options",
            "GREMessageType_MulliganReq": "mulligan_options",
            "GREMessageType_OptionalActionMessage": "optional_action_options",
            "GREMessageType_PayCostsReq": "payment_options",
            "GREMessageType_PromptReq": "gre_prompt",
            "GREMessageType_SearchReq": "search_options",
            "GREMessageType_SelectNReq": "selection_options",
            "GREMessageType_SelectTargetsReq": "target_options",
        }
        kind = kind_by_message.get(message_type)
        if kind is None:
            return
        game.timeline.append(
            TimelineEvent(
                entry_index=entry.index,
                kind=kind,
                timestamp=entry.raw_time,
                actor_seat=seat_id,
                summary=f"{kind.replace('_', ' ').title()} for seat {seat_id or 'unknown'}.",
                raw=message,
            )
        )

    def _apply_results(self, game: GameSummary, result_list: list[dict[str, Any]]) -> None:
        game_results = [
            result for result in result_list if result.get("scope") == "MatchScope_Game"
        ]
        match_results = [
            result for result in result_list if result.get("scope") == "MatchScope_Match"
        ]
        result = game_results[-1] if game_results else (match_results[-1] if match_results else None)
        if result is None:
            return
        winning_team_id = result.get("winningTeamId")
        if game.player_seat_id is not None and winning_team_id is not None:
            game.result = "won" if game.player_seat_id == winning_team_id else "lost"
        game.win_type = result.get("result")
        game.end_reason = result.get("reason")

    def _match_id_from_gre_message(self, message: dict[str, Any]) -> str:
        state = message.get("gameStateMessage", {})
        game_info = state.get("gameInfo", {})
        match_id = game_info.get("matchID") or self._current_match_id
        if not match_id:
            match_id = self._next_unknown_match_id()
        self._current_match_id = match_id
        return match_id

    def _game(self, match_id: str) -> GameSummary:
        if match_id not in self._games:
            self._games[match_id] = GameSummary(match_id=match_id)
        return self._games[match_id]

    def _next_unknown_match_id(self) -> str:
        self._unknown_counter += 1
        return f"unknown-{self._unknown_counter}"

    def _update_context(self, payload: dict[str, Any]) -> None:
        event_name = (
            payload.get("EventName")
            or payload.get("InternalEventName")
            or _nested_get(payload, ["Course", "InternalEventName"])
        )
        if isinstance(event_name, str):
            self._current_event_name = event_name

        for candidate in (
            payload,
            payload.get("Summary"),
            payload.get("CourseDeckSummary"),
            _nested_get(payload, ["Course", "CourseDeckSummary"]),
        ):
            constructed_format = _format_from_attributes(candidate)
            if constructed_format:
                self._current_constructed_format = constructed_format

    def _inferred_queue_label(self, event_id: str | None) -> str | None:
        if event_id == "Ladder" and self._current_constructed_format:
            return f"Ladder {self._current_constructed_format}"
        if event_id:
            return event_id
        return None


def split_log_entries(text: str) -> list[LogEntry]:
    raw_entries: list[tuple[str | None, str | None, list[str]]] = []
    current_source: str | None = None
    current_time: str | None = None
    current_lines: list[str] = []

    for line in text.splitlines(keepends=True):
        match = LOG_START_RE.match(line)
        if match:
            if current_lines:
                raw_entries.append((current_source, current_time, current_lines))
            current_source = match.group("source")
            current_time = _clean_time(match.group("time"))
            current_lines = [line[match.end() :]]
        else:
            current_lines.append(line)

    if current_lines:
        raw_entries.append((current_source, current_time, current_lines))

    entries: list[LogEntry] = []
    for index, (source, raw_time, lines) in enumerate(raw_entries):
        body = "".join(lines).strip()
        entries.append(
            LogEntry(
                index=index,
                source=source,
                raw_time=raw_time,
                body=body,
                payload=extract_payload(parse_embedded_json(body)),
            )
        )

    return entries


def parse_embedded_json(text: str) -> Any | None:
    match = JSON_START_RE.search(text)
    if not match:
        return None
    decoder = json.JSONDecoder()
    try:
        payload, _ = decoder.raw_decode(text, match.start())
        return payload
    except json.JSONDecodeError:
        return None


def extract_payload(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        parsed = parse_embedded_json(stripped)
        return extract_payload(parsed) if parsed is not None else value

    if not isinstance(value, dict):
        return value

    if "clientToMatchServiceMessageType" in value:
        return value

    for key in ("payload", "Payload", "request"):
        if key in value:
            return extract_payload(value[key])

    return value


def detect_detailed_logs(text: str) -> str:
    if "DETAILED LOGS: ENABLED" in text:
        return "enabled"
    if "DETAILED LOGS: DISABLED" in text:
        return "disabled"
    return "unknown"


def default_log_paths() -> list[Path]:
    home = Path.home()
    log_root = home / "Library" / "Logs" if sys.platform == "darwin" else home / "AppData" / "LocalLow"
    arena_root = log_root / "Wizards Of The Coast" / "MTGA"
    return [arena_root / "Player.log", arena_root / "Player-prev.log"]


def _clean_time(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _life_summary(players: list[Any]) -> str:
    pieces: list[str] = []
    for player in players:
        if not isinstance(player, dict):
            continue
        seat = player.get("systemSeatNumber")
        life = player.get("lifeTotal")
        if isinstance(seat, int) and isinstance(life, int):
            pieces.append(f"seat {seat}: {life} life")
    return ", ".join(pieces)


def _first_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, list):
        for item in value:
            found = _first_int(item)
            if found is not None:
                return found
    return None


def _nested_get(value: dict[str, Any], path: list[str]) -> Any:
    current: Any = value
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _format_from_attributes(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    attributes = value.get("Attributes")
    if not isinstance(attributes, list):
        return None
    values = [
        attribute.get("value")
        for attribute in attributes
        if isinstance(attribute, dict) and isinstance(attribute.get("value"), str)
    ]
    if "Standard" in values:
        return "Standard"
    return None
