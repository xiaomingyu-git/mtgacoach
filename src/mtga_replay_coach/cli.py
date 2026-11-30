from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from mtga_replay_coach.analysis import GameAnalysis, analyze_game
from mtga_replay_coach.archiver import DEFAULT_ARCHIVE_DIR, archive_existing_logs
from mtga_replay_coach.card_catalog import (
    DEFAULT_STANDARD_MTGJSON_URL,
    CardCatalog,
    CardCatalogError,
    build_card_catalog,
    default_card_source,
)
from mtga_replay_coach.evidence import parser_evidence_payload
from mtga_replay_coach.localization import DEFAULT_LOCALE
from mtga_replay_coach.log_parser import (
    ArenaLogParser,
    GameSummary,
    default_log_paths,
    newest_games_first,
)
from mtga_replay_coach.knowledge import meta_snapshot_status
from mtga_replay_coach.paths import DEFAULT_CARD_DB_PATH
from mtga_replay_coach.serializers import snapshot_payload
from mtga_replay_coach.storage import DEFAULT_STORAGE_PATH, ReviewStore
from mtga_replay_coach.validation import validation_report_payload


class ChineseHelpFormatter(argparse.HelpFormatter):
    def start_section(self, heading: str | None) -> None:
        headings = {"positional arguments": "位置参数", "options": "选项"}
        super().start_section(headings.get(heading, heading))

    def add_usage(self, usage: Any, actions: Any, groups: Any, prefix: str | None = None) -> None:
        super().add_usage(usage, actions, groups, prefix=prefix or "用法：")


class ChineseArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", ChineseHelpFormatter)
        super().__init__(*args, **kwargs, add_help=False)
        self.add_argument("-h", "--help", action="help", help="显示帮助并退出。")


def main(argv: Sequence[str] | None = None) -> int:
    parser = ChineseArgumentParser(prog="mtga_replay_coach", description="MTG Arena 对局复盘与日志工具")
    subparsers = parser.add_subparsers(dest="command")

    parse_parser = subparsers.add_parser("parse", help="解析 MTG Arena 日志。")
    parse_parser.add_argument(
        "path",
        nargs="?",
        help="Player.log 或 Player-prev.log 的路径。默认查找当前系统的 Arena 日志。",
    )
    parse_parser.add_argument(
        "--standard-ranked-only",
        action="store_true",
        help="仅显示可能属于标准排位 BO1 的对局。",
    )
    parse_parser.add_argument(
        "--losses-only",
        action="store_true",
        help="仅显示解析为败局的对局。",
    )
    parse_parser.add_argument(
        "--timeline",
        help="按从 0 开始的序号或对局 ID 输出时间线。",
    )
    parse_parser.add_argument(
        "--reduced-timeline",
        help="按从 0 开始的序号或对局 ID 输出归纳时间线。",
    )
    parse_parser.add_argument(
        "--snapshot",
        help="按从 0 开始的序号或对局 ID 输出场面快照。",
    )
    parse_parser.add_argument(
        "--snapshot-index",
        type=int,
        default=-1,
        help="要显示的快照序号，从 0 开始。默认显示最后一个快照。",
    )
    parse_parser.add_argument(
        "--timeline-limit",
        type=int,
        help="限制输出的时间线事件数。",
    )
    parse_parser.add_argument(
        "--json-output",
        help="将解析摘要写入指定 JSON 文件。",
    )
    parse_parser.add_argument(
        "--card-db",
        help="精简卡库或 MTGJSON 卡牌数据的路径或网址。",
    )
    parse_parser.add_argument(
        "--limit",
        type=int,
        help="限制输出的对局摘要数量。",
    )
    parse_parser.add_argument(
        "--redact-names",
        action="store_true",
        help="在终端输出中隐藏双方玩家名称。",
    )
    parse_parser.add_argument(
        "--include-previous-logs",
        action="store_true",
        help="使用默认 Player.log 路径时，同时读取 Player-prev.log。",
    )
    parse_parser.add_argument(
        "--list-defaults",
        action="store_true",
        help="列出默认 Arena 日志路径后退出。",
    )

    card_parser = subparsers.add_parser(
        "build-card-db",
        help="用 Arena 或 MTGJSON 数据构建精简卡库。",
    )
    card_parser.add_argument(
        "source",
        nargs="?",
        help=(
            "Arena Raw_CardDatabase .mtga 文件、精简卡库或 MTGJSON 数据源。"
            "优先使用本地 Arena 卡库，否则使用 "
            f"{DEFAULT_STANDARD_MTGJSON_URL}."
        ),
    )
    card_parser.add_argument(
        "--output",
        default=str(DEFAULT_CARD_DB_PATH),
        help="精简卡库的输出路径。",
    )

    analyze_parser = subparsers.add_parser(
        "analyze",
        help="分析标准排位 BO1 对局并找出关键时刻。",
    )
    analyze_parser.add_argument(
        "path",
        nargs="?",
        help="Player.log 或 Player-prev.log 的路径。默认查找当前系统的 Arena 日志。",
    )
    analyze_parser.add_argument(
        "--card-db",
        help=(
            "精简卡库或 MTGJSON 卡牌数据的路径或网址。 "
            f"如存在则默认使用 {DEFAULT_CARD_DB_PATH}。"
        ),
    )
    analyze_parser.add_argument(
        "--game",
        default="0",
        help="筛选后的对局序号（从 0 开始）或对局 ID。默认选第 0 局。",
    )
    analyze_parser.add_argument(
        "--pivots",
        type=int,
        default=6,
        help="要显示的关键时刻数量上限。",
    )
    analyze_parser.add_argument(
        "--all-games",
        action="store_true",
        help="分析所有解析出的对局。",
    )
    analyze_parser.add_argument(
        "--include-wins",
        action="store_true",
        help="将胜局也纳入分析。",
    )
    analyze_parser.add_argument(
        "--include-previous-logs",
        action="store_true",
        help="使用默认 Player.log 路径时，同时读取 Player-prev.log。",
    )
    analyze_parser.add_argument(
        "--json-output",
        help="将分析结果写入指定 JSON 文件。",
    )
    analyze_parser.add_argument(
        "--redact-names",
        action="store_true",
        help="在终端输出中隐藏双方玩家名称。",
    )

    validate_parser = subparsers.add_parser(
        "validate",
        help="汇总日志解析的证据覆盖情况。",
    )
    validate_parser.add_argument(
        "path",
        nargs="?",
        help="Player.log 或 Player-prev.log 的路径。默认查找当前系统的 Arena 日志。",
    )
    validate_parser.add_argument(
        "--card-db",
        help=(
            "精简卡库或 MTGJSON 卡牌数据的路径或网址。 "
            f"如存在则默认使用 {DEFAULT_CARD_DB_PATH}。"
        ),
    )
    validate_parser.add_argument(
        "--all-games",
        action="store_true",
        help="校验所有解析出的对局。",
    )
    validate_parser.add_argument(
        "--include-wins",
        action="store_true",
        help="将胜局也纳入校验。",
    )
    validate_parser.add_argument(
        "--include-previous-logs",
        action="store_true",
        help="使用默认 Player.log 路径时，同时读取 Player-prev.log。",
    )
    validate_parser.add_argument(
        "--json-output",
        help="将校验报告写入指定 JSON 文件。",
    )

    archive_parser = subparsers.add_parser(
        "archive-logs",
        help="将当前 MTG Arena 日志归档到 ReplayCoach。",
    )
    archive_parser.add_argument(
        "path",
        nargs="?",
        help="Player.log 的路径。默认查找当前系统的 Arena 日志。",
    )
    archive_parser.add_argument(
        "--current-only",
        action="store_true",
        help="仅归档 Player.log。",
    )
    archive_parser.add_argument(
        "--archive-dir",
        default=str(DEFAULT_ARCHIVE_DIR),
        help=f"日志归档目录，默认为 {DEFAULT_ARCHIVE_DIR}。",
    )
    archive_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"归档元数据使用的 SQLite 数据库，默认为 {DEFAULT_STORAGE_PATH}。",
    )
    archive_parser.add_argument(
        "--json-output",
        help="将最新归档结果写入指定 JSON 文件。",
    )

    compact_parser = subparsers.add_parser(
        "compact-store",
        help="无损整理本地 SQLite 数据库中重复的对局和回放。",
    )
    compact_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"要整理的 SQLite 数据库，默认为 {DEFAULT_STORAGE_PATH}。",
    )
    compact_parser.add_argument(
        "--apply",
        action="store_true",
        help="执行整理。省略此选项时仅输出预演报告。",
    )
    compact_parser.add_argument(
        "--no-backup",
        action="store_true",
        help="跳过整理前的 SQLite 备份。",
    )
    compact_parser.add_argument(
        "--no-vacuum",
        action="store_true",
        help="跳过整理后的 VACUUM 操作。",
    )
    compact_parser.add_argument(
        "--json-output",
        help="将整理报告写入指定 JSON 文件。",
    )

    compress_parser = subparsers.add_parser(
        "compress-store",
        help="无损压缩已保存的对局、回放数据及归档日志。",
    )
    compress_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"要压缩的 SQLite 数据库，默认为 {DEFAULT_STORAGE_PATH}。",
    )
    compress_parser.add_argument(
        "--apply",
        action="store_true",
        help="执行压缩。省略此选项时仅输出预演报告。",
    )
    compress_parser.add_argument(
        "--no-backup",
        action="store_true",
        help="跳过压缩前的 SQLite 备份。",
    )
    compress_parser.add_argument(
        "--no-vacuum",
        action="store_true",
        help="跳过压缩后的 VACUUM 操作。",
    )
    compress_parser.add_argument(
        "--json-output",
        help="将压缩报告写入指定 JSON 文件。",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="离线检查 ReplayCoach 的本地运行条件。",
    )
    doctor_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"要检查的 SQLite 数据库，默认为 {DEFAULT_STORAGE_PATH}。",
    )
    doctor_parser.add_argument(
        "--card-db",
        default=str(DEFAULT_CARD_DB_PATH),
        help=f"要检查的精简卡库，默认为 {DEFAULT_CARD_DB_PATH}。",
    )
    doctor_parser.add_argument(
        "--scan-logs",
        action="store_true",
        help="解析当前默认日志并统计可复盘的标准排位 BO1 对局。",
    )
    doctor_parser.add_argument(
        "--strict",
        action="store_true",
        help="有环境检查警告时返回非零退出码。",
    )
    doctor_parser.add_argument(
        "--json-output",
        help="将环境检查报告写入指定 JSON 文件。",
    )

    app_parser = subparsers.add_parser(
        "app",
        help="启动 ReplayCoach 本地网页应用。",
    )
    app_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="监听地址，默认为 127.0.0.1。",
    )
    app_parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="监听端口，默认为 8765。",
    )
    app_parser.add_argument(
        "--open-browser",
        action="store_true",
        help="启动后用默认浏览器打开应用。",
    )

    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    if args.command == "parse":
        return _parse(args)
    if args.command == "build-card-db":
        return _build_card_db(args)
    if args.command == "analyze":
        return _analyze(args)
    if args.command == "validate":
        return _validate(args)
    if args.command == "archive-logs":
        return _archive_logs(args)
    if args.command == "compact-store":
        return _compact_store(args)
    if args.command == "compress-store":
        return _compress_store(args)
    if args.command == "doctor":
        return _doctor(args)
    if args.command == "app":
        return _app(args)
    parser.print_help()
    return 2


def _parse(args: argparse.Namespace) -> int:
    if args.list_defaults:
        for path in default_log_paths():
            marker = _path_status(path)
            print(f"{path} ({marker})")
        return 0

    paths = _resolve_paths(args.path, include_previous_logs=args.include_previous_logs)
    if not paths:
        print("未找到 MTG Arena 日志，请指定 Player.log 的路径。")
        for default_path in default_log_paths():
            print(f"已检查：{default_path}")
        return 1

    card_catalog = _load_card_catalog(args.card_db)
    if args.card_db and card_catalog is None:
        return 1

    parsed_logs = _parse_log_paths(paths, card_catalog=card_catalog)
    if parsed_logs is None:
        return 1
    games = _filtered_games(
        _merged_games(parsed_logs),
        standard_ranked_only=args.standard_ranked_only,
        losses_only=args.losses_only,
    )

    print(f"日志：{_paths_label(paths)}")
    print(f"日志条目：{sum(len(parsed.entries) for parsed in parsed_logs)}")
    print(f"JSON 条目：{sum(parsed.json_entry_count for parsed in parsed_logs)}")
    print(f"详细日志：{DEFAULT_LOCALE.label(_combined_detailed_logs(parsed_logs))}")
    if card_catalog is not None:
        print(f"卡牌记录：{len(card_catalog)}")
    print(f"找到的对局：{len(games)}")
    print()

    printed_games = games if args.limit is None else games[: max(args.limit, 0)]
    for index, game in enumerate(printed_games):
        _print_game_summary(index, game, redact_names=args.redact_names)

    if (
        args.timeline is not None
        or args.reduced_timeline is not None
        or args.snapshot is not None
    ):
        selector = (
            args.timeline
            if args.timeline is not None
            else (
                args.reduced_timeline
                if args.reduced_timeline is not None
                else args.snapshot
            )
        )
        selected = _select_game(games, selector)
        if selected is None:
            print(f"没有与该选择器匹配的对局：{selector!r}.")
            return 1
        print()
        if args.snapshot is not None:
            _print_snapshot(selected, index=args.snapshot_index)
        elif args.reduced_timeline is not None:
            _print_reduced_timeline(selected, limit=args.timeline_limit)
        else:
            _print_timeline(selected, limit=args.timeline_limit)

    if args.json_output:
        output_path = Path(args.json_output)
        output_path.write_text(
            json.dumps(
                {
                    "path": _paths_label(paths),
                    "paths": [str(path) for path in paths],
                    "entries": sum(len(parsed.entries) for parsed in parsed_logs),
                    "json_entries": sum(parsed.json_entry_count for parsed in parsed_logs),
                    "detailed_logs": _combined_detailed_logs(parsed_logs),
                    "games": [asdict(game) for game in games],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print()
        print(f"已写入 JSON 摘要：{output_path}")

    return 0


def _build_card_db(args: argparse.Namespace) -> int:
    source = args.source or default_card_source()
    output_path = Path(args.output)
    try:
        catalog = build_card_catalog(source, output_path)
    except (OSError, ValueError, EOFError, CardCatalogError) as exc:
        print(f"无法构建卡库：{exc}")
        return 1

    print(f"已写入 {len(catalog)} 条卡牌记录，路径：{output_path}")
    print(f"来源：{source}")
    return 0


def _analyze(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args.path, include_previous_logs=args.include_previous_logs)
    if not paths:
        print("未找到 MTG Arena 日志，请指定 Player.log 的路径。")
        for default_path in default_log_paths():
            print(f"已检查：{default_path}")
        return 1

    card_db = _analysis_card_db(args.card_db)
    card_catalog = _load_card_catalog(card_db)
    if card_db and card_catalog is None:
        return 1

    parsed_logs = _parse_log_paths(paths, card_catalog=card_catalog)
    if parsed_logs is None:
        return 1
    games = _filtered_games(
        _merged_games(parsed_logs),
        standard_ranked_only=not args.all_games,
        losses_only=not args.include_wins,
    )
    selected = _select_game(games, args.game)
    if selected is None:
        print(f"没有与分析选择器匹配的对局：{args.game!r}.")
        print(f"符合筛选条件的对局：{len(games)}")
        return 1

    analysis = analyze_game(selected, max_pivots=args.pivots)
    print(f"日志：{_paths_label(paths)}")
    print(f"详细日志：{DEFAULT_LOCALE.label(_combined_detailed_logs(parsed_logs))}")
    if card_catalog is not None:
        print(f"卡牌记录：{len(card_catalog)}")
    print()
    _print_game_summary(0, selected, redact_names=args.redact_names)
    print()
    _print_analysis(analysis)

    if args.json_output:
        output_path = Path(args.json_output)
        output_path.write_text(
            json.dumps(asdict(analysis), indent=2),
            encoding="utf-8",
        )
        print()
        print(f"已写入分析 JSON：{output_path}")

    return 0


def _validate(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args.path, include_previous_logs=args.include_previous_logs)
    if not paths:
        print("未找到 MTG Arena 日志，请指定 Player.log 的路径。")
        for default_path in default_log_paths():
            print(f"已检查：{default_path}")
        return 1

    card_db = _analysis_card_db(args.card_db)
    card_catalog = _load_card_catalog(card_db)
    if card_db and card_catalog is None:
        return 1

    parsed_logs = _parse_log_paths(paths, card_catalog=card_catalog)
    if parsed_logs is None:
        return 1
    games = _merged_games(parsed_logs)
    review_games = _filtered_games(
        games,
        standard_ranked_only=not args.all_games,
        losses_only=not args.include_wins,
    )
    report = validation_report_payload(games, review_games)

    print(f"日志：{_paths_label(paths)}")
    print(f"详细日志：{DEFAULT_LOCALE.label(_combined_detailed_logs(parsed_logs))}")
    if card_catalog is not None:
        print(f"卡牌记录：{len(card_catalog)}")
    print()
    _print_validation_report(report)

    if args.json_output:
        output_path = Path(args.json_output)
        output_path.write_text(
            json.dumps(report, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        print()
        print(f"已写入校验 JSON：{output_path}")

    return 0


def _archive_logs(args: argparse.Namespace) -> int:
    include_previous_logs = not args.current_only
    paths = _resolve_paths(args.path, include_previous_logs=include_previous_logs)
    if not paths:
        print("未找到 MTG Arena 日志，请指定 Player.log 的路径。")
        for default_path in default_log_paths():
            print(f"已检查：{default_path}")
        return 1
    payload = _archive_logs_once(args, paths, session_label="cli")
    if args.json_output:
        _write_json_output(args.json_output, payload, label="archive result")
    return 0


def _compact_store(args: argparse.Namespace) -> int:
    from mtga_replay_coach.maintenance import compact_review_store

    payload = compact_review_store(
        args.store,
        dry_run=not args.apply,
        backup=not args.no_backup,
        vacuum=not args.no_vacuum,
    )
    _print_compaction_report(payload)
    if args.json_output:
        _write_json_output(args.json_output, payload, label="compaction report")
    return 0


def _compress_store(args: argparse.Namespace) -> int:
    from mtga_replay_coach.maintenance import compress_review_store

    payload = compress_review_store(
        args.store,
        dry_run=not args.apply,
        backup=not args.no_backup,
        vacuum=not args.no_vacuum,
    )
    _print_compression_report(payload)
    if args.json_output:
        _write_json_output(args.json_output, payload, label="compression report")
    return 0


def _doctor(args: argparse.Namespace) -> int:
    payload = _doctor_payload(args)
    _print_doctor_payload(payload)
    if args.json_output:
        _write_json_output(args.json_output, payload, label="readiness audit")
    if payload["overall_status"] == "failed":
        return 1
    if args.strict and payload["overall_status"] == "warning":
        return 1
    return 0


def _doctor_payload(args: argparse.Namespace) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    summaries: dict[str, Any] = {}

    default_paths = default_log_paths()
    log_entries = [
        {"path": str(path), "status": _path_status(path)}
        for path in default_paths
    ]
    existing_logs = [item for item in log_entries if item["status"] == "exists"]
    summaries["default_logs"] = log_entries
    items.append(
        _doctor_item(
            "arena_logs",
            "Arena default logs",
            "ready" if existing_logs else "warn",
            (
                f"{len(existing_logs)} default log file(s) found."
                if existing_logs
                else "No default Arena logs found. Open MTGA once or pass explicit log paths in app/CLI workflows."
            ),
        )
    )

    card_db_path = Path(args.card_db)
    card_db_status = _path_status(card_db_path)
    summaries["card_db"] = {"path": str(card_db_path), "status": card_db_status}
    items.append(
        _doctor_item(
            "card_db",
            "精简卡库",
            "ready" if card_db_status == "exists" else "warn",
            (
                f"找到卡库 {card_db_path}。"
                if card_db_status == "exists"
                else f"缺少 {card_db_path}。构建卡库后即可补全卡名和牌表信息。"
            ),
        )
    )

    store_path = Path(args.store)
    store_existed = store_path.exists()
    try:
        store = ReviewStore(store_path)
        summaries["store"] = {"path": str(store_path), "preexisting": store_existed}
        items.append(
            _doctor_item(
                "store",
                "本地 SQLite 数据库",
                "ready",
                f"{'已有' if store_existed else '已初始化'}数据库 {store_path}。",
            )
        )
        _doctor_store_items(store, items, summaries)
    except Exception as exc:
        summaries["store"] = {"path": str(store_path), "error": str(exc)}
        items.append(
            _doctor_item(
                "store",
                "本地 SQLite 数据库",
                "missing",
                f"无法打开数据库 {store_path}: {exc}",
            )
        )

    if args.scan_logs:
        _doctor_scan_logs(args, items, summaries)

    overall = _doctor_overall_status(items)
    return {
        "overall_status": overall,
        "items": items,
        "summaries": summaries,
    }


def _doctor_store_items(
    store: ReviewStore,
    items: list[dict[str, Any]],
    summaries: dict[str, Any],
) -> None:
    archive_summary = store.raw_log_archive_summary()
    export_summary = store.llm_export_summary()
    reviews = store.list_imports()
    meta_snapshot = store.latest_meta_snapshot("standard_bo1")
    meta_status = meta_snapshot_status(meta_snapshot)

    summaries["archives"] = archive_summary
    summaries["exports"] = export_summary
    summaries["reviews"] = {"review_count": len(reviews)}
    summaries["meta"] = meta_status

    items.append(
        _doctor_item(
            "raw_archives",
            "原始日志归档",
            "ready" if archive_summary.get("archive_count") else "warn",
            (
                f"{archive_summary.get('archive_count', 0)} 个归档日志， {archive_summary.get('total_bytes', 0)} 字节。"
                if archive_summary.get("archive_count")
                else "暂无原始日志归档。可导入日志或运行 archive-logs。"
            ),
        )
    )
    items.append(
        _doctor_item(
            "saved_reviews",
            "已保存的复盘",
            "ready" if reviews else "warn",
            f"{len(reviews)} 条已保存的复盘。" if reviews else "暂无已保存的复盘。",
        )
    )
    items.append(
        _doctor_item(
            "meta_snapshot",
            "标准 BO1 环境快照",
            "ready" if meta_status.get("available") and not meta_status.get("expired") else "warn",
            (
                f"{meta_status.get('deck_count', 0)} 份牌表，来源：{meta_status.get('source_name') or 'meta source'}."
                if meta_status.get("available") and not meta_status.get("expired")
                else "暂无最新的标准 BO1 环境快照。请在设置中刷新或粘贴数据。"
            ),
        )
    )
    items.append(
        _doctor_item(
            "coach_packet_exports",
            "AI 复盘包导出",
            "ready",
            f"{export_summary.get('export_count', 0)} 个已保存的 ZIP 导出文件， {export_summary.get('total_bytes', 0)} 字节。",
        )
    )


def _doctor_scan_logs(
    args: argparse.Namespace,
    items: list[dict[str, Any]],
    summaries: dict[str, Any],
) -> None:
    paths = _resolve_paths(None, include_previous_logs=True)
    if not paths:
        summaries["log_scan"] = {"error": "未找到默认日志。"}
        items.append(
            _doctor_item(
                "log_scan",
                "当前日志解析",
                "warn",
                "未找到默认日志，已跳过。",
            )
        )
        return
    card_catalog = _load_card_catalog(args.card_db) if _path_status(Path(args.card_db)) == "exists" else None
    parsed_logs = _parse_log_paths(paths, card_catalog=card_catalog)
    if parsed_logs is None:
        summaries["log_scan"] = {"error": "无法解析当前默认日志。"}
        items.append(
            _doctor_item(
                "log_scan",
                "当前日志解析",
                "missing",
                "无法解析当前默认日志。",
            )
        )
        return
    games = _merged_games(parsed_logs)
    review_games = _filtered_games(games, standard_ranked_only=True, losses_only=True)
    summaries["log_scan"] = {
        "paths": [str(path) for path in paths],
        "games_scanned": len(games),
        "ranked_bo1_standard_losses": len(review_games),
        "detailed_logs": _combined_detailed_logs(parsed_logs),
    }
    items.append(
        _doctor_item(
            "log_scan",
            "当前日志解析",
            "ready" if review_games else "warn",
            (
                f"已解析 {len(games)} 局，其中 {len(review_games)} 局为标准排位 BO1 败局。"
                if review_games
                else f"已解析 {len(games)} 局，默认筛选条件下无标准排位 BO1 败局。"
            ),
        )
    )


def _doctor_item(identifier: str, label: str, status: str, detail: str) -> dict[str, str]:
    return {
        "id": identifier,
        "label": label,
        "status": status,
        "detail": detail,
    }


def _doctor_overall_status(items: list[dict[str, Any]]) -> str:
    statuses = {str(item.get("status")) for item in items}
    if "missing" in statuses:
        return "failed"
    if "warn" in statuses:
        return "warning"
    return "ready"


def _print_doctor_payload(payload: dict[str, Any]) -> None:
    print("ReplayCoach 环境检查")
    print(f"总体状态：{DEFAULT_LOCALE.label(payload.get('overall_status'))}")
    for item in payload.get("items") or []:
        print(f"[{DEFAULT_LOCALE.label(item.get('status'))}] {item.get('label')}: {item.get('detail')}")


def _archive_logs_once(
    args: argparse.Namespace,
    paths: list[Path],
    session_label: str,
) -> dict[str, Any]:
    store = ReviewStore(args.store)
    archives = archive_existing_logs(
        paths,
        archive_dir=args.archive_dir,
        session_label=session_label,
    )
    saved_archives = [store.save_raw_log_archive(archive) for archive in archives]
    payload = {
        "paths": [str(path) for path in paths],
        "archives": saved_archives,
        "summary": store.raw_log_archive_summary(),
    }
    _print_archive_result(payload, archive_dir=args.archive_dir, store_path=args.store)
    return payload


def _print_archive_result(
    payload: dict[str, Any],
    archive_dir: str,
    store_path: str,
) -> None:
    archives = payload.get("archives") or []
    summary = payload.get("summary") or {}
    print(f"已归档 {len(archives)} 个日志文件。")
    print(f"归档目录：{archive_dir}")
    print(f"数据库：{store_path}")
    for index, archive in enumerate(archives):
        print(
            f"[{index}] archive_id={archive.get('archive_id')} "
            f"size={archive.get('file_size')} source={archive.get('source_path')}"
        )
    print(
        "汇总："
        f"{summary.get('archive_count', 0)} 个归档日志， "
        f"{summary.get('total_bytes', 0)} 字节"
    )


def _print_compaction_report(payload: dict[str, Any]) -> None:
    before = payload.get("before") or {}
    after = payload.get("after") or {}
    plan = payload.get("plan") or {}
    applied = payload.get("applied") or {}
    print("ReplayCoach 数据库整理")
    print(f"模式：{'预演' if payload.get('dry_run') else '已执行'}")
    print(f"数据库：{payload.get('store_path')}")
    if payload.get("backup_path"):
        print(f"备份：{payload.get('backup_path')}")
    print(
        "计划："
        f"{plan.get('duplicate_game_rows', 0)} 条重复对局记录，"
        f"{plan.get('duplicate_external_artifact_rows', 0)} 条重复回放记录，"
        f"{plan.get('import_rows_to_delete', 0)} 条仅含重复数据的导入记录，"
        f"{plan.get('raw_archive_rows_to_repoint', 0)} 条原始归档记录。"
    )
    print(
        "常用 JSON 字节数："
        f"对局 {before.get('game_detail_json_bytes', 0)} -> {after.get('game_detail_json_bytes', 0)}, "
        f"回放 {before.get('external_artifact_payload_json_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_json_bytes', 0)}"
    )
    print(f"文件字节数：{before.get('file_bytes', 0)} -> {after.get('file_bytes', 0)}")
    if applied:
        print(
            "执行结果："
            f"已归档 {applied.get('archived_game_rows', 0)} 条对局记录, "
            f"已归档 {applied.get('archived_external_artifact_rows', 0)} 条回放记录, "
            f"已删除 {applied.get('deleted_import_rows', 0)} 条导入记录."
        )


def _print_compression_report(payload: dict[str, Any]) -> None:
    before = payload.get("before") or {}
    after = payload.get("after") or {}
    plan = payload.get("plan") or {}
    applied = payload.get("applied") or {}
    print("ReplayCoach 数据压缩")
    print(f"模式：{'预演' if payload.get('dry_run') else '已执行'}")
    print(f"数据库：{payload.get('store_path')}")
    if payload.get("backup_path"):
        print(f"备份：{payload.get('backup_path')}")
    print(
        "计划："
        f"{plan.get('game_rows_to_compress', 0)} 条对局记录, "
        f"{plan.get('external_artifact_rows_to_compress', 0)} 条回放记录, "
        f"{plan.get('raw_log_archives_to_compress', 0)} 份原始归档日志."
    )
    print(
        "活跃 JSON 逻辑字节数："
        f"对局 {before.get('game_detail_json_bytes', 0)} -> {after.get('game_detail_json_bytes', 0)}, "
        f"回放 {before.get('external_artifact_payload_json_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_json_bytes', 0)}"
    )
    print(
        "活跃 JSON 存储字节数："
        f"对局文本 {before.get('game_detail_text_bytes', 0)} -> {after.get('game_detail_text_bytes', 0)}, "
        f"对局 zlib {before.get('game_detail_zlib_bytes', 0)} -> {after.get('game_detail_zlib_bytes', 0)}, "
        f"回放文本 {before.get('external_artifact_payload_text_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_text_bytes', 0)}, "
        f"回放 zlib {before.get('external_artifact_payload_zlib_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_zlib_bytes', 0)}"
    )
    print(f"日志磁盘占用字节数：{before.get('raw_log_disk_bytes', 0)} -> {after.get('raw_log_disk_bytes', 0)}")
    print(f"数据库文件字节数：{before.get('file_bytes', 0)} -> {after.get('file_bytes', 0)}")
    if applied:
        print(
            "执行结果："
            f"已压缩 {applied.get('compressed_game_rows', 0)} 条对局记录, "
            f"{applied.get('compressed_external_artifact_rows', 0)} 条回放记录, "
            f"{applied.get('compressed_raw_log_archives', 0)} 份原始归档日志; "
            f"已验证 {applied.get('verified_game_rows', 0)} 条对局记录, "
            f"{applied.get('verified_external_artifact_rows', 0)} 条回放记录, "
            f"{applied.get('verified_raw_log_archives', 0)} 份原始归档日志."
        )


def _write_json_output(path: str, payload: dict[str, Any], label: str) -> None:
    output_path = Path(path)
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print()
    print(f"已写入{label} JSON：{output_path}")


def _app(args: argparse.Namespace) -> int:
    from mtga_replay_coach.web_app import run_app

    try:
        run_app(host=args.host, port=args.port, open_browser=args.open_browser)
    except KeyboardInterrupt:
        print()
        print("MTG Arena ReplayCoach 已停止。")
    return 0


def _load_card_catalog(source: str | None) -> CardCatalog | None:
    if source is None:
        return None
    try:
        return CardCatalog.from_source(source)
    except (OSError, json.JSONDecodeError, CardCatalogError) as exc:
        print(f"无法加载卡库：{exc}")
        return None


def _analysis_card_db(source: str | None) -> str | None:
    if source:
        return source
    return str(DEFAULT_CARD_DB_PATH) if DEFAULT_CARD_DB_PATH.exists() else None


def _parse_log_paths(
    paths: list[Path],
    card_catalog: CardCatalog | None,
) -> list[Any] | None:
    parser = ArenaLogParser(card_catalog=card_catalog)
    parsed_logs = []
    for path in paths:
        try:
            parsed_logs.append(parser.parse_file(path))
        except OSError as exc:
            print(f"无法读取日志文件 {path}: {exc}")
            return None
    return parsed_logs


def _resolve_paths(path_arg: str | None, include_previous_logs: bool) -> list[Path]:
    if path_arg:
        path = Path(os.path.expanduser(path_arg))
        if _path_status(path) != "exists":
            return []
        paths = [path]
        default_paths = default_log_paths()
        if include_previous_logs and default_paths and _same_path(path, default_paths[0]):
            for default_path in default_paths[1:]:
                if _path_status(default_path) == "exists" and not any(
                    _same_path(default_path, existing) for existing in paths
                ):
                    paths.append(default_path)
        return paths

    existing_defaults = [
        path for path in default_log_paths() if _path_status(path) == "exists"
    ]
    if include_previous_logs:
        return existing_defaults
    return existing_defaults[:1]


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _paths_label(paths: list[Path]) -> str:
    return "; ".join(str(path) for path in paths)


def _merged_games(parsed_logs: list[Any]) -> list[GameSummary]:
    games: list[GameSummary] = []
    seen_match_ids: set[str] = set()
    for parsed in parsed_logs:
        for game in parsed.games:
            if game.match_id in seen_match_ids:
                continue
            seen_match_ids.add(game.match_id)
            games.append(game)
    return games


def _combined_detailed_logs(parsed_logs: list[Any]) -> str:
    values = {parsed.detailed_logs for parsed in parsed_logs}
    if not values:
        return "unknown"
    if len(values) == 1:
        return next(iter(values))
    if "enabled" in values and values <= {"enabled", "unknown"}:
        return "enabled"
    return "mixed"


def _path_status(path: Path) -> str:
    try:
        return "exists" if path.exists() else "missing"
    except PermissionError:
        return "permission denied"


def _filtered_games(
    games: list[GameSummary],
    standard_ranked_only: bool,
    losses_only: bool,
) -> list[GameSummary]:
    filtered = games
    if standard_ranked_only:
        filtered = [game for game in filtered if game.ranked_bo1_standard_candidate]
    if losses_only:
        filtered = [game for game in filtered if game.result == "lost"]
    return newest_games_first(filtered)


def _print_game_summary(index: int, game: GameSummary, redact_names: bool = False) -> None:
    candidate = "是" if game.ranked_bo1_standard_candidate else "未确认"
    player_name = "已脱敏" if redact_names and game.player_name else game.player_name
    opponent_name = "已脱敏" if redact_names and game.opponent_name else game.opponent_name
    print(
        f"[{index}] 对局={game.match_id} 结果={DEFAULT_LOCALE.label(game.result)} 回合={game.max_turn} "
        f"标准排位 BO1={candidate}"
    )
    print(f"    活动 ID={game.event_id or '未知'}")
    print(f"    队列={game.queue or '未知'}")
    print(
        f"    我方={player_name or '未知'} 座位={game.player_seat_id or '未知'}; "
        f"对手={opponent_name or '未知'} 座位={game.opponent_seat_id or '未知'}"
    )
    print(
        f"    时间线事件={len(game.timeline)} 归纳事件={len(game.reduced_timeline)} "
        f"snapshots={len(game.snapshots)} 原始事件={game.raw_event_count}"
    )
    evidence = parser_evidence_payload(game)
    print(
        f"    解析证据={DEFAULT_LOCALE.label(evidence['coverage_level'])} "
        f"战斗事件={evidence['combat_events']} "
        f"战斗标记卡牌={evidence['combat_snapshot_cards']} "
        f"含伤害分配的卡牌={evidence['damage_assignment_cards']}"
    )
    if game.deck:
        deck_total = sum(entry.count for entry in game.deck)
        print(f"    牌表张数={deck_total} 不同卡牌数={len(game.deck)}")


def _select_game(games: list[GameSummary], selector: str) -> GameSummary | None:
    try:
        index = int(selector)
    except ValueError:
        return next((game for game in games if game.match_id == selector), None)
    if 0 <= index < len(games):
        return games[index]
    return None


def _print_timeline(game: GameSummary, limit: int | None = None) -> None:
    print(f"对局时间线 {game.match_id}")
    events = game.timeline if limit is None else game.timeline[: max(limit, 0)]
    for event in events:
        turn = f"T{event.turn}" if event.turn else "--"
        timestamp = event.timestamp or "无时间记录"
        print(f"{turn} {timestamp} [{DEFAULT_LOCALE.label(event.kind)}] {DEFAULT_LOCALE.prose(event.summary)}")
    if limit is not None and len(game.timeline) > len(events):
        print(f"... {len(game.timeline) - len(events)} 个时间线事件已省略")


def _print_reduced_timeline(game: GameSummary, limit: int | None = None) -> None:
    print(f"对局归纳时间线 {game.match_id}")
    events = game.reduced_timeline if limit is None else game.reduced_timeline[: max(limit, 0)]
    for event in events:
        turn = f"T{event.turn}" if event.turn else "--"
        timestamp = event.timestamp or "无时间记录"
        print(f"{turn} {timestamp} [{DEFAULT_LOCALE.label(event.kind)}] {DEFAULT_LOCALE.prose(event.summary)}")
    if limit is not None and len(game.reduced_timeline) > len(events):
        print(f"... {len(game.reduced_timeline) - len(events)} 个归纳时间线事件已省略")


def _print_snapshot(game: GameSummary, index: int = -1) -> None:
    if not game.snapshots:
        print(f"找不到场面快照，对局 {game.match_id}")
        return
    snapshot_index = index if index >= 0 else len(game.snapshots) + index
    if snapshot_index < 0 or snapshot_index >= len(game.snapshots):
        print(f"对局 {game.match_id} 没有序号为 {index} 的快照。")
        print(f"已有快照：{len(game.snapshots)}")
        return
    snapshot = game.snapshots[snapshot_index]
    payload = snapshot_payload(snapshot, index=snapshot_index)
    turn = f"T{snapshot.turn}" if snapshot.turn else "--"
    print(f"对局 {game.match_id} 的快照 {snapshot_index}")
    print(
        f"{turn} {snapshot.timestamp or '无时间记录'} "
        f"{DEFAULT_LOCALE.label(snapshot.phase)} {DEFAULT_LOCALE.label(snapshot.step)}".strip()
    )
    if snapshot.life_totals:
        print("生命值：" + _seat_int_map(snapshot.life_totals))
    if snapshot.hand_counts:
        print("手牌数：" + _seat_int_map(snapshot.hand_counts))
    _print_card_group("已知手牌", payload["known_hands"])
    _print_card_group("战场", payload["battlefield"])
    _print_card_group("坟场", payload["graveyards"])
    if payload["exile"]:
        print("放逐区：" + ", ".join(_card_snapshot_label(card) for card in payload["exile"]))
    if payload["stack"]:
        print("堆叠：" + ", ".join(_card_snapshot_label(card) for card in payload["stack"]))


def _print_card_group(label: str, groups: dict[int, list[Any]]) -> None:
    for seat, cards in sorted(groups.items()):
        if not cards:
            continue
        print(
            f"{label} · 座位 {seat}："
            + ", ".join(_card_snapshot_label(card) for card in cards)
        )


def _card_snapshot_label(card: Any) -> str:
    if isinstance(card, dict):
        label = card.get("label")
        if isinstance(label, str) and label:
            return label
        card_name = card.get("card_name")
        if isinstance(card_name, str) and card_name:
            return card_name
        card_id = card.get("card_id")
        return f"卡牌分组 {card_id}" if card_id else "未知卡牌"
    name = card.card_name or (f"卡牌分组 {card.card_id}" if card.card_id else "未知卡牌")
    stats = ""
    if card.power is not None or card.toughness is not None:
        stats = f" ({card.power or '?'}/{card.toughness or '?'})"
    return f"{name}{stats}"


def _seat_int_map(values: dict[int, int]) -> str:
    return ", ".join(f"座位 {seat}：{value}" for seat, value in sorted(values.items()))


def _print_analysis(analysis: GameAnalysis) -> None:
    print("分析")
    print(DEFAULT_LOCALE.prose(analysis.game_summary))
    print()

    print("可能的败因")
    for cause in analysis.loss_causes:
        print(f"- {DEFAULT_LOCALE.prose(cause)}")
    print()

    print("关键时刻")
    for index, pivot in enumerate(analysis.pivotal_moments, start=1):
        turn = f"T{pivot.turn}" if pivot.turn else "--"
        print(f"{index}. {turn} [{DEFAULT_LOCALE.label(pivot.category)}] {DEFAULT_LOCALE.prose(pivot.summary)}")
        print(f"   评分={pivot.score} 置信度={DEFAULT_LOCALE.label(pivot.confidence)}")
        for evidence in pivot.evidence[:5]:
            print(f"   证据：{DEFAULT_LOCALE.prose(evidence)}")
    print()

    print("值得复盘的玩家选择")
    for review in analysis.decision_reviews:
        print(f"- {DEFAULT_LOCALE.prose(review)}")
    print()

    print("不确定之处")
    for uncertainty in analysis.uncertainties:
        print(f"- {DEFAULT_LOCALE.prose(uncertainty)}")
    print()

    print("练习建议")
    for takeaway in analysis.practice_takeaways:
        print(f"- {DEFAULT_LOCALE.prose(takeaway)}")


def _print_validation_report(report: dict[str, Any]) -> None:
    summary = report.get("summary", {})
    print("解析校验")
    print(f"扫描到的对局：{summary.get('games_scanned', 0)}")
    print(f"标准排位 BO1 对局：{summary.get('ranked_bo1_standard_games', 0)}")
    print(f"标准排位 BO1 败局：{summary.get('ranked_bo1_standard_losses', 0)}")
    print(f"复盘对局：{summary.get('review_games', 0)}")
    coverage_counts = summary.get("coverage_counts")
    if isinstance(coverage_counts, dict) and coverage_counts:
        coverage = ", ".join(
            f"{DEFAULT_LOCALE.label(level)}={count}"
            for level, count in sorted(coverage_counts.items())
        )
    else:
        coverage = "无"
    print(f"证据覆盖：{coverage}")
    print(
        "证据汇总："
        f"战斗事件={summary.get('combat_events', 0)} "
        f"战斗标记卡牌={summary.get('combat_snapshot_cards', 0)} "
        f"含伤害分配的卡牌={summary.get('damage_assignment_cards', 0)} "
        f"带伤害标记的卡牌={summary.get('marked_damage_cards', 0)} "
        f"被多重阻挡的攻击者={summary.get('multi_blocker_attackers', 0)} "
        f"战役或鹏洛客目标={summary.get('non_player_attack_targets', 0)}"
    )

    missing = report.get("missing_real_log_cases")
    if isinstance(missing, list) and missing:
        print()
        print("真实日志中的证据缺口")
        for item in missing:
            print(f"- {DEFAULT_LOCALE.prose(item)}")

    warnings = report.get("warning_counts")
    if isinstance(warnings, dict) and warnings:
        print()
        print("解析警告")
        for warning, count in sorted(warnings.items()):
            print(f"- {count}x {DEFAULT_LOCALE.prose(warning)}")

    games = report.get("games")
    if isinstance(games, list) and games:
        print()
        print("对局证据")
        for game in games:
            if not isinstance(game, dict):
                continue
            print(
                f"- 对局={game.get('match_id')} 结果={DEFAULT_LOCALE.label(game.get('result'))} "
                f"覆盖程度={DEFAULT_LOCALE.label(game.get('coverage_level'))} 回合={game.get('turns')} "
                f"归纳事件={game.get('reduced_timeline_events')} "
                f"快照={game.get('snapshots')} "
                f"伤害分配={game.get('damage_assignment_cards')} "
                f"多个阻挡者={game.get('multi_blocker_attackers')} "
                f"非玩家目标={game.get('non_player_attack_targets')}"
            )
