import os
import json
import asyncio
import logging
import sqlite3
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
ADMIN_ID = 994444870

# ОБЯЗАТЕЛЬНАЯ ПОДПИСКА
# Пока список пустой — проверка подписки выключена.
# Когда появятся каналы, добавь их в таком формате:
#
# REQUIRED_CHANNELS = [
#     {"chat_id": "@channel_name_1", "url": "https://t.me/channel_name_1"},
#     {"chat_id": "@channel_name_2", "url": "https://t.me/channel_name_2"},
#     {"chat_id": "@channel_name_3", "url": "https://t.me/channel_name_3"},
# ]
#
# Бот должен быть администратором каждого канала.
REQUIRED_CHANNELS = [
    {
        "chat_id": -1002447977734,
        "url": "https://t.me/+DMdpDw2ybqdmNmMy",
    },
]

# Cookies для Instagram (старый параметр сохраняем без изменений).
COOKIES_FILE = os.getenv("COOKIES_FILE", "")

# Отдельные cookies YouTube. Экспортируй cookies.txt из своего браузера
# и укажи путь в переменной окружения YOUTUBE_COOKIES_FILE на BotHost.
YOUTUBE_COOKIES_FILE = os.getenv("YOUTUBE_COOKIES_FILE", "")
# Необязательно: User-Agent того же браузера, из которого экспортированы cookies.
YOUTUBE_USER_AGENT = os.getenv("YOUTUBE_USER_AGENT", "")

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
dp = Dispatcher()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "downloader_users.db")

is_sending = False


# ============================================================
# 2. КЛАВИАТУРЫ
# ============================================================

def subscription_keyboard(user_id: int = 0):
    rows = []
    for index, channel in enumerate(REQUIRED_CHANNELS, start=1):
        url = (channel.get("url") or "").strip()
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
        conn.execute("PRAGMA journal_mode=WAL")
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


def add_user(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""INSERT INTO users(user_id,created_at,last_seen_at)
            VALUES (?,datetime('now','localtime'),datetime('now','localtime'))
            ON CONFLICT(user_id) DO UPDATE SET last_seen_at=datetime('now','localtime')""",
            (user_id,))


LANGUAGES = {
    "ru": {
        "language_prompt": "🌍 Выбери язык интерфейса:",
        "language_saved": "✅ Язык интерфейса установлен: Русский.",
        "language_command": "🌍 Выбери язык интерфейса:",
        "welcome": "👋 <b>Добро пожаловать!</b>\n\n📥 Отправь ссылку на видео из TikTok, Instagram, YouTube или VK.\n\nЯ сам определю платформу и начну скачивание.\nЧтобы изменить язык, используй /language.",
        "sub_required": "🔒 <b>Чтобы пользоваться ботом, подпишись на наш канал:</b>\n\nПосле подписки нажми кнопку проверки.",
        "subscribe_button": "➕ Подписаться на канал {n}",
        "check_button": "✅ Проверить подписку",
        "sub_ok": "Подписка подтверждена!",
        "sub_ok_message": "✅ Подписка подтверждена! Теперь можешь отправлять ссылки.",
        "sub_missing": "Ты ещё не подписался на канал. Подпишись и проверь снова.",
        "send_link": "Отправь ссылку на видео из TikTok, Instagram, YouTube или VK.",
        "unknown_link": "⚠️ Не смог определить платформу.\n\nОтправь ссылку на видео из TikTok, Instagram, YouTube или VK.",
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
        "platform_youtube": "YouTube",
        "platform_vk": "ВКонтакте",
    },
    "en": {
        "language_prompt": "🌍 Choose your interface language:",
        "language_saved": "✅ Interface language set to English.",
        "language_command": "🌍 Choose your interface language:",
        "welcome": "👋 <b>Welcome!</b>\n\n📥 Send a video link from TikTok, Instagram, YouTube, or VK.\n\nI'll detect the platform automatically and start downloading.\nTo change the language, use /language.",
        "sub_required": "🔒 <b>To use the bot, please subscribe to our channel:</b>\n\nAfter subscribing, tap the verification button.",
        "subscribe_button": "➕ Subscribe to channel {n}",
        "check_button": "✅ Check subscription",
        "sub_ok": "Subscription confirmed!",
        "sub_ok_message": "✅ Subscription confirmed! You can now send video links.",
        "sub_missing": "You haven't subscribed to the channel yet. Subscribe and try again.",
        "send_link": "Send a video link from TikTok, Instagram, YouTube, or VK.",
        "unknown_link": "⚠️ I couldn't recognize this platform.\n\nSend a video link from TikTok, Instagram, YouTube, or VK.",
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
        "platform_youtube": "YouTube",
        "platform_vk": "VK",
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
        f"   • YouTube: {platforms.get('youtube',0)}\n"
        f"   • VK: {platforms.get('vk',0)}\n"
        "📅 <b>По дням (7 дней)</b>\n" + "\n".join(day_lines) +
        "\n\n🏆 <b>Топ-5 пользователей</b>\n" + "\n".join(top)
    )


# ============================================================
# 4. ПРОВЕРКА ОБЯЗАТЕЛЬНОЙ ПОДПИСКИ
# ============================================================

def configured_channels():
    """Возвращает только каналы, у которых заполнены chat_id и url."""
    result = []
    for channel in REQUIRED_CHANNELS:
        chat_id = str(channel.get("chat_id") or "").strip()
        url = str(channel.get("url") or "").strip()
        if chat_id and url:
            result.append({"chat_id": chat_id, "url": url})
    return result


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


def _ytdlp_download_attempt(url: str, attempt_dir: str, format_selector: str, platform: str = "other"):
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

    # YouTube может требовать подтверждённую браузерную сессию.
    # Для него используем отдельный файл cookies; для остальных платформ
    # сохраняем прежнее поведение через COOKIES_FILE.
    cookie_file = (YOUTUBE_COOKIES_FILE if platform == "youtube" and YOUTUBE_COOKIES_FILE
                   else COOKIES_FILE)
    if cookie_file and os.path.isfile(cookie_file):
        ydl_opts["cookiefile"] = cookie_file
        logging.info("yt-dlp: cookies включены для платформы %s", platform)
    elif platform == "youtube":
        logging.warning(
            "YouTube cookies не настроены. Если YouTube отвечает 'Sign in to confirm you’re not a bot', "
            "задай YOUTUBE_COOKIES_FILE в настройках BotHost."
        )

    if platform == "youtube" and YOUTUBE_USER_AGENT:
        ydl_opts["http_headers"] = {"User-Agent": YOUTUBE_USER_AGENT}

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


def _compress_video_for_telegram(file_path: str, ffmpeg_exe: str, duration: float) -> str:
    """Сжимает ролик до безопасного размера, сохраняя исходные пропорции."""
    target_bytes = 47 * 1024 * 1024  # запас для Telegram и контейнера MP4
    duration = max(float(duration or 0), 1.0)
    # Оставляем около 12% на звук, контейнер и возможную погрешность битрейта.
    total_bitrate = int(target_bytes * 8 / duration * 0.88)
    audio_bitrate = 96_000
    video_bitrate = max(120_000, total_bitrate - audio_bitrate)

    output_path = os.path.join(
        os.path.dirname(file_path),
        os.path.splitext(os.path.basename(file_path))[0] + "_telegram.mp4",
    )
    command = [
        ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error",
        "-i", file_path,
        "-map", "0:v:0", "-map", "0:a?",
        # Ограничиваем максимальный размер кадра, не меняя соотношение сторон.
        "-vf", "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", str(video_bitrate), "-maxrate", str(video_bitrate),
        "-bufsize", str(video_bitrate * 2),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", str(audio_bitrate),
        "-movflags", "+faststart",
        output_path,
    ]
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=1800)
    if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError("FFmpeg не создал сжатый видеофайл.")
    return output_path


def download_with_ytdlp_sync(url: str, platform: str = "other"):
    if yt_dlp is None:
        raise RuntimeError(
            "Не установлен yt-dlp. Выполни: python -m pip install -U yt-dlp"
        )

    temp_dir = tempfile.mkdtemp(prefix="social_download_")
    title = "Видео"
    try:
        if platform == "youtube":
            # Сначала пробуем 720p, затем постепенно снижаем качество,
            # пока файл не поместится в лимит Telegram.
            formats = [
                "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]",
                "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480][ext=mp4]/best[height<=480]",
                "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/best[height<=360][ext=mp4]/best[height<=360]",
                "bestvideo[height<=240][ext=mp4]+bestaudio[ext=m4a]/best[height<=240][ext=mp4]/best[height<=240]",
            ]
            last_path = None
            last_info = None
            for index, format_selector in enumerate(formats, start=1):
                attempt_dir = os.path.join(temp_dir, f"quality_{index}")
                os.makedirs(attempt_dir, exist_ok=True)
                try:
                    file_path, info = _ytdlp_download_attempt(
                        url, attempt_dir, format_selector, platform="youtube"
                    )
                    if info:
                        title = info.get("title") or title
                    last_path, last_info = file_path, info
                    size = os.path.getsize(file_path)
                    logging.info(
                        "YouTube: попытка качества %s, размер %.2f МБ",
                        index, size / (1024 * 1024)
                    )
                    if size <= MAX_UPLOAD_SIZE:
                        return file_path, temp_dir, title
                except Exception as e:
                    error_text = str(e)
                    logging.exception("YouTube: не удалась попытка качества %s", index)

                    # Если YouTube требует проверку на бота, повторение с 480/360/240p
                    # бесполезно: блокируется получение данных, а не конкретное качество.
                    lowered = error_text.lower()
                    if ("sign in to confirm" in lowered
                            or "not a bot" in lowered
                            or "confirm you’re not a bot" in lowered
                            or "confirm you're not a bot" in lowered):
                        raise RuntimeError(
                            "YouTube заблокировал запрос сервера и требует подтверждение, "
                            "что запрос не от бота. Настрой YOUTUBE_COOKIES_FILE в BotHost "
                            "(cookies.txt из браузера) и при необходимости YOUTUBE_USER_AGENT. "
                            "Не отправляй cookies в чат: это данные авторизации."
                        ) from e

            if not last_path:
                raise RuntimeError(
                    "Не удалось скачать видео YouTube. Проверь логи выше: возможна "
                    "блокировка запросов YouTube, ограничения видео или отсутствие доступных форматов."
                )

            # Если даже 240p больше лимита, перекодируем с расчётным битрейтом.
            if imageio_ffmpeg is None:
                raise RuntimeError(
                    "Видео больше лимита Telegram, а FFmpeg недоступен для сжатия."
                )
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            duration = (last_info or {}).get("duration") or 0
            compressed_path = _compress_video_for_telegram(
                last_path, ffmpeg_exe, duration
            )
            if os.path.getsize(compressed_path) > MAX_UPLOAD_SIZE:
                raise RuntimeError(
                    "Даже после сжатия видео превышает лимит Telegram. "
                    "Попробуй более короткое видео."
                )
            return compressed_path, temp_dir, title

        # Для Instagram и VK сохраняем прежний выбор качества и поведение.
        attempt_dir = os.path.join(temp_dir, "download")
        os.makedirs(attempt_dir, exist_ok=True)
        file_path, info = _ytdlp_download_attempt(
            url, attempt_dir, "bestvideo+bestaudio/best", platform=platform
        )
        if info:
            title = info.get("title") or title

        if imageio_ffmpeg is not None:
            try:
                file_path = fix_non_square_pixel_aspect(
                    file_path, imageio_ffmpeg.get_ffmpeg_exe()
                )
            except Exception:
                logging.exception("Проверка пропорций видео не удалась")

        size = os.path.getsize(file_path)
        if size == 0:
            raise RuntimeError("Скачанный файл пустой.")
        if size > MAX_UPLOAD_SIZE:
            raise RuntimeError(
                "Видео больше лимита отправки Telegram (примерно 49 МБ)."
            )
        return file_path, temp_dir, title

    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


# ============================================================
# 7. ОПРЕДЕЛЕНИЕ ПЛАТФОРМЫ И ССЫЛКИ
# ============================================================

def detect_platform(url: str) -> Optional[str]:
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

    if (host == "youtu.be" or host.endswith(".youtu.be") or
            host == "youtube.com" or host.endswith(".youtube.com") or
            host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com")):
        return "youtube"

    if (host == "vk.com" or host.endswith(".vk.com") or
            host == "vk.ru" or host.endswith(".vk.ru")):
        return "vk"

    return None


PLATFORM_NAMES = {
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "youtube": "YouTube",
    "vk": "ВКонтакте",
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


# ============================================================
# 10. ОСТАНОВКА РАССЫЛКИ
# ============================================================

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

            for idx in range(0, len(photos), 10):
                media_group = [
                    InputMediaPhoto(media=p)
                    for p in photos[idx:idx + 10]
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
                caption=tr(message.from_user.id, "video_downloaded"),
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
            caption=f"✅ {platform_name('instagram', message.from_user.id)}: {title[:700]}",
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
# 14. ОБРАБОТКА YOUTUBE И VK ЧЕРЕЗ yt-dlp
# ============================================================

async def process_ytdlp_platform(message: types.Message, url: str, platform: str):
    download_id = record_download_start(message.from_user.id, platform)
    success = False
    status_msg = await message.answer(
        f"⚡ {platform_name(platform, message.from_user.id)}: {tr(message.from_user.id, 'downloading')}"
    )
    temp_dir = None

    try:
        await status_msg.edit_text(tr(message.from_user.id, "downloading"))

        file_path, temp_dir, title = await asyncio.to_thread(
            download_with_ytdlp_sync, url, platform
        )

        await status_msg.edit_text(tr(message.from_user.id, "sending"))
        try:
            await message.answer_video(
                video=FSInputFile(file_path, filename="video.mp4"),
                supports_streaming=True,
                caption=f"✅ {platform_name(platform, message.from_user.id)}: {title[:700]}",
            )
        except TelegramBadRequest:
            # Если Telegram не принимает файл как видео, отправляем документом.
            await message.answer_document(
                document=FSInputFile(file_path, filename="video.mp4"),
                caption=f"✅ {platform_name(platform, message.from_user.id)}: {title[:700]}",
            )

        success = True
        await status_msg.delete()

    except Exception as e:
        logging.exception("Ошибка скачивания %s", platform)
        error_text = str(e).strip()
        if len(error_text) > 700:
            error_text = error_text[:700] + "..."
        safe_error = (
            error_text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        try:
            await status_msg.edit_text(
                tr(message.from_user.id, "download_failed") + "\n\n"
                f"<code>{safe_error}</code>\n\n"
                + tr(message.from_user.id, "public_only"),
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

@dp.message(F.text.in_({
    "Скачать TikTok",
    "Скачать Instagram",
    "Скачать YouTube",
    "Скачать VK",
}))
async def remove_old_platform_keyboard(message: types.Message):
    await message.answer(
        "Старое меню больше не нужно. Просто отправь ссылку на видео.",
        reply_markup=ReplyKeyboardRemove(),
    )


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
        if candidate.lower().startswith(("www.", "tiktok.com", "instagram.com",
                                         "youtube.com", "youtu.be", "vk.com", "vk.ru")):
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
    else:
        await process_ytdlp_platform(message, url, platform)


# ============================================================
# 15. ЗАПУСК БОТА
# ============================================================

async def main():
    init_db()

    if yt_dlp is None:
        logging.warning(
            "yt-dlp не установлен: Instagram, YouTube и VK работать не будут. "
            "Установи: python -m pip install -U yt-dlp"
        )
    if imageio_ffmpeg is None:
        logging.warning(
            "imageio-ffmpeg не установлен: для объединения отдельных потоков "
            "YouTube нужен FFmpeg. Установи: python -m pip install imageio-ffmpeg"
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
