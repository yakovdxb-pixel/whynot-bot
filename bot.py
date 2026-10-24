"""
WHY NOT? OS — Telegram bot (@whynotagencybot).

Everything works against Postgres (db.models); the Mini App is the main UI.
The old sqlite "Agency" bot (reply-keyboard menus, /join, /my, KPI, brief…)
was removed in 2026-10 — its data lived in a container-local agency.db that
was wiped on every deploy.
"""
import logging
import os
import re
from datetime import timezone, timedelta
from telegram import (
    Update, InlineKeyboardMarkup, InlineKeyboardButton, ForceReply,
    ReplyKeyboardRemove, WebAppInfo, MenuButtonWebApp, BotCommand
)
from telegram.ext import (
    Application, CommandHandler, ContextTypes,
    MessageHandler, filters, CallbackQueryHandler, MessageReactionHandler
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

TOKEN = os.getenv('BOT_TOKEN')
# the team works in Tashkent: times in messages are Tashkent time (DB stores UTC)
_TASHKENT = timezone(timedelta(hours=5))
WEBAPP_URL = os.getenv("WEBAPP_URL") or "https://worker-production-7137.up.railway.app/webapp"


# ── /start ──────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.effective_message
    if chat.type in ['group', 'supergroup']:
        # Also clears the old sqlite-bot reply keyboard left in some groups.
        await msg.reply_text(
            "👋 Я бот WHY NOT? OS.\n\n"
            "Привязать эту тему к проекту: /bind\n"
            "Файлы для задач присылайте прямо в привязанную тему.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    role = await _pg_role(update.effective_user.id)
    if not role:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🚀 Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))
        ]])
        await msg.reply_text(
            "👋 *WHY NOT? OS*\n\nЗадачи, контент-план и команда — в приложении 👇",
            parse_mode='Markdown', reply_markup=kb,
        )
        return
    if role in MANAGER_ROLES:
        hint = ("Планы, задачи, сроки и загрузка команды — в приложении.\n"
                "Здесь — проверка работ: «👀 На проверке» покажет присланные файлы "
                "с кнопками «✅ Принять / 🔄 Правки».")
    else:
        hint = ("Твои задачи и сроки — в приложении.\n"
                "Готово? Жми «📤 Сдать работу», выбери задачу и пришли файл или ссылку — "
                "AM проверит его в теме проекта.")
    await msg.reply_text(f"👋 WHY NOT? OS\n\n{hint}", reply_markup=_menu_kb(role))


async def _pg_role(telegram_id: int):
    """Look up a user's WHY NOT? OS (Postgres) role. None if not registered."""
    try:
        from db.models import AsyncSessionLocal, User
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            row = (await s.execute(
                select(User.role, User.is_active).where(User.telegram_id == telegram_id)
            )).first()
        if row and row[1]:
            return row[0]
    except Exception as e:
        logger.warning(f"_pg_role failed: {e}")
    return None


# ✍ is the documented "→ references" reaction (free set); 🏆 and the old Premium-only
# 📌 📎 ⭐ keep working too (a fallback — the buttons under a file are the main way).
# ✅ is NOT one: people read it as «принято». ✍ comes with or without U+FE0F.
REF_EMOJI = {"✍", "✍️", "🏆", "📌", "📎", "⭐"}
ANON_ADMIN_ID = 1087968824          # @GroupAnonymousBot: an admin posting anonymously


async def group_media_log(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remember photos/files posted in group topics so a reaction can pick them as references."""
    msg = update.effective_message
    if not msg or update.effective_chat.type not in ("group", "supergroup"):
        return
    fid = kind = mime = fname = None
    if msg.photo:
        fid, kind = msg.photo[-1].file_id, "photo"
    elif msg.video:
        fid, kind, mime, fname = msg.video.file_id, "video", msg.video.mime_type, msg.video.file_name
    elif msg.document:
        d = msg.document
        fid, kind, mime, fname = d.file_id, "document", d.mime_type, d.file_name
    if not fid:
        return
    try:
        from db.models import AsyncSessionLocal, GroupMedia
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            exists = (await s.execute(select(GroupMedia.id).where(
                GroupMedia.chat_id == update.effective_chat.id,
                GroupMedia.message_id == msg.message_id))).scalar_one_or_none()
            if exists:
                return
            s.add(GroupMedia(chat_id=update.effective_chat.id, message_id=msg.message_id,
                             thread_id=_thread_of(msg),
                             tg_file_id=fid, kind=kind, mime=mime, file_name=fname))
            await s.commit()
    except Exception as e:
        logger.warning(f"group_media_log: {e}")


async def reaction_ref(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """React to a group photo/video/file with ✍ (also 🏆, 📌, 📎, ⭐) → it lands in the project's references. Un-react removes it."""
    r = update.message_reaction
    if not r or not r.chat:
        return
    logger.info("reaction msg=%s old=%s new=%s", r.message_id,
                [getattr(e, "emoji", None) or e.type for e in (r.old_reaction or [])],
                [getattr(e, "emoji", None) or e.type for e in (r.new_reaction or [])])
    old = {e.emoji for e in (r.old_reaction or []) if getattr(e, "emoji", None)}
    new = {e.emoji for e in (r.new_reaction or []) if getattr(e, "emoji", None)}
    added = (new & REF_EMOJI) - old
    removed = (old & REF_EMOJI) - new
    if not (added or removed):
        return
    actor = r.user.id if r.user else None
    if actor and await _pg_role(actor) not in ("admin", "am", "director"):
        return
    try:
        from db.models import (AsyncSessionLocal, GroupMedia, ProjectChat,
                               ReferenceItem, User)
        from sqlalchemy import select, delete as sa_delete
        async with AsyncSessionLocal() as s:
            gm = (await s.execute(select(GroupMedia).where(
                GroupMedia.chat_id == r.chat.id,
                GroupMedia.message_id == r.message_id))).scalar_one_or_none()
            if not gm:
                return
            proj = await _topic_project(s, r.chat.id, gm.thread_id, bool(getattr(r.chat, "is_forum", False)))
            if not proj:
                return
            uid = (await s.execute(select(User.id).where(User.telegram_id == actor))).scalar_one_or_none()
            existing = (await s.execute(select(ReferenceItem).where(
                ReferenceItem.project_id == proj,
                ReferenceItem.tg_chat_id == r.chat.id,
                ReferenceItem.tg_message_id == r.message_id))).scalar_one_or_none()
            if added and not existing:
                s.add(ReferenceItem(project_id=proj, kind="file", tg_file_id=gm.tg_file_id,
                                    mime=gm.mime, file_name=gm.file_name or "фото",
                                    tg_chat_id=r.chat.id, tg_message_id=r.message_id,
                                    added_by=uid))
                await s.commit()
            elif removed and existing:
                await s.execute(sa_delete(ReferenceItem).where(ReferenceItem.id == existing.id))
                await s.commit()
    except Exception as e:
        logger.warning(f"reaction_ref: {e}")


SUBMIT_STATUSES = ("pending", "in_progress", "revision", "overdue", "review")   # a new file = new version
BATCH_SECONDS = 120          # files of one person in one topic within 2 min = one answer, one version
PROMPT_TTL = 600             # an unanswered «что это?» disappears after 10 min
BIG_VIDEO = 200 * 1024 * 1024


def _once_a_day(context, key):
    """True the first time `key` is seen today (Tashkent) — for «тема не привязана» notices."""
    seen = context.chat_data.setdefault("daily", {})
    today = _tk_now().strftime("%Y-%m-%d")
    if seen.get(key) == today:
        return False
    seen[key] = today
    return True


def _is_anonymous(msg, chat):
    """An admin with «Анонимность» on: from = GroupAnonymousBot, sender_chat = the group."""
    return bool((msg.from_user and msg.from_user.id == ANON_ADMIN_ID)
                or (msg.sender_chat and msg.sender_chat.id == chat.id))


async def _warn_anonymous(context, msg, chat):
    if _once_a_day(context, f"anon_{_thread_of(msg)}"):
        await context.bot.send_message(
            chat.id, "🕶 Сообщение анонимное — я не знаю, кто это, и не могу засчитать файл или правку.\n"
                     "Отключите «Анонимность» в правах админа (Настройки группы → Администраторы).",
            message_thread_id=_thread_of(msg))


def _file_of(msg):
    if msg.photo:
        f = msg.photo[-1]
        return {"file_id": f.file_id, "file_type": "photo", "mime": "image/jpeg", "file_name": None,
                "size": f.file_size or 0, "msg_id": msg.message_id}
    if msg.video:
        v = msg.video
        return {"file_id": v.file_id, "file_type": "video", "mime": v.mime_type, "file_name": v.file_name,
                "size": v.file_size or 0, "msg_id": msg.message_id}
    if msg.document:
        d = msg.document
        return {"file_id": d.file_id, "file_type": "document", "mime": d.mime_type, "file_name": d.file_name,
                "size": d.file_size or 0, "msg_id": msg.message_id}
    return None


def _file_kb(tasks, big):
    """Executor with tasks here: hand in to one of them / references / raw footage / no.
    Everyone else (AM, director, admin, no tasks): references / no."""
    rows = []
    src = [InlineKeyboardButton("📁 Это исходник", callback_data="fb_src_0")]
    if tasks and big:
        rows.append(src)          # a 200 MB+ video is almost always raw footage
    for tid, title in tasks:
        rows.append([InlineKeyboardButton(f"📤 Сдать в «{title}»"[:64], callback_data=f"fb_sub_{tid}")])
    tail = [InlineKeyboardButton("📌 В референсы", callback_data="fb_ref_0")]
    if tasks and not big:
        tail.append(src[0])
    rows.append(tail)
    rows.append([InlineKeyboardButton("✖ Не надо", callback_data="fb_no_0")])
    return InlineKeyboardMarkup(rows)


async def submit_file_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A photo / video / file in a group topic. Not every file is a hand-in, so the bot asks
    under it, with buttons: hand in to my task / references / raw footage / no. Files of one
    person in one topic within 2 minutes get ONE question (and become one version)."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or chat.type not in ("group", "supergroup"):
        return
    f = _file_of(msg)
    if not f:
        return
    if _is_anonymous(msg, chat):
        await _warn_anonymous(context, msg, chat)
        return
    thread = _thread_of(msg)
    who = update.effective_user.id
    now = _tk_now().timestamp()

    # same person, same topic, within 2 min → add to the open question
    bkey = f"batch_{thread}_{who}"
    b = context.chat_data.get(bkey)
    if b and not b.get("done") and now - b["last"] <= BATCH_SECONDS and context.chat_data.get(f"fb_{b['mid']}") is b:
        b["files"].append(f)
        b["last"] = now
        big = any(x["file_type"] in ("video", "document") and x["size"] >= BIG_VIDEO for x in b["files"])
        try:
            await context.bot.edit_message_text(
                f"📎 Файлов: {len(b['files'])}. Что это?", chat_id=chat.id, message_id=b["mid"],
                reply_markup=_file_kb(b["tasks"], big))
        except Exception:
            pass
        return

    try:
        from db.models import AsyncSessionLocal, Task, TaskAssignee, User
        from sqlalchemy import select, or_
        async with AsyncSessionLocal() as s:
            pid = await _topic_project(s, chat.id, thread, bool(chat.is_forum))
            if not pid:
                if chat.is_forum and _once_a_day(context, f"unbound_{thread}"):
                    await msg.reply_text("📌 Эта тема не привязана к проекту — файлы отсюда не попадут в задачи.\n"
                                         "AM: напишите здесь /bind")
                return
            me = (await s.execute(select(User).where(User.telegram_id == who))).scalar_one_or_none()
            tasks = []
            if me and me.is_active and me.role not in MANAGER_ROLES:
                mine = select(TaskAssignee.task_id).where(TaskAssignee.user_id == me.id)
                tasks = [tuple(r) for r in (await s.execute(select(Task.id, Task.title).where(
                    Task.project_id == pid, Task.status.in_(SUBMIT_STATUSES),
                    or_(Task.assignee_id == me.id, Task.id.in_(mine)))
                    .order_by(Task.priority != "urgent", Task.deadline.is_(None), Task.deadline)
                    .limit(8))).all()]
    except Exception as e:
        logger.warning(f"submit_file_prompt: {e}")
        return

    big = f["file_type"] in ("video", "document") and f["size"] >= BIG_VIDEO
    ask = await msg.reply_text("📎 Что это?", reply_markup=_file_kb(tasks, big))
    b = {"mid": ask.message_id, "owner": who, "project_id": pid, "tasks": tasks, "files": [f],
         "last": now, "done": False, "chat_id": chat.id}
    context.chat_data[bkey] = b
    context.chat_data[f"fb_{ask.message_id}"] = b
    if context.job_queue:
        context.job_queue.run_once(_expire_file_prompt, PROMPT_TTL, chat_id=chat.id,
                                   data={"mid": ask.message_id}, name=f"fbexp_{chat.id}_{ask.message_id}")


async def _expire_file_prompt(context: ContextTypes.DEFAULT_TYPE):
    """Nobody pressed anything in 10 min — remove the question."""
    mid = context.job.data["mid"]
    b = context.chat_data.pop(f"fb_{mid}", None) if context.chat_data is not None else None
    if b and not b.get("done"):
        b["done"] = True
        try:
            await context.bot.delete_message(context.job.chat_id, mid)
        except Exception:
            pass


async def file_choice_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """📤 Сдать в «…» / 📌 В референсы / 📁 Это исходник / ✖ Не надо under a file."""
    q = update.callback_query
    m = re.match(r"^fb_(sub|ref|src|no)_(\d+)$", q.data or "")
    if not m:
        await q.answer()
        return
    mid, action, tid = q.message.message_id, m.group(1), int(m.group(2))
    b = context.chat_data.get(f"fb_{mid}")
    if not b or b.get("done"):
        await q.answer("Уже решено или кнопка устарела", show_alert=True)
        try:
            await q.message.delete()
        except Exception:
            pass
        return
    presser = q.from_user.id
    role = await _pg_role(presser)
    is_mgr = role in MANAGER_ROLES
    if action == "ref" and not is_mgr:
        await q.answer("В референсы сохраняет AM, директор или админ", show_alert=True)
        return
    if action in ("sub", "src") and presser != b["owner"]:
        await q.answer("Это решает тот, кто прислал файл", show_alert=True)
        return
    if action == "no" and presser != b["owner"] and not is_mgr:
        await q.answer("Это решает тот, кто прислал файл, или AM", show_alert=True)
        return
    b["done"] = True
    context.chat_data.pop(f"fb_{mid}", None)
    name = await _user_name(presser) or q.from_user.first_name

    if action == "no":
        await q.answer("Ок")
        try:
            await q.message.delete()
        except Exception:
            await q.edit_message_text("✖")
        return
    if action == "src":
        await q.answer("Отмечено как исходник")
        await q.edit_message_text(f"📁 Исходник · {name}")
        return
    if action == "ref":
        try:
            from db.models import AsyncSessionLocal, ReferenceItem, User
            from sqlalchemy import select
            async with AsyncSessionLocal() as s:
                uid = (await s.execute(select(User.id).where(User.telegram_id == presser))).scalar_one_or_none()
                for x in b["files"]:
                    exists = (await s.execute(select(ReferenceItem.id).where(
                        ReferenceItem.project_id == b["project_id"], ReferenceItem.tg_chat_id == b["chat_id"],
                        ReferenceItem.tg_message_id == x["msg_id"]))).first()
                    if not exists:
                        s.add(ReferenceItem(project_id=b["project_id"], kind="file", tg_file_id=x["file_id"],
                                            mime=x["mime"], file_name=x["file_name"] or {"photo": "фото", "video": "видео"}.get(x["file_type"], "файл"),
                                            tg_chat_id=b["chat_id"], tg_message_id=x["msg_id"], added_by=uid))
                await s.commit()
        except Exception as e:
            logger.warning(f"file_choice ref: {e}")
            await q.answer("Не получилось сохранить", show_alert=True)
            b["done"] = False
            context.chat_data[f"fb_{mid}"] = b
            return
        await q.answer("В референсах ✅")
        await q.edit_message_text(f"📌 В референсах · {name}" + (f" ({len(b['files'])})" if len(b["files"]) > 1 else ""))
        return
    # hand-in: all files of the batch = ONE version
    pending = {**b["files"][0], "from_user": b["owner"], "project_id": b["project_id"], "chat_id": b["chat_id"]}
    res = await _submit_from_group(context, tid, pending, extra=b["files"][1:])
    if not res:
        await q.answer("Задача не найдена или уже закрыта", show_alert=True)
        return
    task, version = res
    await _set_review_link(task.id, q.message.chat_id, q.message.message_id)
    await q.answer(f"Сдано: версия {version}")
    await q.edit_message_text(f"📤 Версия {version} · «{task.title}» — на проверке",
                              reply_markup=_review_kb(task.id))


async def _user_name(tg_id):
    try:
        from db.models import AsyncSessionLocal, User
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            return (await s.execute(select(User.full_name).where(User.telegram_id == tg_id))).scalar_one_or_none()
    except Exception:
        return None


async def _submit_from_group(context, task_id, pending, extra=()):
    """Attach a file posted in the topic to a task as its next version (status → review);
    the rest of the batch goes to the task's references. Tells the AM in charge and offers
    the executor their next task. Returns (task, version)."""
    try:
        from db.models import AsyncSessionLocal, Task, User, Project, Client, ReferenceItem
        from sqlalchemy import select
        from datetime import datetime as _dt, timezone as _tz
        async with AsyncSessionLocal() as s:
            task = (await s.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
            if not task or task.status not in SUBMIT_STATUSES:
                return None
            task.file_id, task.file_type = pending["file_id"], pending["file_type"]
            task.status = "review"
            task.submitted_at = _dt.now(_tz.utc)
            task.accepted_at = task.accepted_at or task.submitted_at
            await s.commit()
            await _log_task_status(s, task.id, "review", pending["from_user"])
            version = await _task_version(s, task.id)
            uid = (await s.execute(select(User.id).where(User.telegram_id == pending["from_user"]))).scalar_one_or_none()
            for i, x in enumerate(extra, 2):
                s.add(ReferenceItem(task_id=task.id, kind="file", tg_file_id=x["file_id"], mime=x["mime"],
                                    file_name=x["file_name"] or f"Версия {version} · файл {i}",
                                    tg_chat_id=pending["chat_id"], tg_message_id=x["msg_id"], added_by=uid))
            await s.commit()
            who = (await s.execute(select(User.full_name).where(
                User.telegram_id == pending["from_user"]))).scalar_one_or_none() or "Кто-то"
            cname = None
            if task.project_id:
                cname = (await s.execute(select(Client.name).join(Project, Project.client_id == Client.id)
                         .where(Project.id == task.project_id))).scalar_one_or_none()
            n_files = 1 + len(extra)
            for tg in await _project_am_tgs(s, task.project_id):
                if tg == pending["from_user"]:
                    continue
                try:
                    await context.bot.send_message(
                        tg, f"📎 {who} сдал «{task.title}»" + (f" по клиенту {cname}" if cname else "")
                        + f" — версия {version}" + (f" ({n_files} файла)" if n_files > 1 else "")
                        + ". Файл в теме проекта.", reply_markup=_review_kb(task.id))
                except Exception:
                    pass
            await _suggest_next(context, s, task)
            return task, version
    except Exception as e:
        logger.warning(f"_submit_from_group: {e}")
        return None


async def stale_file_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Buttons from the previous version of the file flow."""
    q = update.callback_query
    await q.answer("Кнопка устарела — пришли файл ещё раз", show_alert=True)
    try:
        await q.edit_message_reply_markup(None)
    except Exception:
        pass


async def where_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/where — which project this topic is bound to."""
    msg, chat = update.effective_message, update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("/where работает в теме группы.")
        return
    try:
        from db.models import AsyncSessionLocal, Project, Client
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            pid = await _topic_project(s, chat.id, _thread_of(msg), bool(chat.is_forum))
            row = (await s.execute(select(Project.name, Client.name).join(
                Client, Client.id == Project.client_id, isouter=True).where(Project.id == pid))).first() if pid else None
    except Exception as e:
        logger.warning(f"where_cmd: {e}")
        return
    if row:
        await msg.reply_text(f"📍 Эта тема привязана к проекту «{row[0]}»" + (f" · клиент {row[1]}" if row[1] else "") + ".")
    else:
        await msg.reply_text("📍 Эта тема ни к чему не привязана. AM: /bind")


# ── AM review right in the group: ✅ Принять / 🔄 Правки under a submitted file ──
# Watching a video is easier in Telegram than in the Mini App, so the verdict is given
# here and lands in the app. Every file handed in = a new version (count of «review»
# events). «🔄 Правки» collects the AM's replies one by one; «📨 Отправить» sends them
# to the executor as ONE message and records one revision (status_events → counter).

MANAGER_ROLES = ("admin", "am", "director")


def _review_kb(task_id, client=False):
    if client:   # the AM sent it to the client and waits for their answer
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Клиент принял", callback_data=f"rvok_{task_id}"),
            InlineKeyboardButton("🔥 Правки клиента", callback_data=f"rvfix_{task_id}"),
        ]])
    rows = [
        [InlineKeyboardButton("✅ Принять", callback_data=f"rvok_{task_id}"),
         InlineKeyboardButton("🔄 Правки", callback_data=f"rvfix_{task_id}")],
        [InlineKeyboardButton("🕓 На утверждении у клиента", callback_data=f"rvcli_{task_id}")],
    ]
    return InlineKeyboardMarkup(rows)


def _eta_kb(task_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("▶️ Беру сейчас", callback_data=f"etanow_{task_id}"),
        InlineKeyboardButton("⏰ Укажу время", callback_data=f"etaset_{task_id}"),
    ]])


def _collect_kb(n):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"📨 Отправить исполнителю ({n})", callback_data="rvsend"),
        InlineKeyboardButton("✖ Отмена", callback_data="rvcancel"),
    ]])


async def _log_task_status(s, task_id, status, actor_tg):
    """Append to status_events like the API's _log_status (best-effort)."""
    try:
        from db.models import StatusEvent, User
        from sqlalchemy import select
        uid = (await s.execute(select(User.id).where(User.telegram_id == actor_tg))).scalar_one_or_none()
        s.add(StatusEvent(entity="task", entity_id=task_id, status=status, actor_id=uid))
        await s.commit()
    except Exception as e:
        await s.rollback()
        logger.warning(f"status log failed (task/{task_id}): {e}")


async def _task_version(s, task_id):
    """Version of the work = how many times it was handed in for review."""
    from db.models import StatusEvent
    from sqlalchemy import select, func
    n = (await s.execute(select(func.count()).select_from(StatusEvent).where(
        StatusEvent.entity == "task", StatusEvent.entity_id == task_id,
        StatusEvent.status == "review"))).scalar_one()
    return max(n, 1)


class _Bg:
    """Stand-in for FastAPI BackgroundTasks so API helpers can be reused here."""
    def __init__(self, app):
        self.app = app

    def add_task(self, fn, *args, **kwargs):
        self.app.create_task(fn(*args, **kwargs))


async def _assignee_tgs(s, task):
    from db.models import TaskAssignee, User
    from sqlalchemy import select
    uids = list((await s.execute(select(TaskAssignee.user_id)
                                 .where(TaskAssignee.task_id == task.id))).scalars().all())
    if not uids and task.assignee_id:
        uids = [task.assignee_id]
    if not uids:
        return []
    return list((await s.execute(select(User.telegram_id).where(
        User.id.in_(uids), User.telegram_id.isnot(None)))).scalars().all())


async def _dm_assignees(context, s, task, text, kb=None):
    for tg in await _assignee_tgs(s, task):
        try:
            await context.bot.send_message(tg, text, reply_markup=kb)
        except Exception:
            pass   # never pressed Start — Telegram won't let the bot write first


def _thread_of(msg):
    return msg.message_thread_id if getattr(msg, "is_topic_message", False) else None


async def _edit(q, text, reply_markup=None):
    """Edit the pressed message: text for text posts, caption for photo/video/file posts."""
    m = q.message
    if m.photo or m.video or m.document or m.caption is not None:
        await q.edit_message_caption(text[:1024], reply_markup=reply_markup)
    else:
        await q.edit_message_text(text, reply_markup=reply_markup)


async def review_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """✅ Принять / 🔄 Правки / 🕓 На утверждении under a submitted file (AM / director / admin);
    once at the client: ✅ Клиент принял / 🔥 Правки клиента."""
    q = update.callback_query
    m = re.match(r"^rv(ok|fix|cli)_(\d+)$", q.data or "")
    if not m:
        await q.answer()
        return
    action, task_id = m.group(1), int(m.group(2))
    if await _pg_role(q.from_user.id) not in MANAGER_ROLES:
        await q.answer("Принять или отправить на правку может только AM", show_alert=True)
        return
    try:
        from db.models import AsyncSessionLocal, Task, User
        from sqlalchemy import select
        from datetime import datetime as _dt, timezone as _tz
        async with AsyncSessionLocal() as s:
            task = (await s.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
            if not task:
                await q.answer("Задача не найдена (возможно, удалена)", show_alert=True)
                await q.edit_message_reply_markup(None)
                return
            if task.status not in ("review", "client") or (action == "cli" and task.status != "review"):
                await q.answer("Уже решено — смотри статус в приложении", show_alert=True)
                await q.edit_message_reply_markup(None)
                return
            at_client = task.status == "client"
            version = await _task_version(s, task.id)
            am = (await s.execute(select(User.full_name).where(
                User.telegram_id == q.from_user.id))).scalar_one_or_none() or q.from_user.first_name
            if action == "ok":
                now = _dt.now(_tz.utc)
                task.status = "done"
                if task.actual_completion is None:
                    task.actual_completion = now
                task.updated_at = now
                await s.commit()
                await _log_task_status(s, task.id, "done", q.from_user.id)
                await q.answer("Принято ✅")
                who_ok = "клиент принял" if at_client else "принята"
                await _edit(q, f"✅ Версия {version} {who_ok} — «{task.title}» ({am})")
                await _dm_assignees(context, s, task, f"✅ {'Клиент принял' if at_client else 'Принято'}! "
                                                      f"Задача «{task.title}» (версия {version})")
                try:   # all jobs of the content done -> content goes to the AM for approval
                    from routes_whynot import _advance_chain
                    await _advance_chain(s, _Bg(context.application), task)
                except Exception as e:
                    logger.warning(f"review_cb advance: {e}")
                return
            if action == "cli":
                task.status = "client"
                task.client_nudged_at = None
                task.updated_at = _dt.now(_tz.utc)
                await s.commit()
                await _log_task_status(s, task.id, "client", q.from_user.id)
                await q.answer("Ждём ответа клиента")
                await _edit(q, f"🕓 Версия {version} «{task.title}» — на утверждении у клиента ({am}).\n"
                               f"Ответил клиент — жми кнопку 👇", reply_markup=_review_kb(task.id, client=True))
                await _dm_assignees(context, s, task,
                                    f"🕓 «{task.title}» (версия {version}) — у клиента на утверждении. "
                                    f"Пока ждём ответа, ты свободен.")
                await _suggest_next(context, s, task)
                return
            title = task.title
    except Exception as e:
        logger.warning(f"review_cb: {e}")
        await q.answer("Что-то пошло не так, попробуй ещё раз", show_alert=True)
        return
    # 🔄 Правки: start collecting the AM's notes as replies to one message
    await q.answer()
    msg = q.message
    kind = "правки клиента" if at_client else "правки"
    await _edit(q, f"🔄 Версия {version} · «{title}» — {am} пишет {kind}…")
    from html import escape
    who = f'<a href="tg://user?id={q.from_user.id}">{escape(q.from_user.first_name or "AM")}</a>'
    ask = await context.bot.send_message(
        msg.chat_id,
        f"✍️ {who}, {kind} к версии {version} «{escape(title)}»: отвечай на это сообщение — "
        f"по одной правке в ответе. Когда всё — жми «📨 Отправить», исполнитель получит их одним сообщением.",
        parse_mode="HTML", message_thread_id=_thread_of(msg),
        reply_markup=ForceReply(selective=True, input_field_placeholder="Что поправить?"))
    # ForceReply and inline buttons can't share a message — the buttons go on a second one
    ctl = await context.bot.send_message(msg.chat_id, "Правок пока нет.",
                                         message_thread_id=_thread_of(msg), reply_markup=_collect_kb(0))
    context.chat_data[f"rvask_{ask.message_id}"] = {
        "task": task_id, "version": version, "items": [], "ctl": ctl.message_id, "am": q.from_user.id,
        "client": at_client}
    context.chat_data[f"rvctl_{ctl.message_id}"] = ask.message_id


async def revision_comment_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A reply to «правки к версии N» = one revision note, collected until «📨 Отправить»."""
    msg = update.effective_message
    if not msg or not msg.reply_to_message or not msg.text:
        return
    st = context.chat_data.get(f"rvask_{msg.reply_to_message.message_id}")
    if st and _is_anonymous(msg, update.effective_chat):
        await _warn_anonymous(context, msg, update.effective_chat)
        return
    if not st or await _pg_role(update.effective_user.id) not in MANAGER_ROLES:
        return
    st["items"].append(msg.text.strip()[:1000])
    st.setdefault("msgs", []).append(msg.message_id)
    n = len(st["items"])
    lines = "\n".join(f"{i}. {t}" for i, t in enumerate(st["items"], 1))
    try:
        await context.bot.edit_message_text(f"Правки ({n}):\n{lines}", chat_id=msg.chat_id,
                                            message_id=st["ctl"], reply_markup=_collect_kb(n))
    except Exception as e:
        logger.warning(f"revision list update: {e}")


async def _tidy_revision(context, chat_id, ask_id, st):
    """The notes now live in one summary message — remove the prompt and the single replies."""
    for mid in [ask_id] + st.get("msgs", []):
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass   # no rights / too old — harmless


async def revision_send_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """📨 Отправить / ✖ Отмена under the collected revision notes."""
    q = update.callback_query
    if await _pg_role(q.from_user.id) not in MANAGER_ROLES:
        await q.answer("Это может только AM", show_alert=True)
        return
    ask_id = context.chat_data.get(f"rvctl_{q.message.message_id}")
    st = context.chat_data.get(f"rvask_{ask_id}") if ask_id else None
    if not st:
        await q.answer("⌛ Бот перезапускался — нажми «🔄 Правки» под файлом ещё раз", show_alert=True)
        await q.edit_message_reply_markup(None)
        return
    if q.data == "rvcancel":
        context.chat_data.pop(f"rvask_{ask_id}", None)
        context.chat_data.pop(f"rvctl_{q.message.message_id}", None)
        await _tidy_revision(context, q.message.chat_id, ask_id, st)
        await q.answer("Отменено")
        await q.edit_message_text("✖ Правки отменены — работа всё ещё " +
                                  ("у клиента." if st.get("client") else "на проверке."),
                                  reply_markup=_review_kb(st["task"], client=st.get("client")))
        return
    if not st["items"]:
        await q.answer("Сначала напиши хотя бы одну правку ответом на сообщение выше", show_alert=True)
        return
    lines = "\n".join(f"{i}. {t}" for i, t in enumerate(st["items"], 1))
    try:
        from db.models import AsyncSessionLocal, Task, StatusEvent
        from sqlalchemy import select, func
        from datetime import datetime as _dt, timezone as _tz
        async with AsyncSessionLocal() as s:
            task = (await s.execute(select(Task).where(Task.id == st["task"]))).scalar_one_or_none()
            if not task:
                await q.answer("Задача не найдена", show_alert=True)
                return
            task.status = "revision"
            client = st.get("client")
            head = "🔥 Правки клиента" if client else "🔄 Правки"
            task.review_comment = f"{head} к версии {st['version']}:\n{lines}"
            task.eta_at = task.eta_notified_at = None
            if client:
                task.priority = "urgent"     # client is waiting: goes first everywhere
            task.updated_at = _dt.now(_tz.utc)
            await s.commit()
            await _log_task_status(s, task.id, "revision", q.from_user.id)
            n = (await s.execute(select(func.count()).select_from(StatusEvent).where(
                StatusEvent.entity == "task", StatusEvent.entity_id == task.id,
                StatusEvent.status == "revision"))).scalar_one()
            await _dm_assignees(context, s, task,
                                f"{'🔥 Срочно: правки клиента' if client else '🔄 Правки'} к версии "
                                f"{st['version']} — «{task.title}»:\n{lines}\n\n"
                                f"Когда возьмёшься? AM увидит твой ответ.", kb=_eta_kb(task.id))
            title = task.title
    except Exception as e:
        logger.warning(f"revision_send_cb: {e}")
        await q.answer("Что-то пошло не так, попробуй ещё раз", show_alert=True)
        return
    context.chat_data.pop(f"rvask_{ask_id}", None)
    context.chat_data.pop(f"rvctl_{q.message.message_id}", None)
    await _tidy_revision(context, q.message.chat_id, ask_id, st)
    await q.answer("Отправлено исполнителю")
    await q.edit_message_text(f"🔄 Правка №{n} · версия {st['version']} «{title}» — отправлено исполнителю:\n{lines}")


# ── keep the executor busy while the AM / client decide ──────────────────

async def _suggest_next(context, s, task):
    """After a hand-in (or when it went to the client): offer the executor their next task."""
    from db.models import Task, TaskAssignee, User
    from sqlalchemy import select, or_
    uids = list((await s.execute(select(TaskAssignee.user_id)
                                 .where(TaskAssignee.task_id == task.id))).scalars().all()) \
        or ([task.assignee_id] if task.assignee_id else [])
    for uid in uids:
        tg = (await s.execute(select(User.telegram_id).where(User.id == uid))).scalar_one_or_none()
        if not tg:
            continue
        mine = select(TaskAssignee.task_id).where(TaskAssignee.user_id == uid)
        busy = (await s.execute(select(Task.id).where(
            or_(Task.assignee_id == uid, Task.id.in_(mine)), Task.id != task.id,
            Task.status == "in_progress").limit(1))).first()
        if busy:
            continue       # already working on something — don't distract
        nxt = (await s.execute(select(Task).where(
            or_(Task.assignee_id == uid, Task.id.in_(mine)), Task.id != task.id,
            Task.status.in_(("pending", "overdue", "revision", "in_progress")))
            .order_by(Task.priority != "urgent", Task.deadline.is_(None), Task.deadline)
            .limit(1))).scalar_one_or_none()
        seen = context.bot_data.setdefault("nudged", {})
        if seen.get(uid) == (nxt.id if nxt else 0):
            continue       # already offered exactly this
        seen[uid] = nxt.id if nxt else 0
        try:
            if nxt:
                dl = f" (до {nxt.deadline.astimezone(_TASHKENT).strftime('%d.%m %H:%M')})" if nxt.deadline else ""
                kb = None if nxt.status == "in_progress" else InlineKeyboardMarkup([[
                    InlineKeyboardButton("▶️ Взял в работу", callback_data=f"take_{nxt.id}")]])
                await context.bot.send_message(tg, f"👉 Пока ждём ответа — следующая: «{nxt.title}»{dl}",
                                               reply_markup=kb)
            else:
                await context.bot.send_message(tg, "👌 Других задач нет — напиши AM, что свободен.")
        except Exception:
            pass


async def take_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """▶️ Взял в работу."""
    q = update.callback_query
    tid = int(q.data.split("_")[1])
    from db.models import AsyncSessionLocal, Task
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
        if not task or task.status not in ("pending", "overdue"):
            await q.answer("Задача уже в работе или закрыта")
            await q.edit_message_reply_markup(None)
            return
        task.status = "in_progress"
        await s.commit()
        await _log_task_status(s, task.id, "in_progress", q.from_user.id)
    await q.answer("В работе ▶️")
    await q.edit_message_text(f"▶️ В работе: «{task.title}»", reply_markup=_submit_btn(task.id))


async def _tell_revision_author(context, s, task, text):
    """DM whoever sent the last revision (the AM) — e.g. when the executor will take it."""
    from db.models import StatusEvent, User
    from sqlalchemy import select
    tg = (await s.execute(select(User.telegram_id).join(StatusEvent, StatusEvent.actor_id == User.id).where(
        StatusEvent.entity == "task", StatusEvent.entity_id == task.id, StatusEvent.status == "revision")
        .order_by(StatusEvent.created_at.desc()).limit(1))).scalar_one_or_none()
    if tg:
        try:
            await context.bot.send_message(tg, text)
        except Exception:
            pass


async def eta_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """▶️ Беру сейчас / ⏰ Укажу время — the executor's answer to revisions."""
    q = update.callback_query
    action, tid = q.data.split("_")
    tid = int(tid)
    from db.models import AsyncSessionLocal, Task, User
    from sqlalchemy import select
    from datetime import datetime as _dt, timezone as _tz
    async with AsyncSessionLocal() as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
        if not task or task.status != "revision":
            await q.answer("Правки уже сданы или задача закрыта")
            await q.edit_message_reply_markup(None)
            return
        if action == "etaset":
            context.user_data["eta_task"] = tid
            await q.answer()
            await q.message.reply_text("Во сколько возьмёшься? Напиши время, например 15:40")
            return
        now = _dt.now(_tz.utc)
        task.eta_at = task.eta_notified_at = now
        await s.commit()
        who = (await s.execute(select(User.full_name).where(
            User.telegram_id == q.from_user.id))).scalar_one_or_none() or q.from_user.first_name
        await _tell_revision_author(context, s, task, f"▶️ {who} взял правки по «{task.title}» сейчас "
                                                      f"({now.astimezone(_TASHKENT).strftime('%H:%M')})")
    await q.answer("AM знает, что ты взялся")
    await q.edit_message_reply_markup(_submit_btn(tid, "📤 Сдать новую версию"))


def _task_kb(task_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Принял", callback_data=f"tkok_{task_id}"),
                                  InlineKeyboardButton("⏰ Не успею к сроку", callback_data=f"tklate_{task_id}")]])


async def _task_author_tg(s, task):
    """Who should hear the answer: the task's creator, else the project's AM."""
    from db.models import User
    from sqlalchemy import select
    if task.created_by:
        tg = (await s.execute(select(User.telegram_id).where(User.id == task.created_by))).scalar_one_or_none()
        if tg:
            return tg
    ams = await _project_am_tgs(s, task.project_id)
    return ams[0] if ams else None


async def task_accept_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«✅ Принял» → task in work, the AM sees it. «⏰ Не успею к сроку» → asks by when."""
    q = update.callback_query
    action, tid = q.data.split("_")
    tid = int(tid)
    from db.models import AsyncSessionLocal, Task, User
    from sqlalchemy import select
    from datetime import datetime as _dt, timezone as _tz
    async with AsyncSessionLocal() as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
        if not task or task.status in ("done", "published", "cancelled"):
            await q.answer("Задача уже закрыта или удалена", show_alert=True)
            await q.edit_message_reply_markup(None)
            return
        me = (await s.execute(select(User.full_name).where(
            User.telegram_id == q.from_user.id))).scalar_one_or_none() or q.from_user.first_name
        if task.accepted_at is None:
            task.accepted_at = _dt.now(_tz.utc)
        base = (q.message.text or "").split("\n\nПодтверди")[0]
        if action == "tklate":
            await s.commit()
            context.user_data["late_task"] = tid
            await q.answer()
            await q.edit_message_text(base + "\n\n⏰ Ты отметил, что к сроку не успеваешь")
            await q.message.reply_text("К какому времени успеешь? Напиши, например: 18:30 · завтра 15:00 · 12.10 11:00")
            return
        took = task.status in ("pending", "overdue")
        if took:
            task.status = "in_progress"
        await s.commit()
        if took:
            await _log_task_status(s, task.id, "in_progress", q.from_user.id)
        am = await _task_author_tg(s, task)
        if am and am != q.from_user.id:
            try:
                await context.bot.send_message(am, f"✅ {me} принял задачу «{task.title}»")
            except Exception:
                pass
    await q.answer("Принял ✅ — задача в работе")
    await q.edit_message_text(base + "\n\n✅ Ты принял задачу — она в работе", reply_markup=_submit_btn(tid))


def _parse_when(text):
    """«18:30» · «завтра 15:00» · «12.10 11:00» · «12.10» → Tashkent datetime (or None)."""
    from datetime import datetime as _dt
    t = (text or "").lower().replace(",", " ").split()
    now = _tk_now()
    day, hm = None, None
    for w in t:
        if w in ("сегодня", "bugun"):
            day = now.date()
        elif w in ("завтра", "ertaga"):
            day = (now + timedelta(days=1)).date()
        elif re.fullmatch(r"\d{1,2}[:.]\d{2}", w) and (":" in w or day or hm is None and len(t) == 1):
            h, mi = map(int, re.split(r"[:.]", w))
            if h < 24 and mi < 60 and (":" in w or day):
                hm = (h, mi)
            elif ":" not in w:      # «12.10» = a date
                try:
                    day = _dt(now.year, mi, h).date()
                except ValueError:
                    pass
        elif re.fullmatch(r"\d{1,2}\.\d{1,2}(\.\d{2,4})?", w):
            p = [int(x) for x in w.split(".")]
            try:
                day = _dt((p[2] + 2000 if len(p) == 3 and p[2] < 100 else p[2]) if len(p) == 3 else now.year, p[1], p[0]).date()
            except ValueError:
                pass
    if not day and not hm:
        return None
    hm = hm or (18, 0)
    if not day:
        day = now.date() if (hm[0], hm[1]) > (now.hour, now.minute) else (now + timedelta(days=1)).date()
    return _dt(day.year, day.month, day.day, hm[0], hm[1], tzinfo=_TASHKENT)


async def _late_answer(update, context, tid):
    msg = update.effective_message
    when = _parse_when(msg.text)
    if not when:
        await msg.reply_text("Не понял. Напиши так: 18:30 · завтра 15:00 · 12.10 11:00")
        return
    context.user_data.pop("late_task", None)
    from db.models import AsyncSessionLocal, Task, User
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
        if not task:
            return
        me = (await s.execute(select(User.full_name).where(
            User.telegram_id == update.effective_user.id))).scalar_one_or_none() or update.effective_user.first_name
        dl = task.deadline.astimezone(_TASHKENT).strftime("%d.%m %H:%M") if task.deadline else "без срока"
        am = await _task_author_tg(s, task)
        if am:
            try:
                await context.bot.send_message(
                    am, f"⏰ {me} не успевает к сроку по «{task.title}» ({dl}).\n"
                        f"Предлагает: {when:%d.%m %H:%M}. Перенести срок — в приложении.")
            except Exception:
                pass
    await msg.reply_text(f"👌 Передал AM: успеешь к {when:%d.%m %H:%M}. Срок поменяет AM, если согласен.",
                         reply_markup=_submit_btn(tid))


def _parse_hhmm(text):
    """«15:40» / «15.40» / «1540» → today in Tashkent (tomorrow if already passed)."""
    from datetime import datetime as _dt
    m = re.fullmatch(r"\s*(\d{1,2})[:.\s]?(\d{2})\s*", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    now = _tk_now()
    at = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


async def _eta_answer(update, context, tid):
    msg = update.effective_message
    at = _parse_hhmm(msg.text)
    if not at:
        await msg.reply_text("Не понял время. Напиши так: 15:40")
        return
    context.user_data.pop("eta_task", None)
    from db.models import AsyncSessionLocal, Task, User
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
        if not task or task.status != "revision":
            await msg.reply_text("Правки уже сданы или задача закрыта.")
            return
        task.eta_at, task.eta_notified_at = at, None
        await s.commit()
        who = (await s.execute(select(User.full_name).where(
            User.telegram_id == update.effective_user.id))).scalar_one_or_none() or update.effective_user.first_name
        day = "" if at.date() == _tk_now().date() else " завтра"
        await _tell_revision_author(context, s, task, f"⏰ {who} возьмёт правки по «{task.title}»{day} в {at:%H:%M}")
    await msg.reply_text(f"👌 Записал: берёшь{day} в {at:%H:%M}. AM в курсе. Напомню в это время.",
                         reply_markup=_submit_btn(tid, "📤 Сдать новую версию"))


# ── «13:00 завтра @bahodir» → people + when (for /task and /shoot) ─────────────
WEEKDAYS = {"понедельник": 0, "пн": 0, "dushanba": 0, "вторник": 1, "вт": 1, "seshanba": 1,
            "среда": 2, "среду": 2, "ср": 2, "chorshanba": 2, "четверг": 3, "чт": 3, "payshanba": 3,
            "пятница": 4, "пятницу": 4, "пт": 4, "juma": 4, "суббота": 5, "субботу": 5, "сб": 5, "shanba": 5,
            "воскресенье": 6, "вс": 6, "yakshanba": 6}


def _parse_when_words(words):
    """Date/time words → Tashkent datetime or None. Understands 13:00, 13-00, 13.00 (time when
    it can't be a date), 25.10, 25.10.2026, сегодня/завтра/послезавтра, bugun/ertaga/indinga,
    weekdays in Russian and Uzbek. A date without time = 18:00; a time without date = today,
    or tomorrow if it has already passed."""
    from datetime import datetime as _dt
    now = _tk_now()
    day, hm = None, None
    for raw in words:
        w = raw.strip(",.;!").lower()
        if w in ("сегодня", "bugun"):
            day = now.date()
        elif w in ("завтра", "ertaga"):
            day = (now + timedelta(days=1)).date()
        elif w in ("послезавтра", "indinga"):
            day = (now + timedelta(days=2)).date()
        elif w in WEEKDAYS:
            ahead = (WEEKDAYS[w] - now.weekday()) % 7
            day = (now + timedelta(days=ahead or 7)).date()
        elif re.fullmatch(r"\d{1,2}[:\-]\d{2}", w):
            h, mi = map(int, re.split(r"[:\-]", w))
            if h < 24 and mi < 60:
                hm = (h, mi)
        elif re.fullmatch(r"\d{1,2}\.\d{1,2}(\.\d{2,4})?", w):
            p = [int(x) for x in w.split(".")]
            if len(p) == 2 and p[1] > 12 and p[0] < 24 and p[1] < 60:   # 13.30 = a time
                hm = (p[0], p[1])
                continue
            y = (p[2] + 2000 if p[2] < 100 else p[2]) if len(p) == 3 else now.year
            try:
                day = _dt(y, p[1], p[0]).date()
            except ValueError:
                continue
            if len(p) == 2 and (now.date() - day).days > 60:
                day = day.replace(year=y + 1)
    if not day and not hm:
        return None
    hm = hm or (18, 0)
    if not day:
        day = now.date() if hm > (now.hour, now.minute) else (now + timedelta(days=1)).date()
    return _dt(day.year, day.month, day.day, hm[0], hm[1], tzinfo=_TASHKENT)


async def _people_in(s, msg, words):
    """@username / tapped name (text_mention) / plain first name → active users."""
    from db.models import User
    from sqlalchemy import select
    people = (await s.execute(select(User).where(User.is_active.is_(True)))).scalars().all()
    picked, unknown = [], []
    for e in msg.entities or []:
        if e.type == "text_mention" and e.user:
            u = next((p for p in people if p.telegram_id == e.user.id), None)
            (picked.append(u) if u else unknown.append(e.user.first_name))
        elif e.type == "mention":
            nick = msg.text[e.offset + 1:e.offset + e.length].lower()
            u = next((p for p in people if (p.username or "").lower() == nick), None)
            (picked.append(u) if u else unknown.append("@" + nick))
    for w in words:
        lw = w.strip(",.").lower()
        if lw.startswith("@"):
            continue
        u = next((p for p in people if p.full_name and lw and (
            p.full_name.lower() == lw or p.full_name.lower().split()[0] == lw)), None)
        if u:
            picked.append(u)
    return list({u.id: u for u in picked}.values()), unknown, people


def _src_text(src):
    return (src.text or src.caption or "").strip()


async def _src_refs(s, src, task_id=None, uid=None):
    """The replied-to message's file and links → references of a new task. Returns count."""
    from db.models import ReferenceItem
    n = 0
    f = src.photo[-1] if src.photo else (src.video or src.document)
    if f and task_id:
        kind = "photo" if src.photo else "video" if src.video else "document"
        s.add(ReferenceItem(task_id=task_id, kind="file", tg_file_id=f.file_id,
                            mime=getattr(f, "mime_type", None) or ("image/jpeg" if src.photo else None),
                            file_name=getattr(f, "file_name", None) or {"photo": "фото", "video": "видео"}.get(kind, "файл"),
                            tg_chat_id=src.chat_id, tg_message_id=src.message_id, added_by=uid))
        n += 1
    urls = []
    for e in (src.entities or src.caption_entities or ()):
        if e.type == "url":
            urls.append(src.parse_entity(e) if src.text else src.parse_caption_entity(e))
        elif e.type == "text_link" and e.url:
            urls.append(e.url)
    for u in dict.fromkeys(x for x in urls if x):
        if task_id:
            s.add(ReferenceItem(task_id=task_id, kind="link", url=u if "://" in u else "https://" + u, added_by=uid))
        n += 1
    return n


# ── /task — a task from a message in a topic (AM / director / admin) ─────────────
async def task_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("/task пишут в теме проекта — ответом на сообщение, из которого сделать задачу.")
        return
    if _is_anonymous(msg, chat):
        await _warn_anonymous(context, msg, chat)
        return
    if await _pg_role(update.effective_user.id) not in MANAGER_ROLES:
        await msg.reply_text("Ставить задачи через /task может AM, директор или админ.")
        return
    src = msg.reply_to_message
    if not src or src.forum_topic_created:
        await msg.reply_text("Ответь командой на сообщение, из которого сделать задачу:\n"
                             "/task @исполнитель завтра 13:00\n/task Баходир пятница 18-00")
        return
    words = (msg.text or "").split()[1:]
    from db.models import AsyncSessionLocal, Project
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        pid = await _topic_project(s, chat.id, _thread_of(msg), bool(chat.is_forum))
        if not pid:
            await msg.reply_text("Эта тема не привязана к проекту — сначала /bind.")
            return
        proj = (await s.execute(select(Project.name).where(Project.id == pid))).scalar_one_or_none()
        picked, unknown, people = await _people_in(s, msg, words)
        refs = await _src_refs(s, src)
    if unknown or not picked:
        names = ", ".join(sorted({p.full_name.split()[0] for p in people if p.full_name and p.role not in MANAGER_ROLES}))
        await msg.reply_text((f"Не нашёл: {', '.join(unknown)}. " if unknown else "")
                             + f"Кому задача? Укажи @username или имя: {names}.")
        return
    dl = _parse_when_words(words)
    if dl and dl < _tk_now() + timedelta(hours=1):
        await msg.reply_text("Срок должен быть не раньше чем через час.")
        return
    text = _src_text(src)
    kind = "Фото" if src.photo else "Видео" if src.video else "Файл" if src.document else "Задача"
    title = (text.split("\n")[0][:120] if text else f"{kind} из темы ({_tk_now():%d.%m})")
    draft = {"kind": "task", "project_id": pid, "project": proj, "title": title, "text": text or None,
             "who": [u.id for u in picked], "who_names": [u.full_name for u in picked],
             "deadline": dl.isoformat() if dl else None, "src_chat": src.chat_id, "src_mid": src.message_id,
             "by": update.effective_user.id}
    card = (f"📝 Черновик задачи\n«{title}»\n👤 {', '.join(draft['who_names'])}\n"
            f"⏰ {dl:%d.%m %H:%M}" if dl else f"📝 Черновик задачи\n«{title}»\n👤 {', '.join(draft['who_names'])}\n⏰ без срока")
    card += f"\n📁 {proj}" + (f"\n📎 референсов: {refs}" if refs else "")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Создать", callback_data="dr_ok"),
                                InlineKeyboardButton("✏️ В приложении", callback_data="dr_app")],
                               [InlineKeyboardButton("✖ Отмена", callback_data="dr_no")]])
    m = await src.reply_text(card, reply_markup=kb)
    context.chat_data[f"draft_{m.message_id}"] = draft


async def draft_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """✅ Создать / ✏️ В приложении / ✖ Отмена under a /task or /shoot draft."""
    q = update.callback_query
    action = q.data.split("_", 1)[1]
    d = context.chat_data.get(f"draft_{q.message.message_id}")
    if not d:
        await q.answer("Черновик устарел — повтори команду", show_alert=True)
        await q.edit_message_reply_markup(None)
        return
    if q.from_user.id != d["by"] and await _pg_role(q.from_user.id) not in MANAGER_ROLES:
        await q.answer("Это решает тот, кто создал черновик", show_alert=True)
        return
    if action == "no":
        context.chat_data.pop(f"draft_{q.message.message_id}", None)
        await q.answer("Отменено")
        try:
            await q.message.delete()
        except Exception:
            await q.edit_message_text("✖ Отменено")
        return
    if action.startswith("proj"):      # /shoot in an unbound topic: project picked
        d["project_id"] = int(action.split("_")[1])
        await q.answer()
        await q.edit_message_text(_shoot_card(d, await _project_name(d["project_id"])), reply_markup=_shoot_draft_kb())
        return
    context.chat_data.pop(f"draft_{q.message.message_id}", None)
    if d["kind"] == "task":
        tid = await _create_task_from_draft(context, d, q.message)
        if not tid:
            await q.answer("Не получилось создать", show_alert=True)
            return
        await q.answer("Задача создана ✅")
        dl = (" · ⏰ " + _dt_fmt(d["deadline"])) if d["deadline"] else ""
        await q.edit_message_text(f"📋 Задача #{tid}: «{d['title']}»\n👤 {', '.join(d['who_names'])}{dl}"
                                  + ("\n✏️ Дополни в приложении" if action == "app" else ""))
        if action == "app":
            try:
                await context.bot.send_message(q.from_user.id, f"✏️ Задача #{tid} «{d['title']}» создана — дополни её:",
                                               reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                                   "📱 Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))]]))
            except Exception:
                pass
        return
    if d["kind"] == "shoot":
        if not d.get("project_id"):
            await q.answer("Сначала выбери проект", show_alert=True)
            context.chat_data[f"draft_{q.message.message_id}"] = d
            return
        sid = await _create_shoot_from_draft(context, d)
        if not sid:
            await q.answer("Не получилось создать", show_alert=True)
            return
        await q.answer("Съёмка создана ✅")
        d["id"] = sid
        await q.edit_message_text(_shoot_card(d, await _project_name(d["project_id"]), final=True),
                                  reply_markup=_shoot_card_kb(sid))


def _dt_fmt(iso):
    from datetime import datetime as _dt
    return _dt.fromisoformat(iso).astimezone(_TASHKENT).strftime("%d.%m %H:%M")


async def _project_name(pid):
    from db.models import AsyncSessionLocal, Project
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(Project.name).where(Project.id == pid))).scalar_one_or_none() if pid else None


async def _create_task_from_draft(context, d, card_msg):
    from db.models import AsyncSessionLocal, Task, TaskAssignee, User, Project, StatusEvent
    from sqlalchemy import select
    from datetime import datetime as _dt, timezone as _tz
    try:
        async with AsyncSessionLocal() as s:
            creator = (await s.execute(select(User).where(User.telegram_id == d["by"]))).scalar_one_or_none()
            client_id = (await s.execute(select(Project.client_id).where(Project.id == d["project_id"]))).scalar_one_or_none()
            now = _dt.now(_tz.utc)
            dl = _dt.fromisoformat(d["deadline"]) if d["deadline"] else None
            t = Task(title=d["title"], description=d["text"], status="pending", type="general", priority="normal",
                     project_id=d["project_id"], client_id=client_id, assignee_id=d["who"][0],
                     created_by=creator.id if creator else None, deadline=dl, accept_asked_at=now)
            s.add(t)
            await s.flush()
            for uid in d["who"]:
                s.add(TaskAssignee(task_id=t.id, user_id=uid))
            s.add(StatusEvent(entity="task", entity_id=t.id, status="pending", actor_id=creator.id if creator else None))
            # the original message's file + links → references
            src = card_msg.reply_to_message
            if src:
                await _src_refs(s, src, task_id=t.id, uid=creator.id if creator else None)
            await s.commit()
            when = f"⏰ {dl.astimezone(_TASHKENT):%d.%m %H:%M}" if dl else "⏰ без срока"
            for tg in (await s.execute(select(User.telegram_id).where(
                    User.id.in_(d["who"]), User.telegram_id.isnot(None)))).scalars().all():
                if creator and tg == creator.telegram_id:
                    continue
                try:
                    await context.bot.send_message(
                        tg, f"📋 Тебе назначена задача: {t.title}\n{when} · 📁 {d['project']}\n\nПодтверди, что увидел 👇",
                        reply_markup=_task_kb(t.id))
                except Exception:
                    pass
            return t.id
    except Exception as e:
        logger.warning(f"_create_task_from_draft: {e}")
        return None


# ── /shoot — a shoot from a message (AM / director / admin) ──────────────────────
def _shoot_draft_kb(projects=None):
    rows = [[InlineKeyboardButton(n[:40], callback_data=f"dr_proj_{pid}")] for pid, n in (projects or [])]
    rows.append([InlineKeyboardButton("✅ Создать", callback_data="dr_ok"),
                 InlineKeyboardButton("✖ Отмена", callback_data="dr_no")])
    return InlineKeyboardMarkup(rows)


def _shoot_card_kb(sid):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🕘 Перенести", callback_data=f"shmv_{sid}"),
                                  InlineKeyboardButton("✖ Отменить", callback_data=f"shcx_{sid}")]])


def _shoot_card(d, proj, final=False):
    head = "🎬 Съёмка запланирована" if final else "📝 Черновик съёмки"
    return (f"{head}\n«{d['title']}»\n🕒 {_dt_fmt(d['at'])}\n👥 {', '.join(d['who_names'])}\n📁 {proj or 'выбери проект ниже'}"
            + (f"\n⚠️ {d['clash']}" if d.get("clash") and not final else "")
            + ("\nУчастники получили «Принял / Не смогу»." if final else ""))


async def shoot_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("/shoot пишут в теме проекта — ответом на сообщение о съёмке.")
        return
    if _is_anonymous(msg, chat):
        await _warn_anonymous(context, msg, chat)
        return
    if await _pg_role(update.effective_user.id) not in MANAGER_ROLES:
        await msg.reply_text("Ставить съёмки через /shoot может AM, директор или админ.")
        return
    src = msg.reply_to_message
    if not src or src.forum_topic_created:
        await msg.reply_text("Ответь командой на сообщение о съёмке:\n/shoot завтра 10:00 @оператор @водитель")
        return
    words = (msg.text or "").split()[1:]
    at = _parse_when_words(words)
    if not at:
        await msg.reply_text("Не понял дату и время. Пример: /shoot пятница 10:00 @оператор")
        return
    if at < _tk_now() + timedelta(hours=1):
        await msg.reply_text("Время съёмки должно быть не раньше чем через час.")
        return
    from db.models import AsyncSessionLocal, Project, ShootSession, ShootParticipant, User
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        pid = await _topic_project(s, chat.id, _thread_of(msg), bool(chat.is_forum))
        picked, unknown, people = await _people_in(s, msg, words)
        projects = [] if pid else [tuple(r) for r in (await s.execute(select(Project.id, Project.name).where(
            Project.is_active.is_(True)).order_by(Project.name).limit(12))).all()]
        clash = []
        if picked:
            for name, title, sat in (await s.execute(select(User.full_name, ShootSession.title, ShootSession.shoot_at)
                    .join(ShootParticipant, ShootParticipant.shoot_id == ShootSession.id)
                    .join(User, User.id == ShootParticipant.user_id)
                    .where(ShootParticipant.user_id.in_([u.id for u in picked]), ShootSession.status != "cancelled",
                           ShootSession.shoot_at > at - timedelta(hours=3), ShootSession.shoot_at < at + timedelta(hours=3)))).all():
                clash.append(f"{name}: «{title}» {sat.astimezone(_TASHKENT):%d.%m %H:%M}")
    if unknown or not picked:
        names = ", ".join(sorted({p.full_name.split()[0] for p in people if p.full_name}))
        await msg.reply_text((f"Не нашёл: {', '.join(unknown)}. " if unknown else "")
                             + f"Кто на съёмке? Укажи @username или имя: {names}.")
        return
    text = _src_text(src)
    d = {"kind": "shoot", "project_id": pid, "title": (text.split("\n")[0][:120] if text else "Съёмка"),
         "text": text or None, "at": at.isoformat(), "who": [u.id for u in picked],
         "who_names": [u.full_name for u in picked], "by": update.effective_user.id,
         "clash": ("у команды уже есть съёмка рядом по времени: " + "; ".join(clash[:3])) if clash else None,
         "chat_id": chat.id, "thread": _thread_of(msg)}
    m = await src.reply_text(_shoot_card(d, await _project_name(pid)), reply_markup=_shoot_draft_kb(projects))
    context.chat_data[f"draft_{m.message_id}"] = d


async def _create_shoot_from_draft(context, d):
    from db.models import AsyncSessionLocal, ShootSession, ShootParticipant, Project, User
    from sqlalchemy import select
    from datetime import datetime as _dt
    import json as _json
    try:
        from routes_whynot import SHOOT_CHECKLIST
    except Exception:
        SHOOT_CHECKLIST = []
    try:
        async with AsyncSessionLocal() as s:
            creator = (await s.execute(select(User).where(User.telegram_id == d["by"]))).scalar_one_or_none()
            client_id = (await s.execute(select(Project.client_id).where(Project.id == d["project_id"]))).scalar_one_or_none()
            sh = ShootSession(title=d["title"], shoot_at=_dt.fromisoformat(d["at"]), project_id=d["project_id"],
                              client_id=client_id, notes=d["text"], status="planned",
                              created_by=creator.id if creator else None,
                              checklist=_json.dumps([{"t": t, "done": False} for t in SHOOT_CHECKLIST], ensure_ascii=False))
            s.add(sh)
            await s.flush()
            for uid in d["who"]:
                s.add(ShootParticipant(shoot_id=sh.id, user_id=uid))
            await s.commit()
            await _invite_crew(context, s, sh, d["who"], f"🎬 Съёмка: {sh.title}\n🕒 {_dt_fmt(d['at'])}")
            return sh.id
    except Exception as e:
        logger.warning(f"_create_shoot_from_draft: {e}")
        return None


async def _invite_crew(context, s, sh, uids, text, skip_tg=None):
    from db.models import ShootParticipant, User
    from sqlalchemy import select, update as sa_update
    await s.execute(sa_update(ShootParticipant).where(ShootParticipant.shoot_id == sh.id,
                                                      ShootParticipant.user_id.in_(uids))
                    .values(response=None, responded_at=None))
    await s.commit()
    for tg in (await s.execute(select(User.telegram_id).where(User.id.in_(uids), User.telegram_id.isnot(None)))).scalars().all():
        try:
            await context.bot.send_message(tg, text + "\n\nПодтверди, что увидел 👇", reply_markup=_shoot_kb(sh.id))
        except Exception:
            pass


async def shoot_card_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """🕘 Перенести / ✖ Отменить on the shoot card in the topic."""
    q = update.callback_query
    action, sid = q.data.split("_")
    sid = int(sid)
    if await _pg_role(q.from_user.id) not in MANAGER_ROLES:
        await q.answer("Переносить и отменять съёмку может AM, директор или админ", show_alert=True)
        return
    from db.models import AsyncSessionLocal, ShootSession, ShootParticipant, User
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        sh = (await s.execute(select(ShootSession).where(ShootSession.id == sid))).scalar_one_or_none()
        if not sh or sh.status == "cancelled":
            await q.answer("Съёмка уже отменена", show_alert=True)
            await q.edit_message_reply_markup(None)
            return
        if action == "shcx":
            sh.status = "cancelled"
            await s.commit()
            for tg in (await s.execute(select(User.telegram_id).join(ShootParticipant, ShootParticipant.user_id == User.id)
                                       .where(ShootParticipant.shoot_id == sid, User.telegram_id.isnot(None)))).scalars().all():
                try:
                    await context.bot.send_message(tg, f"✖ Съёмка отменена: «{sh.title}» "
                                                       f"({sh.shoot_at.astimezone(_TASHKENT):%d.%m %H:%M})")
                except Exception:
                    pass
            await q.answer("Отменено")
            await q.edit_message_text((q.message.text or "").replace("🎬 Съёмка запланирована", "✖ Съёмка отменена")
                                      .split("\nУчастники")[0])
            return
    await q.answer()
    ask = await q.message.reply_text("🕘 На когда переносим? Ответь на это сообщение: «завтра 11:00», «пятница 15-00», «28.10 10:00»",
                                     reply_markup=ForceReply(selective=False, input_field_placeholder="завтра 11:00"))
    context.chat_data[f"shmv_{ask.message_id}"] = {"sid": sid, "card": q.message.message_id}


async def shoot_move_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.reply_to_message or not msg.text:
        return
    st = context.chat_data.get(f"shmv_{msg.reply_to_message.message_id}")
    if not st or await _pg_role(update.effective_user.id) not in MANAGER_ROLES:
        return
    at = _parse_when_words(msg.text.split())
    if not at:
        await msg.reply_text("Не понял. Пример: завтра 11:00")
        return
    if at < _tk_now() + timedelta(hours=1):
        await msg.reply_text("Время съёмки должно быть не раньше чем через час.")
        return
    context.chat_data.pop(f"shmv_{msg.reply_to_message.message_id}", None)
    from db.models import AsyncSessionLocal, ShootSession, ShootParticipant
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        sh = (await s.execute(select(ShootSession).where(ShootSession.id == st["sid"]))).scalar_one_or_none()
        if not sh:
            return
        sh.shoot_at = at
        sh.reminded_at = None
        await s.commit()
        crew = list((await s.execute(select(ShootParticipant.user_id).where(ShootParticipant.shoot_id == sh.id))).scalars().all())
        await _invite_crew(context, s, sh, crew, f"🔁 Съёмка перенесена: {sh.title}\n🕒 Теперь: {at:%d.%m %H:%M}")
        title = sh.title
    try:
        await context.bot.edit_message_text(f"🎬 Съёмка перенесена\n«{title}»\n🕒 {at:%d.%m %H:%M}\nУчастники получили запрос подтвердить заново.",
                                            chat_id=msg.chat_id, message_id=st["card"], reply_markup=_shoot_card_kb(st["sid"]))
    except Exception:
        pass
    try:
        await msg.reply_to_message.delete()
    except Exception:
        pass
    await msg.reply_text(f"🔁 Перенесено на {at:%d.%m %H:%M}")


# ── /announce — the bot posts an announcement (admin / director, private chat) ──
ANN_ROLES = ("admin", "director")


def _ann_kb(a, topics):
    rows = []
    for key, label in topics:
        mark = "● " if a.get("target") == key else ""
        rows.append([InlineKeyboardButton(f"{mark}{label}"[:60], callback_data=f"an_t_{key}")])
    rows.append([InlineKeyboardButton(("📌 Закрепить: да" if a.get("pin") else "📌 Закрепить: нет"), callback_data="an_pin"),
                 InlineKeyboardButton("🕘 Когда: " + (_dt_fmt(a["when"]) if a.get("when") else "сейчас"), callback_data="an_when")])
    rows.append([InlineKeyboardButton("✅ Отправить", callback_data="an_go"),
                 InlineKeyboardButton("✖ Отмена", callback_data="an_cancel")])
    return InlineKeyboardMarkup(rows)


async def _ann_topics():
    """[(«chat:thread», label)] — General of every bound chat + every bound topic."""
    from db.models import AsyncSessionLocal, ProjectChat, Project
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(select(ProjectChat.chat_id, ProjectChat.thread_id, Project.name, ProjectChat.title)
                                .join(Project, Project.id == ProjectChat.project_id, isouter=True)
                                .order_by(ProjectChat.chat_id, Project.name))).all()
    out, chats = [], {}
    for chat_id, thread, pname, title in rows:
        chats.setdefault(chat_id, title or "группа")
    for chat_id, title in chats.items():
        out.append((f"{chat_id}:0", f"💬 General · {title}"))
    for chat_id, thread, pname, title in rows:
        if thread:
            out.append((f"{chat_id}:{thread}", f"# {pname or thread}"))
    return out


async def announce_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if chat.type != "private":
        await msg.reply_text("/announce — в личке с ботом.")
        return
    if await _pg_role(update.effective_user.id) not in ANN_ROLES:
        await msg.reply_text("Объявления от имени бота может отправлять админ или директор.")
        return
    context.user_data["ann"] = {"step": "text"}
    await msg.reply_text("📣 Пришли текст объявления (можно с жирным, курсивом, ссылками, или фото с подписью).\n"
                         "Отмена: /cancel")


async def _ann_text(update, context):
    msg = update.effective_message
    a = context.user_data["ann"]
    if msg.photo:
        a["photo"] = msg.photo[-1].file_id
        a["html"] = msg.caption_html or ""
    else:
        a["photo"] = None
        a["html"] = msg.text_html or ""
    if not a["html"] and not a["photo"]:
        await msg.reply_text("Пустое сообщение — пришли текст.")
        return
    a["step"] = "setup"
    a["topics"] = await _ann_topics()
    if not a["topics"]:
        await msg.reply_text("Нет ни одной привязанной группы — сначала /bind в теме.")
        context.user_data.pop("ann", None)
        return
    a["target"] = a["topics"][0][0]
    await msg.reply_text("👀 Предпросмотр — так увидят в группе:")
    if a["photo"]:
        await context.bot.send_photo(msg.chat_id, a["photo"], caption=a["html"] or None, parse_mode="HTML")
    else:
        await context.bot.send_message(msg.chat_id, a["html"], parse_mode="HTML", disable_web_page_preview=False)
    m = await msg.reply_text("Куда и когда?", reply_markup=_ann_kb(a, a["topics"]))
    a["panel"] = m.message_id


async def _ann_when(update, context):
    msg = update.effective_message
    a = context.user_data["ann"]
    if msg.text.strip().lower() in ("сейчас", "now", "hozir"):
        a["when"] = None
    else:
        at = _parse_when_words(msg.text.split())
        if not at or at < _tk_now() + timedelta(minutes=1):
            await msg.reply_text("Не понял или это время уже прошло. Пример: «завтра 09:00», «25.10 18:30» или «сейчас».")
            return
        a["when"] = at.isoformat()
    a["step"] = "setup"
    await msg.reply_text("Ок.", reply_markup=None)
    m = await msg.reply_text("Куда и когда?", reply_markup=_ann_kb(a, a["topics"]))
    a["panel"] = m.message_id


async def announce_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    a = context.user_data.get("ann")
    if not a or a.get("step") not in ("setup", "when"):
        await q.answer("Начни заново: /announce", show_alert=True)
        await q.edit_message_reply_markup(None)
        return
    data = q.data
    if data.startswith("an_t_"):
        a["target"] = data[5:]
        await q.answer()
        await q.edit_message_reply_markup(_ann_kb(a, a["topics"]))
        return
    if data == "an_pin":
        a["pin"] = not a.get("pin")
        await q.answer()
        await q.edit_message_reply_markup(_ann_kb(a, a["topics"]))
        return
    if data == "an_when":
        a["step"] = "when"
        await q.answer()
        await q.message.reply_text("🕘 Когда отправить? Напиши «сейчас» или дату и время по Ташкенту: «завтра 09:00», «25.10 18:30».")
        return
    if data == "an_cancel":
        context.user_data.pop("ann", None)
        await q.answer("Отменено")
        await q.edit_message_text("✖ Объявление отменено.")
        return
    # ✅ Отправить
    chat_id, thread = (int(x) for x in a["target"].split(":"))
    from db.models import AsyncSessionLocal, Announcement, User
    from sqlalchemy import select
    from datetime import datetime as _dt
    async with AsyncSessionLocal() as s:
        uid = (await s.execute(select(User.id).where(User.telegram_id == q.from_user.id))).scalar_one_or_none()
        ann = Announcement(chat_id=chat_id, thread_id=thread or None, text_html=a["html"], photo_id=a.get("photo"),
                           pin=bool(a.get("pin")), send_at=_dt.fromisoformat(a["when"]) if a.get("when") else None,
                           status="scheduled", created_by=uid)
        s.add(ann)
        await s.commit()
        aid = ann.id
    context.user_data.pop("ann", None)
    label = next((l for k, l in a["topics"] if k == a["target"]), a["target"])
    if a.get("when"):
        await q.answer("Запланировано")
        await q.edit_message_text(f"🕘 Запланировано на {_dt_fmt(a['when'])} → {label}" + (" · 📌" if a.get("pin") else ""),
                                  reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✖ Отменить отправку", callback_data=f"anx_{aid}")]]))
        return
    ok, err = await _send_announcement(context.bot, aid)
    await q.answer("Отправлено" if ok else "Не получилось", show_alert=not ok)
    await q.edit_message_text((f"✅ Отправлено → {label}" + (" · 📌" if a.get("pin") else "")) if ok else f"⚠️ Не отправлено: {err}")


async def announce_cancel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    aid = int(q.data.split("_")[1])
    from db.models import AsyncSessionLocal, Announcement
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        a = (await s.execute(select(Announcement).where(Announcement.id == aid))).scalar_one_or_none()
        if not a or a.status != "scheduled":
            await q.answer("Уже отправлено или отменено", show_alert=True)
            await q.edit_message_reply_markup(None)
            return
        a.status = "cancelled"
        await s.commit()
    await q.answer("Отменено")
    await q.edit_message_text("✖ Отложенное объявление отменено.")


async def _send_announcement(bot_, aid):
    """Post one announcement (General: no thread id), pin if asked. Returns (ok, error)."""
    from db.models import AsyncSessionLocal, Announcement
    from sqlalchemy import select
    from datetime import datetime as _dt, timezone as _tz
    async with AsyncSessionLocal() as s:
        a = (await s.execute(select(Announcement).where(Announcement.id == aid))).scalar_one_or_none()
        if not a or a.status != "scheduled":
            return False, "уже обработано"
        kw = {"message_thread_id": a.thread_id} if a.thread_id else {}
        try:
            if a.photo_id:
                m = await bot_.send_photo(a.chat_id, a.photo_id, caption=a.text_html or None, parse_mode="HTML", **kw)
            else:
                m = await bot_.send_message(a.chat_id, a.text_html, parse_mode="HTML", **kw)
            a.message_id = m.message_id
            a.status, a.sent_at = "sent", _dt.now(_tz.utc)
            if a.pin:
                try:
                    await bot_.pin_chat_message(a.chat_id, m.message_id, disable_notification=False)
                except Exception as e:
                    a.error = f"не закрепилось: {e}"[:300]
            await s.commit()
            return True, None
        except Exception as e:
            a.status, a.error = "failed", str(e)[:300]
            await s.commit()
            return False, str(e)[:200]


async def announcements_job(context: ContextTypes.DEFAULT_TYPE):
    """Every minute (and right after start): post scheduled announcements that are due."""
    try:
        from db.models import AsyncSessionLocal, Announcement
        from sqlalchemy import select, or_
        from datetime import datetime as _dt, timezone as _tz
        async with AsyncSessionLocal() as s:
            due = (await s.execute(select(Announcement.id).where(
                Announcement.status == "scheduled", Announcement.send_at.isnot(None),
                Announcement.send_at <= _dt.now(_tz.utc)).order_by(Announcement.send_at).limit(20))).scalars().all()
        for aid in due:
            await _send_announcement(context.bot, aid)
    except Exception as e:
        logger.warning(f"announcements_job: {e}")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for k in ("ann", "submit_task", "eta_task", "late_task"):
        context.user_data.pop(k, None)
    await update.effective_message.reply_text("Ок, отменил.")


# ── work in Telegram: role keyboard in the bot's private chat ─────────────
# Planning lives in the Mini App; the hand-in / review loop runs here on buttons.
BTN_SUBMIT = "📤 Сдать работу"
BTN_REVIEW = "👀 На проверке"
BTN_APP = "📱 Приложение"
OPEN_STATUSES = ("pending", "in_progress", "revision", "overdue")


def _menu_kb(role):
    from telegram import ReplyKeyboardMarkup, KeyboardButton
    main = BTN_REVIEW if role in MANAGER_ROLES else BTN_SUBMIT
    return ReplyKeyboardMarkup([[KeyboardButton(main),
                                 KeyboardButton(BTN_APP, web_app=WebAppInfo(url=WEBAPP_URL))]],
                               resize_keyboard=True, is_persistent=True)


def _submit_btn(task_id, label="📤 Сдать"):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"dmsub_{task_id}")]])


async def submit_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«📤 Сдать работу»: pick one of my open tasks."""
    msg = update.effective_message
    try:
        from db.models import AsyncSessionLocal, Task, TaskAssignee, User
        from sqlalchemy import select, or_
        async with AsyncSessionLocal() as s:
            uid = (await s.execute(select(User.id).where(
                User.telegram_id == update.effective_user.id))).scalar_one_or_none()
            if not uid:
                await msg.reply_text("Ты ещё не в команде — открой приложение и зарегистрируйся.")
                return
            mine = select(TaskAssignee.task_id).where(TaskAssignee.user_id == uid)
            tasks = (await s.execute(select(Task).where(
                or_(Task.assignee_id == uid, Task.id.in_(mine)),
                Task.status.in_(OPEN_STATUSES))
                .order_by(Task.priority != "urgent", Task.status != "revision",
                          Task.deadline.is_(None), Task.deadline).limit(20))).scalars().all()
    except Exception as e:
        logger.warning(f"submit_menu: {e}")
        await msg.reply_text("Что-то пошло не так, попробуй ещё раз.")
        return
    if not tasks:
        await msg.reply_text("У тебя нет открытых задач 👌")
        return
    def label(t):
        dl = f" · до {t.deadline.astimezone(_TASHKENT).strftime('%d.%m %H:%M')}" if t.deadline else ""
        mark = ("🔥 " if t.priority == "urgent" and t.status == "revision" else "🔄 " if t.status == "revision"
                else "🔴 " if t.status == "overdue" else "")
        return f"{mark}{t.title}{dl}"[:64]
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(label(t), callback_data=f"dmsub_{t.id}")] for t in tasks])
    await msg.reply_text("Какую задачу сдаёшь?", reply_markup=kb)


async def submit_pick_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A task picked for hand-in (from the list, a reminder or the revision message)."""
    q = update.callback_query
    tid = int(q.data.split("_")[1])
    from db.models import AsyncSessionLocal, Task
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
    if not task or task.status not in OPEN_STATUSES:
        await q.answer("Эта задача уже сдана или закрыта", show_alert=True)
        return
    if q.message.chat.type != "private":
        # pressed in a group — the file goes to the private chat, not to everyone
        await q.answer("Сдать можно в личке с ботом: «📤 Сдать работу»", show_alert=True)
        return
    await q.answer()
    context.user_data["submit_task"] = tid
    await q.message.reply_text(
        f"📎 «{task.title}»\nПришли сюда файл (фото, видео, документ) или ссылку на работу.")


async def dm_submission(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The file / link for the picked task: → review, posted to the project topic as a new
    version with ✅ Принять / 🔄 Правки for the AM."""
    msg = update.effective_message
    ann = context.user_data.get("ann")
    if ann and ann.get("step") == "text":
        await _ann_text(update, context)
        return
    if ann and ann.get("step") == "when" and msg.text:
        await _ann_when(update, context)
        return
    if context.user_data.get("late_task") and msg.text:
        await _late_answer(update, context, context.user_data["late_task"])
        return
    if context.user_data.get("eta_task") and msg.text:
        await _eta_answer(update, context, context.user_data["eta_task"])
        return
    tid = context.user_data.get("submit_task")
    if not tid:
        if not msg.text:   # a file with no task picked
            await msg.reply_text("Сначала выбери задачу: «📤 Сдать работу» внизу.")
        return
    fid = ftype = link = None
    if msg.photo:
        fid, ftype = msg.photo[-1].file_id, "photo"
    elif msg.video:
        fid, ftype = msg.video.file_id, "video"
    elif msg.document:
        fid, ftype = msg.document.file_id, "document"
    elif msg.text:
        m = re.search(r"https?://\S+|\b[\w-]+\.[a-z]{2,}/\S*", msg.text)
        link = m.group(0) if m else None
    if not fid and not link:
        await msg.reply_text("Нужен файл или ссылка. Пришли ещё раз 🙂")
        return
    context.user_data.pop("submit_task", None)
    try:
        from db.models import AsyncSessionLocal, Task, User, ReferenceItem
        from sqlalchemy import select
        from datetime import datetime as _dt, timezone as _tz
        async with AsyncSessionLocal() as s:
            task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one_or_none()
            if not task or task.status not in OPEN_STATUSES:
                await msg.reply_text("Эта задача уже сдана или закрыта.")
                return
            me = (await s.execute(select(User).where(
                User.telegram_id == update.effective_user.id))).scalar_one_or_none()
            if fid:
                task.file_id, task.file_type = fid, ftype
            else:
                s.add(ReferenceItem(task_id=task.id, kind="link",
                                    url=link if "://" in link else "https://" + link,
                                    title="Сдано", added_by=me.id if me else None))
            task.status = "review"
            task.submitted_at = _dt.now(_tz.utc)
            task.accepted_at = task.accepted_at or task.submitted_at
            await s.commit()
            await _log_task_status(s, task.id, "review", update.effective_user.id)
            version = await _task_version(s, task.id)
            who = me.full_name if me else update.effective_user.first_name
            posted = await _post_for_review(context, s, task, version, who, fid, ftype, link)
            if posted:   # the file is in the topic; the AM in charge also gets it in private
                await _post_for_review(context, s, task, version, who, fid, ftype, link,
                                       chats=[(tg, None) for tg in await _project_am_tgs(s, task.project_id)
                                              if tg != update.effective_user.id])
    except Exception as e:
        logger.warning(f"dm_submission: {e}")
        await msg.reply_text("Не получилось сдать, попробуй ещё раз.")
        return
    await msg.reply_text(f"✅ Сдано: «{task.title}», версия {version}. "
                         + ("AM проверит в теме проекта." if posted else "AM получил на проверку."))
    try:
        from db.models import AsyncSessionLocal
        async with AsyncSessionLocal() as s:
            await _suggest_next(context, s, task)
    except Exception as e:
        logger.warning(f"suggest_next: {e}")


async def _project_am_tgs(s, project_id):
    """Telegram ids of the AM responsible for the project (project or client AM);
    all managers if nobody is set."""
    from db.models import Project, Client, User
    from sqlalchemy import select
    am_ids = set()
    if project_id:
        row = (await s.execute(select(Project.am_id, Client.am_id).join(
            Client, Client.id == Project.client_id, isouter=True).where(Project.id == project_id))).first()
        am_ids = {x for x in (row or ()) if x}
    q = select(User.telegram_id).where(User.is_active.is_(True), User.telegram_id.isnot(None))
    q = q.where(User.id.in_(am_ids)) if am_ids else q.where(User.role.in_(("admin", "am")))
    return list((await s.execute(q)).scalars().all())


async def _post_for_review(context, s, task, version, who, fid=None, ftype=None, link=None, chats=None,
                           client=False):
    """Show a handed-in work with ✅ Принять / 🔄 Правки: in the project's topic(s), or —
    if the project has none — in the managers' private chats. Returns True if posted to a topic."""
    from db.models import ProjectChat, User
    from sqlalchemy import select
    cap = (f"📎 Версия {version} · «{task.title}»\n👤 {who}" + (f"\n🔗 {link}" if link else "")
           + ("\n🕓 у клиента на утверждении" if client else ""))
    targets, in_topic = chats, False
    if targets is None:
        targets = (await s.execute(select(ProjectChat.chat_id, ProjectChat.thread_id)
                                   .where(ProjectChat.project_id == task.project_id))).all() if task.project_id else []
        in_topic = bool(targets)
        if not targets:
            targets = [(tg, None) for tg in (await s.execute(select(User.telegram_id).where(
                User.role.in_(MANAGER_ROLES), User.is_active.is_(True),
                User.telegram_id.isnot(None)))).scalars().all()]
    send = {"photo": context.bot.send_photo, "video": context.bot.send_video}.get(ftype, context.bot.send_document)
    for chat_id, thread_id in targets:
        try:
            if fid:
                m = await send(chat_id, fid, caption=cap[:1024], message_thread_id=thread_id or None,
                               reply_markup=_review_kb(task.id, client))
            else:
                m = await context.bot.send_message(chat_id, cap, message_thread_id=thread_id or None,
                                                   reply_markup=_review_kb(task.id, client))
            if in_topic and chat_id < 0:
                await _set_review_link(task.id, chat_id, m.message_id)
        except Exception as e:
            logger.warning(f"post_for_review {chat_id}: {e}")
    return in_topic


async def _set_review_link(task_id, chat_id, msg_id):
    try:
        from db.models import AsyncSessionLocal, Task
        from sqlalchemy import update as sa_update
        async with AsyncSessionLocal() as s:
            await s.execute(sa_update(Task).where(Task.id == task_id).values(
                review_chat_id=chat_id, review_msg_id=msg_id, review_nudged_at=None))
            await s.commit()
    except Exception as e:
        logger.warning(f"_set_review_link: {e}")


def _msg_link(chat_id, msg_id):
    """https://t.me/c/<id>/<msg> — opens the message (inside its topic) for group members."""
    c = str(chat_id)
    return f"https://t.me/c/{c[4:] if c.startswith('-100') else c.lstrip('-')}/{msg_id}" if chat_id and msg_id else None


def _work_hours(a, b):
    """Hours between a and b that fall into the working day (09:00–21:00 Tashkent)."""
    if not a or b <= a:
        return 0.0
    a, b = a.astimezone(_TASHKENT), b.astimezone(_TASHKENT)
    total, day = 0.0, a.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < b:
        lo, hi = max(a, day.replace(hour=9)), min(b, day.replace(hour=21))
        if hi > lo:
            total += (hi - lo).total_seconds() / 3600
        day += timedelta(days=1)
    return total


async def review_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«👀 На проверке» (AM): every handed-in work, each with ✅ Принять / 🔄 Правки."""
    msg = update.effective_message
    if await _pg_role(update.effective_user.id) not in MANAGER_ROLES:
        await msg.reply_text("Это меню для AM.")
        return
    try:
        from db.models import AsyncSessionLocal, Task, User, Project
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            q_rev = select(Task).where(Task.status.in_(("review", "client")))
            if await _pg_role(update.effective_user.id) == "am":
                from db.models import Client
                me = (await s.execute(select(User.id).where(
                    User.telegram_id == update.effective_user.id))).scalar_one()
                my_projects = select(Project.id).join(Client, Client.id == Project.client_id, isouter=True) \
                    .where((Project.am_id == me) | (Client.am_id == me))
                if (await s.execute(my_projects.limit(1))).first():
                    q_rev = q_rev.where(Task.project_id.in_(my_projects))
            tasks = (await s.execute(q_rev
                                     .order_by(Task.submitted_at.is_(None), Task.submitted_at)
                                     .limit(15))).scalars().all()
            if not tasks:
                await msg.reply_text("На проверке ничего нет 👌")
                return
            n_cli = len([t for t in tasks if t.status == "client"])
            await msg.reply_text(f"На проверке: {len(tasks) - n_cli}" + (f" · у клиента: {n_cli}" if n_cli else ""))
            for t in tasks:
                who = (await s.execute(select(User.full_name).where(
                    User.id == t.assignee_id))).scalar_one_or_none() if t.assignee_id else None
                proj = (await s.execute(select(Project.name).where(
                    Project.id == t.project_id))).scalar_one_or_none() if t.project_id else None
                version = await _task_version(s, t.id)
                await _post_for_review(context, s, t, version,
                                       f"{who or '—'}" + (f" · 📁 {proj}" if proj else ""),
                                       t.file_id, t.file_type, chats=[(msg.chat_id, None)],
                                       client=t.status == "client")
    except Exception as e:
        logger.warning(f"review_list: {e}")
        await msg.reply_text("Что-то пошло не так, попробуй ещё раз.")


async def _topic_project(s, chat_id, thread_id, is_forum=True):
    """Project bound to exactly this topic. In a forum an unbound topic has NO project —
    never «the first binding in the chat» (that put SMART_D / Ecopark files into an
    ASACAR task). Only a group without topics may fall back to its chat-wide binding."""
    from db.models import ProjectChat
    from sqlalchemy import select
    pid = (await s.execute(select(ProjectChat.project_id).where(
        ProjectChat.chat_id == chat_id, ProjectChat.thread_id.is_not_distinct_from(thread_id or None))
        .order_by(ProjectChat.id.desc()).limit(1))).scalar_one_or_none()
    if pid or is_forum:
        return pid
    return (await s.execute(select(ProjectChat.project_id).where(
        ProjectChat.chat_id == chat_id).order_by(ProjectChat.id.desc()).limit(1))).scalar_one_or_none()


def _tk_now():
    from datetime import datetime as _dt
    return _dt.now(_TASHKENT)


# ── deadlines: «2 часа до дедлайна» + «просрочена» (not at night) ─────

def _quiet_now():
    """21:00–09:00 Tashkent: overdue notices wait for the morning."""
    h = _tk_now().hour
    return h >= 21 or h < 9


async def pg_overdue_job(context: ContextTypes.DEFAULT_TYPE):
    """Every ~5 min: (1) remind assignees 2 h before the deadline (task not handed in),
    (2) notify about tasks overdue by >15 min, once each — but not 21:00–09:00."""
    try:
        from db.models import AsyncSessionLocal, Task, ProjectChat, TaskAssignee, User
        from sqlalchemy import select, or_
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        now = _dt.now(_tz.utc)
        async with AsyncSessionLocal() as s:
            soon = (await s.execute(select(Task).where(
                Task.deadline.isnot(None), Task.deadline > now, Task.deadline <= now + _td(hours=2),
                Task.status.in_(("pending", "in_progress", "revision")),
                Task.remind_notified_at.is_(None)).limit(50))).scalars().all()
            for task in soon:
                left = int((task.deadline - now).total_seconds() // 60)
                left_s = f"{left // 60} ч {left % 60} мин" if left >= 60 else f"{left} мин"
                dl = task.deadline.astimezone(_TASHKENT).strftime("%H:%M")
                if task.status == "pending":      # not even started
                    await _dm_assignees(context, s, task,
                                        f"⏳ До дедлайна {left_s} (в {dl}), а задача ещё не в работе:\n«{task.title}»\nНачни 👇",
                                        kb=InlineKeyboardMarkup([[InlineKeyboardButton("▶ В работу", callback_data=f"take_{task.id}")]]))
                else:
                    await _dm_assignees(context, s, task,
                                        f"⏳ До дедлайна {left_s} (в {dl}): {task.title}\n"
                                        f"Готово — сдавай 👇", kb=_submit_btn(task.id))
                task.remind_notified_at = now
            await s.commit()

            # «you said you'd take the revisions at 15:40»
            due = (await s.execute(select(Task).where(
                Task.status == "revision", Task.eta_at.isnot(None), Task.eta_at <= now,
                Task.eta_notified_at.is_(None)).limit(50))).scalars().all()
            for task in due:
                await _dm_assignees(context, s, task,
                                    f"⏰ {task.eta_at.astimezone(_TASHKENT):%H:%M} — время взяться за правки "
                                    f"«{task.title}»", kb=_submit_btn(task.id, "📤 Сдать новую версию"))
                task.eta_notified_at = now
            await s.commit()

            if _quiet_now():
                return
            # new task not confirmed: ask again after 2 h, tell the AM 2 h after that
            unseen = (await s.execute(select(Task).where(
                Task.accepted_at.is_(None), Task.accept_asked_at.isnot(None),
                Task.accept_escalated_at.is_(None),
                Task.status.in_(("pending", "overdue", "in_progress")),
                Task.accept_asked_at < now - _td(hours=2)).limit(50))).scalars().all()
            for task in unseen:
                if task.accept_nudged_at is None:
                    await _dm_assignees(context, s, task, f"👀 Ты ещё не подтвердил задачу «{task.title}»"
                                        + (f"\n⏰ {task.deadline.astimezone(_TASHKENT):%d.%m %H:%M}" if task.deadline else "")
                                        + "\n\nТак AM видит, что задача у тебя. Не успеваешь — жми ⏰",
                                        kb=_task_kb(task.id))
                    task.accept_nudged_at = now
                elif task.accept_nudged_at < now - _td(hours=2):
                    from db.models import TaskAssignee, User
                    names = (await s.execute(select(User.full_name).join(TaskAssignee, TaskAssignee.user_id == User.id)
                             .where(TaskAssignee.task_id == task.id))).scalars().all()
                    am = await _task_author_tg(s, task)
                    if am:
                        try:
                            await context.bot.send_message(
                                am, f"❓ {', '.join(names) or 'Исполнитель'} не подтвердил задачу «{task.title}» "
                                    f"(напоминали дважды). Свяжись напрямую.")
                        except Exception:
                            pass
                    task.accept_escalated_at = now
            await s.commit()

            # a version waits for the AM's review > 4 working hours → one message per AM, once a day
            waiting = (await s.execute(select(Task).where(
                Task.status == "review", Task.submitted_at.isnot(None),
                or_(Task.review_nudged_at.is_(None), Task.review_nudged_at < now - _td(hours=24)))
                .limit(100))).scalars().all()
            per_am = {}
            for task in waiting:
                h = _work_hours(task.submitted_at, now)
                if h < 4:
                    continue
                for am in await _project_am_tgs(s, task.project_id):
                    per_am.setdefault(am, []).append((task, h))
            for am, items in per_am.items():
                lines = []
                for task, h in sorted(items, key=lambda x: -x[1])[:15]:
                    who = ", ".join((await s.execute(select(User.full_name).join(TaskAssignee, TaskAssignee.user_id == User.id)
                                     .where(TaskAssignee.task_id == task.id))).scalars().all()) or "—"
                    link = _msg_link(task.review_chat_id, task.review_msg_id)
                    lines.append(f"• «{task.title}» — {who}, ждёт ~{round(h)} раб. ч" + (f"\n  {link}" if link else ""))
                try:
                    await context.bot.send_message(am, "👀 Ждут твоей проверки дольше 4 рабочих часов:\n\n" + "\n".join(lines)
                                                   + "\n\nПроверь: ✅ Принять / 🔄 Правки под версией в теме "
                                                     "или «👀 На проверке» внизу.", disable_web_page_preview=True)
                except Exception:
                    pass
            for task in waiting:
                if _work_hours(task.submitted_at, now) >= 4:
                    task.review_nudged_at = now
            await s.commit()

            # the client has been silent for a day -> nudge the AM who sent it
            from db.models import StatusEvent, User
            silent = (await s.execute(select(Task, User.telegram_id)
                      .join(StatusEvent, (StatusEvent.entity == "task") & (StatusEvent.entity_id == Task.id)
                            & (StatusEvent.status == "client"))
                      .join(User, User.id == StatusEvent.actor_id)
                      .where(Task.status == "client", Task.client_nudged_at.is_(None),
                             StatusEvent.created_at < now - _td(hours=24))
                      .order_by(StatusEvent.created_at.desc()).limit(50))).all()
            for task, am_tg in silent:
                if task.client_nudged_at:
                    continue
                try:
                    await context.bot.send_message(
                        am_tg, f"🕓 Клиент молчит больше суток по «{task.title}» — напомни ему.",
                        reply_markup=_review_kb(task.id, client=True))
                except Exception:
                    pass
                task.client_nudged_at = now
            await s.commit()

            tasks = (await s.execute(select(Task).where(
                Task.deadline.isnot(None), Task.deadline < now - _td(minutes=15),
                Task.status.in_(("pending", "in_progress")),
                Task.overdue_notified_at.is_(None)).limit(50))).scalars().all()
            for task in tasks:
                dl = task.deadline.astimezone(_TASHKENT).strftime("%d.%m %H:%M")
                await _dm_assignees(context, s, task, f"⏰ Просрочена задача: {task.title}\nДедлайн был {dl}",
                                    kb=_submit_btn(task.id))
                for chat_id, thread_id in (await s.execute(select(
                        ProjectChat.chat_id, ProjectChat.thread_id)
                        .where(ProjectChat.project_id == task.project_id))).all():
                    try:
                        await context.bot.send_message(chat_id, f"⏰ Просрочена: {task.title} (дедлайн {dl})",
                                                       message_thread_id=thread_id or None)
                    except Exception:
                        pass
                task.overdue_notified_at = _dt.now(_tz.utc)
                task.status = "overdue"
            await s.commit()
    except Exception as e:
        logger.warning(f"pg_overdue_job: {e}")


def _shoot_kb(shoot_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Принял", callback_data=f"shok_{shoot_id}"),
                                  InlineKeyboardButton("❌ Не смогу", callback_data=f"shno_{shoot_id}")]])


async def shoot_answer_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«✅ Принял / ❌ Не смогу» under a shoot invitation → recorded + the AM who set it is told."""
    q = update.callback_query
    action, sid = q.data.split("_")
    sid = int(sid)
    try:
        from db.models import AsyncSessionLocal, ShootSession, ShootParticipant, User
        from sqlalchemy import select
        from datetime import datetime as _dt, timezone as _tz
        async with AsyncSessionLocal() as s:
            me = (await s.execute(select(User).where(User.telegram_id == q.from_user.id))).scalar_one_or_none()
            sh = (await s.execute(select(ShootSession).where(ShootSession.id == sid))).scalar_one_or_none()
            part = (await s.execute(select(ShootParticipant).where(
                ShootParticipant.shoot_id == sid, ShootParticipant.user_id == (me.id if me else 0)))).scalar_one_or_none()
            if not sh or sh.status == "cancelled" or not part:
                await q.answer("Съёмка отменена или тебя убрали из команды", show_alert=True)
                await q.edit_message_reply_markup(None)
                return
            ok = action == "shok"
            part.response = "accepted" if ok else "declined"
            part.responded_at = _dt.now(_tz.utc)
            await s.commit()
            when = sh.shoot_at.astimezone(_TASHKENT).strftime("%d.%m %H:%M") if sh.shoot_at else "дата не задана"
            am = (await s.execute(select(User.telegram_id).where(User.id == sh.created_by))).scalar_one_or_none() \
                if sh.created_by else None
            if not am:
                ams = await _project_am_tgs(s, sh.project_id)
                am = ams[0] if ams else None
    except Exception as e:
        logger.warning(f"shoot_answer_cb: {e}")
        await q.answer("Не получилось, попробуй ещё раз", show_alert=True)
        return
    await q.answer("Записал ✅" if ok else "Записал — AM узнает")
    base = (q.message.text or "").split("\n\nПодтверди")[0]
    await q.edit_message_text(base + ("\n\n✅ Ты подтвердил съёмку" if ok else
                                      "\n\n❌ Ты отметил, что не сможешь — AM в курсе"))
    if am and am != q.from_user.id:
        try:
            await context.bot.send_message(
                am, (f"✅ {me.full_name} подтвердил съёмку «{sh.title}» — {when}" if ok else
                     f"❌ {me.full_name} не сможет на съёмку «{sh.title}» — {when}. Найди замену в приложении."))
        except Exception:
            pass


async def shoot_reminder_job(context: ContextTypes.DEFAULT_TYPE):
    """From 19:00 Tashkent: remind the crew about tomorrow's shoots (once per shoot),
    with place, time, project and the gear checklist."""
    now = _tk_now()
    if now.hour < 19:
        return
    try:
        import json
        from datetime import datetime as _dt
        from db.models import AsyncSessionLocal, ShootSession, ShootParticipant, User, Project
        from sqlalchemy import select
        tomorrow = (now + timedelta(days=1)).date()
        start = _dt(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=_TASHKENT)
        async with AsyncSessionLocal() as s:
            shoots = (await s.execute(select(ShootSession).where(
                ShootSession.shoot_at >= start, ShootSession.shoot_at < start + timedelta(days=1),
                ShootSession.status == "planned", ShootSession.reminded_at.is_(None)))).scalars().all()
            for sh in shoots:
                crew = (await s.execute(select(User.telegram_id, User.full_name, ShootParticipant.response)
                        .join(ShootParticipant, ShootParticipant.user_id == User.id)
                        .where(ShootParticipant.shoot_id == sh.id, User.telegram_id.isnot(None)))).all()
                tgs = [tg for tg, _, resp in crew if resp != "declined"]
                proj = (await s.execute(select(Project.name).where(
                    Project.id == sh.project_id))).scalar_one_or_none() if sh.project_id else None
                try:
                    items = json.loads(sh.checklist or "[]")
                except ValueError:
                    items = []
                gear = "\n".join(f"{'✅' if it.get('done') else '⬜'} {it.get('t')}" for it in items if it.get("t"))
                text = (f"🎬 Завтра съёмка: {sh.title}\n"
                        f"🕒 {sh.shoot_at.astimezone(_TASHKENT).strftime('%d.%m %H:%M')}\n"
                        + (f"📍 {sh.location}\n" if sh.location else "")
                        + (f"📁 {proj}\n" if proj else "")
                        + (f"\nЧек-лист техники:\n{gear}\n" if gear else "")
                        + "\nПроверь технику и заряди батареи сегодня вечером 🔋")
                silent = {tg for tg, _, resp in crew if resp is None}
                for tg in tgs:
                    try:
                        await context.bot.send_message(
                            tg, text + ("\n\nТы ещё не подтвердил 👇" if tg in silent else ""),
                            reply_markup=_shoot_kb(sh.id) if tg in silent else None)
                    except Exception:
                        pass
                # the AM: who hasn't confirmed / can't come
                waiting = [n for _, n, resp in crew if resp is None]
                no = [n for _, n, resp in crew if resp == "declined"]
                if waiting or no:
                    am = (await s.execute(select(User.telegram_id).where(User.id == sh.created_by))).scalar_one_or_none() \
                        if sh.created_by else None
                    for tg in ([am] if am else await _project_am_tgs(s, sh.project_id)):
                        try:
                            await context.bot.send_message(
                                tg, f"🎬 Завтра «{sh.title}» {sh.shoot_at.astimezone(_TASHKENT):%H:%M}"
                                    + (f"\n❓ Не подтвердили: {', '.join(waiting)}" if waiting else "")
                                    + (f"\n❌ Не смогут: {', '.join(no)}" if no else ""))
                        except Exception:
                            pass
                sh.reminded_at = _dt.now(_TASHKENT)
            await s.commit()
    except Exception as e:
        logger.warning(f"shoot_reminder_job: {e}")


async def _pg_user_id(telegram_id: int):
    try:
        from db.models import AsyncSessionLocal, User
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            return (await s.execute(
                select(User.id).where(User.telegram_id == telegram_id))).scalar_one_or_none()
    except Exception as e:
        logger.warning(f"_pg_user_id failed: {e}")
        return None


async def bind_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bind [название] — в теме супергруппы: привязать тему к проекту, чтобы
    уведомления по нему падали сюда. С аргументом — сразу создаёт клиента и
    проект с этим именем. admin / am / director."""
    msg = update.effective_message
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("Команду /bind нужно писать в нужной теме супергруппы проекта.")
        return
    role = await _pg_role(update.effective_user.id)
    if role not in ("admin", "am", "director"):
        await msg.reply_text("Привязывать темы к проектам может админ, АМ или Директор.")
        return

    thread_id = _thread_of(msg) or 0
    arg = " ".join(context.args).strip() if context.args else ""

    # ── /bind Название → создать клиента + проект + привязать ──
    if arg:
        name = arg[:80]
        uid = await _pg_user_id(update.effective_user.id)
        try:
            from db.models import AsyncSessionLocal, Client, Project, ProjectChat
            from sqlalchemy import select, func, delete as sa_delete
            async with AsyncSessionLocal() as s:
                # Same name as an existing active client -> bind to it instead of a duplicate.
                client = (await s.execute(select(Client).where(
                    func.lower(func.trim(Client.name)) == name.lower(),
                    Client.is_active.is_(True)).order_by(Client.id).limit(1))).scalar_one_or_none()
                existed = client is not None
                if not client:
                    client = Client(name=name, am_id=uid, telegram_id=chat.id, is_active=True)
                    s.add(client)
                    await s.flush()
                project = (await s.execute(select(Project).where(
                    Project.client_id == client.id, Project.is_active.is_(True))
                    .order_by(Project.id).limit(1))).scalar_one_or_none() if existed else None
                if not project:
                    project = Project(client_id=client.id, name=client.name, am_id=uid, is_active=True)
                    s.add(project)
                    await s.flush()
                await s.execute(sa_delete(ProjectChat).where(
                    ProjectChat.chat_id == chat.id,
                    ProjectChat.thread_id == (thread_id or None)))
                s.add(ProjectChat(project_id=project.id, chat_id=chat.id,
                                  thread_id=thread_id or None, title=chat.title, bound_by=uid))
                await s.commit()
        except Exception as e:
            logger.warning(f"bind create failed: {e}")
            await msg.reply_text("Не получилось создать клиента. Попробуй позже.")
            return
        if existed:
            await msg.reply_text(
                f"✅ Клиент «{client.name}» уже есть — эта тема привязана к его проекту "
                f"«{project.name}».")
            return
        await msg.reply_text(
            f"✅ Клиент и проект «{name}» созданы, эта тема привязана.\n"
            f"Задачи, контент и съёмки по проекту будут падать сюда. "
            f"Переименовать или добавить данные — в приложении: Ещё → Клиенты.")
        return

    # ── /bind без аргумента → список проектов + подсказка ──
    try:
        from db.models import AsyncSessionLocal, Project, Client
        from sqlalchemy import select
        async with AsyncSessionLocal() as s:
            rows = (await s.execute(
                select(Project.id, Project.name, Client.name)
                .join(Client, Client.id == Project.client_id, isouter=True)
                .where(Project.is_active.is_(True))
                .order_by(Client.name, Project.name)
            )).all()
    except Exception as e:
        logger.warning(f"bind_cmd list failed: {e}")
        await msg.reply_text("Не получилось загрузить проекты. Попробуй позже.")
        return

    hint = "Новый клиент: напиши  /bind Название клиента"
    if not rows:
        await msg.reply_text(
            "Пока нет ни одного проекта.\n\n" + hint)
        return
    kb = [[InlineKeyboardButton(
        (f"{cl} — {pn}" if cl else pn)[:60],
        callback_data=f"pcbind_{pid}_{thread_id}")] for pid, pn, cl in rows[:60]]
    await msg.reply_text(
        "К какому проекту привязать эту тему?\n"
        "Уведомления по проекту будут приходить сюда (и в личку исполнителю).\n\n"
        + hint,
        reply_markup=InlineKeyboardMarkup(kb))


async def bind_pick_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        _, pid, thread_id = q.data.split("_")
        pid, thread_id = int(pid), int(thread_id)
    except ValueError:
        return
    chat = update.effective_chat
    role = await _pg_role(update.effective_user.id)
    if role not in ("admin", "am", "director"):
        await q.edit_message_text("Нет прав.")
        return
    try:
        from db.models import AsyncSessionLocal, Project, ProjectChat, Client
        from sqlalchemy import select, delete as sa_delete
        async with AsyncSessionLocal() as s:
            row = (await s.execute(select(Project.name, Client.name).join(
                Client, Client.id == Project.client_id, isouter=True).where(Project.id == pid))).first()
            proj = row[0] if row else None
            cl = row[1] if row else None
            if not proj:
                await q.edit_message_text("Проект не найден.")
                return
            await s.execute(sa_delete(ProjectChat).where(
                ProjectChat.chat_id == chat.id,
                ProjectChat.thread_id == (thread_id or None)))
            s.add(ProjectChat(project_id=pid, chat_id=chat.id,
                              thread_id=thread_id or None,
                              title=chat.title,
                              bound_by=None))
            await s.commit()
    except Exception as e:
        logger.warning(f"bind_pick_cb failed: {e}")
        await q.edit_message_text("Не получилось сохранить привязку.")
        return
    await q.edit_message_text(
        f"✅ Тема привязана к проекту «{proj}»" + (f" · клиент {cl}" if cl else "") + ".\n"
        f"Новые задачи этого проекта будут падать сюда. Проверить: /where · отвязать: /unbind")


async def unbind_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return
    role = await _pg_role(update.effective_user.id)
    if role not in ("admin", "am", "director"):
        await msg.reply_text("Только админ или АМ.")
        return
    thread_id = _thread_of(msg)
    try:
        from db.models import AsyncSessionLocal, ProjectChat
        from sqlalchemy import delete as sa_delete
        async with AsyncSessionLocal() as s:
            res = await s.execute(sa_delete(ProjectChat).where(
                ProjectChat.chat_id == chat.id,
                ProjectChat.thread_id == (thread_id or None)))
            await s.commit()
        await msg.reply_text("🔌 Привязка снята." if res.rowcount else "Тут ничего не было привязано.")
    except Exception as e:
        logger.warning(f"unbind failed: {e}")


async def install_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📲 *WHY NOT? OS на рабочий стол*\n\n"
        "1. Открой приложение кнопкой ниже\n"
        "2. Внутри: меню *⋮* (вверху справа) → «Добавить на главный экран»\n"
        "3. Готово — иконка на экране, открывается сразу в приложение\n\n"
        "_Так приложение работает с твоим Telegram-аккаунтом. "
        "Не добавляй через Safari — там будет отдельная веб-версия без входа._"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await update.message.reply_text(text, reply_markup=kb, parse_mode="Markdown",
                                    disable_web_page_preview=True)


async def _post_init(app: Application):
    """Set the persistent 'Открыть приложение' menu button + command list."""
    try:
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Открыть приложение",
                                        web_app=WebAppInfo(url=WEBAPP_URL))
        )
        await app.bot.set_my_commands([
            BotCommand("start",   "Открыть приложение"),
            BotCommand("install", "Поставить иконку на телефон"),
            BotCommand("bind",    "Привязать тему к проекту / завести клиента (AM)"),
            BotCommand("where",   "К какому проекту привязана эта тема"),
            BotCommand("task",    "Задача из сообщения: ответь /task @кто завтра 13:00 (AM)"),
            BotCommand("shoot",   "Съёмка из сообщения: ответь /shoot пятница 10:00 @кто (AM)"),
        ])
        logger.info("✅ menu button + commands set")
    except Exception as e:
        logger.warning(f"post_init setup failed: {e}")


# ── main ────────────────────────────────────────────────────────

def build_app(builder=None):
    """All handlers + jobs. `builder` lets a test harness plug in a recording bot."""
    app = (builder or Application.builder().token(TOKEN)).post_init(_post_init).build()

    app.job_queue.run_repeating(pg_overdue_job, interval=300, first=90)
    app.job_queue.run_repeating(shoot_reminder_job, interval=300, first=120)
    # scheduled announcements: checked every minute and right after a (re)start
    app.job_queue.run_repeating(announcements_job, interval=60, first=10)

    # Commands
    app.add_handler(CommandHandler("start",   start))
    app.add_handler(CommandHandler("install", install_cmd))
    app.add_handler(CommandHandler("bind",    bind_cmd))
    app.add_handler(CommandHandler("unbind",  unbind_cmd))
    app.add_handler(CommandHandler("where",   where_cmd))
    app.add_handler(CommandHandler("task",    task_cmd))
    app.add_handler(CommandHandler("shoot",   shoot_cmd))
    app.add_handler(CommandHandler("announce", announce_cmd))
    app.add_handler(CommandHandler("cancel",  cancel_cmd))
    app.add_handler(CallbackQueryHandler(draft_cb, pattern=r"^dr_(ok|app|no|proj_\d+)$"))
    app.add_handler(CallbackQueryHandler(shoot_card_cb, pattern=r"^sh(mv|cx)_\d+$"))
    app.add_handler(CallbackQueryHandler(announce_cb, pattern=r"^an_"))
    app.add_handler(CallbackQueryHandler(announce_cancel_cb, pattern=r"^anx_\d+$"))
    app.add_handler(CallbackQueryHandler(bind_pick_cb, pattern=r"^pcbind_\d+_\d+$"))

    # Group media log + reaction-to-reference
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.VIDEO | filters.Document.ALL) & filters.ChatType.GROUPS, group_media_log), group=1)
    app.add_handler(MessageReactionHandler(reaction_ref))
    # File submission -> "which task?" prompt, in its own group too
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.VIDEO | filters.Document.ALL) & filters.ChatType.GROUPS,
        submit_file_prompt), group=2)
    app.add_handler(CallbackQueryHandler(file_choice_cb, pattern=r"^fb_(sub|ref|src|no)_\d+$"))
    app.add_handler(CallbackQueryHandler(stale_file_cb, pattern=r"^sub(file|ref|new|skip|undo)_"))
    # AM review in the group: ✅ / 🔄 buttons + the reply with what to fix
    app.add_handler(CallbackQueryHandler(review_cb, pattern=r"^rv(ok|fix|cli)_\d+$"))
    app.add_handler(CallbackQueryHandler(eta_cb, pattern=r"^eta(now|set)_\d+$"))
    app.add_handler(CallbackQueryHandler(take_cb, pattern=r"^take_\d+$"))
    app.add_handler(CallbackQueryHandler(shoot_answer_cb, pattern=r"^sh(ok|no)_\d+$"))
    app.add_handler(CallbackQueryHandler(task_accept_cb, pattern=r"^tk(ok|late)_\d+$"))
    app.add_handler(CallbackQueryHandler(revision_send_cb, pattern=r"^rv(send|cancel)$"))
    # private chat: role keyboard, hand-in of a file / link, review list
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.Text([BTN_SUBMIT]), submit_menu))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.Text([BTN_REVIEW]), review_list))
    app.add_handler(CallbackQueryHandler(submit_pick_cb, pattern=r"^dmsub_\d+$"))
    app.add_handler(MessageHandler(
        filters.TEXT & filters.REPLY & ~filters.COMMAND,      # group topic or the AM's private chat
        revision_comment_reply), group=3)
    app.add_handler(MessageHandler(
        filters.TEXT & filters.REPLY & filters.ChatType.GROUPS & ~filters.COMMAND, shoot_move_reply), group=6)
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & ~filters.COMMAND & ~filters.REPLY
        & ~filters.Text([BTN_SUBMIT, BTN_REVIEW, BTN_APP])
        & (filters.PHOTO | filters.VIDEO | filters.Document.ALL | filters.TEXT), dm_submission), group=5)

    return app


def main():
    app = build_app()
    logger.info("✅ WHY NOT? OS бот запущен")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
