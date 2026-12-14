from aiogram import Router, types, F
from common.db.lootboxes import buy_key
from common.db.economics import get_balance

router = Router()

KEY_PRICE = 1000


@router.message(F.text.func(lambda t: t and t.lower().startswith("продай ключ")))
async def buykey(message: types.Message, pool):
    balance_after = await buy_key(pool, message.from_user.id, message.chat.id, KEY_PRICE)

    if balance_after is None:
        balance = await get_balance(pool, message.from_user.id)
        await message.reply(
            f"Я боюсь.. что тебе не хватает докидолларов. "
            f"Один ключ стоит {KEY_PRICE}, у тебя сейчас {balance}"
        )
        return

    await message.reply(f"Готово, добавила тебе один ключ. Осталось {balance_after}")
