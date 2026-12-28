import asyncio
import glob
import logging
import os
import re
import secrets
import tempfile
from urllib.parse import urlparse

import yt_dlp
from telegram import Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------- Configuration ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "45"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024

# Render sets PORT and RENDER_EXTERNAL_URL automatically.
PORT = int(os.getenv("PORT", "10000"))
BASE_URL = (
    os.getenv("WEBHOOK_URL", "").strip()
    or os.getenv("RENDER_EXTERNAL_URL", "").strip()
).rstrip("/")

# Keep these stable across restarts/redeploys. Render environment variables
# are the right place to store them. Defaults are generated for simple setup.
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "").strip().strip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

if not WEBHOOK_PATH:
    WEBHOOK_PATH = secrets.token_urlsafe(24)
if not WEBHOOK_SECRET:
    WEBHOOK_SECRET = secrets.token_urlsafe(32)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
logger = logging.getLogger("telegram-downloader")


def is_supported_instagram_url(url: str) -> bool:
    """Accept Instagram public post/reel URLs only; reject other hosts."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return (
            parsed.scheme == "https"
            and host in {"instagram.com", "www.instagram.com", "instagr.am", "www.instagr.am"}
            and parsed.path.startswith(("/p/", "/reel/", "/reels/", "/tv/"))
        )
    except ValueError:
        return False


def download_instagram(url: str, folder: str) -> str:
    """Download a publicly accessible Instagram video with yt-dlp."""
    options = {
        "outtmpl": os.path.join(folder, "%(id)s.%(ext)s"),
        # Prefer a single MP4 file to avoid requiring FFmpeg for merging.
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "max_filesize": MAX_FILE_BYTES,
        "socket_timeout": 25,
        "retries": 1,
        "fragment_retries": 1,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "overwrites": True,
    }

    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([url])

    candidates = [
        p for p in glob.glob(os.path.join(folder, "*"))
        if os.path.isfile(p) and not p.endswith((".part", ".ytdl"))
    ]
    if not candidates:
        raise RuntimeError(
            "فایلی دریافت نشد. ممکن است پست خصوصی باشد، در دسترس نباشد "
            "یا اینستاگرام درخواست سرور را محدود کرده باشد."
        )

    path = max(candidates, key=os.path.getsize)
    if os.path.getsize(path) > MAX_FILE_BYTES:
        os.remove(path)
        raise RuntimeError(f"حجم فایل بیشتر از {MAX_FILE_MB} مگابایت است.")
    return path


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "سلام! 👋\n"
        "لینک یک ویدیوی عمومی اینستاگرام (Reels یا پست) را بفرست.\n\n"
        f"حداکثر حجم فایل: {MAX_FILE_MB} مگابایت\n"
        "محتوای خصوصی یا محدودشده قابل دریافت نیست."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "روش استفاده:\n"
        "۱) لینک عمومی پست یا Reel اینستاگرام را بفرست.\n"
        "۲) منتظر بمان تا دریافت و ارسال تمام شود.\n\n"
        "این ربات برای لینک‌های خصوصی یا محتوایی که دسترسی به آن محدود شده "
        "راهکار دور زدن محدودیت ارائه نمی‌کند."
    )


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.text:
        return

    url = message.text.strip()
    if len(url) > 2048 or not is_supported_instagram_url(url):
        await message.reply_text(
            "❌ لینک معتبر نیست.\n"
            "لطفاً لینک HTTPS یک پست یا Reel عمومی اینستاگرام را بفرست."
        )
        return

    status = await message.reply_text("⏳ در حال بررسی و دریافت ویدیو...")
    try:
        with tempfile.TemporaryDirectory(prefix="tgdl_") as folder:
            path = await asyncio.to_thread(download_instagram, url, folder)

            await status.edit_text("📤 دریافت انجام شد؛ در حال ارسال به تلگرام...")
            caption = "✅ دریافت انجام شد."
            with open(path, "rb") as media:
                # Send as a document for broader format compatibility.
                await message.reply_document(
                    document=media,
                    filename=os.path.basename(path),
                    caption=caption,
                    read_timeout=120,
                    write_timeout=120,
                    connect_timeout=30,
                )

        await status.delete()

    except yt_dlp.utils.DownloadError as exc:
        logger.warning("yt-dlp download failed: %s", exc)
        await status.edit_text(
            "❌ دریافت ناموفق بود.\n"
            "ممکن است لینک خصوصی باشد، پست حذف شده باشد یا اینستاگرام "
            "دسترسی سرور را محدود کرده باشد."
        )
    except (BadRequest, TelegramError) as exc:
        logger.exception("Telegram send error")
        try:
            await status.edit_text(
                "❌ تلگرام نتوانست فایل را ارسال کند. "
                "ممکن است حجم یا قالب فایل پشتیبانی نشود."
            )
        except TelegramError:
            pass
    except Exception:
        logger.exception("Unexpected download error")
        try:
            await status.edit_text(
                "❌ خطای غیرمنتظره رخ داد. گزارش خطا در لاگ‌های Render ثبت شده است."
            )
        except TelegramError:
            pass


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled bot error", exc_info=context.error)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("متغیر BOT_TOKEN در تنظیمات Render تعریف نشده است.")
    if not BASE_URL.startswith("https://"):
        raise RuntimeError(
            "RENDER_EXTERNAL_URL یا WEBHOOK_URL باید یک آدرس HTTPS معتبر باشد."
        )
    if not (1 <= MAX_FILE_MB <= 49):
        raise RuntimeError("MAX_FILE_MB باید بین 1 و 49 باشد.")

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link)
    )
    application.add_error_handler(error_handler)

    webhook_url = f"{BASE_URL}/{WEBHOOK_PATH}"
    logger.info("Starting webhook server on 0.0.0.0:%s", PORT)
    logger.info("Webhook endpoint configured.")

    application.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=WEBHOOK_PATH,
        webhook_url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
