# Magis Housing Bot: guide

Everything the [README](../README.md) leaves out.

- [Choose your city](#choose-your-city)
- [Create a Telegram bot & find your Chat ID](#create-a-telegram-bot--find-your-chat-id)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [Running 24/7](#running-247)
- [Troubleshooting](#troubleshooting)
- [Privacy & security](#privacy--security)

## Choose your city

There is **no hard-coded default city**. Discover which cities Magis Real Estate offers right now with:

```bash
magisbot locations
```

Real output from `magisrealestate.com/for-rent`:

```text
Locations currently offered on magisrealestate.com (5):
  - 's-Hertogenbosch
  - Amersfoort
  - Eindhoven
  - Rijswijk
  - Tilburg
```

Need machine-readable output? Pass `--json`:

```bash
magisbot locations --json
```

Test a single fetch for one or more cities — or everywhere — with **no Telegram config required**:

```bash
magisbot check --city Tilburg --city Eindhoven
```

Real output:

```text
Magis Real Estate (Tilburg, Eindhoven): 1 matching listing(s) (of 1 fetched)
- The City • Shared Living Hub | Tilburg, Reitseplein | € 590,95 - € 639,69 | 11.8 - 14.3 m²
  https://magisrealestate.com/for-rent/the-city/Shared%20Living%20Hub
```

Other useful `check` flags:

```bash
# Watch every city Magis currently offers
magisbot check --everywhere

# Apply price, size, and title keyword filters
magisbot check --everywhere --max-price 950 --min-size 15 --exclude shared

# Type a city not currently listed on Magis (prints a warning, still checks it)
magisbot check --city Breda
```

## Create a Telegram bot & find your Chat ID

1. Open Telegram and search for **`@BotFather`** (verified blue checkmark).
2. Send `/newbot`, choose a display name (e.g. `My Housing Alerts`), and a username ending in `bot` (e.g. `my_magis_alerts_bot`).
3. BotFather replies with your **HTTP API token** (looks like `123456789:replace-me`). Keep it private.
4. Open a chat with your new bot in Telegram and tap **Start** (or send `/start`).
5. Run `magisbot init` and type `detect` at the **Admin Chat ID** prompt — the wizard detects your Chat ID automatically from your `/start` message.
   - Prefer finding it manually? Message `@userinfobot` on Telegram or open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` after sending `/start` to your bot and read `message.chat.id`.
6. Want friends or roommates to receive alerts too? Have them send `/start` to your bot while it is running — you (the admin) will receive a one-time notice with their Chat ID, which you can add under `recipients` in `config.json` or the GUI. Unknown users are **never** subscribed automatically.

## Configuration

By default, `config.json` and `state.json` live in your OS per-user config folder (managed via `platformdirs`):

- **Linux:** `~/.config/magisbot/`
- **macOS:** `~/Library/Application Support/magisbot/`
- **Windows:** `%LOCALAPPDATA%\magisbot\`

Pass `--config /path/to/config.json` to any command to use a custom location. See [`config.example.json`](../config.example.json) and [`.env.example`](../.env.example).

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `telegram_token` | string | `""` | Bot token from `@BotFather`. Overridden by `MAGISBOT_TELEGRAM_TOKEN`. |
| `admin_chat_id` | string | `""` | Telegram Chat ID for startup summaries, errors, recovery, and `/start` requests. Overridden by `MAGISBOT_ADMIN_CHAT_ID`. |
| `recipients` | list | `[]` | Extra recipients as `[{"id": "987654321", "name": "Alex"}]`. Admin always receives alerts too (deduplicated). |
| `locations` | list | `[]` | One or more city names to watch (e.g. `["Tilburg", "Eindhoven"]`). Required unless `all_locations` is `true`. |
| `all_locations` | bool | `false` | Set `true` to watch every city offered on Magis Real Estate. |
| `check_interval` | int | `60` | Seconds between polls. Enforced minimum is `30` seconds, plus small random jitter. |
| `max_price` | float \| null | `null` | Optional maximum monthly rent in EUR. Listings whose price cannot be parsed are kept, never dropped silently. |
| `min_size` | float \| null | `null` | Optional minimum floor area in m². Listings whose size cannot be parsed are kept. |
| `excluded_keywords` | list | `[]` | Optional case-insensitive words to skip if they appear in the listing title. |

**Environment variables:** `MAGISBOT_TELEGRAM_TOKEN` and `MAGISBOT_ADMIN_CHAT_ID` override values from `config.json` at runtime and are **never written back to disk** when you save other settings.

## How it works

```mermaid
flowchart LR
    A["Poll Timer (min 30s + jitter)"] --> B["GET magisrealestate.com/for-rent"]
    B --> C{"Valid HTML & Cards Parsed?"}
    C -- "No (block / markup change / error)" --> E["Alert Admin Once on Failure"]
    C -- "Yes" --> D["Verify Empty or Parse All Pages"]
    D --> F{"First Run for This City Scope?"}
    F -- "Yes" --> G["Save Baseline State & Send 1 Summary"]
    F -- "No" --> H["Apply Price, Size & Keyword Filters"]
    H --> I{"New Unseen Listing?"}
    I -- "Yes" --> J["Send HTML-Escaped Telegram Alert"]
    J --> K{"Delivered to >= 1 Recipient?"}
    K -- "Yes" --> L["Save Atomic state.json (0600)"]
    K -- "No (outage)" --> M["Keep Unseen & Retry Next Poll"]
```

## Running 24/7

### Linux (`systemd` user service)

Create `~/.config/systemd/user/magisbot.service`:

```ini
[Unit]
Description=Magis Housing Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/path/to/magis-housing-bot/.venv/bin/magisbot run
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

Enable and start it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now magisbot.service
journalctl --user -u magisbot.service -f
```

### Windows (Task Scheduler)

1. Open **Task Scheduler** → **Create Basic Task** → name it `Magis Housing Bot`.
2. Trigger: **When I log on** (or **At startup**).
3. Action: **Start a program** → browse to `magisbot-windows-x64.exe` and set **Add arguments** to `run` (for background headless monitoring) or leave blank to launch the desktop window.
4. Under **Settings**, enable *Restart if the task fails*.

### Docker

Build the included [`Dockerfile`](../Dockerfile) and mount a persistent directory containing your `config.json` (or pass secrets via environment variables):

```bash
docker build -t magis-housing-bot .
docker run -d --restart unless-stopped \
  --name magisbot \
  -v "$PWD/data:/data" \
  -e MAGISBOT_TELEGRAM_TOKEN="123456789:replace-me" \
  -e MAGISBOT_ADMIN_CHAT_ID="987654321" \
  magis-housing-bot
```

## Troubleshooting

- **`No locations configured` / `No locations specified`:** Pass `--city Tilburg` or `--everywhere` to `magisbot check`, or run `magisbot init` to save your cities.
- **City not listed today:** `magisbot` warns if a city isn't currently in Magis's filter panel, but still accepts and monitors it so you won't miss listings if Magis adds properties there later.
- **No alerts sent on the first run:** This is intentional — the first run records currently open listings as a baseline and sends a single start summary so you aren't flooded. Any listing that appears afterward (including while the bot was stopped and restarted) will be reported.
- **Telegram `401 Unauthorized`:** Double-check your bot token from `@BotFather`.
- **Telegram `400 Bad Request: chat not found`:** Make sure you opened a chat with your own bot and pressed **Start** (`/start`) first — bots cannot initiate a chat with a user who hasn't messaged them.
- **Fetch error / markup changed alert:** Magis Real Estate may be temporarily down or may have updated its HTML. Run `magisbot --verbose check --everywhere` to inspect what happened, and open an issue if the page layout changed.

## Privacy & security

- **Local-only storage:** No third-party backend or telemetry. Your bot talks only to `magisrealestate.com` and `api.telegram.org` (plus the public GitHub Releases API only when you click **Check Updates**).
- **Restrictive permissions:** `config.json` and `state.json` are written atomically with mode `0600` on macOS and Linux.
- **Token redaction:** A logging filter scrubs Telegram tokens from logs, exception tracebacks, admin error notices, and the desktop GUI.
- **Safe links & escaping:** Every value scraped from the web is HTML-escaped before being sent to Telegram, and only `http(s)` links hosted on `magisrealestate.com` are ever included.
- **Full TLS verification:** HTTPS certificate verification stays enabled on every request, with explicit timeouts.

See [`SECURITY.md`](../SECURITY.md) for responsible disclosure instructions.

---

The header photo in the README is AI-generated.
