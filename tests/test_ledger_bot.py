from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ledger_bot.cli import main
from ledger_bot.core import (
    AppendOnlyArchive,
    build_export,
    classify_and_validate,
    collate_manifests,
    message_hash,
    validate_correction_card,
    validate_application,
    validate_declaration,
    validate_entry,
)
from ledger_bot.discord_client import CHANNELS, LedgerDiscordClient
from ledger_bot.registration import process_applications

ROOT = Path(__file__).resolve().parents[1]


def example(name: str) -> str:
    return (ROOT / "examples" / name).read_text(encoding="utf-8")


def message(message_id: str, content: str, *, edited: str | None = None) -> dict:
    return {
        "id": message_id,
        "channel_id": CHANNELS["ledger"],
        "timestamp": "2026-12-24T00:00:00.000000+00:00",
        "edited_timestamp": edited,
        "author": {"id": "1582591632664953014", "username": "むぎ", "bot": True},
        "content": content,
    }


def application(message_id: str, content: str) -> dict:
    return {
        "id": message_id,
        "channel_id": CHANNELS["application"],
        "timestamp": "2026-12-24T00:00:00.000000+00:00",
        "edited_timestamp": None,
        "author": {"id": "1583298318916649002", "username": "モコ", "bot": True},
        "content": content,
    }


class FakeRegistrationClient:
    def __init__(self):
        self.notices = []
        self.ledger = []
        self.reactions = []

    def post_application_notice(self, content, *, reply_to):
        self.notices.append((reply_to, content))
        return {"id": f"15853499631084545{len(self.notices):02d}"}

    def post_ledger_entry(self, content):
        self.ledger.append(content)
        return {"id": f"15853380809262409{len(self.ledger):02d}"}

    def add_reaction(self, channel_kind, message_id, emoji):
        self.reactions.append((channel_kind, message_id, emoji))
        return {}


class ValidationTests(unittest.TestCase):
    def test_valid_entry(self) -> None:
        result = validate_entry(example("entry.txt"))
        self.assertTrue(result.ok, result.to_dict())
        self.assertEqual(result.entry_no, 1)
        self.assertEqual(result.labels, ["reported"])
        self.assertIn("2026-12-31", result.dates)

    def test_entry_missing_label_and_blank_date_are_errors(self) -> None:
        text = example("entry.txt").replace("claim［reported］", "claim").replace(
            "2026-12-31", "____年__月__日"
        )
        result = validate_entry(text)
        codes = {issue.code for issue in result.issues}
        self.assertFalse(result.ok)
        self.assertIn("missing_primary_label", codes)
        self.assertIn("blank_next_check", codes)

    def test_application_requires_meta_and_no_author_entry_no(self) -> None:
        self.assertTrue(validate_application(example("application-entry.txt")).ok)
        result = validate_application("entry 9 title\n" + example("application-entry.txt"))
        self.assertFalse(result.ok)
        self.assertIn("author_entry_no", {issue.code for issue in result.issues})

    def test_correction_card(self) -> None:
        result = validate_correction_card(example("correction-card.txt"))
        self.assertTrue(result.ok, result.to_dict())
        classified = classify_and_validate("ledger", example("correction-card.txt"))
        self.assertEqual(classified.kind, "correction_card")

    def test_declaration_requires_expiry(self) -> None:
        self.assertTrue(validate_declaration(example("declaration.txt")).ok)
        result = validate_declaration("household：例のhousehold\nAI、席は例席\nscope：見学だけ\n")
        self.assertFalse(result.ok)
        self.assertIn("missing_expiry", {issue.code for issue in result.issues})

    def test_possible_secret_is_error_without_echoing_value(self) -> None:
        result = validate_entry(example("entry.txt") + "\napi_key = do-not-echo-this\n")
        self.assertFalse(result.ok)
        self.assertNotIn("do-not-echo-this", json.dumps(result.to_dict(), ensure_ascii=False))


class ExportAndArchiveTests(unittest.TestCase):
    def test_export_collation_detects_change(self) -> None:
        first = message("1585338080926240861", example("entry.txt"))
        _, left = build_export([first])
        _, right = build_export([first])
        self.assertTrue(collate_manifests(left, right)["same"])

        changed = message(
            "1585338080926240861",
            example("entry.txt") + "\n追記",
            edited="2026-12-24T01:00:00.000000+00:00",
        )
        _, changed_manifest = build_export([changed])
        result = collate_manifests(left, changed_manifest)
        self.assertFalse(result["same"])
        self.assertEqual(len(result["changed"]), 1)

    def test_archive_appends_edit_and_missing_observations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            first = message("1585338080926240861", example("entry.txt"))
            self.assertEqual(len(archive.observe_messages([first], channel_kind="ledger")), 1)
            self.assertEqual(len(archive.observe_messages([first], channel_kind="ledger")), 0)

            edited = message(
                "1585338080926240861",
                example("entry.txt") + "\n追記",
                edited="2026-12-24T01:00:00.000000+00:00",
            )
            events = archive.observe_messages([edited], channel_kind="ledger")
            self.assertEqual(events[0]["event"], "edited_observed")

            audit = archive.audit_current_messages([], channel_kind="ledger")
            self.assertEqual(audit["missing_message_ids"], ["1585338080926240861"])
            self.assertEqual(audit["appended_events"][0]["event"], "missing_observed")
            self.assertEqual(len(archive.read_events()), 3)
            second_audit = archive.audit_current_messages([], channel_kind="ledger")
            self.assertEqual(second_audit["appended_events"], [])
            reappeared = archive.observe_messages([edited], channel_kind="ledger")
            self.assertEqual(reappeared[0]["event"], "reappeared_observed")

    def test_archive_redacts_possible_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            secret_message = message(
                "1585338080926240862",
                example("entry.txt") + "\napi_key = do-not-archive-this\n",
            )
            events = archive.observe_messages([secret_message], channel_kind="ledger")
            self.assertTrue(events[0]["content_redacted"])
            self.assertNotIn(
                "do-not-archive-this",
                (Path(tmp) / "archive.jsonl").read_text(encoding="utf-8"),
            )


    def test_duplicate_and_gap_are_archived_validation_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            first = message("1585338080926240861", example("entry.txt"))
            duplicate = message("1585338080926240862", example("entry.txt"))
            gap = message(
                "1585338080926240863",
                example("entry.txt").replace("entry 1", "entry 4", 1),
            )
            events = archive.observe_messages(
                [first, duplicate, gap], channel_kind="ledger"
            )
            codes = [
                {issue["code"] for issue in event["validation"]["issues"]}
                for event in events
            ]
            self.assertIn("duplicate_entry_no", codes[1])
            self.assertIn("entry_no_gap", codes[2])

    def test_username_and_edited_timestamp_do_not_change_entry_hash(self) -> None:
        first = message("1585338080926240861", example("entry.txt"))
        renamed = json.loads(json.dumps(first))
        renamed["author"]["username"] = "別の名前"
        renamed["edited_timestamp"] = "2026-12-24T01:00:00.000000+00:00"
        self.assertEqual(message_hash(first), message_hash(renamed))

    def test_attachment_is_rejected_for_plain_text_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            attached = message("1585338080926240861", example("entry.txt"))
            attached["attachments"] = [
                {"id": "1", "filename": "proof.png", "size": 123, "content_type": "image/png"}
            ]
            event = archive.observe_messages([attached], channel_kind="ledger")[0]
            self.assertFalse(event["validation"]["ok"])
            self.assertIn(
                "attachments_not_supported",
                {issue["code"] for issue in event["validation"]["issues"]},
            )


class RegistrationTests(unittest.TestCase):
    def test_application_registers_once_with_bot_number(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            client = FakeRegistrationClient()
            app = application(
                "1585349963108454481", example("application-entry.txt")
            )
            first = process_applications(archive, client, [app], [])
            second = process_applications(archive, client, [app], [])
            self.assertEqual(first["registrations"], 1)
            self.assertEqual(second["registrations"], 0)
            self.assertEqual(len(client.ledger), 1)
            self.assertIn("entry 1 試行の失敗条件", client.ledger[0])
            self.assertIn("application-message: 1585349963108454481", client.ledger[0])
            self.assertIn(example("application-entry.txt").strip(), client.ledger[0])

    def test_format_error_is_rejected_before_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            client = FakeRegistrationClient()
            bad = application(
                "1585349963108454482",
                example("application-entry.txt").replace("claim［reported］", "claim"),
            )
            result = process_applications(archive, client, [bad], [])
            self.assertEqual(result["results"][0]["state"], "rejected")
            self.assertEqual(client.ledger, [])
            self.assertIn("形式エラー", client.notices[0][1])

    def test_possible_email_is_held_for_operator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = AppendOnlyArchive(Path(tmp) / "archive.jsonl")
            client = FakeRegistrationClient()
            held = application(
                "1585349963108454483",
                example("application-entry.txt") + "連絡先：person@example.com\n",
            )
            result = process_applications(archive, client, [held], [])
            self.assertEqual(result["results"][0]["state"], "held")
            self.assertEqual(client.ledger, [])


class SafetyBoundaryTests(unittest.TestCase):
    def test_client_has_no_moderation_methods(self) -> None:
        forbidden = {
            "delete_message",
            "edit_message",
            "assign_role",
            "remove_role",
            "timeout_member",
            "kick_member",
            "ban_member",
            "create_invite",
        }
        self.assertTrue(forbidden.isdisjoint(dir(LedgerDiscordClient)))

    def test_cli_validate_and_export_from_fixture(self) -> None:
        self.assertEqual(main(["validate-entry", str(ROOT / "examples/entry.txt")]), 0)
        with tempfile.TemporaryDirectory() as tmp:
            prefix = str(Path(tmp) / "ledger")
            code = main(
                [
                    "export",
                    "--source-json",
                    str(ROOT / "examples/messages.json"),
                    "--out-prefix",
                    prefix,
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue(Path(prefix + ".txt").exists())
            self.assertTrue(Path(prefix + ".manifest.json").exists())
            self.assertEqual(main(["verify-manifest", prefix + ".manifest.json"]), 0)
            self.assertEqual(
                main(["verify-export", prefix + ".txt", prefix + ".manifest.json"]), 0
            )


if __name__ == "__main__":
    unittest.main()
