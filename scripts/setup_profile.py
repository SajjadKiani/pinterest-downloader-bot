"""One-off: set the bot's profile photo, description and command menu.

Usage:  uv run python scripts/setup_profile.py
Reads BOT_TOKEN from the environment / .env.
"""

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telegram import Bot, BotCommand, InputProfilePhotoStatic

AVATAR = Path(__file__).resolve().parent.parent / "assets" / "avatar.jpg"


async def main() -> None:
    load_dotenv()
    async with Bot(os.environ["BOT_TOKEN"]) as bot:
        me = await bot.get_me()
        with AVATAR.open("rb") as f:
            await bot.set_my_profile_photo(InputProfilePhotoStatic(f))
        await bot.set_my_short_description("Send a Pinterest link, get the photo or video back.")
        await bot.set_my_description(
            "Download photos, videos, GIFs, carousels and idea pins from Pinterest.\n\n"
            "Just send me a pin link (pinterest.com/pin/… or pin.it/…)."
        )
        await bot.set_my_commands([BotCommand("start", "How to use the bot"), BotCommand("help", "Show help")])
        print(f"Profile updated for @{me.username}")


if __name__ == "__main__":
    asyncio.run(main())
