<img src="docs/images/banner.png" alt="Magis Housing Bot: sends you a Telegram message when a new home is listed" width="100%">

# Magis Housing Bot

Get a Telegram message when a new home appears on [Magis Real Estate](https://magisrealestate.com/for-rent).

[![Downloads](https://img.shields.io/github/downloads/koraykarcan/magis-housing-bot/total?label=downloads&color=2f6f4f)](https://github.com/koraykarcan/magis-housing-bot/releases)
[![Release](https://img.shields.io/github/v/release/koraykarcan/magis-housing-bot?label=version&color=555)](https://github.com/koraykarcan/magis-housing-bot/releases)
[![CI](https://github.com/koraykarcan/magis-housing-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/koraykarcan/magis-housing-bot/actions/workflows/ci.yml)

- Watches one city, several, or every city Magis offers
- Optional limits on rent and size, and words to skip
- Desktop app or command line, for you and your roommates

## Windows

1. Download `magisbot-windows-x64.exe` from [Releases](https://github.com/koraykarcan/magis-housing-bot/releases/latest) and open it.
2. Enter your Telegram details ([how to get them](docs/GUIDE.md#create-a-telegram-bot--find-your-chat-id)).
3. Pick your cities and press **Start**.

<img src="docs/images/gui-screenshot.png" alt="The desktop app, with placeholder data" width="100%">

## macOS and Linux

You need Python 3.11 or newer.

```bash
git clone https://github.com/koraykarcan/magis-housing-bot.git
cd magis-housing-bot
python3 -m venv .venv && source .venv/bin/activate
pip install ".[gui]"
magisbot init    # asks for your settings
magisbot run     # or: magisbot gui
```

## Good to know

- The first run only records what is already listed. You get a message for everything new after that.
- Your settings stay on your computer. The bot never applies or books for you.
- Windows may show a SmartScreen warning because the app is not signed. Checksums are on the release page.
- Settings, running it 24/7 and troubleshooting are in the [guide](docs/GUIDE.md).

Unofficial project, not affiliated with Magis Real Estate. [MIT license](LICENSE).
