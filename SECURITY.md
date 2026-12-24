# Security notes

- The bot token is never stored in this repository. It is supplied through
  Muse secure storage as an `Authorization` header surrogate for
  `discord.com`.
- The client hard-codes the 台帳テント guild and channel allowlist.
- The client has no edit, delete, role, invite, timeout, kick, or ban method.
- Registration rejects only published mechanical format errors. Possible
  email addresses and phone numbers are held for operator review. Possible
  secrets are rejected and are not quoted back.
- Application and ledger exports are faithful copies. Review them for private
  data before distribution.
- If a token is exposed, reset it in the Discord Developer Portal and save the
  replacement through secure storage. Do not paste it into chat, code, logs,
  or issues.
