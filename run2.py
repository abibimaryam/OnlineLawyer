"""Бот для юристов.

Вход только по логину и паролю (LAWYER_LOGIN / LAWYER_PASSWORD в .env, по умолчанию lawyer / lawyer).
Все действия — кнопками; команды (/takequestion, /aichats, ...) тоже работают.
"""
import asyncio
import hmac
import logging
import os

import aiosqlite
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters.command import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

from ai_conversations import (
    ensure_table as ensure_ai_conversations_table,
    get_conversation,
    list_conversations,
    list_user_conversations,
    save_correction,
)

load_dotenv()

DB = "telegram_data_base.db"
LAWYER_LOGIN = os.getenv("LAWYER_LOGIN", "lawyer")
LAWYER_PASSWORD = os.getenv("LAWYER_PASSWORD", "lawyer")

logging.basicConfig(level=logging.INFO)
# httpx/aiohttp не должны писать URL с токеном бота
logging.getLogger("httpx").setLevel(logging.WARNING)

bot = Bot(token=os.getenv("LAWYER_BOT_TOKEN"))
dp = Dispatcher(storage=MemoryStorage())


class LoginStates(StatesGroup):
    login = State()
    password = State()


class AnsweringStates(StatesGroup):
    waiting_for_answer = State()


class CorrectionStates(StatesGroup):
    waiting_for_text = State()


# ========================= КНОПКИ ========================= #
BTN_LOGIN = "🔑 Войти"
BTN_TAKE = "📥 Взять вопрос"
BTN_AICHATS = "🤖 Разговоры с ИИ"
BTN_HELP = "❓ Помощь"
BTN_LOGOUT = "🚪 Выйти"
BTN_CANCEL = "❌ Отмена"
MENU_BUTTONS = {BTN_TAKE, BTN_AICHATS, BTN_HELP, BTN_LOGOUT}

login_keyboard = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_LOGIN)]],
    resize_keyboard=True,
)
cancel_keyboard = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_CANCEL)]],
    resize_keyboard=True,
)
menu_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_TAKE), KeyboardButton(text=BTN_AICHATS)],
        [KeyboardButton(text=BTN_HELP), KeyboardButton(text=BTN_LOGOUT)],
    ],
    resize_keyboard=True,
)


# ========================= СЕССИИ ========================= #
async def is_lawyer(user_id: int) -> bool:
    """Юрист вошёл по логину и паролю и не вышел."""
    async with aiosqlite.connect(DB) as db:
        cursor = await db.execute("SELECT 1 FROM lawyer_sessions WHERE telegram_id = ?", (user_id,))
        return await cursor.fetchone() is not None


async def log_in(user: types.User) -> None:
    async with aiosqlite.connect(DB) as db:
        # Запись в lawyers нужна для назначения вопросов (questions.assigned_lawyer_id)
        await db.execute(
            "INSERT OR IGNORE INTO lawyers (id, username, active, available_for_new_questions) "
            "VALUES (?, ?, TRUE, TRUE)",
            (user.id, user.username),
        )
        await db.execute("UPDATE lawyers SET active = TRUE, username = ? WHERE id = ?", (user.username, user.id))
        await db.execute("INSERT OR REPLACE INTO lawyer_sessions (telegram_id) VALUES (?)", (user.id,))
        await db.commit()


async def log_out(user_id: int) -> None:
    async with aiosqlite.connect(DB) as db:
        await db.execute("DELETE FROM lawyer_sessions WHERE telegram_id = ?", (user_id,))
        await db.execute("UPDATE lawyers SET active = FALSE WHERE id = ?", (user_id,))
        await db.commit()


async def set_personal_commands(user_id: int, logged_in: bool) -> None:
    if logged_in:
        commands = [
            types.BotCommand(command="start", description="Главное меню"),
            types.BotCommand(command="takequestion", description="Взять вопрос"),
            types.BotCommand(command="aichats", description="Разговоры пользователей с ИИ"),
            types.BotCommand(command="help", description="Помощь"),
            types.BotCommand(command="logout", description="Выйти"),
        ]
    else:
        commands = [
            types.BotCommand(command="start", description="Запуск бота"),
            types.BotCommand(command="login", description="Войти"),
        ]
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=user_id))
    except Exception as e:
        logging.warning(f"Не удалось обновить меню команд для {user_id}: {e}")


async def require_login(message: types.Message) -> bool:
    if await is_lawyer(message.from_user.id):
        return True
    await message.answer("Сначала войдите в систему.", reply_markup=login_keyboard)
    return False


# ========================= ОТВЕТ НА ВОПРОС ========================= #
# Стоит выше всех остальных обработчиков: пока юрист пишет ответ, кнопки меню не должны
# сработать (иначе «Выйти» оставит вопрос «в работе» навсегда, а «Отмена» не вернёт его в очередь).
@dp.message(AnsweringStates.waiting_for_answer, F.text.in_(MENU_BUTTONS))
async def answer_interrupted(message: types.Message, state: FSMContext):
    data = await state.get_data()
    await message.answer(
        f"Сначала напишите ответ на вопрос #{data.get('question_id')} "
        f"или нажмите «{BTN_CANCEL}», чтобы вернуть вопрос в очередь.",
        reply_markup=cancel_keyboard,
    )


@dp.message(AnsweringStates.waiting_for_answer, F.text == BTN_CANCEL)
async def answer_cancel(message: types.Message, state: FSMContext):
    data = await state.get_data()
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "UPDATE questions SET status = 'ожидает', assigned_lawyer_id = NULL WHERE id = ?",
            (data.get("question_id"),),
        )
        await db.execute(
            "UPDATE lawyers SET available_for_new_questions = TRUE WHERE id = ?", (message.from_user.id,)
        )
        await db.commit()
    await state.clear()
    await message.answer("Вопрос возвращён в очередь.", reply_markup=menu_keyboard)


@dp.message(AnsweringStates.waiting_for_answer, F.text)
async def process_answer(message: types.Message, state: FSMContext):
    lawyer_id = message.from_user.id
    answer_text = message.text

    data = await state.get_data()
    question_id = data.get("question_id")
    user_id = data.get("user_id")

    if not all([question_id, user_id]):
        await message.answer("Произошла ошибка. Не удалось определить, на какой вопрос вы отвечаете. Попробуйте снова.",
                             reply_markup=menu_keyboard)
        await state.clear()
        return

    async with aiosqlite.connect(DB) as db:
        # Ответ доставит пользователю основной бот (main.py, send_pending_answers)
        await db.execute(
            "INSERT INTO answers (question_id, lawyer_id, user_id, question_text) VALUES (?, ?, ?, ?)",
            (question_id, lawyer_id, user_id, answer_text),
        )
        await db.execute("UPDATE questions SET status = 'завершён' WHERE id = ?", (question_id,))
        await db.execute("UPDATE lawyers SET available_for_new_questions = TRUE WHERE id = ?", (lawyer_id,))
        await db.commit()

    await state.clear()
    await message.answer("✅ Ответ сохранён и будет отправлен пользователю.", reply_markup=menu_keyboard)


# ========================= ИСПРАВЛЕНИЕ ОТВЕТА ИИ ========================= #
# Тоже выше кнопок меню: во время ввода исправления они не должны сработать.
@dp.message(CorrectionStates.waiting_for_text, F.text.in_(MENU_BUTTONS))
async def correction_interrupted(message: types.Message, state: FSMContext):
    data = await state.get_data()
    await message.answer(
        f"Сначала напишите исправление к разговору #{data.get('conversation_id')} "
        f"или нажмите «{BTN_CANCEL}».",
        reply_markup=cancel_keyboard,
    )


@dp.message(CorrectionStates.waiting_for_text, F.text == BTN_CANCEL)
async def correction_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Исправление отменено.", reply_markup=menu_keyboard)


@dp.message(CorrectionStates.waiting_for_text, F.text)
async def correction_save(message: types.Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    conversation_id = data.get("conversation_id")
    if not conversation_id or not await get_conversation(conversation_id):
        await message.answer("Разговор не найден.", reply_markup=menu_keyboard)
        return
    # Доставит пользователю основной бот (main.py)
    await save_correction(conversation_id, message.from_user.id, message.text.strip())
    await message.answer(
        f"✅ Исправление к разговору #{conversation_id} сохранено и будет отправлено пользователю.",
        reply_markup=menu_keyboard,
    )


# ========================= СТАРТ И ВХОД ========================= #
@dp.message(Command("start"))
async def start(message: types.Message, state: FSMContext):
    await state.clear()
    logged_in = await is_lawyer(message.from_user.id)
    await set_personal_commands(message.from_user.id, logged_in)
    if logged_in:
        await message.answer("👋 С возвращением! Выберите действие:", reply_markup=menu_keyboard)
    else:
        await message.answer(
            "👋 Здравствуйте!\n\n"
            "Это бот юридической поддержки, только для юристов.\n"
            "Чтобы продолжить, войдите по логину и паролю.",
            reply_markup=login_keyboard,
        )


@dp.message(Command("login"))
@dp.message(F.text == BTN_LOGIN)
async def login_start(message: types.Message, state: FSMContext):
    if await is_lawyer(message.from_user.id):
        await message.answer("Вы уже вошли.", reply_markup=menu_keyboard)
        return
    await state.set_state(LoginStates.login)
    await message.answer("Введите логин:", reply_markup=cancel_keyboard)


@dp.message(F.text == BTN_CANCEL)
async def cancel(message: types.Message, state: FSMContext):
    await state.clear()
    logged_in = await is_lawyer(message.from_user.id)
    await message.answer("Отменено.", reply_markup=menu_keyboard if logged_in else login_keyboard)


@dp.message(LoginStates.login, F.text)
async def login_get_login(message: types.Message, state: FSMContext):
    await state.update_data(login=message.text.strip())
    await state.set_state(LoginStates.password)
    await message.answer("Введите пароль:", reply_markup=cancel_keyboard)


@dp.message(LoginStates.password, F.text)
async def login_get_password(message: types.Message, state: FSMContext):
    password = message.text
    # Не оставляем пароль в переписке
    try:
        await message.delete()
    except Exception:
        pass

    data = await state.get_data()
    await state.clear()
    login_ok = hmac.compare_digest(data.get("login", "").encode(), LAWYER_LOGIN.encode())
    password_ok = hmac.compare_digest(password.encode(), LAWYER_PASSWORD.encode())
    if not (login_ok and password_ok):
        await message.answer("❌ Неверный логин или пароль.", reply_markup=login_keyboard)
        return

    await log_in(message.from_user)
    await set_personal_commands(message.from_user.id, True)
    await message.answer("✅ Вы вошли. Выберите действие:", reply_markup=menu_keyboard)


@dp.message(Command("logout"))
@dp.message(F.text == BTN_LOGOUT)
async def logout(message: types.Message, state: FSMContext):
    await state.clear()
    await log_out(message.from_user.id)
    await set_personal_commands(message.from_user.id, False)
    await message.answer("Вы вышли из системы.", reply_markup=login_keyboard)


# ========================= МЕНЮ ========================= #
@dp.message(Command("help"))
@dp.message(F.text == BTN_HELP)
async def help_message(message: types.Message):
    if not await require_login(message):
        return
    await message.answer(
        "📌 Что умеет бот:\n\n"
        f"{BTN_TAKE} — взять следующий вопрос пользователя и ответить на него\n"
        f"{BTN_AICHATS} — посмотреть разговоры пользователей с ИИ\n"
        f"{BTN_LOGOUT} — выйти из системы",
        reply_markup=menu_keyboard,
    )


@dp.message(Command("takequestion"))
@dp.message(F.text == BTN_TAKE)
async def take_question(message: types.Message, state: FSMContext):
    if not await require_login(message):
        return
    lawyer_id = message.from_user.id

    async with aiosqlite.connect(DB) as db:
        cursor = await db.execute("""
            SELECT id, user_id, question_text FROM questions
            WHERE status IN ('новый', 'ожидает')
            ORDER BY created_at
            LIMIT 1
        """)
        question = await cursor.fetchone()

        if not question:
            await message.answer("В данный момент нет вопросов в ожидании.", reply_markup=menu_keyboard)
            return

        question_id, user_id, question_text = question
        await db.execute(
            "UPDATE questions SET status = 'в работе', assigned_lawyer_id = ? WHERE id = ?",
            (lawyer_id, question_id),
        )
        await db.execute("UPDATE lawyers SET available_for_new_questions = FALSE WHERE id = ?", (lawyer_id,))
        await db.commit()

    await state.update_data(question_id=question_id, user_id=user_id)
    await state.set_state(AnsweringStates.waiting_for_answer)
    await message.answer(
        f"Вам назначен вопрос #{question_id}.\n\n"
        f"❓ Текст вопроса:\n{question_text}\n\n"
        f"Напишите ответ следующим сообщением или нажмите «{BTN_CANCEL}».",
        reply_markup=cancel_keyboard,
    )

    # Что этот пользователь уже спрашивал у ИИ и что ИИ ответил
    user_convs = await list_user_conversations(user_id, limit=AICHATS_PAGE_SIZE)
    if user_convs:
        await message.answer(
            f"🤖 Этот пользователь задавал вопросы ИИ ({len(user_convs)}). "
            "Нажмите, чтобы посмотреть вопрос и ответ ИИ:",
            reply_markup=_conversations_keyboard(user_convs),
        )
    else:
        await message.answer("🤖 Этот пользователь ещё не задавал вопросов ИИ.")


# ========================= РАЗГОВОРЫ С ИИ ========================= #
AICHATS_PAGE_SIZE = 10


def _user_label(conv: dict) -> str:
    if conv.get("telegram_username"):
        return f"@{conv['telegram_username']}"
    return conv.get("account_username") or "пользователь"


def _conversations_builder(convs: list[dict]) -> InlineKeyboardBuilder:
    builder = InlineKeyboardBuilder()
    for conv in convs:
        question = conv["question"].replace("\n", " ")
        if len(question) > 35:
            question = question[:35] + "…"
        date = str(conv["created_at"])[:16]
        checked = "✅ " if conv.get("lawyer_correction") else ""
        builder.row(InlineKeyboardButton(
            text=f"{checked}#{conv['id']} {date} {_user_label(conv)}: {question}",
            callback_data=f"aichat:{conv['id']}",
        ))
    return builder


def _conversations_keyboard(convs: list[dict]) -> InlineKeyboardMarkup:
    return _conversations_builder(convs).as_markup()


async def _aichats_page(offset: int) -> tuple[str, InlineKeyboardMarkup | None]:
    convs, has_more = await list_conversations(AICHATS_PAGE_SIZE, offset)
    if not convs:
        return "Разговоров с ИИ пока нет.", None

    builder = _conversations_builder(convs)
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(
            text="⬅️ Новее", callback_data=f"aichats:{max(offset - AICHATS_PAGE_SIZE, 0)}"))
    if has_more:
        nav.append(InlineKeyboardButton(
            text="Старее ➡️", callback_data=f"aichats:{offset + AICHATS_PAGE_SIZE}"))
    if nav:
        builder.row(*nav)
    return (
        "🤖 Разговоры пользователей с ИИ (новые сверху).\n"
        "✅ — ответ ИИ уже проверен юристом.\nНажмите, чтобы открыть:",
        builder.as_markup(),
    )


@dp.message(Command("aichats"))
@dp.message(F.text == BTN_AICHATS)
async def aichats_command(message: types.Message):
    if not await require_login(message):
        return
    text, markup = await _aichats_page(0)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("aichats:"))
async def aichats_page_callback(callback: CallbackQuery):
    if not await is_lawyer(callback.from_user.id):
        await callback.answer("Сначала войдите в систему", show_alert=True)
        return
    text, markup = await _aichats_page(int(callback.data.split(":", 1)[1]))
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


@dp.callback_query(F.data.startswith("aichat:"))
async def aichat_open_callback(callback: CallbackQuery):
    if not await is_lawyer(callback.from_user.id):
        await callback.answer("Сначала войдите в систему", show_alert=True)
        return
    conv = await get_conversation(int(callback.data.split(":", 1)[1]))
    await callback.answer()
    if not conv:
        await callback.message.answer("Разговор не найден.")
        return

    text = (
        f"🤖 Разговор #{conv['id']} от {str(conv['created_at'])[:16]}\n"
        f"👤 Пользователь: {_user_label(conv)}"
        + (f" (аккаунт: {conv['account_username']})" if conv.get("account_username") else "")
        + f", Telegram ID {conv['user_telegram_id']}\n\n"
        f"❓ Вопрос:\n{conv['question']}\n\n"
        f"⚖️ Ответ ИИ — вердикт:\n{conv['verdict'] or '—'}\n\n"
        f"⚠️ Оценка рисков:\n{conv['risks'] or '—'}"
    )
    if conv.get("sources"):
        text += f"\n\n📚 Источники:\n{conv['sources']}"
    if conv.get("lawyer_correction"):
        text += (
            f"\n\n✅ Исправление юриста ({str(conv['corrected_at'])[:16]}):\n{conv['lawyer_correction']}"
        )

    fix_button = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="✏️ Изменить исправление" if conv.get("lawyer_correction") else "✏️ Исправить ответ ИИ",
        callback_data=f"aifix:{conv['id']}",
    )]])
    parts = [text[i:i + 4096] for i in range(0, len(text), 4096)]
    for i, part in enumerate(parts):
        await callback.message.answer(part, reply_markup=fix_button if i == len(parts) - 1 else None)


@dp.callback_query(F.data.startswith("aifix:"))
async def aichat_fix_callback(callback: CallbackQuery, state: FSMContext):
    if not await is_lawyer(callback.from_user.id):
        await callback.answer("Сначала войдите в систему", show_alert=True)
        return
    current = await state.get_state()
    if current == AnsweringStates.waiting_for_answer.state:
        # Иначе потеряется вопрос, на который юрист сейчас отвечает
        await callback.answer("Сначала закончите ответ на вопрос или нажмите «Отмена».", show_alert=True)
        return

    conversation_id = int(callback.data.split(":", 1)[1])
    await callback.answer()
    await state.set_state(CorrectionStates.waiting_for_text)
    await state.update_data(conversation_id=conversation_id)
    await callback.message.answer(
        f"✏️ Напишите исправление или уточнение к ответу ИИ (разговор #{conversation_id}).\n"
        "Его получит пользователь от имени юриста.",
        reply_markup=cancel_keyboard,
    )


# Любое другое сообщение — подсказка с кнопками
@dp.message()
async def fallback(message: types.Message):
    logged_in = await is_lawyer(message.from_user.id)
    await message.answer(
        "Выберите действие кнопкой ниже." if logged_in else "Чтобы продолжить, войдите в систему.",
        reply_markup=menu_keyboard if logged_in else login_keyboard,
    )


# ========================= ЗАПУСК ========================= #
async def main():
    await ensure_ai_conversations_table()
    async with aiosqlite.connect(DB) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id BIGINT PRIMARY KEY,
                username VARCHAR(100),
                question_ask BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_profile (
                user_id BIGINT PRIMARY KEY,
                first_name VARCHAR(15),
                second_name VARCHAR(15),
                patronymic VARCHAR(15),
                phone VARCHAR(20),
                email VARCHAR(100),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS lawyers (
                id BIGINT PRIMARY KEY,
                username VARCHAR(100),
                active BOOLEAN DEFAULT TRUE,
                available_for_new_questions BOOLEAN DEFAULT TRUE, -- чтобы знать, свободен ли юрист
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS lawyer_profile (
                lawyer_id BIGINT PRIMARY KEY,
                first_name VARCHAR(15),
                second_name VARCHAR(15),
                patronymic VARCHAR(15),
                specialization VARCHAR(255),
                phone VARCHAR(20),
                email VARCHAR(100),
                FOREIGN KEY (lawyer_id) REFERENCES lawyers(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id BIGINT NOT NULL,
                question_text TEXT NOT NULL,
                status TEXT DEFAULT 'новый', -- например: новый, в работе, завершён
                assigned_lawyer_id BIGINT DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (assigned_lawyer_id) REFERENCES lawyers(id) ON DELETE SET NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question_id INTEGER NOT NULL,
                lawyer_id BIGINT,
                user_id BIGINT,
                valuation_service INT NOT NULL DEFAULT 0,
                question_text TEXT NOT NULL,
                start_chat TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                end_chat TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                link_document VARCHAR(255),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (lawyer_id) REFERENCES lawyers(id) ON DELETE CASCADE,
                FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
            )
        """)
        # Кто из юристов сейчас вошёл по логину и паролю
        await db.execute("""
            CREATE TABLE IF NOT EXISTS lawyer_sessions (
                telegram_id BIGINT PRIMARY KEY,
                logged_in_at TIMESTAMP DEFAULT (datetime('now', 'localtime'))
            )
        """)
        await db.commit()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
