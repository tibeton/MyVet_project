"""Telegram-бот для игры «Шпион»: раздаёт роли, проводит голосование и считает очки по раундам.

Два режима:
  • Личка: админ управляет игрой из личного чата с ботом. Игроки — все, кто нажал /start в боте.
    Роли и голосование приходят игрокам в личку.
  • Группа: бота добавляют в чат, управление и сообщения ведущего идут в группу. Игроки жмут
    «✋ Участвую», роль смотрят по кнопке «👀 Моя роль» (всплывающее окно видно только нажавшему),
    голосуют кнопками прямо в группе. Подписываться на бота не нужно.
"""

import asyncio
import html
import json
import logging
import os
import random
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
)

from words import CATEGORIES

BASE = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    """Минимальный парсер .env, чтобы не тянуть лишнюю зависимость."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE / ".env")

TOKEN = os.environ.get("BOT_TOKEN", "")
DATA_FILE = Path(os.environ.get("DATA_FILE", BASE / "data.json"))
ENV_ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
# 1 — в группе управлять игрой может любой участник; 0 — только админы группы и админы бота.
GROUP_ANYONE_CAN_MANAGE = os.environ.get("GROUP_ANYONE_CAN_MANAGE", "0") == "1"

MIN_PLAYERS = 3
SPY_WIN = 2  # шпиона не вычислили или он угадал слово после поимки
SPY_EARLY_WIN = 3  # шпион сам вскрылся и угадал слово
CIV_WIN = 1  # каждому мирному, если шпион проиграл

log = logging.getLogger("spybot")
router = Router()

# ─────────────────────────── хранилище ───────────────────────────

DATA: dict = {"admins": [], "users": {}, "games": {}}


def load_data() -> None:
    global DATA
    if DATA_FILE.exists():
        DATA = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    DATA.setdefault("admins", [])
    DATA.setdefault("users", {})
    DATA.setdefault("games", {})
    for a in ENV_ADMINS:
        if a not in DATA["admins"]:
            DATA["admins"].append(a)
    save()


def save() -> None:
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(DATA, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(DATA_FILE)


def is_admin(uid: int) -> bool:
    return uid in DATA["admins"]


def get_game(chat_id: int, mode: str | None = None) -> dict | None:
    g = DATA["games"].get(str(chat_id))
    if g is None and mode:
        g = {
            "chat_id": chat_id,
            "mode": mode,
            "players": {},  # только для группы: кто нажал «Участвую»
            "selected": [],
            "names": {},
            "scores": {},
            "round_no": 0,
            "used": [],
            "cat": "random",
            "spies": 1,
            "round": None,
        }
        DATA["games"][str(chat_id)] = g
        save()
    return g


def display_name(user: User) -> str:
    return user.full_name or (f"@{user.username}" if user.username else str(user.id))


def remember(g: dict, uid: int, name: str) -> None:
    g["names"][str(uid)] = name


def name_of(g: dict, uid: int) -> str:
    return g["names"].get(str(uid)) or DATA["users"].get(str(uid), {}).get("name") or str(uid)


def esc(s: str) -> str:
    return html.escape(s, quote=False)


def mention(g: dict, uid: int) -> str:
    return f'<a href="tg://user?id={uid}">{esc(name_of(g, uid))}</a>'


def pool(g: dict) -> dict[str, str]:
    """Кандидаты в игроки: в личке — все, кто стартанул бота; в группе — нажавшие «Участвую»."""
    if g["mode"] == "private":
        return {uid: u["name"] for uid, u in DATA["users"].items()}
    return g["players"]


def selected(g: dict) -> list[int]:
    p = pool(g)
    return [u for u in g["selected"] if str(u) in p]


# ─────────────────────────── клавиатуры ───────────────────────────


def btn(text: str, action: str, chat_id: int, arg: str | int = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{action}|{chat_id}|{arg}")


def kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def cat_label(key: str) -> str:
    if key == "random":
        return "🎲 Случайная"
    c = CATEGORIES[key]
    return f"{c['emoji']} {c['title']}"


def panel_text(g: dict) -> str:
    p = pool(g)
    sel = selected(g)
    lines = []
    if g["mode"] == "private":
        lines.append("🕵️ <b>Шпион — панель ведущего</b>\n")
        lines.append(f"👤 Зарегистрировано в боте: <b>{len(p)}</b>")
    else:
        lines.append("🕵️ <b>Игра «Шпион»</b>\n")
        lines.append("Хочешь играть — жми «✋ Участвую».")
        lines.append(f"👤 Записались: <b>{len(p)}</b>")
    lines.append(f"✅ В следующем раунде: <b>{len(sel)}</b>")
    if sel:
        lines.append("   " + ", ".join(esc(name_of(g, u)) for u in sel))
    lines.append(f"\nКатегория: {cat_label(g['cat'])} · Шпионов: {g['spies']}")
    lines.append(f"Сыграно раундов: {g['round_no']}")
    r = g.get("round")
    if r and r["phase"] != "done":
        lines.append("\n⏳ <i>Сейчас идёт раунд.</i>")
    if g["mode"] == "private" and len(p) < MIN_PLAYERS:
        lines.append("\n<i>Пусть друзья откроют бота и нажмут /start — они появятся в списке.</i>")
    return "\n".join(lines)


def panel_kb(g: dict) -> InlineKeyboardMarkup:
    c = g["chat_id"]
    return kb(
        [btn("✋ Участвую", "join", c), btn("🚪 Выйти", "leave", c)] if g["mode"] == "group" else [],
        [btn("👥 Выбрать игроков", "sel", c)],
        [btn(f"Категория: {cat_label(g['cat'])}", "cat", c), btn(f"🕵️ Шпионов: {g['spies']}", "spies", c)],
        [btn("▶️ Начать раунд", "start", c)],
        [btn("🏆 Счёт", "score", c), btn("📖 Правила", "rules", c), btn("♻️ Новая игра", "reset", c)],
    )


def select_kb(g: dict) -> InlineKeyboardMarkup:
    c = g["chat_id"]
    sel = set(selected(g))
    buttons = [
        btn(("✅ " if int(uid) in sel else "▫️ ") + name, "tog", c, uid)
        for uid, name in sorted(pool(g).items(), key=lambda x: x[1].lower())
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([btn("Все", "all", c), btn("Никого", "none", c)])
    rows.append([btn("⬅️ Готово", "panel", c)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def round_kb(g: dict) -> InlineKeyboardMarkup:
    c = g["chat_id"]
    return kb(
        [btn("👀 Моя роль", "role", c), btn("📋 Варианты", "opts", c)] if g["mode"] == "group" else [],
        [btn("🗳 Начать голосование", "vote", c)],
        [btn("🕵️ Шпион вскрылся", "reveal", c), btn("⛔ Отменить раунд", "cancel", c)],
    )


def vote_kb(g: dict) -> InlineKeyboardMarkup:
    c = g["chat_id"]
    r = g["round"]
    buttons = [btn(name_of(g, u), "v", c, u) for u in alive(r)]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    if g["mode"] == "group":
        rows.append([btn("🏁 Подвести итоги", "vend", c)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def after_kb(g: dict) -> InlineKeyboardMarkup:
    c = g["chat_id"]
    return kb([btn("▶️ Следующий раунд", "start", c)], [btn("⚙️ Панель", "menu", c), btn("🏆 Счёт", "score", c)])


RULES = (
    "📖 <b>Правила «Шпиона»</b>\n\n"
    "1. Всем игрокам приходит одно и то же слово — локация, предмет или персонаж. "
    "Категорию знают все.\n"
    "2. Один игрок (или двое) — <b>шпион</b>: он знает только категорию, но не слово.\n"
    "3. По кругу задаёте друг другу вопросы про слово. Отвечать надо так, чтобы свои поняли, "
    "что ты в теме, а шпион — не догадался, о чём речь.\n"
    "4. Когда кажется, что шпион вычислен, ведущий запускает голосование. Голос тайный.\n"
    "5. Если большинство указало на шпиона — у него последний шанс назвать слово.\n"
    "6. Если выгнали мирного — он выбывает (молчит и не голосует), игра продолжается.\n"
    "7. Шпион может вскрыться в любой момент и назвать слово.\n\n"
    "🏆 <b>Очки</b>\n"
    f"• Мирных осталось не больше, чем шпионов — шпиону +{SPY_WIN}\n"
    f"• Шпиона поймали, но он угадал слово — шпиону +{SPY_WIN}\n"
    f"• Шпион сам вскрылся и угадал — шпиону +{SPY_EARLY_WIN}\n"
    f"• Шпион проиграл — каждому мирному +{CIV_WIN}"
)


def scoreboard(g: dict) -> str:
    if not g["scores"]:
        return "Пока никто не набрал очков."
    rows = sorted(g["scores"].items(), key=lambda x: -x[1])
    medals = ["🥇", "🥈", "🥉"]
    out = []
    for i, (uid, pts) in enumerate(rows):
        m = medals[i] if i < 3 else f"{i + 1}."
        out.append(f"{m} {esc(name_of(g, int(uid)))} — <b>{pts}</b>")
    return "\n".join(out)


POPUP_LIMIT = 195  # Telegram режет всплывающее окно на 200 символах (считает в UTF-16)


def options(g: dict) -> list[str]:
    """Список вариантов на раунд (загаданное слово + похожие из той же категории), чтобы шпиону было
    от чего отталкиваться. Один и тот же для всех, чтобы по нажатию кнопки нельзя было вычислить шпиона."""
    r = g["round"]
    if not r.get("options"):
        others = [w for w in CATEGORIES[r["cat"]]["words"] if w != r["word"]]
        picked = random.sample(others, min(11, len(others)))
        while picked and len(options_text(r["cat"], [r["word"], *picked]).encode("utf-16-le")) // 2 > POPUP_LIMIT:
            picked.pop()
        opts = [r["word"], *picked]
        random.shuffle(opts)
        r["options"] = opts
        save()
    return r["options"]


def options_text(cat: str, opts: list[str]) -> str:
    c = CATEGORIES[cat]
    return f"📋 {c['title']} — одно из:\n" + ", ".join(opts)


def role_text(g: dict, uid: int, plain: bool = False) -> str:
    r = g["round"]
    c = CATEGORIES[r["cat"]]
    b = (lambda s: s) if plain else (lambda s: f"<b>{esc(s)}</b>")
    if uid in r["spies"]:
        return (
            f"🕵️ Раунд {g['round_no']}: ты — {b('ШПИОН')}!\n"
            f"{c['emoji']} Категория: {c['title']}\n"
            "Слово ты не знаешь. Слушай, задавай вопросы и не спались."
            + ("\nЖми «📋 Варианты» — там список, одно из которых загадано." if plain else "")
            + ("" if plain else f"\n\n{esc(options_text(r['cat'], options(g)))}")
        )
    return (
        f"✅ Раунд {g['round_no']}: ты мирный.\n"
        f"{c['emoji']} Категория: {c['title']}\n"
        f"🔑 Слово: {b(r['word'])}\n"
        "Вычисли шпиона и не пали слово."
    )


# ─────────────────────────── отправка ───────────────────────────


async def send(bot: Bot, chat_id: int, text: str, markup=None) -> Message | None:
    try:
        return await bot.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)
    except (TelegramForbiddenError, TelegramBadRequest) as e:
        log.warning("send to %s failed: %s", chat_id, e)
        return None


async def edit(bot: Bot, chat_id: int, message_id: int, text: str, markup=None) -> None:
    try:
        await bot.edit_message_text(
            text, chat_id=chat_id, message_id=message_id, reply_markup=markup, disable_web_page_preview=True
        )
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            log.warning("edit %s/%s failed: %s", chat_id, message_id, e)
    except TelegramForbiddenError:
        pass


async def drop_kb(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def send_panel(bot: Bot, g: dict) -> None:
    await send(bot, g["chat_id"], panel_text(g), panel_kb(g))


# ─────────────────────────── ход игры ───────────────────────────


def round_active(g: dict) -> bool:
    r = g.get("round")
    return bool(r) and r["phase"] != "done"


async def start_round(bot: Bot, g: dict) -> str | None:
    """Возвращает текст ошибки или None при успехе."""
    if round_active(g):
        return "Раунд уже идёт — доиграй или отмени его."
    players = selected(g)
    need = max(MIN_PLAYERS, g["spies"] * 2 + 1)
    if len(players) < need:
        return f"Нужно минимум {need} игрока(ов), выбрано {len(players)}."

    cat = g["cat"] if g["cat"] != "random" else random.choice(list(CATEGORIES))
    words = CATEGORIES[cat]["words"]
    fresh = [w for w in words if w not in g["used"]]
    if not fresh:  # слова в категории кончились — начинаем круг заново
        g["used"] = [w for w in g["used"] if w not in words]
        fresh = list(words)
    word = random.choice(fresh)
    g["used"].append(word)

    g["round_no"] += 1
    g["round"] = {
        "cat": cat,
        "word": word,
        "players": players,
        "alive": list(players),
        "out": [],
        "spies": random.sample(players, g["spies"]),
        "first": random.choice(players),
        "phase": "play",
        "votes": {},
        "vote_msgs": {},
        "ctrl_msg": None,
    }
    for u in players:
        g["scores"].setdefault(str(u), 0)
        remember(g, u, name_of(g, u))
    save()

    r = g["round"]
    c = CATEGORIES[cat]
    header = (
        f"🎬 <b>Раунд {g['round_no']}</b>\n"
        f"{c['emoji']} Категория: <b>{c['title']}</b>\n"
        f"👥 Игроки ({len(players)}): {', '.join(esc(name_of(g, u)) for u in players)}\n"
        f"🕵️ Шпионов: {len(r['spies'])}\n"
        f"🎤 Первым спрашивает: {mention(g, r['first'])}"
    )

    if g["mode"] == "group":
        # Дублируем роль в личку тем, кто когда-то запускал бота, — удобно, но не обязательно.
        for u in players:
            if str(u) in DATA["users"]:
                await send(bot, u, f"Группа «{esc(g.get('title', 'игра'))}»\n" + role_text(g, u))
        msg = await send(
            bot, g["chat_id"], header + "\n\nЖмите «👀 Моя роль» — карточку увидите только вы.", round_kb(g)
        )
    else:
        failed = []
        for u in players:
            if not await send(bot, u, role_text(g, u) + f"\n\n🎤 Первым спрашивает: {mention(g, r['first'])}"):
                failed.append(u)
        note = "\n\n📨 Роли разосланы."
        if failed:
            note += "\n⚠️ Не дошло (бот заблокирован?): " + ", ".join(esc(name_of(g, u)) for u in failed)
        msg = await send(bot, g["chat_id"], header + note, round_kb(g))
    if msg:
        r["ctrl_msg"] = msg.message_id
        save()
    return None


def alive(r: dict) -> list[int]:
    """Игроки, которые ещё не выбыли в этом раунде."""
    return r.get("alive", r["players"])


def vote_status(g: dict) -> str:
    r = g["round"]
    voted = [u for u in alive(r) if str(u) in r["votes"]]
    waiting = [u for u in alive(r) if str(u) not in r["votes"]]
    s = f"🗳 <b>Кто шпион?</b> Раунд {g['round_no']}\nГолос тайный, передумать можно до конца голосования.\n\n"
    s += f"Проголосовали: <b>{len(voted)}/{len(alive(r))}</b>"
    if waiting:
        s += "\nЖдём: " + ", ".join(esc(name_of(g, u)) for u in waiting)
    return s


async def open_vote(bot: Bot, g: dict) -> None:
    r = g["round"]
    r["phase"] = "vote"
    r["votes"] = {}
    r["vote_msgs"] = {}
    if r.get("ctrl_msg"):
        await drop_kb(bot, g["chat_id"], r["ctrl_msg"])
    if g["mode"] == "group":
        m = await send(bot, g["chat_id"], vote_status(g), vote_kb(g))
        if m:
            r["vote_msgs"][str(g["chat_id"])] = m.message_id
    else:
        for u in alive(r):
            m = await send(bot, u, "🗳 <b>Голосование!</b> На кого думаешь, что он шпион?", vote_kb(g))
            if m:
                r["vote_msgs"][str(u)] = m.message_id
        m = await send(
            bot, g["chat_id"], vote_status(g), kb([btn("🏁 Подвести итоги", "vend", g["chat_id"])])
        )
        if m:
            r["ctrl_msg"] = m.message_id
    save()


async def refresh_vote(bot: Bot, g: dict) -> None:
    r = g["round"]
    if g["mode"] == "group":
        mid = r["vote_msgs"].get(str(g["chat_id"]))
        if mid:
            await edit(bot, g["chat_id"], mid, vote_status(g), vote_kb(g))
    elif r.get("ctrl_msg"):
        await edit(bot, g["chat_id"], r["ctrl_msg"], vote_status(g), kb([btn("🏁 Подвести итоги", "vend", g["chat_id"])]))


def vote_breakdown(g: dict) -> str:
    r = g["round"]
    if not r["votes"]:
        return ""
    lines = ["\n📊 <b>Кто за кого:</b>"]
    for voter, target in r["votes"].items():
        lines.append(f"{esc(name_of(g, int(voter)))} → {esc(name_of(g, target))}")
    return "\n".join(lines)


async def finish_vote(bot: Bot, g: dict) -> None:
    r = g["round"]
    if r["phase"] != "vote":
        return
    r["phase"] = "counting"  # защита от двойного подсчёта
    for chat, mid in r["vote_msgs"].items():
        await drop_kb(bot, int(chat), mid)
    if g["mode"] == "private" and r.get("ctrl_msg"):
        await drop_kb(bot, g["chat_id"], r["ctrl_msg"])

    tally: dict[int, int] = {}
    for target in r["votes"].values():
        tally[target] = tally.get(target, 0) + 1
    c = g["chat_id"]

    if not tally or list(tally.values()).count(max(tally.values())) > 1:
        r["phase"] = "tie"
        save()
        counts = "\n".join(
            f"{esc(name_of(g, u))}: {n}" for u, n in sorted(tally.items(), key=lambda x: -x[1])
        ) or "никто не проголосовал"
        await send(
            bot,
            c,
            f"🤝 <b>Голоса разделились</b>\n{counts}\n\nПереголосуем сейчас или обсуждаем дальше?",
            kb([btn("🔁 Переголосовать", "revote", c), btn("💬 Обсуждать дальше", "resume", c)]),
        )
        return

    suspect = max(tally, key=tally.get)
    r["suspect"] = suspect
    if suspect in r["spies"]:
        r["phase"] = "guess"
        save()
        text = (
            f"🎯 Большинство ({tally[suspect]}) за {mention(g, suspect)} — и это <b>ШПИОН</b>!\n\n"
            "Последний шанс: шпион, назови слово вслух. Угадал?"
        )
        await send(bot, c, text, kb([btn("✅ Угадал", "guess", c, 1), btn("❌ Не угадал", "guess", c, 0)]))
        if g["mode"] == "private":
            for u in r["players"]:
                if u != c:
                    await send(bot, u, text.split("\n\n")[0] + "\nШпион называет слово…")
    else:
        await eliminate(bot, g, suspect, tally[suspect])


async def eliminate(bot: Bot, g: dict, uid: int, votes: int) -> None:
    """Выгнали мирного: он выбывает, раунд продолжается, пока мирных больше, чем шпионов."""
    r = g["round"]
    r["alive"] = [u for u in alive(r) if u != uid]
    r["out"] = [*r.get("out", []), uid]
    civ_left = [u for u in r["alive"] if u not in r["spies"]]
    head = f"😬 Большинство ({votes}) за {mention(g, uid)} — а это <b>мирный житель</b>! Он(а) выбывает."
    if len(civ_left) <= len(r["spies"]):
        await finish_round(
            bot, g, "spy", SPY_WIN,
            head + f"\nМирных осталось слишком мало ({len(civ_left)}) — <b>шпион победил.</b>",
        )
        return
    r["phase"] = "play"
    r["votes"] = {}
    save()
    c = g["chat_id"]
    text = (
        f"{head}\n\n▶️ <b>Игра продолжается.</b> Осталось игроков: {len(r['alive'])}\n"
        + ", ".join(esc(name_of(g, u)) for u in r["alive"])
        + "\n\nВыбывший — молчи и не пали слово 🤐"
    )
    m = await send(bot, c, text, round_kb(g))
    if m:
        r["ctrl_msg"] = m.message_id
        save()
    await notify_players(bot, g, text)


async def finish_round(bot: Bot, g: dict, winner: str, pts: int, reason: str) -> None:
    r = g["round"]
    if r["phase"] == "done":
        return
    r["phase"] = "done"
    winners = r["spies"] if winner == "spy" else [u for u in r["players"] if u not in r["spies"]]
    for u in winners:
        g["scores"][str(u)] = g["scores"].get(str(u), 0) + pts
    save()

    c = CATEGORIES[r["cat"]]
    spies = ", ".join(mention(g, u) for u in r["spies"])
    text = (
        f"🏁 <b>Итоги раунда {g['round_no']}</b>\n\n{reason}\n\n"
        f"{c['emoji']} {c['title']}: <b>{esc(r['word'])}</b>\n"
        f"🕵️ Шпион: {spies}\n"
        + (f"🚪 Выбыли: {', '.join(esc(name_of(g, u)) for u in r.get('out', []))}\n" if r.get("out") else "")
        + f"➕ {'Шпиону' if winner == 'spy' else 'Каждому мирному'} +{pts}\n"
        f"{vote_breakdown(g)}\n\n"
        f"🏆 <b>Счёт</b>\n{scoreboard(g)}"
    )
    if r.get("ctrl_msg"):
        await drop_kb(bot, g["chat_id"], r["ctrl_msg"])
    await send(bot, g["chat_id"], text, after_kb(g))
    if g["mode"] == "private":
        for u in r["players"]:
            if u != g["chat_id"]:
                await send(bot, u, text)


async def notify_players(bot: Bot, g: dict, text: str) -> None:
    if g["mode"] == "private" and g.get("round"):
        for u in g["round"]["players"]:
            if u != g["chat_id"]:
                await send(bot, u, text)


# ─────────────────────────── права ───────────────────────────


async def can_manage(bot: Bot, g: dict, uid: int) -> bool:
    if is_admin(uid):
        return True
    if g["mode"] == "group":
        if GROUP_ANYONE_CAN_MANAGE:
            return True
        try:
            m = await bot.get_chat_member(g["chat_id"], uid)
            return m.status in ("creator", "administrator")
        except TelegramBadRequest:
            return False
    return False


# ─────────────────────────── команды ───────────────────────────


def group_game(message: Message) -> dict:
    g = get_game(message.chat.id, "group")
    g["title"] = message.chat.title or "игра"
    return g


@router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def cmd_start_private(message: Message, bot: Bot) -> None:
    u = message.from_user
    uid = str(u.id)
    is_new = uid not in DATA["users"]
    DATA["users"][uid] = {"name": display_name(u), "username": u.username}
    if not DATA["admins"]:
        DATA["admins"].append(u.id)
        log.info("first user %s became admin", u.id)
    save()

    if is_admin(u.id):
        g = get_game(u.id, "private")
        remember(g, u.id, display_name(u))
        save()
        me = await bot.get_me()
        await message.answer(
            "👑 Ты админ бота.\n\n"
            f"Позови друзей: пусть откроют @{me.username} и нажмут /start — увидишь их в панели.\n"
            "Или добавь бота в группу — там игроки просто жмут «✋ Участвую».\n\n"
            "/panel — панель, /score — счёт, /rules — правила"
        )
        await send_panel(bot, g)
        return

    await message.answer(
        "✅ Ты в списке игроков!\nКогда ведущий начнёт раунд, сюда придёт твоя роль, а потом — голосование.\n\n"
        "/rules — правила игры"
    )
    if is_new:
        total = len(DATA["users"])
        for a in DATA["admins"]:
            if a != u.id:
                await send(bot, a, f"➕ Новый игрок: <b>{esc(display_name(u))}</b>\nВсего в боте: <b>{total}</b>")


@router.message(Command("panel", "game", "start"))
async def cmd_panel(message: Message, bot: Bot) -> None:
    if message.chat.type == ChatType.PRIVATE:
        if not is_admin(message.from_user.id):
            await message.answer("Панель доступна только админу. Жди, пока ведущий начнёт раунд 🙂")
            return
        g = get_game(message.chat.id, "private")
    else:
        g = group_game(message)
        save()
    await send_panel(bot, g)


@router.message(Command("score"))
async def cmd_score(message: Message) -> None:
    g = get_game(message.chat.id)
    if not g:
        await message.answer("Игры ещё не было.")
        return
    await message.answer(f"🏆 <b>Счёт</b> (раундов: {g['round_no']})\n{scoreboard(g)}")


@router.message(Command("rules", "help"))
async def cmd_rules(message: Message) -> None:
    await message.answer(RULES)


@router.message(Command("players"))
async def cmd_players(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    names = [esc(u["name"]) for u in DATA["users"].values()]
    await message.answer(f"👤 В боте: <b>{len(names)}</b>\n" + "\n".join(names))


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION))
async def on_added_to_group(event: ChatMemberUpdated, bot: Bot) -> None:
    if event.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    g = get_game(event.chat.id, "group")
    g["title"] = event.chat.title or "игра"
    save()
    await send(
        bot,
        event.chat.id,
        "Привет! Я веду игру «Шпион» 🕵️\nРаздаю роли, провожу тайное голосование и считаю очки.\n"
        "Жмите «✋ Участвую», а админ группы запустит раунд.",
    )
    await send_panel(bot, g)


# ─────────────────────────── кнопки ───────────────────────────

MANAGER_ACTIONS = {"sel", "tog", "all", "none", "cat", "spies", "start", "reset", "reset_ok",
                   "vote", "vend", "revote", "resume", "guess", "reveal", "early", "cancel"}


@router.callback_query(F.data.contains("|"))
async def on_button(cb: CallbackQuery, bot: Bot) -> None:
    action, chat_s, arg = cb.data.split("|", 2)
    g = get_game(int(chat_s))
    if not g:
        await cb.answer("Игра не найдена. Набери /panel", show_alert=True)
        return
    uid = cb.from_user.id
    msg = cb.message
    c = g["chat_id"]
    r = g.get("round")

    if action in MANAGER_ACTIONS and not await can_manage(bot, g, uid):
        await cb.answer("Это может только ведущий (админ).", show_alert=True)
        return

    # ── лобби ──
    if action == "join":
        g["players"][str(uid)] = display_name(cb.from_user)
        remember(g, uid, display_name(cb.from_user))
        if uid not in g["selected"]:
            g["selected"].append(uid)
        save()
        await cb.answer("Ты в игре! ✋")
        await edit(bot, c, msg.message_id, panel_text(g), panel_kb(g))
    elif action == "leave":
        g["players"].pop(str(uid), None)
        if uid in g["selected"]:
            g["selected"].remove(uid)
        save()
        await cb.answer("Ты вышел из игры.")
        await edit(bot, c, msg.message_id, panel_text(g), panel_kb(g))
    elif action == "panel":
        await cb.answer()
        await edit(bot, msg.chat.id, msg.message_id, panel_text(g), panel_kb(g))
    elif action == "menu":
        await cb.answer()
        await send_panel(bot, g)
    elif action == "sel":
        if not pool(g):
            await cb.answer("Пока некого выбирать.", show_alert=True)
            return
        await cb.answer()
        await edit(bot, msg.chat.id, msg.message_id, "👥 <b>Кто играет в следующем раунде?</b>", select_kb(g))
    elif action in ("tog", "all", "none"):
        if action == "tog":
            t = int(arg)
            g["selected"].remove(t) if t in g["selected"] else g["selected"].append(t)
        elif action == "all":
            g["selected"] = [int(x) for x in pool(g)]
        else:
            g["selected"] = []
        save()
        await cb.answer(f"Выбрано: {len(selected(g))}")
        await edit(bot, msg.chat.id, msg.message_id, "👥 <b>Кто играет в следующем раунде?</b>", select_kb(g))
    elif action == "cat":
        order = ["random", *CATEGORIES]
        g["cat"] = order[(order.index(g["cat"]) + 1) % len(order)]
        save()
        await cb.answer(cat_label(g["cat"]))
        await edit(bot, msg.chat.id, msg.message_id, panel_text(g), panel_kb(g))
    elif action == "spies":
        g["spies"] = 2 if g["spies"] == 1 else 1
        save()
        await cb.answer(f"Шпионов: {g['spies']}")
        await edit(bot, msg.chat.id, msg.message_id, panel_text(g), panel_kb(g))
    elif action == "score":
        await cb.answer()
        await send(bot, msg.chat.id, f"🏆 <b>Счёт</b> (раундов: {g['round_no']})\n{scoreboard(g)}")
    elif action == "rules":
        await cb.answer()
        await send(bot, msg.chat.id, RULES)
    elif action == "reset":
        await cb.answer()
        await send(bot, msg.chat.id, "♻️ Обнулить счёт и начать новую игру?",
                   kb([btn("Да, обнулить", "reset_ok", c), btn("Отмена", "panel", c)]))
    elif action == "reset_ok":
        g.update(scores={}, round_no=0, used=[], round=None)
        save()
        await cb.answer("Счёт обнулён")
        await edit(bot, msg.chat.id, msg.message_id, panel_text(g), panel_kb(g))

    # ── раунд ──
    elif action == "start":
        err = await start_round(bot, g)
        await cb.answer(err or "Раунд начался!", show_alert=bool(err))
        if err and round_active(g):
            await send(bot, msg.chat.id, "Текущий раунд ещё не закончен.", kb([btn("⛔ Отменить текущий раунд", "cancel", c)]))
    elif action == "opts":
        if not round_active(g) or uid not in r["players"]:
            await cb.answer("Ты не участвуешь в этом раунде.", show_alert=True)
            return
        await cb.answer(options_text(r["cat"], options(g)), show_alert=True)
    elif action == "role":
        if not round_active(g) or uid not in r["players"]:
            await cb.answer("Ты не участвуешь в этом раунде.", show_alert=True)
            return
        await cb.answer(role_text(g, uid, plain=True), show_alert=True)
    elif action == "vote":
        if not r or r["phase"] != "play":
            await cb.answer("Сейчас нельзя начать голосование.", show_alert=True)
            return
        await cb.answer("Голосование началось")
        await open_vote(bot, g)
    elif action == "v":
        if not r or r["phase"] != "vote":
            await cb.answer("Голосование уже закрыто.", show_alert=True)
            return
        if uid not in alive(r):
            await cb.answer("Голосуют только оставшиеся в игре.", show_alert=True)
            return
        target = int(arg)
        if target == uid:
            await cb.answer("За себя нельзя 🙃", show_alert=True)
            return
        r["votes"][str(uid)] = target
        save()
        await cb.answer(f"Голос за {name_of(g, target)} принят")
        if g["mode"] == "private":
            await edit(bot, uid, msg.message_id,
                       f"🗳 Ты голосуешь за <b>{esc(name_of(g, target))}</b>.\nМожно передумать, пока голосование открыто.",
                       vote_kb(g))
        if len(r["votes"]) == len(alive(r)):
            await finish_vote(bot, g)
        else:
            await refresh_vote(bot, g)
    elif action == "vend":
        if not r or r["phase"] != "vote":
            await cb.answer("Голосование уже закрыто.")
            return
        await cb.answer()
        await finish_vote(bot, g)
    elif action == "revote":
        if not r or r["phase"] != "tie":
            await cb.answer()
            return
        await cb.answer()
        await drop_kb(bot, msg.chat.id, msg.message_id)
        await open_vote(bot, g)
    elif action == "resume":
        if not r or r["phase"] != "tie":
            await cb.answer()
            return
        await cb.answer()
        await drop_kb(bot, msg.chat.id, msg.message_id)
        r["phase"] = "play"
        r["votes"] = {}
        save()
        m = await send(bot, c, "💬 Обсуждаем дальше. Когда будете готовы — снова голосование.", round_kb(g))
        if m:
            r["ctrl_msg"] = m.message_id
            save()
    elif action == "reveal":
        if not r or r["phase"] not in ("play", "vote"):
            await cb.answer()
            return
        if r["phase"] == "vote":
            for chat, mid in r["vote_msgs"].items():
                await drop_kb(bot, int(chat), mid)
        r["phase"] = "early"
        save()
        await cb.answer()
        await send(bot, c, "🕵️ <b>Шпион вскрылся</b> и называет слово. Угадал?",
                   kb([btn("✅ Угадал", "early", c, 1), btn("❌ Не угадал", "early", c, 0)]))
        await notify_players(bot, g, "🕵️ Шпион вскрылся и называет слово…")
    elif action in ("guess", "early"):
        expected = "guess" if action == "guess" else "early"
        if not r or r["phase"] != expected:
            await cb.answer()
            return
        await cb.answer()
        await drop_kb(bot, msg.chat.id, msg.message_id)
        if arg == "1":
            pts = SPY_WIN if action == "guess" else SPY_EARLY_WIN
            why = "🎯 Шпиона вычислили, но он угадал слово — <b>победа шпиона!</b>" if action == "guess" \
                else "😎 Шпион вскрылся и угадал слово — <b>победа шпиона!</b>"
            await finish_round(bot, g, "spy", pts, why)
        else:
            why = "🎉 Шпион пойман и не угадал слово — <b>победа мирных!</b>" if action == "guess" \
                else "🤦 Шпион вскрылся, но не угадал слово — <b>победа мирных!</b>"
            await finish_round(bot, g, "civ", CIV_WIN, why)
    elif action == "cancel":
        if not round_active(g):
            await cb.answer()
            return
        for chat, mid in r["vote_msgs"].items():
            await drop_kb(bot, int(chat), mid)
        r["phase"] = "done"
        g["round_no"] -= 1
        save()
        await cb.answer("Раунд отменён")
        await drop_kb(bot, msg.chat.id, msg.message_id)
        text = f"⛔ Раунд отменён. Слово было: <b>{esc(r['word'])}</b>"
        await send(bot, c, text, kb([btn("⚙️ Панель", "menu", c)]))
        await notify_players(bot, g, text)
    else:
        await cb.answer()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not TOKEN:
        raise SystemExit("Не задан BOT_TOKEN (см. .env.example)")
    load_data()
    proxy = os.environ.get("PROXY_URL")  # например socks5://user:pass@host:1080, если Telegram заблокирован
    session = AiohttpSession(proxy=proxy) if proxy else None
    bot = Bot(TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.set_my_commands(
        [
            BotCommand(command="panel", description="Панель игры"),
            BotCommand(command="score", description="Счёт"),
            BotCommand(command="rules", description="Правила"),
        ]
    )
    log.info("bot started, admins=%s", DATA["admins"])
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
