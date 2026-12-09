# Pinterest Downloader Bot

Telegram bot that sends back the photo, video, GIF, carousel or idea-pin media from a Pinterest link.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. `cp .env.example .env` and put the token in `BOT_TOKEN`.
3. Install [uv](https://docs.astral.sh/uv/) and `ffmpeg`, then run:

```bash
uv run python bot.py
```

Or with Docker (recommended for servers):

```bash
cp .env.example .env   # add your token
docker compose up -d --build
docker compose logs -f
```

To set the bot's profile photo, description and command menu (one time):

```bash
docker compose run --rm bot python scripts/setup_profile.py
```

## Usage

Send the bot any pin link: `https://pin.it/abc123`, `https://www.pinterest.com/pin/123…/`, any country domain.
Up to 5 links per message. In groups it replies only to messages that contain a Pinterest link; for it to see
those, turn off privacy mode in BotFather (`/setprivacy` → Disable) or make the bot an admin.

## How it works

- `pinterest.py` resolves short links, reads the pin from Pinterest's public pin JSON, and picks the best media.
  If that fails, it falls back to scraping the pin page.
- Videos are downloaded as MP4. If no MP4 is available, ffmpeg remuxes the HLS stream.
- Files over 50 MB (the Bot API upload limit) are sent as a direct link instead.
