from aiogram import Router
from aiogram.types import Message

import re
import html

from common.db.roleplay import (
    add_rp_command,
    add_to_rp_filter,
    delete_rp_command,
    get_all_rp_commands,
    is_in_rp_filter,
    remove_from_rp_filter,
)

router = Router()

# ===================== CACHE =====================

# {chat_id: {trigger: (order, action)}} это так же страшно понимать, как и читать
RP_COMMANDS: dict[int, dict[str, tuple[str, str]]] = {}
FORBIDDEN = ["мут", "бан", "варн", "кик"]

MAX_COMMANDS_PER_CHAT = 100
MIN_TRIGGER_LEN = 2
MAX_ACTION_LEN = 50
MAX_MESSAGE_LEN = 4096

CREATE_REGEX = r'^сайори создать\s+"(.+?)"\s+"(12|21)"\s+"(.+?)"$'


# ===================== LOAD =====================

async def load_rp_commands(pool):
    rows = await get_all_rp_commands(pool)

    RP_COMMANDS.clear()

    for r in rows:
        chat_id = r["chat_id"]
        trigger = r["trigger"]
        order = r["user_order"]
        action = r["action"]

        RP_COMMANDS.setdefault(chat_id, {})
        RP_COMMANDS[chat_id][trigger] = (order, action)


# ===================== HELPERS =====================

def mention(user_id: int, username: str):
    return f'<a href="tg://user?id={user_id}">@{html.escape(username)}</a>'


async def is_admin(message: Message) -> bool:
    member = await message.bot.get_chat_member(
        message.chat.id,
        message.from_user.id
    )
    return member.status in ("administrator", "creator")


def find_trigger(chat_id: int, words: list[str]) -> str | None:
    """Самый длинный триггер чата, с которого начинается сообщение."""
    words = [w.lower() for w in words]
    best, best_len = None, 0

    for trigger in RP_COMMANDS.get(chat_id, {}):
        t_words = trigger.split()
        if len(t_words) > best_len and words[:len(t_words)] == t_words:
            best, best_len = trigger, len(t_words)

    return best


async def resolve_target(message: Message, pool, args: list[str]):
    # 1. reply
    if message.reply_to_message:
        u = message.reply_to_message.from_user

        if not u or not u.username:
            await message.answer("У пользователя нет username.")
            return None

        return u.id, u.username

    # 2. @username (первое слово после триггера)
    if args:
        username = args[0].lstrip("@").lower()

        from common.db.utilities import get_user_id_by_username

        user_id = await get_user_id_by_username(pool, username)
        if not user_id:
            await message.answer("Пользователь не найден.")
            return None

        return user_id, username

    return None


def render(order: str, action: str, sender, target_id, target_username):
    m_sender = mention(sender.id, sender.username or sender.first_name)
    m_target = mention(target_id, target_username)
    action = html.escape(action)

    if order == "12":
        return f"{m_sender} {action} {m_target}"
    elif order == "21":
        return f"{m_target} {action} {m_sender}"


# ===================== CREATE =====================

@router.message(lambda msg: msg.text and msg.text.lower().startswith("сайори создать"))
async def create_rp(message: Message, pool):
    text = message.text.strip()

    match = re.match(CREATE_REGEX, text, re.IGNORECASE)
    if not match:
        await message.answer(
            'Использование:\n'
            'сайори создать "триггер" "12|21" "действие"\n\n'
            'Пример:\n'
            'сайори создать "обнять" "12" "обнял"'
        )
        return

    trigger, order, action = match.groups()

    trigger = " ".join(trigger.lower().split())
    action = action.strip()
    chat_id = message.chat.id

    # --- валидация ---
    if len(trigger) < MIN_TRIGGER_LEN:
        await message.answer("Слишком короткий триггер.")
        return

    if len(action) > MAX_ACTION_LEN:
        await message.answer(f"Слишком длинное действие (макс {MAX_ACTION_LEN}).")
        return

    RP_COMMANDS.setdefault(chat_id, {})

    if trigger in RP_COMMANDS[chat_id]:
        await message.answer("Такая команда уже существует.")
        return

    if len(RP_COMMANDS[chat_id]) >= MAX_COMMANDS_PER_CHAT:
        await message.answer("Слишком много команд в чате.")
        return

    if trigger.split()[0] in FORBIDDEN:
        await message.answer("Ага! захотел!")
        return


    # --- запись ---
    await add_rp_command(
        pool,
        chat_id=chat_id,
        trigger=trigger,
        user_order=order,
        action=action,
        created_by=message.from_user.id,
    )

    # --- кэш ---
    RP_COMMANDS[chat_id][trigger] = (order, action)

    await message.answer(f"Команда '{trigger}' создана.")


# ===================== DELETE =====================

@router.message(lambda msg: msg.text and msg.text.lower().startswith("сайори удалить"))
async def delete_rp(message: Message, pool):
    parts = message.text.split()

    if len(parts) < 3:
        await message.answer("Использование: сайори удалить <триггер>")
        return

    # триггер может быть из нескольких слов и в кавычках, как при создании
    words = " ".join(parts[2:]).lower().strip('"').split()
    chat_id = message.chat.id

    trigger = next(
        (t for t in RP_COMMANDS.get(chat_id, {}) if t.split() == words),
        None,
    )
    if trigger is None:
        await message.answer("Такой команды нет.")
        return

    await delete_rp_command(pool, chat_id, trigger)

    RP_COMMANDS[chat_id].pop(trigger, None)

    await message.answer(f"Команда '{trigger}' удалена.")


# ===================== LIST =====================

@router.message(lambda msg: msg.text and msg.text.lower().startswith("сайори команды"))
async def list_rp(message: Message):
    chat_id = message.chat.id

    if chat_id not in RP_COMMANDS or not RP_COMMANDS[chat_id]:
        await message.answer("Нет RP команд.")
        return

    cmds = list(RP_COMMANDS[chat_id].keys())

    # длинный список делим на части: в одно сообщение Telegram влезает 4096 символов
    text = f"RP команды ({len(cmds)}):"
    for cmd in cmds:
        if len(text) + 1 + len(cmd) > MAX_MESSAGE_LEN:
            await message.answer(text)
            text = cmd
        else:
            text += "\n" + cmd

    await message.answer(text)


# ===================== RELOAD (ADMIN ONLY) =====================

async def load_commands_on_startup(pool):
    await load_rp_commands(pool)

@router.message(lambda msg: msg.text == "сайори загрузи команды")
async def reload_rp(message: Message, pool):
    if not await is_admin(message):
        await message.answer("Только администраторы могут перезагружать команды.")
        return

    await load_commands_on_startup(pool)
    await message.answer("Команды перезагружены.")


# ===================== FILTER =====================

@router.message(lambda msg: msg.text and msg.text.lower().split()[:2] == ["сайори", "фильтр"])
async def rp_filter(message: Message, pool):
    # от имени канала/анонимного админа from_user — общий служебный аккаунт, а не человек
    if not message.from_user or message.sender_chat:
        await message.answer("Не вижу, кто ты! Напиши от своего аккаунта, а не анонимно.")
        return

    user_id = message.from_user.id
    option = " ".join(message.text.lower().split()[2:])

    if option == "добавиться":
        if await add_to_rp_filter(pool, user_id):
            await message.answer(
                "Готово! РП-действия на тебя больше не работают, но и тебе они недоступны.\n"
                "Вернуть: сайори фильтр удалиться"
            )
        else:
            await message.answer("Ты уже в РП-фильтре.")

    elif option == "удалиться":
        if await remove_from_rp_filter(pool, user_id):
            await message.answer("Готово! РП-действия снова работают: и на тебя, и от тебя.")
        else:
            await message.answer("Тебя и так нет в РП-фильтре.")

    else:
        state = "включён" if await is_in_rp_filter(pool, user_id) else "выключен"
        await message.answer(
            f"Твой РП-фильтр сейчас {state}.\n\n"
            "сайори фильтр добавиться - РП-действия не работают ни на тебя, ни от тебя\n"
            "сайори фильтр удалиться - снова работают"
        )


# ===================== RP HANDLER =====================

@router.message(
    lambda msg: (
        msg.text
        and find_trigger(msg.chat.id, msg.text.split()) is not None
    )
)
async def rp_handler(message: Message, pool):
    parts = message.text.split()
    chat_id = message.chat.id
    cmd = find_trigger(chat_id, parts)
    if cmd is None:
        return

    sender = message.from_user
    if not sender:
        return

    target_data = await resolve_target(message, pool, parts[len(cmd.split()):])
    if not target_data:
        return

    target_id, target_username = target_data

    # фильтр работает в обе стороны: сам в фильтре — других тоже не трогаешь
    if await is_in_rp_filter(pool, sender.id):
        await message.answer(
            "Ты в РП-фильтре, поэтому РП-действия тебе недоступны.\n"
            "Выйти: сайори фильтр удалиться"
        )
        return

    if await is_in_rp_filter(pool, target_id):
        # без имени, чтобы не пинговать того, кто просил его не трогать
        await message.answer("Этот участник включил РП-фильтр, действие отменено.")
        return

    order, action = RP_COMMANDS[chat_id][cmd]

    text = render(order, action, sender, target_id, target_username)

    await message.answer(text, parse_mode="HTML")