"""Private owner composer and buyer subscription controls."""
from datetime import timedelta
from html import escape
import secrets
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from bot.handlers.balance import clear_pending_input
from services import mailing as mail, mailing_worker as worker, mail_recall as recall
from services.mailing import Mail, Pref, KINDS, SEGMENTS, STATES, BUTTONS, stamp
from utils.timeutil import utcnow

router=Router()
router.startup.register(worker.start)
router.shutdown.register(worker.stop)
HOME=("📣 К рассылкам","bc:home")
PAGE=6


class MailingInput(StatesGroup):
    text=State()
    approve=State()


def private(m,uid):
    return bool(m and m.chat.type=="private" and m.chat.id==uid)


def kb(*rows):
    result=[]
    for row in rows:
        if not row:
            continue
        if isinstance(row[0],str):
            row=[row]
        result.append([InlineKeyboardButton(text=text,callback_data=data) for text,data in row])
    return InlineKeyboardMarkup(inline_keyboard=result)


def back(m):
    return ("⬅️ К сообщению",f"bc:card:{m.id}")


async def render(message,view,edit=False):
    text,markup=view
    if edit:
        try:
            return await message.edit_text(text,reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    return await message.answer(text,reply_markup=markup)


async def preferences(db,uid):
    pref=await db.get(Pref,(mail.bot_id(),uid))
    text="🔔 <b>Сообщения магазина</b>\n\n"
    rows=[]
    for k,title in KINDS.items():
        enabled=getattr(pref,k,None)
        current="включены" if enabled else ("отключены" if enabled is False else "выбор не задан")
        text+=f"{title} · {current}\n"
        rows.append([("🔔 Включить "+title.split()[1].lower(),f"mailpref:on:{k}"),
                     ("🔕 Отключить",f"mailpref:off:{k}")])
    text+="\nМожно получать новости и акции отдельно. Отключение рассылок не затрагивает заказы, оплату и выдачу товаров."
    rows.extend([("🔕 Отключить обе рассылки","mailpref:off:all"),("🏠 В магазин","menu:home")])
    return text,kb(*rows)


@router.message(Command("unsubscribe","notifications","subscribe"),F.chat.type=="private")
async def notify_settings(message:Message,session):
    uid=message.from_user.id
    if not private(message,uid):
        return
    if message.text.split()[0].split("@")[0]=="/unsubscribe":
        await mail.set_preference(session,uid,"all",False)
    await render(message,await preferences(session,uid))


@router.callback_query(F.data=="mailpref:close")
async def close_announcement(callback:CallbackQuery):
    """Dismiss just the current bot message. No preference or purchase changes."""
    msg=callback.message
    rows=getattr(getattr(msg,"reply_markup",None),"inline_keyboard",None) or []
    if (not private(msg,callback.from_user.id)
            or getattr(getattr(msg,"from_user",None),"id",None)!=mail.bot_id()
            or msg.message_id<=0
            or not any(b.callback_data=="mailpref:close" for row in rows for b in row)):
        return await callback.answer("Открой исходное сообщение в личном чате с ботом.")
    try:
        ok=await callback.bot.delete_message(chat_id=msg.chat.id,message_id=msg.message_id)
    except TelegramBadRequest as exc:
        if "message to delete not found" in str(exc).lower():
            return await callback.answer("Сообщение уже удалено.")
        return await callback.answer("Telegram не разрешил удаление. Можно удалить сообщение вручную.",show_alert=True)
    except TelegramAPIError:
        return await callback.answer("Не удалось закрыть сообщение. Попробуй позже.")
    return await callback.answer("Закрыто" if ok else "Не удалось удалить сообщение.")


@router.callback_query(F.data.startswith("mailpref:"))
async def preference_button(callback:CallbackQuery,session):
    uid=callback.from_user.id
    if not private(callback.message,uid):
        return await callback.answer("Открой личный чат с ботом.")
    parts=callback.data.split(":")
    if parts==["mailpref","menu"]:
        await callback.answer()
        return await render(callback.message,await preferences(session,uid))
    if len(parts)!=3 or parts[1] not in ("on","off") or parts[2] not in (*KINDS,"all"):
        return await callback.answer("Открой /notifications")
    if not (getattr(callback.message,"text",None) or "").startswith("🔔 Сообщения магазина"):
        # Old campaign keyboards can open settings but cannot change a choice.
        await callback.answer()
        return await render(callback.message,await preferences(session,uid))
    try:
        await mail.set_preference(session,uid,parts[2],parts[1]=="on")
    except IntegrityError:
        await session.rollback()
        await mail.set_preference(session,uid,parts[2],parts[1]=="on")
    await callback.answer("Настройки сохранены.")
    await render(callback.message,await preferences(session,uid),edit=True)


async def listing(db,uid,page=0):
    if not mail.admin(uid) or not 0<=page<=100000:
        raise PermissionError()
    own=mail.owner(uid)
    allowed=Mail.state.in_(recall.VISIBLE)
    if own:
        allowed=or_(allowed, (Mail.author==uid) & (Mail.state=="draft"))
    items=(await db.scalars(select(Mail).where(Mail.bot_id==mail.bot_id(),allowed)
        .order_by(Mail.id.desc()).offset(page*PAGE).limit(PAGE+1))).all()
    if not items and page:
        return await listing(db,uid)
    text="📣 <b>Рассылки</b>\n\n"
    rows=[]
    if own:
        text+="Выбери «Новости» или «Акция», пришли текст, фото или видео и отправь тест себе.\n\n"
        rows.append([("📰 Новости","bc:new:news"),("🎁 Акция","bc:new:promo")])
    text+=("Чтобы отозвать рассылку, открой её и нажми «Удалить у всех». "
           "Telegram позволяет удалить сообщения младше 48 часов.\n\n"
           "🟢 В очереди · 🕒 По расписанию · ⏸ Пауза\n✅ Завершена · ⏹ Остановлена · 🧹 Удаление · ↩️ Отзыв завершён")
    if not items:
        text+="\n\nПока нет доступных рассылок."
    for m in items[:PAGE]:
        icon=STATES[m.state].split()[0]
        if m.state=="queued" and m.planned and m.planned>utcnow():
            icon="🕒"
        rows.append((f"{icon} #{m.id} · {mail.summary(m)[:32]}",f"bc:card:{m.id}"))
    arrows=[]
    if page:
        arrows.append(("← Новее",f"bc:list:{page-1}"))
    if len(items)>PAGE:
        arrows.append(("Раньше →",f"bc:list:{page+1}"))
    rows.extend([arrows,("📖 Как отправить","bc:help"),("⬅️ В админку","admin:home")])
    return text,kb(*rows)


def heading(m):
    when=stamp(m.planned)+" МСК" if m.planned else "сразу после подтверждения"
    link="\n"+escape(m.link) if m.button=="url" else ""
    return (f"<b>Рассылка #{m.id}</b> · {STATES[m.state]}\n{KINDS[m.kind]}\n"
            f"«{escape(mail.summary(m))}»\n\n"
            f"👥 {SEGMENTS[m.segment]}\n🔘 {BUTTONS[m.button]}{link}\n🕒 {when}")


async def card(db,m,note="",*,viewer=None):
    text=(note+"\n\n" if note else "")+heading(m)
    code=lambda op:f"bc:{op}:{m.id}:{m.version}"
    rows=[]
    if m.state=="draft":
        n=await mail.count(db,m)
        text+=f"\n\nПолучателей сейчас — <b>{n}</b>. Автор и отписавшиеся исключены."
        if m.segment!="optin":
            text+="\nВключены пользователи без отметки о подписке. Выбирай эту группу только при наличии их согласия."
        rows.extend([[("✏️ Сообщение",code("body")),("👥 Аудитория",code("aud"))],
                     [("🔘 Кнопка",code("buttons")),("🕒 Время",code("time"))],
                     ("👀 Отправить тест себе",code("test"))])
        if m.previewed==m.version and n:
            rows.append(("✅ Проверить и запустить",code("ask")))
        rows.append(("🗑 Удалить черновик",code("delete")))
    else:
        text+="\n\n"+await mail.progress(db,m)
        author=viewer==m.author and mail.owner(viewer)
        if author and m.state in ("queued","paused"):
            control=("⏸ Пауза",code("pause")) if m.state=="queued" else ("▶️ Продолжить",code("resume"))
            rows.extend([control,("⏹ Остановить без удаления",code("stop"))])
        if m.state in recall.FIRST:
            rows.append(("🗑 Удалить у всех",code("recall")))
        elif m.state=="recalled":
            retry=await db.scalar(select(mail.Delivery.telegram_id).where(
                mail.Delivery.mail_id==m.id,mail.Delivery.state=="del_failed",
                mail.Delivery.message_id>0,mail.Delivery.changed>utcnow()-recall.WINDOW).limit(1))
            if retry:
                rows.append(("🔄 Повторить неудачные удаления",code("recall")))
        rows.append(("🔄 Обновить",f"bc:card:{m.id}"))
        if author:
            rows.append(("📋 Создать копию",code("copy")))
    rows.append(HOME)
    return text,kb(*rows)


GUIDE="""📣 <b>Рассылка в личные чаты</b>

1. Выбери «Новости» или «Акция». Отправь одно сообщение, фото или видео с подписью. Оформление Telegram сохранится. Не вставляй коды выдачи и данные заказов.

2. Укажи получателей и кнопку. «Все» включает профили магазина, кроме автора и отписавшихся. Для рассылки только по подписке выбери «Явно подписались». Отправляй сообщения только тем, кто согласен их получать.

3. Отправь тест себе. После каждого изменения проверь новый тест. Нажми «Проверить и запустить» и отдельно подтверди отправку. Даты по Москве.

4. Состав получателей фиксируется при запуске. Перед отправкой бот снова проверяет настройки. При паузе или остановке одно сообщение уже может быть в пути.

5. Результат показывает ответы Telegram. Это не число прочтений. Если подтверждение не пришло, бот не дублирует такое сообщение автоматически.

6. «Остановить без удаления» прекращает новые отправки. «Удалить у всех» также отзывает доставленные сообщения младше 48 часов. Для отзыва нужно подтверждение. Это доступно и назначенным администраторам.

7. «Закрыть» удаляет одну копию из чата получателя. Настройки подписок доступны в профиле и через /notifications.

«Акция» здесь означает тип сообщения. Сами условия бонусов настраиваются отдельно."""


async def input_screen(state,field,kind=None,m=None):
    info={"field":field,"kind":kind,"mid":m.id if m else None,"ver":m.version if m else None}
    await state.set_state(MailingInput.text)
    await state.set_data(info)
    prompt={
        "body":"✍️ <b>Сообщение для рассылки</b>\n\nПришли один пост с оформлением Telegram. Можно отправить текст, фото или видео с подписью. Альбомы не поддерживаются.\n\nСейчас сохранится только черновик.",
        "planned":"🕒 Введи дату и время по Москве. Например, <code>"+stamp(utcnow()+timedelta(days=1))+"</code>.",
        "url":"🔗 Пришли адрес для кнопки «Открыть ссылку» в формате https://t.me/имя_канала."
    }[field]
    return prompt,kb(back(m) if m else HOME)


async def menu(db,state,bot,uid,data):
    if not mail.admin(uid):
        raise PermissionError()
    bits=data.split(":")
    cmd=bits[1]
    ctx=await state.get_data() if cmd=="confirm" and await state.get_state()==MailingInput.approve.state else {}
    await state.clear()
    clear_pending_input(uid)
    if cmd=="home":
        return await listing(db,uid)
    if cmd=="list":
        return await listing(db,uid,int(bits[2]))
    if not mail.owner(uid) and cmd not in ("card","recall","confirm","help"):
        raise PermissionError()
    if cmd=="new" and bits[2] in KINDS:
        return await input_screen(state,"body",kind=bits[2])
    if cmd=="help":
        if not mail.owner(uid):
            return ("📣 <b>Отзыв рассылок</b>\n\n"
                    "Открой рассылку, выбери «Удалить у всех» и проверь номер перед подтверждением. "
                    "Отправка остановится. Бот попробует удалить все доступные копии младше 48 часов. "
                    "После проверки вы с автором получите отчёт. Отправлять новые сообщения могут владельцы.",kb(HOME))
        return GUIDE,kb(HOME)
    if cmd=="confirm":
        if (not ctx or ctx.get("owner")!=uid or ctx.get("token")!=bits[2]
                or time.monotonic()>ctx.get("expires",0)):
            raise ValueError("Подтверждение устарело. Открой рассылку заново.")
        if ctx["op"]=="recall":
            m=await recall.start(db,uid,ctx["mid"],ctx["ver"])
            worker.wake()
            return (f"🧹 Отзыв рассылки #{m.id} запущен. Пришлю отчёт после проверки.",
                    kb(("🔄 Обновить",f"bc:card:{m.id}"),HOME))
        if not mail.owner(uid):
            raise PermissionError()
        if ctx["op"]=="ask":
            m=await mail.schedule(db,uid,ctx["mid"],ctx["ver"],ctx["digest"])
        else:
            m=await mail.control(db,uid,ctx["mid"],ctx["ver"],ctx["op"])
        worker.wake()
        return await listing(db,uid) if m.state=="deleted" else await card(db,m,"✅ Готово.",viewer=uid)
    mid=int(bits[2])
    if cmd=="card":
        if not 0 < mid < 2**31:
            raise ValueError("Неверный номер.")
        if await db.get(Mail,mid,populate_existing=True) is None:
            text,markup=await listing(db,uid)
            return f"Рассылки #{mid} уже нет в базе.\n\n"+text,markup
        try:
            m=await mail.get(db,uid,mid)
        except PermissionError:
            m=await recall.visible(db,uid,mid)
        return await card(db,m,viewer=uid)
    ver=int(bits[3])
    if cmd=="recall":
        m=await recall.visible(db,uid,mid,ver)
    else:
        m=await mail.get(db,uid,mid,ver)
    code=lambda op:f"bc:{op}:{mid}:{ver}"
    if cmd in ("pause","resume"):
        m=await mail.control(db,uid,mid,ver,cmd)
        worker.wake()
        return await card(db,m,viewer=uid)
    if cmd=="copy":
        copy=await mail.draft(db,uid,m.kind,m.body)
        copy.segment,copy.button,copy.link=m.segment,m.button,m.link
        await db.commit()
        return await card(db,copy,"📋 Копия сохранена без даты запуска.")
    if cmd in ("ask","delete","stop","recall"):
        digest=""
        if cmd=="ask":
            mail.ready(m)
            ids,digest=await mail.fingerprint(db,m)
            if not ids:
                raise ValueError("Нет получателей.")
            yes=f"✅ Подтверждаю · {len(ids)} чел."
            when="запланировать" if m.planned else "отправить"
            text=(heading(m)+f"\n\n<b>Подтвердить и {when} для {len(ids)} чел.?</b>\n"
                  "Подтверждая, ты указываешь, что получатели согласились получить такие сообщения.")
        elif cmd=="recall":
            if m.state=="recalling":
                raise ValueError("Отзыв уже идёт.")
            again=m.state=="recalled"
            yes="🗑 Да, повторить удаление" if again else "🗑 Да, удалить у всех"
            prompt=("Повторить только неудачные удаления?" if again else
                    "Остановить отправку и удалить эту рассылку у всех получателей?")
            text=(heading(m)+"\n\n"+await mail.progress(db,m)+f"\n\n<b>{prompt}</b>\n"
                  "Удаление необратимо. Доступны только сообщения младше 48 часов с сохранённым номером. "
                  "После полного отзыва карточка и записи отправки удалятся из базы. "
                  "Покупки, баланс и подписки сохранятся.")
        elif cmd=="delete":
            yes="🗑 Удалить"
            text=f"Удалить черновик #{mid}?"
        else:
            yes="⏹ Остановить"
            text=f"Остановить рассылку #{mid}? Уже отправленные сообщения останутся у пользователей. Возобновить остановленную рассылку нельзя."
        token=secrets.token_hex(8)
        await state.set_state(MailingInput.approve)
        await state.set_data(dict(owner=uid,mid=mid,ver=ver,op=cmd,digest=digest,
                                  token=token,expires=time.monotonic()+300))
        return text,kb((yes,"bc:confirm:"+token),("Отмена",f"bc:card:{mid}"))
    if m.state!="draft":
        raise ValueError("Можно менять только черновик.")
    if cmd in ("body","url","planned"):
        return await input_screen(state,cmd,m=m)
    if cmd=="time":
        return "🕒 <b>Когда отправить?</b>\nВремя по Москве.",kb(
            ("Сразу после подтверждения",code("now")),("📅 Выбрать дату",code("planned")),back(m))
    if cmd=="aud":
        rows=[(title,code("segment")+":"+key) for key,title in SEGMENTS.items()]
        return ("👥 <b>Получатели</b>\n\n«Явно подписались» включает тех, кто включил в профиле этот вид сообщений. "
                "Остальные варианты исключают отписавшихся и автора. Учитывай согласие получателей.",kb(*rows,back(m)))
    if cmd=="buttons":
        rows=[(title,code("url") if key=="url" else code("button")+":"+key) for key,title in BUTTONS.items()]
        return "🔘 Выбери кнопку под сообщением. «Закрыть» добавляется автоматически.",kb(*rows,back(m))
    if cmd=="test":
        return await card(db,await mail.test_copy(db,bot,uid,mid,ver),"👀 Тест отправлен только тебе.")
    if cmd=="now":
        m=await mail.edit(db,uid,mid,ver,"planned",None)
    elif cmd in ("segment","button"):
        m=await mail.edit(db,uid,mid,ver,cmd,bits[4])
    else:
        raise ValueError("Неизвестное действие.")
    return await card(db,m)


@router.message(Command("broadcast"),F.chat.type=="private")
async def entry(message:Message,session,state:FSMContext):
    uid=message.from_user.id
    if not private(message,uid) or not mail.admin(uid):
        return
    await state.clear()
    clear_pending_input(uid)
    await render(message,await listing(session,uid))


@router.callback_query(F.data.startswith("bc:"))
async def callback_menu(callback:CallbackQuery,session,state:FSMContext):
    uid=callback.from_user.id
    if not private(callback.message,uid) or not mail.admin(uid):
        return await callback.answer("Только для администраторов магазина.",show_alert=True)
    try:
        view=await menu(session,state,callback.bot,uid,callback.data)
    except (ValueError,PermissionError,KeyError,IndexError,IntegrityError,StaleDataError,TelegramAPIError) as exc:
        await session.rollback()
        reason=str(exc) if isinstance(exc,ValueError) and str(exc)[:1].isupper() else "Открой рассылку заново через /broadcast."
        if isinstance(exc,TelegramAPIError):
            reason="Telegram не принял тест. Проверь текст, вложение и кнопку."
        return await callback.answer(reason[:190],show_alert=True)
    try:
        await callback.answer()
    except TelegramBadRequest:
        pass
    await render(callback.message,view,edit=not callback.data.startswith("bc:test:"))


@router.message(MailingInput.text,Command("cancel"))
@router.message(MailingInput.approve,Command("cancel"))
async def cancel(message:Message,session,state:FSMContext):
    await state.clear()
    if private(message,message.from_user.id) and mail.admin(message.from_user.id):
        await render(message,await listing(session,message.from_user.id))


@router.message(MailingInput.text,F.chat.type=="private",~F.successful_payment)
async def compose(message:Message,session,state:FSMContext):
    uid=message.from_user.id
    ctx=await state.get_data()
    if not private(message,uid) or not mail.owner(uid) or not ctx.get("field"):
        await state.clear()
        return
    try:
        field=ctx["field"]
        if field=="body":
            value=mail.collect(message)
        elif field=="planned":
            value=mail.moment(message.text or "")
        else:
            value=mail.url(message.text or "")
        if ctx["mid"]:
            m=await mail.edit(session,uid,ctx["mid"],ctx["ver"],field,value)
        else:
            m=await mail.draft(session,uid,ctx["kind"],value)
    except (ValueError,PermissionError,StaleDataError) as exc:
        await session.rollback()
        reason=escape(str(exc)) if isinstance(exc,ValueError) else "Открой /broadcast заново."
        return await message.answer(reason,reply_markup=kb(HOME))
    await state.clear()
    await render(message,await card(session,m,"📝 Черновик сохранён."))
