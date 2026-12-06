import os
import json
import asyncio
import logging
import sqlite3
import html
import tempfile
import shutil
import subprocess
import urllib.request
import urllib.parse
import re
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InputMediaPhoto,
    FSInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardRemove,
)
from aiogram.exceptions import (
    TelegramRetryAfter,
    TelegramForbiddenError,
    TelegramBadRequest,
)

# Для Instagram:
# python -m pip install -U yt-dlp
try:
    import yt_dlp
except ImportError:
    yt_dlp = None

# FFmpeg поставляется внутри Python-пакета imageio-ffmpeg,
# поэтому не требуется системная установка через терминал BotHost.
try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None


# ============================================================
# 1. НАСТРОЙКИ
# ============================================================

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "1045035429"))

# Старые каналы переносятся в БД при первом запуске.
LEGACY_CHANNELS = [
    ("ПОДПИСАТЬСЯ", "https://t.me/+ErUQoelD-vZlNjEy", "-1004331132151"),
    ("ПОДПИСАТЬСЯ", "https://t.me/+nOUeNWc3TpU4ZmJi", "-1002447977734"),
]

# Необязательно: путь к cookies.txt для Instagram,
# если платформа требует подтверждение входа.
COOKIES_FILE = os.getenv("COOKIES_FILE", "")

MAX_UPLOAD_SIZE = 49 * 1024 * 1024  # запас до лимита отправки Telegram

if not TOKEN:
    raise RuntimeError(
        "Не задан BOT_TOKEN. В терминале сначала выполни: "
        "export BOT_TOKEN='ТОКЕН_ТВОЕГО_БОТА'"
    )

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "downloader_users.db")

is_sending = False


# ============================================================
# 2. КЛАВИАТУРЫ
# ============================================================

def subscription_keyboard(user_id: int = 0):
    rows = []
    resources = get_subscription_resources(enabled_only=True)
    for index, channel in enumerate(resources, start=1):
        url = (channel["url"] or "").strip()
        if url:
            rows.append([
                InlineKeyboardButton(
                    text=LANGUAGES[get_language(user_id)]["subscribe_button"].format(n=index),
                    url=url,
                )
            ])

    rows.append([
        InlineKeyboardButton(
            text=LANGUAGES[get_language(user_id)]["check_button"],
            callback_data="check_subscription",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ============================================================
# 3. БАЗА ДАННЫХ
# ============================================================


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, created_at TEXT, last_seen_at TEXT
        )""")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        if "created_at" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN created_at TEXT")
        if "last_seen_at" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_seen_at TEXT")
        if "language" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN language TEXT")
        conn.execute("""UPDATE users SET
            created_at=COALESCE(created_at,datetime('now','localtime')),
            last_seen_at=COALESCE(last_seen_at,datetime('now','localtime'))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            platform TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'started',
            created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
            finished_at TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at)")
        conn.execute("""CREATE TABLE IF NOT EXISTS subscription_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            resource_type TEXT NOT NULL CHECK(resource_type IN ('channel','bot')),
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            chat_id TEXT DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY)")
        migrated = conn.execute(
            "SELECT 1 FROM app_migrations WHERE name='legacy_channels_v1'"
        ).fetchone()
        if not migrated:
            for title, url, chat_id in LEGACY_CHANNELS:
                exists = conn.execute(
                    "SELECT 1 FROM subscription_resources WHERE resource_type='channel' AND chat_id=?",
                    (str(chat_id),)
                ).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO subscription_resources(resource_type,title,url,chat_id) VALUES('channel',?,?,?)",
                        (title, url, str(chat_id))
                    )
            conn.execute("INSERT INTO app_migrations(name) VALUES('legacy_channels_v1')")


def add_user(user_id: int):
    # Таблицы создаются один раз при старте в main(); не запускаем
    # миграции и PRAGMA при каждом сообщении пользователя.
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""INSERT INTO users(user_id,created_at,last_seen_at)
            VALUES (?,datetime('now','localtime'),datetime('now','localtime'))
            ON CONFLICT(user_id) DO UPDATE SET last_seen_at=datetime('now','localtime')""",
            (user_id,))



def ensure_subscription_resources_table():
    """Создаёт таблицу подписок, если база была создана старой версией бота."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS subscription_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            resource_type TEXT NOT NULL CHECK(resource_type IN ('channel','bot')),
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            chat_id TEXT DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        # Переносим стандартные каналы только если их ещё нет.
        conn.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY)")
        migrated = conn.execute(
            "SELECT 1 FROM app_migrations WHERE name='legacy_channels_v1'"
        ).fetchone()
        if not migrated:
            for title, url, chat_id in LEGACY_CHANNELS:
                exists = conn.execute(
                    "SELECT 1 FROM subscription_resources WHERE resource_type='channel' AND chat_id=?",
                    (str(chat_id),)
                ).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO subscription_resources(resource_type,title,url,chat_id) VALUES('channel',?,?,?)",
                        (title, url, str(chat_id))
                    )
            conn.execute("INSERT INTO app_migrations(name) VALUES('legacy_channels_v1')")


def get_subscription_resources(enabled_only: bool = False):
    # Защита для старых БД: админка не должна падать, если таблицы ещё нет.
    ensure_subscription_resources_table()
    query = "SELECT * FROM subscription_resources"
    if enabled_only:
        query += " WHERE enabled=1"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(query + " ORDER BY id").fetchall()


def add_subscription_resource(resource_type, title, url, chat_id=""):
    ensure_subscription_resources_table()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO subscription_resources(resource_type,title,url,chat_id) VALUES(?,?,?,?)",
            (resource_type, title, url, chat_id)
        )
        return int(cur.lastrowid)


def delete_subscription_resource(resource_id):
    ensure_subscription_resources_table()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("DELETE FROM subscription_resources WHERE id=?", (resource_id,))
        return cur.rowcount > 0


def toggle_subscription_resource(resource_id):
    ensure_subscription_resources_table()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT enabled FROM subscription_resources WHERE id=?", (resource_id,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE subscription_resources SET enabled=? WHERE id=?",
                     (0 if row[0] else 1, resource_id))
        return True


LANGUAGES = {
    "ru": {
        "language_prompt": "🌍 Выбери язык интерфейса:",
        "language_saved": "✅ Язык интерфейса установлен: Русский.",
        "language_command": "🌍 Выбери язык интерфейса:",
        "welcome": "👋 <b>Добро пожаловать!</b>\n\n📥 Отправь ссылку на видео из TikTok или Instagram.\n\nЯ сам определю платформу и начну скачивание.\nЧтобы изменить язык, используй /language.",
        "sub_required": "🔒 <b>Чтобы пользоваться ботом, подпишись на наш канал:</b>\n\nПосле подписки нажми кнопку проверки.",
        "subscribe_button": "➕ Подписаться на канал {n}",
        "check_button": "✅ Проверить подписку",
        "sub_ok": "Подписка подтверждена!",
        "sub_ok_message": "✅ Подписка подтверждена! Теперь можешь отправлять ссылки.",
        "sub_missing": "Ты ещё не подписался на канал. Подпишись и проверь снова.",
        "send_link": "Отправь ссылку на видео из TikTok или Instagram.",
        "unknown_link": "⚠️ Не смог определить платформу.\n\nОтправь ссылку на видео из TikTok или Instagram.",
        "tiktok_fetch": "⚡ Получаю данные TikTok...",
        "tiktok_failed": "❌ Не удалось получить медиа.\n\nВозможно, ролик удалён, закрыт или сервис временно недоступен.",
        "downloading": "📥 Скачиваю видео. Это может занять некоторое время...",
        "sending": "📤 Отправляю видео в Telegram...",
        "download_failed": "❌ Не удалось скачать видео.",
        "public_only": "Видео должно быть общедоступным и доступным для просмотра. Закрытые, удалённые и защищённые публикации скачать не получится.",
        "instagram_cookie_hint": "Если это Instagram, для некоторых публикаций могут понадобиться cookies авторизованного аккаунта.",
        "tiktok_download": "📥 Скачиваю видео...",
        "tiktok_sending": "📤 Отправляю видео в Telegram...",
        "video_downloaded": "✅ Видео скачано!",
        "large_file": "Видео больше лимита отправки Telegram (примерно 49 МБ).",
        "platform_tiktok": "TikTok",
        "platform_instagram": "Instagram",
    },
    "en": {
        "language_prompt": "🌍 Choose your interface language:",
        "language_saved": "✅ Interface language set to English.",
        "language_command": "🌍 Choose your interface language:",
        "welcome": "👋 <b>Welcome!</b>\n\n📥 Send a video link from TikTok or Instagram.\n\nI'll detect the platform automatically and start downloading.\nTo change the language, use /language.",
        "sub_required": "🔒 <b>To use the bot, please subscribe to our channel:</b>\n\nAfter subscribing, tap the verification button.",
        "subscribe_button": "➕ Subscribe to channel {n}",
        "check_button": "✅ Check subscription",
        "sub_ok": "Subscription confirmed!",
        "sub_ok_message": "✅ Subscription confirmed! You can now send video links.",
        "sub_missing": "You haven't subscribed to the channel yet. Subscribe and try again.",
        "send_link": "Send a video link from TikTok or Instagram.",
        "unknown_link": "⚠️ I couldn't recognize this platform.\n\nSend a video link from TikTok or Instagram.",
        "tiktok_fetch": "⚡ Getting TikTok media...",
        "tiktok_failed": "❌ Couldn't retrieve the media.\n\nThe post may be deleted, private, or the service may be temporarily unavailable.",
        "downloading": "📥 Downloading the video. This may take a little while...",
        "sending": "📤 Uploading the video to Telegram...",
        "download_failed": "❌ Couldn't download the video.",
        "public_only": "The video must be public and viewable. Private, deleted, or protected posts cannot be downloaded.",
        "instagram_cookie_hint": "For some Instagram posts, cookies from an authenticated account may be required.",
        "tiktok_download": "📥 Downloading video...",
        "tiktok_sending": "📤 Uploading video to Telegram...",
        "video_downloaded": "✅ Video downloaded!",
        "large_file": "The video exceeds Telegram's upload limit (about 49 MB).",
        "platform_tiktok": "TikTok",
        "platform_instagram": "Instagram",
    },
}


def get_language(user_id: int) -> str:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute("SELECT language FROM users WHERE user_id=?", (user_id,)).fetchone()
        if row and row[0] in LANGUAGES:
            return row[0]
    except sqlite3.Error:
        logging.exception("Could not read user language")
    return "ru"


def has_language(user_id: int) -> bool:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute("SELECT language FROM users WHERE user_id=?", (user_id,)).fetchone()
        return bool(row and row[0] in LANGUAGES)
    except sqlite3.Error:
        return False


def set_language(user_id: int, language: str):
    if language not in LANGUAGES:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""INSERT INTO users(user_id,created_at,last_seen_at,language)
            VALUES (?,datetime('now','localtime'),datetime('now','localtime'),?)
            ON CONFLICT(user_id) DO UPDATE SET language=excluded.language,
            last_seen_at=datetime('now','localtime')""", (user_id, language))


def tr(user_id: int, key: str, **kwargs) -> str:
    value = LANGUAGES[get_language(user_id)].get(key, LANGUAGES["ru"].get(key, key))
    return value.format(**kwargs) if kwargs else value


def language_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🇷🇺 Русский", callback_data="setlang:ru"),
        InlineKeyboardButton(text="🇬🇧 English", callback_data="setlang:en"),
    ]])


def platform_name(platform: str, user_id: int) -> str:
    return tr(user_id, f"platform_{platform}")


def record_download_start(user_id: int, platform: str) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO downloads(user_id,platform,status) VALUES (?,?,'started')",
            (user_id, platform))
        return cur.lastrowid


def finish_download(download_id: int, success: bool):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE downloads SET status=?, finished_at=datetime('now','localtime') WHERE id=?",
                     ("success" if success else "failed", download_id))


def get_users_count():
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def get_all_users():
    with sqlite3.connect(DB_PATH) as conn:
        return [r[0] for r in conn.execute("SELECT user_id FROM users")]


def remove_users_bulk(user_ids):
    if user_ids:
        with sqlite3.connect(DB_PATH) as conn:
            conn.executemany("DELETE FROM users WHERE user_id=?", [(uid,) for uid in user_ids])


def get_stats_text():
    with sqlite3.connect(DB_PATH) as conn:
        q = lambda sql: conn.execute(sql).fetchone()[0]
        users = q("SELECT COUNT(*) FROM users")
        new_today = q("SELECT COUNT(*) FROM users WHERE date(created_at)=date('now','localtime')")
        new_week = q("SELECT COUNT(*) FROM users WHERE created_at>=datetime('now','localtime','-7 days')")
        active_today = q("SELECT COUNT(DISTINCT user_id) FROM downloads WHERE date(created_at)=date('now','localtime')")
        total = q("SELECT COUNT(*) FROM downloads WHERE status='success'")
        today = q("SELECT COUNT(*) FROM downloads WHERE status='success' AND date(created_at)=date('now','localtime')")
        yesterday = q("SELECT COUNT(*) FROM downloads WHERE status='success' AND date(created_at)=date('now','localtime','-1 day')")
        week = q("SELECT COUNT(*) FROM downloads WHERE status='success' AND created_at>=datetime('now','localtime','-7 days')")
        month = q("SELECT COUNT(*) FROM downloads WHERE status='success' AND created_at>=datetime('now','localtime','-30 days')")
        failed = q("SELECT COUNT(*) FROM downloads WHERE status='failed'")
        platform_rows = conn.execute("SELECT platform,COUNT(*) FROM downloads WHERE status='success' GROUP BY platform").fetchall()
        daily_rows = conn.execute("""SELECT date(created_at),COUNT(*) FROM downloads
            WHERE status='success' AND date(created_at)>=date('now','localtime','-6 days')
            GROUP BY date(created_at) ORDER BY date(created_at) DESC""").fetchall()
        top_rows = conn.execute("""SELECT user_id,COUNT(*) FROM downloads WHERE status='success'
            GROUP BY user_id ORDER BY COUNT(*) DESC LIMIT 5""").fetchall()
        days = [conn.execute("SELECT date('now','localtime',?)",(f"-{i} days",)).fetchone()[0] for i in range(7)]

    platforms = dict(platform_rows)
    daily = dict(daily_rows)
    day_lines = [f"   • {'Сегодня' if i==0 else 'Вчера' if i==1 else day}: {daily.get(day,0)}"
                 for i,day in enumerate(days)]
    top = [f"   {i}. <code>{uid}</code> — {count} скач."
           for i,(uid,count) in enumerate(top_rows,1)] or ["   Пока нет данных"]
    return (
        "📊 <b>РАСШИРЕННАЯ СТАТИСТИКА</b>\n\n"
        "👥 <b>Пользователи</b>\n"
        f"   • Всего: <b>{users}</b>\n   • Новых сегодня: <b>{new_today}</b>\n"
        f"   • Новых за 7 дней: <b>{new_week}</b>\n   • Скачивали сегодня: <b>{active_today}</b>\n\n"
        "📥 <b>Успешные скачивания</b>\n"
        f"   • Сегодня: <b>{today}</b>\n   • Вчера: <b>{yesterday}</b>\n"
        f"   • За 7 дней: <b>{week}</b>\n   • За 30 дней: <b>{month}</b>\n"
        f"   • Всего: <b>{total}</b>\n   • Ошибок: <b>{failed}</b>\n\n"
        "🌐 <b>По платформам (всего)</b>\n"
        f"   • TikTok: {platforms.get('tiktok',0)}\n"
        f"   • Instagram: {platforms.get('instagram',0)}\n"
        "📅 <b>По дням (7 дней)</b>\n" + "\n".join(day_lines) +
        "\n\n🏆 <b>Топ-5 пользователей</b>\n" + "\n".join(top)
    )


# ============================================================
# 4. ПРОВЕРКА ОБЯЗАТЕЛЬНОЙ ПОДПИСКИ
# ============================================================

def configured_channels():
    """Активные каналы; партнёрские боты показываются ссылками без автопроверки."""
    return [
        {"chat_id": str(r["chat_id"] or "").strip(), "url": str(r["url"] or "").strip(), "title": r["title"]}
        for r in get_subscription_resources(enabled_only=True)
        if r["resource_type"] == "channel" and str(r["chat_id"] or "").strip() and str(r["url"] or "").strip()
    ]


async def check_user_subscription(user_id: int):
    channels = configured_channels()

    # Если каналы ещё не добавлены, не блокируем бота.
    if not channels:
        return True, []

    not_subscribed = []

    for channel in channels:
        try:
            member = await bot.get_chat_member(
                chat_id=channel["chat_id"],
                user_id=user_id,
            )
            if member.status in ("left", "kicked"):
                not_subscribed.append(channel)
        except Exception:
            logging.exception(
                "Не удалось проверить подписку на канал %s",
                channel["chat_id"],
            )
            # При ошибке проверки не выдаём доступ автоматически.
            not_subscribed.append(channel)

    return len(not_subscribed) == 0, not_subscribed


async def require_subscription(message: types.Message):
    ok, missing = await check_user_subscription(message.from_user.id)
    if ok:
        return True

    await message.answer(
        tr(message.from_user.id, "sub_required"),
        reply_markup=subscription_keyboard(message.from_user.id),
        parse_mode="HTML",
    )
    return False


@dp.callback_query(F.data == "check_subscription")
async def check_subscription_callback(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    ok, missing = await check_user_subscription(user_id)
    if ok:
        await callback.answer(tr(user_id, "sub_ok"), show_alert=False)
        try:
            await callback.message.edit_text(tr(user_id, "sub_ok_message"))
        except TelegramBadRequest:
            pass
        await callback.message.answer(tr(user_id, "send_link"))
    else:
        await callback.answer(tr(user_id, "sub_missing"), show_alert=True)


@dp.callback_query(F.data.startswith("setlang:"))
async def set_language_callback(callback: types.CallbackQuery):
    language = callback.data.split(":", 1)[1]
    if language not in LANGUAGES:
        await callback.answer("Unknown language", show_alert=True)
        return

    set_language(callback.from_user.id, language)
    await callback.answer(LANGUAGES[language]["language_saved"])

    subscribed, _missing = await check_user_subscription(callback.from_user.id)
    if not subscribed:
        await callback.message.edit_text(
            tr(callback.from_user.id, "sub_required"),
            reply_markup=subscription_keyboard(callback.from_user.id),
            parse_mode="HTML",
        )
        return

    await callback.message.edit_text(
        tr(callback.from_user.id, "welcome"),
        parse_mode="HTML",
        reply_markup=None,
    )


# ============================================================
# 5. ПОЛУЧЕНИЕ TIKTOK МЕДИА (СУЩЕСТВУЮЩАЯ ФУНКЦИЯ)
# ============================================================

def get_tiktok_media_sync(url: str):
    api_url = "https://www.tikwm.com/api/"

    post_data = urllib.parse.urlencode({
        "url": url,
        "hd": 1,
    }).encode("utf-8")

    req = urllib.request.Request(
        api_url,
        data=post_data,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.tikwm.com/",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))

        if result.get("code") != 0:
            logging.error("TikWM error: %s", result)
            return None

        data = result.get("data") or {}

        if data.get("images"):
            return {"type": "images", "urls": data["images"]}

        play_url = data.get("play")
        if play_url:
            play_url = urllib.parse.urljoin(
                "https://www.tikwm.com/",
                play_url,
            )
            return {"type": "video", "url": play_url}

        logging.error("Медиа не найдено: %s", data)
        return None

    except Exception:
        logging.exception("Ошибка TikTok API")
        return None


def download_direct_file_sync(url: str, referer: str = ""):
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        if referer:
            headers["Referer"] = referer

        req = urllib.request.Request(url, headers=headers)

        with urllib.request.urlopen(req, timeout=90) as response:
            temp = tempfile.NamedTemporaryFile(
                suffix=".mp4",
                delete=False,
            )
            with temp:
                shutil.copyfileobj(response, temp)

        if os.path.getsize(temp.name) == 0:
            os.remove(temp.name)
            return None

        return temp.name

    except Exception:
        logging.exception("Ошибка скачивания файла по прямой ссылке")
        return None


# ============================================================
# 6. INSTAGRAM ЧЕРЕЗ yt-dlp
# ============================================================


def fix_non_square_pixel_aspect(file_path: str, ffmpeg_exe: str) -> str:
    """
    Исправляет только видео с нестандартным SAR (не квадратные пиксели).
    Геометрия кадра сохраняется: ширина компенсируется SAR, затем SAR=1:1.
    Обычные видео с SAR 1:1 не перекодируются.
    """
    try:
        probe = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", file_path],
            capture_output=True, text=True, timeout=30
        )
        details = (probe.stderr or "") + (probe.stdout or "")
        match = re.search(r"SAR\s+(\d+):(\d+)", details)
        if not match:
            logging.info("SAR не указан; оставляю исходное соотношение сторон.")
            return file_path

        sar_num, sar_den = map(int, match.groups())
        if sar_num == 0 or sar_den == 0 or sar_num == sar_den:
            logging.info("Видео уже с квадратными пикселями (SAR 1:1).")
            return file_path

        fixed_path = os.path.join(
            os.path.dirname(file_path),
            os.path.splitext(os.path.basename(file_path))[0] + "_aspect_fixed.mp4"
        )
        video_filter = "scale=trunc(iw*sar/2)*2:ih,setsar=1"
        command = [
            ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
            "-i", file_path,
            "-map", "0:v:0", "-map", "0:a?",
            "-vf", video_filter,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            fixed_path,
        ]
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=900)
        if os.path.isfile(fixed_path) and os.path.getsize(fixed_path) > 0:
            logging.info("Исправлены пропорции видео: исходный SAR %s:%s", sar_num, sar_den)
            return fixed_path

    except Exception:
        logging.exception("Не удалось автоматически нормализовать SAR; оставляю исходный файл")

    return file_path


def _ytdlp_download_attempt(url: str, attempt_dir: str, format_selector: str):
    """Одна попытка загрузки yt-dlp в отдельную папку."""
    output_template = os.path.join(attempt_dir, "%(title).80s-%(id)s.%(ext)s")
    ydl_opts = {
        "outtmpl": output_template,
        "format": format_selector,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
    }

    if imageio_ffmpeg is not None:
        try:
            ydl_opts["ffmpeg_location"] = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            logging.exception("Не удалось определить путь к FFmpeg из imageio-ffmpeg")

    if shutil.which("deno"):
        ydl_opts["js_runtimes"] = {"deno": {}}
    elif shutil.which("node"):
        ydl_opts["js_runtimes"] = {"node": {}}

    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        ydl_opts["cookiefile"] = COOKIES_FILE

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info and info.get("_type") == "playlist":
            entries = info.get("entries") or []
            info = next((entry for entry in entries if entry), None)

    files = []
    for name in os.listdir(attempt_dir):
        path = os.path.join(attempt_dir, name)
        if os.path.isfile(path) and not name.endswith((".part", ".ytdl")):
            files.append(path)
    if not files:
        raise RuntimeError("Файл после скачивания не найден.")
    return max(files, key=os.path.getsize), info


def download_with_ytdlp_sync(url: str):
    """Скачивает общедоступное видео Instagram через yt-dlp."""
    if yt_dlp is None:
        raise RuntimeError(
            "Не установлен yt-dlp. Установи пакет: pip install -U yt-dlp"
        )

    temp_dir = tempfile.mkdtemp(prefix="social_download_")
    try:
        attempt_dir = os.path.join(temp_dir, "download")
        os.makedirs(attempt_dir, exist_ok=True)
        # Сначала пробуем готовый MP4-файл Instagram (без объединения
        # отдельных видео- и аудиопотоков), затем используем запасные варианты.
        file_path, info = _ytdlp_download_attempt(
            url, attempt_dir,
            "best[ext=mp4]/best/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio"
        )

        if imageio_ffmpeg is not None:
            try:
                file_path = fix_non_square_pixel_aspect(
                    file_path, imageio_ffmpeg.get_ffmpeg_exe()
                )
            except Exception:
                logging.exception("Не удалось проверить пропорции видео Instagram")

        if not os.path.isfile(file_path) or os.path.getsize(file_path) == 0:
            raise RuntimeError("Скачанный файл пустой или не найден.")
        if os.path.getsize(file_path) > MAX_UPLOAD_SIZE:
            raise RuntimeError(
                "Видео больше лимита отправки Telegram (примерно 49 МБ)."
            )

        title = (info or {}).get("title") or "Instagram video"
        return file_path, temp_dir, title
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


# ============================================================
# 7. ОПРЕДЕЛЕНИЕ ПЛАТФОРМЫ И ССЫЛКИ
# ============================================================

def detect_platform(url: str) -> Optional[str]:
    """Распознаёт только TikTok и Instagram."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
        host = (parsed.hostname or "").lower()
    except Exception:
        return None

    if parsed.scheme not in ("http", "https"):
        return None
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if host == "instagram.com" or host.endswith(".instagram.com"):
        return "instagram"
    return None


PLATFORM_NAMES = {
    "tiktok": "TikTok",
    "instagram": "Instagram",
}


# ============================================================
# 8. /START И ВЫБОР ПЛАТФОРМЫ
# ============================================================

@dp.message(CommandStart())
async def start_cmd(message: types.Message):
    add_user(message.from_user.id)

    # Удаляем старую постоянную клавиатуру с кнопками выбора платформ.
    # После этого пользователь отправляет обычную ссылку, а платформа
    # определяется автоматически.
    await message.answer(
        "Теперь просто отправляй ссылку на видео — бот сам определит платформу.",
        reply_markup=ReplyKeyboardRemove(),
    )

    if not has_language(message.from_user.id):
        await message.answer(
            "🌍 Выбери язык интерфейса / Choose your interface language:",
            reply_markup=language_keyboard(),
        )
        return

    if not await require_subscription(message):
        return

    await message.answer(tr(message.from_user.id, "welcome"), parse_mode="HTML")


@dp.message(Command("language"))
async def language_cmd(message: types.Message):
    add_user(message.from_user.id)
    await message.answer(
        tr(message.from_user.id, "language_command"),
        reply_markup=language_keyboard(),
    )


# ============================================================
# 9. СТАТИСТИКА
# ============================================================

@dp.message(Command("stats"))
async def stats_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(get_stats_text(), parse_mode="HTML")


# Админ-панель
def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")],
        [InlineKeyboardButton(text="📢 Обязательная подписка", callback_data="admin:subs")],
        [InlineKeyboardButton(text="📨 Как сделать рассылку", callback_data="admin:broadcast")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="admin:close")],
    ])


@dp.message(Command("admin"))
async def admin_cmd(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        "🛠 <b>Панель администратора</b>\\n\\nВыбери нужный раздел:",
        reply_markup=admin_keyboard(),
        parse_mode="HTML",
    )


class AddSubscription(StatesGroup):
    title = State()
    url = State()
    chat_id = State()


def subscriptions_admin_markup():
    rows = []
    for r in get_subscription_resources():
        icon = "📢" if r["resource_type"] == "channel" else "🤖"
        status = "🟢" if r["enabled"] else "⚪"
        rows.append([
            InlineKeyboardButton(text=f"{status} {icon} {r['title'][:22]}", callback_data=f"sub_toggle:{r['id']}"),
            InlineKeyboardButton(text="🗑", callback_data=f"sub_delete:{r['id']}")
        ])
    rows.extend([
        [InlineKeyboardButton(text="➕ Добавить канал", callback_data="sub_add:channel")],
        [InlineKeyboardButton(text="➕ Добавить бота (ссылка)", callback_data="sub_add:bot")],
        [InlineKeyboardButton(text="⬅️ Админ-панель", callback_data="admin:home")]
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def render_subscriptions_admin(message):
    resources = get_subscription_resources()
    lines = ["📢 <b>Управление обязательной подпиской</b>", ""]
    if resources:
        for r in resources:
            kind = "Канал" if r["resource_type"] == "channel" else "Партнёрский бот"
            status = "включён" if r["enabled"] else "отключён"
            lines.append(f"#{r['id']} {kind}: {html.escape(r['title'])} — {status}")
    else:
        lines.append("Ресурсов пока нет.")
    lines += ["", "Каналы проверяются автоматически — бот должен быть администратором.",
              "Сторонние боты отображаются ссылками: Telegram не позволяет проверить запуск другого бота."]
    await message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=subscriptions_admin_markup())


@dp.callback_query(F.data == "admin:home")
async def admin_home_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True); return
    await callback.answer()
    await callback.message.edit_text("🛠 <b>Панель администратора</b>\n\nВыбери нужный раздел:",
                                     reply_markup=admin_keyboard(), parse_mode="HTML")


@dp.callback_query(F.data == "admin:subs")
async def admin_subs_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True); return
    await callback.answer()
    await render_subscriptions_admin(callback.message)


@dp.callback_query(F.data.in_({"sub_add:channel", "sub_add:bot"}))
async def sub_add_callback(callback: types.CallbackQuery, state: FSMContext):
    """Начинает добавление канала или партнёрского бота из админ-панели."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return

    kind = "channel" if callback.data == "sub_add:channel" else "bot"

    # Сразу закрываем индикатор ожидания Telegram, чтобы кнопка
    # не выглядела зависшей, даже если следующий шаг займёт время.
    await callback.answer("Открываю добавление...")

    try:
        await state.clear()
        await state.update_data(resource_type=kind)
        await state.set_state(AddSubscription.title)

        note = (
            "Бот должен быть администратором канала."
            if kind == "channel"
            else "Для бота будет добавлена ссылка; автоматическая проверка запуска невозможна."
        )
        if callback.message:
            await callback.message.answer(
                f"Отправь название.\n{note}\nДля отмены: /cancel"
            )
        else:
            logging.error("sub_add callback пришёл без callback.message; user_id=%s", callback.from_user.id)
    except Exception:
        logging.exception("Не удалось начать добавление ресурса подписки: %s", kind)
        if callback.message:
            await callback.message.answer(
                "❌ Не удалось открыть добавление. Посмотри журнал ошибок BotHost."
            )


@dp.message(AddSubscription.title)
async def sub_title(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Отправь название текстом."); return
    await state.update_data(title=title[:60]); await state.set_state(AddSubscription.url)
    await message.answer("Отправь ссылку Telegram https://t.me/... .")


@dp.message(AddSubscription.url)
async def sub_url(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    url = (message.text or "").strip()
    if not (url.startswith("https://t.me/") or url.startswith("http://t.me/")) or len(url) > 500:
        await message.answer("Нужна ссылка, начинающаяся с https://t.me/ ."); return
    data = await state.get_data(); await state.update_data(url=url)
    if data["resource_type"] == "bot":
        rid = add_subscription_resource("bot", data["title"], url)
        await state.clear()
        await message.answer(f"✅ Ссылка на бота добавлена (#{rid}).", reply_markup=admin_keyboard())
    else:
        await state.set_state(AddSubscription.chat_id)
        await message.answer("Отправь chat_id канала (обычно начинается с -100). Бот должен быть администратором.")


@dp.message(AddSubscription.chat_id)
async def sub_chat_id(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    chat_id = (message.text or "").strip()
    if not chat_id.startswith("-100") or not chat_id[1:].isdigit():
        await message.answer("Некорректный ID. Пример: -1001234567890"); return
    data = await state.get_data()
    try:
        chat = await bot.get_chat(chat_id)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
        if member.status not in ("administrator", "creator"):
            await message.answer("Сначала назначь бота администратором канала, затем отправь ID ещё раз."); return
    except Exception as e:
        logging.exception("Channel validation failed")
        await message.answer(f"Не удалось проверить канал ({type(e).__name__}). Проверь ID и права бота."); return
    rid = add_subscription_resource("channel", data["title"], data["url"], chat_id)
    await state.clear()
    await message.answer(f"✅ Канал «{html.escape(chat.title or data['title'])}» добавлен (#{rid}).", reply_markup=admin_keyboard())


@dp.callback_query(F.data.startswith("sub_toggle:"))
async def sub_toggle_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True); return
    try: rid = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный ID", show_alert=True); return
    if not toggle_subscription_resource(rid):
        await callback.answer("Не найдено", show_alert=True); return
    await callback.answer("Статус изменён")
    await render_subscriptions_admin(callback.message)


@dp.callback_query(F.data.startswith("sub_delete:"))
async def sub_delete_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True); return
    try: rid = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Некорректный ID", show_alert=True); return
    try:
        deleted = delete_subscription_resource(rid)
        await callback.answer("✅ Удалено" if deleted else "ℹ️ Запись уже удалена")
        await render_subscriptions_admin(callback.message)
    except Exception:
        logging.exception("Ошибка удаления обязательной подписки id=%s", rid)
        await callback.answer("❌ Не удалось удалить. Подробности в журнале BotHost.", show_alert=True)


@dp.callback_query(F.data.startswith("admin:"))
async def admin_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    if action == "stats":
        await callback.message.answer(get_stats_text(), parse_mode="HTML")
        await callback.answer()
    elif action == "broadcast":
        await callback.message.answer(
            "📨 <b>Команды рассылки</b>\\n\\n"
            "<code>/send_ru Текст</code> — русскоязычным пользователям\\n"
            "<code>/send_en Text</code> — англоязычным пользователям\\n"
            "<code>/send_all Текст</code> — всем пользователям\\n\\n"
            "Остановить рассылку: <code>/stop_send</code>",
            parse_mode="HTML",
        )
        await callback.answer()
    elif action == "close":
        await callback.message.delete()
        await callback.answer()
    else:
        await callback.answer()


# ============================================================
# 10. ОСТАНОВКА РАССЫЛКИ
# ============================================================

@dp.message(Command("cancel"))
async def cancel_fsm_cmd(message: types.Message, state: FSMContext):
    if message.from_user.id == ADMIN_ID:
        await state.clear()
        await message.answer("Действие отменено.", reply_markup=admin_keyboard())


@dp.message(Command("stop_send"))
async def stop_send_cmd(message: types.Message):
    global is_sending

    if message.from_user.id != ADMIN_ID:
        return

    is_sending = False
    await message.answer("🛑 Останавливаю рассылку...")


# ============================================================
# 11. РАССЫЛКА
# ============================================================

async def run_broadcast(message: types.Message, audience: str):
    global is_sending

    if message.from_user.id != ADMIN_ID:
        return

    if is_sending:
        await message.answer("⚠️ Рассылка уже запущена! Сначала дождись её завершения или используй /stop_send.")
        return

    # Поддерживаем команды вида /send_ru Текст и /send_en Текст.
    parts = (message.text or "").split(maxsplit=1)
    text_to_send = parts[1].strip() if len(parts) > 1 else ""
    if not text_to_send:
        await message.answer(
            "❗ Добавь текст после команды.\n\n"
            "Примеры:\n"
            "/send_ru Привет! Бот обновлён.\n"
            "/send_en Hello! The bot has been updated.\n"
            "/send_all Объявление для всех.\n"
            "/send Текст для всех (совместимость со старой командой)."
        )
        return

    with sqlite3.connect(DB_PATH) as conn:
        if audience == "ru":
            users = [r[0] for r in conn.execute(
                "SELECT user_id FROM users WHERE COALESCE(language, 'ru') = 'ru'"
            )]
            audience_label = "русскоязычных пользователей"
        elif audience == "en":
            users = [r[0] for r in conn.execute(
                "SELECT user_id FROM users WHERE language = 'en'"
            )]
            audience_label = "English-speaking users"
        else:
            users = [r[0] for r in conn.execute("SELECT user_id FROM users")]
            audience_label = "всех пользователей"

    total = len(users)
    if total == 0:
        await message.answer("⚠️ В выбранной аудитории пока нет пользователей.")
        return

    status_msg = await message.answer(
        f"🚀 Запускаю рассылку для {audience_label}: {total} пользователей..."
    )

    is_sending = True
    success = 0
    removed = 0
    failed = 0
    dead_batch = []
    processed = 0

    try:
        for i, uid in enumerate(users, start=1):
            if not is_sending:
                break

            try:
                await bot.send_message(chat_id=uid, text=text_to_send)
                success += 1

            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
                try:
                    await bot.send_message(chat_id=uid, text=text_to_send)
                    success += 1
                except (TelegramForbiddenError, TelegramBadRequest):
                    dead_batch.append(uid)
                    removed += 1
                except Exception:
                    failed += 1
                    logging.exception("Повторная ошибка рассылки пользователю %s", uid)

            except (TelegramForbiddenError, TelegramBadRequest):
                dead_batch.append(uid)
                removed += 1

            except Exception:
                failed += 1
                logging.exception("Ошибка рассылки пользователю %s", uid)

            processed = i
            await asyncio.sleep(0.05)

            if i % 100 == 0:
                remove_users_bulk(dead_batch)
                dead_batch.clear()
                try:
                    await status_msg.edit_text(
                        f"⏳ Рассылка: {i}/{total}\n"
                        f"📨 Доставлено: {success}\n"
                        f"⚠️ Ошибок: {failed}\n"
                        f"🗑 Удалено из базы: {removed}"
                    )
                except TelegramBadRequest:
                    pass

    finally:
        remove_users_bulk(dead_batch)
        is_sending = False

    stopped = processed < total
    await message.answer(
        ("🛑 <b>Рассылка остановлена.</b>\n\n" if stopped else "✅ <b>Рассылка завершена!</b>\n\n")
        + f"👥 Аудитория: {audience_label}\n"
        + f"📨 Доставлено: {success}\n"
        + f"⚠️ Ошибок: {failed}\n"
        + f"🗑 Удалено из базы: {removed}\n"
        + f"📊 Пользователей в базе: {get_users_count()}",
        parse_mode="HTML",
    )


@dp.message(Command("send"))
async def send_cmd(message: types.Message):
    # Старая команда остаётся: отправляет один и тот же текст всей базе.
    await run_broadcast(message, "all")


@dp.message(Command("send_all"))
async def send_all_cmd(message: types.Message):
    await run_broadcast(message, "all")


@dp.message(Command("send_ru"))
async def send_ru_cmd(message: types.Message):
    await run_broadcast(message, "ru")


@dp.message(Command("send_en"))
async def send_en_cmd(message: types.Message):
    await run_broadcast(message, "en")


# ============================================================
# 12. ОБРАБОТКА TIKTOK
# ============================================================

async def process_tiktok(message: types.Message, url: str):
    download_id = record_download_start(message.from_user.id, "tiktok")
    success = False
    status_msg = await message.answer(tr(message.from_user.id, "tiktok_fetch"))

    tt_data = await asyncio.to_thread(get_tiktok_media_sync, url)

    if not tt_data:
        await status_msg.edit_text(tr(message.from_user.id, "tiktok_failed"))
        finish_download(download_id, False)
        return

    temp_path = None

    try:
        if tt_data["type"] == "images":
            photos = tt_data["urls"]
            if not photos:
                raise ValueError("Список фотографий пуст")

            promo_caption = '<a href="https://t.me/SaveInstTTBot">СКАЧАНО В @SaveInstTTBot</a>'
            for idx in range(0, len(photos), 10):
                batch = photos[idx:idx + 10]
                media_group = [
                    InputMediaPhoto(
                        media=p,
                        caption=promo_caption if idx == 0 and photo_idx == 0 else None,
                        parse_mode="HTML" if idx == 0 and photo_idx == 0 else None,
                    )
                    for photo_idx, p in enumerate(batch)
                ]
                await message.answer_media_group(media=media_group)

        elif tt_data["type"] == "video":
            await status_msg.edit_text(tr(message.from_user.id, "tiktok_download"))

            temp_path = await asyncio.to_thread(
                download_direct_file_sync,
                tt_data["url"],
                "https://www.tiktok.com/",
            )

            if not temp_path:
                raise RuntimeError("Не удалось скачать видео.")

            if os.path.getsize(temp_path) > MAX_UPLOAD_SIZE:
                raise RuntimeError(tr(message.from_user.id, "large_file"))

            await status_msg.edit_text(tr(message.from_user.id, "tiktok_sending"))

            await message.answer_video(
                video=FSInputFile(temp_path, filename="tiktok_video.mp4"),
                supports_streaming=True,
                caption='<a href="https://t.me/SaveInstTTBot">СКАЧАНО В @SaveInstTTBot</a>',
                parse_mode="HTML",
            )

        success = True
        await status_msg.delete()

    except Exception as e:
        logging.exception("Ошибка обработки TikTok")
        try:
            await status_msg.edit_text(f"{tr(message.from_user.id, 'download_failed')}\n\n{e}")
        except Exception:
            pass

    finally:
        finish_download(download_id, success)
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)


# ============================================================
# 13. ОБРАБОТКА INSTAGRAM
# ============================================================

async def process_instagram(message: types.Message, url: str):
    download_id = record_download_start(message.from_user.id, "instagram")
    success = False
    status_msg = await message.answer(
        f"⚡ {platform_name('instagram', message.from_user.id)}: {tr(message.from_user.id, 'downloading')}"
    )
    temp_dir = None

    try:
        await status_msg.edit_text(tr(message.from_user.id, "downloading"))

        file_path, temp_dir, title = await asyncio.to_thread(
            download_with_ytdlp_sync,
            url,
        )

        await status_msg.edit_text(tr(message.from_user.id, "sending"))

        await message.answer_video(
            video=FSInputFile(file_path, filename="video.mp4"),
            supports_streaming=True,
            caption='<a href="https://t.me/SaveInstTTBot">СКАЧАНО В @SaveInstTTBot</a>',
            parse_mode="HTML",
        )

        success = True
        await status_msg.delete()

    except Exception as e:
        logging.exception("Ошибка скачивания Instagram")
        error_text = str(e).strip()
        if len(error_text) > 700:
            error_text = error_text[:700] + "..."

        try:
            safe_error = error_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            await status_msg.edit_text(
                tr(message.from_user.id, "download_failed") + "\n\n"
                f"<code>{safe_error}</code>\n\n"
                + tr(message.from_user.id, "instagram_cookie_hint"),
                parse_mode="HTML",
            )
        except Exception:
            pass

    finally:
        finish_download(download_id, success)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


# ============================================================
# 14. ОБЩИЙ ОБРАБОТЧИК ССЫЛОК
# ============================================================

@dp.message(F.text)
async def handle_link(message: types.Message):
    add_user(message.from_user.id)

    if not await require_subscription(message):
        return

    # Извлекаем ссылку даже если пользователь добавил к ней поясняющий текст.
    raw_text = (message.text or "").strip()
    match = re.search(r"https?://[^\s<>]+", raw_text, flags=re.IGNORECASE)

    if match:
        url = match.group(0).rstrip(".,!?;:)]}»")
    else:
        # Поддерживаем ссылки, отправленные без https://
        candidate = raw_text.split()[0] if raw_text else ""
        if candidate.lower().startswith(("www.", "tiktok.com", "instagram.com")):
            url = "https://" + candidate.rstrip(".,!?;:)]}»")
        else:
            url = candidate

    platform = detect_platform(url)

    if not platform:
        await message.answer(tr(message.from_user.id, "unknown_link"))
        return

    logging.info(
        "Пользователь %s отправил ссылку платформы %s: %s",
        message.from_user.id, platform, url
    )

    if platform == "tiktok":
        await process_tiktok(message, url)
    elif platform == "instagram":
        await process_instagram(message, url)


# ============================================================
# 15. ЗАПУСК БОТА
# ============================================================

async def main():
    init_db()

    if yt_dlp is None:
        logging.warning(
            "yt-dlp не установлен: скачивание Instagram работать не будет. "
            "Установи: python -m pip install -U yt-dlp"
        )
    if imageio_ffmpeg is None:
        logging.warning(
            "imageio-ffmpeg не установлен: коррекция пропорций Instagram "
            "будет недоступна. Установи: python -m pip install imageio-ffmpeg"
        )

    if not configured_channels():
        logging.info("Обязательная подписка выключена: REQUIRED_CHANNELS пуст.")

    await bot.delete_webhook(drop_pending_updates=True)

    logging.info("Social Downloader запущен!")

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Бот остановлен.")
