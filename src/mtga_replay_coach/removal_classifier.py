from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from mtga_replay_coach.card_catalog import CardCatalog, CardCatalogError, CardRecord
from mtga_replay_coach.paths import DEFAULT_CARD_DB_PATH, PACKAGE_DIR


SEED_PATH = PACKAGE_DIR / "data" / "removal_classifier_seed.json"


@dataclass(frozen=True)
class RemovalClassification:
    included: bool
    group: str = "unknown"
    category: str = "unknown"
    confidence: str = "low"
    tags: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    playaround: str | None = None
    modal: bool = False


@dataclass(frozen=True)
class RemovalCard:
    card_key: str
    name: str
    arena_id: int | None = None
    type_line: str | None = None
    oracle_text: str | None = None
    mana_cost: str | None = None
    mana_value: float | None = None
    colors: tuple[str, ...] = ()
    legalities: dict[str, str] = field(default_factory=dict)
    scryfall_id: str | None = None
    scryfall_oracle_id: str | None = None
    set_code: str | None = None
    collector_number: str | None = None


class RemovalClassifier:
    def __init__(
        self,
        catalog: CardCatalog | None = None,
        seed_path: str | Path = SEED_PATH,
    ) -> None:
        self.catalog = catalog or CardCatalog()
        self._seed = _load_seed(seed_path)
        self._records_by_name: dict[str, CardRecord] = {}
        self._exact_record_names: set[str] = set()
        for record in self.catalog.records():
            if not record.name:
                continue
            exact_key = _normalize_name(record.name)
            self._exact_record_names.add(exact_key)
            for key in _catalog_name_keys(record.name):
                self._records_by_name.setdefault(key, record)

    @classmethod
    def from_default_card_db(cls) -> "RemovalClassifier":
        try:
            catalog = CardCatalog.from_source(DEFAULT_CARD_DB_PATH) if DEFAULT_CARD_DB_PATH.exists() else CardCatalog()
        except (CardCatalogError, OSError, ValueError):
            catalog = CardCatalog()
        return cls(catalog=catalog)

    def card_from_payload(self, payload: dict[str, Any] | None) -> RemovalCard | None:
        payload = payload or {}
        arena_id = _int_or_none(
            payload.get("arena_id")
            or payload.get("card_id")
            or payload.get("grpId")
            or payload.get("id")
        )
        record = self.catalog.lookup(arena_id)
        name = _optional_str(payload.get("name") or payload.get("card_name"))
        if record is None and name:
            record = self._records_by_name.get(_normalize_name(name))
        if record is not None:
            override_name = name if name and _normalize_name(name) in self._exact_record_names else None
            return _card_from_record(record, override_name=override_name)
        if not name:
            return None
        colors = payload.get("colors")
        legalities = payload.get("legalities")
        return RemovalCard(
            card_key=_card_key(name, arena_id),
            arena_id=arena_id,
            name=name,
            type_line=_optional_str(payload.get("type_line") or payload.get("card_type_line")),
            oracle_text=_optional_str(payload.get("oracle_text") or payload.get("text")),
            mana_cost=_optional_str(payload.get("mana_cost") or payload.get("manaCost")),
            mana_value=_float_or_none(payload.get("mana_value") or payload.get("manaValue")),
            colors=tuple(
                value
                for value in (colors or [])
                if isinstance(value, str)
            )
            if isinstance(colors, list)
            else (),
            legalities={
                str(key).lower(): str(value)
                for key, value in legalities.items()
            }
            if isinstance(legalities, dict)
            else {},
            scryfall_id=_optional_str(payload.get("scryfall_id")),
            scryfall_oracle_id=_optional_str(
                payload.get("scryfall_oracle_id")
                or payload.get("scryfallOracleId")
                or payload.get("oracle_id")
                or payload.get("oracleId")
            ),
            set_code=_optional_str(payload.get("set_code") or payload.get("setCode")),
            collector_number=_optional_str(payload.get("collector_number") or payload.get("collectorNumber")),
        )

    def classify_card(self, card: RemovalCard | CardRecord | dict[str, Any] | None) -> RemovalClassification:
        if card is None:
            return RemovalClassification(False)
        if isinstance(card, CardRecord):
            removal_card = _card_from_record(card)
        elif isinstance(card, RemovalCard):
            removal_card = card
        elif isinstance(card, dict):
            removal_card = self.card_from_payload(card)
            if removal_card is None:
                return RemovalClassification(False)
        else:
            return RemovalClassification(False)

        seeded = self._seed.get(_normalize_name(removal_card.name))
        if seeded is not None:
            tags = tuple(_unique([*(seeded.get("tags") or []), *_modal_tags(removal_card.oracle_text)]))
            return RemovalClassification(
                included=True,
                group=str(seeded.get("group") or "spot_removal"),
                category=str(seeded.get("category") or "curated"),
                confidence=str(seeded.get("confidence") or "curated"),
                tags=tags,
                reasons=("curated seed",),
                playaround=_optional_str(seeded.get("playaround")),
                modal=bool({"modal", "spree"} & set(tags)) or _looks_modal(removal_card.oracle_text),
            )

        return classify_text(
            removal_card.name,
            removal_card.type_line,
            removal_card.oracle_text,
        )


def classify_text(
    name: str | None,
    type_line: str | None,
    oracle_text: str | None,
) -> RemovalClassification:
    text = _normalized_text(" ".join(value for value in (name, type_line, oracle_text) if value))
    oracle = _normalized_text(oracle_text or "")
    type_text = _normalized_text(type_line or "")
    if not text:
        return RemovalClassification(False)

    tags: list[str] = []
    reasons: list[str] = []
    modal = _looks_modal(oracle_text)
    if modal:
        tags.append("modal")

    if _is_likely_land_only(type_text, oracle):
        return RemovalClassification(False)

    if _is_board_wipe_text(oracle):
        tags.extend(_effect_tags(oracle))
        tags.append("sweeper")
        reasons.append("mass removal text")
        return _classification("board_wipe", _wipe_category(oracle), tags, reasons, modal, "high")

    if "counter target" in oracle or "counter up to" in oracle:
        tags.append("counter")
        reasons.append("counterspell text")
        return _classification("counterspell", "counterspell", tags, reasons, modal, "high")

    if _is_bounce_text(oracle):
        tags.append("bounce")
        reasons.append("return-to-hand/library text")
        return _classification("bounce_tempo", "bounce", tags, reasons, modal, "high")

    if _is_edict_text(oracle):
        tags.extend(["sacrifice", "edict"])
        reasons.append("edict sacrifice text")
        return _classification("spot_removal", "edict", tags, reasons, modal, "medium")

    if _is_spot_removal_text(oracle):
        tags.extend(_effect_tags(oracle))
        reasons.append("targeted removal text")
        return _classification("spot_removal", _spot_category(oracle), tags, reasons, modal, "medium" if modal else "high")

    if _is_narrow_answer_text(oracle):
        tags.extend(_effect_tags(oracle))
        reasons.append("artifact/enchantment/permanent answer text")
        return _classification("spot_removal", "artifact_enchantment", tags, reasons, modal, "medium")

    if _is_activated_damage_text(oracle, type_text):
        tags.extend(["damage", "activated"])
        reasons.append("activated damage text")
        return _classification("spot_removal", "activated_damage", tags, reasons, modal, "medium")

    return RemovalClassification(False)


def card_key_for_name(name: str, arena_id: int | None = None) -> str:
    return _card_key(name, arena_id)


def load_default_classifier() -> RemovalClassifier:
    return RemovalClassifier.from_default_card_db()


def _classification(
    group: str,
    category: str,
    tags: Iterable[str],
    reasons: Iterable[str],
    modal: bool,
    confidence: str,
) -> RemovalClassification:
    return RemovalClassification(
        included=True,
        group=group,
        category=category,
        confidence=confidence,
        tags=tuple(_unique(tags)),
        reasons=tuple(_unique(reasons)),
        modal=modal,
    )


def _load_seed(seed_path: str | Path) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(Path(seed_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cards = payload.get("cards") if isinstance(payload, dict) else None
    if not isinstance(cards, dict):
        return {}
    return {
        _normalize_name(str(name)): value
        for name, value in cards.items()
        if isinstance(value, dict)
    }


def _catalog_name_keys(name: str) -> list[str]:
    keys = [_normalize_name(name)]
    for separator in ("//", "/"):
        if separator not in name:
            continue
        for part in name.split(separator):
            key = _normalize_name(part)
            if key:
                keys.append(key)
    return _unique(keys)


def _card_from_record(record: CardRecord, override_name: str | None = None) -> RemovalCard:
    name = override_name or record.name
    return RemovalCard(
        card_key=_card_key(name, record.arena_id),
        arena_id=record.arena_id,
        name=name,
        type_line=record.type_line,
        oracle_text=record.oracle_text,
        mana_cost=record.mana_cost,
        mana_value=record.mana_value,
        colors=record.colors,
        legalities=record.legalities,
        scryfall_id=record.scryfall_id,
        scryfall_oracle_id=record.scryfall_oracle_id,
        set_code=record.set_code,
        collector_number=record.collector_number,
    )


def _is_board_wipe_text(oracle: str) -> bool:
    if not oracle:
        return False
    patterns = (
        "destroy all creatures",
        "destroy all other creatures",
        "destroy all creatures your opponents control",
        "destroy all creatures target opponent controls",
        "destroy all nonland",
        "destroy each creature",
        "exile all creatures",
        "exile each creature",
        "airbend all other creatures",
        "airbend each creature",
        "return all creatures to their owners' hands",
        "return all nonland permanents to their owners' hands",
        "return all permanents to their owners' hands",
        "sacrifices all other creatures",
        "destroy all nonland permanents",
        "exile all nonland permanents",
        "destroy all artifacts",
        "destroy each artifact",
        "destroy all enchantments",
        "destroy each enchantment",
        "exile all artifacts",
        "exile each artifact",
        "exile all enchantments",
        "exile each enchantment",
        "all creatures get -",
        "each creature gets -",
        "each other creature gets -",
        "-1/-1 counter on each creature",
        "-1/-1 counters on each creature",
        "deals 2 damage to each creature",
        "deals 3 damage to each creature",
        "deals 4 damage to each creature",
        "damage to each creature",
    )
    return any(pattern in oracle for pattern in patterns) or bool(
        re.search(r"(destroy|exile|airbend) (all|each) .{0,60}(creature|nonland permanent|planeswalker|artifact|enchantment)", oracle)
        or re.search(r"return all .{0,60}(creature|nonland permanent|permanent).{0,60}owners?' hands", oracle)
        or re.search(r"each player .{0,80}sacrifices? all other creatures", oracle)
        or re.search(r"sacrifices? all other creatures", oracle)
        or re.search(r"put (a|one|two|three|four|x|[0-9]+) -1/-1 counters? on each creature", oracle)
        or re.search(r"each (other )?creature gets -x/-x", oracle)
        or re.search(r"deals [0-9x]+ damage to each (creature|creature and each planeswalker)", oracle)
        or re.search(r"deals [0-9x]+ damage to each .{0,60}and each creature .{0,40}control", oracle)
        or re.search(r"deals [0-9x]+ damage to each creature .{0,40}control", oracle)
    )


def _is_spot_removal_text(oracle: str) -> bool:
    if not oracle:
        return False
    target_patterns = (
        "destroy target creature",
        "destroy target tapped creature",
        "destroy target nonblack creature",
        "destroy target nonland permanent",
        "destroy target attacking creature",
        "destroy target blocking creature",
        "destroy target creature or planeswalker",
        "destroy target creature or battle",
        "destroy target artifact, creature, or enchantment",
        "destroy target creature, enchantment, or planeswalker",
        "destroy target creature or enchantment",
        "destroy target planeswalker",
        "destroy target artifact or enchantment",
        "exile target creature",
        "exile target nonland permanent",
        "exile target tapped creature",
        "exile target attacking creature",
        "exile target creature or planeswalker",
        "exile target creature or battle",
        "exile target artifact, creature, or enchantment",
        "exile target artifact or enchantment",
        "exile target permanent",
        "target creature gets -",
        "target creature an opponent controls gets -",
        "deals 1 damage to any target",
        "deals 2 damage to any target",
        "deals 3 damage to any target",
        "deals 4 damage to any target",
        "deals 5 damage to any target",
        "deals 1 damage to target creature",
        "deals 2 damage to target creature",
        "deals 3 damage to target creature",
        "deals 4 damage to target creature",
        "deals 5 damage to target creature",
        "target opponent sacrifices a creature",
        "target player sacrifices a creature",
        "enchanted creature gets -",
        "enchant creature an opponent controls",
        "when this enters, exile target",
        "when this creature enters, destroy target",
        "when this creature enters, exile target",
        "when this enchantment enters, exile target",
        "when this artifact enters, exile target",
    )
    if any(pattern in oracle for pattern in target_patterns):
        return True
    return bool(
        re.search(r"deals x damage to (any target|target creature|target creature or planeswalker|target creature or battle)", oracle)
        or re.search(r"deals [0-9x]+ damage divided as you choose among .*target (creatures?|planeswalkers?|battles?)", oracle)
        or re.search(r"target creature gets -x/-x", oracle)
        or re.search(r"(destroy|exile) (another )?target (attacking or blocking creature|creature|planeswalker|battle|nonland permanent|permanent)", oracle)
        or re.search(r"(destroy|exile) up to one target (creature|planeswalker|battle|nonland permanent|artifact|enchantment)", oracle)
    )


def _is_narrow_answer_text(oracle: str) -> bool:
    return any(
        pattern in oracle
        for pattern in (
            "destroy target artifact",
            "destroy target enchantment",
            "exile target artifact",
            "exile target enchantment",
            "destroy up to one target artifact",
            "destroy up to one target enchantment",
        )
    )


def _is_bounce_text(oracle: str) -> bool:
    return any(
        pattern in oracle
        for pattern in (
            "return target creature",
            "return target nonland permanent",
            "return target permanent",
            "return up to one target creature",
            "put target creature on top of",
            "put target attacking or blocking creature on top of",
            "put target nonland permanent on top of",
            "owner puts target",
        )
    )


def _is_edict_text(oracle: str) -> bool:
    return any(
        pattern in oracle
        for pattern in (
            "each opponent sacrifices a creature",
            "each opponent sacrifices a creature or planeswalker",
            "each opponent sacrifices a nonland permanent",
            "each opponent sacrifices an artifact",
            "each player sacrifices a creature",
            "target opponent sacrifices a creature",
            "target opponent sacrifices a creature or planeswalker",
            "target opponent sacrifices a nonland permanent",
            "target player sacrifices a creature",
            "target player sacrifices a nonland permanent",
            "opponent sacrifices a creature",
        )
    )


def _is_activated_damage_text(oracle: str, type_text: str) -> bool:
    if "creature" not in type_text:
        return False
    return "{ot}" in oracle and "deals 1 damage to any target" in oracle


def _is_likely_land_only(type_text: str, oracle: str) -> bool:
    if "land" not in type_text:
        return False
    return not any(pattern in oracle for pattern in ("destroy target", "exile target", "damage to", "return target"))


def _wipe_category(oracle: str) -> str:
    if "airbend" in oracle:
        return "sweeper_airbend"
    if "sacrifice" in oracle:
        return "sweeper_sacrifice"
    if "return all" in oracle or "owners' hands" in oracle:
        return "sweeper_bounce"
    if "exile" in oracle:
        return "sweeper_exile"
    if "damage" in oracle:
        return "sweeper_damage"
    if "gets -" in oracle or "-1/-1 counter" in oracle:
        return "sweeper_shrink"
    return "sweeper_destroy"


def _spot_category(oracle: str) -> str:
    if "exile" in oracle:
        return "exile"
    if "return" in oracle or "owner's hand" in oracle:
        return "bounce"
    if "damage" in oracle:
        return "damage"
    if "sacrifice" in oracle:
        return "edict"
    if "gets -" in oracle:
        return "shrink"
    return "destroy"


def _effect_tags(oracle: str) -> list[str]:
    tags: list[str] = []
    for needle, tag in (
        ("destroy", "destroy"),
        ("exile", "exile"),
        ("damage", "damage"),
        ("return", "bounce"),
        ("airbend", "airbend"),
        ("sacrifice", "sacrifice"),
        ("gets -", "shrink"),
        ("-1/-1 counter", "shrink"),
        ("artifact", "artifact"),
        ("enchantment", "enchantment"),
    ):
        if needle in oracle:
            tags.append(tag)
    return tags


def _modal_tags(oracle_text: str | None) -> list[str]:
    text = _normalized_text(oracle_text or "")
    tags: list[str] = []
    if "spree" in text:
        tags.append("spree")
    if _looks_modal(oracle_text):
        tags.append("modal")
    return tags


def _looks_modal(oracle_text: str | None) -> bool:
    text = oracle_text or ""
    lowered = text.lower()
    return "choose one" in lowered or "choose two" in lowered or "spree" in lowered or " — " in text or "•" in text


def _normalized_text(value: str) -> str:
    lowered = value.lower().replace("−", "-").replace("—", " — ")
    lowered = lowered.replace("{ot}", "{ot}").replace("{tap}", "{ot}")
    return re.sub(r"\s+", " ", lowered).strip()


def _normalize_name(value: str | None) -> str:
    text = (value or "").lower()
    text = text.replace("’", "'")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _card_key(name: str, arena_id: int | None = None) -> str:
    if arena_id is not None:
        return f"arena:{arena_id}"
    token = re.sub(r"[^a-z0-9]+", "-", _normalize_name(name))
    return f"name:{token.strip('-') or 'unknown'}"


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


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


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
