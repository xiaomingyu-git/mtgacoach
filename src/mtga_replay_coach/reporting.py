from __future__ import annotations

import re
from typing import Any

from mtga_replay_coach.localization import DEFAULT_LOCALE


def report_export_payload(detail: dict[str, Any]) -> dict[str, str]:
    game = detail.get("game", {})
    match_id = str(game.get("match_id") or "game")
    return {
        "filename": f"{_filename_safe(match_id)}-replay-coach.md",
        "markdown": markdown_report_from_detail(detail),
    }


def validation_report_export_payload(import_payload: dict[str, Any]) -> dict[str, str]:
    import_id = str(import_payload.get("import_id") or "import")
    return {
        "filename": f"{_filename_safe(import_id)}-parser-validation.md",
        "markdown": markdown_validation_report_from_import(import_payload),
    }


def markdown_validation_report_from_import(import_payload: dict[str, Any]) -> str:
    report = import_payload.get("validation_report")
    summary = report.get("summary", {}) if isinstance(report, dict) else {}
    lines = [
        f"# MTG Arena 日志解析校验 · {import_payload.get('import_id', '未知导入')}",
        "",
        "## 导入信息",
        f"- 来源：{import_payload.get('path') or '未知'}",
        f"- 日志文件：{len(import_payload.get('paths') or []) or 1}",
        f"- 日志条目：{import_payload.get('entries', '未知')}",
        f"- JSON 条目：{import_payload.get('json_entries', '未知')}",
        f"- 详细日志：{DEFAULT_LOCALE.label(import_payload.get('detailed_logs', '未知'))}",
        f"- 卡牌记录：{import_payload.get('card_records') or '无'}",
        "",
        "## 摘要",
        f"- 扫描到的对局：{summary.get('games_scanned', 0)}",
        f"- 标准排位 BO1 对局：{summary.get('ranked_bo1_standard_games', 0)}",
        f"- 标准排位 BO1 败局：{summary.get('ranked_bo1_standard_losses', 0)}",
        f"- 复盘对局：{summary.get('review_games', 0)}",
        f"- 证据覆盖：{_coverage_counts_text(summary.get('coverage_counts'))}",
        "- 证据汇总："
        f"{summary.get('combat_events', 0)} 个战斗事件，"
        f"{summary.get('combat_snapshot_cards', 0)} 张带战斗标记的牌，"
        f"{summary.get('damage_assignment_cards', 0)} 张含伤害分配的牌, "
        f"{summary.get('marked_damage_cards', 0)} 张带伤害标记的牌，"
        f"{summary.get('multi_blocker_attackers', 0)} 个被多个生物阻挡的攻击者，"
        f"{summary.get('non_player_attack_targets', 0)} 个战役或鹏洛客目标",
    ]
    _append_validation_list(
        lines,
        "真实日志中的证据缺口",
        report.get("missing_real_log_cases") if isinstance(report, dict) else [],
    )
    warning_counts = report.get("warning_counts") if isinstance(report, dict) else {}
    lines.extend(["", "## 解析警告"])
    if isinstance(warning_counts, dict) and warning_counts:
        for warning, count in sorted(warning_counts.items()):
            lines.append(f"- {count}x {DEFAULT_LOCALE.prose(warning)}")
    else:
        lines.append("- 无。")

    lines.extend(["", "## 对局证据"])
    games = report.get("games") if isinstance(report, dict) else []
    if isinstance(games, list) and games:
        for game in games:
            if not isinstance(game, dict):
                continue
            lines.append(
                f"- {game.get('match_id', '未知对局')}: "
                f"{DEFAULT_LOCALE.label(game.get('result', '未知'))}，{game.get('turns', '未知')} 回合，"
                f"覆盖程度 {DEFAULT_LOCALE.label(game.get('coverage_level', '未知'))}，"
                f"{game.get('reduced_timeline_events', 0)} 个归纳事件，"
                f"{game.get('snapshots', 0)} 个快照，"
                f"{game.get('damage_assignment_cards', 0)} 张含伤害分配的牌, "
                f"{game.get('multi_blocker_attackers', 0)} 个被多个生物阻挡的攻击者，"
                f"{game.get('non_player_attack_targets', 0)} 个战役或鹏洛客目标"
            )
    else:
        lines.append("- 没有符合筛选条件的复盘对局。")
    return "\n".join(lines).rstrip() + "\n"


def markdown_report_from_detail(detail: dict[str, Any]) -> str:
    game = detail.get("game", {})
    analysis = detail.get("analysis", {})
    lines = [
        f"# MTG Arena 对局复盘 · {game.get('match_id', '未知对局')}",
        "",
        "## 对局",
        f"- 结果：{DEFAULT_LOCALE.label(game.get('result', '未知'))}",
        f"- 队列：{DEFAULT_LOCALE.label(game.get('queue') or game.get('event_id') or '未知')}",
        f"- 回合：{game.get('max_turn', '未知')}",
        f"- 标准排位 BO1：{_yes_no(game.get('ranked_bo1_standard_candidate'))}",
        "",
    ]
    lines.extend(["## 日志中的对局统计", ""])
    _append_log_stats(lines, game.get("log_stats"))
    lines.extend(
        [
            "",
            "## 摘要",
            DEFAULT_LOCALE.prose(analysis.get("game_summary") or "暂无摘要。"),
            "",
        ]
    )

    deck = detail.get("deck", [])
    if isinstance(deck, list) and deck:
        lines.extend(["## 我方牌表", ""])
        for card in deck:
            if not isinstance(card, dict):
                continue
            label = card.get("label") or card.get("card_name") or f"card grp {card.get('card_id')}"
            lines.append(f"- {card.get('count', 0)}x {label}")
        lines.append("")

    snapshots = detail.get("snapshots", [])
    if isinstance(snapshots, list) and snapshots:
        lines.extend(["## 最终场面快照"])
        lines.extend(_snapshot_lines(snapshots[-1], game))
        lines.append("")

    _append_parser_evidence(lines, detail.get("parser_evidence") or game.get("parser_evidence"))
    lines.extend(["", "## 关键时刻"])
    pivots = analysis.get("pivotal_moments", [])
    if pivots:
        for index, pivot in enumerate(pivots, start=1):
            turn = f"T{pivot.get('turn')}" if pivot.get("turn") else "--"
            lines.extend(
                [
                    f"{index}. {turn} [{DEFAULT_LOCALE.label(pivot.get('category', 'pivot'))}] {DEFAULT_LOCALE.prose(pivot.get('summary', ''))}",
                    f"   - 评分：{pivot.get('score', '未知')}",
                    f"   - 置信度：{DEFAULT_LOCALE.label(pivot.get('confidence', '未知'))}",
                ]
            )
            evidence = pivot.get("evidence") or []
            for item in evidence:
                lines.append(f"   - 证据：{DEFAULT_LOCALE.prose(item)}")
            snapshot = _snapshot_for_pivot(detail, pivot)
            if snapshot is not None:
                for item in _snapshot_lines(snapshot, game):
                    lines.append(f"   - {DEFAULT_LOCALE.prose(item)}")
    else:
        lines.append("- 未找到关键时刻。")

    timeline = detail.get("reduced_timeline", [])
    lines.extend(["", "## 归纳时间线"])
    if timeline:
        for event in timeline:
            turn = f"T{event.get('turn')}" if event.get("turn") else "--"
            lines.append(
                f"- {turn} [{DEFAULT_LOCALE.label(event.get('kind', 'event'))}] {DEFAULT_LOCALE.prose(event.get('summary', ''))}"
            )
    else:
        lines.append("- 没有可用的归纳时间线事件。")

    return "\n".join(lines).rstrip() + "\n"


def _append_list(lines: list[str], title: str, items: Any) -> None:
    lines.extend(["", f"## {title}"])
    if isinstance(items, list) and items:
        for item in items:
            lines.append(f"- {DEFAULT_LOCALE.prose(item)}")
    else:
        lines.append("- 无。")


def _append_log_stats(lines: list[str], stats: Any) -> None:
    if not isinstance(stats, dict):
        lines.append("- 日志未提供可统计的数据。")
        return
    if stats.get("first_active_label"):
        lines.append(f"- 观察到的先手：{DEFAULT_LOCALE.label(stats.get('first_active_label'))}")
    if stats.get("winner_label"):
        lines.append(f"- 日志记录的胜者：{DEFAULT_LOCALE.label(stats.get('winner_label'))}")
    seats = stats.get("seats")
    if isinstance(seats, list) and seats:
        for seat in seats:
            if not isinstance(seat, dict):
                continue
            lines.append(
                "- "
                f"{DEFAULT_LOCALE.label(seat.get('label')) or '座位'}: "
                f"{seat.get('cards_drawn', 0)} 次抓牌，"
                f"{seat.get('spells_cast', 0)} 次施法，"
                f"{seat.get('lands_played', 0)} 次下地，"
                f"{seat.get('mulligan_choices', 0)} 次起手牌决定，"
                f"生命值 {seat.get('first_life_total', '?')} -> {seat.get('last_life_total', '?')} "
                f"（失去 {seat.get('life_lost', 0)}，获得 {seat.get('life_gained', 0)}）"
            )
    limitations = stats.get("limitations")
    if isinstance(limitations, list) and limitations:
        for limitation in limitations:
            lines.append(f"- 局限：{DEFAULT_LOCALE.prose(limitation)}")


def _append_validation_list(lines: list[str], title: str, items: Any) -> None:
    lines.extend(["", f"## {title}"])
    if isinstance(items, list) and items:
        for item in items:
            lines.append(f"- {DEFAULT_LOCALE.prose(item)}")
    else:
        lines.append("- 无。")


def _coverage_counts_text(value: Any) -> str:
    if not isinstance(value, dict) or not value:
        return "无"
    return ", ".join(
        f"{DEFAULT_LOCALE.label(level)}={count}"
        for level, count in sorted(value.items(), key=lambda item: str(item[0]))
    )


def _append_parser_evidence(lines: list[str], evidence: Any) -> None:
    lines.extend(["", "## 解析证据"])
    if not isinstance(evidence, dict):
        lines.append("- 没有解析证据摘要。")
        return
    lines.append(f"- 证据覆盖：{DEFAULT_LOCALE.label(evidence.get('coverage_level', '未知'))}")
    lines.append(
        "- 统计："
        f"{evidence.get('reduced_timeline_events', 0)} 个归纳事件，"
        f"{evidence.get('snapshots', 0)} 个快照，"
        f"{evidence.get('combat_events', 0)} 个战斗事件，"
        f"{evidence.get('combat_snapshot_cards', 0)} 张带战斗标记的牌，"
        f"{evidence.get('damage_assignment_cards', 0)} 张含伤害分配的牌"
    )
    warnings = evidence.get("warnings")
    if isinstance(warnings, list) and warnings:
        for warning in warnings:
            lines.append(f"- 警告：{DEFAULT_LOCALE.prose(warning)}")
    else:
        lines.append("- 警告：无")


def _snapshot_for_pivot(detail: dict[str, Any], pivot: dict[str, Any]) -> dict[str, Any] | None:
    snapshots = detail.get("snapshots")
    timeline = detail.get("reduced_timeline")
    if not isinstance(snapshots, list) or not snapshots:
        return None
    if not isinstance(timeline, list):
        timeline = []
    event = _event_for_pivot(timeline, pivot)
    entry_index = event.get("entry_index") if isinstance(event, dict) else None
    turn = pivot.get("turn")
    selected = snapshots[0]
    if isinstance(entry_index, int):
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                continue
            snapshot_entry = snapshot.get("entry_index")
            if isinstance(snapshot_entry, int) and snapshot_entry <= entry_index:
                selected = snapshot
            elif isinstance(snapshot_entry, int):
                break
        return selected if isinstance(selected, dict) else None
    if isinstance(turn, int):
        for snapshot in snapshots:
            if not isinstance(snapshot, dict):
                continue
            snapshot_turn = snapshot.get("turn")
            if isinstance(snapshot_turn, int) and snapshot_turn <= turn:
                selected = snapshot
            elif isinstance(snapshot_turn, int):
                break
    return selected if isinstance(selected, dict) else None


def _event_for_pivot(timeline: list[Any], pivot: dict[str, Any]) -> dict[str, Any] | None:
    summary = pivot.get("summary")
    turn = pivot.get("turn")
    candidates = [
        event
        for event in timeline
        if isinstance(event, dict) and (turn is None or event.get("turn") == turn)
    ]
    for event in candidates:
        if event.get("summary") == summary:
            return event
    if isinstance(summary, str):
        prefix = summary.rstrip(".")
        for event in candidates:
            event_summary = event.get("summary")
            if isinstance(event_summary, str) and event_summary.startswith(prefix):
                return event
    evidence = pivot.get("evidence")
    if isinstance(evidence, list):
        evidence_set = {item for item in evidence if isinstance(item, str)}
        for event in candidates:
            if _event_line(event) in evidence_set:
                return event
    return candidates[-1] if candidates else None


def _snapshot_lines(snapshot: dict[str, Any], game: dict[str, Any]) -> list[str]:
    turn = f"T{snapshot.get('turn')}" if snapshot.get("turn") else "--"
    phase = " ".join(
        str(part)
        for part in (snapshot.get("phase"), snapshot.get("step"))
        if part
    )
    lines = [f"Snapshot: {turn}{f' {phase}' if phase else ''}"]
    life = _seat_number_map(snapshot.get("life_totals"), game)
    if life:
        lines.append(f"Life: {life}")
    hands = _seat_number_map(snapshot.get("hand_counts"), game)
    if hands:
        lines.append(f"手牌数：{hands}")
    battlefield = _grouped_cards_line(snapshot.get("battlefield"), game)
    if battlefield:
        lines.append(f"战场：{battlefield}")
    stack = _flat_cards_line(snapshot.get("stack"))
    if stack:
        lines.append(f"堆叠：{stack}")
    exile = _flat_cards_line(snapshot.get("exile"), limit=4)
    if exile:
        lines.append(f"放逐区：{exile}")
    return lines


def _seat_number_map(value: Any, game: dict[str, Any]) -> str:
    if not isinstance(value, dict):
        return ""
    return ", ".join(
        f"{_seat_label(seat, game)} {number}"
        for seat, number in sorted(value.items(), key=lambda item: str(item[0]))
    )


def _grouped_cards_line(value: Any, game: dict[str, Any]) -> str:
    if not isinstance(value, dict):
        return ""
    pieces: list[str] = []
    for seat, cards in sorted(value.items(), key=lambda item: str(item[0])):
        labels = _card_labels(cards)
        if labels:
            pieces.append(f"{_seat_label(seat, game)}: {labels}")
    return "; ".join(pieces)


def _flat_cards_line(value: Any, limit: int = 6) -> str:
    return _card_labels(value, limit=limit)


def _card_labels(value: Any, limit: int = 6) -> str:
    if not isinstance(value, list):
        return ""
    labels = [
        str(card.get("label") or card.get("card_name") or f"card grp {card.get('card_id')}")
        for card in value
        if isinstance(card, dict)
    ]
    if not labels:
        return ""
    if len(labels) > limit:
        return ", ".join(labels[:limit]) + f"，另有 {len(labels) - limit} 张"
    return ", ".join(labels)


def _seat_label(seat: Any, game: dict[str, Any]) -> str:
    try:
        seat_id = int(seat)
    except (TypeError, ValueError):
        return f"座位 {seat}"
    if seat_id == game.get("player_seat_id"):
        return "我方"
    if seat_id == game.get("opponent_seat_id"):
        return "对手"
    return f"座位 {seat_id}"


def _event_line(event: dict[str, Any]) -> str:
    turn = f"T{event.get('turn')}" if event.get("turn") else "--"
    return f"{turn} [{DEFAULT_LOCALE.label(event.get('kind'))}] {DEFAULT_LOCALE.prose(event.get('summary') or '')}"


def _filename_safe(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned or "game"


def _yes_no(value: Any) -> str:
    return "是" if bool(value) else "否"
