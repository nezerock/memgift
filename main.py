import asyncio
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = 5976282183

MAX_PHOTOS = 2
MAX_DESCRIPTION_LENGTH = 1020
MAX_COMMENT_LENGTH = 1000
MAX_HISTORY_RECORDS = 3
PHOTO_COLLECTION_DELAY = 1.2

DATABASE_PATH = Path(
    os.getenv(
        "BOT_DATABASE_PATH",
        str(Path(__file__).with_name("reports.sqlite3")),
    )
)

TOPICS = (
    "Баг в маркете",
    "Баг с покупкой подарка",
    "Баг с профилем",
    "Баг с интерфейсом",
    "Другое",
)

STATUS_LABELS = {
    "pending": "На рассмотрении",
    "approved": "Одобрена",
    "rejected": "Отклонена",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bug_report_bot")
router = Router()


@dataclass
class Report:
    topic: Optional[str] = None
    description: Optional[str] = None
    photos: list[str] = field(default_factory=list)
    mode: Optional[str] = None
    pending_photo_ids: list[str] = field(default_factory=list)
    ignored_photo_count: int = 0


@dataclass
class AdminComment:
    report_id: int
    decision: str
    report_message_id: int
    prompt_message_id: int


# Заполняемые формы хранятся в памяти, пока бот работает.
reports: dict[int, Report] = {}
photo_tasks: dict[int, asyncio.Task] = {}
admin_comments: dict[int, AdminComment] = {}
bot_username: Optional[str] = None


# ---------------------------------------------------------------------------
# База данных
# ---------------------------------------------------------------------------

def init_database() -> None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                username TEXT,
                topic TEXT NOT NULL,
                description TEXT NOT NULL,
                photos_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending',
                admin_comment TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_reports_user_id
            ON reports(user_id, id DESC)
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS user_menus (
                user_id INTEGER PRIMARY KEY,
                message_id INTEGER NOT NULL
            )
            """
        )


def get_menu_message_id(user_id: int) -> Optional[int]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        row = connection.execute(
            "SELECT message_id FROM user_menus WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    return int(row[0]) if row else None


def save_menu_message_id(user_id: int, message_id: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            INSERT INTO user_menus(user_id, message_id)
            VALUES(?, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET message_id = excluded.message_id
            """,
            (user_id, message_id),
        )


def add_report(
    user_id: int,
    user_name: str,
    username: Optional[str],
    report: Report,
) -> int:
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with sqlite3.connect(DATABASE_PATH) as connection:
        cursor = connection.execute(
            """
            INSERT INTO reports(
                user_id,
                user_name,
                username,
                topic,
                description,
                photos_json,
                created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                user_name,
                username,
                report.topic,
                report.description,
                json.dumps(report.photos),
                created_at,
            ),
        )
        report_id = int(cursor.lastrowid)

        # В базе остаются только три самые новые заявки пользователя.
        connection.execute(
            """
            DELETE FROM reports
            WHERE user_id = ?
              AND id NOT IN (
                  SELECT id
                  FROM reports
                  WHERE user_id = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
            """,
            (user_id, user_id, MAX_HISTORY_RECORDS),
        )

    return report_id


def get_report(report_id: int) -> Optional[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM reports WHERE id = ?",
            (report_id,),
        ).fetchone()

    if row is None:
        return None

    result = dict(row)
    result["photos"] = json.loads(result.pop("photos_json"))
    return result


def get_user_reports(user_id: int) -> list[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT *
            FROM reports
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, MAX_HISTORY_RECORDS),
        ).fetchall()

    result = []
    for row in rows:
        item = dict(row)
        item["photos"] = json.loads(item.pop("photos_json"))
        result.append(item)

    return result


def set_decision(
    report_id: int,
    decision: str,
    comment: Optional[str],
) -> None:
    decided_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            UPDATE reports
            SET status = ?,
                admin_comment = ?,
                decided_at = ?
            WHERE id = ?
            """,
            (decision, comment, decided_at, report_id),
        )


# ---------------------------------------------------------------------------
# Клавиатуры и тексты
# ---------------------------------------------------------------------------

def form_text(report: Report, notice: Optional[str] = None) -> str:
    topic_mark = "✅" if report.topic else "⬜️"
    description_mark = "✅" if report.description else "⬜️"
    photo_mark = "✅" if report.photos else "➖"

    text = (
        "Заполните поля для отправки бага. Поля со * обязательны.\n"
        "Для отправки пункта нажмите на кнопку ниже.\n\n"
        f"{topic_mark} Тема репорта*\n"
        f"{description_mark} Описание бага* "
        f"({len(report.description or '')}/{MAX_DESCRIPTION_LENGTH})\n"
        f"{photo_mark} Изображения (необязательно): "
        f"{len(report.photos)}/{MAX_PHOTOS}"
    )

    if notice:
        text += f"\n\n{notice}"

    return text


def form_keyboard(report: Report) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=("✅ " if report.topic else "⬜️ ") + "Тема репорта*",
                callback_data="topic_menu",
            )
        ],
        [
            InlineKeyboardButton(
                text=("✅ " if report.description else "⬜️ ")
                + "Описание бага*",
                callback_data="description",
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "✅ Прикрепить изображение"
                    if report.photos
                    else "➖ Прикрепить изображение (необязательно)"
                ),
                callback_data="photos",
            )
        ],
    ]

    if report.topic and report.description:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Отправить баг",
                    callback_data="submit",
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отправить баг",
                    callback_data="home:report",
                )
            ],
            [
                InlineKeyboardButton(
                    text="История заявок",
                    callback_data="home:history",
                )
            ],
        ]
    )


def home_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Главное меню",
                    callback_data="home:menu",
                )
            ]
        ]
    )


def topic_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=topic,
                callback_data=f"topic:{index}",
            )
        ]
        for index, topic in enumerate(TOPICS)
    ]
    rows.append(
        [InlineKeyboardButton(text="Назад", callback_data="form")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Назад", callback_data="form")]
        ]
    )


def admin_review_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Одобрить",
                    callback_data=f"admin:review:approved:{report_id}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"admin:review:rejected:{report_id}",
                ),
            ]
        ]
    )


def admin_comment_keyboard(
    report_id: int,
    decision: str,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Добавить комментарий",
                    callback_data=f"admin:comment:{decision}:{report_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Без комментария",
                    callback_data=f"admin:no_comment:{decision}:{report_id}",
                )
            ],
        ]
    )


def admin_cancel_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Отменить",
                    callback_data=f"admin:cancel_comment:{report_id}",
                )
            ]
        ]
    )


# ---------------------------------------------------------------------------
# Одно меню пользователя: редактируем сообщение вместо создания копий
# ---------------------------------------------------------------------------

async def show_user_screen(
    bot: Bot,
    user_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
    parse_mode: Optional[str] = None,
) -> int:
    old_message_id = get_menu_message_id(user_id)

    if old_message_id:
        try:
            await bot.edit_message_text(
                text,
                chat_id=user_id,
                message_id=old_message_id,
                reply_markup=keyboard,
                parse_mode=parse_mode,
            )
            return old_message_id
        except TelegramBadRequest as error:
            if "message is not modified" in str(error).lower():
                return old_message_id

            try:
                await bot.delete_message(user_id, old_message_id)
            except Exception:
                pass

    message = await bot.send_message(
        user_id,
        text,
        reply_markup=keyboard,
        parse_mode=parse_mode,
    )
    save_menu_message_id(user_id, message.message_id)
    return message.message_id


async def show_form(
    bot: Bot,
    user_id: int,
    report: Report,
    notice: Optional[str] = None,
) -> None:
    await show_user_screen(
        bot,
        user_id,
        form_text(report, notice),
        form_keyboard(report),
    )


async def cancel_photo_task(user_id: int) -> None:
    task = photo_tasks.pop(user_id, None)

    if task and not task.done():
        task.cancel()


# ---------------------------------------------------------------------------
# Фотографии
# ---------------------------------------------------------------------------

async def collect_photos_later(
    bot: Bot,
    user_id: int,
    report: Report,
) -> None:
    try:
        await asyncio.sleep(PHOTO_COLLECTION_DELAY)

        if reports.get(user_id) is not report or report.mode != "photos":
            return

        available_slots = MAX_PHOTOS - len(report.photos)
        report.photos.extend(report.pending_photo_ids[:available_slots])

        had_overflow = report.ignored_photo_count > 0
        report.pending_photo_ids.clear()
        report.ignored_photo_count = 0
        report.mode = None

        if report.photos:
            notice = "Изображения прикреплены."
        else:
            notice = "Изображение не получено."

        if had_overflow:
            notice += f" Можно прикрепить не больше {MAX_PHOTOS}."

        await show_form(bot, user_id, report, notice)

    except asyncio.CancelledError:
        return
    finally:
        if photo_tasks.get(user_id) is asyncio.current_task():
            photo_tasks.pop(user_id, None)


# ---------------------------------------------------------------------------
# Сообщение администратору: заявка целиком в одном сообщении
# ---------------------------------------------------------------------------

def build_admin_caption(report_id: int, data: dict) -> str:
    username = f"@{data['username']}" if data.get("username") else "не указан"

    return (
        f"Новый баг-репорт #{report_id}\n"
        f"От: {data['user_name']} ({username})\n"
        f"ID: {data['user_id']}\n"
        f"Тема: {data['topic']}\n"
        f"Описание:\n{data['description']}"
    )


def max_description_for_photo(
    report_id: int,
    data: dict,
) -> int:
    caption_without_description = build_admin_caption(
        report_id,
        {**data, "description": ""},
    )
    return max(0, 1024 - len(caption_without_description))


async def send_report_to_admin(
    bot: Bot,
    report_id: int,
    data: dict,
) -> None:
    caption = build_admin_caption(report_id, data)
    photos = data.get("photos") or []

    if photos:
        # Фото, тема, описание, автор и кнопки — одно сообщение.
        # Дополнительное фото отправить в это же сообщение Telegram не позволяет.
        await bot.send_photo(
            OWNER_ID,
            photos[0],
            caption=caption,
            reply_markup=admin_review_keyboard(report_id),
        )
    else:
        await bot.send_message(
            OWNER_ID,
            caption,
            reply_markup=admin_review_keyboard(report_id),
        )


async def edit_admin_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: Optional[InlineKeyboardMarkup],
) -> None:
    try:
        # Для сообщения с фотографией меняем подпись.
        await bot.edit_message_caption(
            chat_id=chat_id,
            message_id=message_id,
            caption=text,
            reply_markup=keyboard,
        )
    except TelegramBadRequest as error:
        error_text = str(error).lower()

        if (
            "there is no caption" in error_text
            or "message can't be edited" in error_text
        ):
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=keyboard,
            )
        elif "message is not modified" not in error_text:
            raise


def decision_text(
    report_id: int,
    decision: str,
    comment: Optional[str] = None,
) -> str:
    text = (
        f"Репорт #{report_id} — "
        f"{STATUS_LABELS[decision].lower()}."
    )

    if comment:
        text += f"\nКомментарий: {comment}"

    return text


# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------

@router.message(CommandStart())
async def start_command(
    message: Message,
    bot: Bot,
    command: CommandObject,
) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id
    await cancel_photo_task(user_id)
    reports.pop(user_id, None)

    if command.args and command.args.strip().lower() in {"report", "bug"}:
        report = Report()
        reports[user_id] = report
        await show_form(bot, user_id, report)
        return

    await show_user_screen(
        bot,
        user_id,
        "Главное меню. Выберите действие:",
        home_keyboard(),
    )


@router.message(Command("bug"))
async def bug_command(
    message: Message,
    bot: Bot,
) -> None:
    if not message.from_user:
        return

    if message.chat.type == "private":
        user_id = message.from_user.id
        await cancel_photo_task(user_id)

        report = Report()
        reports[user_id] = report
        await show_form(bot, user_id, report)
        return

    if message.chat.type in {"group", "supergroup"}:
        if not bot_username:
            await message.reply("Не удалось открыть форму. Попробуйте позже.")
            return

        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="сюда",
                        url=f"https://t.me/{bot_username}?start=report",
                    )
                ]
            ]
        )
        await message.reply(
            "Если вы хотите зарепортить баг, нажмите сюда.",
            reply_markup=keyboard,
        )


@router.message(Command("cancel"))
async def cancel_command(
    message: Message,
    bot: Bot,
) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id

    if user_id == OWNER_ID and user_id in admin_comments:
        pending = admin_comments.pop(user_id)

        try:
            await bot.edit_message_text(
                "Добавление комментария отменено.",
                chat_id=OWNER_ID,
                message_id=pending.prompt_message_id,
            )
        except TelegramBadRequest:
            pass

        return

    await cancel_photo_task(user_id)
    reports.pop(user_id, None)

    await show_user_screen(
        bot,
        user_id,
        "Главное меню. Выберите действие:",
        home_keyboard(),
    )


# ---------------------------------------------------------------------------
# Кнопки пользовательского меню
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("home:"))
async def home_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    if callback.message is None or callback.message.chat.type != "private":
        await callback.answer()
        return

    user_id = callback.from_user.id
    action = callback.data.split(":", 1)[1]
    await cancel_photo_task(user_id)

    if action == "menu":
        reports.pop(user_id, None)
        await show_user_screen(
            bot,
            user_id,
            "Главное меню. Выберите действие:",
            home_keyboard(),
        )

    elif action == "report":
        report = Report()
        reports[user_id] = report
        await show_form(bot, user_id, report)

    elif action == "history":
        items = get_user_reports(user_id)

        if not items:
            text = "История заявок пока пуста."
        else:
            chunks = ["<b>Последние заявки</b>"]

            for item in items:
                status = STATUS_LABELS.get(
                    item["status"],
                    item["status"],
                )
                chunk = (
                    f"\n\n<b>#{item['id']} · {item['created_at']}</b>\n"
                    f"Тема: {item['topic']}\n"
                    f"Статус: {status}\n"
                    f"Описание: {item['description'][:500]}"
                )

                if item.get("admin_comment"):
                    chunk += (
                        "\nКомментарий администратора: "
                        f"{item['admin_comment']}"
                    )

                chunks.append(chunk)

            text = "".join(chunks)

        # Пользовательский текст экранируется перед HTML-разметкой.
        safe_text = text
        if items:
            safe_chunks = ["<b>Последние заявки</b>"]
            for item in items:
                status = STATUS_LABELS.get(
                    item["status"],
                    item["status"],
                )
                chunk = (
                    f"\n\n<b>#{item['id']} · "
                    f"{html_escape(item['created_at'])}</b>\n"
                    f"Тема: {html_escape(item['topic'])}\n"
                    f"Статус: {html_escape(status)}\n"
                    f"Описание: "
                    f"{html_escape(item['description'][:500])}"
                )

                if item.get("admin_comment"):
                    chunk += (
                        "\nКомментарий администратора: "
                        f"{html_escape(item['admin_comment'])}"
                    )

                safe_chunks.append(chunk)

            safe_text = "".join(safe_chunks)

        await show_user_screen(
            bot,
            user_id,
            safe_text,
            home_back_keyboard(),
            parse_mode="HTML" if items else None,
        )

    await callback.answer()


@router.callback_query(F.data == "topic_menu")
async def topic_menu_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    report = reports.get(callback.from_user.id)

    if report:
        report.mode = None
        await show_user_screen(
            bot,
            callback.from_user.id,
            "Выберите тему репорта:",
            topic_keyboard(),
        )

    await callback.answer()


@router.callback_query(F.data.startswith("topic:"))
async def topic_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    report = reports.get(callback.from_user.id)

    if report:
        try:
            topic_index = int(callback.data.split(":", 1)[1])
            report.topic = TOPICS[topic_index]
        except (ValueError, IndexError):
            await callback.answer("Неизвестная тема", show_alert=True)
            return

        report.mode = None
        await show_form(bot, callback.from_user.id, report)

    await callback.answer()


@router.callback_query(F.data == "form")
async def form_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    report = reports.get(callback.from_user.id)

    if report:
        report.mode = None
        await show_form(bot, callback.from_user.id, report)

    await callback.answer()


@router.callback_query(F.data == "description")
async def description_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    report = reports.get(callback.from_user.id)

    if report:
        report.mode = "description"
        await show_user_screen(
            bot,
            callback.from_user.id,
            f"Опишите баг одним сообщением. Максимум — "
            f"{MAX_DESCRIPTION_LENGTH} символов.\n"
            "Если к заявке добавлено фото, допустимый лимит будет ниже, "
            "чтобы всё поместилось в одно сообщение администратору.",
            back_keyboard(),
        )

    await callback.answer()


@router.callback_query(F.data == "photos")
async def photos_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    report = reports.get(callback.from_user.id)

    if report:
        report.mode = "photos"
        report.pending_photo_ids.clear()
        report.ignored_photo_count = 0

        await show_user_screen(
            bot,
            callback.from_user.id,
            f"Отправьте до {MAX_PHOTOS} изображений. "
            "Можно отправить их альбомом или отдельными сообщениями.\n"
            "После отправки бот вернёт вас к форме.",
            back_keyboard(),
        )

    await callback.answer()


@router.callback_query(F.data == "submit")
async def submit_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    report = reports.get(user_id)

    if not report or not report.topic or not report.description:
        await callback.answer(
            "Сначала заполните тему и описание",
            show_alert=True,
        )
        return

    # Дожидаемся уже полученных фото и включаем их в заявку.
    await cancel_photo_task(user_id)
    available_slots = MAX_PHOTOS - len(report.photos)
    report.photos.extend(report.pending_photo_ids[:available_slots])

    user_data = {
        "user_id": user_id,
        "user_name": callback.from_user.full_name,
        "username": callback.from_user.username,
        "topic": report.topic,
        "description": "",
    }

    if report.photos:
        # Берём ID с большим числом цифр, чтобы запас длины был безопасным.
        allowed_description_length = max_description_for_photo(
            999999999999,
            user_data,
        )
    else:
        allowed_description_length = MAX_DESCRIPTION_LENGTH

    description_length = len(report.description)

    if description_length > allowed_description_length:
        excess = description_length - allowed_description_length
        await show_form(
            bot,
            user_id,
            report,
            (
                f"Описание превышает лимит на {excess} символов. "
                f"Максимум для этой заявки: "
                f"{allowed_description_length} символов. "
                "Сократите описание и отправьте его заново."
            ),
        )
        await callback.answer(
            f"Превышение лимита: {excess} символов",
            show_alert=True,
        )
        return

    report_id = add_report(
        user_id,
        callback.from_user.full_name,
        callback.from_user.username,
        report,
    )
    data = get_report(report_id)

    try:
        await send_report_to_admin(bot, report_id, data)
    except (TelegramForbiddenError, TelegramBadRequest):
        logger.exception(
            "Не удалось отправить заявку #%s администратору",
            report_id,
        )
        await show_form(
            bot,
            user_id,
            report,
            "Не удалось доставить заявку администратору. "
            "Попробуйте отправить её позже.",
        )
        await callback.answer("Не удалось отправить заявку", show_alert=True)
        return

    await show_user_screen(
        bot,
        user_id,
        f"Баг-репорт отправлен администратору. Номер заявки: #{report_id}.",
        home_back_keyboard(),
    )
    reports.pop(user_id, None)
    await callback.answer("Заявка отправлена")


# ---------------------------------------------------------------------------
# Сообщения пользователя: описание и фотографии
# ---------------------------------------------------------------------------

@router.message(F.photo)
async def photo_message(
    message: Message,
    bot: Bot,
) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id
    report = reports.get(user_id)

    if not report or report.mode != "photos":
        return

    current_count = len(report.photos) + len(report.pending_photo_ids)

    if current_count < MAX_PHOTOS:
        report.pending_photo_ids.append(message.photo[-1].file_id)
    else:
        report.ignored_photo_count += 1

    await cancel_photo_task(user_id)
    photo_tasks[user_id] = asyncio.create_task(
        collect_photos_later(bot, user_id, report)
    )


@router.message(
    F.chat.type == "private",
    F.text,
    ~F.text.startswith("/"),
)
async def private_text_message(
    message: Message,
    bot: Bot,
) -> None:
    if not message.from_user:
        return

    user_id = message.from_user.id

    # Текст администратора — комментарий к заявке.
    pending_comment = admin_comments.get(user_id)
    if user_id == OWNER_ID and pending_comment:
        comment = message.text.strip()

        if not comment:
            await message.reply("Комментарий не может быть пустым.")
            return

        comment = comment[:MAX_COMMENT_LENGTH]
        set_decision(
            pending_comment.report_id,
            pending_comment.decision,
            comment,
        )

        data = get_report(pending_comment.report_id)
        if data:
            await edit_admin_message(
                bot,
                OWNER_ID,
                pending_comment.report_message_id,
                decision_text(
                    pending_comment.report_id,
                    pending_comment.decision,
                    comment,
                ),
                None,
            )

            try:
                await bot.send_message(
                    data["user_id"],
                    (
                        f"Ваша заявка #{pending_comment.report_id}: "
                        f"{STATUS_LABELS[pending_comment.decision].lower()}.\n"
                        f"Комментарий администратора: {comment}"
                    ),
                )
            except TelegramForbiddenError:
                pass

        try:
            await bot.edit_message_text(
                "Комментарий сохранён.",
                chat_id=OWNER_ID,
                message_id=pending_comment.prompt_message_id,
            )
        except TelegramBadRequest:
            pass

        admin_comments.pop(user_id, None)
        return

    report = reports.get(user_id)
    if not report:
        return

    if report.mode == "description":
        description = message.text.strip()

        if not description:
            await message.reply("Описание не может быть пустым.")
            return

        description_length = len(description)

        if description_length > MAX_DESCRIPTION_LENGTH:
            excess = description_length - MAX_DESCRIPTION_LENGTH
            await message.reply(
                f"Описание превышает лимит на {excess} символов. "
                f"Максимум — {MAX_DESCRIPTION_LENGTH}. "
                "Сократите текст и отправьте его ещё раз."
            )
            return

        report.description = description
        report.mode = None
        await show_form(bot, user_id, report)

    elif report.mode == "photos":
        await message.reply(
            "Прикрепите изображение сообщением или нажмите «Назад»."
        )


@router.message(F.chat.type == "private")
async def private_other_message(message: Message) -> None:
    if (
        message.from_user
        and message.from_user.id == OWNER_ID
        and message.from_user.id in admin_comments
    ):
        await message.reply(
            "Отправьте комментарий текстовым сообщением "
            "или нажмите «Отменить»."
        )


# ---------------------------------------------------------------------------
# Кнопки администратора
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin:"))
async def admin_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    if (
        callback.from_user.id != OWNER_ID
        or callback.message is None
        or callback.message.chat.type != "private"
    ):
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1]

    if action == "review" and len(parts) == 4:
        decision = parts[2]
        report_id = int(parts[3])
        data = get_report(report_id)

        if not data or data["status"] != "pending":
            await callback.answer(
                "Заявка уже обработана или удалена из истории",
                show_alert=True,
            )
            return

        await edit_admin_message(
            bot,
            callback.message.chat.id,
            callback.message.message_id,
            decision_text(report_id, decision),
            admin_comment_keyboard(report_id, decision),
        )
        await callback.answer("Выберите, добавить комментарий или нет")

    elif action in {"comment", "no_comment"} and len(parts) == 4:
        decision = parts[2]
        report_id = int(parts[3])
        data = get_report(report_id)

        if not data:
            await callback.answer(
                "Заявка уже удалена из истории",
                show_alert=True,
            )
            return

        if action == "comment":
            if OWNER_ID in admin_comments:
                await callback.answer(
                    "Сначала завершите или отмените текущий комментарий",
                    show_alert=True,
                )
                return

            prompt = await bot.send_message(
                OWNER_ID,
                f"Напишите комментарий к заявке #{report_id}:",
                reply_markup=admin_cancel_keyboard(report_id),
            )
            admin_comments[OWNER_ID] = AdminComment(
                report_id=report_id,
                decision=decision,
                report_message_id=callback.message.message_id,
                prompt_message_id=prompt.message_id,
            )
            await callback.answer("Ожидаю текст комментария")

        else:
            set_decision(report_id, decision, None)

            await edit_admin_message(
                bot,
                callback.message.chat.id,
                callback.message.message_id,
                decision_text(report_id, decision),
                None,
            )

            try:
                await bot.send_message(
                    data["user_id"],
                    (
                        f"Ваша заявка #{report_id}: "
                        f"{STATUS_LABELS[decision].lower()}."
                    ),
                )
            except TelegramForbiddenError:
                pass

            await callback.answer("Решение сохранено")

    elif action == "cancel_comment" and len(parts) == 3:
        report_id = int(parts[2])
        pending = admin_comments.get(OWNER_ID)

        if pending and pending.report_id == report_id:
            admin_comments.pop(OWNER_ID, None)

            try:
                await bot.edit_message_text(
                    "Добавление комментария отменено.",
                    chat_id=OWNER_ID,
                    message_id=pending.prompt_message_id,
                )
            except TelegramBadRequest:
                pass

            await callback.answer("Отменено")
        else:
            await callback.answer("Нет активного комментария")

    else:
        await callback.answer()


def html_escape(value: str) -> str:
    import html

    return html.escape(value)


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------

async def main() -> None:
    global bot_username

    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN. Добавьте переменную BOT_TOKEN "
            "в настройках хостинга."
        )

    init_database()

    bot = Bot(BOT_TOKEN)
    identity = await bot.get_me()
    bot_username = identity.username

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="bug", description="Отправить баг-репорт"),
        ],
        scope=BotCommandScopeAllPrivateChats(),
    )
    await bot.set_my_commands(
        [
            BotCommand(command="bug", description="Сообщить о баге"),
        ],
        scope=BotCommandScopeAllGroupChats(),
    )

    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    logger.info("Бот запущен: @%s", bot_username)

    try:
        await dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
