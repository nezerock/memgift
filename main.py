import asyncio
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
OWNER_ID = 5976282183
MAX_PHOTOS = 2
MAX_DESCRIPTION_LENGTH = 3500
MAX_COMMENT_LENGTH = 1000
PHOTO_COLLECTION_DELAY = 1.2
HISTORY_PAGE_SIZE = 3
DATABASE_PATH = Path(os.getenv("BOT_DATABASE_PATH", str(Path(__file__).with_name("reports.sqlite3"))))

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("bug_report_bot")
router = Router()


@dataclass
class Report:
    topic: Optional[str] = None
    description: Optional[str] = None
    photos: list[str] = field(default_factory=list)
    mode: Optional[str] = None
    menu_message_id: Optional[int] = None
    pending_photo_ids: list[str] = field(default_factory=list)
    ignored_photo_count: int = 0


@dataclass
class AdminComment:
    report_id: int
    decision: str
    report_message_id: int
    prompt_message_id: Optional[int] = None


reports: dict[int, Report] = {}
photo_tasks: dict[int, asyncio.Task] = {}
admin_comments: dict[int, AdminComment] = {}
bot_username: Optional[str] = None


def init_database() -> None:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS reports (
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
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_reports_user_created ON reports(user_id, id DESC)")


def db_insert_report(user_id: int, user_name: str, username: Optional[str], report: Report) -> int:
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with sqlite3.connect(DATABASE_PATH) as connection:
        cursor = connection.execute(
            "INSERT INTO reports (user_id,user_name,username,topic,description,photos_json,created_at) VALUES (?,?,?,?,?,?,?)",
            (user_id, user_name, username, report.topic, report.description, json.dumps(report.photos), created_at),
        )
        return int(cursor.lastrowid)


def db_delete_report(report_id: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("DELETE FROM reports WHERE id = ?", (report_id,))


def db_get_report(report_id: int) -> Optional[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["photos"] = json.loads(result.pop("photos_json"))
    return result


def db_count_user_reports(user_id: int) -> int:
    with sqlite3.connect(DATABASE_PATH) as connection:
        row = connection.execute("SELECT COUNT(*) FROM reports WHERE user_id = ?", (user_id,)).fetchone()
    return int(row[0])


def db_user_reports_page(user_id: int, page: int) -> list[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT * FROM reports WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (user_id, HISTORY_PAGE_SIZE, page * HISTORY_PAGE_SIZE),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["photos"] = json.loads(item.pop("photos_json"))
        items.append(item)
    return items


def db_set_decision(report_id: int, decision: str, comment: Optional[str]) -> None:
    decided_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            "UPDATE reports SET status = ?, admin_comment = ?, decided_at = ? WHERE id = ?",
            (decision, comment, decided_at, report_id),
        )


def form_text(report: Report, notice: Optional[str] = None) -> str:
    topic_mark = "✅" if report.topic else "⬜️"
    description_mark = "✅" if report.description else "⬜️"
    photo_mark = "✅" if report.photos else "➖"
    text = (
        "Заполните поля для отправки бага. Поля со * обязательны.\n\n"
        f"{topic_mark} Тема репорта*\n{description_mark} Описание бага*\n"
        f"{photo_mark} Изображения (необязательно): {len(report.photos)}/{MAX_PHOTOS}"
    )
    return text + (f"\n\n{notice}" if notice else "")


def form_keyboard(report: Report) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=("✅ " if report.topic else "⬜️ ") + "Тема репорта*", callback_data="topic_menu")],
        [InlineKeyboardButton(text=("✅ " if report.description else "⬜️ ") + "Описание бага*", callback_data="description")],
        [InlineKeyboardButton(text=("✅ Прикрепить изображение" if report.photos else "➖ Прикрепить изображение (необязательно)"), callback_data="photos")],
    ]
    if report.topic and report.description:
        rows.append([InlineKeyboardButton(text="Отправить баг", callback_data="submit")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отправить баг", callback_data="home:report")],
        [InlineKeyboardButton(text="История заявок", callback_data="home:history")],
    ])


def home_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Главное меню", callback_data="home:menu")]
    ])


def topic_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=topic, callback_data=f"topic:{i}")] for i, topic in enumerate(TOPICS)]
    rows.append([InlineKeyboardButton(text="Назад", callback_data="form")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Назад", callback_data="form")]
    ])


def admin_review_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Одобрить", callback_data=f"admin:review:approved:{report_id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"admin:review:rejected:{report_id}"),
    ]])


def admin_comment_choice_keyboard(report_id: int, decision: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Добавить комментарий", callback_data=f"admin:comment:{decision}:{report_id}")],
        [InlineKeyboardButton(text="Без комментария", callback_data=f"admin:no_comment:{decision}:{report_id}")],
    ])


def admin_cancel_comment_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отменить", callback_data=f"admin:cancel_comment:{report_id}")]
    ])


def admin_report_text(report_id: int, user_name: str, username: Optional[str], user_id: int, topic: str, description: str) -> str:
    username_text = f"@{username}" if username else "без username"
    return (
        f"🐞 <b>Новый баг-репорт #{report_id}</b>\n\n"
        f"<b>Тема:</b> {html.escape(topic)}\n"
        f"<b>Описание:</b>\n{html.escape(description)}\n\n"
        f"<b>Автор:</b> {html.escape(user_name)} ({html.escape(username_text)})\n"
        f"<b>ID:</b> <code>{user_id}</code>"
    )


def history_text(items: list[dict], page: int, total_pages: int) -> str:
    if not items:
        return "История заявок пуста. Отправленные заявки появятся здесь."
    blocks = []
    for item in items:
        status = STATUS_LABELS.get(item["status"], item["status"])
        description = item["description"]
        if len(description) > 100:
            description = description[:97] + "..."
        block = (
            f"<b>#{item['id']} · {status}</b>\n"
            f"<b>Тема:</b> {html.escape(item['topic'])}\n"
            f"<b>Описание:</b> {html.escape(description)}\n"
            f"<b>Дата:</b> {html.escape(item['created_at'])}"
        )
        if item["status"] == "pending":
            block += "\nКомментарий: ожидает решения"
        elif item["admin_comment"]:
            comment = item["admin_comment"]
            if len(comment) > 350:
                comment = comment[:347] + "..."
            block += f"\n<b>Комментарий администратора:</b> {html.escape(comment)}"
        else:
            block += "\nКомментарий администратора: не оставлен"
        blocks.append(block)
    return f"<b>История заявок · страница {page + 1}/{total_pages}</b>\n\n" + "\n\n".join(blocks)


def history_keyboard(page: int, total_pages: int) -> InlineKeyboardMarkup:
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(text="◀️", callback_data=f"history:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(InlineKeyboardButton(text="▶️", callback_data=f"history:{page + 1}"))
    rows = [navigation] if navigation else []
    rows.append([InlineKeyboardButton(text="Главное меню", callback_data="home:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def edit_form(bot: Bot, user_id: int, report: Report, notice: Optional[str] = None) -> None:
    if report.menu_message_id is None:
        message = await bot.send_message(user_id, form_text(report, notice), reply_markup=form_keyboard(report))
        report.menu_message_id = message.message_id
        return
    try:
        await bot.edit_message_text(
            chat_id=user_id,
            message_id=report.menu_message_id,
            text=form_text(report, notice),
            reply_markup=form_keyboard(report),
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("Could not refresh form for %s: %s", user_id, exc)
            message = await bot.send_message(user_id, form_text(report, notice), reply_markup=form_keyboard(report))
            report.menu_message_id = message.message_id


async def show_prompt(bot: Bot, user_id: int, report: Report, text: str) -> None:
    if report.menu_message_id is None:
        message = await bot.send_message(user_id, text, reply_markup=back_keyboard())
        report.menu_message_id = message.message_id
        return
    try:
        await bot.edit_message_text(
            chat_id=user_id,
            message_id=report.menu_message_id,
            text=text,
            reply_markup=back_keyboard(),
        )
    except TelegramBadRequest:
        message = await bot.send_message(user_id, text, reply_markup=back_keyboard())
        report.menu_message_id = message.message_id


def cancel_photo_collection(user_id: int) -> None:
    task = photo_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


async def finalize_photos(bot: Bot, user_id: int, report: Report) -> None:
    current_task = asyncio.current_task()
    try:
        await asyncio.sleep(PHOTO_COLLECTION_DELAY)
        available = max(0, MAX_PHOTOS - len(report.photos))
        report.photos.extend(report.pending_photo_ids[:available])
        ignored = report.ignored_photo_count + max(0, len(report.pending_photo_ids) - available)
        report.pending_photo_ids.clear()
        report.ignored_photo_count = 0
        report.mode = None
        notice = "Добавлены первые два изображения; остальные пропущены." if ignored else None
        await edit_form(bot, user_id, report, notice)
    except asyncio.CancelledError:
        return
    finally:
        if photo_tasks.get(user_id) is current_task:
            photo_tasks.pop(user_id, None)


async def start_report(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    cancel_photo_collection(user_id)
    report = Report()
    reports[user_id] = report
    prompt = await message.answer(form_text(report), reply_markup=form_keyboard(report))
    report.menu_message_id = prompt.message_id


async def show_history(bot: Bot, user_id: int, message_id: Optional[int] = None, page: int = 0) -> None:
    count = db_count_user_reports(user_id)
    if count == 0:
        text = "История заявок пуста. Отправленные заявки появятся здесь."
        markup = home_back_keyboard()
    else:
        total_pages = (count + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE
        page = max(0, min(page, total_pages - 1))
        text = history_text(db_user_reports_page(user_id, page), page, total_pages)
        markup = history_keyboard(page, total_pages)
    if message_id is None:
        await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=markup)
        return
    try:
        await bot.edit_message_text(
            chat_id=user_id,
            message_id=message_id,
            text=text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=markup)


@router.message(Command("bug"))
async def bug_command(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("Откройте меню командой /start.")
        return
    if not bot_username:
        await message.reply("Не удалось открыть форму сейчас. Попробуйте чуть позже.")
        return
    link = f"https://t.me/{bot_username}?start=report"
    await message.reply(
        f'Если вы хотите зарепортить баг, нажмите <a href="{link}">сюда</a>.',
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.message(CommandStart())
async def start_command(message: Message, command: CommandObject, bot: Bot) -> None:
    if message.chat.type != "private":
        return
    if (command.args or "").strip() == "report":
        await start_report(message, bot)
    else:
        await message.answer(
            "Привет! Здесь можно отправить баг-репорт или посмотреть историю заявок.",
            reply_markup=home_keyboard(),
        )


@router.message(Command("cancel"))
async def cancel_command(message: Message, bot: Bot) -> None:
    if message.chat.type != "private":
        return
    user_id = message.from_user.id
    pending = admin_comments.pop(user_id, None) if user_id == OWNER_ID else None
    if pending:
        if pending.prompt_message_id:
            try:
                await bot.edit_message_text(
                    chat_id=OWNER_ID,
                    message_id=pending.prompt_message_id,
                    text=f"Добавление комментария к заявке #{pending.report_id} отменено.",
                )
            except TelegramBadRequest:
                pass
        await message.answer("Добавление комментария отменено.")
        return
    cancel_photo_collection(user_id)
    reports.pop(user_id, None)
    await message.answer("Заполнение сброшено. Чтобы начать заново, используйте /start.")


@router.callback_query(F.data.startswith("home:"))
async def home_action(callback: CallbackQuery, bot: Bot) -> None:
    if callback.message.chat.id != callback.from_user.id:
        await callback.answer("Откройте меню в личном чате с ботом.", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    await callback.answer()
    if action == "report":
        user_id = callback.from_user.id
        cancel_photo_collection(user_id)
        report = Report(menu_message_id=callback.message.message_id)
        reports[user_id] = report
        await edit_form(bot, user_id, report)
    elif action == "history":
        await show_history(bot, callback.from_user.id, callback.message.message_id)
    elif action == "menu":
        await callback.message.edit_text(
            "Привет! Здесь можно отправить баг-репорт или посмотреть историю заявок.",
            reply_markup=home_keyboard(),
        )


@router.callback_query(F.data.startswith("history:"))
async def history_page(callback: CallbackQuery, bot: Bot) -> None:
    if callback.message.chat.id != callback.from_user.id:
        await callback.answer("История доступна только в личном чате.", show_alert=True)
        return
    try:
        page = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("Не удалось открыть эту страницу.", show_alert=True)
        return
    await callback.answer()
    await show_history(bot, callback.from_user.id, callback.message.message_id, page)


@router.callback_query(F.data == "topic_menu")
async def open_topic_menu(callback: CallbackQuery) -> None:
    report = reports.get(callback.from_user.id)
    if not report or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Сначала откройте меню через /start.", show_alert=True)
        return
    await callback.message.edit_text("Выберите тему репорта:", reply_markup=topic_keyboard())
    report.menu_message_id = callback.message.message_id
    await callback.answer()


@router.callback_query(F.data.startswith("topic:"))
async def choose_topic(callback: CallbackQuery, bot: Bot) -> None:
    report = reports.get(callback.from_user.id)
    if not report or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Эта форма вам не принадлежит.", show_alert=True)
        return
    try:
        index = int(callback.data.split(":", 1)[1])
        report.topic = TOPICS[index]
    except (ValueError, IndexError):
        await callback.answer("Не удалось выбрать эту тему.", show_alert=True)
        return
    report.menu_message_id = callback.message.message_id
    await callback.answer()
    await edit_form(bot, callback.from_user.id, report)


@router.callback_query(F.data == "description")
async def request_description(callback: CallbackQuery, bot: Bot) -> None:
    report = reports.get(callback.from_user.id)
    if not report or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Сначала откройте меню через /start.", show_alert=True)
        return
    report.mode = "description"
    report.menu_message_id = callback.message.message_id
    await callback.answer()
    await show_prompt(bot, callback.from_user.id, report, "Опишите баг одним сообщением:")


@router.callback_query(F.data == "photos")
async def request_photos(callback: CallbackQuery, bot: Bot) -> None:
    report = reports.get(callback.from_user.id)
    if not report or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Сначала откройте меню через /start.", show_alert=True)
        return
    if len(report.photos) >= MAX_PHOTOS:
        await callback.answer("Уже прикреплено 2 изображения.", show_alert=True)
        return
    report.mode = "photos"
    report.pending_photo_ids.clear()
    report.ignored_photo_count = 0
    report.menu_message_id = callback.message.message_id
    await callback.answer()
    await show_prompt(
        bot,
        callback.from_user.id,
        report,
        "Отправьте одно или два изображения. После загрузки форма вернётся сюда.",
    )


@router.callback_query(F.data == "form")
async def return_to_form(callback: CallbackQuery, bot: Bot) -> None:
    report = reports.get(callback.from_user.id)
    if not report or callback.message.chat.id != callback.from_user.id:
        await callback.answer("Сначала откройте меню через /start.", show_alert=True)
        return
    report.mode = None
    cancel_photo_collection(callback.from_user.id)
    report.pending_photo_ids.clear()
    report.ignored_photo_count = 0
    report.menu_message_id = callback.message.message_id
    await callback.answer()
    await edit_form(bot, callback.from_user.id, report)


@router.message(F.chat.type == "private", F.photo)
async def receive_photo(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    if user_id == OWNER_ID and user_id in admin_comments:
        await message.answer("Комментарий к заявке нужно отправить текстом.")
        return
    report = reports.get(user_id)
    if not report or report.mode != "photos":
        await message.answer("Сначала нажмите «Прикрепить изображение» в форме репорта.")
        return
    if len(report.photos) + len(report.pending_photo_ids) >= MAX_PHOTOS:
        report.ignored_photo_count += 1
    else:
        report.pending_photo_ids.append(message.photo[-1].file_id)
    old_task = photo_tasks.get(user_id)
    if old_task and not old_task.done():
        old_task.cancel()
    photo_tasks[user_id] = asyncio.create_task(finalize_photos(bot, user_id, report))


@router.message(F.chat.type == "private", F.text)
async def receive_private_text(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id
    if user_id == OWNER_ID and user_id in admin_comments:
        pending = admin_comments[user_id]
        comment = message.text.strip()
        if not comment:
            await message.answer("Комментарий не должен быть пустым.")
            return
        if len(comment) > MAX_COMMENT_LENGTH:
            await message.answer(f"Сократите комментарий до {MAX_COMMENT_LENGTH} символов.")
            return
        db_set_decision(pending.report_id, pending.decision, comment)
        admin_comments.pop(user_id, None)
        try:
            final_row = db_get_report(pending.report_id)
            await bot.edit_message_text(
                chat_id=OWNER_ID,
                message_id=pending.report_message_id,
                text=(
                    f"{admin_report_text(pending.report_id, final_row['user_name'], final_row['username'], final_row['user_id'], final_row['topic'], final_row['description'])}\n\n"
                    f"<b>Решение:</b> {STATUS_LABELS[pending.decision]}. Комментарий добавлен."
                ),
                parse_mode="HTML",
            )
        except TelegramBadRequest:
            pass
        try:
            await bot.edit_message_text(
                chat_id=OWNER_ID,
                message_id=pending.prompt_message_id,
                text=f"Комментарий сохранён. Заявка #{pending.report_id}: {STATUS_LABELS[pending.decision]}.",
            )
        except TelegramBadRequest:
            await message.answer(f"Комментарий сохранён для заявки #{pending.report_id}.")
        return

    report = reports.get(user_id)
    if not report:
        return
    if report.mode == "photos":
        await message.answer("Пожалуйста, отправьте изображение или нажмите «Назад».")
        return
    if report.mode != "description":
        return
    description = message.text.strip()
    if not description:
        await message.answer("Описание не должно быть пустым. Напишите, что произошло.")
        return
    if len(description) > MAX_DESCRIPTION_LENGTH:
        await message.answer(f"Сократите описание до {MAX_DESCRIPTION_LENGTH} символов и отправьте снова.")
        return
    report.description = description
    report.mode = None
    await edit_form(bot, user_id, report)


@router.message(F.chat.type == "private")
async def unexpected_private_message(message: Message) -> None:
    report = reports.get(message.from_user.id)
    if report and report.mode == "photos":
        await message.answer("Пожалуйста, отправьте изображение или нажмите «Назад».")
    elif report and report.mode == "description":
        await message.answer("Пожалуйста, отправьте описание текстовым сообщением.")


@router.callback_query(F.data == "submit")
async def submit_report(callback: CallbackQuery, bot: Bot) -> None:
    user_id = callback.from_user.id
    report = reports.get(user_id)
    if not report or callback.message.chat.id != user_id:
        await callback.answer("Сначала откройте меню через /start.", show_alert=True)
        return
    if not report.topic or not report.description:
        await callback.answer("Сначала заполните тему и описание.", show_alert=True)
        return

    user = callback.from_user
    user_name = " ".join(part for part in [user.first_name, user.last_name] if part) or "Пользователь"
    report_id = db_insert_report(user_id, user_name, user.username, report)
    owner_text = admin_report_text(report_id, user_name, user.username, user_id, report.topic, report.description)
    await callback.answer()
    try:
        admin_message = await bot.send_message(
            OWNER_ID,
            owner_text,
            parse_mode="HTML",
            reply_markup=admin_review_keyboard(report_id),
        )
    except TelegramForbiddenError:
        db_delete_report(report_id)
        await callback.message.answer(
            "Не получилось доставить репорт владельцу. Попросите владельца открыть бота "
            "и нажать Start, затем попробуйте отправить репорт ещё раз."
        )
        return
    except Exception:
        logger.exception("Report delivery failed for user %s", user_id)
        db_delete_report(report_id)
        await callback.message.answer(
            "Не удалось отправить репорт из-за временной ошибки. "
            "Ваши данные сохранены в форме; попробуйте ещё раз чуть позже."
        )
        return

    attachments_failed = False
    try:
        if len(report.photos) == 1:
            await bot.send_photo(OWNER_ID, report.photos[0], caption=f"Изображение к заявке #{report_id}")
        elif len(report.photos) == 2:
            await bot.send_media_group(OWNER_ID, media=[InputMediaPhoto(media=item) for item in report.photos])
    except Exception:
        attachments_failed = True
        logger.exception("Could not send photos for report %s", report_id)

    cancel_photo_collection(user_id)
    reports.pop(user_id, None)
    confirmation = f"Баг-репорт #{report_id} отправлен владельцу."
    if attachments_failed:
        confirmation += " Не удалось прикрепить изображения; текст заявки доставлен."
    try:
        await callback.message.edit_text(confirmation)
    except TelegramBadRequest:
        await callback.message.answer(confirmation)
    logger.info("Report %s delivered; admin message %s", report_id, admin_message.message_id)


@router.callback_query(F.data.startswith("admin:review:"))
async def admin_choose_decision(callback: CallbackQuery) -> None:
    if callback.from_user.id != OWNER_ID or callback.message.chat.id != OWNER_ID:
        await callback.answer("Эти кнопки доступны только администратору.", show_alert=True)
        return
    if OWNER_ID in admin_comments:
        await callback.answer("Сначала завершите или отмените текущий комментарий.", show_alert=True)
        return
    try:
        _, _, decision, report_id_text = callback.data.split(":", 3)
        report_id = int(report_id_text)
    except ValueError:
        await callback.answer("Не удалось обработать это действие.", show_alert=True)
        return
    if decision not in {"approved", "rejected"}:
        await callback.answer("Не удалось обработать это действие.", show_alert=True)
        return
    row = db_get_report(report_id)
    if not row:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    if row["status"] != "pending":
        await callback.answer("Эта заявка уже рассмотрена.", show_alert=True)
        return
    label = STATUS_LABELS[decision].lower()
    await callback.message.edit_text(
        f"{admin_report_text(report_id, row['user_name'], row['username'], row['user_id'], row['topic'], row['description'])}\n\n"
        f"Выбрано решение: <b>{label}</b>. Добавить комментарий?",
        parse_mode="HTML",
        reply_markup=admin_comment_choice_keyboard(report_id, decision),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:no_comment:"))
async def admin_decide_without_comment(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != OWNER_ID or callback.message.chat.id != OWNER_ID:
        await callback.answer("Эти кнопки доступны только администратору.", show_alert=True)
        return
    if OWNER_ID in admin_comments:
        await callback.answer("Сначала завершите или отмените текущий комментарий.", show_alert=True)
        return
    try:
        _, _, decision, report_id_text = callback.data.split(":", 3)
        report_id = int(report_id_text)
    except ValueError:
        await callback.answer("Не удалось обработать это действие.", show_alert=True)
        return
    if decision not in {"approved", "rejected"}:
        await callback.answer("Не удалось обработать это действие.", show_alert=True)
        return
    row = db_get_report(report_id)
    if not row or row["status"] != "pending":
        await callback.answer("Заявка уже рассмотрена или не найдена.", show_alert=True)
        return
    db_set_decision(report_id, decision, None)
    await callback.message.edit_text(
        f"{admin_report_text(report_id, row['user_name'], row['username'], row['user_id'], row['topic'], row['description'])}\n\n"
        f"<b>Решение:</b> {STATUS_LABELS[decision]}. Комментарий не оставлен.",
        parse_mode="HTML",
    )
    await callback.answer("Решение сохранено.")
    await bot.send_message(OWNER_ID, f"Заявка #{report_id}: {STATUS_LABELS[decision]}. Комментарий не оставлен.")


@router.callback_query(F.data.startswith("admin:comment:"))
async def admin_add_comment(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != OWNER_ID or callback.message.chat.id != OWNER_ID:
        await callback.answer("Эти кнопки доступны только администратору.", show_alert=True)
        return
    try:
        _, _, decision, report_id_text = callback.data.split(":", 3)
        report_id = int(report_id_text)
    except ValueError:
        await callback.answer("Не удалось обработать это действие.", show_alert=True)
        return
    row = db_get_report(report_id)
    if not row or row["status"] != "pending" or decision not in {"approved", "rejected"}:
        await callback.answer("Заявка уже рассмотрена или не найдена.", show_alert=True)
        return
    if OWNER_ID in admin_comments:
        await callback.answer("Сначала завершите или отмените текущий комментарий.", show_alert=True)
        return
    prompt = await callback.message.answer(
        f"Напишите комментарий к заявке #{report_id}. Для отмены нажмите кнопку или отправьте /cancel.",
        reply_markup=admin_cancel_comment_keyboard(report_id),
    )
    admin_comments[OWNER_ID] = AdminComment(
        report_id=report_id,
        decision=decision,
        report_message_id=callback.message.message_id,
        prompt_message_id=prompt.message_id,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin:cancel_comment:"))
async def admin_cancel_comment(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != OWNER_ID or callback.message.chat.id != OWNER_ID:
        await callback.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    try:
        report_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("Не удалось обработать это действие.", show_alert=True)
        return
    pending = admin_comments.get(OWNER_ID)
    if not pending or pending.report_id != report_id:
        await callback.answer("Запрос комментария уже не активен.", show_alert=True)
        return
    admin_comments.pop(OWNER_ID, None)
    await callback.message.edit_text("Добавление комментария отменено.")
    await callback.answer()


async def main() -> None:
    global bot_username
    init_database()
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN. Укажите его в переменных приложения Discloud "
            "или добавьте в локальный файл .env."
        )
    bot = Bot(token=BOT_TOKEN)
    identity = await bot.get_me()
    bot_username = identity.username
    if not bot_username:
        raise RuntimeError("У бота не задан username в Telegram.")
    await bot.set_my_commands(
        [BotCommand(command="bug", description="Отправить баг-репорт")],
        scope=BotCommandScopeAllGroupChats(),
    )
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Открыть меню"),
            BotCommand(command="cancel", description="Отменить заполнение"),
        ],
        scope=BotCommandScopeAllPrivateChats(),
    )
    logger.info("Bot started as @%s", bot_username)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    try:
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
