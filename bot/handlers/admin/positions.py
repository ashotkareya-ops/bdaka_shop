"""Private per-category ordering. Every move is committed before the panel is redrawn."""
from html import escape
from zlib import crc32

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from bot.handlers.admin.dashboard import _is_admin_callback
from database.models.category import Category
from database.models.product import Product
from services.catalog import catalog_order

router = Router()
PAGE_SIZE = 7


def _version(items):
    # A stale screen (another admin changed the order, a transfer or a sync) must not apply a move.
    return format(crc32(",".join(str(item.id) for item in items).encode()), "08x")


def _button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def panel(category, items, page=0, selected=None):
    cid, count = category.id, len(items)
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page if selected is None else selected // PAGE_SIZE, pages - 1)
    rows = []
    description = f"↕️ <b>{escape(category.name)}</b> · {count} шт.\n\n"
    if selected is not None:
        item = items[selected]
        description += (f"<b>{escape(item.name)}</b>\nПозиция {selected + 1} из {count}. "
                        "Изменения сохраняются сразу.")
        version = _version(items)

        def move(title, to):
            return _button(title, f"rank:move:{cid}:{item.id}:{to}:{version}")

        arrows, edges = [], []
        if selected:
            arrows.append(move("⬆️ Выше", selected - 1))
            edges.append(move("⏫ В начало", 0))
        if selected < count - 1:
            arrows.append(move("⬇️ Ниже", selected + 1))
            edges.append(move("⏬ В конец", count - 1))
        if arrows:
            rows.append(arrows)
        if count > 2:
            rows.append(edges)
    elif count:
        description += "Выбери товар, затем перемести его стрелками."
    else:
        description += "В категории пока нет товаров."
    if count:
        description += "\n⚫ Скрытые товары видны только администратору."
    if not category.is_active:
        description += "\n⚠️ Вся категория скрыта."
    start = page * PAGE_SIZE
    for i, item in enumerate(items[start:start + PAGE_SIZE], start):
        hidden = "⚫ " if not item.is_active or item.price <= 0 else ""
        highlight = "▶ " if i == selected else ""
        label = f"{highlight}{i+1}. {hidden}{item.name[:42]}"
        if i == selected:
            rows.append([_button(label, f"rank:list:{cid}:{page}")])
        else:
            rows.append([_button(label, f"rank:pick:{cid}:{item.id}")])
    nav = []
    if page:
        nav.append(_button("⬅️ Назад", f"rank:list:{cid}:{page - 1}"))
    if page + 1 < pages:
        nav.append(_button("Дальше ➡️", f"rank:list:{cid}:{page + 1}"))
    if nav:
        rows.append(nav)
        description += f"\nСтраница {page + 1} из {pages}."
    rows.append([_button("📁 К категории", f"admin:category:manage:{cid}")])
    return description, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("rank:"))
async def positions(callback: CallbackQuery, session):
    if not _is_admin_callback(callback):
        return await callback.answer("Нет доступа", show_alert=True)
    parts = callback.data.split(":")
    moving = parts[1] == "move"
    try:
        if len(parts) != (6 if moving else 4) or parts[1] not in {"list", "pick", "move"}:
            raise ValueError
        cid, value = int(parts[2]), int(parts[3])
        target = int(parts[4]) if moving else 0
        if not (0 < cid <= 2147483647 and 0 <= value <= 2147483647 and target >= 0):
            raise ValueError
    except ValueError:
        return await callback.answer("Некорректная кнопка", show_alert=True)

    category = await session.get(Category, cid, with_for_update=moving)
    if not category:
        return await callback.answer("Категория удалена", show_alert=True)
    q = select(Product).where(Product.category_id == cid).order_by(*catalog_order())
    if moving:
        q = q.with_for_update()
    items = list((await session.scalars(q)).all())
    index, page, note = None, 0, None
    if parts[1] == "list":
        page = value
    else:
        index = next((i for i, item in enumerate(items) if item.id == value), None)
        if index is None:
            note = "Товар перенесён или удалён. Список обновлён."
        elif moving:
            if target >= len(items) or parts[5] != _version(items):
                note = "Список изменился. Проверь позицию и повтори."
            elif target != index:
                items.insert(target, items.pop(index))
                index = target
                for rank, item in enumerate(items, 1):
                    item.catalog_position = rank
                note = f"Сохранено · позиция {index+1}"
    text, markup = panel(category, items, page, index)
    await session.commit()
    await callback.answer(note)
    await callback.message.edit_text(text, reply_markup=markup)
