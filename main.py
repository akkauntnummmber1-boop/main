bash -lc mkdir -p /mnt/data/telegram_cards_bot && cd /mnt/data/telegram_cards_bot && cat > main.py <<'PY'
import asyncio
import logging
import os
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

TOKEN = os.getenv("BOT_TOKEN", "8004806135:AAENuVKg7tFaYmhjWEDEcZbmUhbA9L0SBlM")
ADMIN_ID = int(os.getenv("ADMIN_ID", "6991875"))
DB_PATH = os.getenv("DB_PATH", "bot.db")
PULL_COOLDOWN_SECONDS = int(os.getenv("PULL_COOLDOWN_SECONDS", "30"))

TRIGGER_WORDS = {"сооб", "сообщение", "рандом", "рандом сообщение"}
RARITIES = [
    "Обычная",
    "Средняя",
    "Нормальная",
    "Эпическая",
    "Мифическая",
    "Легендарная",
]
RARITY_WEIGHTS = {
    "Обычная": 42,
    "Средняя": 24,
    "Нормальная": 16,
    "Эпическая": 10,
    "Мифическая": 6,
    "Легендарная": 2,
}
DUPLICATE_USDT = {
    "Обычная": 0.20,
    "Средняя": 0.35,
    "Нормальная": 0.50,
    "Эпическая": 1.00,
    "Мифическая": 2.50,
    "Легендарная": 5.00,
}
WITHDRAW_MIN = 100.0

bot_router = Router()
admin_router = Router()


class SubmitCardStates(StatesGroup):
    username = State()
    text = State()
    rarity = State()
    photo = State()


class WithdrawStates(StatesGroup):
    wallet = State()
    amount = State()


class AdminBanStates(StatesGroup):
    user_id = State()


class AdminBroadcastStates(StatesGroup):
    text = State()


@dataclass
class Card:
    id: int
    person_username: str
    message_text: str
    rarity: str
    photo_file_id: Optional[str]
    created_by: int


MAIN_MENU_TEXT = (
    "🎴 <b>Меню карточек</b>\n\n"
    "Здесь можно отправлять сообщения на модерацию, смотреть свой профиль и отправлять заявку на обналичивание USDT.\n\n"
    "Чтобы получить карточку, напиши в группе или боту: <code>сооб</code>, <code>сообщение</code>, <code>рандом</code> или <code>рандом сообщение</code>."
)


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.add(KeyboardButton(text="➕ Добавить сообщение"))
    kb.add(KeyboardButton(text="👤 Мой профиль"))
    kb.add(KeyboardButton(text="💸 Обналичивание USDT"))
    kb.adjust(1)
    return kb.as_markup(resize_keyboard=True)


def rarity_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for rarity in RARITIES:
        builder.button(text=rarity, callback_data=f"pick_rarity:{rarity}")
    builder.adjust(2)
    return builder.as_markup()


def cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data="cancel_flow")]]
    )


def profile_keyboard(page: int, pages: int) -> InlineKeyboardMarkup:
    row = []
    if page > 1:
        row.append(InlineKeyboardButton(text="⬅️", callback_data=f"profile:{page - 1}"))
    row.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data="noop"))
    if page < pages:
        row.append(InlineKeyboardButton(text="➡️", callback_data=f"profile:{page + 1}"))
    return InlineKeyboardMarkup(inline_keyboard=[row] if row else [])


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Забанить игрока", callback_data="admin:ban")],
            [InlineKeyboardButton(text="📢 Глобальное сообщение", callback_data="admin:broadcast")],
            [InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")],
        ]
    )


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            PRAGMA journal_mode=WAL;

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                balance_usdt REAL NOT NULL DEFAULT 0,
                wallet_address TEXT,
                is_banned INTEGER NOT NULL DEFAULT 0,
                pulls_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_username TEXT NOT NULL,
                message_text TEXT NOT NULL,
                rarity TEXT NOT NULL,
                photo_file_id TEXT,
                created_by INTEGER NOT NULL,
                is_approved INTEGER NOT NULL DEFAULT 0,
                approved_by INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS inventories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                card_id INTEGER NOT NULL,
                copies INTEGER NOT NULL DEFAULT 1,
                obtained_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, card_id)
            );

            CREATE TABLE IF NOT EXISTS pull_cooldowns (
                user_id INTEGER PRIMARY KEY,
                last_pull_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS withdrawal_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                wallet_address TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                processed_by INTEGER,
                processed_at TEXT
            );
            """
        )
        await db.commit()


async def ensure_user(message: Message) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users(user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name
            """,
            (message.from_user.id, message.from_user.username, message.from_user.first_name),
        )
        await db.commit()


async def ensure_user_by_obj(user_id: int, username: Optional[str], first_name: Optional[str]) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users(user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=COALESCE(excluded.username, users.username),
                first_name=COALESCE(excluded.first_name, users.first_name)
            """,
            (user_id, username, first_name),
        )
        await db.commit()


async def is_banned(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT is_banned FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return bool(row[0]) if row else False


async def get_pull_remaining(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT last_pull_at FROM pull_cooldowns WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            if not row:
                return 0
            last_pull = datetime.fromisoformat(row[0])
            remain = PULL_COOLDOWN_SECONDS - int((datetime.now(timezone.utc) - last_pull).total_seconds())
            return max(remain, 0)


async def update_pull_timestamp(user_id: int) -> None:
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO pull_cooldowns(user_id, last_pull_at)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_pull_at = excluded.last_pull_at
            """,
            (user_id, now),
        )
        await db.execute(
            "UPDATE users SET pulls_count = pulls_count + 1 WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()


async def get_random_card() -> Optional[Card]:
    ordered_rarities = list(RARITY_WEIGHTS.keys())
    weights = list(RARITY_WEIGHTS.values())
    chosen_rarity = random.choices(ordered_rarities, weights=weights, k=1)[0]

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT id, person_username, message_text, rarity, photo_file_id, created_by
            FROM cards
            WHERE is_approved = 1 AND rarity = ?
            ORDER BY RANDOM()
            LIMIT 1
            """,
            (chosen_rarity,),
        ) as cur:
            row = await cur.fetchone()

        if not row:
            async with db.execute(
                """
                SELECT id, person_username, message_text, rarity, photo_file_id, created_by
                FROM cards
                WHERE is_approved = 1
                ORDER BY RANDOM()
                LIMIT 1
                """
            ) as cur:
                row = await cur.fetchone()

    if not row:
        return None
    return Card(*row)


async def award_card(user_id: int, card: Card) -> tuple[bool, float]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT copies FROM inventories WHERE user_id = ? AND card_id = ?",
            (user_id, card.id),
        ) as cur:
            row = await cur.fetchone()

        if row:
            reward = DUPLICATE_USDT[card.rarity]
            await db.execute(
                "UPDATE inventories SET copies = copies + 1 WHERE user_id = ? AND card_id = ?",
                (user_id, card.id),
            )
            await db.execute(
                "UPDATE users SET balance_usdt = balance_usdt + ? WHERE user_id = ?",
                (reward, user_id),
            )
            await db.commit()
            return True, reward

        await db.execute(
            "INSERT INTO inventories(user_id, card_id, copies) VALUES (?, ?, 1)",
            (user_id, card.id),
        )
        await db.commit()
        return False, 0.0


async def get_user_summary(user_id: int) -> Optional[sqlite3.Row]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT user_id, username, first_name, balance_usdt, wallet_address,
                   (SELECT COUNT(*) FROM inventories WHERE user_id = users.user_id) AS unique_cards,
                   (SELECT COALESCE(SUM(copies), 0) FROM inventories WHERE user_id = users.user_id) AS total_cards
            FROM users WHERE user_id = ?
            """,
            (user_id,),
        ) as cur:
            return await cur.fetchone()


async def get_user_cards_page(user_id: int, page: int, per_page: int = 8):
    offset = (page - 1) * per_page
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM inventories WHERE user_id = ?",
            (user_id,),
        ) as cur:
            total = (await cur.fetchone())[0]

        async with db.execute(
            """
            SELECT c.id, c.person_username, c.message_text, c.rarity, c.photo_file_id, i.copies
            FROM inventories i
            JOIN cards c ON c.id = i.card_id
            WHERE i.user_id = ?
            ORDER BY i.copies DESC, c.rarity DESC, c.id DESC
            LIMIT ? OFFSET ?
            """,
            (user_id, per_page, offset),
        ) as cur:
            rows = await cur.fetchall()

    pages = max((total + per_page - 1) // per_page, 1)
    return rows, total, pages


def render_profile(summary, rows, page: int, pages: int) -> str:
    username = f"@{summary['username']}" if summary["username"] else "без username"
    wallet = summary["wallet_address"] or "не указан"
    lines = [
        "👤 <b>Твой профиль</b>",
        f"Имя: <b>{summary['first_name'] or '—'}</b>",
        f"Username: <b>{username}</b>",
        f"Уникальных карточек: <b>{summary['unique_cards']}</b>",
        f"Всего карточек: <b>{summary['total_cards']}</b>",
        f"Баланс: <b>{summary['balance_usdt']:.2f} USDT</b>",
        f"Кошелёк: <code>{wallet}</code>",
        "",
        f"🎴 <b>Карточки — страница {page}/{pages}</b>",
    ]
    if not rows:
        lines.append("Пока карточек нет.")
    else:
        for idx, row in enumerate(rows, start=1 + (page - 1) * 8):
            lines.append(
                f"{idx}. <b>{row[3]}</b> ×{row[5]} | <code>{row[1]}</code> — {row[2][:60]}"
            )
    return "\n".join(lines)


async def approved_cards_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM cards WHERE is_approved = 1") as cur:
            return (await cur.fetchone())[0]


async def users_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as cur:
            return (await cur.fetchone())[0]


async def pending_requests_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM withdrawal_requests WHERE status = 'pending'") as cur:
            return (await cur.fetchone())[0]


async def save_submission(user_id: int, username: str, text: str, rarity: str, photo_file_id: Optional[str]) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO cards(person_username, message_text, rarity, photo_file_id, created_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (username, text, rarity, photo_file_id, user_id),
        )
        await db.commit()
        return cur.lastrowid


async def get_card_by_id(card_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, person_username, message_text, rarity, photo_file_id, created_by, is_approved FROM cards WHERE id = ?",
            (card_id,),
        ) as cur:
            return await cur.fetchone()


async def approve_card(card_id: int, admin_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE cards SET is_approved = 1, approved_by = ? WHERE id = ?",
            (admin_id, card_id),
        )
        await db.commit()


async def reject_card(card_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM cards WHERE id = ? AND is_approved = 0", (card_id,))
        await db.commit()


async def set_wallet(user_id: int, wallet: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET wallet_address = ? WHERE user_id = ?",
            (wallet, user_id),
        )
        await db.commit()


async def get_balance(user_id: int) -> float:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT balance_usdt FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return float(row[0]) if row else 0.0


async def create_withdrawal_request(user_id: int, amount: float, wallet: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO withdrawal_requests(user_id, amount, wallet_address) VALUES (?, ?, ?)",
            (user_id, amount, wallet),
        )
        await db.commit()
        return cur.lastrowid


async def get_withdrawal_request(req_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id, user_id, amount, wallet_address, status FROM withdrawal_requests WHERE id = ?",
            (req_id,),
        ) as cur:
            return await cur.fetchone()


async def process_withdrawal(req_id: int, admin_id: int, approve: bool) -> Optional[tuple[int, float]]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id, amount, status FROM withdrawal_requests WHERE id = ?",
            (req_id,),
        ) as cur:
            row = await cur.fetchone()
            if not row or row[2] != 'pending':
                return None
            user_id, amount, _ = row

        if approve:
            async with db.execute("SELECT balance_usdt FROM users WHERE user_id = ?", (user_id,)) as cur:
                bal = float((await cur.fetchone())[0])
            if bal < amount:
                return None
            await db.execute("UPDATE users SET balance_usdt = balance_usdt - ? WHERE user_id = ?", (amount, user_id))
            status = 'approved'
        else:
            status = 'rejected'

        await db.execute(
            """
            UPDATE withdrawal_requests
            SET status = ?, processed_by = ?, processed_at = ?
            WHERE id = ?
            """,
            (status, admin_id, datetime.now(timezone.utc).isoformat(), req_id),
        )
        await db.commit()
        return user_id, amount


@bot_router.message(CommandStart())
async def cmd_start(message: Message):
    await ensure_user(message)
    if await is_banned(message.from_user.id):
        return await message.answer("⛔ Ты заблокирован в боте.")
    await message.answer(MAIN_MENU_TEXT, reply_markup=main_menu_keyboard(), parse_mode=ParseMode.HTML)


@bot_router.message(F.text == "➕ Добавить сообщение")
async def begin_submit(message: Message, state: FSMContext):
    await ensure_user(message)
    if await is_banned(message.from_user.id):
        return await message.answer("⛔ Ты заблокирован в боте.")
    await state.set_state(SubmitCardStates.username)
    await message.answer(
        "Отправь username человека для карточки.\nПример: <code>@nickname</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=cancel_keyboard(),
    )


@bot_router.callback_query(F.data == "cancel_flow")
async def cancel_flow(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("❌ Действие отменено.")
    await callback.answer()


@bot_router.message(StateFilter(SubmitCardStates.username))
async def submit_username(message: Message, state: FSMContext):
    username = (message.text or "").strip()
    if not username.startswith("@") or len(username) < 3:
        return await message.answer("Нужен username в формате <code>@nickname</code>", parse_mode=ParseMode.HTML)
    await state.update_data(person_username=username)
    await state.set_state(SubmitCardStates.text)
    await message.answer("Теперь отправь текст сообщения для карточки.")


@bot_router.message(StateFilter(SubmitCardStates.text))
async def submit_text(message: Message, state: FSMContext):
    text = (message.text or message.caption or "").strip()
    if len(text) < 3:
        return await message.answer("Сообщение слишком короткое.")
    await state.update_data(message_text=text)
    await state.set_state(SubmitCardStates.rarity)
    await message.answer("Выбери редкость карточки:", reply_markup=rarity_keyboard())


@bot_router.callback_query(StateFilter(SubmitCardStates.rarity), F.data.startswith("pick_rarity:"))
async def submit_rarity(callback: CallbackQuery, state: FSMContext):
    rarity = callback.data.split(":", 1)[1]
    await state.update_data(rarity=rarity)
    await state.set_state(SubmitCardStates.photo)
    await callback.message.edit_text(
        "Теперь отправь фото для карточки или напиши <code>пропустить</code>.",
        parse_mode=ParseMode.HTML,
    )
    await callback.answer()


@bot_router.message(StateFilter(SubmitCardStates.photo), F.photo)
async def submit_photo(message: Message, state: FSMContext, bot: Bot):
    file_id = message.photo[-1].file_id
    await finalize_submission(message, state, file_id, bot)


@bot_router.message(StateFilter(SubmitCardStates.photo))
async def submit_photo_skip(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or "").strip().lower()
    if text not in {"пропустить", "skip", "нет"}:
        return await message.answer("Отправь фото или напиши <code>пропустить</code>", parse_mode=ParseMode.HTML)
    await finalize_submission(message, state, None, bot)


async def finalize_submission(message: Message, state: FSMContext, photo_file_id: Optional[str], bot: Bot):
    data = await state.get_data()
    card_id = await save_submission(
        user_id=message.from_user.id,
        username=data["person_username"],
        text=data["message_text"],
        rarity=data["rarity"],
        photo_file_id=photo_file_id,
    )
    await state.clear()

    admin_text = (
        "🆕 <b>Новая анкета на карточку</b>\n\n"
        f"ID заявки/карточки: <code>{card_id}</code>\n"
        f"Отправил: <code>{message.from_user.id}</code> (@{message.from_user.username or 'без_username'})\n"
        f"Username в карточке: <b>{data['person_username']}</b>\n"
        f"Редкость: <b>{data['rarity']}</b>\n"
        f"Текст: {data['message_text']}"
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"approve_card:{card_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_card:{card_id}"),
            ]
        ]
    )
    try:
        if photo_file_id:
            await bot.send_photo(ADMIN_ID, photo_file_id, caption=admin_text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        else:
            await bot.send_message(ADMIN_ID, admin_text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except Exception as e:
        logging.exception("Cannot send submission to admin: %s", e)

    await message.answer(
        "✅ Сообщение отправлено на проверку админу. После модерации карточка сможет выпадать в боте.",
        reply_markup=main_menu_keyboard(),
    )


@bot_router.message(F.text == "👤 Мой профиль")
async def show_profile(message: Message):
    await ensure_user(message)
    summary = await get_user_summary(message.from_user.id)
    rows, _, pages = await get_user_cards_page(message.from_user.id, 1)
    await message.answer(
        render_profile(summary, rows, 1, pages),
        parse_mode=ParseMode.HTML,
        reply_markup=profile_keyboard(1, pages),
    )


@bot_router.callback_query(F.data.startswith("profile:"))
async def paginate_profile(callback: CallbackQuery):
    page = int(callback.data.split(":", 1)[1])
    summary = await get_user_summary(callback.from_user.id)
    rows, _, pages = await get_user_cards_page(callback.from_user.id, page)
    await callback.message.edit_text(
        render_profile(summary, rows, page, pages),
        parse_mode=ParseMode.HTML,
        reply_markup=profile_keyboard(page, pages),
    )
    await callback.answer()


@bot_router.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery):
    await callback.answer()


@bot_router.message(F.text == "💸 Обналичивание USDT")
async def start_withdraw(message: Message, state: FSMContext):
    await ensure_user(message)
    if await is_banned(message.from_user.id):
        return await message.answer("⛔ Ты заблокирован в боте.")
    balance = await get_balance(message.from_user.id)
    await state.set_state(WithdrawStates.wallet)
    await message.answer(
        f"Твой баланс: <b>{balance:.2f} USDT</b>\n"
        f"Минимум на обнал: <b>{WITHDRAW_MIN:.0f} USDT</b>\n\n"
        "Отправь свой кошелёк.",
        parse_mode=ParseMode.HTML,
        reply_markup=cancel_keyboard(),
    )


@bot_router.message(StateFilter(WithdrawStates.wallet))
async def collect_wallet(message: Message, state: FSMContext):
    wallet = (message.text or "").strip()
    if len(wallet) < 5:
        return await message.answer("Кошелёк выглядит слишком коротким. Попробуй ещё раз.")
    await set_wallet(message.from_user.id, wallet)
    await state.update_data(wallet=wallet)
    await state.set_state(WithdrawStates.amount)
    await message.answer("Теперь отправь сумму в USDT для обналичивания.")


@bot_router.message(StateFilter(WithdrawStates.amount))
async def collect_amount(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or "").replace(",", ".").strip()
    try:
        amount = float(text)
    except ValueError:
        return await message.answer("Нужна сумма числом. Например: <code>100</code>", parse_mode=ParseMode.HTML)

    balance = await get_balance(message.from_user.id)
    if amount < WITHDRAW_MIN:
        return await message.answer(f"Минимальная сумма для обнала — {WITHDRAW_MIN:.0f} USDT.")
    if amount > balance:
        return await message.answer(f"Недостаточно баланса. Доступно: {balance:.2f} USDT.")

    data = await state.get_data()
    wallet = data["wallet"]
    req_id = await create_withdrawal_request(message.from_user.id, amount, wallet)
    await state.clear()

    admin_text = (
        "💸 <b>Новая заявка на обналичивание</b>\n\n"
        f"Заявка: <code>{req_id}</code>\n"
        f"Пользователь: <code>{message.from_user.id}</code> (@{message.from_user.username or 'без_username'})\n"
        f"Сумма: <b>{amount:.2f} USDT</b>\n"
        f"Кошелёк: <code>{wallet}</code>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Подтверждено", callback_data=f"withdraw_ok:{req_id}"),
                InlineKeyboardButton(text="❌ Отклонено", callback_data=f"withdraw_no:{req_id}"),
            ]
        ]
    )
    await bot.send_message(ADMIN_ID, admin_text, parse_mode=ParseMode.HTML, reply_markup=kb)
    await message.answer(
        "✅ Заявка отправлена админу. После решения админа бот пришлёт статус: подтверждено или отклонено.",
        reply_markup=main_menu_keyboard(),
    )


@bot_router.message(F.text.func(lambda t: t and t.lower().strip() in TRIGGER_WORDS))
async def trigger_pull(message: Message):
    await ensure_user(message)
    if await is_banned(message.from_user.id):
        return await message.reply("⛔ Ты заблокирован в боте.")

    remaining = await get_pull_remaining(message.from_user.id)
    if remaining > 0:
        return await message.reply(f"⏳ Подожди ещё {remaining} сек. перед следующим сообщением-карточкой.")

    card = await get_random_card()
    if not card:
        return await message.reply("Пока нет одобренных карточек. Сначала добавьте несколько через кнопку «Добавить сообщение»." )

    is_duplicate, reward = await award_card(message.from_user.id, card)
    await update_pull_timestamp(message.from_user.id)

    header = (
        f"🎴 <b>Тебе выпала карточка!</b>\n"
        f"Редкость: <b>{card.rarity}</b>\n"
        f"Username: <b>{card.person_username}</b>\n\n"
        f"💬 «{card.message_text}»"
    )
    if is_duplicate:
        header += f"\n\n💸 Дубликат! На баланс зачислено <b>{reward:.2f} USDT</b>."
    else:
        header += "\n\n✨ Новая карточка добавлена в профиль."

    if card.photo_file_id:
        await message.reply_photo(card.photo_file_id, caption=header, parse_mode=ParseMode.HTML)
    else:
        await message.reply(header, parse_mode=ParseMode.HTML)


@admin_router.message(Command("admin"))
async def admin_panel(message: Message):
    if message.from_user.id != ADMIN_ID:
        return await message.answer("Нет доступа.")
    stats = (
        "🛠 <b>Админ-панель</b>\n\n"
        f"Игроков: <b>{await users_count()}</b>\n"
        f"Одобренных карточек: <b>{await approved_cards_count()}</b>\n"
        f"Заявок на вывод в ожидании: <b>{await pending_requests_count()}</b>"
    )
    await message.answer(stats, parse_mode=ParseMode.HTML, reply_markup=admin_panel_keyboard())


@admin_router.callback_query(F.data == "admin:stats")
async def admin_stats(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    await callback.message.edit_text(
        "📊 <b>Статистика</b>\n\n"
        f"Игроков: <b>{await users_count()}</b>\n"
        f"Одобренных карточек: <b>{await approved_cards_count()}</b>\n"
        f"Заявок на вывод в ожидании: <b>{await pending_requests_count()}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_panel_keyboard(),
    )
    await callback.answer()


@admin_router.callback_query(F.data == "admin:ban")
async def admin_ban_prompt(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminBanStates.user_id)
    await callback.message.answer("Отправь ID пользователя для бана/разбана.\nФормат: <code>123456789</code>", parse_mode=ParseMode.HTML)
    await callback.answer()


@admin_router.message(StateFilter(AdminBanStates.user_id))
async def admin_ban_toggle(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        user_id = int((message.text or "").strip())
    except ValueError:
        return await message.answer("Нужен числовой ID.")

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (user_id,))
        async with db.execute("SELECT is_banned FROM users WHERE user_id = ?", (user_id,)) as cur:
            current = (await cur.fetchone())[0]
        new_value = 0 if current else 1
        await db.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (new_value, user_id))
        await db.commit()
    await state.clear()
    await message.answer(f"Готово. Пользователь <code>{user_id}</code> теперь {'забанен' if new_value else 'разбанен'}.", parse_mode=ParseMode.HTML)


@admin_router.callback_query(F.data == "admin:broadcast")
async def admin_broadcast_prompt(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    await state.set_state(AdminBroadcastStates.text)
    await callback.message.answer("Отправь текст глобального сообщения для всех игроков.")
    await callback.answer()


@admin_router.message(StateFilter(AdminBroadcastStates.text))
async def admin_broadcast_send(message: Message, state: FSMContext, bot: Bot):
    if message.from_user.id != ADMIN_ID:
        return
    text = (message.text or "").strip()
    if len(text) < 2:
        return await message.answer("Слишком короткий текст.")

    sent = 0
    failed = 0
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM users WHERE is_banned = 0") as cur:
            user_ids = [row[0] for row in await cur.fetchall()]
    for uid in user_ids:
        try:
            await bot.send_message(uid, f"📢 <b>Глобальное сообщение</b>\n\n{text}", parse_mode=ParseMode.HTML)
            sent += 1
        except Exception:
            failed += 1
    await state.clear()
    await message.answer(f"Рассылка завершена. Доставлено: {sent}, ошибок: {failed}.")


@admin_router.callback_query(F.data.startswith("approve_card:"))
async def admin_approve_card(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    card_id = int(callback.data.split(":", 1)[1])
    row = await get_card_by_id(card_id)
    if not row:
        return await callback.answer("Заявка не найдена", show_alert=True)
    await approve_card(card_id, callback.from_user.id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Карточка одобрена")
    await bot.send_message(row[5], f"✅ Твоя карточка #{card_id} прошла проверку и теперь может выпадать игрокам!")


@admin_router.callback_query(F.data.startswith("reject_card:"))
async def admin_reject_card(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    card_id = int(callback.data.split(":", 1)[1])
    row = await get_card_by_id(card_id)
    if not row:
        return await callback.answer("Заявка не найдена", show_alert=True)
    await reject_card(card_id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Карточка отклонена")
    await bot.send_message(row[5], f"❌ Твоя карточка #{card_id} была отклонена админом.")


@admin_router.callback_query(F.data.startswith("withdraw_ok:"))
async def admin_withdraw_ok(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    req_id = int(callback.data.split(":", 1)[1])
    result = await process_withdrawal(req_id, callback.from_user.id, True)
    if not result:
        return await callback.answer("Нельзя подтвердить заявку", show_alert=True)
    user_id, amount = result
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Заявка подтверждена")
    await bot.send_message(user_id, f"✅ Заявка на вывод #{req_id} подтверждена админом. Сумма: {amount:.2f} USDT.")


@admin_router.callback_query(F.data.startswith("withdraw_no:"))
async def admin_withdraw_no(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Нет доступа", show_alert=True)
    req_id = int(callback.data.split(":", 1)[1])
    result = await process_withdrawal(req_id, callback.from_user.id, False)
    if not result:
        return await callback.answer("Нельзя отклонить заявку", show_alert=True)
    user_id, amount = result
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Заявка отклонена")
    await bot.send_message(user_id, f"❌ Заявка на вывод #{req_id} отклонена админом. Сумма: {amount:.2f} USDT.")


async def main():
    logging.basicConfig(level=logging.INFO)
    if TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Укажи BOT_TOKEN в переменных окружения перед запуском.")

    await init_db()

    bot = Bot(TOKEN, parse_mode=ParseMode.HTML)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)
    dp.include_router(bot_router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
PY

cat > requirements.txt <<'REQ'
aiogram>=3.27.0,<4.0.0
aiosqlite>=0.20.0,<1.0.0
REQ

cat > .env.example <<'ENV'
BOT_TOKEN=123456:YOUR_TELEGRAM_BOT_TOKEN
ADMIN_ID=6991875
DB_PATH=bot.db
PULL_COOLDOWN_SECONDS=30
ENV

cat > README.md <<'MD'
# Telegram Cards Bot

Бот-карточки сообщений для Telegram на `aiogram 3` и `SQLite`.

## Что умеет

- Получение карточки по словам: `сооб`, `сообщение`, `рандом`, `рандом сообщение`
- Добавление новой карточки через кнопку **«Добавить сообщение»**
- Модерация админом `6991875`: подтверждение/отклонение заявок
- Профиль игрока: имя, username, все карточки, баланс USDT, кошелёк
- Фото в карточках
- Повторки превращаются в USDT
- Вывод USDT через заявку на админа
- Админ-панель `/admin`: бан/разбан, глобальная рассылка, статистика

## Логика дубликатов

Если выпадает карточка, которая уже есть у игрока, бот не теряет выпадение, а:

- увеличивает счётчик копий этой карточки;
- начисляет USDT в зависимости от редкости.

Текущие награды в коде:

- Обычная — `0.20 USDT`
- Средняя — `0.35 USDT`
- Нормальная — `0.50 USDT`
- Эпическая — `1.00 USDT`
- Мифическая — `2.50 USDT`
- Легендарная — `5.00 USDT`

Минимум на вывод: `100 USDT`.

## Установка

```bash
python -m venv .venv
source .venv/bin/activate  # Linux/macOS
# .venv\Scripts\activate   # Windows
pip install -r requirements.txt