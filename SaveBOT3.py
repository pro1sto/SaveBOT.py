import os
import json
import asyncio
import logging
import sqlite3
import tempfile
import shutil
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    InputMediaPhoto,
    FSInputFile,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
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
dp = Dispatcher()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "downloader_users.db")

is_sending = False
user_platform: dict[int, str] = {}


# ============================================================
# 2. КЛАВИАТУРЫ
# ============================================================

def main_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="🎵 Скачать TikTok"),
                KeyboardButton(text="📸 Скачать Instagram"),
            ],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выбери платформу или отправь ссылку",
    )


def subscription_keyboard():
    rows = []
    for index, channel in enumerate(REQUIRED_CHANNELS, start=1):
        url = (channel.get("url") or "").strip()
        if url:
            rows.append([
                InlineKeyboardButton(
                    text=f"➕ Подписаться на канал {index}",
                    url=url,
                )
            ])

    rows.append([
        InlineKeyboardButton(
            text="✅ Проверить подписку",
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
        "🔒 <b>Чтобы пользоваться ботом, подпишись на наши каналы:</b>\n\n"
        "После подписки нажми кнопку проверки.",
        reply_markup=subscription_keyboard(),
        parse_mode="HTML",
    )
    return False


@dp.callback_query(F.data == "check_subscription")
async def check_subscription_callback(callback: types.CallbackQuery):
    ok, missing = await check_user_subscription(callback.from_user.id)

    if ok:
        await callback.answer("Подписка подтверждена!", show_alert=False)
        try:
            await callback.message.edit_text(
                "✅ Подписка подтверждена! Теперь можешь скачивать видео.",
            )
        except TelegramBadRequest:
            pass
        await callback.message.answer(
            "Выбери платформу:",
            reply_markup=main_keyboard(),
        )
    else:
        await callback.answer(
            "Ты подписался ещё не на все каналы. Подпишись и проверь снова.",
            show_alert=True,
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

def download_with_ytdlp_sync(url: str):
    if yt_dlp is None:
        raise RuntimeError(
            "Не установлен yt-dlp. Выполни: python -m pip install -U yt-dlp"
        )

    temp_dir = tempfile.mkdtemp(prefix="social_download_")
    output_template = os.path.join(temp_dir, "%(title).80s-%(id)s.%(ext)s")

    ydl_opts = {
        "outtmpl": output_template,
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "max_filesize": MAX_UPLOAD_SIZE,
    }

    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        ydl_opts["cookiefile"] = COOKIES_FILE

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

            # Если сервис вернул playlist, выбираем первый доступный ролик.
            if info and info.get("_type") == "playlist":
                entries = info.get("entries") or []
                info = next((entry for entry in entries if entry), None)

        if not info:
            raise RuntimeError("Не удалось получить информацию о видео.")

        candidates = []
        for name in os.listdir(temp_dir):
            path = os.path.join(temp_dir, name)
            if os.path.isfile(path) and not name.endswith((".part", ".ytdl")):
                candidates.append(path)

        if not candidates:
            raise RuntimeError("Файл после скачивания не найден.")

        file_path = max(candidates, key=os.path.getsize)
        size = os.path.getsize(file_path)

        if size == 0:
            raise RuntimeError("Скачанный файл пустой.")

        if size > MAX_UPLOAD_SIZE:
            raise RuntimeError(
                "Видео больше лимита отправки Telegram (примерно 49 МБ)."
            )

        return file_path, temp_dir, (info.get("title") or "Видео")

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

    if not await require_subscription(message):
        return

    await message.answer(
        "👋 <b>Добро пожаловать!</b>\n\n"
        "📥 Здесь можно скачивать видео из TikTok и Instagram.\n\n"
        "Выбери платформу кнопками ниже или просто отправь ссылку.",
        parse_mode="HTML",
        reply_markup=main_keyboard(),
    )


@dp.message(F.text == "🎵 Скачать TikTok")
async def choose_tiktok(message: types.Message):
    if not await require_subscription(message):
        return
    user_platform[message.from_user.id] = "tiktok"
    await message.answer("🎵 Отправь ссылку на видео или фото-пост TikTok.")


@dp.message(F.text == "📸 Скачать Instagram")
async def choose_instagram(message: types.Message):
    if not await require_subscription(message):
        return
    user_platform[message.from_user.id] = "instagram"
    await message.answer("📸 Отправь ссылку на Instagram Reel или видео-публикацию.")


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

@dp.message(Command("send"))
async def send_cmd(message: types.Message):
    global is_sending

    if message.from_user.id != ADMIN_ID:
        return

    if is_sending:
        await message.answer("⚠️ Рассылка уже запущена!")
        return

    text_to_send = (message.text or "").replace("/send", "", 1).strip()
    if not text_to_send:
        await message.answer(
            "❗ Напиши текст после команды.\n"
            "Пример: /send Бот снова работает!"
        )
        return

    users = get_all_users()
    total = len(users)

    status_msg = await message.answer(
        f"🚀 Запускаю рассылку по {total} пользователям..."
    )

    is_sending = True
    success = 0
    removed = 0
    dead_batch = []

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
                except Exception:
                    dead_batch.append(uid)
                    removed += 1

            except (TelegramForbiddenError, TelegramBadRequest):
                dead_batch.append(uid)
                removed += 1

            except Exception:
                logging.exception("Ошибка рассылки пользователю %s", uid)

            await asyncio.sleep(0.05)

            if i % 100 == 0:
                remove_users_bulk(dead_batch)
                dead_batch.clear()
                try:
                    await status_msg.edit_text(
                        f"⏳ Рассылка: {i}/{total}\n"
                        f"📨 Доставлено: {success}\n"
                        f"🗑 Удалено: {removed}"
                    )
                except TelegramBadRequest:
                    pass

    finally:
        remove_users_bulk(dead_batch)
        is_sending = False

    await message.answer(
        "✅ <b>Рассылка завершена!</b>\n\n"
        f"📨 Доставлено: {success}\n"
        f"🗑 Удалено: {removed}\n"
        f"📊 Пользователей в базе: {get_users_count()}",
        parse_mode="HTML",
    )


# ============================================================
# 12. ОБРАБОТКА TIKTOK
# ============================================================

async def process_tiktok(message: types.Message, url: str):
    download_id = record_download_start(message.from_user.id, "tiktok")
    success = False
    status_msg = await message.answer("⚡ Получаю данные TikTok...")

    tt_data = await asyncio.to_thread(get_tiktok_media_sync, url)

    if not tt_data:
        await status_msg.edit_text(
            "❌ Не удалось получить медиа.\n\n"
            "Возможно, ролик удалён, закрыт или сервис временно недоступен."
        )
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
            await status_msg.edit_text("📥 Скачиваю видео...")

            temp_path = await asyncio.to_thread(
                download_direct_file_sync,
                tt_data["url"],
                "https://www.tiktok.com/",
            )

            if not temp_path:
                raise RuntimeError("Не удалось скачать видео.")

            if os.path.getsize(temp_path) > MAX_UPLOAD_SIZE:
                raise RuntimeError("Видео больше лимита отправки Telegram (примерно 49 МБ).")

            await status_msg.edit_text("📤 Отправляю видео в Telegram...")

            await message.answer_video(
                video=FSInputFile(temp_path, filename="tiktok_video.mp4"),
                supports_streaming=True,
                caption="✅ Видео скачано!",
            )

        success = True
        await status_msg.delete()

    except Exception as e:
        logging.exception("Ошибка обработки TikTok")
        try:
            await status_msg.edit_text(f"❌ {e}")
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
        "⚡ Получаю видео из Instagram..."
    )
    temp_dir = None

    try:
        await status_msg.edit_text("📥 Скачиваю видео. Это может занять некоторое время...")

        file_path, temp_dir, title = await asyncio.to_thread(
            download_with_ytdlp_sync,
            url,
        )

        await status_msg.edit_text("📤 Отправляю видео в Telegram...")

        await message.answer_video(
            video=FSInputFile(file_path, filename="video.mp4"),
            supports_streaming=True,
            caption=f"✅ Instagram: {title[:700]}",
        )

        success = True
        await status_msg.delete()

    except Exception as e:
        logging.exception("Ошибка скачивания Instagram")
        error_text = str(e).strip()
        if len(error_text) > 700:
            error_text = error_text[:700] + "..."

        try:
            await status_msg.edit_text(
                "❌ Не удалось скачать видео.\n\n"
                f"<code>{error_text}</code>\n\n"
                "Если это Instagram, для некоторых публикаций могут понадобиться "
                "cookies авторизованного аккаунта.",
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

    url = (message.text or "").strip()
    platform = detect_platform(url)

    if not platform:
        await message.answer(
            "⚠️ Отправь корректную ссылку на TikTok или Instagram.",
            reply_markup=main_keyboard(),
        )
        return

    selected = user_platform.get(message.from_user.id)

    # Если пользователь выбрал раздел, не принимаем ссылку другой платформы молча.
    if selected and selected != platform:
        await message.answer(
            f"⚠️ Сейчас выбран раздел {PLATFORM_NAMES[selected]}.\n"
            f"Ты отправил ссылку на {PLATFORM_NAMES[platform]}.\n\n"
            "Выбери соответствующую кнопку или отправь ссылку ещё раз.",
            reply_markup=main_keyboard(),
        )
        return

    user_platform[message.from_user.id] = platform

    if platform == "tiktok":
        await process_tiktok(message, url)
    else:
        await process_instagram(message, url)


# ============================================================
# 15. ЗАПУСК БОТА
# ============================================================

async def main():
    init_db()

    if yt_dlp is None:
        logging.warning(
            "yt-dlp не установлен: Instagram работать не будет. "
            "Установи: python -m pip install -U yt-dlp"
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
