"""Каталог предметов из сундуков.

Как добавить предмет:
  1. Запись в ITEMS ниже (id — латиницей, менять его потом нельзя: он хранится в БД).
  2. Активка — эффект в yuri/items/effects.py через @effect("<id>").
     Пассивка — проверка has_item(..., "<id>") там, где она должна срабатывать.

Шанс выпадения = weight / сумма всех weight.

ВНИМАНИЕ: три предмета ниже — примеры для проверки каркаса, а не финальный список.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

ItemKind = Literal["active", "passive"]


@dataclass(frozen=True)
class Item:
    id: str
    name: str
    emoji: str
    kind: ItemKind
    description: str
    weight: int


ITEMS: dict[str, Item] = {
    item.id: item
    for item in (
        Item(
            id="coin_pouch",
            name="Мешочек докидолларов",
            emoji="💰",
            kind="active",
            description="Внутри от 300 до 1500 докидолларов",
            weight=50,
        ),
        Item(
            id="roll_ticket",
            name="Билет на крутку",
            emoji="🎟",
            kind="active",
            description="Одна бесплатная крутка карточки",
            weight=35,
        ),
        Item(
            id="yuri_bookmark",
            name="Закладка Юри",
            emoji="🔖",
            kind="passive",
            description="Пока лежит в инвентаре: шанс 25% открыть сундук, не потратив ключ",
            weight=15,
        ),
    )
}

# id пассивок, которые используются в коде — чтобы опечатка в id ловилась при старте
BOOKMARK_ID = "yuri_bookmark"
BOOKMARK_KEEP_KEY_CHANCE = 0.25
assert BOOKMARK_ID in ITEMS


def roll_item() -> Item:
    items = list(ITEMS.values())
    return random.choices(items, weights=[i.weight for i in items], k=1)[0]


def find_item(query: str) -> Item | None:
    """Поиск по id или названию (без учёта регистра, можно начало названия)."""
    q = query.strip().lower()
    if not q:
        return None
    if q in ITEMS:
        return ITEMS[q]
    for item in ITEMS.values():
        if item.name.lower() == q:
            return item
    matches = [i for i in ITEMS.values() if i.name.lower().startswith(q)]
    return matches[0] if len(matches) == 1 else None


def chance_percent(item: Item) -> float:
    total = sum(i.weight for i in ITEMS.values())
    return 100 * item.weight / total
