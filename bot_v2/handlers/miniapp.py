"""Хендлер WebApp-данных из Mini App (трекер, колесо баланса, задания, диагностика)."""
import json
import logging
from datetime import date

from aiogram import Router, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from bot_v2.config import Config
from bot_v2.db.models import (
    DiagResult, MuhasabaLog, Participant,
    TaskCompletion, TrackerRecord, User, WheelRecord,
)
from bot_v2.services.program import LEVEL_NAMES, LEVEL_WEEKS
from bot_v2.services.program_content import PROGRAM

logger = logging.getLogger(__name__)
router = Router(name="miniapp")


@router.message(F.web_app_data)
async def handle_webapp_data(message: Message, session: AsyncSession, bot=None, config: Config = None):
    try:
        payload = json.loads(message.web_app_data.data)
    except (json.JSONDecodeError, AttributeError):
        logger.warning("Invalid WebApp data from %s", message.from_user.id)
        return

    action = payload.get("action")
    uid = message.from_user.id

    if action == "save_tracker":
        await _save_tracker(session, uid, payload)
    elif action == "save_wheel":
        await _save_wheel(session, uid, payload)
    elif action == "check_task":
        await _check_task(session, uid, payload, bot, config)
    elif action == "open_lesson":
        await _send_full_lesson(session, uid, payload, message)
    elif action == "curator_report":
        await _send_curator_report(session, uid, payload, message, bot, config)
    elif action == "diag_complete":
        await _handle_diag_complete(session, uid, payload, message, bot, config)
    elif action == "review":
        await _handle_review(session, uid, payload, message, bot, config)
    else:
        logger.debug("Unknown WebApp action: %s", action)


async def _save_tracker(session: AsyncSession, user_id: int, payload: dict):
    today = date.today()
    habits = payload.get("habits", {})

    stmt = insert(TrackerRecord).values(user_id=user_id, date=today, habits=habits)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_tracker_day",
        set_={"habits": habits},
    )
    await session.execute(stmt)


async def _save_wheel(session: AsyncSession, user_id: int, payload: dict):
    scores = payload.get("scores", {})
    record = WheelRecord(user_id=user_id, scores=scores)
    session.add(record)


async def _check_task(session: AsyncSession, user_id: int, payload: dict, bot, config):
    """Отметить задание выполненным/невыполненным. Уведомить куратора при 100%."""
    level = payload.get("level")
    week = payload.get("week")
    task_index = payload.get("task_index")
    checked = payload.get("checked", True)
    total_tasks = payload.get("total_tasks", 0)

    if not all([level, week is not None, task_index is not None]):
        logger.warning("check_task: missing fields from %s: %s", user_id, payload)
        return

    if checked:
        stmt = insert(TaskCompletion).values(
            user_id=user_id, level=level, week=week, task_index=task_index
        ).on_conflict_do_nothing(constraint="uq_task_completion")
        await session.execute(stmt)
    else:
        stmt = delete(TaskCompletion).where(
            TaskCompletion.user_id == user_id,
            TaskCompletion.level == level,
            TaskCompletion.week == week,
            TaskCompletion.task_index == task_index,
        )
        await session.execute(stmt)

    if checked and total_tasks > 0:
        done_count_q = await session.execute(
            select(TaskCompletion).where(
                TaskCompletion.user_id == user_id,
                TaskCompletion.level == level,
                TaskCompletion.week == week,
            )
        )
        done_count = len(done_count_q.scalars().all())

        if done_count >= total_tasks:
            await _notify_all_tasks_done(session, user_id, level, week, bot, config)


async def _notify_all_tasks_done(session: AsyncSession, user_id: int, level: str, week: int, bot, config):
    """Уведомить куратора что участник выполнил все задания недели."""
    if not bot or not config:
        return

    user = await session.get(User, user_id)
    name = (user.name if user else None) or "Участник"
    username = f"@{user.username}" if user and user.username else f"id:{user_id}"

    level_name = LEVEL_NAMES.get(level, level)
    text = (
        f"✅ *Все задания выполнены*\n\n"
        f"👤 {name} ({username})\n"
        f"📍 {level_name} · Неделя {week}\n\n"
        f"Участник выполнил все задания текущей недели в Mini App."
    )

    for cid in (config.curator_ids or []):
        try:
            await bot.send_message(chat_id=cid, text=text, parse_mode="Markdown")
        except Exception as e:
            logger.warning("Cannot notify curator %s: %s", cid, e)


async def _send_curator_report(session: AsyncSession, user_id: int, payload: dict, message: Message, bot, config):
    """Участник отправляет отчёт куратору из Mini App."""
    user = await session.get(User, user_id)
    name = (user.name if user else None) or "Участник"
    username = f"@{user.username}" if user and user.username else f"id:{user_id}"

    level = payload.get("level", "")
    week = payload.get("week", 0)
    habits_done = payload.get("habitsDone", 0)
    habits_total = payload.get("habitsTotal", 0)
    tasks_done = payload.get("tasksDone", 0)
    tasks_total = payload.get("tasksTotal", 0)
    streak = payload.get("streak", 0)
    user_message = payload.get("message", "").strip()

    level_name = LEVEL_NAMES.get(level, level) if level else "—"

    habits_bar = "🟩" * habits_done + "⬜" * max(0, habits_total - habits_done)
    tasks_bar = "✅" * tasks_done + "⬜" * max(0, tasks_total - tasks_done)

    text = (
        f"📊 *Отчёт участника*\n\n"
        f"👤 {name} ({username})\n"
        f"📍 {level_name} · Неделя {week}\n"
        f"🔥 Стрик: {streak} дн.\n\n"
        f"*Привычки сегодня:* {habits_done}/{habits_total}\n{habits_bar}\n\n"
        f"*Задания недели:* {tasks_done}/{tasks_total}\n{tasks_bar}"
    )
    if user_message:
        text += f"\n\n💬 *Сообщение:* {user_message}"

    if bot and config:
        for cid in (config.curator_ids or []):
            try:
                await bot.send_message(chat_id=cid, text=text, parse_mode="Markdown")
            except Exception as e:
                logger.warning("Cannot send curator report to %s: %s", cid, e)

    await message.answer(
        "✅ Отчёт отправлен куратору! Альхамдулиллях 🌿\n\nПродолжай в том же духе — ты молодец.",
        parse_mode="Markdown"
    )


async def _send_full_lesson(session: AsyncSession, user_id: int, payload: dict, message: Message):
    """Отправить полный урок из бота когда студент нажимает 'Полный урок в боте'."""
    level = payload.get("level")
    week = payload.get("week")

    if not level or not week:
        logger.warning("open_lesson: missing level/week from %s", user_id)
        return

    lessons = PROGRAM.get(level, [])
    week_idx = int(week) - 1
    if week_idx < 0 or week_idx >= len(lessons):
        logger.warning("open_lesson: week %s out of range for level %s", week, level)
        return

    participant = await session.get(Participant, user_id)
    skill_level = (participant.vakt_level or "I") if participant else "I"

    lesson = lessons[week_idx]
    title = lesson.get("title", f"Неделя {week}")
    hadith = lesson.get("hadith", "")

    raw_text = lesson.get("text", "")
    if isinstance(raw_text, dict):
        text_body = raw_text.get(skill_level, raw_text.get("I", ""))
    else:
        text_body = raw_text

    raw_tasks = lesson.get("tasks", [])
    if isinstance(raw_tasks, dict):
        tasks_list = raw_tasks.get(skill_level, raw_tasks.get("I", []))
    else:
        tasks_list = raw_tasks
    tasks_str = "\n".join(f"  {t}" for t in tasks_list)

    level_name = LEVEL_NAMES.get(level, level)
    lesson_text = (
        f"*{title}*\n"
        f"_{level_name}_\n\n"
        f"📜 _{hadith}_\n\n"
        f"{text_body}\n\n"
        f"*Задания на эту неделю:*\n{tasks_str}"
    )

    if len(lesson_text) > 4096:
        lesson_text = lesson_text[:4090] + "…"

    try:
        await message.answer(lesson_text, parse_mode="Markdown")
    except Exception:
        plain = lesson_text.replace("*", "").replace("_", "")
        try:
            await message.answer(plain)
        except Exception as e:
            logger.warning("Cannot send full lesson to %s: %s", user_id, e)


# ── Диагностика завершена (из миниаппа) ─────────────────────────────────────

async def _handle_diag_complete(
    session: AsyncSession, user_id: int, payload: dict,
    message: Message, bot, config
) -> None:
    """Пользователь прошёл диагностику в миниаппе. Сохраняем DiagResult, отвечаем тарифом."""
    level_key = payload.get("level", "А")
    pct = payload.get("pct", 0)
    word = payload.get("word", "")
    scores = payload.get("scores") or []

    if level_key not in ("А", "Б", "В", "Г"):
        level_key = "А"
    try:
        pct = max(0, min(100, int(pct)))
    except (ValueError, TypeError):
        pct = 0

    try:
        diag = DiagResult(
            user_id=user_id,
            scores=scores if isinstance(scores, list) else [],
            level_key=level_key,
            pct=pct,
        )
        session.add(diag)
        await session.flush()
        logger.info("DiagResult saved: user_id=%s level=%s pct=%s", user_id, level_key, pct)
    except Exception as e:
        logger.error("DiagResult save error user_id=%s: %s", user_id, e)

    tariff_map = {
        "А": ("vakt",    "🌱 ВАКТ — 6 недель · 1 500 ₽",   "Начни с основ: ният, Фаджр, ритм дня"),
        "Б": ("s1_full", "📗 Сезон 1 · IQ Barakah",         "Углублённая работа над идентичностью и средой"),
        "В": ("s3_full", "🏆 IQ Barakah · 3 сезона",        "Полный путь — от основ до наследия"),
        "Г": ("s3_full", "🏆 IQ Barakah · 3 сезона",        "Полный путь — от основ до наследия"),
    }
    tariff_id, tariff_name, tariff_desc = tariff_map.get(level_key, tariff_map["А"])

    text = (
        f"✅ *Диагностика завершена!*\n\n"
        f"📊 Потенциал: *{pct}%* — {word}\n"
        f"🎯 Рекомендованный уровень: *{level_key}*\n\n"
        f"_{tariff_desc}_\n\n"
        f"👇 Выбери формат, чтобы начать:"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🌿 {tariff_name}", callback_data=f"tariff:{tariff_id}")],
        [InlineKeyboardButton(text="🎓 Все тарифы", callback_data="show_tariffs")],
    ])

    try:
        await message.answer(text, parse_mode="Markdown", reply_markup=kb)
    except Exception as e:
        logger.error("diag_complete answer error user_id=%s: %s", user_id, e)

    if bot and config:
        user = await session.get(User, user_id)
        name = (user.name if user else None) or str(user_id)
        for cid in (config.curator_ids or []):
            try:
                await bot.send_message(
                    chat_id=cid,
                    text=(
                        f"🎯 *Диагностика завершена*\n\n"
                        f"👤 {name} (`{user_id}`)\n"
                        f"📊 Потенциал: {pct}% — {word}\n"
                        f"🎯 Уровень: *{level_key}*\n"
                        f"📦 Рекомендован: {tariff_name}"
                    ),
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning("Cannot notify curator %s: %s", cid, e)


# ── Мухасаба (отзыв за неделю из миниаппа) ──────────────────────────────────

async def _handle_review(
    session: AsyncSession, user_id: int, payload: dict,
    message: Message, bot, config
) -> None:
    """Пользователь сдал самоотчёт через миниапп. Сохраняем MuhasabaLog."""
    week = payload.get("week", 0)
    emoji = payload.get("emoji", "")
    task_rating = payload.get("task", 0)
    useful_rating = payload.get("useful", 0)
    text_answer = payload.get("text", "")
    insight = payload.get("insight", "")

    answers = [
        {"q": "Настроение недели", "a": emoji},
        {"q": "Выполнение задания", "a": task_rating},
        {"q": "Полезность", "a": useful_rating},
        {"q": "Что получилось / что было сложно", "a": text_answer},
        {"q": "Главный инсайт", "a": insight},
    ]

    try:
        log = MuhasabaLog(user_id=user_id, answers=answers)
        session.add(log)
        await session.flush()
        logger.info("MuhasabaLog saved: user_id=%s week=%s", user_id, week)
    except Exception as e:
        logger.error("MuhasabaLog save error user_id=%s: %s", user_id, e)

    if bot and config:
        user = await session.get(User, user_id)
        name = (user.name if user else None) or str(user_id)
        participant = await session.get(Participant, user_id)
        level_info = (
            f"Уровень {participant.level} · Неделя {participant.week}"
            if participant else "—"
        )
        for cid in (config.curator_ids or []):
            try:
                await bot.send_message(
                    chat_id=cid,
                    text=(
                        f"✍️ *Самоотчёт недели*\n\n"
                        f"👤 {name} (`{user_id}`)\n"
                        f"📍 {level_info}\n\n"
                        f"{emoji} Настроение\n"
                        f"✅ Задание: {task_rating}/5\n"
                        f"💡 Полезность: {useful_rating}/5\n\n"
                        f"📝 {text_answer}\n\n"
                        f"🌟 Инсайт: _{insight}_"
                    ),
                    parse_mode="Markdown",
                )
            except Exception as e:
                logger.warning("Cannot notify curator %s: %s", cid, e)
