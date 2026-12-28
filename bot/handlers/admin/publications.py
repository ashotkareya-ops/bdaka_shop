"""Private, on-demand delivery checks for the public sales log."""
from html import escape

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select, update

from bot.handlers.admin.dashboard import _is_admin_callback
from database.models.purchase_notice import PurchaseNotice
from config.settings import FORUM_CHAT, REVIEWS_THREAD_ID, REVIEWS_URL
from services.review_publisher import (STALE_AFTER, publish_purchase_notice,
                                      render_notice, retryable)
from utils.timeutil import utcnow

router = Router()
PAGE_SIZE = 7


async def _rights(callback):
    """Check forum and bot membership without sending a test post."""
    try:
        chat = await callback.bot.get_chat(chat_id=FORUM_CHAT)
        if chat.type != "supergroup" or not chat.is_forum:
            return await callback.answer(f"В {FORUM_CHAT} не включены темы.", show_alert=True)
        member = await callback.bot.get_chat_member(chat_id=FORUM_CHAT, user_id=callback.bot.id)
    except Exception:
        return await callback.answer(f"Проверь, что бот добавлен в {FORUM_CHAT} администратором.",
                                     show_alert=True)
    if member.status not in {"creator", "administrator"}:
        message = f"Назначь бота администратором {FORUM_CHAT} для проверки участия в чате."
    elif member.status != "creator" and not getattr(member, "can_manage_topics", False):
        message = "Бот — администратор без права «Управление темами». Если reviews закрыта, проверь доступ к ней."
    else:
        message = (f"✅ Бот — администратор, темы включены. Отзывы → №{REVIEWS_THREAD_ID}. "
                   "Проверка прав без отправки поста. Доступ к закрытой теме не проверялся.")
    await callback.answer(message, show_alert=True)


async def _list(callback, session, page, hint=None):
    rows = (await session.scalars(
        select(PurchaseNotice).where(PurchaseNotice.state != "SENT")
        .order_by(PurchaseNotice.completed_at, PurchaseNotice.order_id)
        .offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1)
    )).all()
    if not rows and page:
        return await _list(callback, session, 0, hint)
    kb = InlineKeyboardBuilder()
    text = (f"📢 <b>Публикации покупок</b> · {FORUM_CHAT} → ⭐ reviews\n\n"
            "Бот публикует только выполненные заказы. В посте видны товар, количество, "
            "публичный ID и время выдачи по Москве.\n\n")
    text += "Проверь эти публикации." if rows else "Нет публикаций, ожидающих отправки."
    for row in rows[:PAGE_SIZE]:
        kb.button(text=f"#{row.order_id} · {row.title[:28]}", callback_data=f"notices:open:{row.order_id}")
    if page:
        kb.button(text="⬅️ Предыдущие", callback_data=f"notices:list:{page-1}")
    if len(rows) > PAGE_SIZE:
        kb.button(text="Следующие ➡️", callback_data=f"notices:list:{page+1}")
    kb.button(text="🔎 Проверить права бота", callback_data="notices:rights")
    kb.button(text="⭐ Открыть отзывы", url=REVIEWS_URL)
    kb.button(text="⬅️ В админку", callback_data="admin:home")
    kb.adjust(1)
    await callback.answer(hint)
    await callback.message.edit_text(text, reply_markup=kb.as_markup())


async def _detail(callback, session, order_id):
    notice = await session.get(PurchaseNotice, order_id)
    if not notice or notice.state == "SENT":
        return await callback.answer("Нет ожидающей публикации.", show_alert=True)
    busy = notice.state == "SENDING" and notice.attempted_at >= utcnow() - STALE_AFTER
    uncertain = notice.state in ("UNKNOWN", "SENDING")
    text = f"<b>Заказ #{order_id} · предпросмотр</b>\n\n" + render_notice(notice)
    kb = InlineKeyboardBuilder()
    if busy:
        text += "\n\nБот уже отправляет пост. Если статус не изменится, проверь через 5 минут."
    else:
        suffix = f"{notice.order_id}:{notice.attempts}"
        if uncertain:
            text += (f"\n\n⚠️ Telegram не подтвердил отправку. Найди ID <code>{escape(notice.public_id)}</code> "
                     "в теме reviews, чтобы случайно не отправить пост дважды.")
            kb.button(text="✅ Пост уже есть", callback_data=f"notices:seen:{suffix}")
        kb.button(text="📤 Поста нет · отправить" if uncertain else "📤 Отправить в отзывы",
                  callback_data=f"notices:send:{suffix}")
    kb.button(text="⭐ Открыть отзывы", url=REVIEWS_URL)
    kb.button(text="⬅️ К публикациям", callback_data="notices:list:0")
    kb.adjust(1)
    await callback.answer()
    await callback.message.edit_text(text, reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("notices:"))
async def publications(callback: CallbackQuery, session):
    if not _is_admin_callback(callback):
        return await callback.answer("Нет доступа", show_alert=True)
    if callback.data == "notices:rights":
        return await _rights(callback)
    parts = callback.data.split(":")
    if len(parts) == 3 and parts[1] in {"open", "list"} and parts[2].isdecimal() and len(parts[2]) <= 10:
        handler = _list if parts[1] == "list" else _detail
        return await handler(callback, session, int(parts[2]))
    if (len(parts) != 4 or parts[1] not in {"send", "seen"}
            or any(not v.isdecimal() or int(v) > 2147483647 for v in parts[2:])):
        return await callback.answer("Некорректная кнопка", show_alert=True)
    order_id, attempts = map(int, parts[2:])
    if parts[1] == "seen":
        res = await session.execute(update(PurchaseNotice).where(
            PurchaseNotice.order_id == order_id, PurchaseNotice.attempts == attempts,
            PurchaseNotice.state.in_(("UNKNOWN", "SENDING")), retryable()
        ).values(state="SENT"))
        await session.commit()
        hint = "Отмечено. Повторной отправки не будет." if res.rowcount else "Статус изменился."
    else:
        ok = await publish_purchase_notice(callback.bot, order_id, retry_attempt=attempts)
        hint = "Пост опубликован" if ok else "Проверь статус в списке публикаций."
    await _list(callback, session, 0, hint)
