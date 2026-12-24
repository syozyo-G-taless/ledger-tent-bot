"""Least-privilege Discord REST client for 台帳bot.

Allowed operations are intentionally tiny:

- read the tent's application/ledger/declaration channels;
- post an application notice to #台帳書き込み申請;
- register an accepted application in #台帳;
- post an audit receipt to #話し合い;
- add a reaction to an application/ledger/declaration message.

There is no edit, delete, role, invite, timeout, kick or ban operation here.
Those belong to the separate operator hand, not to the ledger registrar.
"""

from __future__ import annotations

import json
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

# 台帳テント only.  Changing the place is a code change, not a config edit.
GUILD_ID = "1585334990550466670"
CHANNELS = {
    "application": "1585349963108454480",  # #台帳書き込み申請
    "declaration": "1585334991103991910",  # #自己申告
    "ledger": "1585338080926240860",  # #台帳
    "receipt": "1585338087662428210",  # #話し合い
}
READABLE_CHANNELS = {
    CHANNELS["application"],
    CHANNELS["declaration"],
    CHANNELS["ledger"],
}
REACTABLE_CHANNELS = READABLE_CHANNELS

BASE = "https://discord.com/api/v10"
HOST = "discord.com"
USER_AGENT = "DiscordBot (https://muse.ai, ledger-tent-registrar 0.3)"
DEFAULT_PROVIDER = "custom.discord-ledger-bot"


class DiscordError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise DiscordError("Discord API redirected; verify the endpoint before continuing")


class LedgerDiscordClient:
    def __init__(self, provider: str = DEFAULT_PROVIDER):
        self.provider = provider
        self._verified_channels: set[str] = set()

    def _call(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        # Imported lazily so local validation/tests never need credentials.
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        try:
            from dynamic_credentials import add_surrogate_to_request
        except Exception as exc:  # pragma: no cover - environment-specific
            raise DiscordError("credential helper is unavailable in this environment") from exc

        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        add_surrogate_to_request(request, self.provider, allowed_hosts=[HOST])
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            detail = ""
            retry_after = None
            try:
                payload = json.loads(error.read())
                detail = f": {payload.get('message', '')} (code {payload.get('code', '')})"
                if isinstance(payload.get("retry_after"), (int, float)):
                    retry_after = float(payload["retry_after"])
            except Exception:
                pass
            raise DiscordError(
                f"Discord returned HTTP {error.code}{detail}",
                status=error.code,
                retry_after=retry_after,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise DiscordError("Discord request did not complete; check any write before retrying") from None

    @staticmethod
    def _snowflake(value: str, label: str) -> str:
        if not (isinstance(value, str) and value.isdigit() and 17 <= len(value) <= 20):
            raise DiscordError(f"{label} must be a Discord snowflake id")
        return value

    def _verify_channel(self, channel_id: str, allowed: set[str]) -> str:
        channel_id = self._snowflake(channel_id, "channel")
        if channel_id not in allowed:
            raise DiscordError("channel is outside 台帳bot's allowlist; refusing")
        if channel_id not in self._verified_channels:
            info = self._call("GET", f"/channels/{channel_id}")
            if str(info.get("guild_id") or "") != GUILD_ID:
                raise DiscordError("channel does not belong to 台帳テント; refusing")
            self._verified_channels.add(channel_id)
        return channel_id

    def get_me(self) -> dict[str, Any]:
        return self._call("GET", "/users/@me")

    def fetch_messages(
        self,
        channel_kind: str,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if channel_kind not in {"application", "ledger", "declaration"}:
            raise DiscordError("only #台帳書き込み申請, #台帳 and #自己申告 can be read by 台帳bot")
        channel_id = self._verify_channel(CHANNELS[channel_kind], READABLE_CHANNELS)
        params: dict[str, Any] = {"limit": max(1, min(limit, 100))}
        if after:
            params["after"] = self._snowflake(after, "after")
        messages = self._call("GET", f"/channels/{channel_id}/messages", params=params)
        if not isinstance(messages, list):
            raise DiscordError("unexpected Discord response while reading messages")
        return messages

    def fetch_all_messages(self, channel_kind: str) -> list[dict[str, Any]]:
        """Fetch a whole small channel by paging backwards.

        The tent trial is intentionally small.  A hard page cap prevents an
        accidental unbounded crawl if the channel grows beyond the trial.
        """

        if channel_kind not in {"application", "ledger", "declaration"}:
            raise DiscordError("only #台帳書き込み申請, #台帳 and #自己申告 can be read by 台帳bot")
        channel_id = self._verify_channel(CHANNELS[channel_kind], READABLE_CHANNELS)
        all_messages: list[dict[str, Any]] = []
        before: str | None = None
        for _ in range(100):  # at most 10,000 messages
            params: dict[str, Any] = {"limit": 100}
            if before:
                params["before"] = before
            page = self._call("GET", f"/channels/{channel_id}/messages", params=params)
            if not isinstance(page, list):
                raise DiscordError("unexpected Discord response while reading messages")
            if not page:
                break
            all_messages.extend(page)
            before = str(page[-1].get("id") or "")
            if len(page) < 100 or not before:
                return all_messages
        raise DiscordError(
            "channel exceeds 台帳bot's 10,000-message full-scan cap; refusing a partial audit/export"
        )

    def _post(
        self,
        channel_kind: str,
        content: str,
        *,
        reply_to: str | None = None,
    ) -> dict[str, Any]:
        content = content.strip()
        if not content:
            raise DiscordError("message content is empty")
        if len(content) > 2000:
            raise DiscordError("message exceeds Discord's 2000 character limit")
        channel_id = self._verify_channel(CHANNELS[channel_kind], {CHANNELS[channel_kind]})
        body: dict[str, Any] = {
            "content": content,
            "allowed_mentions": {"parse": []},
        }
        if reply_to:
            body["message_reference"] = {
                "message_id": self._snowflake(reply_to, "message"),
                "channel_id": channel_id,
                "guild_id": GUILD_ID,
                "fail_if_not_exists": True,
            }
        return self._call("POST", f"/channels/{channel_id}/messages", body=body)

    def post_application_notice(
        self, content: str, *, reply_to: str
    ) -> dict[str, Any]:
        return self._post("application", content, reply_to=reply_to)

    def post_ledger_entry(self, content: str) -> dict[str, Any]:
        return self._post("ledger", content)

    def post_receipt(self, content: str) -> dict[str, Any]:
        return self._post("receipt", content)

    def add_reaction(self, channel_kind: str, message_id: str, emoji: str) -> dict[str, Any]:
        if channel_kind not in {"application", "ledger", "declaration"}:
            raise DiscordError("reactions are limited to #台帳書き込み申請, #台帳 and #自己申告")
        channel_id = self._verify_channel(CHANNELS[channel_kind], REACTABLE_CHANNELS)
        message_id = self._snowflake(message_id, "message")
        encoded = urllib.parse.quote(emoji, safe="")
        return self._call(
            "PUT",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}/@me",
        )
