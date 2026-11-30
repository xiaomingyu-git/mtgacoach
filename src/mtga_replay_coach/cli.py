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
    default_card_source,
)
from mtga_replay_coach.evidence import parser_evidence_payload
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mtga_replay_coach")
    subparsers = parser.add_subparsers(dest="command")

    parse_parser = subparsers.add_parser("parse", help="Parse an MTG Arena log file.")
    parse_parser.add_argument(
        "path",
        nargs="?",
        help="Path to Player.log or Player-prev.log. Defaults to the platform's MTGA log path.",
    )
    parse_parser.add_argument(
        "--standard-ranked-only",
        action="store_true",
        help="Only show likely ranked BO1 Standard games.",
    )
    parse_parser.add_argument(
        "--losses-only",
        action="store_true",
        help="Only show games parsed as losses.",
    )
    parse_parser.add_argument(
        "--timeline",
        help="Print timeline for a game by zero-based index or match ID.",
    )
    parse_parser.add_argument(
        "--reduced-timeline",
        help="Print reduced human-level timeline for a game by zero-based index or match ID.",
    )
    parse_parser.add_argument(
        "--snapshot",
        help="Print board-state snapshot for a game by zero-based index or match ID.",
    )
    parse_parser.add_argument(
        "--snapshot-index",
        type=int,
        default=-1,
        help="Zero-based snapshot index to print. Defaults to the final snapshot.",
    )
    parse_parser.add_argument(
        "--timeline-limit",
        type=int,
        help="Limit the number of timeline events printed.",
    )
    parse_parser.add_argument(
        "--json-output",
        help="Write parsed summary JSON to this path.",
    )
    parse_parser.add_argument(
        "--card-db",
        help="Path or URL for a compact card DB or MTGJSON card data source.",
    )
    parse_parser.add_argument(
        "--limit",
        type=int,
        help="Limit the number of game summaries printed.",
    )
    parse_parser.add_argument(
        "--redact-names",
        action="store_true",
        help="Hide player and opponent names in console output.",
    )
    parse_parser.add_argument(
        "--include-previous-logs",
        action="store_true",
        help="Also read Player-prev.log when using the default Player.log path.",
    )
    parse_parser.add_argument(
        "--list-defaults",
        action="store_true",
        help="List default Arena log paths and exit.",
    )

    card_parser = subparsers.add_parser(
        "build-card-db",
        help="Build a compact card database from Arena or MTGJSON data.",
    )
    card_parser.add_argument(
        "source",
        nargs="?",
        help=(
            "Arena Raw_CardDatabase .mtga, compact DB, or MTGJSON source. "
            "Defaults to the local Arena card database when found, otherwise "
            f"{DEFAULT_STANDARD_MTGJSON_URL}."
        ),
    )
    card_parser.add_argument(
        "--output",
        default=str(DEFAULT_CARD_DB_PATH),
        help="Output path for the compact card database.",
    )

    analyze_parser = subparsers.add_parser(
        "analyze",
        help="Analyze a ranked BO1 Standard game and identify pivotal moments.",
    )
    analyze_parser.add_argument(
        "path",
        nargs="?",
        help="Path to Player.log or Player-prev.log. Defaults to the platform's MTGA log path.",
    )
    analyze_parser.add_argument(
        "--card-db",
        help=(
            "Path or URL for a compact card DB or MTGJSON card data source. "
            f"Defaults to {DEFAULT_CARD_DB_PATH} when it exists."
        ),
    )
    analyze_parser.add_argument(
        "--game",
        default="0",
        help="Game selector after filtering: zero-based index or match ID. Defaults to 0.",
    )
    analyze_parser.add_argument(
        "--pivots",
        type=int,
        default=6,
        help="Maximum number of pivotal moments to print.",
    )
    analyze_parser.add_argument(
        "--all-games",
        action="store_true",
        help="Analyze across all parsed games instead of ranked BO1 Standard candidates only.",
    )
    analyze_parser.add_argument(
        "--include-wins",
        action="store_true",
        help="Include wins instead of filtering to losses only.",
    )
    analyze_parser.add_argument(
        "--include-previous-logs",
        action="store_true",
        help="Also read Player-prev.log when using the default Player.log path.",
    )
    analyze_parser.add_argument(
        "--json-output",
        help="Write the analysis JSON to this path.",
    )
    analyze_parser.add_argument(
        "--redact-names",
        action="store_true",
        help="Hide player and opponent names in console output.",
    )

    validate_parser = subparsers.add_parser(
        "validate",
        help="Summarize parser evidence coverage across scanned logs.",
    )
    validate_parser.add_argument(
        "path",
        nargs="?",
        help="Path to Player.log or Player-prev.log. Defaults to the platform's MTGA log path.",
    )
    validate_parser.add_argument(
        "--card-db",
        help=(
            "Path or URL for a compact card DB or MTGJSON card data source. "
            f"Defaults to {DEFAULT_CARD_DB_PATH} when it exists."
        ),
    )
    validate_parser.add_argument(
        "--all-games",
        action="store_true",
        help="Validate across all parsed games instead of ranked BO1 Standard candidates only.",
    )
    validate_parser.add_argument(
        "--include-wins",
        action="store_true",
        help="Include wins instead of filtering validation to losses only.",
    )
    validate_parser.add_argument(
        "--include-previous-logs",
        action="store_true",
        help="Also read Player-prev.log when using the default Player.log path.",
    )
    validate_parser.add_argument(
        "--json-output",
        help="Write the validation report JSON to this path.",
    )

    archive_parser = subparsers.add_parser(
        "archive-logs",
        help="Archive current MTG Arena logs into local replay coach storage.",
    )
    archive_parser.add_argument(
        "path",
        nargs="?",
        help="Path to Player.log. Defaults to the platform's MTGA log path.",
    )
    archive_parser.add_argument(
        "--current-only",
        action="store_true",
        help="Archive only Player.log instead of also including Player-prev.log.",
    )
    archive_parser.add_argument(
        "--archive-dir",
        default=str(DEFAULT_ARCHIVE_DIR),
        help=f"Directory for copied log files. Defaults to {DEFAULT_ARCHIVE_DIR}.",
    )
    archive_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"SQLite store for archive metadata. Defaults to {DEFAULT_STORAGE_PATH}.",
    )
    archive_parser.add_argument(
        "--json-output",
        help="Write the latest archive result JSON to this path.",
    )

    compact_parser = subparsers.add_parser(
        "compact-store",
        help="Losslessly compact duplicate saved games and replay artifacts in the local SQLite store.",
    )
    compact_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"SQLite store to compact. Defaults to {DEFAULT_STORAGE_PATH}.",
    )
    compact_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the compaction. Without this flag, only a dry-run report is printed.",
    )
    compact_parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not create a SQLite backup before applying compaction.",
    )
    compact_parser.add_argument(
        "--no-vacuum",
        action="store_true",
        help="Do not VACUUM the database after applying compaction.",
    )
    compact_parser.add_argument(
        "--json-output",
        help="Write the compaction report JSON to this path.",
    )

    compress_parser = subparsers.add_parser(
        "compress-store",
        help="Losslessly compress active saved games, replay payloads, and archived logs.",
    )
    compress_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"SQLite store to compress. Defaults to {DEFAULT_STORAGE_PATH}.",
    )
    compress_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply compression. Without this flag, only a dry-run report is printed.",
    )
    compress_parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not create a SQLite backup before applying compression.",
    )
    compress_parser.add_argument(
        "--no-vacuum",
        action="store_true",
        help="Do not VACUUM the database after applying compression.",
    )
    compress_parser.add_argument(
        "--json-output",
        help="Write the compression report JSON to this path.",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Audit local replay coach readiness without network access.",
    )
    doctor_parser.add_argument(
        "--store",
        default=str(DEFAULT_STORAGE_PATH),
        help=f"SQLite store to inspect. Defaults to {DEFAULT_STORAGE_PATH}.",
    )
    doctor_parser.add_argument(
        "--card-db",
        default=str(DEFAULT_CARD_DB_PATH),
        help=f"Compact card database path to inspect. Defaults to {DEFAULT_CARD_DB_PATH}.",
    )
    doctor_parser.add_argument(
        "--scan-logs",
        action="store_true",
        help="Parse current default logs and count ranked BO1 Standard review games.",
    )
    doctor_parser.add_argument(
        "--strict",
        action="store_true",
        help="Return a non-zero status when readiness warnings are present.",
    )
    doctor_parser.add_argument(
        "--json-output",
        help="Write the readiness audit JSON to this path.",
    )

    app_parser = subparsers.add_parser(
        "app",
        help="Run the local replay coach web app.",
    )
    app_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind. Defaults to 127.0.0.1.",
    )
    app_parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port to bind. Defaults to 8765.",
    )
    app_parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Open the local app URL in the default browser after starting.",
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
        print("No MTG Arena log found. Pass an explicit Player.log path.")
        for default_path in default_log_paths():
            print(f"Checked: {default_path}")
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

    print(f"Log: {_paths_label(paths)}")
    print(f"Entries: {sum(len(parsed.entries) for parsed in parsed_logs)}")
    print(f"JSON entries: {sum(parsed.json_entry_count for parsed in parsed_logs)}")
    print(f"Detailed logs: {_combined_detailed_logs(parsed_logs)}")
    if card_catalog is not None:
        print(f"Card records: {len(card_catalog)}")
    print(f"Games found: {len(games)}")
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
            print(f"No game matched selector {selector!r}.")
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
        print(f"Wrote JSON summary: {output_path}")

    return 0


def _build_card_db(args: argparse.Namespace) -> int:
    source = args.source or default_card_source()
    try:
        catalog = CardCatalog.from_source(source)
    except (OSError, json.JSONDecodeError, CardCatalogError) as exc:
        print(f"Could not build card database: {exc}")
        return 1

    output_path = Path(args.output)
    catalog.write_compact(output_path, source=source)
    print(f"Wrote {len(catalog)} card records to {output_path}")
    print(f"Source: {source}")
    return 0


def _analyze(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args.path, include_previous_logs=args.include_previous_logs)
    if not paths:
        print("No MTG Arena log found. Pass an explicit Player.log path.")
        for default_path in default_log_paths():
            print(f"Checked: {default_path}")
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
        print(f"No game matched analysis selector {args.game!r}.")
        print(f"Filtered games available: {len(games)}")
        return 1

    analysis = analyze_game(selected, max_pivots=args.pivots)
    print(f"Log: {_paths_label(paths)}")
    print(f"Detailed logs: {_combined_detailed_logs(parsed_logs)}")
    if card_catalog is not None:
        print(f"Card records: {len(card_catalog)}")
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
        print(f"Wrote analysis JSON: {output_path}")

    return 0


def _validate(args: argparse.Namespace) -> int:
    paths = _resolve_paths(args.path, include_previous_logs=args.include_previous_logs)
    if not paths:
        print("No MTG Arena log found. Pass an explicit Player.log path.")
        for default_path in default_log_paths():
            print(f"Checked: {default_path}")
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

    print(f"Log: {_paths_label(paths)}")
    print(f"Detailed logs: {_combined_detailed_logs(parsed_logs)}")
    if card_catalog is not None:
        print(f"Card records: {len(card_catalog)}")
    print()
    _print_validation_report(report)

    if args.json_output:
        output_path = Path(args.json_output)
        output_path.write_text(
            json.dumps(report, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        print()
        print(f"Wrote validation JSON: {output_path}")

    return 0


def _archive_logs(args: argparse.Namespace) -> int:
    include_previous_logs = not args.current_only
    paths = _resolve_paths(args.path, include_previous_logs=include_previous_logs)
    if not paths:
        print("No MTG Arena log found. Pass an explicit Player.log path.")
        for default_path in default_log_paths():
            print(f"Checked: {default_path}")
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
            "Compact card database",
            "ready" if card_db_status == "exists" else "warn",
            (
                f"Found {card_db_path}."
                if card_db_status == "exists"
                else f"Missing {card_db_path}. Build it for readable card names and deck context."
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
                "Local SQLite store",
                "ready",
                f"{'Existing' if store_existed else 'Initialized'} store at {store_path}.",
            )
        )
        _doctor_store_items(store, items, summaries)
    except Exception as exc:
        summaries["store"] = {"path": str(store_path), "error": str(exc)}
        items.append(
            _doctor_item(
                "store",
                "Local SQLite store",
                "missing",
                f"Could not open store {store_path}: {exc}",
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
            "Raw log archives",
            "ready" if archive_summary.get("archive_count") else "warn",
            (
                f"{archive_summary.get('archive_count', 0)} archived log(s), {archive_summary.get('total_bytes', 0)} bytes."
                if archive_summary.get("archive_count")
                else "No raw logs archived yet. Use Archive current logs, import logs once, or CLI archive-logs."
            ),
        )
    )
    items.append(
        _doctor_item(
            "saved_reviews",
            "Saved reviews",
            "ready" if reviews else "warn",
            f"{len(reviews)} saved review(s) available." if reviews else "No saved reviews yet.",
        )
    )
    items.append(
        _doctor_item(
            "meta_snapshot",
            "BO1 Standard meta snapshot",
            "ready" if meta_status.get("available") and not meta_status.get("expired") else "warn",
            (
                f"{meta_status.get('deck_count', 0)} decklist(s) from {meta_status.get('source_name') or 'meta source'}."
                if meta_status.get("available") and not meta_status.get("expired")
                else "No fresh BO1 Standard meta snapshot. Refresh or paste one in Settings."
            ),
        )
    )
    items.append(
        _doctor_item(
            "coach_packet_exports",
            "Coach packet exports",
            "ready",
            f"{export_summary.get('export_count', 0)} saved ZIP export(s), {export_summary.get('total_bytes', 0)} bytes.",
        )
    )


def _doctor_scan_logs(
    args: argparse.Namespace,
    items: list[dict[str, Any]],
    summaries: dict[str, Any],
) -> None:
    paths = _resolve_paths(None, include_previous_logs=True)
    if not paths:
        summaries["log_scan"] = {"error": "No default logs found."}
        items.append(
            _doctor_item(
                "log_scan",
                "Current log parse",
                "warn",
                "Skipped because no default logs were found.",
            )
        )
        return
    card_catalog = _load_card_catalog(args.card_db) if _path_status(Path(args.card_db)) == "exists" else None
    parsed_logs = _parse_log_paths(paths, card_catalog=card_catalog)
    if parsed_logs is None:
        summaries["log_scan"] = {"error": "Could not parse current default logs."}
        items.append(
            _doctor_item(
                "log_scan",
                "Current log parse",
                "missing",
                "Could not parse current default logs.",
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
            "Current log parse",
            "ready" if review_games else "warn",
            (
                f"Parsed {len(games)} game(s), {len(review_games)} ranked BO1 Standard loss(es)."
                if review_games
                else f"Parsed {len(games)} game(s), but no ranked BO1 Standard losses matched the default review filter."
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
    print("Replay Coach Doctor")
    print(f"Overall: {payload.get('overall_status')}")
    for item in payload.get("items") or []:
        print(f"[{item.get('status')}] {item.get('label')}: {item.get('detail')}")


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
    print(f"Archived {len(archives)} log file(s).")
    print(f"Archive dir: {archive_dir}")
    print(f"Store: {store_path}")
    for index, archive in enumerate(archives):
        print(
            f"[{index}] archive_id={archive.get('archive_id')} "
            f"size={archive.get('file_size')} source={archive.get('source_path')}"
        )
    print(
        "Summary: "
        f"{summary.get('archive_count', 0)} archived log(s), "
        f"{summary.get('total_bytes', 0)} bytes"
    )


def _print_compaction_report(payload: dict[str, Any]) -> None:
    before = payload.get("before") or {}
    after = payload.get("after") or {}
    plan = payload.get("plan") or {}
    applied = payload.get("applied") or {}
    print("Replay Coach Store Compaction")
    print(f"Mode: {'dry run' if payload.get('dry_run') else 'applied'}")
    print(f"Store: {payload.get('store_path')}")
    if payload.get("backup_path"):
        print(f"Backup: {payload.get('backup_path')}")
    print(
        "Plan: "
        f"{plan.get('duplicate_game_rows', 0)} duplicate game row(s), "
        f"{plan.get('duplicate_external_artifact_rows', 0)} duplicate replay artifact row(s), "
        f"{plan.get('import_rows_to_delete', 0)} duplicate-only import row(s), "
        f"{plan.get('raw_archive_rows_to_repoint', 0)} raw archive row(s)."
    )
    print(
        "Hot JSON bytes: "
        f"games {before.get('game_detail_json_bytes', 0)} -> {after.get('game_detail_json_bytes', 0)}, "
        f"replays {before.get('external_artifact_payload_json_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_json_bytes', 0)}"
    )
    print(f"File bytes: {before.get('file_bytes', 0)} -> {after.get('file_bytes', 0)}")
    if applied:
        print(
            "Applied: "
            f"archived {applied.get('archived_game_rows', 0)} game row(s), "
            f"archived {applied.get('archived_external_artifact_rows', 0)} replay artifact row(s), "
            f"deleted {applied.get('deleted_import_rows', 0)} import row(s)."
        )


def _print_compression_report(payload: dict[str, Any]) -> None:
    before = payload.get("before") or {}
    after = payload.get("after") or {}
    plan = payload.get("plan") or {}
    applied = payload.get("applied") or {}
    print("Replay Coach Store Compression")
    print(f"Mode: {'dry run' if payload.get('dry_run') else 'applied'}")
    print(f"Store: {payload.get('store_path')}")
    if payload.get("backup_path"):
        print(f"Backup: {payload.get('backup_path')}")
    print(
        "Plan: "
        f"{plan.get('game_rows_to_compress', 0)} game row(s), "
        f"{plan.get('external_artifact_rows_to_compress', 0)} replay artifact row(s), "
        f"{plan.get('raw_log_archives_to_compress', 0)} raw log archive(s)."
    )
    print(
        "Active JSON logical bytes: "
        f"games {before.get('game_detail_json_bytes', 0)} -> {after.get('game_detail_json_bytes', 0)}, "
        f"replays {before.get('external_artifact_payload_json_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_json_bytes', 0)}"
    )
    print(
        "Active JSON stored bytes: "
        f"games text {before.get('game_detail_text_bytes', 0)} -> {after.get('game_detail_text_bytes', 0)}, "
        f"games zlib {before.get('game_detail_zlib_bytes', 0)} -> {after.get('game_detail_zlib_bytes', 0)}, "
        f"replay text {before.get('external_artifact_payload_text_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_text_bytes', 0)}, "
        f"replay zlib {before.get('external_artifact_payload_zlib_bytes', 0)} -> "
        f"{after.get('external_artifact_payload_zlib_bytes', 0)}"
    )
    print(f"Raw log disk bytes: {before.get('raw_log_disk_bytes', 0)} -> {after.get('raw_log_disk_bytes', 0)}")
    print(f"DB file bytes: {before.get('file_bytes', 0)} -> {after.get('file_bytes', 0)}")
    if applied:
        print(
            "Applied: "
            f"compressed {applied.get('compressed_game_rows', 0)} game row(s), "
            f"{applied.get('compressed_external_artifact_rows', 0)} replay artifact row(s), "
            f"{applied.get('compressed_raw_log_archives', 0)} raw log archive(s); "
            f"verified {applied.get('verified_game_rows', 0)} game row(s), "
            f"{applied.get('verified_external_artifact_rows', 0)} replay artifact row(s), "
            f"{applied.get('verified_raw_log_archives', 0)} raw log archive(s)."
        )


def _write_json_output(path: str, payload: dict[str, Any], label: str) -> None:
    output_path = Path(path)
    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print()
    print(f"Wrote {label} JSON: {output_path}")


def _app(args: argparse.Namespace) -> int:
    from mtga_replay_coach.web_app import run_app

    try:
        run_app(host=args.host, port=args.port, open_browser=args.open_browser)
    except KeyboardInterrupt:
        print()
        print("Stopped MTG Arena Replay Coach.")
    return 0


def _load_card_catalog(source: str | None) -> CardCatalog | None:
    if source is None:
        return None
    try:
        return CardCatalog.from_source(source)
    except (OSError, json.JSONDecodeError, CardCatalogError) as exc:
        print(f"Could not load card database: {exc}")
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
            print(f"Could not read log file {path}: {exc}")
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
    candidate = "yes" if game.ranked_bo1_standard_candidate else "unknown/no"
    player_name = "redacted" if redact_names and game.player_name else game.player_name
    opponent_name = "redacted" if redact_names and game.opponent_name else game.opponent_name
    print(
        f"[{index}] match={game.match_id} result={game.result} turns={game.max_turn} "
        f"ranked_bo1_standard={candidate}"
    )
    print(f"    event_id={game.event_id or 'unknown'}")
    print(f"    queue={game.queue or 'unknown'}")
    print(
        f"    player={player_name or 'unknown'} seat={game.player_seat_id or 'unknown'}; "
        f"opponent={opponent_name or 'unknown'} seat={game.opponent_seat_id or 'unknown'}"
    )
    print(
        f"    timeline_events={len(game.timeline)} reduced_events={len(game.reduced_timeline)} "
        f"snapshots={len(game.snapshots)} raw_events={game.raw_event_count}"
    )
    evidence = parser_evidence_payload(game)
    print(
        f"    parser_evidence={evidence['coverage_level']} "
        f"combat_events={evidence['combat_events']} "
        f"combat_cards={evidence['combat_snapshot_cards']} "
        f"damage_assignment_cards={evidence['damage_assignment_cards']}"
    )
    if game.deck:
        deck_total = sum(entry.count for entry in game.deck)
        print(f"    deck_cards={deck_total} unique_cards={len(game.deck)}")


def _select_game(games: list[GameSummary], selector: str) -> GameSummary | None:
    try:
        index = int(selector)
    except ValueError:
        return next((game for game in games if game.match_id == selector), None)
    if 0 <= index < len(games):
        return games[index]
    return None


def _print_timeline(game: GameSummary, limit: int | None = None) -> None:
    print(f"Timeline for match {game.match_id}")
    events = game.timeline if limit is None else game.timeline[: max(limit, 0)]
    for event in events:
        turn = f"T{event.turn}" if event.turn else "--"
        timestamp = event.timestamp or "no-time"
        print(f"{turn} {timestamp} [{event.kind}] {event.summary}")
    if limit is not None and len(game.timeline) > len(events):
        print(f"... {len(game.timeline) - len(events)} more timeline events omitted")


def _print_reduced_timeline(game: GameSummary, limit: int | None = None) -> None:
    print(f"Reduced timeline for match {game.match_id}")
    events = game.reduced_timeline if limit is None else game.reduced_timeline[: max(limit, 0)]
    for event in events:
        turn = f"T{event.turn}" if event.turn else "--"
        timestamp = event.timestamp or "no-time"
        print(f"{turn} {timestamp} [{event.kind}] {event.summary}")
    if limit is not None and len(game.reduced_timeline) > len(events):
        print(f"... {len(game.reduced_timeline) - len(events)} more reduced timeline events omitted")


def _print_snapshot(game: GameSummary, index: int = -1) -> None:
    if not game.snapshots:
        print(f"No snapshots available for match {game.match_id}")
        return
    snapshot_index = index if index >= 0 else len(game.snapshots) + index
    if snapshot_index < 0 or snapshot_index >= len(game.snapshots):
        print(f"No snapshot index {index} for match {game.match_id}.")
        print(f"Snapshots available: {len(game.snapshots)}")
        return
    snapshot = game.snapshots[snapshot_index]
    payload = snapshot_payload(snapshot, index=snapshot_index)
    turn = f"T{snapshot.turn}" if snapshot.turn else "--"
    print(f"Snapshot {snapshot_index} for match {game.match_id}")
    print(
        f"{turn} {snapshot.timestamp or 'no-time'} "
        f"{snapshot.phase or ''} {snapshot.step or ''}".strip()
    )
    if snapshot.life_totals:
        print("Life totals: " + _seat_int_map(snapshot.life_totals))
    if snapshot.hand_counts:
        print("Hand counts: " + _seat_int_map(snapshot.hand_counts))
    _print_card_group("Known hand", payload["known_hands"])
    _print_card_group("Battlefield", payload["battlefield"])
    _print_card_group("Graveyard", payload["graveyards"])
    if payload["exile"]:
        print("Exile: " + ", ".join(_card_snapshot_label(card) for card in payload["exile"]))
    if payload["stack"]:
        print("Stack: " + ", ".join(_card_snapshot_label(card) for card in payload["stack"]))


def _print_card_group(label: str, groups: dict[int, list[Any]]) -> None:
    for seat, cards in sorted(groups.items()):
        if not cards:
            continue
        print(
            f"{label} seat {seat}: "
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
        return f"card grp {card_id}" if card_id else "unknown card"
    name = card.card_name or (f"card grp {card.card_id}" if card.card_id else "unknown card")
    stats = ""
    if card.power is not None or card.toughness is not None:
        stats = f" ({card.power or '?'}/{card.toughness or '?'})"
    return f"{name}{stats}"


def _seat_int_map(values: dict[int, int]) -> str:
    return ", ".join(f"seat {seat}: {value}" for seat, value in sorted(values.items()))


def _print_analysis(analysis: GameAnalysis) -> None:
    print("Analysis")
    print(analysis.game_summary)
    print()

    print("Likely loss factors")
    for cause in analysis.loss_causes:
        print(f"- {cause}")
    print()

    print("Pivotal moments")
    for index, pivot in enumerate(analysis.pivotal_moments, start=1):
        turn = f"T{pivot.turn}" if pivot.turn else "--"
        print(f"{index}. {turn} [{pivot.category}] {pivot.summary}")
        print(f"   score={pivot.score} confidence={pivot.confidence}")
        for evidence in pivot.evidence[:5]:
            print(f"   evidence: {evidence}")
    print()

    print("Player decisions to review")
    for review in analysis.decision_reviews:
        print(f"- {review}")
    print()

    print("Uncertainties")
    for uncertainty in analysis.uncertainties:
        print(f"- {uncertainty}")
    print()

    print("Practice takeaways")
    for takeaway in analysis.practice_takeaways:
        print(f"- {takeaway}")


def _print_validation_report(report: dict[str, Any]) -> None:
    summary = report.get("summary", {})
    print("Parser validation")
    print(f"Games scanned: {summary.get('games_scanned', 0)}")
    print(f"Ranked BO1 Standard games: {summary.get('ranked_bo1_standard_games', 0)}")
    print(f"Ranked BO1 Standard losses: {summary.get('ranked_bo1_standard_losses', 0)}")
    print(f"Review games: {summary.get('review_games', 0)}")
    coverage_counts = summary.get("coverage_counts")
    if isinstance(coverage_counts, dict) and coverage_counts:
        coverage = ", ".join(
            f"{level}={count}"
            for level, count in sorted(coverage_counts.items())
        )
    else:
        coverage = "none"
    print(f"Coverage: {coverage}")
    print(
        "Evidence totals: "
        f"combat_events={summary.get('combat_events', 0)} "
        f"combat_cards={summary.get('combat_snapshot_cards', 0)} "
        f"damage_assignment_cards={summary.get('damage_assignment_cards', 0)} "
        f"marked_damage_cards={summary.get('marked_damage_cards', 0)} "
        f"multi_blocker_attackers={summary.get('multi_blocker_attackers', 0)} "
        f"non_player_attack_targets={summary.get('non_player_attack_targets', 0)}"
    )

    missing = report.get("missing_real_log_cases")
    if isinstance(missing, list) and missing:
        print()
        print("Missing real-log cases")
        for item in missing:
            print(f"- {item}")

    warnings = report.get("warning_counts")
    if isinstance(warnings, dict) and warnings:
        print()
        print("Parser warnings")
        for warning, count in sorted(warnings.items()):
            print(f"- {count}x {warning}")

    games = report.get("games")
    if isinstance(games, list) and games:
        print()
        print("Game evidence")
        for game in games:
            if not isinstance(game, dict):
                continue
            print(
                f"- match={game.get('match_id')} result={game.get('result')} "
                f"coverage={game.get('coverage_level')} turns={game.get('turns')} "
                f"reduced={game.get('reduced_timeline_events')} "
                f"snapshots={game.get('snapshots')} "
                f"assignments={game.get('damage_assignment_cards')} "
                f"multi_blockers={game.get('multi_blocker_attackers')} "
                f"non_player_targets={game.get('non_player_attack_targets')}"
            )
