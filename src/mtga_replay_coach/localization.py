"""在展示时渲染应用文案和已保存的证据摘要。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html import escape
from typing import Any, Mapping

from mtga_replay_coach import locale_zh_cn


_ACTOR = r"(Player|Opponent|A player|[Ss]eat \d+|unknown seat)"
_ZONE = r"(\S+(?: zone)?|another zone|unknown zone)"
# Translate only recognized sentence structure. Captured card names and card
# lists are inserted verbatim, including names that contain ordinary English.
_PATTERNS = tuple((re.compile(pattern), key, labels) for pattern, key, labels in (
    (r"Player (won|lost) a (.+) game that reached turn (\d+)\.", 'outcome', (0, 1)),
    (r"Parsed a (.+) game that reached turn (\d+); result is unknown\.", 'outcome_unknown', (0,)),
    (r"Game result: (\w+)", 'result', (0,)),
    (r"Closing turn (\d+) before the loss\.", 'closing_turn', ()),
    (rf"Turn (\d+) started for {_ACTOR}\.", 'turn_start', (1,)),
    (rf"{_ACTOR} lost (\d+) life( \([^)]*\))?\.", 'life_lost', (0,)),
    (rf"{_ACTOR} gained (\d+) life( \([^)]*\))?\.", 'life_gained', (0,)),
    (rf"{_ACTOR} drew (.+)\.", 'draw', (0, 1)),
    (rf"{_ACTOR} played (.+)\.", 'play', (0,)),
    (rf"{_ACTOR} cast (.+)\.", 'cast', (0,)),
    (rf"{_ACTOR} discarded (.+)\.", 'discard', (0, 1)),
    (rf"{_ACTOR} put (.+) into {_ZONE}\.", 'put', (0, 1, 2)),
    (r"(.+) resolved onto the battlefield\.", 'resolve_in_play', ()),
    (r"(.+) resolved to (.+)\.", 'resolve_to', (1,)),
    (r"(.+) was countered and moved to (.+)\.", 'countered', (1,)),
    (r"(.+) returned to (.+)\.", 'return', (1,)),
    (r"(.+) moved to (.+) due to damage/state-based actions\.", 'move_damage', (1,)),
    (rf"(.+) moved from {_ZONE} to {_ZONE}\.", 'move', (1, 2)),
    (r"(.+) dealt (\d+) combat damage to (.+)\.", 'combat_damage', (0, 2)),
    (r"(.+) dealt (\d+) damage to (.+)\.", 'damage', (0, 2)),
    (r"Token created: (.+)\.", 'token', ()),
    (r"(\d+) poison counters? added to (.+?) \(total (\d+)\)\.", 'poison_total', (1,)),
    (r"(\d+) poison counters? added to (.+)\.", 'poison', (1,)),
    (r"(\d+) counters? added to (.+)\.", 'counter', (1,)),
    (rf"{_ACTOR} began selecting targets\.", 'targeting_start', (0,)),
    (rf"{_ACTOR} submitted targets\.", 'targeting_done', (0,)),
    (rf"{_ACTOR} declared attackers: (.+)\.", 'attackers', (0,)),
    (rf"{_ACTOR} declared attackers at (.+)\.", 'attackers_at', (0, 1)),
    (rf"{_ACTOR} declared blockers: (.+)\.", 'blockers', (0,)),
    (rf"{_ACTOR} declared no attackers\.", 'no_attackers', (0,)),
    (rf"{_ACTOR} declared no blockers\.", 'no_blockers', (0,)),
    (rf"{_ACTOR} declared attackers\.", 'attackers_simple', (0,)),
    (rf"{_ACTOR} declared blockers\.", 'blockers_simple', (0,)),
    (r"Player could attack with (.+)\.", 'attack_options', ()),
    (r"Player could block with (.+)\.", 'block_options', ()),
    (r"Arena showed available player actions: (.+)\.", 'available_actions', ()),
    (r"Arena also listed unconfirmed or inactive action prompt options: (.+)\.", 'action_prompt', ()),
    (r"Player was prompted to keep or mulligan a (\d+)-card hand\.", 'mulligan_size', ()),
    (r"Player was prompted to keep or mulligan\.", 'mulligan', ()),
    (r"Player made mulligan decision: (.+)\.", 'mulligan_choice', (0,)),
    (r"Player was prompted to choose who starts: (.+)\.", 'starting_options', (0,)),
    (r"Player chose team (\d+) to take the first turn\.", 'starting_team', ()),
    (r"Player chose (.+) to take the first turn\.", 'starting_choice', (0,)),
    (r"Player selected target\(s\): (.+)\.", 'selected_targets', ()),
    (r"Player selected casting option: (.+)\.", 'selected_casting', ()),
    (r"Player selected: (.+)\.", 'selected', ()),
    (r"Player searched and selected: (.+)\.", 'searched', ()),
    (r"Player ordered/grouped: (.+)\.", 'grouped', ()),
    (r"Player performed action\(s\): (.+)\.", 'performed', ()),
    (r"Player had a card-selection choice from (.+?): select ([\d?\-]+) from (.+)\.", 'selection_source', ()),
    (r"Player had a card-selection choice: select ([\d?\-]+) from (.+)\.", 'selection', ()),
    (r"Player had target choices for (.+?): (.+)\.", 'target_source', (1,)),
    (r"Player had target choices: (.+)\.", 'target', (0,)),
    (r"Player had casting option\(s\) for (.+?): (.+)\.", 'casting_source', ()),
    (r"Player had casting option\(s\): (.+)\.", 'casting', ()),
    (r"Player had grouping/ordering choices for (.+)\.", 'group_options', ()),
    (r"Player had an optional action prompt (.+)\.", 'optional_prompt', ()),
    (r"Player had a library/search selection(.*?)\.", 'search_options', ()),
    (r"Player answered an optional action: (.+)\.", 'optional_response', ()),
    (r"Arena prompt (.+)\.", 'arena_prompt', ()),
    (r"Replay log detailed logging status was (\w+)\.", 'replay_logging', (0,)),
    (r"Arena log contains local deck with (\d+) cards\.", 'arena_deck_count', ()),
    (r"Untapped replay parser recovered (\d+) local deck cards from replay log\.", 'replay_deck_count', ()),
))

_ZONE_TRANSFER = re.compile(rf"(.+) moved from {_ZONE} to {_ZONE} \(([^)]+)\)\.")

_HTML_MESSAGE = re.compile(r"@@([a-z_.]+)@@")


@dataclass(frozen=True)
class Locale:
    code: str
    web_messages: Mapping[str, str]
    labels: Mapping[str, str]
    fixed_prose: Mapping[str, str]
    summary_messages: Mapping[str, str]
    replay_fields: Mapping[str, str]

    def render_html(self, template: str) -> str:
        return _HTML_MESSAGE.sub(
            lambda match: escape(self.code if match[1] == "locale" else self.web_messages[match[1]]),
            template,
        )

    def browser_script(self) -> str:
        payload = {
            "locale": self.code,
            "messages": dict(self.web_messages),
            "labels": {**self.labels, **self.fixed_prose},
        }
        return f"const translations = {json.dumps(payload, ensure_ascii=False)};\n"

    def label(self, value: str | None) -> str:
        if not value:
            return ""
        if match := re.fullmatch(r"[Ss]eat (\d+)", value):
            return self.summary_messages["seat"].format(match[1])
        if match := re.fullmatch(r"(\d+) (unknown )?cards?", value):
            key = "unknown_cards" if match[2] else "cards"
            return self.summary_messages[key].format(match[1])
        return self.labels.get(value, value)

    def prose(self, text: str) -> str:
        """Recognize evidence templates and preserve their original card text."""
        if text in self.fixed_prose:
            return self.fixed_prose[text]
        if evidence := re.fullmatch(r"(T\d+|--) \[([^\]]+)\] (.*)", text):
            return f"{evidence[1]} [{self.label(evidence[2])}] {self.prose(evidence[3])}"
        if transfer := _ZONE_TRANSFER.fullmatch(text):
            card, origin, destination, category = transfer.groups()
            reason = self.labels.get(f"zone_transfer:{category}", category)
            return self.summary_messages["transfer_with_reason"].format(
                card, self.label(origin), self.label(destination), reason,
            )
        for pattern, key, labels in _PATTERNS:
            if match := pattern.fullmatch(text):
                fields = [self.label(value) if i in labels else value for i, value in enumerate(match.groups())]
                return self.summary_messages[key].format(*(field or "" for field in fields))
        return text


DEFAULT_LOCALE = Locale(
    code=locale_zh_cn.CODE,
    web_messages=locale_zh_cn.WEB_MESSAGES,
    labels=locale_zh_cn.LABELS,
    fixed_prose=locale_zh_cn.MESSAGES,
    summary_messages=locale_zh_cn.SUMMARY_MESSAGES,
    replay_fields=locale_zh_cn.REPLAY_FIELDS,
)


def review_for_display(detail: dict[str, Any], locale: Locale = DEFAULT_LOCALE) -> dict[str, Any]:
    """Localize a detached review response; the persisted evidence is shared."""
    payload = dict(detail)
    payload["reduced_timeline"] = [event_for_display(event, locale) for event in detail.get("reduced_timeline") or []]
    if analysis := detail.get("analysis"):
        payload["analysis"] = {
            **analysis,
            "game_summary": locale.prose(analysis.get("game_summary") or ""),
            "pivotal_moments": [
                {**event_for_display(pivot, locale), "evidence": [locale.prose(item) for item in pivot.get("evidence") or []]}
                for pivot in analysis.get("pivotal_moments") or []
            ],
        }
    game = detail.get("game") or {}
    if stats := game.get("log_stats"):
        payload["game"] = {**game, "log_stats": {
            **stats,
            "limitations": [locale.prose(item) for item in stats.get("limitations") or []],
        }}
    if evidence := detail.get("parser_evidence") or game.get("parser_evidence"):
        payload["parser_evidence"] = _warnings_for_display(evidence, locale)
    if artifacts := detail.get("external_artifacts"):
        payload["external_artifacts"] = [_artifact_for_display(artifact, locale) for artifact in artifacts]
    return payload


def event_for_display(event: dict[str, Any], locale: Locale = DEFAULT_LOCALE) -> dict[str, Any]:
    return {**event, "summary": locale.prose(event.get("summary") or "")}


def _warnings_for_display(payload: dict[str, Any], locale: Locale) -> dict[str, Any]:
    return {**payload, "warnings": [locale.prose(item) for item in payload.get("warnings") or []]}


def _artifact_for_display(artifact: dict[str, Any], locale: Locale) -> dict[str, Any]:
    parsed = dict(artifact.get("parsed_payload") or {})
    for field in ("parse_diagnostics", "schema_diagnostics"):
        if isinstance(parsed.get(field), dict):
            parsed[field] = _warnings_for_display(parsed[field], locale)
    if comparison := parsed.get("comparison"):
        parsed["comparison"] = {
            key: [_comparison_for_display(item, locale) for item in values]
            for key, values in comparison.items()
            if isinstance(values, list)
        }
    if corroboration := parsed.get("corroboration"):
        parsed["corroboration"] = {
            **corroboration,
            "notes": [locale.prose(item) for item in corroboration.get("notes") or []],
        }
    return {**artifact, "parsed_payload": parsed}


def _comparison_for_display(text: str, locale: Locale) -> str:
    field, _, detail = text.partition(": ")
    if field not in locale.replay_fields:
        return locale.prose(text)
    label = locale.replay_fields[field]
    if conflict := re.fullmatch(r"Arena log has (.+); Untapped replay has (.+)\.", detail):
        return locale.summary_messages["replay_conflict"].format(
            label, locale.label(conflict[1]), locale.label(conflict[2]),
        )
    if match := re.fullmatch(r'(.+) \(matches Untapped "(.+)"\)', detail):
        return locale.summary_messages["replay_match"].format(
            label, locale.label(match[1]), locale.label(match[2]),
        )
    return locale.summary_messages["replay_field"].format(label, locale.label(detail))
