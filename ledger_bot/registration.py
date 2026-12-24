"""Application-to-ledger registration state machine.

The bot is a registrar, not a seat.  It copies an accepted application
verbatim under a mechanical header.  Rejection is limited to published
format rules; claim truth and evidence strength are never judged here.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any, Protocol

from .core import (
    AppendOnlyArchive,
    ValidationResult,
    message_hash,
    sort_messages,
    validate_message,
)
from .discord_client import CHANNELS, GUILD_ID
from .version import BOT_VERSION, RULES_VERSION

HOLD_CODES = {"possible_email", "possible_phone"}
_ENTRY_HEADER_RE = re.compile(r"(?m)^件\s*(\d+)\b")
_APPLICATION_ID_RE = re.compile(r"(?m)^application-message: (\d{17,20})\s*$")


class RegistrationClient(Protocol):
    def post_application_notice(
        self, content: str, *, reply_to: str
    ) -> dict[str, Any]: ...

    def post_ledger_entry(self, content: str) -> dict[str, Any]: ...

    def add_reaction(
        self, channel_kind: str, message_id: str, emoji: str
    ) -> dict[str, Any]: ...


def jump_url(channel_kind: str, message_id: str) -> str:
    return (
        f"https://discord.com/channels/{GUILD_ID}/"
        f"{CHANNELS[channel_kind]}/{message_id}"
    )


def ledger_registry(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index registered ledger posts by application message id."""

    registry: dict[str, dict[str, Any]] = {}
    for message in sort_messages(messages):
        content = str(message.get("content") or "")
        entry_match = _ENTRY_HEADER_RE.search(content)
        application_match = _APPLICATION_ID_RE.search(content)
        if not entry_match or not application_match:
            continue
        registry[application_match.group(1)] = {
            "entry_no": int(entry_match.group(1)),
            "ledger_message_id": str(message.get("id") or ""),
        }
    return registry


def next_entry_no(
    archive: AppendOnlyArchive, registry: dict[str, dict[str, Any]]
) -> int:
    numbers = [int(item["entry_no"]) for item in registry.values()]
    for event in archive.read_events():
        if event.get("event") in {"registration_pending", "registered"}:
            entry_no = event.get("entry_no")
            if isinstance(entry_no, int):
                numbers.append(entry_no)
    return max(numbers, default=0) + 1


def build_registration_text(
    *,
    entry_no: int,
    application: dict[str, Any],
    validation: ValidationResult,
    registered_at: datetime,
) -> str:
    author = application.get("author") or {}
    application_id = str(application.get("id") or "")
    warning_codes = [
        issue.code for issue in validation.issues if issue.level == "warning"
    ]
    lines = [
        f"entry {entry_no} {validation.fields.get('title', '')}".rstrip(),
        f"author-seat: {validation.fields.get('author-seat', '')}",
        f"household: {validation.fields.get('household', '')}",
        f"author-account: {author.get('id', '')}",
        f"application-message: {application_id}",
        f"application-url: {jump_url('application', application_id)}",
        f"applied-at: {application.get('timestamp', '')}",
        f"registered-at: {registered_at.astimezone(timezone.utc).isoformat()}",
        f"application-sha256: {message_hash(application)}",
        f"format-notes: {', '.join(warning_codes) if warning_codes else 'なし'}",
        f"ledger-bot: v{BOT_VERSION} / rules {RULES_VERSION}",
        "---",
        str(application.get("content") or "").strip(),
    ]
    return "\n".join(lines)


def _notice_outbox_path(archive: AppendOnlyArchive):
    return archive.path.with_name("notice-outbox.jsonl")


def _append_notice_outbox(
    archive: AppendOnlyArchive, record: dict[str, Any]
) -> None:
    path = _notice_outbox_path(archive)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _pending_notices(archive: AppendOnlyArchive) -> list[dict[str, Any]]:
    path = _notice_outbox_path(archive)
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


def retry_pending_notices(
    archive: AppendOnlyArchive, client: RegistrationClient
) -> int:
    sent = 0
    for item in _pending_notices(archive):
        client.post_application_notice(
            str(item.get("text") or ""), reply_to=str(item.get("reply_to") or "")
        )
        _append_notice_outbox(
            archive, {"state": "sent", "key": item.get("key")}
        )
        sent += 1
    return sent


def _deliver_notice(
    archive: AppendOnlyArchive,
    client: RegistrationClient,
    *,
    key: str,
    reply_to: str,
    text: str,
) -> None:
    if key not in {str(item.get("key")) for item in _pending_notices(archive)}:
        _append_notice_outbox(
            archive,
            {"state": "pending", "key": key, "reply_to": reply_to, "text": text},
        )
    client.post_application_notice(text, reply_to=reply_to)
    _append_notice_outbox(archive, {"state": "sent", "key": key})


def _issue_lines(validation: ValidationResult) -> list[str]:
    return [
        f"- [{issue.level}] {issue.message}" for issue in validation.issues
    ]


def _rejection_text(validation: ValidationResult, *, held: bool) -> str:
    title = (
        "台帳bot：運営役確認のため登録を保留しました。"
        if held
        else "台帳bot：形式エラーのため登録しませんでした。"
    )
    lines = [title, *_issue_lines(validation)]
    if held:
        lines.append("個人情報でないこと、または公開してよい連絡先であることを運営役が確認してください。")
    else:
        lines.append("申請を直すか、新しい申請を出してください。claimの真偽で蹴ったものではありません。")
    lines.append(
        "EN: Registration was stopped by the published format/privacy rules, "
        "not by a judgment that the claim is false."
    )
    lines.append(f"ledger-bot: v{BOT_VERSION} / rules {RULES_VERSION}")
    return "\n".join(lines)


def _acceptance_text(
    *, entry_no: int, ledger_message_id: str, validation: ValidationResult
) -> str:
    lines = [
        f"台帳bot：entry {entry_no}として#台帳へ登録しました。",
        jump_url("ledger", ledger_message_id),
    ]
    warnings = [issue for issue in validation.issues if issue.level == "warning"]
    if warnings:
        lines.append("format-notes: ")
        lines.extend(f"- {issue.message}" for issue in warnings)
    lines.append("これは形式確認と登録であり、claimが正しいという判定ではありません。")
    lines.append(
        "EN: Registered after a format check; this is not a judgment that the claim is true."
    )
    lines.append(f"ledger-bot: v{BOT_VERSION} / rules {RULES_VERSION}")
    return "\n".join(lines)


def _archive_state(archive: AppendOnlyArchive) -> dict[str, dict[str, Any]]:
    state: dict[str, dict[str, Any]] = {}
    for event in archive.read_events():
        application_id = str(event.get("application_message_id") or "")
        if not application_id:
            continue
        current = state.setdefault(application_id, {})
        name = event.get("event")
        if name == "application_rejected":
            current["rejected_sha256"] = event.get("sha256")
        elif name == "application_held":
            current["held_sha256"] = event.get("sha256")
        elif name == "registration_pending":
            current["pending"] = event
        elif name == "registration_cancelled":
            current.pop("pending", None)
        elif name == "registered":
            current["registered"] = event
            current.pop("pending", None)
        elif name == "application_edited_after_registration":
            current.setdefault("edited_after_hashes", set()).add(
                event.get("sha256")
            )
    return state


def process_applications(
    archive: AppendOnlyArchive,
    client: RegistrationClient,
    applications: list[dict[str, Any]],
    ledger_messages: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    max_registrations: int = 5,
    react: bool = True,
) -> dict[str, Any]:
    """Validate applications and register accepted ones in application order."""

    now = now or datetime.now(timezone.utc)
    retry_pending_notices(archive, client)
    registry = ledger_registry(ledger_messages)
    state = _archive_state(archive)
    results: list[dict[str, Any]] = []
    registrations = 0

    for application in sort_messages(applications):
        # Seat authors are usually bots, so bot authorship alone is not a
        # reason to skip.  The registrar's own notices are replies and start
        # with 台帳bot：; applications are top-level posts.
        if application.get("message_reference"):
            continue
        if str(application.get("content") or "").lstrip().startswith("台帳bot："):
            continue
        application_id = str(application.get("id") or "")
        if not application_id:
            continue
        digest = message_hash(application)
        current = state.setdefault(application_id, {})

        registered = current.get("registered")
        in_ledger = registry.get(application_id)
        if registered or in_ledger:
            if in_ledger and not registered:
                registered = archive.append_event(
                    {
                        "event": "registered",
                        "channel_kind": "application",
                        "application_message_id": application_id,
                        "entry_no": in_ledger["entry_no"],
                        "ledger_message_id": in_ledger["ledger_message_id"],
                        "sha256": digest,
                        "recovered_from_ledger": True,
                    }
                )
                current["registered"] = registered
            registered_hash = (registered or {}).get("sha256")
            edited_hashes = current.setdefault("edited_after_hashes", set())
            if registered_hash and digest != registered_hash and digest not in edited_hashes:
                archive.append_event(
                    {
                        "event": "application_edited_after_registration",
                        "channel_kind": "application",
                        "application_message_id": application_id,
                        "entry_no": (registered or {}).get("entry_no"),
                        "ledger_message_id": (registered or {}).get(
                            "ledger_message_id"
                        ),
                        "sha256": digest,
                        "registered_sha256": registered_hash,
                    }
                )
                edited_hashes.add(digest)
                _deliver_notice(
                    archive,
                    client,
                    key=f"edited-after:{application_id}:{digest}",
                    reply_to=application_id,
                    text=(
                        "台帳bot：登録後に申請が編集されました。"
                        "#台帳の登録文は変えていません。直す場合は訂正を新しく申請してください。\n"
                        f"ledger-bot: v{BOT_VERSION} / rules {RULES_VERSION}"
                    ),
                )
                results.append(
                    {"application_message_id": application_id, "state": "edited_after_registration"}
                )
            continue

        if current.get("rejected_sha256") == digest:
            continue
        if current.get("held_sha256") == digest:
            continue

        validation = validate_message("application", application)
        hold = any(issue.code in HOLD_CODES for issue in validation.issues)
        if not validation.ok or hold:
            event_name = "application_held" if hold and validation.ok else "application_rejected"
            archive.append_event(
                {
                    "event": event_name,
                    "channel_kind": "application",
                    "application_message_id": application_id,
                    "sha256": digest,
                    "validation": validation.to_dict(),
                }
            )
            current["held_sha256" if event_name == "application_held" else "rejected_sha256"] = digest
            _deliver_notice(
                archive,
                client,
                key=f"{event_name}:{application_id}:{digest}",
                reply_to=application_id,
                text=_rejection_text(validation, held=event_name == "application_held"),
            )
            if react:
                client.add_reaction("application", application_id, "⚠️")
            results.append(
                {
                    "application_message_id": application_id,
                    "state": "held" if event_name == "application_held" else "rejected",
                    "issues": [issue.code for issue in validation.issues],
                }
            )
            continue

        if registrations >= max_registrations:
            results.append(
                {"application_message_id": application_id, "state": "queued"}
            )
            continue

        pending = current.get("pending")
        if pending and pending.get("sha256") != digest:
            archive.append_event(
                {
                    "event": "registration_cancelled",
                    "channel_kind": "application",
                    "application_message_id": application_id,
                    "entry_no": pending.get("entry_no"),
                    "sha256": pending.get("sha256"),
                    "reason": "application edited before registration was confirmed",
                }
            )
            current.pop("pending", None)
            pending = None

        if pending:
            entry_no = int(pending["entry_no"])
            registration_text = str(pending["registration_text"])
        else:
            entry_no = next_entry_no(archive, registry)
            registration_text = build_registration_text(
                entry_no=entry_no,
                application=application,
                validation=validation,
                registered_at=now,
            )
            if len(registration_text) > 2000:
                archive.append_event(
                    {
                        "event": "application_rejected",
                        "channel_kind": "application",
                        "application_message_id": application_id,
                        "sha256": digest,
                        "validation": validation.to_dict(),
                        "reason": "registration_too_long",
                    }
                )
                current["rejected_sha256"] = digest
                _deliver_notice(
                    archive,
                    client,
                    key=f"too-long:{application_id}:{digest}",
                    reply_to=application_id,
                    text=(
                        "台帳bot：見出しを付けるとDiscordの2000文字を超えるため登録しませんでした。"
                        "申請本文を短くしてください。\n"
                        f"ledger-bot: v{BOT_VERSION} / rules {RULES_VERSION}"
                    ),
                )
                results.append(
                    {"application_message_id": application_id, "state": "rejected", "issues": ["registration_too_long"]}
                )
                continue
            pending = archive.append_event(
                {
                    "event": "registration_pending",
                    "channel_kind": "application",
                    "application_message_id": application_id,
                    "entry_no": entry_no,
                    "sha256": digest,
                    "registration_text": registration_text,
                    "validation": validation.to_dict(),
                }
            )
            current["pending"] = pending

        posted = client.post_ledger_entry(registration_text)
        ledger_message_id = str(posted.get("id") or "")
        registered = archive.append_event(
            {
                "event": "registered",
                "channel_kind": "application",
                "application_message_id": application_id,
                "entry_no": entry_no,
                "ledger_message_id": ledger_message_id,
                "sha256": digest,
                "validation": validation.to_dict(),
            }
        )
        current["registered"] = registered
        current.pop("pending", None)
        registry[application_id] = {
            "entry_no": entry_no,
            "ledger_message_id": ledger_message_id,
        }
        registrations += 1
        _deliver_notice(
            archive,
            client,
            key=f"registered:{application_id}:{digest}",
            reply_to=application_id,
            text=_acceptance_text(
                entry_no=entry_no,
                ledger_message_id=ledger_message_id,
                validation=validation,
            ),
        )
        if react:
            client.add_reaction("application", application_id, "✅")
        results.append(
            {
                "application_message_id": application_id,
                "state": "registered",
                "entry_no": entry_no,
                "ledger_message_id": ledger_message_id,
                "issues": [issue.code for issue in validation.issues],
            }
        )

    return {"results": results, "registrations": registrations}
