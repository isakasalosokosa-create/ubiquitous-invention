import asyncio
import logging
from contextlib import suppress
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Dict, Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ContentType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.dispatcher.middlewares.base import BaseMiddleware

# =============================
# КОНФИГУРАЦИЯ
# =============================
BOT_TOKEN = "8651028210:AAHW6GrueIFZnCNFYhhyzuPSr4Wa3lfQpXY"
ADMIN_ID = 8283653320
DB_PATH = "database.db"
START_PHOTO = "starto.jpg"
LETTER_PHOTO = "pismo.jpg"

# =============================
# ЛОГИРОВАНИЕ
# =============================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_RUNNING_TEXT = "🤖 Бот приостановлен"

# =============================
# РОУТЕР
# =============================
router = Router()

# =============================
# СОСТОЯНИЯ FSM
# =============================
class BotStates(StatesGroup):
    writing_letter = State()
    answering = State()
    broadcasting = State()

# =============================
# БАЗА ДАННЫХ
# =============================
async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                joined_at TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_user_id INTEGER,
                to_user_id INTEGER,
                content_type TEXT,
                content_id TEXT,
                text TEXT,
                created_at TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_status (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                is_running INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            "INSERT OR IGNORE INTO bot_status (id, is_running) VALUES (1, 1)"
        )
        await db.commit()

async def upsert_user(message: Message) -> None:
    user = message.from_user
    if not user:
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name, last_name, joined_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_name = excluded.last_name
            """,
            (
                user.id,
                user.username,
                user.first_name,
                user.last_name,
                datetime.utcnow().isoformat(sep=" ", timespec="seconds"),
            ),
        )
        await db.commit()

async def save_message(
    from_user_id: int,
    to_user_id: int,
    content_type: str,
    content_id: Optional[str],
    text: Optional[str],
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO messages (from_user_id, to_user_id, content_type, content_id, text, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                from_user_id,
                to_user_id,
                content_type,
                content_id,
                text,
                datetime.utcnow().isoformat(sep=" ", timespec="seconds"),
            ),
        )
        await db.commit()

async def get_stats() -> tuple[int, int]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        users_count = (await cursor.fetchone())[0]
        await cursor.close()

        cursor = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE from_user_id != ? AND to_user_id = ?",
            (ADMIN_ID, ADMIN_ID),
        )
        letters_count = (await cursor.fetchone())[0]
        await cursor.close()

    return users_count, letters_count

async def get_bot_running() -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT is_running FROM bot_status WHERE id = 1")
        row = await cursor.fetchone()
        await cursor.close()
        return bool(row[0]) if row else True

async def set_bot_running(is_running: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE bot_status SET is_running = ? WHERE id = 1",
            (1 if is_running else 0,),
        )
        await db.commit()

async def get_all_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT user_id FROM users")
        rows = await cursor.fetchall()
        await cursor.close()
        return [int(row[0]) for row in rows]

# =============================
# КЛАВИАТУРЫ
# =============================
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📝 Написать письмо", callback_data="write_letter")],
            [InlineKeyboardButton(text="👥 Стата бота", callback_data="bot_stats")],
            [InlineKeyboardButton(text="🔐 Админ панель", callback_data="admin_panel")],
        ]
    )

def back_to_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Назад", callback_data="back_main")]]
    )

def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Объявить", callback_data="broadcast_start")],
            [InlineKeyboardButton(text="🤖 Бот", callback_data="bot_manage")],
            [InlineKeyboardButton(text="Назад", callback_data="back_main")],
        ]
    )

def bot_manage_kb(is_running: bool) -> InlineKeyboardMarkup:
    toggle_text = "⏹ Остановить бот" if is_running else "▶️ Запустить бот"
    toggle_cb = "bot_stop" if is_running else "bot_start"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=toggle_text, callback_data=toggle_cb)],
            [InlineKeyboardButton(text="Назад", callback_data="admin_panel")],
        ]
    )

def reply_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✉️ Ответить", callback_data=f"reply_{user_id}")]]
    )

# =============================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# =============================
def display_name(user) -> str:
    if user.username:
        return f"@{escape(user.username)}"
    parts = [p for p in [user.first_name, user.last_name] if p]
    return escape(" ".join(parts)) if parts else f"ID {user.id}"

async def send_start_screen(target: Message | CallbackQuery) -> None:
    text = (
        "<b>МЯСО 21+ | ОБРАТНАЯ СВЯЗЬ</b>\n\n"
        "Добро пожаловать. Здесь можно отправить анонимное сообщение каналу."
    )
    photo = FSInputFile(START_PHOTO)
    if isinstance(target, Message):
        await target.answer_photo(
            photo=photo, caption=text, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML
        )
    else:
        await target.message.answer_photo(
            photo=photo, caption=text, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML
        )

async def safe_copy_message(bot: Bot, chat_id: int, from_chat_id: int, message_id: int) -> bool:
    try:
        await bot.copy_message(chat_id=chat_id, from_chat_id=from_chat_id, message_id=message_id)
        return True
    except (TelegramBadRequest, TelegramForbiddenError):
        return False

async def notify_admin_about_letter(bot: Bot, user: Message) -> None:
    user_obj = user.from_user
    if not user_obj:
        return

    header = (
        "Админ!! Вам пришло письмо 💌\n"
        f"Юзер: {display_name(user_obj)}\n"
        f"Айди: <code>{user_obj.id}</code>\n"
        "Вопрос👇"
    )
    await bot.send_message(
        ADMIN_ID,
        header,
        reply_markup=reply_kb(user_obj.id),
        parse_mode=ParseMode.HTML,
    )
    await bot.copy_message(
        chat_id=ADMIN_ID,
        from_chat_id=user.chat.id,
        message_id=user.message_id,
    )

async def handle_user_message_to_admin(bot: Bot, message: Message) -> None:
    user = message.from_user
    if not user:
        return

    content_type = message.content_type.value if hasattr(message.content_type, "value") else str(message.content_type)
    content_id: Optional[str] = None
    text: Optional[str] = None

    if message.text:
        text = message.text
    elif message.caption:
        text = message.caption

    if message.photo:
        content_id = message.photo[-1].file_id
    elif message.video:
        content_id = message.video.file_id
    elif message.voice:
        content_id = message.voice.file_id
    elif message.sticker:
        content_id = message.sticker.file_id
    elif message.document:
        content_id = message.document.file_id
    elif message.animation:
        content_id = message.animation.file_id
    elif message.audio:
        content_id = message.audio.file_id

    await save_message(
        from_user_id=user.id,
        to_user_id=ADMIN_ID,
        content_type=content_type,
        content_id=content_id,
        text=text,
    )

    await notify_admin_about_letter(bot, message)
    await message.answer(
        "Письмо отправлено. Ждите ответа администратора. Не больше 20-30 минут. Администратор может быть занят.",
        reply_markup=back_to_main_kb(),
    )

async def answer_admin_to_user(bot: Bot, admin_message: Message, target_user_id: int) -> None:
    content_type = admin_message.content_type.value if hasattr(admin_message.content_type, "value") else str(admin_message.content_type)
    content_id: Optional[str] = None
    text: Optional[str] = None

    if admin_message.text:
        text = admin_message.text
    elif admin_message.caption:
        text = admin_message.caption

    if admin_message.photo:
        content_id = admin_message.photo[-1].file_id
    elif admin_message.video:
        content_id = admin_message.video.file_id
    elif admin_message.voice:
        content_id = admin_message.voice.file_id
    elif admin_message.sticker:
        content_id = admin_message.sticker.file_id
    elif admin_message.document:
        content_id = admin_message.document.file_id
    elif admin_message.animation:
        content_id = admin_message.animation.file_id
    elif admin_message.audio:
        content_id = admin_message.audio.file_id

    await save_message(
        from_user_id=ADMIN_ID,
        to_user_id=target_user_id,
        content_type=content_type,
        content_id=content_id,
        text=text,
    )

    copied = await safe_copy_message(
        bot,
        chat_id=target_user_id,
        from_chat_id=admin_message.chat.id,
        message_id=admin_message.message_id,
    )
    if not copied:
        await bot.send_message(target_user_id, "Ответ администратора не удалось доставить.")

    await admin_message.answer("Отлично, я отправил ответ игроку.")

async def broadcast_message_from_admin(bot: Bot, admin_message: Message) -> int:
    user_ids = await get_all_user_ids()
    sent_count = 0
    for user_id in user_ids:
        with suppress(TelegramForbiddenError, TelegramBadRequest):
            copied = await safe_copy_message(
                bot,
                chat_id=user_id,
                from_chat_id=admin_message.chat.id,
                message_id=admin_message.message_id,
            )
            if copied:
                sent_count += 1

            content_type = admin_message.content_type.value if hasattr(admin_message.content_type, "value") else str(admin_message.content_type)
            content_id: Optional[str] = None
            text: Optional[str] = None

            if admin_message.text:
                text = admin_message.text
            elif admin_message.caption:
                text = admin_message.caption

            if admin_message.photo:
                content_id = admin_message.photo[-1].file_id
            elif admin_message.video:
                content_id = admin_message.video.file_id
            elif admin_message.voice:
                content_id = admin_message.voice.file_id
            elif admin_message.sticker:
                content_id = admin_message.sticker.file_id
            elif admin_message.document:
                content_id = admin_message.document.file_id
            elif admin_message.animation:
                content_id = admin_message.animation.file_id
            elif admin_message.audio:
                content_id = admin_message.audio.file_id

            await save_message(
                from_user_id=ADMIN_ID,
                to_user_id=user_id,
                content_type=content_type,
                content_id=content_id,
                text=text,
            )
        await asyncio.sleep(2)
    return sent_count

# =============================
# MIDDLEWARE ПРОВЕРКИ СТАТУСА БОТА
# =============================
class BotRunningMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = None
        if isinstance(event, Message):
            user = event.from_user
        elif isinstance(event, CallbackQuery):
            user = event.from_user

        if user and user.id != ADMIN_ID:
            is_running = await get_bot_running()
            if not is_running:
                if isinstance(event, Message):
                    await event.answer(BOT_RUNNING_TEXT)
                else:
                    await event.answer("🤖 Бот приостановлен", show_alert=True)
                return

        return await handler(event, data)

# =============================
# ХЕНДЛЕРЫ ПОЛЬЗОВАТЕЛЯ
# =============================
@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        await upsert_user(message)
    await state.clear()
    await send_start_screen(message)

@router.callback_query(F.data == "write_letter")
async def cb_write_letter(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(BotStates.writing_letter)
    text = "<b>Напиши письмо (вопрос) каналу мясо 21+</b>\n\nБот принимает фото|голосовое|стикеры|текст|видео|документы|анимации"
    photo = FSInputFile(LETTER_PHOTO)
    await callback.message.answer_photo(
        photo=photo, caption=text, reply_markup=back_to_main_kb(), parse_mode=ParseMode.HTML
    )

@router.callback_query(F.data == "bot_stats")
async def cb_bot_stats(callback: CallbackQuery) -> None:
    await callback.answer()
    users_count, letters_count = await get_stats()
    text = (
        "🤖 <b>Статистика бота</b>\n\n"
        f"👥 Пользователей: <b>{users_count}</b>\n"
        f"📄 Писем отправлено: <b>{letters_count}</b>\n\n"
        "Бот работает отлично!"
    )
    await callback.message.answer(text, reply_markup=back_to_main_kb(), parse_mode=ParseMode.HTML)

# =============================
# ХЕНДЛЕРЫ АДМИНА
# =============================
@router.callback_query(F.data == "admin_panel")
async def cb_admin_panel(callback: CallbackQuery) -> None:
    await callback.answer()
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.message.answer("Ты не админ тебя на мяско пустим👺")
        return
    await callback.message.answer(
        "👤 Здравствуйте, администратор\nТут вы сможете управлять ботом",
        reply_markup=admin_panel_kb(),
    )

@router.callback_query(F.data == "bot_manage")
async def cb_bot_manage(callback: CallbackQuery) -> None:
    await callback.answer()
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.message.answer("Ты не админ тебя на мяско пустим👺")
        return
    running = await get_bot_running()
    status_text = "🟢 Бот работает" if running else "🔴 Бот остановлен"
    await callback.message.answer(status_text, reply_markup=bot_manage_kb(running))

@router.callback_query(F.data == "bot_stop")
async def cb_bot_stop(callback: CallbackQuery) -> None:
    await callback.answer()
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.message.answer("Ты не админ тебя на мяско пустим👺")
        return
    await set_bot_running(False)
    await callback.message.answer("🔴 Бот остановлен", reply_markup=bot_manage_kb(False))

@router.callback_query(F.data == "bot_start")
async def cb_bot_start(callback: CallbackQuery, bot: Bot) -> None:
    await callback.answer()
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.message.answer("Ты не админ тебя на мяско пустим👺")
        return
    await set_bot_running(True)
    await callback.message.answer("🟢 Бот запущен", reply_markup=bot_manage_kb(True))

    user_ids = await get_all_user_ids()
    for user_id in user_ids:
        if user_id == ADMIN_ID:
            continue
        with suppress(TelegramForbiddenError, TelegramBadRequest):
            await bot.send_message(user_id, "Бот запущен, теперь ты можешь им пользоваться.")
        await asyncio.sleep(2)

@router.callback_query(F.data == "broadcast_start")
async def cb_broadcast_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.message.answer("Ты не админ тебя на мяско пустим👺")
        return
    await state.set_state(BotStates.broadcasting)
    await callback.message.answer(
        "Администратор, напиши или пришли любое сообщение для рассылки людям 👇",
        reply_markup=back_to_main_kb(),
    )

@router.callback_query(F.data.startswith("reply_"))
async def cb_reply_start(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.message.answer("Ты не админ тебя на мяско пустим👺")
        return
    user_id = int(callback.data.split("_", 1)[1])
    await state.set_state(BotStates.answering)
    await state.update_data(target_user_id=user_id)
    await callback.message.answer(
        "Напиши ответ. Принимаю любой формат: фото, видео, стикер, видео, текст, голосовое.",
        reply_markup=back_to_main_kb(),
    )

# =============================
# КНОПКА НАЗАД
# =============================
@router.callback_query(F.data == "back_main")
async def cb_back_main(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await send_start_screen(callback)

# =============================
# ОБРАБОТЧИКИ СОСТОЯНИЙ
# =============================
@router.message(BotStates.writing_letter)
async def process_letter(message: Message, bot: Bot, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id == ADMIN_ID:
        return
    await handle_user_message_to_admin(bot, message)
    await state.clear()

@router.message(BotStates.answering)
async def process_answer(message: Message, bot: Bot, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    target_user_id = int(data.get("target_user_id", 0))
    if not target_user_id:
        await message.answer("Не удалось определить получателя.")
        await state.clear()
        return
    await answer_admin_to_user(bot, message, target_user_id)
    await state.clear()

@router.message(BotStates.broadcasting)
async def process_broadcast(message: Message, bot: Bot, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    await message.answer("Запускаю рассылку 🥩")
    await asyncio.sleep(2)
    sent_count = await broadcast_message_from_admin(bot, message)
    await message.answer(f"Рассылка завершена. Отправлено: {sent_count}", reply_markup=back_to_main_kb())
    await state.clear()

# =============================
# ЗАГЛУШКА ДЛЯ ОСТАЛЬНЫХ СООБЩЕНИЙ
# =============================
@router.message()
async def fallback_message(message: Message, bot: Bot, state: FSMContext) -> None:
    if message.from_user and message.from_user.id == ADMIN_ID:
        return
    await upsert_user(message)
    await message.answer("Используй меню ниже 👇", reply_markup=main_menu_kb())

# =============================
# ЗАПУСК БОТА
# =============================
async def main() -> None:
    for required_file in (START_PHOTO, LETTER_PHOTO):
        if not Path(required_file).exists():
            raise FileNotFoundError(f"Не найден файл {required_file}")

    await init_db()

    bot = Bot(BOT_TOKEN, parse_mode=ParseMode.HTML)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    dp.message.middleware(BotRunningMiddleware())
    dp.callback_query.middleware(BotRunningMiddleware())

    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())