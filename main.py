import asyncio
import copy
import html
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
    InputMediaPhoto,
    Message,
)
from dotenv import load_dotenv


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {5976282183, 750545571}

MAX_PHOTOS = 2
MAX_DESCRIPTION_LENGTH = 1000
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


# Активные формы и таймеры загрузки фотографий.
reports: dict[int, Report] = {}
photo_tasks: dict[int, asyncio.Task] = {}
admin_comments: dict[int, AdminComment] = {}
pending_bug_reset: set[int] = set()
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
            CREATE TABLE IF NOT EXISTS drafts (
                user_id INTEGER PRIMARY KEY,
                draft_json TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS menu_messages (
                user_id INTEGER NOT NULL,
                menu_kind TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY(user_id, menu_kind, message_id)
            )
            """
        )


def save_draft(user_id: int, report: Report) -> None:
    draft_json = json.dumps(
        {
            "topic": report.topic,
            "description": report.description,
            "photos": report.photos,
            "mode": report.mode,
            "pending_photo_ids": report.pending_photo_ids,
            "ignored_photo_count": report.ignored_photo_count,
        },
        ensure_ascii=False,
    )

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            INSERT INTO drafts(user_id, draft_json)
            VALUES(?, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET draft_json = excluded.draft_json
            """,
            (user_id, draft_json),
        )


def load_draft(user_id: int) -> Optional[Report]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        row = connection.execute(
            "SELECT draft_json FROM drafts WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    if not row:
        return None

    try:
        data = json.loads(row[0])
        return Report(
            topic=data.get("topic"),
            description=data.get("description"),
            photos=data.get("photos", []),
            mode=data.get("mode"),
            pending_photo_ids=data.get("pending_photo_ids", []),
            ignored_photo_count=data.get("ignored_photo_count", 0),
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.exception(
            "Не удалось загрузить черновик пользователя %s",
            user_id,
        )
        return None


def get_active_report(user_id: int) -> Optional[Report]:
    report = reports.get(user_id)

    if report is None:
        report = load_draft(user_id)
        if report is not None:
            reports[user_id] = report

    return report


def delete_draft(user_id: int) -> None:
    reports.pop(user_id, None)

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            "DELETE FROM drafts WHERE user_id = ?",
            (user_id,),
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

        # Оставляем только три последние заявки пользователя.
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


def menu_ids(user_id: int, menu_kind: str) -> list[int]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        rows = connection.execute(
            """
            SELECT message_id
            FROM menu_messages
            WHERE user_id = ? AND menu_kind = ?
            """,
            (user_id, menu_kind),
        ).fetchall()

    return [int(row[0]) for row in rows]


def track_menu(user_id: int, menu_kind: str, message_id: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO menu_messages(
                user_id,
                menu_kind,
                message_id
            )
            VALUES(?, ?, ?)
            """,
            (user_id, menu_kind, message_id),
        )


def untrack_menu(user_id: int, menu_kind: str, message_id: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """
            DELETE FROM menu_messages
            WHERE user_id = ?
              AND menu_kind = ?
              AND message_id = ?
            """,
            (user_id, menu_kind, message_id),
        )


async def delete_menus(
    bot: Bot,
    user_id: int,
    menu_kind: str,
    keep_message_id: Optional[int] = None,
) -> None:
    for message_id in menu_ids(user_id, menu_kind):
        if message_id == keep_message_id:
            continue

        try:
            await bot.delete_message(user_id, message_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass

        untrack_menu(user_id, menu_kind, message_id)


async def send_menu(
    bot: Bot,
    user_id: int,
    menu_kind: str,
    text: str,
    keyboard: InlineKeyboardMarkup,
    parse_mode: Optional[str] = None,
) -> Message:
    # Сначала отправляется новое меню, затем удаляются старые меню этого типа.
    message = await bot.send_message(
        user_id,
        text,
        reply_markup=keyboard,
        parse_mode=parse_mode,
    )
    track_menu(user_id, menu_kind, message.message_id)
    await delete_menus(
        bot,
        user_id,
        menu_kind,
        keep_message_id=message.message_id,
    )
    return message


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


def bug_reset_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Ок, начать заново",
                    callback_data="bugreset:new",
                )
            ],
            [
                InlineKeyboardButton(
                    text="Удалить старое и перенести заполненное",
                    callback_data="bugreset:transfer",
                )
            ],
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
# Меню репорта и сбор изображений
# ---------------------------------------------------------------------------

async def show_report_screen(
    bot: Bot,
    user_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
) -> None:
    await send_menu(
        bot,
        user_id,
        "report",
        text,
        keyboard,
    )


async def show_form(
    bot: Bot,
    user_id: int,
    report: Report,
    notice: Optional[str] = None,
) -> None:
    save_draft(user_id, report)
    await show_report_screen(
        bot,
        user_id,
        form_text(report, notice),
        form_keyboard(report),
    )


async def cancel_photo_task(user_id: int) -> None:
    task = photo_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


async def collect_photos_later(
    bot: Bot,
    user_id: int,
    report: Report,
) -> None:
    try:
        await asyncio.sleep(PHOTO_COLLECTION_DELAY)

        if get_active_report(user_id) is not report or report.mode != "photos":
            return

        available_slots = MAX_PHOTOS - len(report.photos)
        report.photos.extend(report.pending_photo_ids[:available_slots])

        had_overflow = report.ignored_photo_count > 0
        report.pending_photo_ids.clear()
        report.ignored_photo_count = 0
        report.mode = None
        save_draft(user_id, report)

        notice = (
            "Изображения прикреплены."
            if report.photos
            else "Изображение не получено."
        )
        if had_overflow:
            notice += f" Можно прикрепить не больше {MAX_PHOTOS}."

        await show_form(bot, user_id, report, notice)

    except asyncio.CancelledError:
        return
    finally:
        if photo_tasks.get(user_id) is asyncio.current_task():
            photo_tasks.pop(user_id, None)


# ---------------------------------------------------------------------------
# Сообщение заявки администратору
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


def max_description_for_photo(data: dict) -> int:
    caption_without_description = build_admin_caption(
        999999999999,
        {**data, "description": ""},
    )
    return max(0, 1024 - len(caption_without_description))


async def send_report_to_admins(
    bot: Bot,
    report_id: int,
    data: dict,
) -> int:
    caption = build_admin_caption(report_id, data)
    photos = data.get("photos") or []
    delivered = 0

    for admin_id in ADMIN_IDS:
        try:
            if len(photos) >= 2:
                # Telegram показывает пару фото как альбом.
                # Кнопки прикрепляются к первому фото альбома.
                media = [
                    InputMediaPhoto(
                        media=photos[0],
                        caption=caption,
                    ),
                    InputMediaPhoto(media=photos[1]),
                ]
                messages = await bot.send_media_group(admin_id, media)
                await bot.edit_message_reply_markup(
                    chat_id=admin_id,
                    message_id=messages[0].message_id,
                    reply_markup=admin_review_keyboard(report_id),
                )

            elif len(photos) == 1:
                await bot.send_photo(
                    admin_id,
                    photos[0],
                    caption=caption,
                    reply_markup=admin_review_keyboard(report_id),
                )

            else:
                await bot.send_message(
                    admin_id,
                    caption,
                    reply_markup=admin_review_keyboard(report_id),
                )

            delivered += 1

        except TelegramForbiddenError:
            logger.warning(
                "Администратор %s не открыл личный чат с ботом",
                admin_id,
            )
        except TelegramBadRequest:
            logger.exception(
                "Не удалось отправить заявку #%s администратору %s",
                report_id,
                admin_id,
            )

    return delivered


async def edit_admin_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    keyboard: Optional[InlineKeyboardMarkup],
) -> None:
    try:
        await bot.edit_message_caption(
            chat_id=chat_id,
            message_id=message_id,
            caption=text,
            reply_markup=keyboard,
        )
    except TelegramBadRequest as error:
        error_text = str(error).lower()

        if "caption" in error_text and "too long" not in error_text:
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
# Создание новой формы и команды
# ---------------------------------------------------------------------------

async def start_new_bug_form(
    bot: Bot,
    user_id: int,
    preserve_existing: bool,
) -> None:
    old_report = get_active_report(user_id)

    if preserve_existing and old_report:
        new_report = copy.deepcopy(old_report)

        # Фото, полученные прямо перед нажатием, тоже переносим.
        collected_photos = (
            new_report.photos + new_report.pending_photo_ids
        )[:MAX_PHOTOS]
        new_report.photos = collected_photos
        new_report.pending_photo_ids.clear()
        new_report.ignored_photo_count = 0
        new_report.mode = None
    else:
        new_report = Report()

    reports[user_id] = new_report
    save_draft(user_id, new_report)
    pending_bug_reset.discard(user_id)

    await show_form(bot, user_id, new_report)


async def open_bug_flow(
    bot: Bot,
    user_id: int,
) -> None:
    await cancel_photo_task(user_id)

    saved_report = get_active_report(user_id)
    has_previous_menu = bool(menu_ids(user_id, "report"))
    has_saved_data = bool(
        saved_report
        and (
            saved_report.topic
            or saved_report.description
            or saved_report.photos
            or saved_report.pending_photo_ids
        )
    )

    if has_previous_menu or has_saved_data:
        pending_bug_reset.add(user_id)
        await send_menu(
            bot,
            user_id,
            "bug_prompt",
            (
                "Внимание, вы создали новое меню отправки багов. "
                "Старое меню будет удалено.\n"
                "Выберите, что сделать с заполненными полями."
            ),
            bug_reset_keyboard(),
        )
        return

    await start_new_bug_form(
        bot,
        user_id,
        preserve_existing=False,
    )


@router.message(CommandStart())
async def start_command(
    message: Message,
    bot: Bot,
    command: CommandObject,
) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id

    if command.args and command.args.strip().lower() in {"report", "bug"}:
        await open_bug_flow(bot, user_id)
        return

    # Черновик сохраняем: пользователь сможет перенести его через /bug.
    await cancel_photo_task(user_id)
    await send_menu(
        bot,
        user_id,
        "home",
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
        return

    if message.chat.type == "private":
        await open_bug_flow(bot, message.from_user.id)


@router.message(Command("cancel"))
async def cancel_command(
    message: Message,
    bot: Bot,
) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id

    if user_id in ADMIN_IDS and user_id in admin_comments:
        pending = admin_comments.pop(user_id)
        try:
            await bot.edit_message_text(
                "Добавление комментария отменено.",
                chat_id=user_id,
                message_id=pending.prompt_message_id,
            )
        except TelegramBadRequest:
            pass
        return

    await cancel_photo_task(user_id)
    delete_draft(user_id)
    pending_bug_reset.discard(user_id)
    await delete_menus(bot, user_id, "report")

    await send_menu(
        bot,
        user_id,
        "home",
        "Главное меню. Выберите действие:",
        home_keyboard(),
    )


# ---------------------------------------------------------------------------
# Главное меню, история и перенос заполненной формы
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

    if action == "menu":
        await send_menu(
            bot,
            user_id,
            "home",
            "Главное меню. Выберите действие:",
            home_keyboard(),
        )

    elif action == "report":
        await open_bug_flow(bot, user_id)

    elif action == "history":
        await cancel_photo_task(user_id)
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
                    f"\n\n<b>#{item['id']} · "
                    f"{html.escape(item['created_at'])}</b>\n"
                    f"Тема: {html.escape(item['topic'])}\n"
                    f"Статус: {html.escape(status)}\n"
                    f"Описание: "
                    f"{html.escape(item['description'][:500])}"
                )

                if item.get("admin_comment"):
                    chunk += (
                        "\nКомментарий администратора: "
                        f"{html.escape(item['admin_comment'])}"
                    )

                chunks.append(chunk)

            text = "".join(chunks)

        await send_menu(
            bot,
            user_id,
            "history",
            text,
            home_back_keyboard(),
            parse_mode="HTML" if items else None,
        )

    await callback.answer()


@router.callback_query(F.data.startswith("bugreset:"))
async def bug_reset_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    if callback.message is None or callback.message.chat.type != "private":
        await callback.answer()
        return

    user_id = callback.from_user.id

    if user_id not in pending_bug_reset:
        await callback.answer(
            "Это предупреждение уже устарело",
            show_alert=True,
        )
        return

    action = callback.data.split(":", 1)[1]

    if action == "new":
        delete_draft(user_id)
        await start_new_bug_form(
            bot,
            user_id,
            preserve_existing=False,
        )

    elif action == "transfer":
        # start_new_bug_form загружает черновик из SQLite,
        # если его нет в памяти процесса.
        await start_new_bug_form(
            bot,
            user_id,
            preserve_existing=True,
        )

    try:
        await bot.delete_message(
            user_id,
            callback.message.message_id,
        )
    except TelegramBadRequest:
        pass

    untrack_menu(
        user_id,
        "bug_prompt",
        callback.message.message_id,
    )
    await callback.answer()


# ---------------------------------------------------------------------------
# Заполнение формы
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "topic_menu")
async def topic_menu_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    report = get_active_report(callback.from_user.id)

    if report:
        report.mode = None
        save_draft(callback.from_user.id, report)
        await show_report_screen(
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
    user_id = callback.from_user.id
    report = get_active_report(user_id)

    if report:
        try:
            topic_index = int(callback.data.split(":", 1)[1])
            report.topic = TOPICS[topic_index]
        except (ValueError, IndexError):
            await callback.answer("Неизвестная тема", show_alert=True)
            return

        report.mode = None
        save_draft(user_id, report)
        await show_form(bot, user_id, report)

    await callback.answer()


@router.callback_query(F.data == "form")
async def form_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    report = get_active_report(user_id)

    if report:
        report.mode = None
        save_draft(user_id, report)
        await show_form(bot, user_id, report)

    await callback.answer()


@router.callback_query(F.data == "description")
async def description_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    report = get_active_report(user_id)

    if report:
        report.mode = "description"
        save_draft(user_id, report)
        await show_report_screen(
            bot,
            user_id,
            (
                "Опишите баг одним сообщением. "
                f"Максимум — {MAX_DESCRIPTION_LENGTH} символов."
            ),
            back_keyboard(),
        )

    await callback.answer()


@router.callback_query(F.data == "photos")
async def photos_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    report = get_active_report(user_id)

    if report:
        report.mode = "photos"
        report.pending_photo_ids.clear()
        report.ignored_photo_count = 0
        save_draft(user_id, report)

        await show_report_screen(
            bot,
            user_id,
            (
                f"Отправьте до {MAX_PHOTOS} изображений одним альбомом "
                "или отдельными сообщениями. После отправки бот вернёт "
                "вас к форме."
            ),
            back_keyboard(),
        )

    await callback.answer()


@router.message(F.photo)
async def photo_message(
    message: Message,
    bot: Bot,
) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id
    report = get_active_report(user_id)

    if not report or report.mode != "photos":
        return

    count = len(report.photos) + len(report.pending_photo_ids)

    if count < MAX_PHOTOS:
        report.pending_photo_ids.append(message.photo[-1].file_id)
    else:
        report.ignored_photo_count += 1

    # Сохраняем file_id сразу при получении, не дожидаясь таймера.
    save_draft(user_id, report)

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

    # Если администратор сейчас пишет комментарий, принимаем его текст.
    pending = admin_comments.get(user_id)

    if user_id in ADMIN_IDS and pending:
        comment = message.text.strip()

        if not comment:
            await message.reply("Комментарий не может быть пустым.")
            return

        comment = comment[:MAX_COMMENT_LENGTH]
        data = get_report(pending.report_id)

        if not data or data["status"] != "pending":
            admin_comments.pop(user_id, None)
            await message.reply("Заявка уже обработана или удалена.")
            return

        set_decision(
            pending.report_id,
            pending.decision,
            comment,
        )

        await edit_admin_message(
            bot,
            user_id,
            pending.report_message_id,
            decision_text(
                pending.report_id,
                pending.decision,
                comment,
            ),
            None,
        )

        try:
            await bot.edit_message_text(
                "Комментарий сохранён.",
                chat_id=user_id,
                message_id=pending.prompt_message_id,
            )
        except TelegramBadRequest:
            pass

        admin_comments.pop(user_id, None)

        try:
            await bot.send_message(
                data["user_id"],
                (
                    f"Ваша заявка #{pending.report_id}: "
                    f"{STATUS_LABELS[pending.decision].lower()}.\n"
                    f"Комментарий администратора: {comment}"
                ),
            )
        except TelegramForbiddenError:
            pass

        return

    report = get_active_report(user_id)
    if not report:
        return

    if report.mode == "description":
        description = message.text.strip()

        if not description:
            await message.reply("Описание не может быть пустым.")
            return

        length = len(description)

        if length > MAX_DESCRIPTION_LENGTH:
            excess = length - MAX_DESCRIPTION_LENGTH
            await message.reply(
                f"Описание превышает лимит на {excess} символов. "
                f"Максимум — {MAX_DESCRIPTION_LENGTH}. "
                "Сократите текст и отправьте его ещё раз."
            )
            return

        report.description = description
        report.mode = None
        save_draft(user_id, report)
        await show_form(bot, user_id, report)

    elif report.mode == "photos":
        await message.reply(
            "Прикрепите изображение сообщением или нажмите «Назад»."
        )


# ---------------------------------------------------------------------------
# Отправка заявки и проверка лимита подписи к фото
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "submit")
async def submit_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    report = get_active_report(user_id)

    if not report or not report.topic or not report.description:
        await callback.answer(
            "Сначала заполните тему и описание",
            show_alert=True,
        )
        return

    await cancel_photo_task(user_id)

    # Добавляем изображения, которые уже пришли, но ещё ожидали таймер.
    free_slots = MAX_PHOTOS - len(report.photos)
    report.photos.extend(report.pending_photo_ids[:free_slots])
    report.pending_photo_ids.clear()
    report.mode = None
    save_draft(user_id, report)

    user_data = {
        "user_id": user_id,
        "user_name": callback.from_user.full_name,
        "username": callback.from_user.username,
        "topic": report.topic,
        "description": "",
    }

    if report.photos:
        allowed_length = max_description_for_photo(user_data)
    else:
        allowed_length = MAX_DESCRIPTION_LENGTH

    if len(report.description) > allowed_length:
        excess = len(report.description) - allowed_length
        await show_form(
            bot,
            user_id,
            report,
            (
                f"Описание превышает лимит для этой заявки на {excess} "
                f"символов. Максимум: {allowed_length}. "
                "Нажмите «Описание бага», сократите текст и отправьте "
                "описание снова."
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
        delivered = await send_report_to_admins(bot, report_id, data)
    except TelegramBadRequest:
        logger.exception("Ошибка отправки заявки #%s", report_id)
        delivered = 0

    if delivered == 0:
        await show_form(
            bot,
            user_id,
            report,
            (
                "Не удалось написать администраторам. "
                "Попросите их открыть личный чат с ботом и нажать /start, "
                "затем попробуйте снова."
            ),
        )
        await callback.answer(
            "Бот не смог написать администраторам",
            show_alert=True,
        )
        return

    delete_draft(user_id)
    await delete_menus(bot, user_id, "report")

    await send_menu(
        bot,
        user_id,
        "home",
        f"Баг-репорт отправлен. Номер заявки: #{report_id}.",
        home_back_keyboard(),
    )
    await callback.answer("Заявка отправлена")


# ---------------------------------------------------------------------------
# Кнопки администратора
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("admin:"))
async def admin_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    admin_id = callback.from_user.id

    if (
        admin_id not in ADMIN_IDS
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
        await callback.answer("Выберите: добавить комментарий или без него")

    elif action in {"comment", "no_comment"} and len(parts) == 4:
        decision = parts[2]
        report_id = int(parts[3])
        data = get_report(report_id)

        if not data or data["status"] != "pending":
            await callback.answer(
                "Заявка уже обработана или удалена",
                show_alert=True,
            )
            return

        if action == "comment":
            if admin_id in admin_comments:
                await callback.answer(
                    "Сначала завершите или отмените текущий комментарий",
                    show_alert=True,
                )
                return

            prompt = await bot.send_message(
                admin_id,
                f"Напишите комментарий к заявке #{report_id}:",
                reply_markup=admin_cancel_keyboard(report_id),
            )
            admin_comments[admin_id] = AdminComment(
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
        pending = admin_comments.get(admin_id)

        if pending and pending.report_id == report_id:
            admin_comments.pop(admin_id, None)

            try:
                await bot.edit_message_text(
                    "Добавление комментария отменено.",
                    chat_id=admin_id,
                    message_id=pending.prompt_message_id,
                )
            except TelegramBadRequest:
                pass

            await callback.answer("Отменено")
        else:
            await callback.answer("Нет активного комментария")

    else:
        await callback.answer()


# Неизвестные команды администраторов теперь получают ответ.
@router.message(
    F.chat.type == "private",
    F.text.startswith("/"),
)
async def unknown_private_command(message: Message) -> None:
    if message.from_user and message.from_user.id in ADMIN_IDS:
        await message.reply(
            "Команда не распознана. Доступны /start, /bug и /cancel."
        )


@router.message(F.chat.type == "private")
async def private_other_message(message: Message) -> None:
    if (
        message.from_user
        and message.from_user.id in ADMIN_IDS
        and message.from_user.id in admin_comments
    ):
        await message.reply(
            "Отправьте комментарий текстом или нажмите «Отменить»."
        )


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
            BotCommand(command="cancel", description="Отменить действие"),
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

    logger.info(
        "Бот запущен как @%s. Администраторы: %s",
        bot_username,
        sorted(ADMIN_IDS),
    )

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
