"""Owner-created Telegram newsletters. No arbitrary addresses or user imports."""
import hashlib
import json
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urlparse

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from sqlalchemy import and_, select, func, insert

from config.settings import settings
from database.models import User
from database.models.mailing import Mailing as Mail, MailPreference as Pref, MailRecipient as Delivery
from utils.timeutil import utcnow

KINDS = {"news": "📰 Новости", "promo": "🎁 Акции"}
SEGMENTS = {"all": "Все пользователи", "buyers": "Уже покупали",
            "new": "Без покупок", "optin": "Явно подписались"}
BUTTONS = {"none": "Без кнопки", "catalog": "🛍 Открыть каталог", "topup": "💳 Пополнить баланс",
           "both": "Каталог и пополнение", "url": "🔗 Открыть ссылку"}
STATES = {"draft":"📝 Черновик", "queued":"🟢 В очереди", "paused":"⏸ Пауза",
          "done":"✅ Завершена", "stopped":"⏹ Остановлена",
          "recalling":"🧹 Удаление у получателей", "recalled":"↩️ Отзыв завершён", "deleted":"🗑 Удалена"}
MSK = timedelta(hours=3)


def admin(uid):
    return uid in settings.admins


def owner(uid):
    return uid in getattr(settings, "owner_ids", settings.admins)


def bot_id():
    return int(settings.bot_token.split(":", 1)[0])


def stamp(when):
    return (when + MSK).strftime("%d.%m.%Y %H:%M")


def moment(text):
    try:
        dt = datetime.strptime(text.strip(), "%d.%m.%Y %H:%M") - MSK
        if not utcnow() < dt < utcnow() + timedelta(days=366):
            raise ValueError()
        return dt
    except (ValueError, OverflowError):
        raise ValueError("Укажи будущее время по Москве в пределах года. Формат ДД.ММ.ГГГГ ЧЧ:ММ.") from None


def url(text):
    text = text.strip()
    try:
        parsed = urlparse(text)
        if (len(text)>600 or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or any(c.isspace() or not c.isprintable() or c=="\\" for c in text)):
            raise ValueError()
        parsed.port
    except ValueError:
        raise ValueError("Нужна полная ссылка вида https://t.me/имя_канала без пробелов.") from None
    return text


def collect(message):
    if message.media_group_id:
        raise ValueError("Отправь одно фото или видео. Альбомы не поддерживаются.")
    if message.photo:
        media, file_id = "photo", message.photo[-1].file_id
    elif message.video:
        media, file_id = "video", message.video.file_id
    elif message.text and not message.text.startswith("/"):
        media, file_id = "text", None
    else:
        raise ValueError("Пришли текст, одно фото или одно видео. Подпись можно добавить к файлу.")
    text = message.text if media=="text" else (message.caption or "")
    entities = message.entities if media=="text" else message.caption_entities
    if not text.strip() and media=="text":
        raise ValueError("Пустое сообщение.")
    if len(text) > (4096 if media=="text" else 1024):
        raise ValueError("Сократи текст до 4096 символов или подпись до 1024.")
    return json.dumps({"media": media, "file": file_id, "text": text,
                       "entities":[x.model_dump(mode="json", exclude_none=True) for x in entities or []]},
                      ensure_ascii=False)


def summary(m):
    body = json.loads(m.body)
    title = " ".join(body["text"].split())
    return title[:46] or ("Фотография" if body["media"]=="photo" else "Видео")


def create_buttons(m):
    rows = []
    for option, target in [("catalog","menu:catalog"),("topup","balance:topup")]:
        if m.button in (option,"both"):
            rows.append([InlineKeyboardButton(text=BUTTONS[option], callback_data=target)])
    if m.button=="url":
        rows.append([InlineKeyboardButton(text=BUTTONS["url"], url=url(m.link))])
    rows.append([InlineKeyboardButton(text="✖️ Закрыть", callback_data="mailpref:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def deliver(bot, m, uid, *, preview=False):
    if preview and (uid!=m.author or not owner(uid)):
        raise PermissionError()
    body=json.loads(m.body)
    entities=[MessageEntity.model_validate(item) for item in body["entities"]]
    options=dict(chat_id=uid,parse_mode=None,reply_markup=create_buttons(m))
    if body["media"]=="text":
        return await bot.send_message(text=body["text"],entities=entities,**options)
    options.update(caption=body["text"] or None, caption_entities=entities)
    if body["media"]=="photo":
        return await bot.send_photo(photo=body["file"],**options)
    if body["media"]=="video":
        return await bot.send_video(video=body["file"],**options)
    raise ValueError("Неизвестный формат.")


async def set_preference(db, uid, category, enabled):
    if category not in (*KINDS,"all") or type(enabled) is not bool:
        raise ValueError("Некорректная настройка.")
    row = await db.get(Pref,(bot_id(),uid),with_for_update=True,populate_existing=True)
    if not row:
        row=Pref(bot_id=bot_id(), telegram_id=uid)
        db.add(row)
    for k in KINDS:
        if category in (k,"all"):
            setattr(row,k,enabled)
    row.changed=utcnow()
    await db.commit()
    return row


def audience(m):
    # Only existing shop profiles. The author already receives an exact test copy.
    flag = Pref.news if m.kind=="news" else Pref.promo
    q=select(User.telegram_id).outerjoin(Pref,and_(Pref.telegram_id==User.telegram_id,
                      Pref.bot_id==m.bot_id)).where(User.telegram_id>0, User.telegram_id!=m.author,
                      User.telegram_id!=m.bot_id, flag.is_not(False))
    if m.segment=="buyers":
        q=q.where(User.purchase_count>0)
    elif m.segment=="new":
        q=q.where(func.coalesce(User.purchase_count,0)==0)
    elif m.segment=="optin":
        q=q.where(flag.is_(True))
    elif m.segment!="all":
        raise ValueError("Выбери получателей заново.")
    return q


async def count(db,m):
    return await db.scalar(select(func.count()).select_from(audience(m).subquery()))


async def fingerprint(db,m):
    ids=(await db.scalars(audience(m).order_by(User.telegram_id))).all()
    return ids,hashlib.sha256(",".join(map(str,ids)).encode()).hexdigest()


def check(m,uid,version=None):
    if not owner(uid) or not m or m.bot_id!=bot_id() or m.author!=uid or m.state=="deleted":
        raise PermissionError()
    if version is not None and m.version!=version:
        raise ValueError("Карточка устарела. Открой рассылку заново.")


async def get(db,uid,mid,version=None,lock=False):
    if not 0<mid<2**31:
        raise ValueError("Неверный номер.")
    m=await db.get(Mail,mid,populate_existing=True,with_for_update=lock)
    check(m,uid,version)
    return m


async def draft(db,uid,kind,body):
    if not owner(uid) or kind not in KINDS:
        raise PermissionError()
    m=Mail(author=uid,bot_id=bot_id(),kind=kind,body=body,
           button="topup" if kind=="promo" else "catalog")
    db.add(m)
    await db.commit()
    return m


async def edit(db,uid,mid,ver,field,value):
    m=await get(db,uid,mid,ver,True)
    if m.state!="draft":
        raise ValueError("Можно менять только черновик.")
    if field=="segment" and value in SEGMENTS:
        m.segment=value
    elif field=="button" and value in BUTTONS and value!="url":
        m.button=value
        m.link=""
    elif field=="url":
        m.button,m.link="url",url(value)
    elif field=="body":
        m.body=value
    elif field=="planned":
        m.planned=value
    elif field=="kind" and value in KINDS:
        m.kind=value
    else:
        raise ValueError("Неизвестное поле.")
    m.version+=1
    await db.commit()
    return m


async def test_copy(db,bot,uid,mid,ver):
    m=await get(db,uid,mid,ver)
    if m.state!="draft":
        raise ValueError("Открой черновик.")
    await db.commit()
    await deliver(bot,m,uid,preview=True)
    row=await get(db,uid,mid,ver,True)
    row.previewed=ver
    await db.commit()
    return row


def ready(m):
    if m.state!="draft" or m.previewed!=m.version:
        raise ValueError("Сначала отправь тест себе с текущими условиями.")
    if m.planned and m.planned<=utcnow():
        raise ValueError("Выбранное время уже прошло. Укажи новое или выбери отправку сейчас.")


async def schedule(db,uid,mid,ver,expected):
    m=await get(db,uid,mid,ver,True)
    ready(m)
    ids,digest=await fingerprint(db,m)
    if not ids:
        raise ValueError("Нет получателей с такими настройками.")
    if digest!=expected:
        raise ValueError("Состав аудитории изменился. Проверь число получателей и подтверди снова.")
    m.total=len(ids)
    m.state="queued"
    m.due=m.planned or utcnow()
    m.version+=1
    await db.flush()
    for i in range(0,len(ids),500):
        await db.execute(insert(Delivery),[dict(mail_id=mid,telegram_id=target) for target in ids[i:i+500]])
    await db.commit()
    return m


async def control(db,uid,mid,ver,action):
    m=await get(db,uid,mid,ver,True)
    if action=="pause" and m.state=="queued":
        m.state="paused"
    elif action=="resume" and m.state=="paused":
        m.state="queued"
        m.due=max(m.due or utcnow(),utcnow())
        m.errors=0
        m.note=""
    elif action=="stop" and m.state in ("queued","paused"):
        m.state="stopped"
        m.finished=utcnow()
    elif action=="delete" and m.state=="draft":
        m.state="deleted"
        m.body="{}"
        m.link=""
    else:
        raise ValueError("Действие больше недоступно.")
    m.version+=1
    await db.commit()
    return m


async def progress(db,m):
    counts=dict((await db.execute(select(Delivery.state,func.count()).where(
        Delivery.mail_id==m.id).group_by(Delivery.state))).all())
    receipts = ("sent","deleting","removed","absent","expired","no_id","del_failed")
    sent = sum(counts.get(k,0) for k in receipts)
    rows=[f"Получателей — <b>{m.total}</b>",f"📨 Принято Telegram — {sent}",
          f"🚫 Бот недоступен — {counts.get('blocked',0)}",f"🔕 Пропущено — {counts.get('skip',0)}",
          f"⚠️ Ошибок — {counts.get('failed',0)}",f"❔ Без подтверждения — {counts.get('unknown',0)}"]
    if m.state!="done":
        rows.append(f"Не отправлено — {counts.get('waiting',0)} · в работе — {counts.get('sending',0)}")
    if m.state in ("recalling","recalled"):
        rows.extend(["", f"🗑 Удалено — {counts.get('removed',0)}",
                     f"Уже отсутствует — {counts.get('absent',0)}",
                     f"Прошло 48 часов — {counts.get('expired',0)}",
                     f"Нет номера сообщения — {counts.get('no_id',0)}",
                     f"Не удалось удалить — {counts.get('del_failed',0)}"])
        if m.state=="recalling":
            rows.append(f"Осталось проверить — {counts.get('sent',0)+counts.get('deleting',0)}")
        if counts.get("unknown"):
            rows.append("Для отправок без подтверждения нет номера сообщения.")
    if m.note:
        rows.append(escape(m.note))
    return "\n".join(rows)
