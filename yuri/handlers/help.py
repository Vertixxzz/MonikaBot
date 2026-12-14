from aiogram import Router, F
from aiogram.types import Message

from common.db.gacha import ROLL_COST_DEFAULT, PITY_EPIC, PITY_LEGENDARY
from common.db.gacha_sell import sell_price
from yuri.handlers.buykey import KEY_PRICE

router = Router()


@router.message(F.text.lower().in_({"/help", "/help@chatyuribot"}))
async def yuri_help(message: Message):
    # Цифры берутся из констант, чтобы /help не врал, если поменяются цены или гарант
    text = (
        "Охх.. П.. привет?\n"
        "М.. меня зовут Юри, я здесь для того чтобы коллекционировать вас\n"
        "В.. в смысле создавать карточки основываясь на ваших п.. профилях!\n\n"
        "Редкость карточки зависит от того, как часто вы пишете в чат. "
        "Если вы ушли из чата — ваша карточка становится <i>LEGACY</i>.. но я всё равно её помню\n\n"

        "<b>Карточки</b>\n"
        "<code>юри карточка</code> — твоя карточка\n"
        "<code>юри карточка &lt;ник&gt;</code> — карточка другого участника\n\n"

        "<b>Крутки</b>\n"
        f"<code>юри крутка</code> — случайная карточка за <code>{ROLL_COST_DEFAULT}</code> ДокиДолларов\n"
        f"Гарант: EPIC каждые <code>{PITY_EPIC}</code> круток, LEGENDARY каждые <code>{PITY_LEGENDARY}</code>\n\n"

        "<b>Коллекция</b>\n"
        "<code>юри коллекция</code> — все твои карточки, их можно открыть\n"
        "<code>юри продать &lt;ник&gt;</code> — продать одну лишнюю копию\n"
        "<code>юри продать &lt;ник&gt; &lt;N&gt;</code> — продать N копий\n"
        "<code>юри продать &lt;ник&gt; все</code> — продать все лишние копии\n"
        "Последнюю копию я не забираю.. А ещё продать дубль можно кнопкой прямо в карточке из коллекции\n"
        f"Цены: COMMON <code>{sell_price('COMMON')}</code>, RARE <code>{sell_price('RARE')}</code>, "
        f"EPIC <code>{sell_price('EPIC')}</code>, LEGENDARY <code>{sell_price('LEGENDARY')}</code>\n\n"

        "<b>Сундуки и предметы</b>\n"
        "Сундуки иногда даёт Моника, когда просишь у неё денег. Чтобы открыть — нужен ключ\n"
        f"<code>продай ключ</code> — ключ за <code>{KEY_PRICE}</code>\n"
        "<code>юри открыть сундук</code> — открыть сундук и получить предмет\n"
        "<code>юри инвентарь</code> — сундуки, ключи и предметы\n"
        "<code>юри использовать &lt;предмет&gt;</code> — применить активный предмет\n"
        "<code>юри предметы</code> — что может выпасть из сундука\n\n"

        "ДокиДоллары вам дают Моника и Сайори.\n"
        "Сможете собрать.. всех участников вашего чата?"
    )

    await message.answer(text, parse_mode="HTML")
