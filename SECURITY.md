# Security Policy

## Reporting a Vulnerability

If you discover a security issue in Magis Housing Bot (such as credential leakage, unsafe URL handling, or insecure file permissions), please report it privately rather than opening a public issue:

- Use [GitHub Private Vulnerability Reporting](https://github.com/koraykarcan/magis-housing-bot/security/advisories/new) on this repository.

Please include:
- A clear description of the issue and its potential impact.
- Steps to reproduce or a minimal proof of concept.
- The version reported by `magisbot --version`.

## Security Design Notes

- **Secrets stay local:** Your Telegram bot token and chat IDs are stored in your OS per-user configuration directory (`config.json` with `0600` permissions on POSIX) or supplied via `MAGISBOT_TELEGRAM_TOKEN` and `MAGISBOT_ADMIN_CHAT_ID` environment variables (never written back to disk).
- **Token redaction:** A logging filter redacts Telegram bot tokens from log output, exceptions, admin alerts, and the desktop GUI.
- **No auto-subscribe:** Sending `/start` to your bot from an unknown account only notifies the admin with that user's Chat ID (rate-limited); unknown users are never added automatically.
- **Strict URL and HTML safety:** All remote text is HTML-escaped before sending to Telegram, and only `http(s)` links hosted on `magisrealestate.com` are embedded in alerts.
- **TLS verification:** Certificate verification stays enabled on every outbound HTTP request, and every request has an explicit timeout.
