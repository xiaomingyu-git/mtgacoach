from __future__ import annotations

import hashlib
import html
import json
import math
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlparse
from mtga_replay_coach.storage import ReviewStore

FetchText = Callable[[str], str]

DEFAULT_META_SOURCE = {
    "source_name": "Untapped",
    "source_url": "https://mtga.untapped.gg/constructed/standard/decks?rank=PLATINUM_TO_MYTHIC&tab=bo1",
    "format": "standard_bo1",
}

UNTAPPED_API_BASE = "https://api.mtga.untapped.gg/api/v1"

UNTAPPED_MTGJSON_BASE = "https://mtgajson.untapped.gg/v1/latest"

UNTAPPED_PUBLIC_RANK_SCOPE = "BRONZE_TO_PLATINUM"

UNTAPPED_REQUESTED_RANK_SCOPE = "PLATINUM_TO_MYTHIC"

UNTAPPED_MAX_PACKET_ARCHETYPES = 30

UNTAPPED_MAX_PACKET_DECKS = 30

META_SNAPSHOT_SCHEMA_VERSION = "untapped_public_meta_v2"

UNTAPPED_SHELL_NAME_MARKERS = {
    "#",
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "7",
    "8",
    "about us",
    "archetypes",
    "back to top",
    "card data",
    "choose language",
    "constructed",
    "create account",
    "decks",
    "download",
    "draftsmith",
    "example data",
    "featured decks",
    "leaderboards",
    "limited",
    "log in",
    "magic",
    "meta",
    "mtg arena",
    "premium",
    "premium feature",
    "search",
    "standard",
    "standard meta",
    "subscribe now",
    "tier list",
    "trophy decks",
    "untapped.gg",
}

class KnowledgeError(RuntimeError):
    pass

def refresh_default_meta_snapshot(
    store: ReviewStore,
    fetch_text: FetchText | None = None,
    ttl_hours: int = 24,
) -> dict[str, Any]:
    if fetch_text is None:
        summary, decklists = fetch_untapped_standard_bo1_meta()
    else:
        text = fetch_text(DEFAULT_META_SOURCE["source_url"])
        summary, decklists = parse_meta_snapshot_text(
            text,
            source_name=DEFAULT_META_SOURCE["source_name"],
            source_url=DEFAULT_META_SOURCE["source_url"],
            format_name=DEFAULT_META_SOURCE["format"],
        )
    if not decklists:
        raise KnowledgeError(
            _meta_parse_error_message(
                "Meta source did not contain any recognizable decklists.",
                summary.get("parse_diagnostics"),
            )
        )
    snapshot = save_meta_snapshot(
        store,
        summary=summary,
        decklists=decklists,
        source_name=DEFAULT_META_SOURCE["source_name"],
        source_url=DEFAULT_META_SOURCE["source_url"],
        format_name=DEFAULT_META_SOURCE["format"],
        ttl_hours=ttl_hours,
    )
    quality = meta_snapshot_quality(snapshot)
    if not quality.get("usable"):
        errors = "; ".join(str(error) for error in quality.get("errors") or [])
        raise KnowledgeError(f"Downloaded Untapped meta snapshot was not usable. {errors}")
    return snapshot

def fetch_untapped_standard_bo1_meta(
    fetch_text: FetchText | None = None,
    max_archetypes: int = UNTAPPED_MAX_PACKET_ARCHETYPES,
    max_decks: int = UNTAPPED_MAX_PACKET_DECKS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    fetch = fetch_text
    periods = _fetch_json_url(fetch, f"{UNTAPPED_API_BASE}/meta-periods/active")
    if not isinstance(periods, list):
        raise KnowledgeError("Untapped meta periods response was not a list.")
    period = _select_untapped_standard_bo1_period(periods)
    rank_scope_used = UNTAPPED_PUBLIC_RANK_SCOPE
    query = urlencode(
        {
            "MetaPeriodId": period["id"],
            "RankingClassScopeFilter": rank_scope_used,
        }
    )
    archetype_rows = _fetch_json_url(
        fetch,
        f"{UNTAPPED_API_BASE}/analytics/query/"
        f"archetypes_by_event_scope_and_rank_v2/free?{query}",
    )
    deck_rows = _fetch_json_url(
        fetch,
        f"{UNTAPPED_API_BASE}/analytics/query/"
        f"decks_by_event_scope_and_rank_v2/free?{query}",
    )
    tags = _fetch_json_url(fetch, f"{UNTAPPED_API_BASE}/tags")
    title_cards = _fetch_untapped_title_card_map(fetch)
    if not isinstance(archetype_rows, list) or not isinstance(deck_rows, list):
        raise KnowledgeError("Untapped analytics response did not contain deck and archetype lists.")
    tag_map = _untapped_tag_map(tags)
    archetypes = _normalize_untapped_archetypes(
        archetype_rows,
        tag_map,
        min_matches=int(period.get("MIN_MATCHES_FOR_STATS") or 100),
        title_cards=title_cards,
    )
    total_archetype_matches = sum(archetype.get("matches") or 0 for archetype in archetypes)
    decklists = _normalize_untapped_decks(
        deck_rows,
        archetypes,
        title_cards,
        rank_scope_used=rank_scope_used,
        limit=max_decks,
    )
    total_deck_matches = sum(
        (_aggregate_untapped_short_stats(row.get("rs")) or {}).get("matches") or 0
        for row in deck_rows
        if isinstance(row, dict)
    )
    top_archetypes = [
        _untapped_archetype_packet_summary(archetype, index + 1, total_archetype_matches)
        for index, archetype in enumerate(archetypes[:max_archetypes])
    ]
    top_deck_variants = [
        _untapped_deck_packet_summary(deck, index + 1, total_deck_matches)
        for index, deck in enumerate(decklists[:max_decks])
    ]
    summary = {
        "schema_version": META_SNAPSHOT_SCHEMA_VERSION,
        "source_name": DEFAULT_META_SOURCE["source_name"],
        "source_url": DEFAULT_META_SOURCE["source_url"],
        "format": DEFAULT_META_SOURCE["format"],
        "source_version": f"untapped-period-{period.get('id')}",
        "meta_period": {
            "id": period.get("id"),
            "description": period.get("description"),
            "event_name": period.get("event_name"),
            "start_ts": period.get("start_ts"),
            "end_ts": period.get("end_ts"),
            "new_sets": period.get("new_sets") or [],
            "legal_sets": period.get("legal_sets") or [],
        },
        "rank_scope_requested": UNTAPPED_REQUESTED_RANK_SCOPE,
        "rank_scope_used": rank_scope_used,
        "rank_scope_note": (
            "Untapped public free analytics expose Bronze-to-Platinum data. "
            "Platinum-to-Mythic and Bronze-to-Mythic analytics require Untapped premium/authenticated access."
        ),
        "data_source": {
            "provider": "Untapped public API",
            "api_base": UNTAPPED_API_BASE,
            "card_map_source": UNTAPPED_MTGJSON_BASE,
            "archetype_endpoint": "archetypes_by_event_scope_and_rank_v2/free",
            "deck_endpoint": "decks_by_event_scope_and_rank_v2/free",
        },
        "totals": {
            "archetype_count": len(archetypes),
            "deck_variant_count": len(decklists),
            "archetype_matches": total_archetype_matches,
            "deck_variant_matches": total_deck_matches,
            "decoded_deck_count": sum(1 for deck in decklists if deck.get("cards")),
        },
        "deck_count": len(decklists),
        "archetype_count": len(archetypes),
        "top_decks": [deck.get("name") for deck in decklists[:10] if deck.get("name")],
        "top_archetypes": top_archetypes,
        "tier_list": top_archetypes,
        "top_deck_variants": top_deck_variants,
        "parse_diagnostics": {
            "source": "untapped_public_api_v1",
            "schema_version": META_SNAPSHOT_SCHEMA_VERSION,
            "meta_period_count": len(periods),
            "raw_archetype_count": len(archetype_rows),
            "raw_deck_count": len(deck_rows),
            "decoded_deck_count": sum(1 for deck in decklists if deck.get("cards")),
            "card_title_count": len(title_cards),
            "warnings": [
                (
                    "Untapped public free endpoints do not expose the requested Platinum-to-Mythic rank scope; "
                    "the snapshot uses Bronze-to-Platinum instead."
                )
            ],
        },
    }
    return summary, decklists

def meta_snapshot_status(
    snapshot: dict[str, Any] | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(timezone.utc)
    quality = meta_snapshot_quality(snapshot)
    if not isinstance(snapshot, dict):
        return {
            "available": False,
            "expired": True,
            "stale": True,
            "invalid": True,
            "quality": quality,
            "expires_at": None,
            "captured_at": None,
            "deck_count": 0,
        }
    expires = _parse_datetime(snapshot.get("expires_at"))
    captured = _parse_datetime(snapshot.get("captured_at"))
    expired = expires is None or expires <= current
    invalid = not bool(quality.get("usable"))
    return {
        "available": True,
        "expired": expired,
        "stale": expired or invalid,
        "invalid": invalid,
        "quality": quality,
        "expires_at": expires.isoformat(timespec="seconds") if expires else None,
        "captured_at": captured.isoformat(timespec="seconds") if captured else snapshot.get("captured_at"),
        "deck_count": len(snapshot.get("decklists") or []),
        "source_name": snapshot.get("source_name"),
        "source_url": snapshot.get("source_url"),
    }

def meta_snapshot_quality(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(snapshot, dict):
        return {
            "usable": False,
            "schema_version": None,
            "source_kind": None,
            "deck_count": 0,
            "decoded_deck_count": 0,
            "archetype_count": 0,
            "errors": ["No meta snapshot is saved."],
            "warnings": [],
        }

    summary = snapshot.get("summary") if isinstance(snapshot.get("summary"), dict) else {}
    decklists = snapshot.get("decklists") if isinstance(snapshot.get("decklists"), list) else []
    diagnostics = summary.get("parse_diagnostics") if isinstance(summary.get("parse_diagnostics"), dict) else {}
    schema_version = summary.get("schema_version")
    data_source = summary.get("data_source") if isinstance(summary.get("data_source"), dict) else {}
    source_kind = str(diagnostics.get("source") or data_source.get("provider") or "manual").lower()
    source_url = str(snapshot.get("source_url") or summary.get("source_url") or "")
    tier_list = summary.get("top_archetypes") if isinstance(summary.get("top_archetypes"), list) else summary.get("tier_list")
    tier_list = tier_list if isinstance(tier_list, list) else []
    deck_variants = summary.get("top_deck_variants") if isinstance(summary.get("top_deck_variants"), list) else []
    archetype_count = len([item for item in tier_list if isinstance(item, dict) and item.get("name")])
    stat_archetype_count = len(
        [
            item
            for item in tier_list
            if isinstance(item, dict)
            and item.get("name")
            and (item.get("matches") or 0)
            and item.get("winrate") is not None
        ]
    )
    decoded_deck_count = len(
        [
            deck
            for deck in decklists
            if isinstance(deck, dict)
            and isinstance(deck.get("cards"), list)
            and len(deck.get("cards") or []) >= 5
        ]
    )
    useful_deck_count = len(
        [
            deck
            for deck in decklists
            if isinstance(deck, dict)
            and deck.get("name")
            and (
                deck.get("winrate") is not None
                or deck.get("matches") is not None
                or deck.get("meta_share") is not None
                or deck.get("metagame_share") is not None
                or isinstance(deck.get("cards"), list)
            )
        ]
    )
    shell_name_count = _meta_shell_name_count(decklists)
    if shell_name_count >= 8 or (decklists and shell_name_count / max(1, len(decklists)) >= 0.25):
        errors.append("Snapshot looks like Untapped page navigation or premium-shell text, not meta data.")

    is_untapped_url = "mtga.untapped.gg" in source_url or str(snapshot.get("source_name") or "").lower() == "untapped"
    is_untapped_api = schema_version == META_SNAPSHOT_SCHEMA_VERSION or source_kind == "untapped_public_api_v1"
    if is_untapped_url and not is_untapped_api and str(summary.get("source_version") or "").startswith("content-"):
        warnings.append("Untapped snapshot did not come from the public analytics API; prefer refreshing Untapped meta.")

    if is_untapped_api:
        if schema_version != META_SNAPSHOT_SCHEMA_VERSION:
            errors.append("Untapped API snapshot is missing the current meta schema version.")
        if stat_archetype_count < 3:
            errors.append("Untapped API snapshot does not include enough archetype win-rate/match data.")
        if decoded_deck_count < 3:
            errors.append("Untapped API snapshot does not include enough decoded deck card lists.")
    else:
        if useful_deck_count == 0:
            errors.append("Meta snapshot does not include any deck cards, shares, win rates, or match counts.")
        if not tier_list:
            warnings.append("Manual meta snapshot has no tier/archetype list; coaching context will be limited.")

    if decklists and decoded_deck_count == 0:
        warnings.append("No decoded deck card lists were found.")
    if deck_variants and not decklists:
        warnings.append("Deck variant summaries exist but full decklists are absent.")

    return {
        "usable": not errors,
        "schema_version": schema_version,
        "source_kind": source_kind,
        "deck_count": len(decklists),
        "decoded_deck_count": decoded_deck_count,
        "useful_deck_count": useful_deck_count,
        "archetype_count": archetype_count,
        "stat_archetype_count": stat_archetype_count,
        "shell_name_count": shell_name_count,
        "errors": errors,
        "warnings": warnings,
    }

def save_meta_snapshot(
    store: ReviewStore,
    summary: dict[str, Any],
    decklists: list[dict[str, Any]] | None = None,
    source_name: str = DEFAULT_META_SOURCE["source_name"],
    source_url: str | None = DEFAULT_META_SOURCE["source_url"],
    format_name: str = DEFAULT_META_SOURCE["format"],
    ttl_hours: int = 24,
) -> dict[str, Any]:
    captured_at = _utc_now()
    snapshot = {
        "snapshot_id": f"meta_{hashlib.sha1((format_name + captured_at).encode('utf-8')).hexdigest()[:14]}",
        "format": format_name,
        "source_name": source_name,
        "source_url": source_url,
        "captured_at": captured_at,
        "summary": summary,
        "decklists": decklists or [],
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).isoformat(timespec="seconds"),
    }
    snapshot["quality"] = meta_snapshot_quality(snapshot)
    return store.save_meta_snapshot(snapshot)

def parse_meta_snapshot_text(
    text: str,
    source_name: str = DEFAULT_META_SOURCE["source_name"],
    source_url: str | None = DEFAULT_META_SOURCE["source_url"],
    format_name: str = DEFAULT_META_SOURCE["format"],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    decklists = []
    source_versions: list[str] = []
    json_payloads = _extract_embedded_json_payloads(text)
    diagnostics: dict[str, Any] = {
        "line_count": 0,
        "json_payload_count": len(json_payloads),
        "embedded_json_payload_count": len(json_payloads),
        "metadata_line_count": 0,
        "line_deck_count": 0,
        "json_deck_count": 0,
        "ignored_line_count": 0,
        "warnings": [],
    }
    for parsed_json in json_payloads:
        payload_version = _meta_payload_version(parsed_json)
        if payload_version:
            source_versions.append(payload_version)
        json_decks = _extract_meta_decklists(parsed_json)
        diagnostics["json_deck_count"] += len(json_decks)
        decklists.extend(json_decks)

    source_looks_like_html = bool(re.search(r"(?is)<html\b|<!doctype html\b", text))
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        diagnostics["line_count"] += 1
        parsed_json = _json_object_or_none(stripped)
        if parsed_json is not None:
            diagnostics["json_payload_count"] += 1
            payload_version = _meta_payload_version(parsed_json)
            if payload_version:
                source_versions.append(payload_version)
            json_decks = _extract_meta_decklists(parsed_json)
            diagnostics["json_deck_count"] += len(json_decks)
            decklists.extend(json_decks)
            continue
        if _looks_like_meta_metadata_line(stripped):
            diagnostics["metadata_line_count"] += 1
            detected_version = _extract_meta_version(stripped)
            if detected_version:
                source_versions.append(detected_version)
            continue
        if _looks_like_non_meta_content(stripped):
            diagnostics["ignored_line_count"] += 1
            continue
        if source_looks_like_html:
            diagnostics["ignored_line_count"] += 1
            continue
        match = re.match(r"^(?P<name>[^:|]+?)(?:\s*[:|]\s*(?P<share>[\d.]+)%?)?(?:\s*[:|]\s*(?P<cards>.+))?$", stripped)
        if not match:
            diagnostics["ignored_line_count"] += 1
            continue
        name = match.group("name").strip()
        if len(name.split()) > 8:
            diagnostics["ignored_line_count"] += 1
            continue
        cards_text = match.group("cards") or ""
        if not match.group("share") and not cards_text.strip():
            diagnostics["ignored_line_count"] += 1
            continue
        cards = [
            {"name": card.strip()}
            for card in re.split(r",|;", cards_text)
            if card.strip()
        ]
        item: dict[str, Any] = {"name": name}
        if match.group("share"):
            item["meta_share"] = float(match.group("share"))
        if cards:
            item["cards"] = cards
        decklists.append(item)
        diagnostics["line_deck_count"] += 1
    if not decklists:
        diagnostics["warnings"].append("No recognizable decklists were parsed from this meta source.")
    summary = {
        "source_name": source_name,
        "format": format_name,
        "deck_count": len(decklists),
        "top_decks": [deck.get("name") for deck in decklists[:10] if deck.get("name")],
        "source_version": _first_non_empty(
            source_versions,
            [_extract_meta_version(text), f"content-{_source_content_hash(text)}"],
        ),
        "parse_diagnostics": diagnostics,
    }
    if source_url:
        summary["source_url"] = source_url
    return summary, decklists

def _fetch_json_url(fetch: FetchText | None, url: str) -> Any:
    if fetch is None:
        try:
            text = _fetch_url_bytes(url).decode("utf-8", errors="replace")
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError(f"Could not download Untapped meta data from {url}: {exc}") from exc
    else:
        try:
            text = fetch(url)
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeError(f"Could not download Untapped meta data from {url}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise KnowledgeError(f"Untapped meta data from {url} was not valid JSON.") from exc

def _select_untapped_standard_bo1_period(periods: list[Any]) -> dict[str, Any]:
    candidates = [
        period
        for period in periods
        if isinstance(period, dict)
        and period.get("event_name") == "Ladder"
        and isinstance(period.get("id"), int)
    ]
    if not candidates:
        raise KnowledgeError("Untapped did not return a Standard BO1 Ladder meta period.")
    active = [period for period in candidates if period.get("end_ts") in (None, "")]
    pool = active or candidates
    return sorted(pool, key=lambda period: str(period.get("start_ts") or ""), reverse=True)[0]

def _untapped_tag_map(tags: Any) -> dict[int, dict[str, Any]]:
    if not isinstance(tags, list):
        return {}
    result = {}
    for tag in tags:
        if not isinstance(tag, dict) or not isinstance(tag.get("id"), int):
            continue
        result[tag["id"]] = tag
    return result

def _normalize_untapped_archetypes(
    rows: list[Any],
    tag_map: dict[int, dict[str, Any]],
    min_matches: int,
    title_cards: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    archetypes = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        stats = _aggregate_untapped_long_stats(row.get("stats"))
        if not stats or stats.get("matches", 0) < min_matches:
            continue
        tag_ids = [tag_id for tag_id in row.get("primary_tags") or [] if isinstance(tag_id, int)]
        name = _untapped_archetype_name(tag_ids, tag_map)
        key_card_title_ids = [
            value for value in row.get("key_cards") or [] if isinstance(value, int)
        ][:8]
        archetypes.append(
            {
                "primary_tag_group_id": row.get("primary_tag_group_id"),
                "name": name,
                "colors": _colors_from_untapped_byte(row.get("color_byte")),
                "tag_ids": tag_ids,
                "tags": [
                    {
                        "id": tag_id,
                        "name": tag_map.get(tag_id, {}).get("name"),
                        "type": (tag_map.get(tag_id, {}).get("metadata") or {}).get("type"),
                    }
                    for tag_id in tag_ids
                ],
                "color_byte": row.get("color_byte"),
                "matches": stats["matches"],
                "wins": stats["wins"],
                "winrate": stats["winrate"],
                "winrate_lower_bound": stats.get("winrate_lower_bound"),
                "avg_seconds": stats.get("avg_seconds"),
                "key_card_title_ids": key_card_title_ids,
                "key_cards": _cards_from_title_ids(key_card_title_ids, title_cards),
                "rank_breakdown": _untapped_long_rank_breakdown(row.get("stats")),
                "raw_stats": row.get("stats"),
            }
        )
    _assign_untapped_tiers(archetypes)
    archetypes.sort(
        key=lambda item: (
            _tier_sort_key(item.get("tier")),
            -(item.get("winrate_lower_bound") or 0),
            -(item.get("winrate") or 0),
            -(item.get("matches") or 0),
            str(item.get("name") or ""),
        )
    )
    return archetypes

def _normalize_untapped_decks(
    rows: list[Any],
    archetypes: list[dict[str, Any]],
    title_cards: dict[int, dict[str, Any]],
    rank_scope_used: str,
    limit: int,
) -> list[dict[str, Any]]:
    archetype_by_id = {
        archetype.get("primary_tag_group_id"): archetype
        for archetype in archetypes
        if archetype.get("primary_tag_group_id") is not None
    }
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        deckstring = row.get("ds")
        if not isinstance(deckstring, str) or not deckstring.strip():
            continue
        stats = _aggregate_untapped_short_stats(row.get("rs"))
        if not stats:
            continue
        archetype = archetype_by_id.get(row.get("ptg"))
        archetype_name = (
            archetype.get("name")
            if isinstance(archetype, dict) and archetype.get("name")
            else f"Archetype {row.get('ptg')}"
        )
        try:
            decoded = _decode_mtga_deckstring_title_ids(deckstring)
        except KnowledgeError:
            decoded = {}
        cards = _cards_from_title_ids(decoded.get("mainboard") or [], title_cards)
        sideboard = _cards_from_title_ids(decoded.get("sideboard") or [], title_cards)
        wishboard = _cards_from_title_ids(decoded.get("wishboard") or [], title_cards)
        normalized.append(
            {
                "name": archetype_name,
                "archetype": archetype_name,
                "source": "Untapped public analytics",
                "source_name": DEFAULT_META_SOURCE["source_name"],
                "rank_scope": rank_scope_used,
                "primary_tag_group_id": row.get("ptg"),
                "tier": archetype.get("tier") if isinstance(archetype, dict) else None,
                "colors": _colors_from_untapped_byte(row.get("cb")),
                "matches": stats["matches"],
                "wins": stats["wins"],
                "winrate": stats["winrate"],
                "winrate_lower_bound": stats.get("winrate_lower_bound"),
                "rank_breakdown": _untapped_short_rank_breakdown(row.get("rs")),
                "avg_seconds": stats.get("avg_seconds"),
                "deckstring": deckstring,
                "cards": cards,
                "sideboard": sideboard,
                "wishboard": wishboard,
                "decoded_title_counts": {
                    "mainboard": len(decoded.get("mainboard") or []),
                    "sideboard": len(decoded.get("sideboard") or []),
                    "wishboard": len(decoded.get("wishboard") or []),
                },
            }
        )
    normalized.sort(
        key=lambda item: (
            -(item.get("winrate_lower_bound") or 0),
            -(item.get("winrate") or 0),
            -(item.get("matches") or 0),
            str(item.get("name") or ""),
        )
    )
    named: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for deck in normalized[:limit]:
        base_name = str(deck.get("name") or "Untapped deck")
        seen[base_name] = seen.get(base_name, 0) + 1
        deck["name"] = f"{base_name} #{seen[base_name]}"
        named.append(deck)
    return named

def _untapped_archetype_packet_summary(
    archetype: dict[str, Any],
    rank: int,
    total_matches: int,
) -> dict[str, Any]:
    matches = _int_from_any(archetype.get("matches")) or 0
    return {
        "rank": rank,
        "tier": archetype.get("tier"),
        "name": archetype.get("name"),
        "colors": archetype.get("colors") or [],
        "metagame_share": _percentage(matches, total_matches),
        "matches": matches,
        "wins": archetype.get("wins"),
        "winrate": archetype.get("winrate"),
        "winrate_lower_bound": archetype.get("winrate_lower_bound"),
        "avg_seconds": archetype.get("avg_seconds"),
        "primary_tag_group_id": archetype.get("primary_tag_group_id"),
        "tags": archetype.get("tags") or [],
        "key_cards": _compact_card_list(archetype.get("key_cards") or [], limit=8),
        "rank_breakdown": archetype.get("rank_breakdown") or [],
    }

def _untapped_deck_packet_summary(
    deck: dict[str, Any],
    rank: int,
    total_matches: int,
) -> dict[str, Any]:
    matches = _int_from_any(deck.get("matches")) or 0
    cards = deck.get("cards") if isinstance(deck.get("cards"), list) else []
    return {
        "rank": rank,
        "name": deck.get("name"),
        "archetype": deck.get("archetype"),
        "tier": deck.get("tier"),
        "colors": deck.get("colors") or [],
        "rank_scope": deck.get("rank_scope"),
        "metagame_share": _percentage(matches, total_matches),
        "matches": matches,
        "wins": deck.get("wins"),
        "winrate": deck.get("winrate"),
        "winrate_lower_bound": deck.get("winrate_lower_bound"),
        "avg_seconds": deck.get("avg_seconds"),
        "mainboard_card_count": _card_quantity_total(cards),
        "sideboard_card_count": _card_quantity_total(deck.get("sideboard") or []),
        "sample_mainboard": _compact_card_list(cards, limit=16),
        "rank_breakdown": deck.get("rank_breakdown") or [],
    }

def _compact_card_list(cards: list[Any], limit: int) -> list[dict[str, Any]]:
    compact = []
    for card in cards[:limit]:
        if isinstance(card, str):
            compact.append({"name": card})
        elif isinstance(card, dict):
            item = {"name": card.get("name")}
            if card.get("count") is not None:
                item["count"] = card.get("count")
            if card.get("title_id") is not None:
                item["title_id"] = card.get("title_id")
            if item.get("name"):
                compact.append(item)
    return compact

def _card_quantity_total(cards: Any) -> int:
    if not isinstance(cards, list):
        return 0
    total = 0
    for card in cards:
        if isinstance(card, dict):
            total += int(card.get("count") or card.get("quantity") or 1)
        elif isinstance(card, str):
            total += 1
    return total

def _percentage(numerator: int, denominator: int) -> float | None:
    if not denominator:
        return None
    return round(100.0 * numerator / denominator, 2)

def _colors_from_untapped_byte(value: Any) -> list[str]:
    color_byte = _int_from_any(value) or 0
    colors = []
    for bit, name in ((1, "W"), (2, "U"), (4, "B"), (8, "R"), (16, "G")):
        if color_byte & bit:
            colors.append(name)
    return colors

def _fetch_untapped_title_card_map(fetch: FetchText) -> dict[int, dict[str, Any]]:
    cards = _fetch_json_url(fetch, f"{UNTAPPED_MTGJSON_BASE}/cards.json")
    loc = _fetch_json_url(fetch, f"{UNTAPPED_MTGJSON_BASE}/loc_en.json")
    names: dict[int, str] = {}
    if isinstance(loc, list):
        for item in loc:
            if (
                isinstance(item, dict)
                and isinstance(item.get("id"), int)
                and isinstance(item.get("text"), str)
            ):
                names[item["id"]] = item["text"]
    by_title: dict[int, dict[str, Any]] = {}
    if not isinstance(cards, list):
        return by_title
    for card in cards:
        if not isinstance(card, dict) or not isinstance(card.get("titleId"), int):
            continue
        title_id = card["titleId"]
        existing = by_title.get(title_id)
        candidate = {
            "title_id": title_id,
            "arena_id": card.get("grpid"),
            "name": names.get(title_id) or f"title id {title_id}",
            "set": card.get("set"),
            "collector_number": card.get("collectorNumber"),
            "is_token": bool(card.get("isToken")),
            "is_secondary_card": bool(card.get("isSecondaryCard")),
        }
        if existing is None or _untapped_card_candidate_sort_key(candidate) < _untapped_card_candidate_sort_key(existing):
            by_title[title_id] = candidate
    return by_title

def _untapped_card_candidate_sort_key(card: dict[str, Any]) -> tuple[int, int]:
    return (
        1 if card.get("is_token") else 0,
        1 if card.get("is_secondary_card") else 0,
    )

def _untapped_archetype_name(tag_ids: list[int], tag_map: dict[int, dict[str, Any]]) -> str:
    names = []
    for tag_id in tag_ids:
        name = tag_map.get(tag_id, {}).get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return " ".join(names) if names else "Unknown Archetype"

def _assign_untapped_tiers(archetypes: list[dict[str, Any]]) -> None:
    confidence_rates = [
        float(archetype["winrate_lower_bound"])
        for archetype in archetypes
        if isinstance(archetype.get("winrate_lower_bound"), (int, float))
    ]
    if not confidence_rates:
        return
    average = sum(confidence_rates) / len(confidence_rates)
    variance = sum((value - average) ** 2 for value in confidence_rates) / len(confidence_rates)
    stddev = math.sqrt(variance)
    best = max(confidence_rates)
    for archetype in archetypes:
        winrate = archetype.get("winrate_lower_bound")
        if not isinstance(winrate, (int, float)):
            archetype["tier"] = None
        elif winrate >= best - stddev:
            archetype["tier"] = "A"
        elif winrate >= average:
            archetype["tier"] = "B"
        elif winrate >= average - stddev:
            archetype["tier"] = "C"
        else:
            archetype["tier"] = "D"

def _tier_sort_key(tier: Any) -> int:
    order = {"A": 0, "B": 1, "C": 2, "D": 3}
    return order.get(str(tier), 9)

def _aggregate_untapped_long_stats(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    matches = 0
    wins = 0.0
    weighted_seconds = 0.0
    seconds_matches = 0
    for stats in value.values():
        if not isinstance(stats, dict):
            continue
        count = _int_from_any(stats.get("total_matches") or stats.get("matches"))
        winrate = _float_from_any(stats.get("winrate"))
        if not count or winrate is None:
            continue
        matches += count
        wins += count * (winrate / 100.0)
        seconds = _float_from_any(stats.get("avg_seconds") or stats.get("avgDurationSeconds"))
        if seconds is not None:
            weighted_seconds += count * seconds
            seconds_matches += count
    if not matches:
        return None
    return {
        "matches": matches,
        "wins": round(wins, 2),
        "winrate": round(100.0 * wins / matches, 2),
        "winrate_lower_bound": _wilson_lower_bound_percent(wins, matches),
        "avg_seconds": round(weighted_seconds / seconds_matches, 1) if seconds_matches else None,
    }

def _aggregate_untapped_short_stats(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    matches = 0
    wins = 0
    weighted_seconds = 0.0
    seconds_matches = 0
    for stats in value.values():
        if not isinstance(stats, list) or len(stats) < 2:
            continue
        count = _int_from_any(stats[0])
        win_count = _int_from_any(stats[1])
        if not count or win_count is None:
            continue
        matches += count
        wins += win_count
        if len(stats) >= 3 and isinstance(stats[2], (int, float)):
            weighted_seconds += count * float(stats[2])
            seconds_matches += count
    if not matches:
        return None
    return {
        "matches": matches,
        "wins": wins,
        "winrate": round(100.0 * wins / matches, 2),
        "winrate_lower_bound": _wilson_lower_bound_percent(wins, matches),
        "avg_seconds": round(weighted_seconds / seconds_matches, 1) if seconds_matches else None,
    }

def _wilson_lower_bound_percent(wins: float, matches: int, z: float = 1.96) -> float | None:
    if matches <= 0:
        return None
    proportion = max(0.0, min(1.0, float(wins) / float(matches)))
    denominator = 1.0 + (z * z / matches)
    centre = proportion + (z * z / (2 * matches))
    margin = z * math.sqrt((proportion * (1.0 - proportion) + (z * z / (4 * matches))) / matches)
    return round(100.0 * ((centre - margin) / denominator), 2)

def _untapped_long_rank_breakdown(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    rows = []
    for rank_key in ("bronze", "silver", "gold", "platinum", "diamond", "mythic"):
        stats = value.get(rank_key)
        if not isinstance(stats, dict):
            continue
        matches = _int_from_any(stats.get("total_matches") or stats.get("matches")) or 0
        winrate = _float_from_any(stats.get("winrate"))
        if not matches or winrate is None:
            continue
        rows.append(
            {
                "rank": rank_key,
                "matches": matches,
                "winrate": round(winrate, 2),
                "avg_seconds": _float_from_any(stats.get("avg_seconds") or stats.get("avgDurationSeconds")),
            }
        )
    return rows

def _untapped_short_rank_breakdown(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    rank_names = {
        "b": "bronze",
        "s": "silver",
        "g": "gold",
        "p": "platinum",
        "d": "diamond",
        "m": "mythic",
    }
    rows = []
    for rank_key, rank_name in rank_names.items():
        stats = value.get(rank_key)
        if not isinstance(stats, list) or len(stats) < 2:
            continue
        matches = _int_from_any(stats[0]) or 0
        wins = _int_from_any(stats[1])
        if not matches or wins is None:
            continue
        rows.append(
            {
                "rank": rank_name,
                "matches": matches,
                "wins": wins,
                "winrate": round(100.0 * wins / matches, 2),
                "avg_seconds": _float_from_any(stats[2]) if len(stats) >= 3 else None,
            }
        )
    return rows

def _int_from_any(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value))
        except ValueError:
            return None
    return None

def _float_from_any(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%"))
        except ValueError:
            return None
    return None

def _decode_mtga_deckstring_title_ids(deckstring: str) -> dict[str, list[int]]:
    reader = _DeckstringReader(deckstring)
    if reader.next_byte() != 0:
        raise KnowledgeError("Untapped deckstring had an invalid header.")
    version = reader.next_varint()
    if version == 4:
        mechanics = _read_deckstring_mechanics(reader)
        sections = {"mainboard": [], "sideboard": [], "wishboard": []}
        section_id = reader.next_varint(optional=True)
        while section_id:
            if section_id == 1:
                sections["mainboard"] = _read_deckstring_quantity_groups(reader)[0]
            elif section_id == 2:
                sections["sideboard"] = _read_deckstring_quantity_groups(reader)[0]
            elif section_id == 3:
                sections["wishboard"] = _read_deckstring_quantity_groups(reader)[0]
            else:
                break
            section_id = reader.next_varint(optional=True)
        sections["commanders"] = mechanics.get(1, [])
        sections["companions"] = mechanics.get(2, [])
        return sections
    if version == 3:
        mechanics = _read_deckstring_mechanics(reader)
        mainboard = _read_deckstring_quantity_groups(reader)[0]
        sideboard = []
        if reader.next_varint(optional=True) == 1:
            sideboard = _read_deckstring_quantity_groups(reader)[0]
        return {
            "mainboard": mainboard,
            "sideboard": sideboard,
            "wishboard": [],
            "commanders": mechanics.get(1, []),
            "companions": mechanics.get(2, []),
        }
    if version == 2:
        mainboard, commanders = _read_deckstring_quantity_groups(reader, include_singletons=True)
        sideboard = []
        if reader.next_varint(optional=True) == 1:
            sideboard = _read_deckstring_quantity_groups(reader)[0]
        return {
            "mainboard": mainboard,
            "sideboard": sideboard,
            "wishboard": [],
            "commanders": commanders,
            "companions": [],
        }
    raise KnowledgeError(f"Unsupported Untapped deckstring version {version}.")

class _DeckstringReader:
    def __init__(self, deckstring: str) -> None:
        import base64

        normalized = deckstring.strip().replace("-", "+").replace("_", "/")
        normalized += "=" * ((4 - len(normalized) % 4) % 4)
        try:
            self.buffer = base64.b64decode(normalized)
        except Exception as exc:
            raise KnowledgeError("Untapped deckstring was not valid base64.") from exc
        self.index = 0

    def next_byte(self) -> int:
        if self.index >= len(self.buffer):
            raise KnowledgeError("Unexpected end of Untapped deckstring.")
        value = self.buffer[self.index]
        self.index += 1
        return value

    def next_varint(self, optional: bool = False) -> int:
        if optional and self.index >= len(self.buffer):
            return 0
        shift = 0
        value = 0
        while True:
            if self.index >= len(self.buffer):
                raise KnowledgeError("Unexpected end of Untapped deckstring varint.")
            byte = self.buffer[self.index]
            self.index += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7
            if shift > 63:
                raise KnowledgeError("Untapped deckstring varint was too large.")

def _read_deckstring_mechanics(reader: _DeckstringReader) -> dict[int, list[int]]:
    result: dict[int, list[int]] = {}
    count = reader.next_varint()
    title_id = 0
    for _index in range(count):
        title_id += reader.next_varint()
        mechanic = reader.next_varint()
        result.setdefault(mechanic, []).append(title_id)
    return result

def _read_deckstring_quantity_groups(
    reader: _DeckstringReader,
    include_singletons: bool = False,
) -> list[list[int]]:
    singletons = _read_deckstring_group(reader, fixed_quantity=1) if include_singletons else []
    mainboard: list[int] = []
    for fixed_quantity in (1, 2, 3, 4, None):
        mainboard.extend(_read_deckstring_group(reader, fixed_quantity=fixed_quantity))
    return [mainboard, singletons] if include_singletons else [mainboard]

def _read_deckstring_group(
    reader: _DeckstringReader,
    fixed_quantity: int | None,
) -> list[int]:
    result = []
    count = reader.next_varint()
    title_id = 0
    for _index in range(count):
        quantity = fixed_quantity if fixed_quantity is not None else reader.next_varint()
        title_id += reader.next_varint()
        result.extend([title_id] * quantity)
    return result

def _cards_from_title_ids(
    title_ids: list[int],
    title_cards: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    counts: dict[int, int] = {}
    order: list[int] = []
    for title_id in title_ids:
        if title_id not in counts:
            order.append(title_id)
            counts[title_id] = 0
        counts[title_id] += 1
    cards = []
    for title_id in order:
        card = title_cards.get(title_id) or {}
        cards.append(
            {
                "count": counts[title_id],
                "name": card.get("name") or f"title id {title_id}",
                "title_id": title_id,
                "arena_id": card.get("arena_id"),
                "set": card.get("set"),
            }
        )
    return cards

def _extract_embedded_json_payloads(text: str) -> list[dict[str, Any]]:
    payloads = []
    for match in re.finditer(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        raw = html.unescape(match.group(1))
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            payloads.append(value)
    return payloads

def _source_content_hash(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]

def _extract_latest_date(text: str) -> str | None:
    dates: list[str] = []
    for match in re.finditer(r"\b\d{4}-\d{2}-\d{2}(?:T[0-9:.+-]+Z?)?\b", text):
        normalized = _normalize_date_value(match.group(0))
        if normalized:
            dates.append(normalized)
    month_pattern = r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4}\b"
    for match in re.finditer(month_pattern, text, flags=re.IGNORECASE):
        normalized = _normalize_date_value(match.group(0))
        if normalized:
            dates.append(normalized)
    return max(dates) if dates else None

def _normalize_date_value(value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})", cleaned)
    if iso_match:
        return iso_match.group(1)
    cleaned = re.sub(r"(\d{1,2})(st|nd|rd|th)\b", r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("Sept.", "Sep").replace("Sept ", "Sep ")
    cleaned = re.sub(r"\s+", " ", cleaned)
    for fmt in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None

def _extract_meta_decklists(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("decklists", "decks", "archetypes", "metaDecks", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            decks = [_normalize_meta_deck(item) for item in value]
            return [deck for deck in decks if deck]
        if isinstance(value, dict):
            nested = _extract_meta_decklists(value)
            if nested:
                return nested
    data = payload.get("data")
    if isinstance(data, list):
        decks = [_normalize_meta_deck(item) for item in data]
        return [deck for deck in decks if deck]
    if isinstance(data, dict):
        nested = _extract_meta_decklists(data)
        if nested:
            return nested
    for value in payload.values():
        if isinstance(value, dict):
            nested = _extract_meta_decklists(value)
            if nested:
                return nested
    return []

def _normalize_meta_deck(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    name = (
        item.get("name")
        or item.get("archetype")
        or item.get("deck_name")
        or item.get("deckName")
        or item.get("label")
    )
    if not name:
        return None
    deck = dict(item)
    deck["name"] = str(name)
    for source_key, target_key in (
        ("meta_share", "meta_share"),
        ("metagame_share", "meta_share"),
        ("metagameShare", "meta_share"),
        ("popularity", "meta_share"),
        ("share", "meta_share"),
        ("winrate", "winrate"),
        ("win_rate", "winrate"),
        ("winRate", "winrate"),
    ):
        if source_key in item and (source_key == target_key or target_key not in deck):
            deck[target_key] = _number_or_text(item[source_key])
    cards = _meta_cards(item)
    if cards:
        deck["cards"] = cards
    return deck

def _meta_cards(item: dict[str, Any]) -> list[dict[str, Any] | str]:
    for key in ("cards", "mainboard", "deck", "cardNames", "card_names"):
        value = item.get(key)
        if isinstance(value, list):
            return [card for card in value if isinstance(card, (str, dict))]
    return []

def _number_or_text(value: Any) -> Any:
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        cleaned = value.strip().rstrip("%")
        try:
            return float(cleaned)
        except ValueError:
            return value
    return value

def _meta_payload_version(payload: dict[str, Any]) -> str | None:
    for key in (
        "version",
        "updated_at",
        "updatedAt",
        "last_updated",
        "lastUpdated",
        "generated_at",
        "generatedAt",
        "captured_at",
        "asOf",
        "date",
    ):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        normalized = _normalize_date_value(value)
        return normalized or value.strip()
    return None

def _looks_like_meta_metadata_line(line: str) -> bool:
    return bool(
        re.match(
            r"(?i)^\s*(last\s+updated|updated|generated|captured|as\s+of|format|rank|ranks|source)\b",
            line,
        )
    )

def _looks_like_non_meta_content(line: str) -> bool:
    lowered = line.strip().lower()
    return bool(
        lowered.startswith("<!doctype")
        or lowered.startswith("<html")
        or lowered.startswith("<body")
        or lowered.startswith("<script")
        or lowered.startswith("<div")
        or ("<" in lowered and ">" in lowered)
    )

def _meta_shell_name_count(decklists: list[Any]) -> int:
    count = 0
    for deck in decklists:
        if not isinstance(deck, dict):
            continue
        name = str(deck.get("name") or "").strip().lower()
        if name in UNTAPPED_SHELL_NAME_MARKERS:
            count += 1
    return count

def _extract_meta_version(text: str) -> str | None:
    pattern = r"(?i)\b(?:last\s+updated|updated|generated|captured|as\s+of)\s*[:\-]?\s*([A-Z][a-z]+\.?\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4}|\d{4}-\d{2}-\d{2}(?:T[0-9:.+-]+Z?)?)"
    match = re.search(pattern, text)
    if match:
        normalized = _normalize_date_value(match.group(1))
        if normalized:
            return normalized
    return _extract_latest_date(text)

def _first_non_empty(*groups: list[str | None]) -> str:
    for values in groups:
        for value in values:
            if value:
                return str(value)
    return "unknown"

def _meta_parse_error_message(message: str, diagnostics: Any) -> str:
    if not isinstance(diagnostics, dict):
        return message
    parts = [
        f"{diagnostics.get('line_count', 0)} non-empty line(s)",
        f"{diagnostics.get('json_payload_count', 0)} JSON payload(s)",
        f"{diagnostics.get('metadata_line_count', 0)} metadata line(s)",
        f"{diagnostics.get('ignored_line_count', 0)} ignored line(s)",
    ]
    warnings = diagnostics.get("warnings") if isinstance(diagnostics.get("warnings"), list) else []
    warning_text = "; ".join(str(warning) for warning in warnings if warning)
    suffix = f" Parsed source shape: {', '.join(parts)}."
    if warning_text:
        suffix += f" {warning_text}"
    return message + suffix

def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

def fetch_url_text(url: str, timeout: int = 30) -> str:
    raw = _fetch_url_bytes(url, timeout=timeout)
    suffix = Path(urlparse(url).path).suffix.lower()
    text = raw.decode("utf-8", errors="replace")
    if suffix == ".json":
        try:
            return json.dumps(json.loads(text), indent=2, sort_keys=True)
        except json.JSONDecodeError:
            return text
    converted = _html_to_text(text)
    if not converted.strip():
        raise KnowledgeError("Downloaded content was empty after HTML conversion.")
    return converted

def _fetch_url_bytes(url: str, timeout: int = 30) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "text/plain,text/html,application/json",
            "User-Agent": "mtga-replay-coach/0.1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.URLError as exc:
        raise KnowledgeError(f"Could not download URL: {exc}") from exc

def _json_object_or_none(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None

def _html_to_text(text: str) -> str:
    without_scripts = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", text)
    without_tags = re.sub(r"(?s)<[^>]+>", "\n", without_scripts)
    without_entities = html.unescape(without_tags).replace("\xa0", " ")
    return re.sub(r"\n{3,}", "\n\n", without_entities).strip()

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

