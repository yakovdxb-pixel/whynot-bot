"""
End-to-end simulation of the bot with a 9-person team, no Telegram needed.

The real bot runs (all handlers, filters, jobs, Postgres); only Telegram is replaced by
a recording bot. Prints a transcript per chat and a list of checks.

    DATABASE_URL=postgresql+asyncpg://postgres@/sim?host=... BOT_TOKEN=123:FAKE \
        .venv/bin/python tests/sim_team.py

Uses (and wipes) its own database — never point it at production.
"""
import asyncio
import itertools
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOT_TOKEN", "123456:FAKE")
assert "prod" not in os.environ.get("DATABASE_URL", "") and "railway" not in os.environ.get("DATABASE_URL", ""), \
    "sim wipes its database — use a local one"
import bot  # noqa: E402
from telegram import Update  # noqa: E402
from telegram.ext import ExtBot, Application  # noqa: E402

TK = timezone(timedelta(hours=5))
GROUP, THREAD, UNBOUND = -100500, 7, 99
_mid = itertools.count(1000)
LOG = []            # (chat_id, kind, text, buttons)
SENT = {}           # (chat_id, message_id) -> message dict
DELETED = set()
NAMES = {}
CURRENT_ACTOR = [0]
CHECKS = []

TEAM = [  # telegram id, name, role
    (1001, "Дилшод", "director"),
    (1002, "Малика", "am"), (1003, "Отабек", "am"), (1004, "Сардор", "am"), (1005, "Шохмида", "am"),
    (1006, "Баходир", "videographer"), (1007, "Абдуллох", "videographer"),
    (1008, "Асадбек", "designer"),
    (1009, "Жасур", "driver"),
]
TG = {n: t for t, n, _ in TEAM}
UNAME = {"Баходир": "bahodir", "Абдуллох": "abdulloh", "Асадбек": "asadbek", "Жасур": "jasur", "Малика": "malika"}
PINS = []
NAMES.update({t: n for t, n, _ in TEAM})


def check(cond, what):
    CHECKS.append(("✅" if cond else "❌", what))


def _markup(rm):
    if rm is None:
        return None
    d = rm.to_dict() if hasattr(rm, "to_dict") else rm
    if isinstance(d, str):
        d = json.loads(d)
    if "inline_keyboard" in d:
        return [[b["text"] for b in row] for row in d["inline_keyboard"]], "inline"
    if "keyboard" in d:
        return [[(b["text"] if isinstance(b, dict) else b) for b in row] for row in d["keyboard"]], "reply"
    if d.get("force_reply"):
        return [["(поле ответа)"]], "force"
    return None


class RecBot(ExtBot):
    async def _do_post(self, endpoint, data, **kw):
        if endpoint == "getMe":
            return {"id": 999, "is_bot": True, "first_name": "WhyNot", "username": "whynot_sim_bot"}
        if endpoint == "deleteMessage":
            LOG.append((int(data["chat_id"]), "🗑", f"удалено сообщение {data['message_id']}", None))
            DELETED.add((int(data["chat_id"]), int(data["message_id"])))
            return True
        if endpoint == "pinChatMessage":
            PINS.append((int(data["chat_id"]), int(data["message_id"])))
            return True
        if endpoint == "answerCallbackQuery":
            if data.get("text"):
                LOG.append((CURRENT_ACTOR[0], "alert" if data.get("show_alert") else "toast", data["text"], None))
            return True
        if endpoint.startswith("send") or endpoint.startswith("edit"):
            chat = int(data.get("chat_id") or 0)
            mid = int(data["message_id"]) if "message_id" in data else next(_mid)
            text = data.get("text") or data.get("caption") or ""
            prev = SENT.get((chat, mid), {})
            if endpoint == "editMessageReplyMarkup":
                text = prev.get("text") or prev.get("caption") or ""
            rm = _markup(data.get("reply_markup"))
            kind = {"sendPhoto": "📷", "sendVideo": "🎬", "sendDocument": "📄"}.get(
                endpoint, "✏️" if endpoint.startswith("edit") else "💬")
            LOG.append((chat, kind, text, rm))
            msg = {"message_id": mid, "date": int(time.time()),
                   "chat": {"id": chat, "type": "supergroup" if chat < 0 else "private",
                            **({"is_forum": True, "title": "WHYNOT (Задачи)"} if chat < 0
                               else {"first_name": NAMES.get(chat, "x")})},
                   "from": {"id": 999, "is_bot": True, "first_name": "WhyNot"}}
            if data.get("message_thread_id"):
                msg["message_thread_id"] = int(data["message_thread_id"]); msg["is_topic_message"] = True
            media = {"sendPhoto": "photo", "sendVideo": "video", "sendDocument": "document"}.get(endpoint)
            if media or any(k in prev for k in ("photo", "video", "document")):
                media = media or next(k for k in ("photo", "video", "document") if k in prev)
                fid = str(data.get(media) or "F")
                msg[media] = ([{"file_id": fid, "file_unique_id": "u", "width": 1, "height": 1}] if media == "photo"
                              else {"file_id": fid, "file_unique_id": "u", **({"width": 1, "height": 1, "duration": 1} if media == "video" else {})})
                msg["caption"] = text
            else:
                msg["text"] = text
            if rm and rm[1] == "inline":
                raw = data["reply_markup"]
                msg["reply_markup"] = json.loads(json.dumps(raw.to_dict() if hasattr(raw, "to_dict") else raw))
            SENT[(chat, mid)] = msg
            return msg
        return True


def user(name):
    return {"id": TG[name], "is_bot": False, "first_name": name}


def msg(name, chat=None, text=None, photo=None, video=None, size=0, reply_to=None, thread=None, album=None, anon=False,
        entities=None, caption=None):
    chat = chat or TG[name]
    m = {"message_id": next(_mid), "date": int(time.time()),
         "from": ({"id": bot.ANON_ADMIN_ID, "is_bot": True, "first_name": "Group"} if anon else user(name)),
         "chat": {"id": chat, "type": "supergroup" if chat < 0 else "private",
                  **({"is_forum": True, "title": "WHYNOT (Задачи)"} if chat < 0 else {"first_name": name})}}
    if anon:
        m["sender_chat"] = {"id": chat, "type": "supergroup", "title": "WHYNOT (Задачи)"}
    if thread:
        m["message_thread_id"] = thread; m["is_topic_message"] = True
    if text is not None:
        m["text"] = text
        ents = list(entities or [])
        if text.startswith("/"):
            ents.append({"type": "bot_command", "offset": 0, "length": len(text.split()[0])})
        i = 0
        while True:      # @mentions, as Telegram marks them (UTF-16 offsets = len for BMP text)
            i = text.find("@", i)
            if i < 0:
                break
            j = i + 1
            while j < len(text) and (text[j].isalnum() or text[j] == "_"):
                j += 1
            if j > i + 1:
                ents.append({"type": "mention", "offset": i, "length": j - i})
            i = j
        if ents:
            m["entities"] = ents
    if caption is not None:
        m["caption"] = caption
    if photo:
        m["photo"] = [{"file_id": photo, "file_unique_id": photo, "width": 1, "height": 1, "file_size": size or 1000}]
    if video:
        m["video"] = {"file_id": video, "file_unique_id": video, "width": 1, "height": 1, "duration": 30, "file_size": size or 5000}
    if reply_to:
        m["reply_to_message"] = reply_to
    if album:
        m["media_group_id"] = album
    SENT[(chat, m["message_id"])] = m
    return m


async def send(app, name, **kw):
    CURRENT_ACTOR[0] = TG[name]
    m = msg(name, **kw)
    label = m.get("text") or ("[фото]" if kw.get("photo") else "[видео]" if kw.get("video") else "")
    LOG.append((m["chat"]["id"], f"👤 {name}" + (" (аноним)" if kw.get("anon") else ""), label, None))
    await app.process_update(Update.de_json({"update_id": next(_mid), "message": m}, app.bot))
    return m


async def press(app, name, message, label):
    CURRENT_ACTOR[0] = TG[name]
    kb = (message.get("reply_markup") or {}).get("inline_keyboard") or []
    btn = next((b for row in kb for b in row if label in b["text"]), None)
    assert btn, f"no button {label!r} on: {message.get('text') or message.get('caption')} / {[b['text'] for r in kb for b in r]}"
    LOG.append((message["chat"]["id"], f"👆 {name}", f"[{btn['text']}]", None))
    cq = {"id": str(next(_mid)), "from": user(name), "chat_instance": "x", "data": btn["callback_data"], "message": message}
    await app.process_update(Update.de_json({"update_id": next(_mid), "callback_query": cq}, app.bot))


async def react(app, name, message, emoji, thread=None):
    CURRENT_ACTOR[0] = TG[name]
    LOG.append((GROUP, f"👆 {name}", f"реакция {emoji}", None))
    upd = {"update_id": next(_mid), "message_reaction": {
        "chat": {"id": GROUP, "type": "supergroup", "is_forum": True, "title": "WHYNOT (Задачи)"},
        "message_id": message["message_id"], "user": user(name), "date": int(time.time()),
        "old_reaction": [], "new_reaction": [{"type": "emoji", "emoji": emoji}]}}
    await app.process_update(Update.de_json(upd, app.bot))


def last(chat, contains=None, with_button=None):
    for (c, mid), m in reversed(list(SENT.items())):
        if c != chat or m.get("from", {}).get("id") != 999 or (c, mid) in DELETED:
            continue
        body = m.get("text") or m.get("caption") or ""
        if contains and contains not in body:
            continue
        if with_button and with_button not in json.dumps(m.get("reply_markup") or {}, ensure_ascii=False):
            continue
        return m
    raise AssertionError(f"no bot message in {chat} with {contains!r}/{with_button!r}")


def labels(m):
    return [b["text"] for row in (m.get("reply_markup") or {}).get("inline_keyboard", []) for b in row]


async def seed():
    from db.models import AsyncSessionLocal, User, Client, Project, ProjectChat, Task, TaskAssignee
    from sqlalchemy import text
    async with AsyncSessionLocal() as s:
        for t in ["status_events", "task_assignees", "reference_items", "group_media", "shoot_participants",
                  "shoot_sessions", "tasks", "project_chats", "projects", "clients", "users"]:
            await s.execute(text(f"TRUNCATE {t} RESTART IDENTITY CASCADE"))
        ids = {}
        for t, n, r in TEAM:
            u = User(telegram_id=t, full_name=n, role=r, is_active=True, username=UNAME.get(n))
            s.add(u); await s.flush(); ids[n] = u.id
        c = Client(name="Plum", am_id=ids["Малика"]); s.add(c); await s.flush()
        p = Project(client_id=c.id, name="Plum", am_id=ids["Малика"], is_active=True); s.add(p); await s.flush()
        s.add(ProjectChat(project_id=p.id, chat_id=GROUP, thread_id=THREAD, title="Plum"))
        c2 = Client(name="Akfa", am_id=ids["Отабек"]); s.add(c2); await s.flush()
        p2 = Project(client_id=c2.id, name="Akfa", am_id=ids["Отабек"], is_active=True); s.add(p2); await s.flush()
        s.add(ProjectChat(project_id=p2.id, chat_id=GROUP, thread_id=8, title="Akfa"))
        now = datetime.now(timezone.utc)

        def task(title, who, hours, kind=None, status="pending", project=p, client=c):
            tk = Task(title=title, project_id=project.id, client_id=client.id, status=status, type="general",
                      priority="normal", assignee_id=ids[who], created_by=ids["Малика"],
                      deadline=now + timedelta(hours=hours), job_kind=kind)
            s.add(tk); return tk
        T = {"reels": task("✂️ Монтаж: Рилс Plum", "Баходир", 5, "edit"),
             "stories": task("✂️ Монтаж: Сторис Plum", "Баходир", 26, "edit"),
             "cover": task("🎨 Дизайн: Обложка Plum", "Асадбек", 4, "design"),
             "props": task("🚗 Забрать реквизит для Plum", "Жасур", 1.5),
             "podcast": task("🎥 Съёмка: Подкаст Plum", "Абдуллох", 30, "shoot"),
             "podcast_edit": task("✂️ Монтаж: Подкаст Plum", "Абдуллох", 40, "edit"),
             "akfa": task("🎨 Дизайн: Баннер Akfa", "Асадбек", 50, "design", status="review", project=p2, client=c2)}
        await s.flush()
        T["akfa"].file_id, T["akfa"].file_type = "PH_AKFA", "photo"
        for tk in T.values():
            s.add(TaskAssignee(task_id=tk.id, user_id=tk.assignee_id))
        await s.commit()
        return ids, {k: v.id for k, v in T.items()}


async def db_task(tid):
    from db.models import AsyncSessionLocal, Task
    from sqlalchemy import select
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(Task).where(Task.id == tid))).scalar_one()


async def count(model, *where):
    from db.models import AsyncSessionLocal
    from sqlalchemy import select, func
    async with AsyncSessionLocal() as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def main():
    from db.models import AsyncSessionLocal, Task, StatusEvent, ReferenceItem
    from sqlalchemy import update as sa_update
    ids, T = await seed()
    app = bot.build_app(Application.builder().bot(RecBot("123456:FAKE")))
    await app.initialize()
    ctx = SimpleNamespace(bot=app.bot, application=app)
    real = bot._tk_now
    versions = lambda tid: count(StatusEvent, StatusEvent.entity_id == tid, StatusEvent.status == "review")

    # ── 1. keyboards ─────────────────────────────────────────────
    for t, n, r in TEAM:
        await send(app, n, text="/start")
    kb = {n: next((rm for c, k, tx, rm in reversed(LOG) if c == t and rm and rm[1] == "reply"), None) for t, n, _ in TEAM}
    check(kb["Малика"] and "👀 На проверке" in kb["Малика"][0][0], "AM: кнопки «👀 На проверке / 📱 Приложение»")
    check(kb["Дилшод"] and "👀 На проверке" in kb["Дилшод"][0][0], "Директор: те же кнопки, что AM")
    for n in ("Баходир", "Абдуллох", "Асадбек", "Жасур"):
        check(kb[n] and "📤 Сдать работу" in kb[n][0][0], f"{n}: «📤 Сдать работу / 📱 Приложение»")

    # ── 2. topics: unbound topic never borrows another project (ТЗ-3 №2) ──
    n0 = len(LOG)
    await send(app, "Баходир", chat=GROUP, thread=UNBOUND, video="SMARTD_1")
    await send(app, "Баходир", chat=GROUP, thread=UNBOUND, video="SMARTD_2")
    out = [tx for c, k, tx, _ in LOG[n0:] if c == GROUP and k == "💬"]
    check(len(out) == 1 and "не привязана" in out[0], "Файл в непривязанной теме → один раз «Тема не привязана, AM: /bind», без кнопок сдачи")
    check(await versions(T["reels"]) == 0 and await versions(T["stories"]) == 0, "…и файл НЕ стал версией чужой задачи (баг с Cobalt доп)")
    await send(app, "Малика", chat=GROUP, thread=UNBOUND, text="/where")
    check("ни к чему не привязана" in last(GROUP, "📍").get("text"), "/where в непривязанной теме — «не привязана»")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="/where")
    check("«Plum»" in last(GROUP, "📍").get("text") and "клиент Plum" in last(GROUP, "📍").get("text"), "/where в теме Plum — проект и клиент")
    await send(app, "Малика", chat=GROUP, thread=UNBOUND, text="/bind")
    await press(app, "Малика", last(GROUP, "К какому проекту"), "Akfa")
    check("Akfa" in last(GROUP, "Тема привязана").get("text") and "клиент Akfa" in last(GROUP, "Тема привязана").get("text"),
          "/bind → ответ с названием проекта и клиента")
    await send(app, "Малика", chat=GROUP, thread=UNBOUND, text="/unbind")

    # ── 3. a file in a bound topic: buttons, not an automatic version (ТЗ-3 №3) ──
    await send(app, "Баходир", chat=GROUP, thread=THREAD, video="RAW_1")
    q = last(GROUP, "Что это?")
    lb = labels(q)
    check(any("Сдать в «✂️ Монтаж: Рилс Plum»" in l for l in lb) and any("Сторис" in l for l in lb)
          and "📌 В референсы" in lb and "📁 Это исходник" in lb and "✖ Не надо" in lb,
          "Исполнитель: «📤 Сдать в ‹задача›» на каждую задачу + референсы / исходник / не надо")
    check(await versions(T["reels"]) == 0, "Файл сам по себе версией не стал")
    await send(app, "Баходир", chat=GROUP, thread=THREAD, video="RAW_2")
    await send(app, "Баходир", chat=GROUP, thread=THREAD, video="RAW_3")
    q = last(GROUP, "Что это?")
    check(q["message_id"] and "Файлов: 3" in q["text"] and sum(1 for c, k, tx, _ in LOG if c == GROUP and tx == "📎 Что это?") == 1,
          "3 файла за 2 минуты → одно сообщение «Файлов: 3», а не три вопроса")
    await press(app, "Баходир", q, "В референсы")
    check(any(k == "alert" and "AM, директор или админ" in tx for c, k, tx, _ in LOG[-2:]), "Исполнитель жмёт «В референсы» → алерт, только AM")
    await press(app, "Абдуллох", q, "исходник")
    check(any(k == "alert" and "тот, кто прислал" in tx for c, k, tx, _ in LOG[-2:]), "Чужой не может решать за отправителя")
    await press(app, "Баходир", q, "исходник")
    check(SENT[(GROUP, q["message_id"])]["text"] == "📁 Исходник · Баходир", "«📁 Это исходник» → сворачивается в строку «📁 Исходник · Баходир»")
    check(await versions(T["reels"]) == 0, "Исходники версий не создали (раньше 13 исходников = 13 версий)")

    # hand-in of a batch = ONE version
    await send(app, "Баходир", chat=GROUP, thread=THREAD, video="REELS_V1_a")
    await send(app, "Баходир", chat=GROUP, thread=THREAD, video="REELS_V1_b")
    q = last(GROUP, "Что это?")
    await press(app, "Баходир", q, "Рилс Plum")
    t = await db_task(T["reels"])
    check(t.status == "review" and await versions(T["reels"]) == 1, "«📤 Сдать в Рилс» с 2 файлами → ОДНА версия, на проверке")
    check(await count(ReferenceItem, ReferenceItem.task_id == T["reels"]) == 1, "Второй файл пачки сохранён в задаче (референс версии)")
    post = SENT[(GROUP, q["message_id"])]
    check(post["text"].startswith("📤 Версия 1 · «✂️ Монтаж: Рилс Plum» — на проверке") and "Принять" in json.dumps(post.get("reply_markup"), ensure_ascii=False),
          "Сообщение свернулось в «📤 Версия 1 · … — на проверке» с кнопками для AM")
    check(any(c == TG["Малика"] and "Рилс" in tx and "версия 1" in tx for c, k, tx, _ in LOG), "AM клиента получила работу в личку")
    check(not any(c in (TG["Отабек"], TG["Сардор"], TG["Шохмида"]) and "Рилс" in tx for c, k, tx, _ in LOG), "Другие AM — нет")
    check("Сторис Plum" in last(TG["Баходир"], "следующая").get("text"), "Баходиру — следующая задача")

    # big video → «исходник» first
    await send(app, "Абдуллох", chat=GROUP, thread=THREAD, video="BIG_RAW", size=300 * 1024 * 1024)
    q = last(GROUP, "Что это?")
    check(labels(q)[0] == "📁 Это исходник", "Видео > 200 МБ → первой кнопкой «📁 Это исходник»")
    await press(app, "Абдуллох", q, "Не надо")
    check((GROUP, q["message_id"]) in DELETED, "«✖ Не надо» → сообщение бота удалено")

    # AM: only references / no; refs collapse with the name
    await send(app, "Малика", chat=GROUP, thread=THREAD, photo="MOODBOARD")
    q = last(GROUP, "Что это?")
    check(labels(q) == ["📌 В референсы", "✖ Не надо"], "AM прислал файл → только «📌 В референсы / ✖ Не надо»")
    await press(app, "Малика", q, "В референсы")
    check(SENT[(GROUP, q["message_id"])]["text"] == "📌 В референсах · Малика"
          and await count(ReferenceItem, ReferenceItem.tg_message_id.isnot(None), ReferenceItem.project_id == 1) >= 1,
          "«📌 В референсы» → в референсах проекта, строка «📌 В референсах · Малика»")

    # nobody answers → removed after 10 min
    await send(app, "Асадбек", chat=GROUP, thread=THREAD, photo="SKETCH")
    q = last(GROUP, "Что это?")
    job = SimpleNamespace(data={"mid": q["message_id"]}, chat_id=GROUP)
    await bot._expire_file_prompt(SimpleNamespace(bot=app.bot, job=job, chat_data=app.chat_data[GROUP]))
    check((GROUP, q["message_id"]) in DELETED, "Не нажали 10 минут → вопрос бота удалён")

    # ── 4. anonymous admin (ТЗ-3 №4) ─────────────────────────────
    n0 = len(LOG)
    await send(app, "Малика", chat=GROUP, thread=THREAD, photo="ANON_FILE", anon=True)
    await send(app, "Малика", chat=GROUP, thread=THREAD, photo="ANON_FILE2", anon=True)
    warn = [tx for c, k, tx, _ in LOG[n0:] if c == GROUP and k == "💬"]
    check(len(warn) == 1 and "анонимное" in warn[0] and "Анонимность" in warn[0],
          "Анонимный админ → раз в сутки «Сообщение анонимное… отключите Анонимность», без кнопок")
    # buttons pressed by an anonymous admin carry the real person
    await press(app, "Малика", post, "На утверждении")
    check((await db_task(T["reels"])).status == "client", "Кнопку анонимного админа Telegram присылает от настоящего человека — засчитывается")

    # ── 5. reactions: ✅ is not «в референсы», ✍ is ──────────────
    await send(app, "Асадбек", chat=GROUP, thread=THREAD, photo="REF_PIC")
    pic = next(m for (c, i), m in reversed(list(SENT.items())) if c == GROUP and m.get("photo") and m["from"]["id"] == TG["Асадбек"])
    r0 = await count(ReferenceItem)
    await react(app, "Малика", pic, "✅")
    check(await count(ReferenceItem) == r0, "Реакция ✅ больше не сохраняет в референсы")
    await react(app, "Малика", pic, "✍")
    check(await count(ReferenceItem) == r0 + 1, "Реакция ✍ — сохраняет (запасной путь)")
    await send(app, "Асадбек", chat=GROUP, thread=UNBOUND, photo="REF_UNBOUND")
    pic2 = next(m for (c, i), m in reversed(list(SENT.items())) if c == GROUP and m.get("photo") and m["from"]["id"] == TG["Асадбек"])
    await react(app, "Малика", pic2, "✍")
    check(await count(ReferenceItem) == r0 + 1, "✍ в непривязанной теме не уходит в чужой проект")

    # ── 6. client loop, ETA, versions ────────────────────────────
    post = SENT[(GROUP, post["message_id"])]
    await press(app, "Малика", post, "Правки клиента")
    ask = last(GROUP, "правки клиента к версии 1")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="Логотип крупнее в конце", reply_to=ask)
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="Музыку тише на 30%", reply_to=ask)
    await press(app, "Малика", last(GROUP, "Правки (2)"), "Отправить")
    dm = last(TG["Баходир"], "Срочно: правки клиента")
    check("1. Логотип" in dm["text"] and "2. Музыку" in dm["text"], "Правки клиента — одним сообщением, «🔥 Срочно»")
    await press(app, "Баходир", dm, "Укажу время")
    eta = (datetime.now(TK) + timedelta(minutes=40)).strftime("%H:%M")
    await send(app, "Баходир", text=eta)
    check("возьмёт правки" in last(TG["Малика"], "возьмёт").get("text"), "AM видит время, которое назвал исполнитель")
    await send(app, "Баходир", text="📤 Сдать работу")
    await press(app, "Баходир", last(TG["Баходир"], "Какую задачу"), "Рилс Plum")
    await send(app, "Баходир", video="REELS_V2")
    post2 = last(GROUP, "Версия 2")
    check(bool(post2), "Сдача из лички → в тему проекта «Версия 2»")
    await press(app, "Малика", post2, "Принять")
    check((await db_task(T["reels"])).status == "done", "«✅ Принять» → готово")

    # ── 7. task confirmation, reminders, quiet hours, shoots ─────
    async with AsyncSessionLocal() as s_:
        await s_.execute(sa_update(Task).where(Task.id == T["stories"]).values(
            accept_asked_at=datetime.now(timezone.utc) - timedelta(hours=2, minutes=5)))
        await s_.commit()
    bot._tk_now = lambda: real().replace(hour=12)
    await bot.pg_overdue_job(ctx)
    check("ещё не подтвердил" in last(TG["Баходир"], "не подтвердил").get("text"), "Нет «Принял» 2 ч → повторное напоминание")
    async with AsyncSessionLocal() as s_:
        await s_.execute(sa_update(Task).where(Task.id == T["podcast"]).values(
            deadline=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s_.commit()
    bot._tk_now = lambda: real().replace(hour=23)
    n0 = len(LOG); await bot.pg_overdue_job(ctx)
    check(not any("Просрочена" in tx for c, k, tx, _ in LOG[n0:]), "В 23:00 «Просрочена» не шлётся")
    bot._tk_now = lambda: real().replace(hour=9, minute=5)
    await bot.pg_overdue_job(ctx)
    check(any(c == TG["Абдуллох"] and "Просрочена" in tx for c, k, tx, _ in LOG[n0:]), "В 9:05 — уходит")
    bot._tk_now = real

    # ── 8. /task from a message (ТЗ-3 №5) ────────────────────────
    from db.models import Task as _T, ShootSession, ShootParticipant, Announcement
    src = await send(app, "Малика", chat=GROUP, thread=THREAD, text="Нужен тизер на 15 сек для Plum https://example.com/brief",
                     entities=[{"type": "url", "offset": 31, "length": 25}])
    await send(app, "Баходир", chat=GROUP, thread=THREAD, text="/task @bahodir завтра 13-00", reply_to=src)
    check("Ставить задачи через /task может AM" in last(GROUP, "через /task").get("text"), "/task от исполнителя → отказ, только AM/директор/админ")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="/task @bahodir завтра 13-00", reply_to=src)
    card = last(GROUP, "Черновик задачи")
    exp = (datetime.now(TK) + timedelta(days=1)).strftime("%d.%m") + " 13:00"
    check("Баходир" in card["text"] and exp in card["text"] and "референсов: 1" in card["text"]
          and labels(card) == ["✅ Создать", "✏️ В приложении", "✖ Отмена"],
          f"/task @bahodir завтра 13-00 → черновик: Баходир, {exp}, ссылка в референсах, ✅ Создать / ✏️ В приложении / ✖ Отмена")
    n_before = await count(_T)
    await press(app, "Малика", card, "Создать")
    check(await count(_T) == n_before + 1 and "Задача #" in SENT[(GROUP, card["message_id"])]["text"], "«✅ Создать» → задача создана, карточка обновилась")
    dm = last(TG["Баходир"], "Нужен тизер")
    check("Принял" in json.dumps(dm.get("reply_markup"), ensure_ascii=False), "Исполнителю — обычное уведомление с «✅ Принял / ⏰ Не успею»")
    soon = (datetime.now(TK) + timedelta(minutes=20)).strftime("%H:%M")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text=f"/task Абдуллох сегодня {soon}", reply_to=src)
    check(soon < datetime.now(TK).strftime("%H:%M")      # 23:4x: «сегодня 00:0x» is tomorrow — nothing to check
          or any(c == GROUP and "не раньше чем через час" in tx for c, k, tx, _ in LOG[-3:]),
          "Срок меньше чем через час → отказ")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="/task Абдуллох dushanba 10:00", reply_to=src)
    c2 = last(GROUP, "Черновик задачи")
    check("Абдуллох" in c2["text"], "Имя без @ и день недели по-узбекски (dushanba) понимаются")
    await press(app, "Малика", c2, "Отмена")
    check((GROUP, c2["message_id"]) in DELETED, "«✖ Отмена» → черновик удалён")

    # ── 9. /shoot from a message (ТЗ-3 №6) ───────────────────────
    s_src = await send(app, "Малика", chat=GROUP, thread=THREAD, text="Съёмка подкаста в студии, свет свой")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="/shoot пятница 11:00 @abdulloh @jasur", reply_to=s_src)
    sd = last(GROUP, "Черновик съёмки")
    check("Абдуллох" in sd["text"] and "Жасур" in sd["text"] and "11:00" in sd["text"], "/shoot пятница 11:00 @… → черновик съёмки")
    await press(app, "Малика", sd, "Создать")
    sc = SENT[(GROUP, sd["message_id"])]
    check("Съёмка запланирована" in sc["text"] and labels(sc) == ["🕘 Перенести", "✖ Отменить"], "Создана; на сообщении «🕘 Перенести / ✖ Отменить»")
    inv = last(TG["Абдуллох"], "Подтверди, что увидел")
    check("Принял" in json.dumps(inv.get("reply_markup"), ensure_ascii=False), "Участникам — «✅ Принял / ❌ Не смогу»")
    await press(app, "Абдуллох", inv, "Принял")
    await press(app, "Малика", sc, "Перенести")
    ask = last(GROUP, "На когда переносим")
    await send(app, "Малика", chat=GROUP, thread=THREAD, text="суббота 15-00", reply_to=ask)
    async with AsyncSessionLocal() as s_:
        sh = (await s_.execute(__import__("sqlalchemy").select(ShootSession).order_by(ShootSession.id.desc()))).scalars().first()
        resp = (await s_.execute(__import__("sqlalchemy").select(ShootParticipant.response).where(ShootParticipant.shoot_id == sh.id))).scalars().all()
    check(sh.shoot_at.astimezone(TK).strftime("%H:%M") == "15:00" and all(r is None for r in resp)
          and "перенесена" in last(TG["Абдуллох"], "перенесена").get("text"),
          "«🕘 Перенести» → новое время, все подтверждают заново, участникам «Съёмка перенесена»")
    sc = SENT[(GROUP, sd["message_id"])]
    await press(app, "Малика", sc, "Отменить")
    async with AsyncSessionLocal() as s_:
        st = (await s_.execute(__import__("sqlalchemy").select(ShootSession.status).where(ShootSession.id == sh.id))).scalar_one()
    check(st == "cancelled" and "отменена" in last(TG["Жасур"], "отменена").get("text"), "«✖ Отменить» → отменена, участникам уведомление")

    # ── 10. /announce (ТЗ-3 №1) ──────────────────────────────────
    await send(app, "Абдуллох", text="/announce")
    check("админ или директор" in last(TG["Абдуллох"], "админ или директор").get("text"), "/announce не от админа/директора → отказ")
    await send(app, "Дилшод", text="/announce")
    await send(app, "Дилшод", text="WHYNOT APP 2.0 — важное", entities=[{"type": "bold", "offset": 0, "length": 14}])
    prev = last(TG["Дилшод"], "WHYNOT APP")
    check("<b>WHYNOT APP 2.0</b>" in prev["text"], "Предпросмотр сохраняет форматирование (жирный)")
    panel = last(TG["Дилшод"], "Куда и когда")
    lb = labels(panel)
    check(any("General" in l for l in lb) and any("Plum" in l for l in lb) and any("Закрепить" in l for l in lb)
          and any("Когда" in l for l in lb) and "✅ Отправить" in lb, "Кнопки: General + темы, «📌 Закрепить», «🕘 Когда», «✅ Отправить»")
    await press(app, "Дилшод", panel, "Закрепить: нет")
    await press(app, "Дилшод", SENT[(TG["Дилшод"], panel["message_id"])], "Отправить")
    posted = last(GROUP, "WHYNOT APP")
    check("message_thread_id" not in posted and (GROUP, posted["message_id"]) in PINS,
          "Отправлено в General (без thread_id) и закреплено")
    # scheduled: survives a restart because it is in the table
    await send(app, "Дилшод", text="/announce")
    await send(app, "Дилшод", text="Завтра планёрка в 10:00")
    panel = last(TG["Дилшод"], "Куда и когда")
    await press(app, "Дилшод", panel, "Plum")
    await press(app, "Дилшод", SENT[(TG["Дилшод"], panel["message_id"])], "Когда")
    await send(app, "Дилшод", text="завтра 09:00")
    panel = last(TG["Дилшод"], "Куда и когда")
    await press(app, "Дилшод", panel, "Отправить")
    check("Запланировано" in last(TG["Дилшод"], "Запланировано").get("text"), "Отложенное: «🕘 Запланировано на … → тема»")
    async with AsyncSessionLocal() as s_:
        await s_.execute(sa_update(Announcement).where(Announcement.status == "scheduled").values(
            send_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await s_.commit()
    await bot.announcements_job(ctx)          # = the job after a redeploy
    pl = last(GROUP, "планёрка")
    check(pl.get("message_thread_id") == THREAD, "Наступило время → бот отправил в тему Plum (из таблицы, переживёт передеплой)")

    # ── 11. reminders (ТЗ-3 №7) ──────────────────────────────────
    async with AsyncSessionLocal() as s_:
        await s_.execute(sa_update(Task).where(Task.id == T["podcast_edit"]).values(
            status="pending", deadline=datetime.now(timezone.utc) + timedelta(minutes=100), remind_notified_at=None))
        await s_.commit()
    bot._tk_now = lambda: real().replace(hour=12)
    await bot.pg_overdue_job(ctx)
    rm = last(TG["Абдуллох"], "ещё не в работе")
    check("▶ В работу" in json.dumps(rm.get("reply_markup"), ensure_ascii=False), "Не в работе, до дедлайна < 2 ч → «Начни: ▶ В работу»")
    await press(app, "Абдуллох", rm, "В работу")
    check((await db_task(T["podcast_edit"])).status == "in_progress", "«▶ В работу» → задача в работе")
    # version waiting > 4 working hours → AM, with a link, once a day
    async with AsyncSessionLocal() as s_:
        await s_.execute(sa_update(Task).where(Task.id == T["akfa"]).values(
            submitted_at=datetime.now(timezone.utc) - timedelta(days=2), review_chat_id=GROUP, review_msg_id=4242, review_nudged_at=None))
        await s_.commit()
    n0 = len(LOG); await bot.pg_overdue_job(ctx)
    am = [tx for c, k, tx, _ in LOG[n0:] if c == TG["Отабек"] and "Ждут твоей проверки" in tx]
    check(len(am) == 1 and "Баннер Akfa" in am[0] and "t.me/c/500/4242" in am[0], "Версия на проверке > 4 раб. ч → AM в личку со ссылкой")
    n0 = len(LOG); await bot.pg_overdue_job(ctx)
    check(not any(c == TG["Отабек"] and "Ждут твоей проверки" in tx for c, k, tx, _ in LOG[n0:]), "…не чаще раза в день")
    check(all("Так AM видит" in tx for c, k, tx, _ in LOG if "ещё не подтвердил задачу" in tx), "В «подтверди задачу» — «Так AM видит… жми ⏰»")
    bot._tk_now = real
    check(round(bot._work_hours(datetime(2026, 10, 24, 20, 0, tzinfo=TK), datetime(2026, 10, 25, 10, 0, tzinfo=TK)), 1) == 2.0,
          "Рабочие часы: 20:00 → 10:00 следующего дня = 2 ч (ночь не считается)")

    # ── transcript ───────────────────────────────────────────────
    who = {GROUP: "ГРУППА", **{t: f"личка · {n}" for t, n, _ in TEAM}}
    cur = None
    if "-q" not in sys.argv:
        for c, k, tx, rm in LOG:
            if c != cur:
                print(f"\n=== {who.get(c, c)} ==="); cur = c
            btn = ("  " + " ".join(f"[{b}]" for row in rm[0] for b in row)) if rm else ""
            print(f"{k} {tx.replace(chr(10), ' ⏎ ')[:170]}{btn}")
    print("\n==== ПРОВЕРКИ ====")
    for mark, what in CHECKS:
        print(mark, what)
    ok = sum(1 for m, _ in CHECKS if m == "✅")
    print(f"\n{ok}/{len(CHECKS)} ok")
    sys.exit(0 if ok == len(CHECKS) else 1)


asyncio.run(main())
