"""Telegram bot: send it a Pinterest link, get the photo / video / GIF back."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
    Update,
)
from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from pinterest import Media, Pin, PinterestClient, PinterestError, find_urls

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

MAX_LINKS_PER_MESSAGE = 5
PHOTO_LIMIT = 10 * 1024 * 1024  # Telegram rejects photos above this; send as document instead
# Limit parallel downloads across all users so the server isn't overwhelmed.
DOWNLOAD_SLOTS = asyncio.Semaphore(int(os.getenv("MAX_PARALLEL_DOWNLOADS", "4")))

HELP_TEXT = (
    "📌 <b>Pinterest Downloader</b>\n\n"
    "Send me a Pinterest pin link and I'll send back the media in full quality.\n\n"
    "Supported:\n"
    "• Photos and GIFs\n"
    "• Videos\n"
    "• Carousels and idea pins (multiple pages)\n"
    "• Short links like <code>pin.it/abc123</code>\n\n"
    "You can send up to 5 links in one message."
)


def _caption(pin: Pin) -> str:
    title = html.escape(pin.title[:200]) if pin.title else ""
    link = f'<a href="{pin.url}">Open on Pinterest</a>'
    return f"{title}\n\n{link}" if title else link


async def _send_single(msg: Message, media: Media, path: Path, caption: str | None) -> None:
    kw = {"caption": caption, "parse_mode": ParseMode.HTML}
    with path.open("rb") as f:
        if media.kind == "video":
            await msg.reply_video(
                f, width=media.width, height=media.height, duration=media.duration,
                supports_streaming=True, **kw,
            )
        elif media.kind == "animation":
            await msg.reply_animation(f, **kw)
        elif path.stat().st_size > PHOTO_LIMIT:
            await msg.reply_document(f, **kw)
        else:
            try:
                await msg.reply_photo(f, **kw)
            except TelegramError:
                # e.g. extreme aspect ratio or dimensions -> fall back to a file
                f.seek(0)
                await msg.reply_document(f, **kw)


async def _send_pin(msg: Message, pin: Pin, workdir: Path) -> None:
    action = ChatAction.UPLOAD_VIDEO if any(m.kind == "video" for m in pin.media) else ChatAction.UPLOAD_PHOTO
    await msg.chat.send_action(action)

    caption = _caption(pin)
    files: list[tuple[Media, Path]] = []
    too_large: list[Media] = []
    async with DOWNLOAD_SLOTS:
        for i, media in enumerate(pin.media):
            try:
                files.append((media, await PINTEREST.download(media, workdir / f"{pin.id}_{i}")))
            except PinterestError as e:
                if str(e) == "too_large":
                    too_large.append(media)
                else:
                    raise

    if not files and too_large:
        links = "\n".join(f'<a href="{html.escape(m.urls[0])}">Download link</a>' for m in too_large)
        await msg.reply_text(
            f"⚠️ This file is over Telegram's 50 MB bot limit. Grab it directly:\n{links}",
            parse_mode=ParseMode.HTML,
        )
        return

    if len(files) == 1:
        await _send_single(msg, *files[0], caption)
    else:
        # Albums accept photos + videos only (max 10 each). GIFs and oversized photos go separately.
        album = [(m, p) for m, p in files
                 if m.kind == "video" or (m.kind == "photo" and p.stat().st_size <= PHOTO_LIMIT)]
        singles = [(m, p) for m, p in files if (m, p) not in album]
        for start in range(0, len(album), 10):
            chunk = album[start:start + 10]
            cap0 = caption if start == 0 else None
            if len(chunk) == 1:
                await _send_single(msg, chunk[0][0], chunk[0][1], cap0)
                continue
            # Pass open file handles (not bytes) so large videos are streamed, not held in RAM.
            with ExitStack() as stack:
                group = []
                for j, (m, p) in enumerate(chunk):
                    f = stack.enter_context(p.open("rb"))
                    cap = cap0 if j == 0 else None
                    if m.kind == "video":
                        group.append(InputMediaVideo(f, caption=cap, parse_mode=ParseMode.HTML,
                                                     width=m.width, height=m.height, duration=m.duration,
                                                     supports_streaming=True))
                    else:
                        group.append(InputMediaPhoto(f, caption=cap, parse_mode=ParseMode.HTML))
                await msg.reply_media_group(group)
        for m, p in singles:
            await _send_single(msg, m, p, None if album else caption)

    if too_large:
        await msg.reply_text(f"⚠️ {len(too_large)} item(s) were over 50 MB and were skipped.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    urls = find_urls(msg.text or msg.caption or "")
    if not urls:
        # Stay quiet in groups; nudge in private chats.
        if msg.chat.type == ChatType.PRIVATE:
            await msg.reply_text("Send me a Pinterest pin link (e.g. https://pin.it/abc123 or pinterest.com/pin/…).")
        return

    with tempfile.TemporaryDirectory(prefix="pin_") as tmp:
        for url in urls[:MAX_LINKS_PER_MESSAGE]:
            try:
                pin = await PINTEREST.get_pin(url)
                await _send_pin(msg, pin, Path(tmp))
            except PinterestError as e:
                await msg.reply_text(f"❌ {e}", link_preview_options=LinkPreviewOptions(is_disabled=True))
            except TelegramError as e:
                log.exception("Telegram error for %s", url)
                await msg.reply_text(f"❌ Telegram refused the upload: {e.message}")
            except Exception:
                log.exception("Unexpected error for %s", url)
                await msg.reply_text("❌ Something went wrong with that link. Please try again later.")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def _post_shutdown(app: Application) -> None:
    await PINTEREST.close()


PINTEREST: PinterestClient


async def _post_init(app: Application) -> None:
    global PINTEREST
    PINTEREST = PinterestClient()
    me = await app.bot.get_me()
    log.info("Running as @%s", me.username)


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and add your token from @BotFather.")

    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .read_timeout(60).write_timeout(120).media_write_timeout(300)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_message))
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
