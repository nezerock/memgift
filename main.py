import asyncio
import copy
import html
import io
import json
import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BufferedInputFile,
    CallbackQuery,
    Document,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    FSInputFile,
    Message,
)
from dotenv import load_dotenv


load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {5976282183, 750545571}

MAX_PHOTOS = 1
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
MENU_ASSET_DIR = Path(__file__).with_name("menu_assets")
MENU_IMAGE_FILES = {
    "home": "main_menu.png",
    "report_bug": "bug_report.png",
    "report_scam": "scam_report.png",
    "quests": "quest.png",
    "admin": "admin_panel.png",
    "history": "history.png",
}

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

STATUS_EMOJIS = {
    "pending": "⏳",
    "approved": "✅",
    "rejected": "❌",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bug_report_bot")
router = Router()


async def ban_guard(handler, event, data):
    user = getattr(event, "from_user", None)
    if user is None or is_admin(user.id):
        return await handler(event, data)
    ban = active_ban(user.id)
    if not ban:
        return await handler(event, data)
    if ban["banned_until"] is None:
        remaining = "навсегда"
    else:
        seconds = max(0, int((datetime.fromisoformat(ban["banned_until"]) - datetime.now(timezone.utc)).total_seconds()))
        minutes = (seconds + 59) // 60
        days, left = divmod(minutes, 1440)
        hours, mins = divmod(left, 60)
        remaining = (f"{days} дн. " if days else "") + (f"{hours} ч. " if hours else "") + f"{mins} мин."
    text = f"⛔ Вы были забанены. Осталось: {remaining}."
    if isinstance(event, CallbackQuery):
        if event.message:
            await event.message.answer(text)
        await event.answer("⛔ Доступ ограничен", show_alert=True)
    elif isinstance(event, Message):
        await event.answer(text)
    return None


router.message.outer_middleware(ban_guard)
router.callback_query.outer_middleware(ban_guard)


@dataclass
class Report:
    topic: Optional[str] = None
    report_type: str = "bug"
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


reports: dict[tuple[int, str], Report] = {}
photo_tasks: dict[int, asyncio.Task] = {}
admin_comments: dict[int, AdminComment] = {}
pending_bug_reset: set[int] = set()
quest_admin_states: dict[int, str] = {}
quest_drafts: dict[int, dict] = {}
ban_admin_states: dict[int, str] = {}
ban_targets: dict[int, int] = {}
broadcast_drafts: dict[int, str] = {}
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
                topic TEXT NOT NULL DEFAULT '',
                report_type TEXT NOT NULL DEFAULT 'bug',
                description TEXT NOT NULL,
                photos_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending',
                admin_comment TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT
            )
            """
        )
        report_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(reports)")
        }
        if "report_type" not in report_columns:
            connection.execute(
                "ALTER TABLE reports ADD COLUMN report_type TEXT NOT NULL DEFAULT 'bug'"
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
                user_id INTEGER NOT NULL,
                draft_json TEXT NOT NULL,
                report_type TEXT NOT NULL DEFAULT 'bug',
                PRIMARY KEY(user_id, report_type)
            )
            """
        )
        draft_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(drafts)")
        }
        if "report_type" not in draft_columns:
            connection.execute(
                "ALTER TABLE drafts ADD COLUMN report_type TEXT NOT NULL DEFAULT 'bug'"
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
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS quests (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                report_type TEXT NOT NULL,
                required_count INTEGER NOT NULL,
                prize_text TEXT,
                prize_photo_id TEXT,
                quest_name TEXT NOT NULL DEFAULT '',
                winners_limit INTEGER NOT NULL DEFAULT 1,
                prizes_json TEXT NOT NULL DEFAULT '[]',
                quest_key TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        quest_columns = {row[1] for row in connection.execute("PRAGMA table_info(quests)")}
        for column, definition in (
            ("quest_name", "TEXT NOT NULL DEFAULT ''"),
            ("winners_limit", "INTEGER NOT NULL DEFAULT 1"),
            ("prizes_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("quest_key", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in quest_columns:
                connection.execute(f"ALTER TABLE quests ADD COLUMN {column} {definition}")
        connection.execute("CREATE TABLE IF NOT EXISTS quest_claims (id INTEGER PRIMARY KEY AUTOINCREMENT, quest_key TEXT NOT NULL DEFAULT '', user_id INTEGER NOT NULL, prize_rank INTEGER NOT NULL, claimed_at TEXT NOT NULL)")
        claim_columns = {row[1] for row in connection.execute("PRAGMA table_info(quest_claims)")}
        if "quest_key" not in claim_columns:
            connection.execute("ALTER TABLE quest_claims ADD COLUMN quest_key TEXT NOT NULL DEFAULT ''")
        connection.execute("CREATE TABLE IF NOT EXISTS known_users (user_id INTEGER PRIMARY KEY, first_seen_at TEXT NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, added_at TEXT NOT NULL, added_by INTEGER NOT NULL)")
        connection.execute("INSERT OR IGNORE INTO known_users(user_id, first_seen_at) SELECT user_id, created_at FROM reports")
        connection.execute("INSERT OR IGNORE INTO known_users(user_id, first_seen_at) SELECT user_id, '' FROM drafts")
        connection.execute("INSERT OR IGNORE INTO known_users(user_id, first_seen_at) SELECT user_id, '' FROM menu_messages")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS bans (
                user_id INTEGER PRIMARY KEY,
                banned_until TEXT,
                created_at TEXT NOT NULL,
                created_by INTEGER NOT NULL
            )
            """
        )


def save_draft(user_id: int, report: Report) -> None:
    draft_json = json.dumps(
        {
            "topic": report.topic,
            "report_type": report.report_type,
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
            INSERT INTO drafts(user_id, draft_json, report_type)
            VALUES(?, ?, ?)
            ON CONFLICT(user_id, report_type)
            DO UPDATE SET draft_json = excluded.draft_json
            """,
            (user_id, draft_json, report.report_type),
        )

    reports[(user_id, report.report_type)] = report


def load_draft(user_id: int, report_type: str = "bug") -> Optional[Report]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        row = connection.execute(
            "SELECT draft_json FROM drafts WHERE user_id = ? AND report_type = ?",
            (user_id, report_type),
        ).fetchone()

    if not row:
        return None

    try:
        data = json.loads(row[0])
        return Report(
            topic=data.get("topic"),
            report_type=data.get("report_type", report_type),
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


def get_active_report(user_id: int, report_type: str = "bug") -> Optional[Report]:
    report = reports.get((user_id, report_type))

    if report is None:
        report = load_draft(user_id, report_type)
        if report is not None:
            reports[(user_id, report_type)] = report

    return report


def delete_draft(user_id: int, report_type: Optional[str] = None) -> None:
    if report_type:
        reports.pop((user_id, report_type), None)
    else:
        reports.pop(user_id, None)
        reports.pop((user_id, "bug"), None)
        reports.pop((user_id, "scam"), None)
        reports.pop((user_id, "idea"), None)

    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            "DELETE FROM drafts WHERE user_id = ? AND (? IS NULL OR report_type = ?)",
            (user_id, report_type, report_type),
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
                report_type,
                topic,
                description,
                photos_json,
                created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                user_name,
                username,
                report.report_type,
                report.topic or "",
                report.description,
                json.dumps(report.photos),
                created_at,
            ),
        )
        report_id = int(cursor.lastrowid)

    return report_id


def clear_all_data() -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("DELETE FROM reports")
        connection.execute("DELETE FROM drafts")
        connection.execute("DELETE FROM menu_messages")
        connection.execute("DELETE FROM quests")
        connection.execute("DELETE FROM quest_claims")
        connection.execute("DELETE FROM known_users")
        connection.execute("DELETE FROM admins")
        connection.execute("DELETE FROM bans")
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'reports'")


def save_quest(quest: dict) -> str:
    quest_key = str(uuid.uuid4())
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            """INSERT INTO quests(id, report_type, required_count, prize_text, prize_photo_id, quest_name, winners_limit, prizes_json, quest_key, created_at)
               VALUES(1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET report_type=excluded.report_type,
                 required_count=excluded.required_count, prize_text=excluded.prize_text,
                 prize_photo_id=excluded.prize_photo_id, quest_name=excluded.quest_name,
                 winners_limit=excluded.winners_limit, prizes_json=excluded.prizes_json,
                 quest_key=excluded.quest_key,
                 created_at=excluded.created_at""",
            (quest["report_type"], quest["required_count"], quest.get("prize_text"),
             quest.get("prize_photo_id"), quest["quest_name"], quest["winners_limit"],
             json.dumps(quest["prizes"], ensure_ascii=False), quest_key, datetime.now(timezone.utc).isoformat(timespec="microseconds")),
        )
    return quest_key


def get_quest() -> Optional[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM quests WHERE id = 1").fetchone()
    if not row:
        return None
    data = dict(row)
    try:
        data["prizes"] = json.loads(data.get("prizes_json") or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        data["prizes"] = []
    return data


def quest_progress(user_id: int, quest: dict) -> int:
    where_type = "" if quest["report_type"] == "any" else " AND report_type = ?"
    params = (user_id, quest["created_at"]) if quest["report_type"] == "any" else (user_id, quest["created_at"], quest["report_type"])
    with sqlite3.connect(DATABASE_PATH) as connection:
        row = connection.execute(
            "SELECT COUNT(*) FROM reports WHERE user_id = ? AND status = 'approved' AND decided_at > ?" + where_type,
            params,
        ).fetchone()
    return int(row[0])


def get_quest_claim_count(quest_key: str) -> int:
    with sqlite3.connect(DATABASE_PATH) as connection:
        return int(connection.execute("SELECT COUNT(*) FROM quest_claims WHERE quest_key=?", (quest_key,)).fetchone()[0])


def known_user_ids() -> list[int]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        return [int(row[0]) for row in connection.execute("SELECT user_id FROM known_users").fetchall()]


def is_admin(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    with sqlite3.connect(DATABASE_PATH) as connection:
        return connection.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)).fetchone() is not None


def all_admin_ids() -> set[int]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        rows = connection.execute("SELECT user_id FROM admins").fetchall()
    return set(ADMIN_IDS) | {int(row[0]) for row in rows}


def add_admin(user_id: int, added_by: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("INSERT OR IGNORE INTO admins(user_id, added_at, added_by) VALUES(?, ?, ?)", (user_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), added_by))


def remove_admin(user_id: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("DELETE FROM admins WHERE user_id=?", (user_id,))


def reserve_quest_prize(user_id: int, quest: dict) -> Optional[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT quest_key, winners_limit, prizes_json FROM quests WHERE id=1").fetchone()
        if not current or current[0] != quest.get("quest_key"):
            return None
        already = connection.execute("SELECT 1 FROM quest_claims WHERE quest_key=? AND user_id=?", (current[0], user_id)).fetchone()
        if already:
            return None
        rank = int(connection.execute("SELECT COUNT(*) FROM quest_claims WHERE quest_key=?", (current[0],)).fetchone()[0]) + 1
        if rank > int(current[1]):
            return None
        prizes = json.loads(current[2] or "[]")
        connection.execute("INSERT INTO quest_claims(quest_key, user_id, prize_rank, claimed_at) VALUES(?, ?, ?, ?)", (current[0], user_id, rank, datetime.now(timezone.utc).isoformat(timespec="microseconds")))
        if rank >= int(current[1]):
            connection.execute("DELETE FROM quests WHERE id=1")
    return {"rank": rank, "prize": prizes[rank - 1] if rank <= len(prizes) else {}}


async def award_quest_if_complete(bot: Bot, user_id: int) -> None:
    quest = get_quest()
    if not quest or quest_progress(user_id, quest) < int(quest["required_count"]):
        return
    award = reserve_quest_prize(user_id, quest)
    if not award:
        return
    prize = award["prize"]
    message = f"🏆 Поздравляем! Вы выполнили конкурс «{quest['quest_name']}» и заняли {award['rank']}-е место."
    prize_text = (prize.get("text") or "").strip()
    photo_id = prize.get("photo_id")
    try:
        if photo_id:
            await bot.send_photo(user_id, photo_id, caption=("🎁 " + prize_text)[:1024] if prize_text else f"🎁 Награда #{award['rank']}")
            await bot.send_message(user_id, message)
        else:
            await bot.send_message(user_id, message + ("\n\n🎁 " + prize_text if prize_text else ""))
    except TelegramForbiddenError:
        logger.warning("Не удалось отправить награду пользователю %s", user_id)


def database_snapshot() -> dict:
    tables = ("reports", "drafts", "menu_messages", "quests", "quest_claims", "known_users", "bans", "admins")
    result = {"format": "telegram_bug_bot_db", "version": 1, "tables": {}}
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        for table in tables:
            result["tables"][table] = [dict(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()]
    return result


def restore_database_snapshot(snapshot: dict) -> None:
    if snapshot.get("format") != "telegram_bug_bot_db" or snapshot.get("version") != 1 or not isinstance(snapshot.get("tables"), dict):
        raise ValueError("Неподдерживаемый формат резервной копии")
    allowed = {"reports", "drafts", "menu_messages", "quests", "quest_claims", "known_users", "bans", "admins"}
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for table in allowed:
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            connection.execute(f"DELETE FROM {table}")
            rows = snapshot["tables"].get(table, [])
            if not isinstance(rows, list):
                raise ValueError(f"Некорректная таблица {table}")
            for row in rows:
                if not isinstance(row, dict) or set(row) - set(columns):
                    raise ValueError(f"Некорректная запись в таблице {table}")
                names = list(row)
                if names:
                    placeholders = ",".join("?" for _ in names)
                    connection.execute(f"INSERT INTO {table} ({','.join(names)}) VALUES ({placeholders})", [row[name] for name in names])
        connection.execute("DELETE FROM sqlite_sequence WHERE name IN ('reports','quest_claims')")


def save_ban(user_id: int, duration_minutes: Optional[int], admin_id: int) -> None:
    now = datetime.now(timezone.utc)
    banned_until = None if duration_minutes is None else datetime.fromtimestamp(
        now.timestamp() + duration_minutes * 60, timezone.utc
    ).isoformat(timespec="seconds")
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute(
            "INSERT INTO bans(user_id, banned_until, created_at, created_by) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET banned_until=excluded.banned_until, created_at=excluded.created_at, created_by=excluded.created_by",
            (user_id, banned_until, now.isoformat(timespec="seconds"), admin_id),
        )


def active_ban(user_id: int) -> Optional[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM bans WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        if data["banned_until"] and datetime.fromisoformat(data["banned_until"]) <= datetime.now(timezone.utc):
            connection.execute("DELETE FROM bans WHERE user_id = ?", (user_id,))
            return None
        return data


def list_bans() -> list[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT * FROM bans ORDER BY created_at DESC").fetchall()
    return [data for row in rows if (data := active_ban(int(row["user_id"]))) is not None]


def unban_user(user_id: int) -> None:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.execute("DELETE FROM bans WHERE user_id = ?", (user_id,))


def get_admin_history() -> tuple[list[dict], list[dict]]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        unreviewed = connection.execute("SELECT id, status FROM reports WHERE status = 'pending' ORDER BY id DESC").fetchall()
    return [], [dict(row) for row in unreviewed]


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


def get_user_reports(user_id: int, report_type: str = "bug") -> list[dict]:
    with sqlite3.connect(DATABASE_PATH) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT *
            FROM reports
            WHERE user_id = ? AND report_type = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, report_type, MAX_HISTORY_RECORDS),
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
    decided_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")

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
        connection.execute("INSERT OR IGNORE INTO known_users(user_id, first_seen_at) VALUES(?, ?)", (user_id, datetime.now(timezone.utc).isoformat(timespec="seconds")))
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
    additional_keep_message_ids: Optional[set[int]] = None,
) -> None:
    for message_id in menu_ids(user_id, menu_kind):
        if message_id == keep_message_id or (additional_keep_message_ids and message_id in additional_keep_message_ids):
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
    image_name = MENU_IMAGE_FILES.get(menu_kind)
    image_path = MENU_ASSET_DIR / image_name if image_name else None
    picture_message_id = None
    if image_path and image_path.is_file():
        picture = await bot.send_photo(user_id, FSInputFile(image_path))
        picture_message_id = picture.message_id
        track_menu(user_id, menu_kind, picture.message_id)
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
        additional_keep_message_ids={picture_message_id} if picture_message_id else None,
    )
    return message


# ---------------------------------------------------------------------------
# Тексты и клавиатуры
# ---------------------------------------------------------------------------

def form_text(report: Report, notice: Optional[str] = None) -> str:
    is_scam = report.report_type == "scam"
    is_idea = report.report_type == "idea"
    topic_mark = "✅" if report.topic else "⬜️"
    description_mark = "✅" if report.description else "⬜️"
    photo_mark = "✅" if report.photos else ("⬜️" if is_scam else "➖")
    report_name = "скам-репорта" if is_scam else ("идеи для обновления Мемгифта" if is_idea else "бага")
    description_name = "скама" if is_scam else ("идеи" if is_idea else "бага")
    topic_line = f"{topic_mark} Тема репорта*\n" if not is_scam and not is_idea else ""
    photo_label = "Скриншот*: " if is_scam else "Скриншот (необязательно): "

    text = (
        "🐛\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Заполните поля для отправки {report_name}. Поля со * обязательны.\n"
        "Для отправки пункта нажмите на кнопку ниже.\n\n"
        f"{topic_line}"
        f"{description_mark} Описание {description_name}* "
        f"({len(report.description or '')}/{MAX_DESCRIPTION_LENGTH})\n"
        f"{photo_mark} {photo_label}"
        f"{len(report.photos)}/{MAX_PHOTOS}\n"
        "━━━━━━━━━━━━━━━━━━"
    )

    if notice:
        text += f"\n\nℹ️ {notice}"

    return text


def form_keyboard(report: Report) -> InlineKeyboardMarkup:
    is_scam = report.report_type == "scam"
    is_idea = report.report_type == "idea"
    rows = ([] if is_scam or is_idea else [[
        InlineKeyboardButton(
            text=("✅ " if report.topic else "📂 ") + "Тема репорта*",
            callback_data="topic_menu",
        )
    ]]) + [
        [
            InlineKeyboardButton(
                text=("✅ " if report.description else "📝 ")
                + ("Описание скама*" if is_scam else ("Текст идеи*" if is_idea else "Описание бага*")),
                callback_data=f"description:{report.report_type}",
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "✅ 🖼️ Прикрепить изображение"
                    if report.photos
                    else ("🖼️ Прикрепить скриншот*" if is_scam else "🖼️ Прикрепить скриншот (необязательно)")
                ),
                callback_data=f"photos:{report.report_type}",
            )
        ],
    ]

    if (report.topic or is_scam or is_idea) and report.description and (report.photos or not is_scam):
        rows.append(
            [
                InlineKeyboardButton(
                    text="📨 Отправить скам-репорт" if is_scam else ("💡 Отправить идею" if is_idea else "📨 Отправить баг"),
                    callback_data=f"submit:{report.report_type}",
                )
            ]
        )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_keyboard(is_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [
            [
                InlineKeyboardButton(
                    text="🐛 Отправить баг",
                    callback_data="home:report",
                )
            ],
            [InlineKeyboardButton(text="🚨 Отправить скам-репорт", callback_data="home:scam")],
            [InlineKeyboardButton(text="💡 Предложить идею для Мемгифта", callback_data="home:idea")],
            [InlineKeyboardButton(text="🏆 Квесты", callback_data="home:quests")],
            [
                InlineKeyboardButton(
                    text="📜 История заявок",
                    callback_data="home:history",
                )
            ],
        ]
    if is_admin:
        rows.append([InlineKeyboardButton(text="⚙️ Админ-панель", callback_data="admquest:panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_quest_keyboard(quest: Optional[dict] = None) -> InlineKeyboardMarkup:
    conditions = "✅ Условия" if quest and quest.get("conditions_ready") else "📋 Условия"
    prize_done = bool(quest and quest.get("prizes_ready"))
    rows = [
        [InlineKeyboardButton(text="🏷 Название конкурса", callback_data="admquest:name")],
        [InlineKeyboardButton(text=conditions, callback_data="admquest:conditions")],
        [InlineKeyboardButton(text="🎟 Указать количество выигрышей", callback_data="admquest:winners")],
        [InlineKeyboardButton(text=("✅ Награды" if prize_done else "🎁 Награды победителям"), callback_data="admquest:prize")],
    ]
    ready = bool(quest and quest.get("quest_name") and quest.get("required_count") and quest.get("conditions_ready") and quest.get("winners_limit") and prize_done)
    rows.append([InlineKeyboardButton(text="🚀 Создать квест" if ready else "🔒 Создать квест", callback_data="admquest:create")])
    rows.append([InlineKeyboardButton(text="🏠 В главное меню", callback_data="home:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_root_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧹 Удалить все данные", callback_data="admquest:clear")],
        [InlineKeyboardButton(text="🏆 Создать квест", callback_data="admquest:builder")],
        [InlineKeyboardButton(text="🗑 Удалить квест", callback_data="admquest:delete_quest")],
        [InlineKeyboardButton(text="🚫 Бан / разбан", callback_data="admquest:ban_menu")],
        [InlineKeyboardButton(text="📚 История заявок", callback_data="admquest:history")],
        [InlineKeyboardButton(text="📤 Выписать БД", callback_data="admquest:db_export")],
        [InlineKeyboardButton(text="📥 Восстановить БД", callback_data="admquest:db_restore")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="admquest:broadcast_start")],
        [InlineKeyboardButton(text="👮 Администраторы", callback_data="admquest:admins")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="home:menu")],
    ])


def admin_manage_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Назначить администратора", callback_data="admquest:admin_add")],
        [InlineKeyboardButton(text="➖ Снять администратора", callback_data="admquest:admin_remove")],
        [InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="admquest:panel")],
    ])


def ban_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Забанить пользователя", callback_data="admquest:ban_start")],
        [InlineKeyboardButton(text="✅ Разбанить пользователя", callback_data="admquest:unban_list")],
        [InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="admquest:panel")],
    ])


def unban_keyboard(bans: list[dict]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"🆔 {item['user_id']}", callback_data=f"admquest:unban:{item['user_id']}")] for item in bans]
    rows.append([InlineKeyboardButton(text="⬅️ К банам", callback_data="admquest:ban_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_history_keyboard(approved: list[dict], other: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    if other:
        rows.append([InlineKeyboardButton(text="⏳ Ожидают рассмотрения", callback_data="adminhist:noop")])
        buttons = [InlineKeyboardButton(text=f"#{row['id']}", callback_data=f"adminhist:open:{row['id']}") for row in other]
        rows.extend([buttons[index:index + 2] for index in range(0, len(buttons), 2)])
    rows.append([InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="admquest:panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def clear_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, удалить всё", callback_data="admquest:clear_yes")],
        [InlineKeyboardButton(text="↩️ Отмена", callback_data="admquest:panel")],
    ])


def admin_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="admquest:builder")]])


def quest_prize_keyboard(draft: dict) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🖼️ Прикрепить фото", callback_data="admquest:prize_photo")],
        [InlineKeyboardButton(text="✍️ Добавить текст", callback_data="admquest:prize_text")],
    ]
    if draft.get("text") or draft.get("photo_id"):
        rows.append([InlineKeyboardButton(text="✅ Завершить заполнение приза", callback_data="admquest:prize_done")])
    rows.append([InlineKeyboardButton(text="⬅️ В панель", callback_data="admquest:panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def quest_type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🐛 Баг-репорты", callback_data="admquest:type:bug")],
        [InlineKeyboardButton(text="🚨 Скам-репорты", callback_data="admquest:type:scam")],
        [InlineKeyboardButton(text="💡 Идеи для Мемгифта", callback_data="admquest:type:idea")],
        [InlineKeyboardButton(text="🎯 Без разницы", callback_data="admquest:type:any")],
        [InlineKeyboardButton(text="⬅️ В панель", callback_data="admquest:panel")],
    ])


def quest_public_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 Главное меню", callback_data="home:menu")]])


def history_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚨 История скам-репортов", callback_data="history:scam")],
            [InlineKeyboardButton(text="🐛 История баг-репортов", callback_data="history:bug")],
            [InlineKeyboardButton(text="💡 История идей для Мемгифта", callback_data="history:idea")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="home:menu")],
        ]
    )


def home_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🏠 Главное меню",
                    callback_data="home:menu",
                )
            ]
        ]
    )


def topic_keyboard() -> InlineKeyboardMarkup:
    topic_emojis = ("🛒", "🎁", "👤", "🖥️", "💬")
    rows = [
        [
            InlineKeyboardButton(
                text=f"{topic_emojis[index]} {topic}",
                callback_data=f"topic:{index}",
            )
        ]
        for index, topic in enumerate(TOPICS)
    ]
    rows.append(
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="form:bug")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_keyboard(report_type: str = "bug") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=f"form:{report_type}",
                )
            ]
        ]
    )


def bug_reset_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🆕 Ок, начать заново",
                    callback_data="bugreset:new",
                )
            ],
            [
                InlineKeyboardButton(
                    text="♻️ Удалить старое и перенести заполненное",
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
                    text="✅ Одобрить",
                    callback_data=f"admin:review:approved:{report_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"admin:review:rejected:{report_id}",
                ),
            ],
            [InlineKeyboardButton(text="💬 Попросить обсудить в лс", callback_data=f"admin:discuss:{report_id}")],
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
                    text="💬 Добавить комментарий",
                    callback_data=f"admin:comment:{decision}:{report_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="➖ Без комментария",
                    callback_data=f"admin:no_comment:{decision}:{report_id}",
                )
            ],
            [InlineKeyboardButton(text="💬 Попросить обсудить в лс", callback_data=f"admin:discuss:{report_id}")],
        ]
    )


def admin_cancel_keyboard(report_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="↩️ Отменить",
                    callback_data=f"admin:cancel_comment:{report_id}",
                )
            ]
        ]
    )


# ---------------------------------------------------------------------------
# Форма репорта и фотографии
# ---------------------------------------------------------------------------

async def show_report_screen(
    bot: Bot,
    user_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
    report_type: str = "bug",
) -> None:
    await send_menu(bot, user_id, f"report_{report_type}", text, keyboard)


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
        report.report_type,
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

        if get_active_report(user_id, report.report_type) is not report or report.mode != "photos":
            return

        free_slots = MAX_PHOTOS - len(report.photos)
        report.photos.extend(report.pending_photo_ids[:free_slots])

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
# Отправка заявки администратору
# ---------------------------------------------------------------------------

def build_admin_caption(report_id: int, data: dict) -> str:
    username = f"@{data['username']}" if data.get("username") else "не указан"
    is_scam = data.get("report_type") == "scam"
    is_idea = data.get("report_type") == "idea"
    title = "🚨 Новый скам-репорт" if is_scam else ("💡 Новая идея для обновления Мемгифта" if is_idea else "🐛 Новый баг-репорт")
    topic_line = f"📂 Тема: {data['topic']}\n" if not is_scam and not is_idea else ""
    return (
        f"{title} #{report_id}\n"
        f"👤 От: {data['user_name']} ({username})\n"
        f"🆔 ID: {data['user_id']}\n"
        f"{topic_line}"
        f"📝 Описание:\n{data['description']}"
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
    recipient_ids: Optional[set[int]] = None,
) -> int:
    caption = build_admin_caption(report_id, data)
    photos = data.get("photos") or []
    delivered = 0

    for admin_id in (recipient_ids if recipient_ids is not None else all_admin_ids()):
        try:
            review_keyboard = admin_review_keyboard(report_id)
            if photos and len(caption) <= 1024:
                media = [
                    InputMediaPhoto(media=photo, caption=caption if index == 0 else None)
                    for index, photo in enumerate(photos)
                ]
                messages = await bot.send_media_group(admin_id, media)
                await bot.edit_message_reply_markup(
                    chat_id=admin_id,
                    message_id=messages[0].message_id,
                    reply_markup=review_keyboard,
                )

            elif photos:
                messages = await bot.send_media_group(
                    admin_id,
                    [InputMediaPhoto(media=photo) for photo in photos],
                )
                await bot.send_message(
                    admin_id,
                    caption,
                    reply_markup=review_keyboard,
                )
            else:
                await bot.send_message(admin_id, caption, reply_markup=review_keyboard)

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
    emoji = "✅" if decision == "approved" else "❌"
    text = (
        f"{emoji} Репорт #{report_id} — "
        f"{STATUS_LABELS[decision].lower()}."
    )
    if comment:
        text += f"\n💬 Комментарий: {comment}"
    return text


def build_history_text(items: list[dict], report_type: str) -> str:
    if not items:
        return {"scam": "📜 История скам-репортов пока пуста.", "idea": "📜 История идей для Мемгифта пока пуста."}.get(report_type, "📜 История баг-репортов пока пуста.")
    chunks = ["📜 <b>Последние скам-репорты</b>" if report_type == "scam" else ("📜 <b>Последние идеи для Мемгифта</b>" if report_type == "idea" else "📜 <b>Последние баг-репорты</b>")]
    for item in items:
        status = STATUS_LABELS.get(item["status"], item["status"])
        emoji = STATUS_EMOJIS.get(item["status"], "ℹ️")
        chunk = f"\n\n<b>#{item['id']} · {html.escape(item['created_at'])}</b>\n{emoji} Статус: {html.escape(status)}\n📝 Описание: {html.escape(item['description'][:500])}"
        if item.get("topic"):
            chunk += f"\n📂 Тема: {html.escape(item['topic'])}"
        if item.get("admin_comment"):
            chunk += f"\n💬 Комментарий администратора: {html.escape(item['admin_comment'])}"
        chunks.append(chunk)
    return "".join(chunks)


# ---------------------------------------------------------------------------
# Новая форма и команды
# ---------------------------------------------------------------------------

async def start_new_bug_form(
    bot: Bot,
    user_id: int,
    preserve_existing: bool,
) -> None:
    old_report = get_active_report(user_id, "bug")

    if preserve_existing and old_report:
        new_report = copy.deepcopy(old_report)
        new_report.photos = (
            new_report.photos + new_report.pending_photo_ids
        )[:MAX_PHOTOS]
        new_report.pending_photo_ids.clear()
        new_report.ignored_photo_count = 0
        new_report.mode = None
    else:
        new_report = Report()

    new_report.report_type = "bug"
    reports[(user_id, "bug")] = new_report
    save_draft(user_id, new_report)
    pending_bug_reset.discard(user_id)
    await show_form(bot, user_id, new_report)


async def open_bug_flow(bot: Bot, user_id: int) -> None:
    await cancel_photo_task(user_id)

    saved_report = get_active_report(user_id, "bug")
    has_previous_menu = bool(menu_ids(user_id, "report_bug"))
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
                "⚠️ Внимание, вы создали новое меню отправки багов. "
                "Старое меню будет удалено.\n"
                "Выберите, что сделать с заполненными полями."
            ),
            bug_reset_keyboard(),
        )
        return

    await start_new_bug_form(bot, user_id, preserve_existing=False)


async def open_scam_flow(bot: Bot, user_id: int) -> None:
    report = get_active_report(user_id, "scam")
    if report is None:
        report = Report(report_type="scam")
        reports[(user_id, "scam")] = report
    report.mode = None
    await show_form(bot, user_id, report)


async def open_idea_flow(bot: Bot, user_id: int) -> None:
    report = get_active_report(user_id, "idea")
    if report is None:
        report = Report(report_type="idea")
        reports[(user_id, "idea")] = report
    report.mode = None
    await show_form(bot, user_id, report)


async def open_bug_form_direct(bot: Bot, user_id: int) -> None:
    report = get_active_report(user_id, "bug")
    if report is None:
        report = Report(report_type="bug")
    reports[(user_id, "bug")] = report
    report.mode = None
    await show_form(bot, user_id, report)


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
        await open_bug_form_direct(bot, user_id)
        return
    if command.args and command.args.strip().lower() == "scam":
        await open_scam_flow(bot, user_id)
        return
    if command.args and command.args.strip().lower() == "idea":
        await open_idea_flow(bot, user_id)
        return

    await cancel_photo_task(user_id)
    await send_menu(
        bot,
        user_id,
        "home",
        "🏠 Главное меню. Выберите действие:",
        home_keyboard(is_admin(message.from_user.id)),
    )


@router.message(Command("bug"))
async def bug_command(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return

    if message.chat.type in {"group", "supergroup"}:
        if not bot_username:
            await message.reply(
                "⚠️ Не удалось открыть форму. Попробуйте позже."
            )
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


@router.message(Command("scam"))
async def scam_command(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    if message.chat.type in {"group", "supergroup"}:
        if not bot_username:
            await message.reply("⚠️ Не удалось открыть форму. Попробуйте позже.")
            return
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="сюда", url=f"https://t.me/{bot_username}?start=scam")
        ]])
        await message.reply("Если вы хотите отправить скам-репорт, нажмите сюда.", reply_markup=keyboard)
    elif message.chat.type == "private":
        await open_scam_flow(bot, message.from_user.id)


@router.message(Command("idea"))
async def idea_command(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    if message.chat.type in {"group", "supergroup"}:
        if not bot_username:
            await message.reply("⚠️ Не удалось открыть форму. Попробуйте позже.")
            return
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="сюда", url=f"https://t.me/{bot_username}?start=idea")]])
        await message.reply("Если вы хотите предложить идею для обновления Мемгифта, нажмите сюда.", reply_markup=keyboard)
    elif message.chat.type == "private":
        await open_idea_flow(bot, message.from_user.id)


@router.message(Command("cancel"))
async def cancel_command(message: Message, bot: Bot) -> None:
    if message.chat.type != "private" or not message.from_user:
        return

    user_id = message.from_user.id

    if is_admin(user_id) and user_id in admin_comments:
        pending = admin_comments.pop(user_id)
        try:
            await bot.edit_message_text(
                "↩️ Добавление комментария отменено.",
                chat_id=user_id,
                message_id=pending.prompt_message_id,
            )
        except TelegramBadRequest:
            pass
        return

    await cancel_photo_task(user_id)
    active_types = [kind for kind in ("bug", "scam", "idea") if get_active_report(user_id, kind)]
    report_type = active_types[-1] if active_types else "bug"
    for kind in active_types:
        delete_draft(user_id, kind)
    if not active_types:
        delete_draft(user_id)
    pending_bug_reset.discard(user_id)
    await delete_menus(bot, user_id, "report_bug")
    await delete_menus(bot, user_id, "report_scam")
    await delete_menus(bot, user_id, "report_idea")

    await send_menu(
        bot,
        user_id,
        "home",
        "🏠 Главное меню. Выберите действие:",
        home_keyboard(is_admin(user_id)),
    )


# ---------------------------------------------------------------------------
# Главное меню, история и подтверждение переноса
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
            "🏠 Главное меню. Выберите действие:",
            home_keyboard(is_admin(user_id)),
        )

    elif action == "report":
        await open_bug_flow(bot, user_id)

    elif action == "scam":
        await open_scam_flow(bot, user_id)

    elif action == "idea":
        await open_idea_flow(bot, user_id)

    elif action == "history":
        await cancel_photo_task(user_id)
        await send_menu(
            bot,
            user_id,
            "history",
            "📜 Выберите историю заявок:",
            history_keyboard(),
        )

    elif action == "quests":
        quest = get_quest()
        if not quest:
            await send_menu(bot, user_id, "quests", "🏆 <b>Квесты</b>\n\nСейчас активных квестов нет. Загляните позже!", quest_public_keyboard(), parse_mode="HTML")
        else:
            progress = quest_progress(user_id, quest)
            target = int(quest["required_count"])
            kind = {"bug": "🐛 баг-репортам", "scam": "🚨 скам-репортам", "idea": "💡 идеям для Мемгифта", "any": "📨 любым репортам"}.get(quest["report_type"], "репортам")
            filled = min(progress, target)
            bar = "" if target > 10 else "\n" + "🟩" * filled + "⬜️" * (target - filled)
            claims = get_quest_claim_count(quest["quest_key"])
            remaining_prizes = max(0, int(quest["winners_limit"]) - claims)
            body = (f"🏆 <b>{html.escape(quest.get('quest_name') or 'Активный конкурс')}</b>\n\n"
                    f"📌 Условие: получить одобрение {target} {kind}.\n"
                    f"📊 Ваш прогресс: <b>{min(progress, target)}/{target}</b>{bar}\n\n"
                    f"🎟 Забрано призов: <b>{claims}/{quest['winners_limit']}</b>\n"
                    f"🏅 Осталось призов: <b>{remaining_prizes}</b>")
            await send_menu(bot, user_id, "quests", body, quest_public_keyboard(), parse_mode="HTML")

    await callback.answer()


@router.callback_query(F.data.startswith("admquest:"))
async def admin_quest_callback(callback: CallbackQuery, bot: Bot) -> None:
    user_id = callback.from_user.id
    if not is_admin(user_id) or callback.message is None or callback.message.chat.type != "private":
        await callback.answer("⚠️ Недостаточно прав", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    if action == "panel":
        quest_admin_states.pop(user_id, None)
        ban_admin_states.pop(user_id, None)
        ban_targets.pop(user_id, None)
        broadcast_drafts.pop(user_id, None)
        await send_menu(bot, user_id, "admin", "⚙️ <b>Панель администратора</b>\n\nВыберите действие.", admin_root_keyboard(), parse_mode="HTML")
    elif action == "clear":
        await send_menu(bot, user_id, "admin", "⚠️ <b>Удалить все данные?</b>\n\nБудут удалены все репорты, черновики, меню и активный квест. Это действие нельзя отменить.", clear_confirm_keyboard(), parse_mode="HTML")
    elif action == "clear_yes":
        clear_all_data()
        reports.clear()
        quest_drafts.clear()
        quest_admin_states.clear()
        ban_admin_states.clear()
        ban_targets.clear()
        pending_bug_reset.clear()
        for task in list(photo_tasks.values()):
            if not task.done():
                task.cancel()
        photo_tasks.clear()
        await send_menu(bot, user_id, "admin", "✅ Все данные удалены.", admin_root_keyboard())
    elif action == "builder":
        if get_quest():
            await callback.answer("Сначала удалите текущий квест — активный квест может быть только один.", show_alert=True)
            return
        quest_drafts[user_id] = {"quest_name": None, "report_type": None, "required_count": None, "conditions_ready": False, "winners_limit": None, "prizes": [], "prize_rank": 1, "prizes_ready": False}
        await send_menu(bot, user_id, "admin", "🏆 <b>Конструктор квеста</b>\n\n1. Задайте условия\n2. Заполните приз\n3. Создайте квест", admin_quest_keyboard(quest_drafts[user_id]), parse_mode="HTML")
    elif action == "name":
        quest_admin_states[user_id] = "quest_name"
        await send_menu(bot, user_id, "admin", "🏷 Напишите название конкурса. Оно будет показано пользователям жирным шрифтом.", admin_back_keyboard())
    elif action == "winners":
        draft = quest_drafts.get(user_id)
        if not draft:
            await callback.answer("Сначала нажмите «Создать квест»", show_alert=True); return
        quest_admin_states[user_id] = "winners_limit"
        await send_menu(bot, user_id, "admin", "🎟 Сколько победителей может получить награду? Введите число от 1 до 10.", admin_back_keyboard())
    elif action == "conditions":
        quest_drafts.setdefault(user_id, {"report_type": None, "required_count": None, "conditions_ready": False, "prize_text": None, "prize_photo_id": None})
        await send_menu(bot, user_id, "admin", "📋 <b>Условия квеста</b>\n\nСначала выберите, какие одобренные репорты засчитывать:", quest_type_keyboard(), parse_mode="HTML")
    elif action.startswith("type:"):
        report_type = action.split(":", 1)[1]
        if report_type not in {"bug", "scam", "idea", "any"}:
            await callback.answer("Неизвестный тип", show_alert=True); return
        draft = quest_drafts.setdefault(user_id, {"prize_text": None, "prize_photo_id": None})
        draft.update(report_type=report_type, conditions_ready=False)
        quest_admin_states[user_id] = "condition_count"
        labels = {"bug": "баг-репортов", "scam": "скам-репортов", "idea": "идей для Мемгифта", "any": "любых репортов"}
        await send_menu(bot, user_id, "admin", f"🔢 Сколько одобренных {labels[report_type]} нужно?\n\nОтправьте целое число от 1 до 1000.", admin_back_keyboard())
    elif action == "conditions_done":
        draft = quest_drafts.get(user_id, {})
        if not draft.get("required_count"):
            await callback.answer("Сначала задайте условия", show_alert=True); return
        draft["conditions_ready"] = True
        await send_menu(bot, user_id, "admin", "✅ Условия сохранены.", admin_quest_keyboard(draft))
    elif action == "prize":
        draft = quest_drafts.get(user_id)
        if not draft or not draft.get("winners_limit"):
            await callback.answer("Сначала укажите количество выигрышей", show_alert=True); return
        rank = int(draft.get("prize_rank", 1))
        if rank > draft["winners_limit"]:
            await callback.answer("Все награды уже заполнены", show_alert=True); return
        draft.setdefault("current_prize", {"text": None, "photo_id": None})
        await send_menu(bot, user_id, "admin", f"🎁 <b>Напишите награду для {rank}-го выигравшего</b>\n\nДобавьте изображение, текст или оба варианта.", quest_prize_keyboard(draft["current_prize"]), parse_mode="HTML")
    elif action == "prize_photo":
        quest_admin_states[user_id] = "prize_photo"
        await send_menu(bot, user_id, "admin", "🖼️ Отправьте одно фото приза.", admin_back_keyboard())
    elif action == "prize_text":
        quest_admin_states[user_id] = "prize_text"
        await send_menu(bot, user_id, "admin", "✍️ Отправьте текст приза одним сообщением (до 1000 символов).", admin_back_keyboard())
    elif action == "prize_done":
        draft = quest_drafts.get(user_id, {})
        current = draft.get("current_prize", {})
        if not (current.get("text") or current.get("photo_id")):
            await callback.answer("Добавьте текст или фото", show_alert=True); return
        draft.setdefault("prizes", []).append(current)
        draft["prize_rank"] = int(draft.get("prize_rank", 1)) + 1
        draft.pop("current_prize", None)
        draft["prizes_ready"] = len(draft["prizes"]) >= int(draft.get("winners_limit", 0))
        if draft["prizes_ready"]:
            await send_menu(bot, user_id, "admin", "✅ Все награды заполнены.", admin_quest_keyboard(draft))
        else:
            rank = draft["prize_rank"]
            await send_menu(bot, user_id, "admin", f"✅ Награда сохранена. Теперь напишите награду для {rank}-го выигравшего.", quest_prize_keyboard({}))
    elif action == "create":
        draft = quest_drafts.get(user_id, {})
        if not (draft.get("quest_name") and draft.get("conditions_ready") and draft.get("required_count") and draft.get("prizes_ready")):
            await callback.answer("Сначала завершите условия и заполните приз", show_alert=True); return
        if get_quest():
            await callback.answer("Уже есть активный квест. Удалите его перед публикацией нового.", show_alert=True); return
        save_quest(draft)
        quest_drafts.pop(user_id, None)
        notice = f"🏆 Появился новый конкурс: <b>{html.escape(draft['quest_name'])}</b>. Загляните во вкладку «Квесты» в главном меню."
        for target_id in known_user_ids():
            try:
                await bot.send_message(target_id, notice, parse_mode="HTML")
            except TelegramForbiddenError:
                pass
        await send_menu(bot, user_id, "admin", "🎉 <b>Квест опубликован!</b> Он уже доступен пользователям в разделе «Квесты».", admin_root_keyboard(), parse_mode="HTML")
    elif action == "delete_quest":
        if not get_quest():
            await callback.answer("Активного квеста нет", show_alert=True)
            return
        await send_menu(bot, user_id, "admin", "🗑 Удалить активный квест? Пользовательский прогресс больше не будет показываться.", InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить квест", callback_data="admquest:delete_yes")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data="admquest:panel")],
        ]))
    elif action == "delete_yes":
        with sqlite3.connect(DATABASE_PATH) as connection:
            connection.execute("DELETE FROM quests")
        await send_menu(bot, user_id, "admin", "✅ Квест удалён.", admin_root_keyboard())
    elif action == "ban_menu":
        await send_menu(bot, user_id, "admin", "🚫 <b>Управление банами</b>\n\nМожно ограничить доступ на время или навсегда.", ban_menu_keyboard(), parse_mode="HTML")
    elif action == "ban_start":
        ban_admin_states[user_id] = "user_id"
        await send_menu(bot, user_id, "admin", "🆔 Отправьте Telegram ID пользователя, которого нужно забанить.", admin_back_keyboard())
    elif action == "unban_list":
        bans = list_bans()
        text = "✅ <b>Забаненные пользователи</b>\n\n" + ("\n".join(f"🆔 {ban['user_id']}" for ban in bans) if bans else "Сейчас забаненных нет.")
        await send_menu(bot, user_id, "admin", text, unban_keyboard(bans), parse_mode="HTML")
    elif action.startswith("unban:"):
        try:
            target_id = int(action.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        unban_user(target_id)
        bans = list_bans()
        await send_menu(bot, user_id, "admin", f"✅ Пользователь {target_id} разбанен.\n\nЗабаненных: {len(bans)}", unban_keyboard(bans))
    elif action == "history":
        approved, other = get_admin_history()
        lines = ["📚 <b>Нерассмотренные заявки</b>", "", "Нажмите номер, чтобы открыть заявку:"]
        lines.extend(f"#{row['id']}" for row in other)
        if not other:
            lines.append("Заявок пока нет.")
        await send_menu(bot, user_id, "admin", "\n".join(lines), admin_history_keyboard(approved, other), parse_mode="HTML")
    elif action == "db_export":
        payload = json.dumps(database_snapshot(), ensure_ascii=False, indent=2).encode("utf-8")
        await bot.send_document(user_id, BufferedInputFile(payload, filename="telegram_bot_database_backup.json"), caption="📤 Полная резервная копия БД. Для восстановления отправьте этот JSON-файл через «Восстановить БД».")
        await callback.answer("✅ Резервная копия сформирована")
        return
    elif action == "db_restore":
        ban_admin_states.pop(user_id, None)
        quest_admin_states[user_id] = "db_restore"
        await send_menu(bot, user_id, "admin", "📥 Отправьте файл резервной копии JSON или вставьте JSON-текст сообщением. Текущие данные будут заменены содержимым копии.", admin_back_keyboard())
    elif action == "broadcast_start":
        quest_admin_states[user_id] = "broadcast_text"
        await send_menu(bot, user_id, "admin", "📢 Напишите текст рассылки одним сообщением.", admin_back_keyboard())
    elif action == "broadcast_send":
        text = broadcast_drafts.pop(user_id, None)
        if not text:
            await callback.answer("Текст рассылки не найден", show_alert=True)
            return
        quest_admin_states.pop(user_id, None)
        sent = 0
        failed = 0
        for target_id in known_user_ids():
            try:
                await bot.send_message(target_id, text)
                sent += 1
            except TelegramRetryAfter as error:
                await asyncio.sleep(error.retry_after)
                try:
                    await bot.send_message(target_id, text)
                    sent += 1
                except (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter):
                    failed += 1
            except (TelegramForbiddenError, TelegramBadRequest):
                failed += 1
        await send_menu(bot, user_id, "admin", f"✅ Рассылка завершена. Доставлено: {sent}. Не доставлено: {failed}.", admin_root_keyboard())
    elif action == "broadcast_cancel":
        quest_admin_states.pop(user_id, None)
        broadcast_drafts.pop(user_id, None)
        await send_menu(bot, user_id, "admin", "Рассылка отменена.", admin_root_keyboard())
    elif action == "admins":
        dynamic_ids = sorted(all_admin_ids() - ADMIN_IDS)
        body = "👮 <b>Администраторы</b>\n\n" + ("\n".join(f"🆔 <code>{admin_id}</code>" for admin_id in dynamic_ids) if dynamic_ids else "Дополнительных администраторов пока нет.")
        await send_menu(bot, user_id, "admin", body, admin_manage_keyboard(), parse_mode="HTML")
    elif action in {"admin_add", "admin_remove"}:
        quest_admin_states[user_id] = "admin_add_id" if action == "admin_add" else "admin_remove_id"
        await send_menu(bot, user_id, "admin", "🆔 Отправьте Telegram ID пользователя.", admin_back_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("adminhist:"))
async def admin_history_callback(callback: CallbackQuery, bot: Bot) -> None:
    admin_id = callback.from_user.id
    if not is_admin(admin_id) or callback.message is None or callback.message.chat.type != "private":
        await callback.answer("⚠️ Недостаточно прав", show_alert=True)
        return
    if callback.data == "adminhist:noop":
        await callback.answer()
        return
    try:
        report_id = int(callback.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный номер заявки", show_alert=True)
        return
    data = get_report(report_id)
    if not data:
        await callback.answer("Заявка больше недоступна", show_alert=True)
        return
    delivered = await send_report_to_admins(bot, report_id, data, {admin_id})
    await callback.answer("✅ Заявка отправлена повторно" if delivered else "⚠️ Не удалось переотправить заявку", show_alert=not delivered)


@router.callback_query(F.data.startswith("history:"))
async def history_callback(callback: CallbackQuery, bot: Bot) -> None:
    if callback.message is None or callback.message.chat.type != "private":
        await callback.answer()
        return
    report_type = callback.data.split(":", 1)[1]
    if report_type not in {"bug", "scam", "idea"}:
        await callback.answer()
        return
    items = get_user_reports(callback.from_user.id, report_type)
    await send_menu(
        bot,
        callback.from_user.id,
        "history",
        build_history_text(items, report_type),
        history_keyboard(),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "home:scam")
async def home_scam_callback(callback: CallbackQuery, bot: Bot) -> None:
    await open_scam_flow(bot, callback.from_user.id)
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
            "⚠️ Это предупреждение уже устарело",
            show_alert=True,
        )
        return

    action = callback.data.split(":", 1)[1]

    if action == "new":
        delete_draft(user_id, "bug")
        await start_new_bug_form(
            bot,
            user_id,
            preserve_existing=False,
        )
    elif action == "transfer":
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
    user_id = callback.from_user.id
    report = get_active_report(user_id, "bug")

    if report:
        report.mode = None
        save_draft(user_id, report)
        await show_report_screen(
            bot,
            user_id,
            "📂 Выберите тему репорта:",
            topic_keyboard(),
            report.report_type,
        )

    await callback.answer()


@router.callback_query(F.data.startswith("topic:"))
async def topic_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    report = get_active_report(user_id, "bug")

    if report:
        try:
            topic_index = int(callback.data.split(":", 1)[1])
            report.topic = TOPICS[topic_index]
        except (ValueError, IndexError):
            await callback.answer("⚠️ Неизвестная тема", show_alert=True)
            return

        report.mode = None
        save_draft(user_id, report)
        await show_form(bot, user_id, report)

    await callback.answer()


@router.callback_query(F.data.startswith("form"))
async def form_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    requested_type = callback.data.partition(":")[2]
    report = get_active_report(user_id, requested_type) if requested_type in {"bug", "scam", "idea"} else None
    if report is None:
        report = next((get_active_report(user_id, kind) for kind in ("scam", "bug", "idea") if get_active_report(user_id, kind)), None)

    if report:
        report.mode = None
        save_draft(user_id, report)
        await show_form(bot, user_id, report)

    await callback.answer()


@router.callback_query(F.data.startswith("description:"))
async def description_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    requested_type = callback.data.partition(":")[2]
    report = get_active_report(user_id, requested_type) if requested_type in {"bug", "scam", "idea"} else None

    if report:
        report.mode = "description"
        save_draft(user_id, report)
        await show_report_screen(
            bot,
            user_id,
            (
                f"📝 Опишите {'скам' if report.report_type == 'scam' else ('идею для обновления Мемгифта' if report.report_type == 'idea' else 'баг')} одним сообщением. "
                f"Максимум — {MAX_DESCRIPTION_LENGTH} символов."
            ),
            back_keyboard(report.report_type),
            report.report_type,
        )

    await callback.answer()


@router.callback_query(F.data.startswith("photos:"))
async def photos_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    requested_type = callback.data.partition(":")[2]
    report = get_active_report(user_id, requested_type) if requested_type in {"bug", "scam", "idea"} else None

    if report:
        report.mode = "photos"
        report.pending_photo_ids.clear()
        report.ignored_photo_count = 0
        save_draft(user_id, report)

        await show_report_screen(
            bot,
            user_id,
            (
                "🖼️ Отправьте одно изображение. Можно прикрепить только один скриншот. "
                "После отправки бот вернёт вас к форме."
            ),
            back_keyboard(report.report_type),
            report.report_type,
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
    if is_admin(user_id) and quest_admin_states.get(user_id) == "prize_photo":
        draft = quest_drafts.get(user_id)
        if not draft:
            quest_admin_states.pop(user_id, None)
            return
        current = draft.setdefault("current_prize", {"text": None, "photo_id": None})
        current["photo_id"] = message.photo[-1].file_id
        quest_admin_states.pop(user_id, None)
        await send_menu(bot, user_id, "admin", f"✅ Фото для награды #{draft.get('prize_rank', 1)} добавлено.", quest_prize_keyboard(current))
        return
    report = next((reports.get((user_id, kind)) for kind in ("bug", "scam", "idea") if reports.get((user_id, kind)) and reports[(user_id, kind)].mode == "photos"), None)
    if not report:
        return

    photo_count = len(report.photos) + len(report.pending_photo_ids)

    if photo_count < MAX_PHOTOS:
        report.pending_photo_ids.append(message.photo[-1].file_id)
    else:
        report.ignored_photo_count += 1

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

    # Если администратор ожидается с комментарием, принимаем его текст.
    pending = admin_comments.get(user_id)

    if is_admin(user_id) and pending:
        comment = message.text.strip()

        if not comment:
            await message.reply("⚠️ Комментарий не может быть пустым.")
            return

        comment = comment[:MAX_COMMENT_LENGTH]
        data = get_report(pending.report_id)

        if not data or data["status"] != "pending":
            admin_comments.pop(user_id, None)
            await message.reply("⚠️ Заявка уже обработана или удалена.")
            return

        set_decision(
            pending.report_id,
            pending.decision,
            comment,
        )
        if pending.decision == "approved":
            await award_quest_if_complete(bot, int(data["user_id"]))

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
                "✅ Комментарий сохранён.",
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

    if is_admin(user_id) and quest_admin_states.get(user_id) == "db_restore":
        try:
            restore_database_snapshot(json.loads(message.text))
        except (ValueError, TypeError, json.JSONDecodeError) as error:
            await message.reply(f"⚠️ Не удалось восстановить БД: {error}")
            return
        quest_admin_states.pop(user_id, None)
        reports.clear()
        await send_menu(bot, user_id, "admin", "✅ БД восстановлена из JSON.", admin_root_keyboard())
        return

    admin_state = quest_admin_states.get(user_id)
    if is_admin(user_id) and admin_state == "broadcast_text":
        text = message.text.strip()
        if not text or len(text) > 4096:
            await message.reply("⚠️ Текст должен содержать от 1 до 4096 символов.")
            return
        broadcast_drafts[user_id] = text
        quest_admin_states[user_id] = "broadcast_confirm"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📢 Начать рассылку", callback_data="admquest:broadcast_send")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data="admquest:broadcast_cancel")],
        ])
        await send_menu(bot, user_id, "admin", f"Проверьте текст рассылки:\n\n{html.escape(text)}", keyboard, parse_mode="HTML")
        return
    if is_admin(user_id) and admin_state in {"admin_add_id", "admin_remove_id"}:
        raw_id = message.text.strip()
        if not raw_id.isdigit() or int(raw_id) <= 0:
            await message.reply("⚠️ Отправьте положительный числовой Telegram ID.")
            return
        target_id = int(raw_id)
        if admin_state == "admin_add_id":
            if is_admin(target_id):
                await message.reply("Этот пользователь уже администратор.")
                quest_admin_states.pop(user_id, None)
                return
            add_admin(target_id, user_id)
            result = f"✅ Пользователь {target_id} назначен администратором."
        else:
            if target_id in ADMIN_IDS:
                await message.reply("⚠️ Основного администратора снять нельзя.")
                return
            if not is_admin(target_id):
                await message.reply("Этот ID не найден среди дополнительных администраторов.")
                quest_admin_states.pop(user_id, None)
                return
            remove_admin(target_id)
            result = f"✅ Полномочия администратора у пользователя {target_id} сняты."
        quest_admin_states.pop(user_id, None)
        await send_menu(bot, user_id, "admin", result, admin_manage_keyboard())
        return

    ban_state = ban_admin_states.get(user_id)
    if is_admin(user_id) and ban_state == "user_id":
        raw_id = message.text.strip()
        if not raw_id.isdigit() or int(raw_id) <= 0:
            await message.reply("⚠️ Отправьте положительный числовой Telegram ID.")
            return
        target_id = int(raw_id)
        if target_id in all_admin_ids():
            await message.reply("⚠️ Нельзя забанить администратора бота.")
            return
        ban_targets[user_id] = target_id
        ban_admin_states[user_id] = "duration"
        await send_menu(bot, user_id, "admin", f"⏱ Укажите срок бана для пользователя <code>{target_id}</code>: число минут или слово «навсегда».", admin_back_keyboard(), parse_mode="HTML")
        return

    quest_state = quest_admin_states.get(user_id)
    if is_admin(user_id) and quest_state == "quest_name":
        name = message.text.strip()
        if not name or len(name) > 100:
            await message.reply("⚠️ Название должно содержать от 1 до 100 символов.")
            return
        draft = quest_drafts.get(user_id)
        if not draft:
            await message.reply("Сначала откройте создание конкурса.")
            quest_admin_states.pop(user_id, None)
            return
        draft["quest_name"] = name
        quest_admin_states.pop(user_id, None)
        await send_menu(bot, user_id, "admin", f"✅ Название сохранено: <b>{html.escape(name)}</b>", admin_quest_keyboard(draft), parse_mode="HTML")
        return
    if is_admin(user_id) and quest_state == "winners_limit":
        raw_count = message.text.strip()
        if not raw_count.isdigit() or not 1 <= int(raw_count) <= 10:
            await message.reply("⚠️ Введите число от 1 до 10.")
            return
        draft = quest_drafts.get(user_id)
        if not draft:
            await message.reply("Сначала откройте создание конкурса.")
            quest_admin_states.pop(user_id, None)
            return
        draft["winners_limit"] = int(raw_count)
        draft["prizes"] = []
        draft["prize_rank"] = 1
        draft["prizes_ready"] = False
        quest_admin_states.pop(user_id, None)
        await send_menu(bot, user_id, "admin", f"✅ Победителей: {raw_count}. Теперь заполните награды по порядку.", admin_quest_keyboard(draft))
        return
    if is_admin(user_id) and quest_state == "prize_text":
        text = message.text.strip()
        draft = quest_drafts.get(user_id)
        if not draft or not text:
            await message.reply("⚠️ Добавьте непустой текст награды.")
            return
        current = draft.setdefault("current_prize", {"text": None, "photo_id": None})
        current["text"] = text[:1000]
        quest_admin_states.pop(user_id, None)
        await send_menu(bot, user_id, "admin", f"✅ Текст награды #{draft.get('prize_rank', 1)} добавлен.", quest_prize_keyboard(current))
        return
    if is_admin(user_id) and ban_state == "duration":
        raw_duration = message.text.strip().lower()
        if raw_duration in {"навсегда", "навсегда!", "forever"}:
            duration = None
        elif raw_duration.isdigit() and 1 <= int(raw_duration) <= 525600:
            duration = int(raw_duration)
        else:
            await message.reply("⚠️ Укажите число минут от 1 до 525600 или напишите «навсегда».")
            return
        target_id = ban_targets.pop(user_id)
        save_ban(target_id, duration, user_id)
        ban_admin_states.pop(user_id, None)
        duration_text = "навсегда" if duration is None else f"на {duration} мин."
        await send_menu(bot, user_id, "admin", f"✅ Пользователь <code>{target_id}</code> забанен {duration_text}.", ban_menu_keyboard(), parse_mode="HTML")
        return

    if is_admin(user_id) and quest_state == "condition_count":
        raw_count = message.text.strip()
        if not raw_count.isdigit() or not 1 <= int(raw_count) <= 1000:
            await message.reply("⚠️ Введите целое число от 1 до 1000.")
            return
        draft = quest_drafts.setdefault(user_id, {})
        draft["required_count"] = int(raw_count)
        draft["conditions_ready"] = False
        quest_admin_states.pop(user_id, None)
        await send_menu(bot, user_id, "admin", f"🔢 Нужно одобрение репортов: <b>{raw_count}</b>\n\nНажмите «Ок», чтобы завершить условия.", InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Ок, условия готовы", callback_data="admquest:conditions_done")],
            [InlineKeyboardButton(text="⬅️ В панель", callback_data="admquest:panel")],
        ]), parse_mode="HTML")
        return
    report = next((reports.get((user_id, kind)) for kind in ("bug", "scam", "idea") if reports.get((user_id, kind)) and reports[(user_id, kind)].mode == "description"), None)
    if report is None:
        report = next((get_active_report(user_id, kind) for kind in ("bug", "scam", "idea") if get_active_report(user_id, kind)), None)
    if not report:
        return

    if report.mode == "description":
        description = message.text.strip()

        if not description:
            await message.reply("⚠️ Описание не может быть пустым.")
            return

        description_length = len(description)

        if description_length > MAX_DESCRIPTION_LENGTH:
            excess = description_length - MAX_DESCRIPTION_LENGTH
            await message.reply(
                f"⚠️ Описание превышает лимит на {excess} символов. "
                f"Максимум — {MAX_DESCRIPTION_LENGTH}. "
                "Сократите текст и отправьте его ещё раз."
            )
            return

        report.description = description
        report.mode = None
        save_draft(user_id, report)
        await show_form(bot, user_id, report)

    elif report.mode == "photos":
        await message.reply("🖼️ Прикрепите изображение сообщением или нажмите /cancel.")


@router.message(F.chat.type == "private", F.document)
async def private_document_message(message: Message, bot: Bot) -> None:
    if not message.from_user or not is_admin(message.from_user.id) or quest_admin_states.get(message.from_user.id) != "db_restore":
        return
    if not message.document or not message.document.file_name.lower().endswith(".json"):
        await message.reply("⚠️ Пришлите JSON-файл резервной копии.")
        return
    file_info = await bot.get_file(message.document.file_id)
    stream = await bot.download_file(file_info.file_path)
    try:
        restore_database_snapshot(json.loads(stream.getvalue().decode("utf-8")))
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as error:
        await message.reply(f"⚠️ Не удалось восстановить БД: {error}")
        return
    quest_admin_states.pop(message.from_user.id, None)
    reports.clear()
    await send_menu(bot, message.from_user.id, "admin", "✅ БД восстановлена из резервной копии.", admin_root_keyboard())


# ---------------------------------------------------------------------------
# Отправка репорта
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("submit"))
async def submit_callback(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    user_id = callback.from_user.id
    requested_type = callback.data.partition(":")[2]
    report = get_active_report(user_id, requested_type) if requested_type in {"bug", "scam", "idea"} else None
    if report is None:
        report = next((reports.get((user_id, kind)) for kind in ("bug", "scam", "idea") if reports.get((user_id, kind)) and reports[(user_id, kind)].description), None)
    if report is None:
        report = next((get_active_report(user_id, kind) for kind in ("bug", "scam", "idea") if get_active_report(user_id, kind)), None)

    if not report or not report.description or (report.report_type == "scam" and not report.photos) or (report.report_type == "bug" and not report.topic):
        await callback.answer(
            "⚠️ Сначала заполните обязательные поля и прикрепите изображение" if report and report.report_type == "scam" else ("⚠️ Сначала напишите текст идеи" if report and report.report_type == "idea" else "⚠️ Сначала заполните тему и описание"),
            show_alert=True,
        )
        return

    await cancel_photo_task(user_id)

    free_slots = MAX_PHOTOS - len(report.photos)
    report.photos.extend(report.pending_photo_ids[:free_slots])
    report.pending_photo_ids.clear()
    report.mode = None
    save_draft(user_id, report)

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
                "⚠️ Не удалось написать администраторам. "
                "Попросите их открыть личный чат с ботом и нажать /start, "
                "затем попробуйте снова."
            ),
        )
        await callback.answer(
            "⚠️ Бот не смог написать администраторам",
            show_alert=True,
        )
        return

    report_type = report.report_type
    delete_draft(user_id, report_type)
    await delete_menus(bot, user_id, f"report_{report_type}")

    await send_menu(
        bot,
        user_id,
        "home",
        f"✅ {'Скам-репорт' if report_type == 'scam' else ('Идея для Мемгифта' if report_type == 'idea' else 'Баг-репорт')} отправлен. Номер заявки: #{report_id}.",
        home_back_keyboard(),
    )
    await callback.answer("✅ Заявка отправлена")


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
        not is_admin(admin_id)
        or callback.message is None
        or callback.message.chat.type != "private"
    ):
        await callback.answer("⚠️ Недостаточно прав", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1]

    if action == "discuss" and len(parts) == 3:
        report_id = int(parts[2])
        data = get_report(report_id)
        if not data or data["status"] != "pending":
            await callback.answer("⚠️ Репорт не найден", show_alert=True)
            return
        try:
            await bot.send_message(data["user_id"], "Админ попросил обсудить репорт в лс @nebinary.")
        except TelegramForbiddenError:
            await callback.answer("⚠️ Пользователь не открыл чат с ботом", show_alert=True)
            return
        await callback.answer("✅ Сообщение отправлено")

    elif action == "review" and len(parts) == 4:
        decision = parts[2]
        report_id = int(parts[3])
        data = get_report(report_id)

        if not data or data["status"] != "pending":
            await callback.answer(
                "⚠️ Заявка уже обработана или удалена из истории",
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
                "⚠️ Заявка уже обработана или удалена",
                show_alert=True,
            )
            return

        if action == "comment":
            if admin_id in admin_comments:
                await callback.answer(
                    "⚠️ Сначала завершите или отмените текущий комментарий",
                    show_alert=True,
                )
                return

            prompt = await bot.send_message(
                admin_id,
                f"💬 Напишите комментарий к заявке #{report_id}:",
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
            if decision == "approved":
                await award_quest_if_complete(bot, int(data["user_id"]))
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

            await callback.answer("✅ Решение сохранено")

    elif action == "cancel_comment" and len(parts) == 3:
        report_id = int(parts[2])
        pending = admin_comments.get(admin_id)

        if pending and pending.report_id == report_id:
            admin_comments.pop(admin_id, None)

            try:
                await bot.edit_message_text(
                    "↩️ Добавление комментария отменено.",
                    chat_id=admin_id,
                    message_id=pending.prompt_message_id,
                )
            except TelegramBadRequest:
                pass

            await callback.answer("↩️ Отменено")
        else:
            await callback.answer("Нет активного комментария")

    else:
        await callback.answer()


@router.message(
    F.chat.type == "private",
    F.text.startswith("/"),
)
async def unknown_private_command(message: Message) -> None:
    if message.from_user and is_admin(message.from_user.id):
        await message.reply(
            "⚠️ Команда не распознана. Доступны /start, /bug, /scam, /idea и /cancel."
        )


@router.message(F.chat.type == "private")
async def private_other_message(message: Message) -> None:
    if (
        message.from_user
        and is_admin(message.from_user.id)
        and message.from_user.id in admin_comments
    ):
        await message.reply(
            "💬 Отправьте комментарий текстом или нажмите «Отменить»."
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
            BotCommand(command="scam", description="Отправить скам-репорт"),
            BotCommand(command="idea", description="Предложить идею для Мемгифта"),
            BotCommand(command="cancel", description="Отменить действие"),
        ],
        scope=BotCommandScopeAllPrivateChats(),
    )
    await bot.set_my_commands(
        [
            BotCommand(command="bug", description="Сообщить о баге"),
            BotCommand(command="scam", description="Сообщить о скаме"),
            BotCommand(command="idea", description="Предложить идею для Мемгифта"),
        ],
        scope=BotCommandScopeAllGroupChats(),
    )

    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    logger.info(
        "Бот запущен как @%s. Администраторы: %s",
        bot_username,
        sorted(all_admin_ids()),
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
