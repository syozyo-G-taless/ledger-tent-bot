"""Command line interface for 台帳bot."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

from .core import (
    AppendOnlyArchive,
    ValidationResult,
    build_export,
    collate_manifests,
    extract_dates,
    message_hash,
    sha256_text,
    validate_correction_card,
    validate_declaration,
    validate_application,
    validate_entry,
    validate_message,
)
from .discord_client import CHANNELS, DEFAULT_PROVIDER, GUILD_ID, DiscordError, LedgerDiscordClient
from .registration import process_applications

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARCHIVE = PROJECT_ROOT / "var" / "archive.jsonl"


def _read_text(path: str | None) -> str:
    if path and path != "-":
        return Path(path).read_text(encoding="utf-8")
    return sys.stdin.read()


def _read_messages(path: str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("messages", [])
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("source JSON must be a list of Discord message objects")
    return data


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def _validation_exit(result: ValidationResult) -> int:
    _print_json(result.to_dict())
    return 0 if result.ok else 2


def _receipt_text(event: dict[str, Any], *, key: str | None = None) -> str:
    validation = event.get("validation") or {}
    kind = validation.get("kind") or event.get("channel_kind") or "record"
    entry_no = validation.get("entry_no")
    label = f"件{entry_no}" if entry_no else kind
    status = validation.get("status") or "observed"
    channel_kind = str(event.get("channel_kind") or "ledger")
    channel_id = CHANNELS.get(channel_kind, CHANNELS["ledger"])
    jump = f"https://discord.com/channels/{GUILD_ID}/{channel_id}/{event.get('message_id')}"
    lines = [
        f"台帳bot受領：{label}（message {event.get('message_id')}）",
        jump,
        f"状態：{status}",
        f"sha256：{event.get('sha256')}",
    ]
    issues = validation.get("issues") or []
    if issues:
        lines.append("形式の注記：")
        for issue in issues:
            lines.append(f"- [{issue.get('level')}] {issue.get('message')}")
    else:
        lines.append("形式の注記：なし")
    lines.append("これは受領と形式確認であり、claimが正しいという判定ではありません。")
    lines.append("EN: Receipt and format check only; this is not a judgment that the claim is true.")
    if key:
        lines.append(f"receipt_key：{key}")
    return "\n".join(lines)


def _outbox_path(archive: AppendOnlyArchive) -> Path:
    return archive.path.with_name("receipt-outbox.jsonl")


def _append_outbox(archive: AppendOnlyArchive, record: dict[str, Any]) -> None:
    path = _outbox_path(archive)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _pending_receipts(archive: AppendOnlyArchive) -> list[dict[str, Any]]:
    path = _outbox_path(archive)
    if not path.exists():
        return []
    pending: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        key = str(record.get("key") or "")
        if record.get("state") == "pending" and key:
            pending[key] = record
        elif record.get("state") == "sent" and key:
            pending.pop(key, None)
    return list(pending.values())


def _deliver_receipt(
    archive: AppendOnlyArchive,
    client: LedgerDiscordClient,
    *,
    key: str,
    text: str,
) -> None:
    """At-least-once receipt delivery.

    Discord has no idempotency key for message creation.  The outbox prevents
    a lost receipt after an archive write, at the cost of a possible duplicate
    if the process dies after Discord accepts the post but before ``sent`` is
    appended.  The key is printed in the receipt so duplicates are visible.
    """

    if key not in {str(item.get("key")) for item in _pending_receipts(archive)}:
        _append_outbox(archive, {"state": "pending", "key": key, "text": text})
    client.post_receipt(text)
    _append_outbox(archive, {"state": "sent", "key": key})


def _retry_pending_receipts(archive: AppendOnlyArchive, client: LedgerDiscordClient) -> int:
    sent = 0
    for item in _pending_receipts(archive):
        client.post_receipt(str(item.get("text") or ""))
        _append_outbox(archive, {"state": "sent", "key": item.get("key")})
        sent += 1
    return sent


def _archive_max_message_id(archive: AppendOnlyArchive, channel_kind: str) -> str | None:
    ids: list[int] = []
    for event in archive.read_events():
        if event.get("channel_kind") != channel_kind:
            continue
        raw = str(event.get("message_id") or "")
        if raw.isdigit():
            ids.append(int(raw))
    return str(max(ids)) if ids else None


def _known_entry_numbers(archive: AppendOnlyArchive) -> dict[int, str]:
    known: dict[int, str] = {}
    for event in archive.read_events():
        validation = event.get("validation") or {}
        entry_no = validation.get("entry_no")
        if isinstance(entry_no, int) and entry_no not in known:
            known[entry_no] = str(event.get("message_id") or "")
    return known


def _annotate_duplicate_entries(
    archive: AppendOnlyArchive, events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add duplicate-number warnings to receipt copies, not archived originals."""

    known = _known_entry_numbers(archive)
    annotated: list[dict[str, Any]] = []
    for event in events:
        copy = json.loads(json.dumps(event, ensure_ascii=False))
        validation = copy.get("validation") or {}
        entry_no = validation.get("entry_no")
        message_id = str(copy.get("message_id") or "")
        if isinstance(entry_no, int):
            first = known.get(entry_no)
            existing_codes = {issue.get("code") for issue in validation.get("issues") or []}
            if first and first != message_id and "duplicate_entry_no" not in existing_codes:
                validation.setdefault("issues", []).append(
                    {
                        "level": "warning",
                        "code": "duplicate_entry_no",
                        "message": f"件{entry_no}は既にmessage {first}で使われています。",
                    }
                )
                if validation.get("status") == "accepted":
                    validation["status"] = "accepted_with_warnings"
            else:
                known[entry_no] = message_id
        annotated.append(copy)
    return annotated


def _scan_messages(
    *,
    archive: AppendOnlyArchive,
    channel_kind: str,
    messages: list[dict[str, Any]],
    client: LedgerDiscordClient | None,
    receipt_mode: str,
    react: bool,
    write_archive: bool,
    max_receipts: int = 5,
) -> dict[str, Any]:
    if write_archive:
        events = archive.observe_messages(messages, channel_kind=channel_kind)
    else:
        # Dry-run validation without touching the archive or Discord.
        events = []
        for message in messages:
            validation = validate_message(channel_kind, message)
            events.append(
                {
                    "event": "dry_run",
                    "channel_kind": channel_kind,
                    "message_id": str(message.get("id") or ""),
                    "sha256": message_hash(message),
                    "validation": validation.to_dict(),
                    "message": message,
                }
            )
    events = _annotate_duplicate_entries(archive, events)

    receipts: list[str] = []
    reactions: list[dict[str, str]] = []
    receipt_candidates = [
        event
        for event in events
        if receipt_mode == "all"
        or (receipt_mode == "warnings" and bool((event.get("validation") or {}).get("issues")))
    ]
    for event in receipt_candidates[:max_receipts]:
        key = f"{channel_kind}:{event.get('message_id')}:{event.get('sha256')}"
        text = _receipt_text(event, key=key)
        receipts.append(text)
        if client is not None:
            _deliver_receipt(archive, client, key=key, text=text)
    if len(receipt_candidates) > max_receipts:
        omitted = len(receipt_candidates) - max_receipts
        text = (
            f"台帳bot受領：{channel_kind}で{len(events)}件を観測し、"
            f"個別受領{omitted}件を省略しました。archiveとexportで確認してください。\n"
            "EN: Receipts were capped to avoid flooding the discussion channel."
        )
        receipts.append(text)
        if client is not None:
            key = f"{channel_kind}:summary:{events[-1].get('message_id')}:{len(events)}"
            _deliver_receipt(archive, client, key=key, text=text)
    for event in events:
        if react and client is not None and event.get("event") in {"observed", "edited_observed"}:
            emoji = "⚠️" if has_issues else "✅"
            client.add_reaction(channel_kind, str(event["message_id"]), emoji)
            reactions.append({"message_id": str(event["message_id"]), "emoji": emoji})

    return {
        "channel_kind": channel_kind,
        "messages_seen": len(messages),
        "new_events": len(events),
        "events": [
            {
                "event": event.get("event"),
                "message_id": event.get("message_id"),
                "sha256": event.get("sha256"),
                "validation": event.get("validation"),
            }
            for event in events
        ],
        "receipts": receipts,
        "reactions": reactions,
    }


def _live_messages(
    client: LedgerDiscordClient,
    archive: AppendOnlyArchive,
    channel_kind: str,
    *,
    backfill: bool,
    full: bool = False,
) -> list[dict[str, Any]]:
    if full or backfill:
        return client.fetch_all_messages(channel_kind)
    after = _archive_max_message_id(archive, channel_kind)
    return client.fetch_messages(channel_kind, after=after, limit=100)


def _due_items(archive: AppendOnlyArchive, *, today: date, within_days: int) -> list[dict[str, Any]]:
    horizon = today + timedelta(days=within_days)
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for event in archive.read_events():
        validation = event.get("validation") or {}
        fields = validation.get("fields") or {}
        candidates: list[str] = []
        if validation.get("kind") == "declaration":
            candidates = list(validation.get("dates") or [])
        elif fields.get("next-check"):
            candidates = extract_dates(str(fields["next-check"]))
        for raw in candidates:
            try:
                due = date.fromisoformat(raw)
            except ValueError:
                continue
            key = (str(event.get("message_id") or ""), raw)
            if due <= horizon and key not in seen:
                seen.add(key)
                channel_kind = str(event.get("channel_kind") or "ledger")
                items.append(
                    {
                        "due": raw,
                        "overdue": due < today,
                        "kind": validation.get("kind"),
                        "entry_no": validation.get("entry_no"),
                        "message_id": event.get("message_id"),
                        "channel_kind": channel_kind,
                        "author_id": str(((event.get("message") or {}).get("author") or {}).get("id") or ""),
                        "jump_url": (
                            f"https://discord.com/channels/{GUILD_ID}/"
                            f"{CHANNELS.get(channel_kind, CHANNELS['ledger'])}/{event.get('message_id')}"
                        ),
                    }
                )
    return sorted(items, key=lambda item: (item["due"], str(item["message_id"])))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ledger-bot",
        description="台帳テントの記帳を検証・受領・書き出し・照合する最小bot",
    )
    parser.add_argument("--provider", default=DEFAULT_PROVIDER, help="secure credential provider slug")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, help_text in (
        ("validate-application", "台帳書き込み申請1件を検証する"),
        ("validate-entry", "記帳1件を検証する"),
        ("validate-card", "訂正カード1件を検証する"),
        ("validate-declaration", "自己申告1件を検証する"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("path", nargs="?", help="UTF-8 text file; omit or use - for stdin")

    p = sub.add_parser("export", help="#台帳または#自己申告を平文＋manifestへ書き出す")
    p.add_argument("--channel", choices=("application", "ledger", "declaration"), default="ledger")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-json", help="Discord message objectsのJSON")
    source.add_argument("--live", action="store_true", help="台帳botの鍵でDiscordから読む")
    p.add_argument("--out-prefix", required=True, help="出力先（.txtと.manifest.jsonを付ける）")
    p.add_argument("--force", action="store_true", help="既存の書き出しを上書きする")

    p = sub.add_parser("collate", help="2つのmanifestを照合する")
    p.add_argument("left")
    p.add_argument("right")

    p = sub.add_parser("verify-manifest", help="manifest内のhash chainを検証する")
    p.add_argument("manifest")

    p = sub.add_parser("verify-export", help="平文exportとmanifestの対応を検証する")
    p.add_argument("text")
    p.add_argument("manifest")

    for name, help_text in (
        ("scan", "新しい投稿を1回だけ観測する"),
        ("audit", "全件を読み直し、編集・欠落の観測を足す"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--channel", choices=("application", "ledger", "declaration", "both"), default="both")
        source = p.add_mutually_exclusive_group(required=True)
        source.add_argument("--source-json", help="Discord message objectsのJSON（--channel必須）")
        source.add_argument("--live", action="store_true", help="台帳botの鍵でDiscordから読む")
        p.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
        p.add_argument("--backfill", action="store_true", help="live scanで全件を読む")
        p.add_argument("--receipt", choices=("none", "warnings", "all"), default="none")
        p.add_argument("--max-receipts", type=int, default=5)
        p.add_argument("--react", action="store_true", help="✅/⚠️リアクションを付ける（liveのみ）")
        p.add_argument("--dry-run", action="store_true", help="archiveにもDiscordにも書かない")

    p = sub.add_parser("process-applications", help="申請を検証し、通ったものを#台帳へ登録する")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-json", help="申請message objectsのJSON")
    source.add_argument("--live", action="store_true", help="台帳botの鍵でDiscordから読む")
    p.add_argument("--ledger-source-json", help="台帳message objectsのJSON（source-json時）")
    p.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    p.add_argument("--max-registrations", type=int, default=5)
    p.add_argument("--dry-run", action="store_true", help="検証だけしてarchiveにもDiscordにも書かない")

    p = sub.add_parser("watch", help="live scanを繰り返す")
    p.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    p.add_argument("--interval", type=int, default=90, help="秒。最小30")
    p.add_argument("--receipt", choices=("none", "warnings", "all"), default="warnings")
    p.add_argument("--max-receipts", type=int, default=5)
    p.add_argument("--react", action="store_true")
    p.add_argument("--backfill-first", action="store_true")
    p.add_argument("--audit-every-cycles", type=int, default=40, help="全件auditの周期。0で無効")

    p = sub.add_parser("due", help="next-check・expiryが近い記録を出す")
    p.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    p.add_argument("--within-days", type=int, default=2)
    p.add_argument("--today", help="YYYY-MM-DD（省略時は今日）")

    sub.add_parser("whoami", help="台帳botの鍵で自分のidentityだけ読む")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "validate-application":
            return _validation_exit(validate_application(_read_text(args.path)))
        if args.command == "validate-entry":
            return _validation_exit(validate_entry(_read_text(args.path)))
        if args.command == "validate-card":
            return _validation_exit(validate_correction_card(_read_text(args.path)))
        if args.command == "validate-declaration":
            return _validation_exit(validate_declaration(_read_text(args.path)))

        if args.command == "export":
            if args.live:
                client = LedgerDiscordClient(args.provider)
                messages = client.fetch_all_messages(args.channel)
            else:
                messages = _read_messages(args.source_json)
            title = {
                "application": "台帳テント #台帳書き込み申請",
                "ledger": "台帳テント #台帳",
                "declaration": "台帳テント #自己申告",
            }[args.channel]
            text, manifest = build_export(messages, title=title, channel_kind=args.channel)
            manifest["text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
            prefix = Path(args.out_prefix)
            text_path = prefix.with_suffix(".txt")
            manifest_path = Path(str(prefix) + ".manifest.json")
            if not args.force and (text_path.exists() or manifest_path.exists()):
                raise ValueError("export already exists; choose another prefix or pass --force")
            text_path.parent.mkdir(parents=True, exist_ok=True)
            text_tmp = text_path.with_suffix(text_path.suffix + ".tmp")
            manifest_tmp = Path(str(manifest_path) + ".tmp")
            text_tmp.write_text(text, encoding="utf-8")
            manifest_tmp.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(text_tmp, text_path)
            os.replace(manifest_tmp, manifest_path)
            _print_json(
                {
                    "text": str(text_path),
                    "manifest": str(manifest_path),
                    "message_count": manifest["message_count"],
                    "final_chain_sha256": manifest["final_chain_sha256"],
                    "duplicate_entry_numbers": manifest["duplicate_entry_numbers"],
                    "missing_entry_numbers": manifest["missing_entry_numbers"],
                    "text_sha256": manifest["text_sha256"],
                }
            )
            return 0

        if args.command == "collate":
            left = json.loads(Path(args.left).read_text(encoding="utf-8"))
            right = json.loads(Path(args.right).read_text(encoding="utf-8"))
            result = collate_manifests(left, right)
            _print_json(result)
            return 0 if result["same"] else 3

        if args.command == "verify-manifest":
            manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            chain = "0" * 64
            for entry in manifest.get("entries", []):
                chain = sha256_text(f"{chain}\n{entry.get('sha256')}\n")
                if chain != entry.get("chain_sha256"):
                    _print_json({"ok": False, "broken_at": entry.get("message_id")})
                    return 3
            ok = chain == manifest.get("final_chain_sha256")
            _print_json({"ok": ok, "final_chain_sha256": chain})
            return 0 if ok else 3

        if args.command == "verify-export":
            manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            text_bytes = Path(args.text).read_bytes()
            text_hash = hashlib.sha256(text_bytes).hexdigest()
            chain = "0" * 64
            for entry in manifest.get("entries", []):
                chain = sha256_text(f"{chain}\n{entry.get('sha256')}\n")
            ok = (
                text_hash == manifest.get("text_sha256")
                and chain == manifest.get("final_chain_sha256")
            )
            _print_json(
                {
                    "ok": ok,
                    "text_sha256": text_hash,
                    "manifest_text_sha256": manifest.get("text_sha256"),
                    "final_chain_sha256": chain,
                }
            )
            return 0 if ok else 3

        if args.command in {"scan", "audit"}:
            archive = AppendOnlyArchive(args.archive)
            channels = ["application", "declaration"] if args.channel == "both" else [args.channel]
            if args.source_json and args.channel == "both":
                raise ValueError("--source-json requires --channel application, ledger or declaration")
            if args.max_receipts < 0:
                raise ValueError("--max-receipts must be at least 0")
            client = LedgerDiscordClient(args.provider) if args.live else None
            if client is not None and not args.dry_run:
                _retry_pending_receipts(archive, client)
            results = []
            for channel_kind in channels:
                if args.live:
                    assert client is not None
                    messages = _live_messages(
                        client,
                        archive,
                        channel_kind,
                        backfill=args.backfill,
                        full=args.command == "audit",
                    )
                else:
                    messages = _read_messages(args.source_json)
                if args.command == "audit" and not args.dry_run:
                    audit = archive.audit_current_messages(messages, channel_kind=channel_kind)
                    events = _annotate_duplicate_entries(archive, audit["appended_events"])
                    if client is not None and args.receipt != "none":
                        candidates = [
                            event
                            for event in events
                            if args.receipt == "all"
                            or (event.get("validation") or {}).get("issues")
                            or event.get("event") == "missing_observed"
                        ]
                        for event in candidates[: args.max_receipts]:
                            key = f"audit:{channel_kind}:{event.get('message_id')}:{event.get('event')}:{event.get('sha256')}"
                            if event.get("event") == "missing_observed":
                                text = (
                                    "台帳bot監査：以前観測した投稿が見当たりません"
                                    f"（message {event.get('message_id')}）。削除とは断定しません。\n"
                                    f"receipt_key：{key}"
                                )
                            else:
                                text = _receipt_text(event, key=key)
                            _deliver_receipt(archive, client, key=key, text=text)
                    if client is not None and args.react:
                        for event in events:
                            if event.get("event") in {"observed", "edited_observed"}:
                                validation = event.get("validation") or {}
                                client.add_reaction(
                                    channel_kind,
                                    str(event["message_id"]),
                                    "⚠️" if validation.get("issues") else "✅",
                                )
                    results.append(
                        {
                            "channel_kind": channel_kind,
                            "messages_seen": len(messages),
                            "new_events": len(events),
                            "missing_message_ids": audit["missing_message_ids"],
                            "newly_missing_message_ids": audit["newly_missing_message_ids"],
                            "events": [
                                {
                                    "event": event.get("event"),
                                    "message_id": event.get("message_id"),
                                    "validation": event.get("validation"),
                                }
                                for event in events
                            ],
                        }
                    )
                else:
                    results.append(
                        _scan_messages(
                            archive=archive,
                            channel_kind=channel_kind,
                            messages=messages,
                            client=None if args.dry_run else client,
                            receipt_mode=args.receipt,
                            react=args.react and not args.dry_run,
                            write_archive=not args.dry_run,
                            max_receipts=args.max_receipts,
                        )
                    )
            _print_json({"results": results})
            return 0

        if args.command == "process-applications":
            if args.max_registrations < 0:
                raise ValueError("--max-registrations must be at least 0")
            archive = AppendOnlyArchive(args.archive)
            if args.live:
                client = LedgerDiscordClient(args.provider)
                applications = client.fetch_messages("application", limit=100)
                ledger_messages = client.fetch_all_messages("ledger")
            else:
                applications = _read_messages(args.source_json)
                ledger_messages = (
                    _read_messages(args.ledger_source_json)
                    if args.ledger_source_json
                    else []
                )
                client = None
            if args.dry_run:
                results = []
                for application in applications:
                    if application.get("message_reference"):
                        continue
                    if str(application.get("content") or "").lstrip().startswith("台帳bot："):
                        continue
                    validation = validate_message("application", application)
                    results.append(
                        {
                            "application_message_id": str(application.get("id") or ""),
                            "validation": validation.to_dict(),
                        }
                    )
                _print_json({"dry_run": True, "results": results})
                return 0
            if client is None:
                raise ValueError("live registration requires --live; use --dry-run for fixtures")
            _print_json(
                process_applications(
                    archive,
                    client,
                    applications,
                    ledger_messages,
                    max_registrations=args.max_registrations,
                )
            )
            return 0

        if args.command == "watch":
            if args.interval < 30:
                raise ValueError("--interval must be at least 30 seconds")
            if args.max_receipts < 0 or args.audit_every_cycles < 0:
                raise ValueError("--max-receipts and --audit-every-cycles must be at least 0")
            archive = AppendOnlyArchive(args.archive)
            client = LedgerDiscordClient(args.provider)
            cycle = 0
            backoff = args.interval
            while True:
                try:
                    _retry_pending_receipts(archive, client)
                    do_audit = (
                        args.audit_every_cycles > 0
                        and cycle > 0
                        and cycle % args.audit_every_cycles == 0
                    )
                    applications = client.fetch_messages("application", limit=100)
                    ledger_messages = client.fetch_all_messages("ledger")
                    processed = process_applications(
                        archive,
                        client,
                        applications,
                        ledger_messages,
                        max_registrations=args.max_receipts,
                        react=args.react,
                    )
                    if processed["results"]:
                        _print_json(processed)
                    for channel_kind in ("application", "ledger", "declaration"):
                        messages = _live_messages(
                            client,
                            archive,
                            channel_kind,
                            backfill=cycle == 0 and args.backfill_first,
                            full=do_audit,
                        )
                        if do_audit:
                            audit = archive.audit_current_messages(
                                messages, channel_kind=channel_kind
                            )
                            if audit["appended_events"]:
                                _print_json(
                                    {
                                        "audit": channel_kind,
                                        "new_events": len(audit["appended_events"]),
                                        "newly_missing_message_ids": audit[
                                            "newly_missing_message_ids"
                                        ],
                                    }
                                )
                            continue
                        result = _scan_messages(
                            archive=archive,
                            channel_kind=channel_kind,
                            messages=messages,
                            client=client,
                            receipt_mode=args.receipt,
                            react=args.react,
                            write_archive=True,
                            max_receipts=args.max_receipts,
                        )
                        if result["new_events"]:
                            _print_json(result)
                    cycle += 1
                    backoff = args.interval
                    time.sleep(args.interval)
                except DiscordError as exc:
                    wait = max(backoff, int(exc.retry_after or 0) + 1)
                    print(f"watch error: {exc}; retry in {wait}s", file=sys.stderr)
                    time.sleep(wait)
                    backoff = min(backoff * 2, 900)

        if args.command == "due":
            today = (
                date.fromisoformat(args.today)
                if args.today
                else datetime.now(ZoneInfo("Asia/Tokyo")).date()
            )
            _print_json(
                {
                    "today": today.isoformat(),
                    "within_days": args.within_days,
                    "items": _due_items(
                        AppendOnlyArchive(args.archive), today=today, within_days=args.within_days
                    ),
                }
            )
            return 0

        if args.command == "whoami":
            _print_json(LedgerDiscordClient(args.provider).get_me())
            return 0
    except KeyboardInterrupt:
        return 130
    except (DiscordError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    parser.error(f"unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
