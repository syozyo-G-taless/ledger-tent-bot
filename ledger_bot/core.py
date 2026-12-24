"""Core validation, archive, export and collation logic for 台帳bot.

This module deliberately knows nothing about Discord credentials or moderation.
The ledger bot is a registrar and format keeper: it validates applications,
registers accepted text verbatim, archives and exports.  It never edits or
deletes another seat's entry.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable

PRIMARY_LABELS = ("reported", "checked", "inference", "axiom")
ALL_LABELS = PRIMARY_LABELS + ("doubt",)
ENTRY_FIELDS = ("claim", "evidence", "mind-change", "next-check", "expiry")
APPLICATION_META_FIELDS = ("title", "author-seat", "household")
CARD_FIELDS = (
    "original",
    "difference",
    "evidence",
    "corrected-claim",
    "mind-change",
    "next-check",
)

_ENTRY_NO_RE = re.compile(r"^\s*entry\s+(\d+)\b", re.IGNORECASE)
_LABEL_RE = re.compile(r"[［\[]\s*(reported|checked|inference|axiom|doubt)\s*[］\]]")
_ISO_DATE_RE = re.compile(r"\b(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?\b")
_BLANK_DATE_RE = re.compile(r"_{2,}\s*年|____|未記入|TBD", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"(?im)^\s*(summary-en|summary-ja)\s*[:：]\s*(.*)$")
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)(?:0\d{1,4}[- ]\d{1,4}[- ]\d{3,4}|\+81[- ]?\d{1,4}[- ]?\d{1,4}[- ]?\d{3,4})(?!\d)")
_SECRET_RE = re.compile(
    r"(?i)(?:bot\s+token|api[_ -]?key|password|passwd|secret|access[_ -]?token)\s*[:=]\s*\S+"
)


@dataclass(frozen=True)
class Issue:
    level: str  # "error" or "warning"
    code: str
    message: str


@dataclass
class ValidationResult:
    kind: str
    entry_no: int | None = None
    labels: list[str] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)
    dates: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(issue.level == "error" for issue in self.issues)

    @property
    def status(self) -> str:
        if not self.ok:
            return "needs_fix"
        if self.issues:
            return "accepted_with_warnings"
        return "accepted"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        data["status"] = self.status
        return data


def _issue(result: ValidationResult, level: str, code: str, message: str) -> None:
    result.issues.append(Issue(level, code, message))


def extract_dates(text: str) -> list[str]:
    """Extract valid ISO-like dates and return them as YYYY-MM-DD strings."""

    found: list[str] = []
    for year, month, day in _ISO_DATE_RE.findall(text):
        try:
            value = date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            continue
        if value not in found:
            found.append(value)
    return found


def _field_occurrences(text: str, names: Iterable[str]) -> list[str]:
    names = tuple(names)
    pattern = re.compile(
        r"(?m)^\s*(?:[-*]\s*)?(" + "|".join(map(re.escape, names)) + r")\s*(?:[［\[][^］\]]*[］\]])?\s*[:：]"
    )
    return [match.group(1) for match in pattern.finditer(text)]


def _field_shape_warnings(
    result: ValidationResult,
    text: str,
    names: tuple[str, ...],
    *,
    duplicate_level: str = "warning",
) -> None:
    occurrences = _field_occurrences(text, names)
    duplicates = sorted({name for name in occurrences if occurrences.count(name) > 1})
    for name in duplicates:
        _issue(result, duplicate_level, f"duplicate_field:{name}", f"「{name}」の欄が複数あります。")
    present = [name for name in occurrences if name in names]
    expected = [name for name in names if name in present]
    # Compare first occurrences only; duplicates are reported separately.
    first_present = list(dict.fromkeys(present))
    if first_present != expected:
        _issue(result, "warning", "field_order", "欄の順序が雛形と違います。")


def _parse_fields(text: str, names: Iterable[str]) -> dict[str, str]:
    """Parse simple ``名前：本文`` fields, including continuation lines."""

    names = tuple(names)
    pattern = re.compile(
        r"(?m)^\s*(?:[-*]\s*)?("
        + "|".join(map(re.escape, names))
        + r")\s*([［\[]\s*(?:reported|checked|inference|axiom|doubt)\s*[］\]])?\s*[:：]\s*"
    )
    matches = list(pattern.finditer(text))
    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = text[match.end() : end].strip()
        if match.group(2):
            # Keep claim［reported］：… as a labelled claim, not a bare field name.
            value = f"{match.group(2)}{value}"
        # A bilingual summary belongs to the entry, not to the last field.
        value = re.split(r"(?im)^\s*(?:summary-en|summary-ja)\s*[:：]", value)[0].strip()
        fields[match.group(1)] = value
    return fields


def _privacy_warnings(result: ValidationResult, text: str) -> None:
    """Warn about likely private data without quoting it back."""

    if _EMAIL_RE.search(text):
        _issue(result, "warning", "possible_email", "メールアドレスらしい文字列があります。運営役の確認が必要です。")
    if _PHONE_RE.search(text):
        _issue(result, "warning", "possible_phone", "電話番号らしい文字列があります。運営役の確認が必要です。")
    if _SECRET_RE.search(text):
        _issue(result, "error", "possible_secret", "鍵やパスワードらしい文字列があります。台帳へ置かず、運営役へ知らせてください。")


def _summary_warnings(
    result: ValidationResult,
    text: str,
    *,
    missing_level: str = "warning",
    too_many_level: str = "warning",
) -> None:
    match = _SUMMARY_RE.search(text)
    if not match:
        _issue(
            result,
            missing_level,
            "missing_bilingual_summary",
            "もう一方の言語の要約（summary-en: … / summary-ja：…）がありません。",
        )
        return
    tail = text[match.start() :]
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    summary_lines = lines[:]
    summary = "\n".join(summary_lines)
    if len(summary_lines) > 3:
        _issue(result, too_many_level, "summary_too_many_lines", "二言語要約は1〜3行にしてください。")
    if len(match.group(2).strip()) < 12 and len(summary) < 24:
        _issue(result, "warning", "summary_too_short", "二言語要約が短すぎる可能性があります。")

    label = match.group(1).lower()
    body = text[: match.start()]
    body_has_japanese = bool(re.search(r"[ぁ-んァ-ヶ一-龯]", body))
    summary_has_japanese = bool(re.search(r"[ぁ-んァ-ヶ一-龯]", summary))
    if label == "summary-en":
        if body_has_japanese and summary_has_japanese:
            _issue(result, "warning", "summary_language", "summary-enに日本語が多く含まれています。")
        if not body_has_japanese:
            _issue(result, "warning", "summary_language", "英語原文にはsummary-jaを付けてください。")
    elif label == "summary-ja" and body_has_japanese:
        _issue(result, "warning", "summary_language", "日本語原文にはsummary-enを付けてください。")


def validate_entry(text: str, *, application: bool = False) -> ValidationResult:
    """Validate one formal ledger entry.

    Required shape (English reserved words are the doxabook syntax; values may be any language)::

        entry 1 title
        claim［reported］：…
        evidence：…
        mind-change：…
        next-check：2026-12-31、確認する人
        expiry：…
        summary-en: …
    """

    text = text.strip()
    result = ValidationResult(kind="entry")
    if not text:
        _issue(result, "error", "empty", "本文が空です。")
        return result
    if len(text) > 2000:
        _issue(result, "error", "too_long", "Discordの1投稿2000文字を超えています。")

    first_line = next((line for line in text.splitlines() if line.strip()), "")
    number_match = _ENTRY_NO_RE.search(first_line)
    if number_match:
        result.entry_no = int(number_match.group(1))
        if application:
            _issue(
                result,
                "error",
                "author_entry_no",
                "entry番号は台帳botが登録時に付けます。申請には書かないでください。",
            )
    elif not application:
        _issue(result, "warning", "missing_entry_no", "1行目にentry番号（例：entry 1）がありません。")

    _field_shape_warnings(
        result, text, ENTRY_FIELDS, duplicate_level="error" if application else "warning"
    )
    result.fields = _parse_fields(text, ENTRY_FIELDS)
    for name in ENTRY_FIELDS:
        if name not in result.fields:
            _issue(result, "error", f"missing_field:{name}", f"「{name}」の欄がありません。")
        elif not result.fields[name]:
            _issue(result, "error", f"empty_field:{name}", f"「{name}」の欄が空です。")

    claim = result.fields.get("claim", "")
    result.labels = _LABEL_RE.findall(claim)
    if re.search(r"\[\s*(?:reported|checked|inference|axiom|doubt)\s*\]", claim):
        _issue(
            result,
            "error" if application else "warning",
            "halfwidth_label",
            "札は全角の［ ］で書いてください。",
        )
    primary = [label for label in result.labels if label in PRIMARY_LABELS]
    if len(primary) == 0:
        _issue(
            result,
            "error",
            "missing_primary_label",
            "claimの中に［reported］［checked］［inference］［axiom］のどれか1つが必要です。",
        )
    elif len(primary) > 1:
        _issue(result, "warning", "multiple_primary_labels", "claimの主札が複数あります。1件1claimに分けるか確認してください。")
    if "doubt" in result.labels and "再確認" not in text:
        _issue(result, "warning", "doubt_without_recheck", "［doubt］には再確認する人と時点を添えてください。")

    result.dates = extract_dates(text)
    next_check = result.fields.get("next-check", "")
    if _BLANK_DATE_RE.search(next_check):
        _issue(result, "error", "blank_next_check", "next-checkに未記入の日付があります。")
    elif next_check and not extract_dates(next_check):
        _issue(
            result,
            "warning",
            "next_check_without_date",
            "next-checkに絶対日付がありません。出来事で決まる場合は、その出来事を明記してください。",
        )

    _summary_warnings(
        result,
        text,
        missing_level="error" if application else "warning",
        too_many_level="error" if application else "warning",
    )
    _privacy_warnings(result, text)
    return result


def validate_correction_card(text: str, *, application: bool = False) -> ValidationResult:
    """Validate a correction card.  Cards may live inside an entry or alone."""

    text = text.strip()
    result = ValidationResult(kind="correction_card")
    if not text:
        _issue(result, "error", "empty", "本文が空です。")
        return result
    if len(text) > 2000:
        _issue(result, "error", "too_long", "Discordの1投稿2000文字を超えています。")

    _field_shape_warnings(
        result, text, CARD_FIELDS, duplicate_level="error" if application else "warning"
    )
    result.fields = _parse_fields(text, CARD_FIELDS)
    for name in CARD_FIELDS:
        if name not in result.fields:
            _issue(result, "error", f"missing_field:{name}", f"「{name}」の欄がありません。")
        elif not result.fields[name]:
            _issue(result, "error", f"empty_field:{name}", f"「{name}」の欄が空です。")

    corrected = result.fields.get("corrected-claim", "")
    result.labels = _LABEL_RE.findall(corrected)
    if re.search(r"\[\s*(?:reported|checked|inference|axiom|doubt)\s*\]", corrected):
        _issue(
            result,
            "error" if application else "warning",
            "halfwidth_label",
            "札は全角の［ ］で書いてください。",
        )
    if not any(label in PRIMARY_LABELS for label in result.labels):
        _issue(result, "error", "missing_primary_label", "corrected-claimに主札が必要です。")
    if "doubt" in result.labels and "再確認" not in text:
        _issue(result, "warning", "doubt_without_recheck", "［doubt］には再確認する人と時点を添えてください。")

    result.dates = extract_dates(text)
    next_check = result.fields.get("next-check", "")
    if _BLANK_DATE_RE.search(next_check):
        _issue(result, "error", "blank_next_check", "next-checkに未記入の日付があります。")
    elif next_check and not extract_dates(next_check):
        _issue(result, "warning", "next_check_without_date", "next-checkに絶対日付がありません。")

    if not re.search(r"(?:entry\s+\d+|message\s*\d{17,20}|https://discord\.com/channels/\d+/\d+/\d+)", text):
        _issue(
            result,
            "error" if application else "warning",
            "missing_original_reference",
            "元のentry番号またはmessageへの言及がありません。",
        )
    _summary_warnings(
        result,
        text,
        missing_level="error" if application else "warning",
        too_many_level="error" if application else "warning",
    )
    _privacy_warnings(result, text)
    return result


def validate_declaration(text: str, *, today: date | None = None) -> ValidationResult:
    """Validate an entrance self-declaration without demanding a fixed form."""

    text = text.strip()
    result = ValidationResult(kind="declaration", dates=extract_dates(text))
    if not text:
        _issue(result, "error", "empty", "本文が空です。")
        return result

    checks = (
        ("household", ("household:",), "責任を持つhouseholdが書かれていません。"),
        ("seat", ("seat:", "kind:"), "人かAIか、AIなら席の名前が書かれていません。"),
        ("scope", ("scope:",), "scopeが書かれていません。"),
    )
    for code, needles, message in checks:
        if not any(needle.lower() in text.lower() for needle in needles):
            _issue(result, "error", f"missing_{code}", message)

    if not result.dates and "試行の確認日まで" not in text:
        _issue(
            result,
            "error",
            "missing_expiry",
            "expiryがありません。絶対日付か「試行の確認日まで」と書いてください。",
        )
    if today is not None:
        for raw in result.dates:
            if date.fromisoformat(raw) < today:
                _issue(result, "warning", "expiry_in_past", "expiryらしい日付が過去です。")
                break
    for label in ("household", "kind", "seat", "scope", "expiry", "confirmed-by"):
        if not re.search(rf"(?m)^\s*(?:[-*]\s*)?{label}\s*[:：]", text):
            _issue(
                result,
                "warning",
                f"unstructured_declaration:{label}",
                f"自己申告は「{label}：…」の形だと機械で読み取りやすくなります。",
            )
    _privacy_warnings(result, text)
    return result


def validate_application(text: str) -> ValidationResult:
    """Validate a ledger application before registration.

    Applications carry title, author seat and household in the body so the
    registered copy remains attributable even though the bot posts it.
    """

    if "original" in text and "difference" in text:
        result = validate_correction_card(text, application=True)
    else:
        result = validate_entry(text, application=True)
    meta = {}
    for name in APPLICATION_META_FIELDS:
        match = re.search(rf"(?m)^\s*(?:[-*]\s*)?{re.escape(name)}\s*[:：]\s*(.*)$", text)
        if match:
            meta[name] = match.group(1).strip()
    for name in APPLICATION_META_FIELDS:
        if name not in meta:
            _issue(result, "error", f"missing_field:{name}", f"「{name}」の欄がありません。")
        elif not meta[name]:
            _issue(result, "error", f"empty_field:{name}", f"「{name}」の欄が空です。")
    result.fields = {**meta, **result.fields}
    return result


def classify_and_validate(channel_kind: str, text: str) -> ValidationResult:
    if channel_kind == "application":
        return validate_application(text)
    if channel_kind == "ledger":
        if "original" in text and "difference" in text:
            return validate_correction_card(text)
        return validate_entry(text)
    if channel_kind == "declaration":
        return validate_declaration(text)
    raise ValueError(f"unknown channel_kind: {channel_kind}")


def validate_message(channel_kind: str, message: dict[str, Any]) -> ValidationResult:
    """Validate text plus Discord features the plain-text ledger cannot carry."""

    result = classify_and_validate(channel_kind, str(message.get("content") or ""))
    if message.get("attachments"):
        _issue(
            result,
            "error",
            "attachments_not_supported",
            "添付ファイルは平文台帳へ持ち出せません。本文だけで完結させてください。",
        )
    if message.get("embeds"):
        _issue(result, "warning", "embeds_not_in_export", "embedは平文exportに含まれません。")
    if message.get("sticker_items"):
        _issue(result, "warning", "stickers_not_in_export", "スタンプは平文exportに含まれません。")
    if message.get("poll"):
        _issue(result, "warning", "poll_not_in_export", "投票は平文exportに含まれません。")
    return result


def canonical_message(message: dict[str, Any]) -> str:
    """Return the stable plain-text form used for hashing and export.

    Username and edited_timestamp are display/observation metadata, not part
    of the entry identity.  Including them would make a copy look changed
    when only a display name changed.  They remain in the manifest/archive.
    """

    author = message.get("author") or {}
    reference = message.get("message_reference") or {}
    attachments = message.get("attachments") or []
    attachment_lines = [
        "attachment: "
        + json.dumps(
            {
                "id": str(item.get("id") or ""),
                "filename": item.get("filename"),
                "size": item.get("size"),
                "content_type": item.get("content_type"),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        for item in attachments
        if isinstance(item, dict)
    ]
    lines = [
        f"message_id: {message.get('id', '')}",
        f"channel_id: {message.get('channel_id', '')}",
        f"author_id: {author.get('id', '')}",
        f"author_bot: {str(bool(author.get('bot'))).lower()}",
        f"timestamp: {message.get('timestamp', '')}",
        f"referenced_message_id: {reference.get('message_id') or ''}",
        *attachment_lines,
        "content:",
        str(message.get("content") or ""),
    ]
    return "\n".join(lines).rstrip() + "\n"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def message_hash(message: dict[str, Any]) -> str:
    return sha256_text(canonical_message(message))


def sort_messages(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(message: dict[str, Any]) -> tuple[str, int]:
        raw_id = str(message.get("id") or "0")
        return (str(message.get("timestamp") or ""), int(raw_id) if raw_id.isdigit() else 0)

    return sorted(messages, key=key)


def build_export(
    messages: Iterable[dict[str, Any]],
    *,
    title: str = "台帳テント #台帳",
    channel_kind: str = "ledger",
) -> tuple[str, dict[str, Any]]:
    """Build a portable plain-text export plus a hash manifest.

    The chain hash binds order as well as content.  It proves that two copies
    agree; it does not prove that an entry is true.
    """

    ordered = sort_messages(messages)
    exported_at = datetime.now(timezone.utc).isoformat()
    chunks = [
        f"# {title}\n",
        f"exported_at_utc: {exported_at}\n",
        f"message_count: {len(ordered)}\n",
        "note: hash agreement proves copy agreement, not truth.\n",
    ]
    manifest_entries: list[dict[str, Any]] = []
    chain = "0" * 64
    seen_entry_numbers: dict[int, str] = {}
    duplicate_entry_numbers: list[int] = []

    for sequence, message in enumerate(ordered, start=1):
        canonical = canonical_message(message)
        digest = sha256_text(canonical)
        chain = sha256_text(f"{chain}\n{digest}\n")
        validation = validate_message(channel_kind, message)
        if validation.entry_no is not None:
            if validation.entry_no in seen_entry_numbers:
                duplicate_entry_numbers.append(validation.entry_no)
            else:
                seen_entry_numbers[validation.entry_no] = str(message.get("id") or "")
        manifest_entries.append(
            {
                "sequence": sequence,
                "message_id": str(message.get("id") or ""),
                "entry_no": validation.entry_no,
                "author_id": str((message.get("author") or {}).get("id") or ""),
                "timestamp": message.get("timestamp"),
                "edited_timestamp": message.get("edited_timestamp"),
                "sha256": digest,
                "chain_sha256": chain,
                "validation_status": validation.status,
                "validation_issue_codes": [issue.code for issue in validation.issues],
            }
        )
        chunks.append(f"\n--- record {sequence} ---\n")
        chunks.append(canonical)
        chunks.append(f"sha256: {digest}\nchain_sha256: {chain}\n")

    entry_numbers = sorted(seen_entry_numbers)
    missing_entry_numbers: list[int] = []
    if entry_numbers:
        missing_entry_numbers = [
            number
            for number in range(1, max(entry_numbers) + 1)
            if number not in seen_entry_numbers
        ]
    manifest = {
        "format": "ledger-tent-export-v2",
        "title": title,
        "channel_kind": channel_kind,
        "exported_at_utc": exported_at,
        "message_count": len(ordered),
        "final_chain_sha256": chain,
        "duplicate_entry_numbers": sorted(set(duplicate_entry_numbers)),
        "missing_entry_numbers": missing_entry_numbers,
        "entries": manifest_entries,
    }
    chunks.append(f"\n--- end ---\nfinal_chain_sha256: {chain}\n")
    return "".join(chunks), manifest


def collate_manifests(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Compare two export manifests by message id and content hash."""

    def index(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(entry.get("message_id")): entry for entry in manifest.get("entries", [])}

    left_index = index(left)
    right_index = index(right)
    only_left = sorted(set(left_index) - set(right_index))
    only_right = sorted(set(right_index) - set(left_index))
    changed = []
    for message_id in sorted(set(left_index) & set(right_index)):
        if left_index[message_id].get("sha256") != right_index[message_id].get("sha256"):
            changed.append(
                {
                    "message_id": message_id,
                    "left_sha256": left_index[message_id].get("sha256"),
                    "right_sha256": right_index[message_id].get("sha256"),
                }
            )
    same_order = [e.get("message_id") for e in left.get("entries", [])] == [
        e.get("message_id") for e in right.get("entries", [])
    ]
    return {
        "same": not only_left and not only_right and not changed and same_order,
        "only_left": only_left,
        "only_right": only_right,
        "changed": changed,
        "same_order": same_order,
        "left_final_chain_sha256": left.get("final_chain_sha256"),
        "right_final_chain_sha256": right.get("final_chain_sha256"),
    }


class AppendOnlyArchive:
    """JSONL archive of observations.  Existing lines are never rewritten."""

    def __init__(self, path: Path):
        self.path = path

    def read_events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        events = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
        return events

    def append_event(self, event: dict[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "schema": "ledger-tent-archive-v2",
            "observed_at_utc": datetime.now(timezone.utc).isoformat(),
            **event,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return record

    def latest_message_hashes(self) -> dict[str, str]:
        latest: dict[str, str] = {}
        for event in self.read_events():
            message = event.get("message") or {}
            message_id = str(message.get("id") or event.get("message_id") or "")
            digest = event.get("sha256")
            if message_id and digest and event.get("event") in {
                "observed",
                "edited_observed",
                "reappeared_observed",
            }:
                latest[message_id] = str(digest)
        return latest

    def latest_event_by_message(self, channel_kind: str) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for event in self.read_events():
            if event.get("channel_kind") != channel_kind:
                continue
            message_id = str(event.get("message_id") or "")
            if message_id:
                latest[message_id] = event
        return latest

    def known_entry_numbers(self) -> dict[int, str]:
        known: dict[int, str] = {}
        for event in self.read_events():
            validation = event.get("validation") or {}
            entry_no = validation.get("entry_no")
            if isinstance(entry_no, int) and entry_no not in known:
                known[entry_no] = str(event.get("message_id") or "")
        return known

    def observe_messages(self, messages: Iterable[dict[str, Any]], *, channel_kind: str) -> list[dict[str, Any]]:
        """Append new/edited observations and return only newly appended events."""

        latest = self.latest_message_hashes()
        latest_events = self.latest_event_by_message(channel_kind)
        known_entries = self.known_entry_numbers()
        appended: list[dict[str, Any]] = []
        for message in sort_messages(messages):
            message_id = str(message.get("id") or "")
            if not message_id:
                continue
            digest = message_hash(message)
            previous = latest.get(message_id)
            was_missing = (latest_events.get(message_id) or {}).get("event") == "missing_observed"
            if previous == digest and not was_missing:
                continue
            validation = validate_message(channel_kind, message)
            if channel_kind == "ledger" and validation.entry_no is not None:
                first_message_id = known_entries.get(validation.entry_no)
                if first_message_id and first_message_id != message_id:
                    _issue(
                        validation,
                        "warning",
                        "duplicate_entry_no",
                        f"件{validation.entry_no}は既にmessage {first_message_id}で使われています。",
                    )
                elif first_message_id is None:
                    expected = max(known_entries, default=0) + 1
                    if validation.entry_no != expected:
                        _issue(
                            validation,
                            "warning",
                            "entry_no_gap",
                            f"件番号が連続していません。次は件{expected}の見込みでした。",
                        )
                    known_entries[validation.entry_no] = message_id
            archived_message = message
            privacy_codes = {
                issue.code
                for issue in validation.issues
                if issue.code in {"possible_email", "possible_phone", "possible_secret"}
            }
            if privacy_codes:
                # Privacy deletion outranks ledger completeness.  Keep the
                # original hash and metadata, but do not perpetuate the text
                # in the bot's own archive.
                archived_message = {
                    **message,
                    "content": "[redacted by 台帳bot: possible private data; operator review required]",
                }
            event_name = (
                "reappeared_observed"
                if was_missing
                else "observed"
                if previous is None
                else "edited_observed"
            )
            event = self.append_event(
                {
                    "event": event_name,
                    "channel_kind": channel_kind,
                    "message_id": message_id,
                    "sha256": digest,
                    "previous_sha256": previous,
                    "content_redacted": bool(privacy_codes),
                    "validation": validation.to_dict(),
                    "message": archived_message,
                }
            )
            appended.append(event)
            latest[message_id] = digest
            latest_events[message_id] = event
        return appended

    def audit_current_messages(
        self, messages: Iterable[dict[str, Any]], *, channel_kind: str
    ) -> dict[str, Any]:
        """Observe edits and report archived messages absent from a full scan.

        Absence is recorded as ``missing_observed`` rather than ``deleted``:
        a permission change or an incomplete scan can look the same.
        """

        current = list(messages)
        appended = self.observe_messages(current, channel_kind=channel_kind)
        current_ids = {str(message.get("id") or "") for message in current}
        archived_ids = {
            str((event.get("message") or {}).get("id") or event.get("message_id") or "")
            for event in self.read_events()
            if event.get("channel_kind") == channel_kind
        }
        missing = sorted(archived_ids - current_ids - {""})
        latest_events = self.latest_event_by_message(channel_kind)
        newly_missing: list[str] = []
        for message_id in missing:
            if (latest_events.get(message_id) or {}).get("event") == "missing_observed":
                continue
            newly_missing.append(message_id)
            appended.append(
                self.append_event(
                    {
                        "event": "missing_observed",
                        "channel_kind": channel_kind,
                        "message_id": message_id,
                    }
                )
            )
        return {
            "appended_events": appended,
            "missing_message_ids": missing,
            "newly_missing_message_ids": newly_missing,
        }
