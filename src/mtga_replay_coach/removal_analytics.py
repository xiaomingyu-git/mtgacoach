from __future__ import annotations

import json
import re
import secrets
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from mtga_replay_coach.knowledge import meta_snapshot_status
from mtga_replay_coach.removal_classifier import (
    RemovalCard,
    RemovalClassification,
    RemovalClassifier,
    load_default_classifier,
)
from mtga_replay_coach.storage import ReviewStore, StoredGame


USAGE_EVENT_KINDS = {"zone_transfer:CastSpell", "performed_action"}
EFFECT_EVENT_KINDS = {
    "zone_transfer:Destroy",
    "zone_transfer:Exile",
    "zone_transfer:Return",
    "zone_transfer:Countered",
    "zone_transfer:Sacrifice",
}
REMOVAL_CACHE_VERSION = 2


@dataclass
class CardAggregate:
    card: RemovalCard
    classification: RemovalClassification
    local_uses: int = 0
    replay_uses: int = 0
    player_uses: int = 0
    opponent_uses: int = 0
    confirmed_effects: int = 0
    likely_uses: int = 0
    first_turn: int | None = None
    total_turn: int = 0
    turn_count: int = 0
    evidence_tiers: Counter = field(default_factory=Counter)
    source_counts: Counter = field(default_factory=Counter)
    meta_decks: set[str] = field(default_factory=set)
    meta_archetypes: Counter = field(default_factory=Counter)
    meta_copies: int = 0
    meta_weighted_exposure: float = 0.0
    meta_presence_weight: float = 0.0
    deck_appearances: Counter = field(default_factory=Counter)
    recent_events: list[dict[str, Any]] = field(default_factory=list)

    def add_event(self, event: dict[str, Any]) -> None:
        source = str(event.get("source") or "local")
        if source in {"local", "mixed"}:
            self.local_uses += 1
        if source in {"untapped_replay", "mixed"}:
            self.replay_uses += 1
        actor = event.get("actor")
        if actor == "player":
            self.player_uses += 1
        elif actor == "opponent":
            self.opponent_uses += 1
        if event.get("effect_confirmed"):
            self.confirmed_effects += 1
        else:
            self.likely_uses += 1
        turn = _int_or_none(event.get("turn"))
        if turn is not None:
            self.first_turn = turn if self.first_turn is None else min(self.first_turn, turn)
            self.total_turn += turn
            self.turn_count += 1
        self.evidence_tiers[str(event.get("evidence_tier") or "confirmed_cast")] += 1
        self.source_counts[source] += 1
        if len(self.recent_events) < 6:
            self.recent_events.append(_event_preview(event))

    def add_meta(self, deck_name: str, archetype: str, copies: int, weighted: float, presence_weight: float) -> None:
        if deck_name:
            self.meta_decks.add(deck_name)
        if archetype:
            self.meta_archetypes[archetype] += 1
        self.meta_copies += copies
        self.meta_weighted_exposure += weighted
        self.meta_presence_weight += presence_weight

    def add_deck_appearance(self, source: str, deck_name: str, copies: int) -> None:
        label = f"{source}: {deck_name or 'unknown deck'}"
        self.deck_appearances[label] += copies

    def to_row(self, run_id: str, updated_at: str) -> dict[str, Any]:
        avg_turn = self.total_turn / self.turn_count if self.turn_count else None
        cast_uses = self.local_uses + self.replay_uses
        had_access_count = sum(self.deck_appearances.values()) + self.meta_copies
        aggregate = {
            "local_uses": self.local_uses,
            "replay_uses": self.replay_uses,
            "player_uses": self.player_uses,
            "opponent_uses": self.opponent_uses,
            "confirmed_effects": self.confirmed_effects,
            "likely_uses": self.likely_uses,
            "avg_turn": avg_turn,
            "first_turn": self.first_turn,
            "evidence_tiers": dict(self.evidence_tiers),
            "source_counts": dict(self.source_counts),
            "meta_deck_count": len(self.meta_decks),
            "meta_archetype_count": len(self.meta_archetypes),
            "meta_copies": self.meta_copies,
            "meta_weighted_exposure": round(self.meta_weighted_exposure, 4),
            "meta_presence_weight": round(self.meta_presence_weight, 4),
            # Had-access (deck/meta presence) vs actual casts — keep separate for play-around.
            "had_access": {
                "deck_appearance_copies": sum(self.deck_appearances.values()),
                "meta_copies": self.meta_copies,
                "total": had_access_count,
            },
            "cast": {
                "local_uses": self.local_uses,
                "replay_uses": self.replay_uses,
                "total": cast_uses,
            },
            "top_meta_archetypes": [
                {"name": name, "count": count}
                for name, count in self.meta_archetypes.most_common(8)
            ],
            "top_meta_decks": sorted(self.meta_decks)[:8],
            "deck_appearances": [
                {"label": label, "copies": copies}
                for label, copies in self.deck_appearances.most_common(12)
            ],
            "recent_events": self.recent_events,
        }
        return {
            "run_id": run_id,
            "card_key": self.card.card_key,
            "name": self.card.name,
            "group_key": self.classification.group,
            "category": self.classification.category,
            "mana_cost": self.card.mana_cost,
            "mana_value": self.card.mana_value,
            "type_line": self.card.type_line,
            "oracle_text": self.card.oracle_text,
            "colors_json": json.dumps(list(self.card.colors), sort_keys=True),
            "scryfall_id": self.card.scryfall_id,
            "scryfall_oracle_id": self.card.scryfall_oracle_id,
            "legalities_json": json.dumps(self.card.legalities, sort_keys=True),
            "tags_json": json.dumps(list(self.classification.tags), sort_keys=True),
            "confidence": self.classification.confidence,
            "reasons_json": json.dumps(list(self.classification.reasons), sort_keys=True),
            "playaround": self.classification.playaround,
            "aggregate_json": json.dumps(aggregate, sort_keys=True),
            "updated_at": updated_at,
        }


def rebuild_removal_analytics(
    store: ReviewStore,
    *,
    force: bool = False,
    include_untapped_meta: bool = True,
    include_untapped_replays: bool = True,
    classifier: RemovalClassifier | None = None,
) -> dict[str, Any]:
    classifier = classifier or load_default_classifier()
    input_fingerprint = store.removal_input_fingerprint(
        include_untapped_meta=include_untapped_meta,
        include_untapped_replays=include_untapped_replays,
        cache_version=REMOVAL_CACHE_VERSION,
    )
    existing_run = store.latest_removal_run()
    if not force and existing_run is not None:
        try:
            existing_flags = json.loads(existing_run.get("source_flags_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            existing_flags = {}
        if (
            existing_flags.get("input_fingerprint") == input_fingerprint
            and int(existing_flags.get("cache_version") or 0) == REMOVAL_CACHE_VERSION
        ):
            payload = removal_payload(store)
            payload["rebuild"] = {
                "status": "cache_hit",
                "input_fingerprint": input_fingerprint,
                "cache_version": REMOVAL_CACHE_VERSION,
            }
            return payload
    started_at = _utc_now()
    run_id = f"removal_{secrets.token_hex(8)}"
    cards: dict[str, CardAggregate] = {}
    pending_events: list[dict[str, Any]] = []
    event_rows: list[dict[str, Any]] = []
    event_keys: dict[tuple[Any, ...], dict[str, Any]] = {}
    fuzzy_event_keys: dict[tuple[Any, ...], dict[str, Any]] = {}
    meta_rows: list[dict[str, Any]] = []
    deck_rows: list[dict[str, Any]] = []
    warnings: list[str] = []

    games = store.list_games_for_removal()
    scoped_games = [
        game
        for game in games
        if bool((game.detail.get("game") or {}).get("ranked_bo1_standard_candidate"))
    ]
    scoped_games = _canonical_games_for_removal(scoped_games)
    provenance_imports: set[str] = set()
    provenance_matches: set[str] = set()
    provenance_sources: Counter[str] = Counter()

    for stored_game in scoped_games:
        provenance_imports.add(str(stored_game.import_id))
        if stored_game.match_id:
            provenance_matches.add(str(stored_game.match_id))
        provenance_sources["local"] += 1
        detail = stored_game.detail
        _extract_deck_appearances(
            cards,
            deck_rows,
            classifier,
            run_id,
            detail,
            source="local_player_deck",
            import_id=stored_game.import_id,
            game_index=stored_game.game_index,
            match_id=stored_game.match_id,
        )
        local_events = _extract_game_events(
            classifier,
            detail,
            source="local",
            import_id=stored_game.import_id,
            game_index=stored_game.game_index,
            match_id=stored_game.match_id,
            event_keys=event_keys,
            fuzzy_event_keys=fuzzy_event_keys,
        )
        pending_events.extend(local_events)

        if include_untapped_replays:
            artifacts = store.list_external_replay_artifacts(stored_game.import_id, stored_game.game_index)
            for artifact in artifacts:
                parsed = artifact.get("parsed_payload") or {}
                if (parsed.get("corroboration") or {}).get("status") not in (None, "matched"):
                    continue
                _extract_untapped_deck_appearances(
                    cards,
                    deck_rows,
                    classifier,
                    run_id,
                    artifact,
                    stored_game,
                )
                matched_detail = parsed.get("matched_game_detail")
                if isinstance(matched_detail, dict):
                    provenance_sources["untapped_replay"] += 1
                    replay_events = _extract_game_events(
                        classifier,
                        matched_detail,
                        source="untapped_replay",
                        import_id=stored_game.import_id,
                        game_index=stored_game.game_index,
                        match_id=stored_game.match_id,
                        event_keys=event_keys,
                        fuzzy_event_keys=fuzzy_event_keys,
                        artifact=artifact,
                    )
                    pending_events.extend(replay_events)

    for event in pending_events:
        _record_event(cards, event_rows, classifier, event)

    meta_snapshot = store.latest_meta_snapshot("standard_bo1") if include_untapped_meta else None
    meta_status = meta_snapshot_status(meta_snapshot)
    if include_untapped_meta and meta_snapshot is None:
        warnings.append("No stored Untapped BO1 Standard meta snapshot is available.")
    if include_untapped_meta and meta_snapshot is not None:
        provenance_sources["untapped_meta"] += 1
        _extract_meta_cards(cards, meta_rows, deck_rows, classifier, run_id, meta_snapshot)

    now = _utc_now()
    card_rows = [aggregate.to_row(run_id, now) for aggregate in sorted(cards.values(), key=lambda item: item.card.name)]
    provenance = {
        "import_ids": sorted(provenance_imports)[:200],
        "import_count": len(provenance_imports),
        "match_ids": sorted(provenance_matches)[:400],
        "match_count": len(provenance_matches),
        "sources": dict(provenance_sources),
        "started_at": started_at,
        "finished_at": now,
    }
    run = {
        "run_id": run_id,
        "created_at": now,
        "scope": "ranked_bo1_standard",
        "source_flags_json": json.dumps(
            {
                "force": force,
                "include_untapped_meta": include_untapped_meta,
                "include_untapped_replays": include_untapped_replays,
                "input_fingerprint": input_fingerprint,
                "cache_version": REMOVAL_CACHE_VERSION,
                "provenance": provenance,
            },
            sort_keys=True,
        ),
        "game_count": len(scoped_games),
        "event_count": len(event_rows),
        "card_count": len(card_rows),
        "meta_snapshot_id": meta_snapshot.get("snapshot_id") if isinstance(meta_snapshot, dict) else None,
        "warnings_json": json.dumps(warnings, sort_keys=True),
    }
    store.replace_removal_analytics(run, card_rows, event_rows, meta_rows, deck_rows)
    payload = removal_payload(store)
    payload["rebuild"] = {
        "status": "rebuilt",
        "input_fingerprint": input_fingerprint,
        "cache_version": REMOVAL_CACHE_VERSION,
    }
    return payload


def _canonical_games_for_removal(games: list[StoredGame]) -> list[StoredGame]:
    best_by_match: dict[str, tuple[tuple[Any, ...], StoredGame]] = {}
    unkeyed_games: list[StoredGame] = []
    for game in games:
        match_id = str(game.match_id or "")
        if not match_id:
            unkeyed_games.append(game)
            continue
        score = _removal_game_score(game)
        current = best_by_match.get(match_id)
        if current is None or score > current[0]:
            best_by_match[match_id] = (score, game)
    canonical_games = [
        game
        for _score, game in sorted(
            best_by_match.values(),
            key=lambda item: (item[1].created_at or "", item[1].import_id, item[1].game_index),
        )
    ]
    canonical_games.extend(unkeyed_games)
    return canonical_games


def _removal_game_score(game: StoredGame) -> tuple[Any, ...]:
    detail = game.detail
    return (
        len(detail.get("snapshots") or []),
        len(detail.get("reduced_timeline") or []),
        len(detail.get("timeline") or []),
        len(detail.get("deck") or []),
        game.created_at or "",
        game.import_id,
        game.game_index,
    )


def removal_payload(
    store: ReviewStore,
    *,
    source: str = "all",
    group: str = "all",
    actor: str = "opponent",
    confidence: str = "all",
    result: str = "all",
    query: str = "",
    board_wipes_only: bool = False,
    meta_only: bool = False,
    mode: str = "plays",
    limit: int = 250,
    offset: int = 0,
) -> dict[str, Any]:
    run = store.latest_removal_run()
    cards = store.list_removal_cards()
    events = store.list_removal_events()
    meta_snapshot = store.latest_meta_snapshot("standard_bo1")
    meta_status = meta_snapshot_status(meta_snapshot)

    cards_by_key = {card["card_key"]: card for card in cards}
    actor = "opponent"
    result = "all"
    confidence = "all"
    filtered_events = [
        event
        for event in events
        if _event_matches(event, source=source, actor=actor, result=result)
    ]
    event_stats = _event_stats_by_card(filtered_events)
    score_mode = _score_mode(mode)

    visible_cards = []
    normalized_query = query.lower().strip()
    for card in cards:
        aggregate = _loads_dict(card.get("aggregate_json"))
        stats = event_stats.get(card["card_key"], _empty_event_stats())
        matched_event_count = int(stats.get("uses") or 0)
        has_meta = int(aggregate.get("meta_deck_count") or 0) > 0
        if source in {"local", "untapped_replay"} and matched_event_count == 0:
            continue
        if source == "meta" and not has_meta:
            continue
        if meta_only and not has_meta:
            continue
        if group == "removal" and card.get("group_key") not in {"spot_removal", "narrow_answer"}:
            continue
        if group not in {"all", "removal"} and card.get("group_key") != group:
            continue
        if board_wipes_only and card.get("group_key") != "board_wipe":
            continue
        if not _confidence_matches(str(card.get("confidence") or ""), confidence):
            continue
        haystack = " ".join(
            str(value or "")
            for value in (
                card.get("name"),
                card.get("group_key"),
                card.get("category"),
                card.get("type_line"),
                " ".join(item.get("name", "") for item in aggregate.get("top_meta_archetypes") or [] if isinstance(item, dict)),
            )
        ).lower()
        if normalized_query and normalized_query not in haystack:
            continue
        row = _card_payload(card, aggregate, stats=stats)
        visible_cards.append(row)

    _attach_meta_trends(visible_cards, store.list_meta_snapshots("standard_bo1", limit=6))
    _attach_threat_scores(visible_cards)
    _sort_cards_for_mode(visible_cards, score_mode)
    total_cards = len(visible_cards)
    paged_cards = visible_cards[max(0, offset): max(0, offset) + max(1, min(limit, 500))]

    visible_card_keys = {card["card_key"] for card in visible_cards}
    visible_events = [
        event for event in filtered_events if event.get("card_key") in visible_card_keys
    ]
    turn_counter: Counter[int] = Counter()
    group_counter: Counter[str] = Counter()
    actor_group_counter: dict[str, Counter[str]] = defaultdict(Counter)
    for event in visible_events:
        turn = _int_or_none(event.get("turn"))
        if turn is not None:
            turn_counter[turn] += 1
        card = cards_by_key.get(event["card_key"]) or {}
        group_key = _display_group_key(card.get("group_key") or "unknown")
        group_counter[group_key] += 1
        actor_group_counter[str(event.get("actor") or "unknown")][group_key] += 1

    most_common = paged_cards[0]["name"] if paged_cards else None
    total_uses = len(visible_events)
    confirmed_effects = sum(1 for event in visible_events if bool(event.get("effect_confirmed")))
    avg_turn = (
        sum(turn * count for turn, count in turn_counter.items()) / total_uses
        if total_uses
        else None
    )
    summary = {
        "seen_cards": sum(1 for card in visible_cards if card["uses"] > 0),
        "uses": total_uses,
        "confirmed_effects": confirmed_effects,
        "board_wipes": sum(1 for card in visible_cards if card["group"] == "board_wipe"),
        "most_common": most_common,
        "untapped_coverage": sum(1 for card in visible_cards if card["meta_deck_count"] > 0),
        "avg_turn": round(avg_turn, 2) if avg_turn is not None else None,
    }
    charts = {
        "turn_histogram": [
            {"turn": turn, "uses": count}
            for turn, count in sorted(turn_counter.items())
        ],
        "top_cards": [
            {"name": card["name"], "uses": card["uses"], "meta_deck_count": card["meta_deck_count"]}
            for card in visible_cards[:12]
        ],
        "player_vs_opponent": [
            {
                "actor": actor_key,
                "groups": dict(counter),
            }
            for actor_key, counter in sorted(actor_group_counter.items())
        ],
        "groups": [
            {"group": group_key, "uses": count}
            for group_key, count in group_counter.most_common()
        ],
    }
    top_threat_bars = [
        _threat_bar_payload(card)
        for card in visible_cards[:40]
    ]
    top_archetypes = _top_archetypes(visible_cards)
    return {
        "generated_at": _utc_now(),
        "run": run,
        "cache": {
            "ready": run is not None,
            "card_count": len(cards),
            "event_count": len(events),
        },
        "scope": {
            "format": "ranked_bo1_standard",
            "result": result,
            "source": source,
            "category_filter": group if group != "all" else ("board_wipe" if board_wipes_only else "all"),
            "score_mode": score_mode,
            "actor": "opponent",
        },
        "meta_status": meta_status,
        "calibration": _removal_calibration(run, meta_snapshot),
        "summary": summary,
        "top_threat_bars": top_threat_bars,
        "top_archetypes": top_archetypes,
        "cards": paged_cards,
        "pagination": {
            "total": total_cards,
            "limit": limit,
            "offset": offset,
        },
        "charts": charts,
        "warnings": _run_warnings(run),
    }


def removal_card_detail(store: ReviewStore, card_key: str, *, event_limit: int = 25, event_offset: int = 0) -> dict[str, Any] | None:
    card = store.get_removal_card(card_key)
    if card is None:
        return None
    aggregate = _loads_dict(card.get("aggregate_json"))
    events = store.list_removal_events(card_key=card_key, limit=event_limit, offset=event_offset)
    meta_cards = store.list_removal_meta_cards(card_key=card_key)
    deck_appearances = store.list_removal_deck_appearances(card_key=card_key)
    mana_cost = _display_mana_cost(card.get("mana_cost"))
    mana_value = _display_mana_value(card.get("mana_value"), mana_cost)
    card_payload = _card_payload(card, aggregate)
    _attach_meta_trends([card_payload], store.list_meta_snapshots("standard_bo1", limit=6))
    return {
        "card": card_payload,
        "metadata": {
            "mana_cost": mana_cost,
            "mana_value": mana_value,
            "type_line": card.get("type_line"),
            "oracle_text": _display_mana_cost(card.get("oracle_text")),
            "colors": _loads_list(card.get("colors_json")),
            "scryfall_id": card.get("scryfall_id"),
            "scryfall_oracle_id": card.get("scryfall_oracle_id"),
            "legalities": _loads_dict(card.get("legalities_json")),
        },
        "classification": {
            "group": card.get("group_key"),
            "category": card.get("category"),
            "confidence": card.get("confidence"),
            "tags": _loads_list(card.get("tags_json")),
            "reasons": _loads_list(card.get("reasons_json")),
            "playaround": card.get("playaround"),
        },
        "aggregate": aggregate,
        "events": [_stored_event_payload(event) for event in events],
        "meta": [_stored_meta_payload(row) for row in meta_cards],
        "deck_appearances": [_stored_deck_payload(row) for row in deck_appearances],
        "pagination": {
            "event_limit": event_limit,
            "event_offset": event_offset,
        },
    }


def removal_coach_packet_snapshot(
    store: ReviewStore,
    *,
    import_id: str,
    game_index: int,
    match_id: str,
    top_limit: int = 80,
    relevant_event_limit: int = 120,
) -> dict[str, Any]:
    run = store.latest_removal_run()
    base = {
        "schema": "replaycoach.removal_snapshot.v1",
        # Stable evidence timestamp keeps identical coach-packet inputs
        # byte-for-byte reproducible across preview and export calls.
        "generated_at": (run or {}).get("created_at") or "analytics-not-built",
        "scope": "ranked_bo1_standard",
        "source": "removal_tab_cached_analytics",
        "import_id": import_id,
        "game_index": game_index,
        "match_id": match_id,
        "ready": bool(run),
    }
    if run is None:
        return {
            **base,
            "game_relevant_event_count": 0,
            "calibration": _removal_calibration(None, store.latest_meta_snapshot("standard_bo1")),
            "notes": ["Removal analytics have not been built for this app database yet."],
        }

    payload = removal_payload(store, mode="plays", limit=max(1, min(top_limit, 250)))
    cards = payload.get("cards") or []
    top_cards = [_removal_card_snapshot(card) for card in cards if isinstance(card, dict)]
    card_by_key = {str(card.get("card_key")): card for card in cards if isinstance(card, dict)}
    all_cards = {str(card.get("card_key")): card for card in store.list_removal_cards() if card.get("card_key")}
    raw_events = [
        event
        for event in store.list_removal_events()
        if str(event.get("import_id") or "") == str(import_id)
        and _int_or_none(event.get("game_index")) == int(game_index)
        and str(event.get("match_id") or "") == str(match_id)
    ]
    raw_events.sort(key=lambda event: (_int_or_none(event.get("turn")) or 10_000, _int_or_none(event.get("entry_index")) or 10_000))
    relevant_events = [
        _removal_event_snapshot(event, card_by_key.get(str(event.get("card_key"))) or all_cards.get(str(event.get("card_key"))) or {})
        for event in raw_events[:relevant_event_limit]
    ]
    relevant_card_keys = {str(event.get("card_key")) for event in raw_events if event.get("card_key")}
    relevant_cards = [
        _removal_card_snapshot(card_by_key.get(key) or all_cards.get(key) or {"card_key": key})
        for key in sorted(relevant_card_keys)
    ]
    interpretation_note = (
        "Use this_game / game_relevant_events for removal actually seen in this reviewed game. "
        "Use play_around_context / top_cards_to_play_around as broader ranked BO1 Standard context only—"
        "not as proof of this game's opponent hand or deck."
    )
    this_game = {
        "source": "this_reviewed_game",
        "note": "Removal/interaction events observed in this reviewed game only.",
        "event_count": len(raw_events),
        "events": relevant_events,
        "cards": relevant_cards,
        "omitted_event_count": max(0, len(raw_events) - len(relevant_events)),
    }
    play_around_cards = top_cards[:12]
    timing_notes = []
    for card in play_around_cards:
        if not isinstance(card, dict):
            continue
        had_access = card.get("had_access") if isinstance(card.get("had_access"), dict) else {}
        cast = card.get("cast") if isinstance(card.get("cast"), dict) else {}
        turn_range = card.get("observed_turn_range") if isinstance(card.get("observed_turn_range"), dict) else {}
        if card.get("first_respect_turn") is None and not turn_range and not cast and not had_access:
            continue
        timing_notes.append(
            _drop_empty(
                {
                    "name": card.get("name"),
                    "first_respect_turn": card.get("first_respect_turn"),
                    "observed_turn_range": turn_range.get("label") or turn_range or None,
                    "had_access_total": had_access.get("total"),
                    "cast_total": cast.get("total") if cast else card.get("uses"),
                    "meta_deck_count": card.get("meta_deck_count"),
                    "note": "had_access is deck/meta presence; cast is observed uses across stored evidence.",
                }
            )
        )
        if len(timing_notes) >= 10:
            break
    play_around_context = {
        "source": "broader_ranked_bo1_context",
        "note": (
            "Broader stored local + Untapped BO1 context for play-around. "
            "Not proof these cards were in this game's opponent hand or deck."
        ),
        "top_cards": play_around_cards,
        "timing_notes": timing_notes,
    }
    return {
        **base,
        "run": run,
        "calibration": payload.get("calibration") or {},
        "summary": payload.get("summary") or {},
        "charts": {
            "turn_histogram": (payload.get("charts") or {}).get("turn_histogram") or [],
            "groups": (payload.get("charts") or {}).get("groups") or [],
        },
        "top_cards_to_play_around": top_cards,
        "game_relevant_event_count": len(raw_events),
        "game_relevant_events": relevant_events,
        "game_relevant_cards": relevant_cards,
        "omitted_game_relevant_event_count": max(0, len(raw_events) - len(relevant_events)),
        "this_game": this_game,
        "play_around_context": play_around_context,
        "interpretation_note": interpretation_note,
    }


def _removal_calibration(
    run: dict[str, Any] | None,
    meta_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    summary = (
        meta_snapshot.get("summary")
        if isinstance(meta_snapshot, dict) and isinstance(meta_snapshot.get("summary"), dict)
        else {}
    )
    return {
        "local_game_sample": int((run or {}).get("game_count") or 0),
        "observed_event_sample": int((run or {}).get("event_count") or 0),
        "distinct_card_sample": int((run or {}).get("card_count") or 0),
        "analytics_as_of": (run or {}).get("created_at"),
        "meta_snapshot_id": (meta_snapshot or {}).get("snapshot_id"),
        "meta_captured_at": (meta_snapshot or {}).get("captured_at"),
        "rank_scope_note": summary.get("rank_scope_note"),
        "interpretation": (
            "Counts describe the stored sample and attached public meta snapshot; "
            "they are not population probabilities or proof about a selected opponent."
        ),
    }


def _removal_card_snapshot(card: dict[str, Any]) -> dict[str, Any]:
    return _drop_empty(
        {
            "card_key": card.get("card_key"),
            "name": card.get("name"),
            "group": card.get("group") or _display_group_key(card.get("group_key")),
            "category": card.get("category"),
            "mana_cost": card.get("mana_cost"),
            "mana_value": card.get("mana_value"),
            "type_line": card.get("type_line"),
            "oracle_text": card.get("oracle_text"),
            "uses": card.get("uses"),
            "opponent_uses": card.get("opponent_uses"),
            "player_uses": card.get("player_uses"),
            "confirmed_effects": card.get("confirmed_effects"),
            "likely_uses": card.get("likely_uses"),
            "observed_turn_range": card.get("observed_turn_range"),
            "first_respect_turn": card.get("first_respect_turn"),
            "turn_histogram": card.get("turn_histogram"),
            "evidence_tiers": card.get("evidence_tiers"),
            "source_breakdown": card.get("source_breakdown"),
            "meta_deck_count": card.get("meta_deck_count"),
            "meta_archetype_count": card.get("meta_archetype_count"),
            "meta_weighted_exposure": card.get("meta_weighted_exposure"),
            "top_meta_archetypes": card.get("top_meta_archetypes"),
            "top_meta_decks": card.get("top_meta_decks"),
            "had_access": card.get("had_access"),
            "cast": card.get("cast"),
            "playaround": card.get("playaround"),
            "metadata_quality": card.get("metadata_quality"),
        }
    )


def _removal_event_snapshot(event: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    stored = _stored_event_payload(event)
    details = stored.get("details") if isinstance(stored.get("details"), dict) else {}
    effect_evidence = details.get("effect_evidence") if isinstance(details.get("effect_evidence"), dict) else {}
    confirmation = str(effect_evidence.get("confirmation") or "")
    if effect_evidence.get("source_countered") or effect_evidence.get("non_effect") or confirmation == "source_spell_countered":
        effect_outcome = "source_spell_countered_non_effect"
    elif stored.get("effect_confirmed"):
        effect_outcome = "confirmed_effect"
    elif str(stored.get("evidence_tier") or "") == "confirmed_cast" or confirmation == "cast_only":
        effect_outcome = "confirmed_cast_only"
    else:
        effect_outcome = str(stored.get("evidence_tier") or confirmation or "unknown")
    return _drop_empty(
        {
            "card_key": stored.get("card_key"),
            "card_name": card.get("name") or stored.get("card_key"),
            "card_group": card.get("group") or _display_group_key(card.get("group_key")),
            "card_category": card.get("category"),
            "source": stored.get("source"),
            "import_id": stored.get("import_id"),
            "game_index": stored.get("game_index"),
            "match_id": stored.get("match_id"),
            "result": stored.get("result"),
            "actor": stored.get("actor"),
            "turn": stored.get("turn"),
            "event_kind": stored.get("event_kind"),
            "entry_index": stored.get("entry_index"),
            "evidence_tier": stored.get("evidence_tier"),
            "confidence": stored.get("confidence"),
            "effect_confirmed": stored.get("effect_confirmed"),
            "effect_outcome": effect_outcome,
            "summary": stored.get("summary"),
            "mode_text": stored.get("mode_text"),
            "mode_confidence": stored.get("mode_confidence"),
            "target_text": stored.get("target_text"),
            "affected_cards": stored.get("affected_cards"),
            "source_refs": stored.get("source_refs"),
            "effect_evidence": effect_evidence or details.get("effect_evidence"),
            "turn_context": details.get("turn_context"),
        }
    )


def _drop_empty(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: item
        for key, item in value.items()
        if item not in (None, [], {})
    }


def _extract_game_events(
    classifier: RemovalClassifier,
    detail: dict[str, Any],
    *,
    source: str,
    import_id: str,
    game_index: int,
    match_id: str,
    event_keys: dict[tuple[Any, ...], dict[str, Any]],
    fuzzy_event_keys: dict[tuple[Any, ...], dict[str, Any]],
    artifact: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    game = detail.get("game") or {}
    timeline = [event for event in detail.get("reduced_timeline") or [] if isinstance(event, dict)]
    snapshots = [snapshot for snapshot in detail.get("snapshots") or [] if isinstance(snapshot, dict)]
    extracted: list[dict[str, Any]] = []
    occurrence_counts: Counter[tuple[Any, ...]] = Counter()
    for index, event in enumerate(timeline):
        if event.get("kind") not in USAGE_EVENT_KINDS:
            continue
        card = classifier.card_from_payload(event)
        classification = classifier.classify_card(card)
        if card is None or not classification.included:
            continue
        turn_context = _event_turn_context(event, timeline, snapshots, game)
        if _source_spell_was_countered(card.name, event, timeline[index + 1:index + 18]):
            effect = {
                "confirmed": False,
                "tier": "confirmed_cast",
                "affected_cards": [],
                "target_text": None,
                "mode_text": None,
                "mode_confidence": "unknown",
                "evidence_summary": {
                    "confirmation": "source_spell_countered",
                    "direct_effect_kinds": ["zone_transfer:Countered"],
                    "snapshot_inferred": False,
                    "affected_count": 0,
                    "source_countered": True,
                    "non_effect": True,
                },
                "refs": [],
            }
        else:
            effect = _effect_evidence(card, classification, event, timeline, snapshots, turn_context=turn_context)
        source_card = card
        card = _canonical_card(card)
        actor = _actor_label(event.get("actor_seat"), game)
        play_turn = turn_context.get("turn")
        dedupe_turn = turn_context.get("absolute_turn") or play_turn
        occurrence_key = (
            match_id,
            dedupe_turn,
            card.card_key,
            event.get("kind"),
            actor,
        )
        occurrence_counts[occurrence_key] += 1
        occurrence_index = occurrence_counts[occurrence_key]
        key = (
            "exact",
            match_id,
            dedupe_turn,
            event.get("entry_index"),
            card.card_key,
            event.get("kind"),
            event.get("actor_seat"),
        )
        fuzzy_key = ("fuzzy", *occurrence_key, occurrence_index)
        source_refs = [
            {
                "source": source,
                "import_id": import_id,
                "game_index": game_index,
                "match_id": match_id,
                "entry_index": event.get("entry_index"),
                "source_card_key": source_card.card_key,
                "source_arena_id": source_card.arena_id,
                "dedupe_occurrence": occurrence_index,
            }
        ]
        if artifact is not None:
            source_refs[0]["artifact_id"] = artifact.get("artifact_id")
            source_refs[0]["source_url"] = artifact.get("source_url")
        row = {
            "card": card,
            "classification": classification,
            "source": source,
            "import_id": import_id,
            "game_index": game_index,
            "match_id": match_id,
            "result": game.get("result"),
            "actor": actor,
            "actor_seat": event.get("actor_seat"),
            "turn": play_turn,
            "event_kind": event.get("kind"),
            "entry_index": event.get("entry_index"),
            "evidence_tier": effect["tier"],
            "confidence": _event_confidence(classification, effect),
            "effect_confirmed": effect["confirmed"],
            "summary": event.get("summary"),
            "mode_text": effect.get("mode_text"),
            "mode_confidence": effect.get("mode_confidence"),
            "target_text": effect.get("target_text"),
            "affected_cards": effect.get("affected_cards") or [],
            "source_refs": [*source_refs, *(effect.get("refs") or [])],
            "details": {
                **(event.get("details") if isinstance(event.get("details"), dict) else {}),
                "source_card_key": source_card.card_key,
                "source_arena_id": source_card.arena_id,
                "dedupe_occurrence": occurrence_index,
                "turn_context": turn_context,
                "effect_evidence": effect.get("evidence_summary") or {},
            },
        }
        existing = event_keys.get(key) or fuzzy_event_keys.get(fuzzy_key)
        if existing is not None:
            _merge_duplicate_event(existing, row)
            continue
        event_keys[key] = row
        fuzzy_event_keys[fuzzy_key] = row
        extracted.append(row)
    return extracted


def _record_event(
    cards: dict[str, CardAggregate],
    event_rows: list[dict[str, Any]],
    classifier: RemovalClassifier,
    event: dict[str, Any],
) -> None:
    card = event["card"]
    classification = event["classification"]
    aggregate = _ensure_card(cards, card, classification)
    event_id = f"revt_{secrets.token_hex(10)}"
    row = {
        "event_id": event_id,
        "card_key": card.card_key,
        "source": event["source"],
        "import_id": event["import_id"],
        "game_index": event["game_index"],
        "match_id": event["match_id"],
        "result": event.get("result"),
        "actor": event.get("actor"),
        "actor_seat": event.get("actor_seat"),
        "turn": event.get("turn"),
        "event_kind": event.get("event_kind"),
        "entry_index": event.get("entry_index"),
        "evidence_tier": event.get("evidence_tier"),
        "confidence": event.get("confidence"),
        "effect_confirmed": 1 if event.get("effect_confirmed") else 0,
        "summary": event.get("summary"),
        "mode_text": event.get("mode_text"),
        "mode_confidence": event.get("mode_confidence"),
        "target_text": event.get("target_text"),
        "affected_cards_json": json.dumps(event.get("affected_cards") or [], sort_keys=True),
        "source_refs_json": json.dumps(event.get("source_refs") or [], sort_keys=True),
        "details_json": json.dumps(event.get("details") or {}, sort_keys=True),
    }
    aggregate.add_event(row)
    event_rows.append(row)


def _merge_duplicate_event(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    existing_source = str(existing.get("source") or "")
    incoming_source = str(incoming.get("source") or "")
    existing["source"] = existing_source if existing_source == incoming_source else "mixed"
    existing["source_refs"] = _merge_list_dicts(
        [*(existing.get("source_refs") or []), *(incoming.get("source_refs") or [])]
    )
    if incoming.get("effect_confirmed") and not existing.get("effect_confirmed"):
        existing["effect_confirmed"] = True
        existing["evidence_tier"] = incoming.get("evidence_tier") or existing.get("evidence_tier")
        existing["confidence"] = incoming.get("confidence") or existing.get("confidence")
    if not existing.get("mode_text") and incoming.get("mode_text"):
        existing["mode_text"] = incoming.get("mode_text")
        existing["mode_confidence"] = incoming.get("mode_confidence")
    if not existing.get("target_text") and incoming.get("target_text"):
        existing["target_text"] = incoming.get("target_text")
    existing["affected_cards"] = _merge_list_dicts(
        [*(existing.get("affected_cards") or []), *(incoming.get("affected_cards") or [])]
    )
    existing_details = existing.get("details") if isinstance(existing.get("details"), dict) else {}
    incoming_details = incoming.get("details") if isinstance(incoming.get("details"), dict) else {}
    source_card_keys = [
        value
        for value in (
            existing_details.get("source_card_key"),
            incoming_details.get("source_card_key"),
        )
        if value
    ]
    source_arena_ids = [
        value
        for value in (
            existing_details.get("source_arena_id"),
            incoming_details.get("source_arena_id"),
        )
        if value is not None
    ]
    existing["details"] = {
        **existing_details,
        "source_card_keys": sorted({str(value) for value in source_card_keys}),
        "source_arena_ids": sorted({int(value) for value in source_arena_ids if _int_or_none(value) is not None}),
        "merged_sources": sorted({existing_source, incoming_source} - {""}),
    }


def _merge_list_dicts(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = json.dumps(item, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _event_turn_context(
    event: dict[str, Any],
    timeline: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    game: dict[str, Any],
) -> dict[str, Any]:
    event_turn = _int_or_none(event.get("turn"))
    if event_turn is not None:
        return {
            "turn": _removal_display_turn(event_turn, game),
            "absolute_turn": event_turn,
            "turn_model": _removal_turn_model(game),
            "source": "event",
            "phase": event.get("phase"),
            "step": event.get("step"),
        }
    entry_index = _int_or_none(event.get("entry_index"))
    nearby_turns: list[tuple[int, int, dict[str, Any]]] = []
    for item in timeline:
        if item is event:
            continue
        turn = _int_or_none(item.get("turn"))
        if turn is None:
            continue
        delta = _entry_delta(entry_index, item.get("entry_index"))
        if -12 <= delta <= 26:
            nearby_turns.append((abs(delta), delta, item))
    if nearby_turns:
        nearby_turns.sort(key=lambda value: (value[0], abs(value[1])))
        _distance, _delta, item = nearby_turns[0]
        absolute_turn = _int_or_none(item.get("turn"))
        return {
            "turn": _removal_display_turn(absolute_turn, game),
            "absolute_turn": absolute_turn,
            "turn_model": _removal_turn_model(game),
            "source": "nearby_timeline",
            "entry_index": item.get("entry_index"),
            "kind": item.get("kind"),
            "phase": item.get("phase"),
            "step": item.get("step"),
        }
    snapshot_turns: list[tuple[int, int, dict[str, Any]]] = []
    for snapshot in snapshots:
        turn = _int_or_none(snapshot.get("turn"))
        snapshot_entry = _int_or_none(snapshot.get("entry_index"))
        if turn is None or snapshot_entry is None or entry_index is None:
            continue
        delta = snapshot_entry - entry_index
        if -40 <= delta <= 80:
            snapshot_turns.append((abs(delta), delta, snapshot))
    if snapshot_turns:
        snapshot_turns.sort(key=lambda value: (value[0], abs(value[1])))
        _distance, _delta, snapshot = snapshot_turns[0]
        absolute_turn = _int_or_none(snapshot.get("turn"))
        return {
            "turn": _removal_display_turn(absolute_turn, game),
            "absolute_turn": absolute_turn,
            "turn_model": _removal_turn_model(game),
            "source": "nearby_snapshot",
            "entry_index": snapshot.get("entry_index"),
            "phase": snapshot.get("phase"),
            "step": snapshot.get("step"),
        }
    return {"turn": None, "absolute_turn": None, "turn_model": _removal_turn_model(game), "source": "missing"}


def _removal_display_turn(absolute_turn: int | None, game: dict[str, Any]) -> int | None:
    """Bucket by opponent/player turn cycle when on-the-play seat is known.

    Prefer play-around-friendly turn numbers (each player's own turns) over raw
    Arena shared turn counters when first_active_seat / opening_facts exist.
    """
    if absolute_turn is None:
        return None
    model = _removal_turn_model(game)
    if model == "arena_turn_cycle":
        return ((absolute_turn - 1) // 2) + 1
    return absolute_turn


def _removal_turn_model(game: dict[str, Any]) -> str:
    log_stats = game.get("log_stats") if isinstance(game, dict) else None
    if isinstance(log_stats, dict):
        if _int_or_none(log_stats.get("first_active_seat")) is not None:
            return "arena_turn_cycle"
        opening = log_stats.get("opening_facts")
        if isinstance(opening, dict) and _int_or_none(opening.get("first_active_seat")) is not None:
            return "arena_turn_cycle"
    return "stored_turn"


def _effect_evidence(
    card: RemovalCard,
    classification: RemovalClassification,
    event: dict[str, Any],
    timeline: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    *,
    turn_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry_index = _int_or_none(event.get("entry_index"))
    evidence_turn = _int_or_none((turn_context or {}).get("absolute_turn")) or _int_or_none(event.get("turn"))
    nearby = _nearby_timeline_events(event, timeline, evidence_turn)
    effect_events = [item for item in nearby if item.get("kind") in EFFECT_EVENT_KINDS]
    affected_cards = [_affected_card_payload(item) for item in effect_events[:8]]
    target_text = _target_text(nearby)
    target_instance_ids = _target_instance_ids(nearby)
    mode_text, mode_confidence = _mode_text(event, nearby, classification)

    snapshot_effect = _snapshot_diff_effect(
        event,
        snapshots,
        classification=classification,
        resolved_turn=evidence_turn,
        target_instance_ids=target_instance_ids,
    )
    if snapshot_effect["affected_cards"]:
        affected_cards.extend(snapshot_effect["affected_cards"])

    source_countered = _source_spell_was_countered(
        card.name,
        event,
        [item for item in timeline if _entry_delta(_int_or_none(event.get("entry_index")), item.get("entry_index")) > 0][:18],
    )
    # Prefer named affected cards from timeline details when present.
    named_affected = _named_affected_from_events(effect_events)
    if named_affected:
        affected_cards = named_affected + affected_cards

    confirmed = False
    if source_countered:
        confirmed = False
    elif classification.group == "counterspell":
        confirmed = any(item.get("kind") == "zone_transfer:Countered" for item in effect_events)
    elif classification.group == "bounce_tempo":
        confirmed = any(item.get("kind") == "zone_transfer:Return" for item in effect_events) or snapshot_effect["confirmed"]
    elif classification.group == "board_wipe":
        confirmed = len(affected_cards) >= 2 or snapshot_effect["affected_count"] >= 2
    else:
        confirmed = bool(effect_events) or snapshot_effect["confirmed"]

    has_direct_effect = bool(effect_events)
    has_snapshot_effect = bool(snapshot_effect["affected_cards"])
    if source_countered:
        tier = "confirmed_cast"
        confirmation = "source_spell_countered"
    elif confirmed:
        tier = "confirmed_effect"
        confirmation = "direct_zone_event" if has_direct_effect else ("snapshot_inferred" if has_snapshot_effect else "cast_only")
    elif event.get("kind") == "zone_transfer:CastSpell":
        tier = "confirmed_cast"
        confirmation = "cast_only"
    else:
        tier = "classifier_candidate"
        confirmation = "cast_only"
    # Mode cues: modal spells (Abrade-style) keep mode_text when present; also flag wipe/edict-ish.
    if not mode_text and classification.group == "board_wipe":
        mode_text = "board_wipe"
        mode_confidence = "inferred"
    elif not mode_text and "sacrifice" in " ".join(classification.tags or []).lower():
        mode_text = "edict_or_sacrifice"
        mode_confidence = "inferred"

    refs = [
        {
            "source": "nearby_timeline",
            "entry_index": item.get("entry_index"),
            "kind": item.get("kind"),
            "summary": item.get("summary"),
        }
        for item in effect_events[:8]
    ]
    refs.extend(snapshot_effect["refs"])
    deduped_affected = _dedupe_affected_cards(affected_cards)
    # Prefer entries with names over raw object placeholders.
    def _affected_sort_key(item: dict[str, Any]) -> tuple[int, str]:
        label = str(item.get("card_name") or item.get("name") or "")
        is_placeholder = not label or label.lower().startswith("object ") or label.lower().startswith("card grp ")
        return (1 if is_placeholder else 0, label)

    deduped_affected.sort(key=_affected_sort_key)
    evidence_summary = {
        "confirmation": confirmation,
        "direct_effect_kinds": sorted({str(item.get("kind")) for item in effect_events if item.get("kind")}),
        "snapshot_inferred": has_snapshot_effect,
        "affected_count": len(deduped_affected),
        "target_instance_ids": target_instance_ids,
        "source_countered": source_countered,
        "non_effect": bool(source_countered),
    }
    return {
        "confirmed": confirmed and not source_countered,
        "tier": tier,
        "affected_cards": deduped_affected[:8],
        "target_text": target_text,
        "mode_text": mode_text,
        "mode_confidence": mode_confidence,
        "evidence_summary": evidence_summary,
        "refs": refs,
    }


def _named_affected_from_events(effect_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    named: list[dict[str, Any]] = []
    for item in effect_events:
        name = item.get("card_name")
        if isinstance(name, str) and name.strip() and not name.lower().startswith("object "):
            named.append(
                {
                    "card_name": name.strip(),
                    "card_id": item.get("card_id"),
                    "instance_id": item.get("instance_id"),
                    "kind": item.get("kind"),
                    "evidence": "named_timeline",
                    "confidence": "direct",
                }
            )
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        for key in ("targets", "affected_cards"):
            value = details.get(key)
            if not isinstance(value, list):
                continue
            for target in value:
                if isinstance(target, dict):
                    tname = target.get("card_name") or target.get("name") or target.get("label")
                    if isinstance(tname, str) and tname.strip() and not tname.lower().startswith("object "):
                        named.append(
                            {
                                "card_name": tname.strip(),
                                "kind": item.get("kind"),
                                "evidence": "named_timeline",
                                "confidence": "direct",
                            }
                        )
                elif isinstance(target, str) and target.strip() and not target.lower().startswith("object "):
                    named.append(
                        {
                            "card_name": target.strip(),
                            "kind": item.get("kind"),
                            "evidence": "named_timeline",
                            "confidence": "direct",
                        }
                    )
    return named


def _nearby_timeline_events(
    event: dict[str, Any],
    timeline: list[dict[str, Any]],
    resolved_turn: int | None,
) -> list[dict[str, Any]]:
    entry_index = _int_or_none(event.get("entry_index"))
    nearby: list[dict[str, Any]] = []
    for item in timeline:
        if item is event:
            continue
        delta = _entry_delta(entry_index, item.get("entry_index"))
        if delta < -12 or delta > 26:
            continue
        item_turn = _int_or_none(item.get("turn"))
        if resolved_turn is not None and item_turn is not None and item_turn != resolved_turn:
            continue
        nearby.append(item)
    nearby.sort(key=lambda item: abs(_entry_delta(entry_index, item.get("entry_index"))))
    return nearby


def _snapshot_diff_effect(
    event: dict[str, Any],
    snapshots: list[dict[str, Any]],
    *,
    classification: RemovalClassification,
    resolved_turn: int | None,
    target_instance_ids: list[int],
) -> dict[str, Any]:
    entry = _int_or_none(event.get("entry_index"))
    actor = _int_or_none(event.get("actor_seat"))
    if entry is None or actor is None or not snapshots:
        return {"confirmed": False, "affected_count": 0, "affected_cards": [], "refs": []}
    before = None
    after_candidates: list[dict[str, Any]] = []
    for snapshot in snapshots:
        snapshot_entry = _int_or_none(snapshot.get("entry_index"))
        if snapshot_entry is None:
            continue
        if snapshot_entry <= entry:
            before = snapshot
        elif snapshot_entry > entry:
            if _snapshot_candidate_matches(snapshot, entry, resolved_turn):
                after_candidates.append(snapshot)
            if len(after_candidates) >= 6:
                break
    if before is None or not after_candidates:
        return {"confirmed": False, "affected_count": 0, "affected_cards": [], "refs": []}
    include_actor_cards = classification.group == "board_wipe"
    target_ids = set(target_instance_ids)
    candidates = [
        (
            after,
            _snapshot_removed_cards(
                before,
                after,
                actor=actor,
                include_actor_cards=include_actor_cards,
                target_ids=target_ids,
            ),
        )
        for after in after_candidates
    ]
    after, affected = _select_snapshot_effect_candidate(candidates, target_ids=target_ids, board_wipe=include_actor_cards)
    if after is None:
        return {"confirmed": False, "affected_count": 0, "affected_cards": [], "refs": []}
    refs = []
    if affected:
        refs.append(
            {
                "source": "snapshot_diff",
                "before_entry_index": before.get("entry_index"),
                "after_entry_index": after.get("entry_index"),
                "before_turn": before.get("turn"),
                "after_turn": after.get("turn"),
                "affected_count": len(affected),
                "target_filtered": bool(target_ids),
                "target_instance_ids": sorted(target_ids),
                "included_actor_cards": include_actor_cards,
            }
        )
    return {
        "confirmed": bool(affected),
        "affected_count": len(affected),
        "affected_cards": affected[:12],
        "refs": refs,
    }


def _snapshot_removed_cards(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    actor: int,
    include_actor_cards: bool,
    target_ids: set[int],
) -> list[dict[str, Any]]:
    before_battlefield = _battlefield_cards(before)
    after_battlefield_ids = {card.get("instance_id") for card in _battlefield_cards(after)}
    after_other = _non_battlefield_cards_by_id(after)
    affected: list[dict[str, Any]] = []
    for card in before_battlefield:
        instance_id = card.get("instance_id")
        parsed_instance_id = _int_or_none(instance_id)
        if target_ids and parsed_instance_id not in target_ids:
            continue
        if not include_actor_cards and not target_ids and card.get("controller_seat_id") == actor:
            continue
        if instance_id in after_battlefield_ids:
            continue
        moved_to = after_other.get(instance_id)
        affected.append(
            {
                "instance_id": instance_id,
                "card_id": card.get("card_id"),
                "card_name": card.get("card_name") or card.get("label"),
                "from_zone": "battlefield",
                "to_zone": moved_to.get("zone") if isinstance(moved_to, dict) else "not_on_battlefield",
                "owner_seat_id": card.get("owner_seat_id"),
                "controller_seat_id": card.get("controller_seat_id"),
                "was_tapped": card.get("is_tapped"),
                "power": card.get("power"),
                "toughness": card.get("toughness"),
                "damage_marked": card.get("damage_marked"),
                "before_entry_index": before.get("entry_index"),
                "after_entry_index": after.get("entry_index"),
                "evidence": "snapshot_diff",
                "confidence": "inferred",
            }
        )
    return affected


def _select_snapshot_effect_candidate(
    candidates: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    *,
    target_ids: set[int],
    board_wipe: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    non_empty = [(after, affected) for after, affected in candidates if affected]
    if not non_empty:
        return None, []
    if target_ids:
        non_empty.sort(
            key=lambda item: (
                len({card.get("instance_id") for card in item[1]} & target_ids),
                -abs(_int_or_none(item[0].get("entry_index")) or 0),
            ),
            reverse=True,
        )
        return non_empty[0]
    if board_wipe:
        non_empty.sort(
            key=lambda item: (
                len(item[1]),
                -abs(_int_or_none(item[0].get("entry_index")) or 0),
            ),
            reverse=True,
        )
        return non_empty[0]
    return non_empty[0]


def _snapshot_candidate_matches(snapshot: dict[str, Any], event_entry: int, resolved_turn: int | None) -> bool:
    snapshot_entry = _int_or_none(snapshot.get("entry_index"))
    if snapshot_entry is None:
        return False
    if snapshot_entry - event_entry > 80:
        return False
    snapshot_turn = _int_or_none(snapshot.get("turn"))
    return resolved_turn is None or snapshot_turn is None or snapshot_turn == resolved_turn


def _non_battlefield_cards_by_id(snapshot: dict[str, Any]) -> dict[Any, dict[str, Any]]:
    result: dict[Any, dict[str, Any]] = {}
    for zone in ("graveyards", "exile", "known_hands", "stack"):
        for card in _zone_cards(snapshot, zone):
            instance_id = card.get("instance_id")
            if instance_id is None:
                continue
            result[instance_id] = card
    return result


def _extract_deck_appearances(
    cards: dict[str, CardAggregate],
    deck_rows: list[dict[str, Any]],
    classifier: RemovalClassifier,
    run_id: str,
    detail: dict[str, Any],
    *,
    source: str,
    import_id: str,
    game_index: int,
    match_id: str,
) -> None:
    game = detail.get("game") or {}
    deck_name = "Local player deck"
    for item in detail.get("deck") or []:
        if not isinstance(item, dict):
            continue
        card = classifier.card_from_payload(item)
        classification = classifier.classify_card(card)
        if card is None or not classification.included:
            continue
        card = _canonical_card(card)
        copies = _int_or_none(item.get("count")) or 1
        aggregate = _ensure_card(cards, card, classification)
        aggregate.add_deck_appearance(source, deck_name, copies)
        deck_rows.append(
            _deck_row(
                run_id,
                card.card_key,
                source,
                deck_name,
                None,
                copies,
                import_id=import_id,
                game_index=game_index,
                match_id=match_id,
                result=game.get("result"),
            )
        )


def _extract_untapped_deck_appearances(
    cards: dict[str, CardAggregate],
    deck_rows: list[dict[str, Any]],
    classifier: RemovalClassifier,
    run_id: str,
    artifact: dict[str, Any],
    stored_game: StoredGame,
) -> None:
    parsed = artifact.get("parsed_payload") or {}
    for deck_payload in parsed.get("decks") or []:
        deck = deck_payload.get("deck") if isinstance(deck_payload, dict) else None
        if not isinstance(deck, dict):
            continue
        deck_name = str(deck.get("name") or "Untapped replay deck")
        counts = Counter(_int_or_none(card_id) for card_id in deck.get("mainDeck") or [])
        for arena_id, copies in counts.items():
            if arena_id is None:
                continue
            card = classifier.card_from_payload({"arena_id": arena_id})
            classification = classifier.classify_card(card)
            if card is None or not classification.included:
                continue
            card = _canonical_card(card)
            aggregate = _ensure_card(cards, card, classification)
            aggregate.add_deck_appearance("untapped_replay_deck", deck_name, copies)
            deck_rows.append(
                _deck_row(
                    run_id,
                    card.card_key,
                    "untapped_replay_deck",
                    deck_name,
                    None,
                    copies,
                    import_id=stored_game.import_id,
                    game_index=stored_game.game_index,
                    match_id=stored_game.match_id,
                    artifact_id=artifact.get("artifact_id"),
                )
            )


def _extract_meta_cards(
    cards: dict[str, CardAggregate],
    meta_rows: list[dict[str, Any]],
    deck_rows: list[dict[str, Any]],
    classifier: RemovalClassifier,
    run_id: str,
    snapshot: dict[str, Any],
) -> None:
    decklists = [deck for deck in snapshot.get("decklists") or [] if isinstance(deck, dict)]
    total_weight = sum(_deck_weight(deck) for deck in decklists) or float(len(decklists) or 1)
    snapshot_id = str(snapshot.get("snapshot_id") or "")
    for deck in decklists:
        deck_name = str(deck.get("name") or deck.get("deck_name") or deck.get("archetype") or "Untapped meta deck")
        archetype = str(deck.get("archetype") or deck_name)
        weight = _deck_weight(deck)
        seen_in_deck: set[str] = set()
        for item in deck.get("cards") or []:
            if not isinstance(item, dict):
                continue
            card = classifier.card_from_payload(item)
            classification = classifier.classify_card(card)
            if card is None or not classification.included:
                continue
            card = _canonical_card(card)
            copies = _int_or_none(item.get("count") or item.get("quantity")) or 1
            aggregate = _ensure_card(cards, card, classification)
            weighted = (weight * copies) / total_weight if total_weight else 0.0
            presence_weight = weight / total_weight if card.card_key not in seen_in_deck and total_weight else 0.0
            seen_in_deck.add(card.card_key)
            aggregate.add_meta(deck_name, archetype, copies, weighted, presence_weight)
            aggregate.add_deck_appearance("untapped_meta", deck_name, copies)
            meta_rows.append(
                {
                    "run_id": run_id,
                    "card_key": card.card_key,
                    "snapshot_id": snapshot_id,
                    "deck_name": deck_name,
                    "archetype": archetype,
                    "copies": copies,
                    "matches": weight,
                    "weighted_exposure": weighted,
                    "presence_weight": presence_weight,
                    "rank_scope_note": (snapshot.get("summary") or {}).get("rank_scope_note"),
                    "meta_captured_at": snapshot.get("captured_at"),
                }
            )
            deck_rows.append(
                _deck_row(
                    run_id,
                    card.card_key,
                    "untapped_meta",
                    deck_name,
                    archetype,
                    copies,
                    snapshot_id=snapshot_id,
                )
            )


def _ensure_card(
    cards: dict[str, CardAggregate],
    card: RemovalCard,
    classification: RemovalClassification,
) -> CardAggregate:
    aggregate = cards.get(card.card_key)
    if aggregate is None:
        aggregate = CardAggregate(card=card, classification=classification)
        cards[card.card_key] = aggregate
    else:
        aggregate.card = _preferred_card_metadata(aggregate.card, card)
        aggregate.classification = _preferred_classification(aggregate.classification, classification)
    return aggregate


def _canonical_card(card: RemovalCard) -> RemovalCard:
    key = _canonical_card_key(card)
    if card.card_key == key:
        return card
    return RemovalCard(
        card_key=key,
        name=card.name,
        arena_id=card.arena_id,
        type_line=card.type_line,
        oracle_text=card.oracle_text,
        mana_cost=card.mana_cost,
        mana_value=card.mana_value,
        colors=card.colors,
        legalities=card.legalities,
        scryfall_id=card.scryfall_id,
        scryfall_oracle_id=card.scryfall_oracle_id,
        set_code=card.set_code,
        collector_number=card.collector_number,
    )


def _canonical_card_key(card: RemovalCard) -> str:
    if card.scryfall_oracle_id:
        return f"oracle:{card.scryfall_oracle_id}"
    token = re.sub(r"[^a-z0-9]+", "-", _normalize_card_name(card.name))
    return f"card:{token.strip('-') or 'unknown'}"


def _normalize_card_name(value: str | None) -> str:
    text = (value or "").lower()
    text = text.replace("â€™", "'")
    return re.sub(r"\s+", " ", text).strip()


def _preferred_card_metadata(current: RemovalCard, candidate: RemovalCard) -> RemovalCard:
    if _metadata_score(candidate) <= _metadata_score(current):
        return current
    return candidate


def _metadata_score(card: RemovalCard) -> int:
    score = 0
    for value in (
        card.type_line,
        card.oracle_text,
        card.mana_cost,
        card.mana_value,
        card.scryfall_id,
        card.scryfall_oracle_id,
        card.set_code,
        card.collector_number,
    ):
        if value not in (None, "", ()):
            score += 1
    score += len(card.colors or ())
    score += len(card.legalities or {})
    return score


def _preferred_classification(
    current: RemovalClassification,
    candidate: RemovalClassification,
) -> RemovalClassification:
    rank = {"low": 0, "medium": 1, "high": 2, "curated": 3}
    if rank.get(candidate.confidence, 0) <= rank.get(current.confidence, 0):
        return current
    return candidate


def _card_payload(
    card: dict[str, Any],
    aggregate: dict[str, Any],
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if stats is None:
        stats = {
            "uses": int(aggregate.get("local_uses") or 0) + int(aggregate.get("replay_uses") or 0),
            "confirmed_effects": int(aggregate.get("confirmed_effects") or 0),
            "likely_uses": int(aggregate.get("likely_uses") or 0),
            "player_uses": int(aggregate.get("player_uses") or 0),
            "opponent_uses": int(aggregate.get("opponent_uses") or 0),
            "avg_turn": aggregate.get("avg_turn"),
            "first_turn": aggregate.get("first_turn"),
            "last_turn": aggregate.get("first_turn"),
            "turn_histogram": [],
            "evidence_tiers": aggregate.get("evidence_tiers") or {},
            "source_counts": aggregate.get("source_counts") or {},
            "recent_events": aggregate.get("recent_events") or [],
        }
    first_turn = _int_or_none(stats.get("first_turn"))
    last_turn = _int_or_none(stats.get("last_turn"))
    mana_cost = _display_mana_cost(card.get("mana_cost"))
    mana_value = _display_mana_value(card.get("mana_value"), mana_cost)
    first_respect_turn = _first_respect_turn(mana_value, first_turn)
    return {
        "card_key": card.get("card_key"),
        "name": card.get("name"),
        "group": _display_group_key(card.get("group_key")),
        "category": card.get("category"),
        "mana_cost": mana_cost,
        "mana_value": mana_value,
        "type_line": card.get("type_line"),
        "oracle_text": _display_mana_cost(card.get("oracle_text")),
        "colors": _loads_list(card.get("colors_json")),
        "tags": _loads_list(card.get("tags_json")),
        "confidence": card.get("confidence"),
        "playaround": card.get("playaround"),
        "scryfall_id": card.get("scryfall_id"),
        "scryfall_oracle_id": card.get("scryfall_oracle_id"),
        "legalities": _loads_dict(card.get("legalities_json")),
        "metadata_quality": _metadata_quality_payload(card),
        "uses": int(stats.get("uses") or 0),
        "confirmed_effects": int(stats.get("confirmed_effects") or 0),
        "likely_uses": int(stats.get("likely_uses") or 0),
        "player_uses": int(stats.get("player_uses") or 0),
        "opponent_uses": int(stats.get("opponent_uses") or 0),
        "avg_turn": stats.get("avg_turn"),
        "first_turn": first_turn,
        "last_turn": last_turn,
        "observed_turn_range": _turn_range_payload(first_turn, last_turn),
        "first_respect_turn": first_respect_turn,
        "turn_histogram": stats.get("turn_histogram") or [],
        "evidence_tiers": stats.get("evidence_tiers") or {},
        "source_breakdown": stats.get("source_counts") or {},
        "meta_deck_count": int(aggregate.get("meta_deck_count") or 0),
        "meta_archetype_count": int(aggregate.get("meta_archetype_count") or 0),
        "meta_weighted_exposure": float(aggregate.get("meta_weighted_exposure") or 0),
        "meta_presence_weight": float(aggregate.get("meta_presence_weight") or 0),
        "top_meta_archetypes": aggregate.get("top_meta_archetypes") or [],
        "top_meta_decks": aggregate.get("top_meta_decks") or [],
        # Keep list payloads lean; full event history is available via card detail.
        "recent_events": (stats.get("recent_events") or [])[:6],
        # Had-access (deck/meta presence) vs actual casts — additive backend fields.
        "had_access": aggregate.get("had_access") or {
            "deck_appearance_copies": 0,
            "meta_copies": 0,
            "total": 0,
        },
        "cast": aggregate.get("cast") or {
            "local_uses": int(aggregate.get("local_uses") or 0),
            "replay_uses": int(aggregate.get("replay_uses") or 0),
            "total": int(aggregate.get("local_uses") or 0) + int(aggregate.get("replay_uses") or 0),
        },
        "diagnostics": {
            "aggregate_source_breakdown": aggregate.get("source_counts") or {},
        },
    }


def _metadata_quality_payload(card: dict[str, Any]) -> dict[str, Any]:
    legalities = _loads_dict(card.get("legalities_json"))
    return {
        "has_scryfall_id": bool(card.get("scryfall_id")),
        "has_scryfall_oracle_id": bool(card.get("scryfall_oracle_id")),
        "has_legalities": bool(legalities),
        "canonical_key_source": "scryfall_oracle_id" if str(card.get("card_key") or "").startswith("oracle:") else "normalized_name",
    }


def _attach_threat_scores(cards: list[dict[str, Any]]) -> None:
    max_opponent = max((int(card.get("opponent_uses") or 0) for card in cards), default=0)
    max_meta = max((int(card.get("meta_deck_count") or 0) for card in cards), default=0)
    for card in cards:
        opponent_score = (int(card.get("opponent_uses") or 0) / max_opponent) if max_opponent else 0.0
        meta_score = (int(card.get("meta_deck_count") or 0) / max_meta) if max_meta else 0.0
        timing_score = _timing_pressure_score(card)
        combined = (meta_score * 0.55) + (opponent_score * 0.35) + (timing_score * 0.10)
        card["observed_score"] = round(opponent_score, 4)
        card["meta_score"] = round(meta_score, 4)
        card["timing_pressure_score"] = round(timing_score, 4)
        card["combined_threat_score"] = round(combined * 100, 2)


def _score_mode(value: str | None) -> str:
    normalized = str(value or "plays").strip().lower()
    return normalized if normalized in {"plays", "decks", "combined", "weighted_exposure"} else "plays"


def _sort_cards_for_mode(cards: list[dict[str, Any]], mode: str) -> None:
    cards.sort(key=lambda item: str(item.get("name") or "").lower())
    cards.sort(key=lambda item: _card_sort_key(item, mode), reverse=True)


def _card_sort_key(card: dict[str, Any], mode: str) -> tuple[float, ...]:
    if mode == "decks":
        return (
            float(card.get("meta_deck_count") or 0),
            float(card.get("meta_weighted_exposure") or 0),
            float(card.get("meta_archetype_count") or 0),
            float(card.get("uses") or 0),
        )
    if mode == "weighted_exposure":
        return (
            float(card.get("meta_weighted_exposure") or 0),
            float(card.get("meta_deck_count") or 0),
            float(card.get("uses") or 0),
        )
    if mode == "combined":
        return (
            float(card.get("combined_threat_score") or 0),
            float(card.get("meta_deck_count") or 0),
            float(card.get("opponent_uses") or 0),
        )
    return (
        float(card.get("uses") or 0),
        float(card.get("confirmed_effects") or 0),
        float(card.get("meta_deck_count") or 0),
        float(card.get("meta_weighted_exposure") or 0),
    )


def _attach_meta_trends(cards: list[dict[str, Any]], snapshots: list[dict[str, Any]]) -> None:
    if not cards:
        return
    normalized_to_keys: dict[str, list[str]] = defaultdict(list)
    for card in cards:
        normalized_to_keys[_normalize_card_name(card.get("name"))].append(str(card.get("card_key")))
    trend_rows: dict[str, list[dict[str, Any]]] = {str(card.get("card_key")): [] for card in cards}
    for snapshot in snapshots:
        decklists = [deck for deck in snapshot.get("decklists") or [] if isinstance(deck, dict)]
        total_weight = sum(_deck_weight(deck) for deck in decklists) or float(len(decklists) or 1)
        per_card: dict[str, dict[str, Any]] = {
            key: {
                "snapshot_id": snapshot.get("snapshot_id"),
                "captured_at": snapshot.get("captured_at"),
                "deck_variant_count": 0,
                "archetype_count": 0,
                "weighted_exposure": 0.0,
                "presence_weight": 0.0,
            }
            for key in trend_rows
        }
        archetypes_by_key: dict[str, set[str]] = {key: set() for key in trend_rows}
        for deck in decklists:
            deck_weight = _deck_weight(deck)
            archetype = str(deck.get("archetype") or deck.get("name") or "").strip()
            seen_in_deck: set[str] = set()
            for item in deck.get("cards") or []:
                if not isinstance(item, dict):
                    continue
                keys = normalized_to_keys.get(_normalize_card_name(_meta_card_item_name(item))) or []
                if not keys:
                    continue
                copies = _int_or_none(item.get("count") or item.get("quantity")) or 1
                for key in keys:
                    row = per_card[key]
                    row["weighted_exposure"] += (deck_weight * copies) / total_weight if total_weight else 0.0
                    if key not in seen_in_deck:
                        row["deck_variant_count"] += 1
                        row["presence_weight"] += deck_weight / total_weight if total_weight else 0.0
                        seen_in_deck.add(key)
                    if archetype:
                        archetypes_by_key[key].add(archetype)
        for key, row in per_card.items():
            row["archetype_count"] = len(archetypes_by_key[key])
            row["weighted_exposure"] = round(float(row["weighted_exposure"] or 0), 4)
            row["presence_weight"] = round(float(row["presence_weight"] or 0), 4)
            trend_rows[key].append(row)
    for card in cards:
        rows = trend_rows.get(str(card.get("card_key")), [])
        seen_rows = [row for row in rows if int(row.get("deck_variant_count") or 0) > 0]
        card["meta_trend"] = {
            "snapshot_count": len(rows),
            "snapshots_seen": len(seen_rows),
            "latest_seen": bool(rows and int(rows[0].get("deck_variant_count") or 0) > 0),
            "last_seen_at": seen_rows[0].get("captured_at") if seen_rows else None,
            "snapshots": rows,
        }


def _meta_card_item_name(item: dict[str, Any]) -> str | None:
    value = item.get("name") or item.get("card_name") or item.get("cardName") or item.get("title") or item.get("label")
    return str(value) if value is not None else None


def _display_group_key(group: Any) -> str:
    value = str(group or "unknown")
    if value == "narrow_answer":
        return "spot_removal"
    return value


def _timing_pressure_score(card: dict[str, Any]) -> float:
    turn = _int_or_none(card.get("first_respect_turn"))
    if turn is None:
        return 0.0
    bounded = max(1, min(10, turn))
    return (11 - bounded) / 10


def _threat_bar_payload(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "card_key": card.get("card_key"),
        "name": card.get("name"),
        "mana_cost": card.get("mana_cost"),
        "mana_value": card.get("mana_value"),
        "category": card.get("category"),
        "group": card.get("group"),
        "opponent_uses": card.get("opponent_uses"),
        "meta_deck_count": card.get("meta_deck_count"),
        "meta_weighted_exposure": card.get("meta_weighted_exposure"),
        "meta_presence_weight": card.get("meta_presence_weight"),
        "meta_trend": card.get("meta_trend"),
        "combined_threat_score": card.get("combined_threat_score"),
        "timing_pressure_score": card.get("timing_pressure_score"),
        "first_respect_turn": card.get("first_respect_turn"),
        "observed_turn_range": card.get("observed_turn_range"),
        "turn_histogram": card.get("turn_histogram"),
        "source_breakdown": card.get("source_breakdown"),
        "metadata_quality": card.get("metadata_quality"),
        "top_archetypes": card.get("top_meta_archetypes"),
        "evidence_sources": _evidence_sources(card),
    }


def _top_archetypes(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counter: Counter[str] = Counter()
    exposure: Counter[str] = Counter()
    for card in cards:
        for row in card.get("top_meta_archetypes") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            count = int(row.get("count") or 1)
            counter[name] += count
            exposure[name] += float(card.get("meta_weighted_exposure") or 0)
    return [
        {"name": name, "count": counter[name], "meta_weighted_exposure": round(exposure[name], 4)}
        for name, _count in exposure.most_common(30)
    ]


def _evidence_sources(card: dict[str, Any]) -> list[str]:
    sources: list[str] = []
    if int(card.get("meta_deck_count") or 0) > 0:
        sources.append("Meta")
    if int(card.get("opponent_uses") or 0) > 0:
        sources.append("Opponent")
    source_breakdown = card.get("source_breakdown") or {}
    if int(source_breakdown.get("untapped_replay") or 0) > 0 or int(source_breakdown.get("mixed") or 0) > 0:
        sources.append("Replay")
    if not sources and card.get("first_respect_turn") is not None:
        sources.append("Heuristic")
    return sources


def _first_respect_turn(mana_value: int | None, observed_first_turn: int | None) -> int | None:
    candidates = [value for value in (mana_value, observed_first_turn) if value is not None and value > 0]
    if not candidates:
        return None
    return min(candidates)


def _display_mana_cost(value: Any) -> Any:
    if not value:
        return value
    text = str(value)

    def replace_braced(match: re.Match[str]) -> str:
        content = match.group(1)
        parts = [
            item.group(1) or item.group(2)
            for item in re.finditer(r"o\(([^)]*)\)|o([A-Z0-9/]+)", content)
        ]
        if parts:
            return "".join(f"{{{part}}}" for part in parts)
        if content.startswith("o"):
            cleaned = content[1:]
            if cleaned.startswith("(") and cleaned.endswith(")"):
                cleaned = cleaned[1:-1]
            return f"{{{cleaned}}}"
        return match.group(0)

    normalized = re.sub(r"\{([^{}]+)\}", replace_braced, text)
    return re.sub(
        r"o\(([^)]*)\)|o([A-Z0-9/]+)",
        lambda match: f"{{{match.group(1) or match.group(2)}}}",
        normalized,
    )


def _display_mana_value(value: Any, mana_cost: Any = None) -> int | None:
    parsed = _int_or_none(value)
    if parsed is not None:
        return parsed
    if not mana_cost:
        return None
    total = 0
    found = False
    for symbol in re.findall(r"\{([^{}]+)\}", str(mana_cost)):
        clean = symbol.upper().strip()
        if not clean or clean in {"X", "Y", "Z", "T", "Q"}:
            found = True
            continue
        if clean.isdigit():
            total += int(clean)
            found = True
            continue
        if "/" in clean:
            first = clean.split("/", 1)[0]
            total += int(first) if first.isdigit() else 1
            found = True
            continue
        if re.fullmatch(r"[WUBRGCSP]", clean):
            total += 1
            found = True
    return total if found else None


def _turn_range_payload(first_turn: int | None, last_turn: int | None) -> dict[str, Any] | None:
    if first_turn is None and last_turn is None:
        return None
    if first_turn is None:
        first_turn = last_turn
    if last_turn is None:
        last_turn = first_turn
    label = f"T{first_turn}" if first_turn == last_turn else f"T{first_turn}-T{last_turn}"
    return {"first": first_turn, "last": last_turn, "label": label}


def _stored_event_payload(event: dict[str, Any]) -> dict[str, Any]:
    return {
        **event,
        "effect_confirmed": bool(event.get("effect_confirmed")),
        "affected_cards": _loads_list(event.get("affected_cards_json")),
        "source_refs": _loads_list(event.get("source_refs_json")),
        "details": _loads_dict(event.get("details_json")),
    }


def _stored_meta_payload(row: dict[str, Any]) -> dict[str, Any]:
    return dict(row)


def _stored_deck_payload(row: dict[str, Any]) -> dict[str, Any]:
    return dict(row)


def _deck_row(
    run_id: str,
    card_key: str,
    source: str,
    deck_name: str,
    archetype: str | None,
    copies: int,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "appearance_id": f"rdeck_{secrets.token_hex(10)}",
        "run_id": run_id,
        "card_key": card_key,
        "source": source,
        "deck_name": deck_name,
        "archetype": archetype,
        "copies": copies,
        "import_id": extra.get("import_id"),
        "game_index": extra.get("game_index"),
        "match_id": extra.get("match_id"),
        "result": extra.get("result"),
        "artifact_id": extra.get("artifact_id"),
        "snapshot_id": extra.get("snapshot_id"),
    }


def _event_stats_by_card(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = defaultdict(_empty_event_stats)
    for event in events:
        card_key = event.get("card_key")
        if not card_key:
            continue
        row = stats[str(card_key)]
        row["uses"] += 1
        source = str(event.get("source") or "local")
        row["source_counts"][source] += 1
        if len(row["recent_events"]) < 6:
            row["recent_events"].append(_event_preview(event))
        if event.get("effect_confirmed"):
            row["confirmed_effects"] += 1
            row["evidence_tiers"]["confirmed_effect"] += 1
        else:
            row["likely_uses"] += 1
            row["evidence_tiers"][str(event.get("evidence_tier") or "confirmed_cast")] += 1
        actor = event.get("actor")
        if actor == "player":
            row["player_uses"] += 1
        elif actor == "opponent":
            row["opponent_uses"] += 1
        turn = _int_or_none(event.get("turn"))
        if turn is not None:
            row["_turn_total"] += turn
            row["_turn_count"] += 1
            row["first_turn"] = turn if row["first_turn"] is None else min(row["first_turn"], turn)
            row["last_turn"] = turn if row["last_turn"] is None else max(row["last_turn"], turn)
            row["turn_histogram"][turn] += 1
            row["avg_turn"] = row["_turn_total"] / row["_turn_count"]
    return {
        key: {
            **value,
            "evidence_tiers": dict(value["evidence_tiers"]),
            "source_counts": dict(value["source_counts"]),
            "recent_events": value["recent_events"],
            "turn_histogram": [
                {"turn": turn, "uses": count}
                for turn, count in sorted(value["turn_histogram"].items())
            ],
        }
        for key, value in stats.items()
    }


def _empty_event_stats() -> dict[str, Any]:
    return {
        "uses": 0,
        "confirmed_effects": 0,
        "likely_uses": 0,
        "player_uses": 0,
        "opponent_uses": 0,
        "avg_turn": None,
        "first_turn": None,
        "last_turn": None,
        "turn_histogram": Counter(),
        "evidence_tiers": Counter(),
        "source_counts": Counter(),
        "recent_events": [],
        "_turn_total": 0,
        "_turn_count": 0,
    }


def _event_matches(event: dict[str, Any], *, source: str, actor: str, result: str) -> bool:
    if source != "all" and event.get("source") not in (source, "mixed"):
        return False
    if actor != "all" and event.get("actor") != actor:
        return False
    if result != "all" and event.get("result") != result:
        return False
    return True


def _confidence_matches(value: str, requested: str) -> bool:
    if requested == "all":
        return True
    order = {"low": 1, "medium": 2, "high": 3, "curated": 3}
    score = order.get(value, 1)
    if requested == "high":
        return score >= 3
    if requested == "medium":
        return score >= 2
    if requested == "needs_review":
        return score <= 1
    return True


def _run_warnings(run: dict[str, Any] | None) -> list[str]:
    if not run:
        return ["Removal analytics have not been built yet."]
    return _loads_list(run.get("warnings_json"))


def _event_confidence(classification: RemovalClassification, effect: dict[str, Any]) -> str:
    if effect.get("confirmed"):
        if (effect.get("evidence_summary") or {}).get("confirmation") == "snapshot_inferred":
            return "medium"
        return "high"
    if classification.confidence in {"curated", "high"}:
        return "medium"
    return classification.confidence or "low"


def _actor_label(actor_seat: Any, game: dict[str, Any]) -> str:
    seat = _int_or_none(actor_seat)
    if seat is not None and seat == game.get("player_seat_id"):
        return "player"
    if seat is not None and seat == game.get("opponent_seat_id"):
        return "opponent"
    return "unknown"


def _source_spell_was_countered(name: str, event: dict[str, Any], nearby: list[dict[str, Any]]) -> bool:
    lowered = name.lower()
    for item in nearby:
        if item.get("kind") != "zone_transfer:Countered":
            continue
        if str(item.get("card_name") or "").lower() == lowered:
            return True
        if lowered and lowered in str(item.get("summary") or "").lower():
            return True
    return False


def _affected_card_payload(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "card_name": event.get("card_name"),
        "summary": event.get("summary"),
        "from_zone": event.get("from_zone"),
        "to_zone": event.get("to_zone"),
        "entry_index": event.get("entry_index"),
        "kind": event.get("kind"),
        "evidence": "direct_zone_event",
        "confidence": "direct",
    }


def _dedupe_affected_cards(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = (item.get("instance_id"), item.get("card_name"), item.get("entry_index"), item.get("kind"))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _target_text(nearby: list[dict[str, Any]]) -> str | None:
    for item in nearby:
        if item.get("kind") not in {"targeting", "target_options", "player_choice"}:
            continue
        details = item.get("details")
        if isinstance(details, dict):
            for key in ("selected_targets", "targets", "target_groups", "choices"):
                text = _target_detail_text(details.get(key))
                if text:
                    return text
        summary = item.get("summary")
        if isinstance(summary, str) and ("target" in summary.lower() or "selected" in summary.lower()):
            return summary
    return None


def _target_detail_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, dict):
        labels: list[str] = []
        for key in ("selected_targets", "selectedTargets", "targets", "legal_targets", "legalTargets", "cards", "objects"):
            nested = _target_detail_text(value.get(key))
            if nested:
                labels.append(nested)
        for key in ("card_name", "name", "label", "summary"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                labels.append(text.strip())
        return "; ".join(_unique(labels)) or None
    if isinstance(value, list):
        labels = [_target_detail_text(item) for item in value]
        return "; ".join(_unique(label for label in labels if label)) or None
    return None


def _target_instance_ids(nearby: list[dict[str, Any]]) -> list[int]:
    ids: list[int] = []
    for item in nearby:
        if item.get("kind") not in {"targeting", "target_options", "player_choice"}:
            continue
        details = item.get("details")
        if not isinstance(details, dict):
            continue
        for key in ("selected_targets", "targets", "target_groups", "choices"):
            ids.extend(_target_detail_instance_ids(details.get(key)))
    return [int(value) for value in _unique(ids)]


def _target_detail_instance_ids(value: Any) -> list[int]:
    ids: list[int] = []
    if value is None or isinstance(value, (str, bool)):
        return ids
    if isinstance(value, int):
        return []
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = re.sub(r"[^a-z0-9]+", "", str(key).lower())
            if normalized in {
                "instanceid",
                "targetinstanceid",
                "objectinstanceid",
                "battleinstanceid",
                "planeswalkerinstanceid",
            }:
                parsed = _int_or_none(child)
                if parsed is not None:
                    ids.append(parsed)
                continue
            ids.extend(_target_detail_instance_ids(child))
        return ids
    if isinstance(value, list):
        for item in value:
            ids.extend(_target_detail_instance_ids(item))
    return ids


def _unique(values: Iterable[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = str(value)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _mode_text(
    event: dict[str, Any],
    nearby: list[dict[str, Any]],
    classification: RemovalClassification,
) -> tuple[str | None, str]:
    if not classification.modal:
        return None, "not_modal"
    for item in [event, *nearby[:12]]:
        details = item.get("details")
        if not isinstance(details, dict):
            continue
        for key in ("selected_modes", "selected_mode", "mode", "costs", "choices"):
            value = details.get(key)
            if value:
                return _compact_json(value), "logged"
    return None, "unknown"


def _battlefield_cards(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    battlefield = snapshot.get("battlefield")
    if isinstance(battlefield, dict):
        for group in battlefield.values():
            if isinstance(group, list):
                cards.extend(item for item in group if isinstance(item, dict))
    return cards


def _zone_cards(snapshot: dict[str, Any], zone: str) -> list[dict[str, Any]]:
    payload = snapshot.get(zone)
    cards: list[dict[str, Any]] = []
    if isinstance(payload, list):
        cards.extend(item for item in payload if isinstance(item, dict))
    elif isinstance(payload, dict):
        for group in payload.values():
            if isinstance(group, list):
                cards.extend(item for item in group if isinstance(item, dict))
    return cards


def _entry_delta(base: int | None, value: Any) -> int:
    current = _int_or_none(value)
    if base is None or current is None:
        return 10_000
    return current - base


def _deck_weight(deck: dict[str, Any]) -> float:
    for key in ("matches", "match_count", "games", "game_count"):
        value = _float_or_none(deck.get(key))
        if value is not None and value > 0:
            return value
    return 1.0


def _event_preview(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": event.get("source"),
        "import_id": event.get("import_id"),
        "game_index": event.get("game_index"),
        "match_id": event.get("match_id"),
        "turn": event.get("turn"),
        "actor": event.get("actor"),
        "summary": event.get("summary"),
        "evidence_tier": event.get("evidence_tier"),
        "confidence": event.get("confidence"),
        "effect_confirmed": bool(event.get("effect_confirmed")),
        "mode_text": event.get("mode_text"),
        "mode_confidence": event.get("mode_confidence"),
        "target_text": event.get("target_text"),
        "affected_cards": _loads_list(event.get("affected_cards_json")) if "affected_cards_json" in event else event.get("affected_cards"),
        "source_refs": _loads_list(event.get("source_refs_json")) if "source_refs_json" in event else event.get("source_refs"),
    }


def _loads_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value:
        return {}
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _loads_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if not isinstance(value, str) or not value:
        return []
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        return []
    return payload if isinstance(payload, list) else []


def _compact_json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True)
    except TypeError:
        return str(value)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
