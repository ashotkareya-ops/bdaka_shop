"""Private, revision-checked mobile promotion console for /admin."""
from datetime import timedelta
from html import escape
import secrets
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from bot.handlers.balance import clear_pending_input
from config.settings import settings
from services import promotions as svc
from services.promotions import (Promo, Offer, Change, STATES, AUDIENCES, METHODS, ZERO,
                                 rate, money, status, schedule, msk, methods, owner)
from utils.timeutil import utcnow

router = Router()
PAGE=7
HOME=("🎁 Все акции","home")
HELP=("📖 Как это работает","help")
FIELDS={"duration":"Период","name":"Название","mode":"Вид бонуса","value":"Размер бонуса","audience":"Для кого",
        "minimum":"Сумма от","cap":"Потолок бонуса","budget":"Общий бюджет",
        "per_user":"Раз на человека","methods":"Способы оплаты","starts":"Начало","ends":"Окончание"}
READ={"home","list","card","help","stats","log","preview","test"}


class PromoInput(StatesGroup):
    value=State()


def private(message, uid):
    return bool(message and message.chat.type=="private" and message.chat.id==uid and uid in settings.admins)


def kb(*rows):
    data=[]
    for row in rows:
        if not row:
            continue
        if isinstance(row[0],str):
            row=[row]
        data.append([InlineKeyboardButton(text=text,callback_data=code if code=="admin:home" else "pr:"+code)
                     for text,code in row])
    return InlineKeyboardMarkup(inline_keyboard=data)


async def show(message,text,buttons,*,edit=True):
    if edit:
        try:
            return await message.edit_text(text,reply_markup=buttons)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    return await message.answer(text,reply_markup=buttons)


def back(pid):
    return ("⬅️ Карточка",f"card:{pid}")


async def listing(db,uid,group="work",page=0):
    if group not in ("work","archive") or not 0<=page<=100000:
        raise ValueError("Открой список заново.")
    archive=group=="archive"
    q=select(Promo).where(Promo.status=="closed" if archive else Promo.status!="closed")
    rows=(await db.scalars(q.order_by(Promo.id.desc()).offset(page*PAGE).limit(PAGE+1))).all()
    if page and not rows:
        return await listing(db,uid,group,0)
    totals=await svc.metrics(db,[p.id for p in rows[:PAGE]])
    buttons=[]
    if owner(uid) and not archive:
        buttons.append(("➕ Создать акцию","new"))
    for p in rows[:PAGE]:
        t=totals.get(p.id,ZERO)
        tag=STATES[status(p,t)].split()[0]
        buttons.append((f"{tag} #{p.id} · +{rate(p)} · {p.name[:26]}",f"card:{p.id}"))
    arrows=[]
    if page:
        arrows.append(("← Назад",f"list:{group}:{page-1}"))
    if len(rows)>PAGE:
        arrows.append(("Далее →",f"list:{group}:{page+1}"))
    buttons.extend([arrows,HOME if archive else ("🗄 Архив","list:archive:0"),
                    HELP,("⬅️ В админку","admin:home")])
    text="🗄 <b>Архив акций</b>" if archive else "🎁 <b>Акции на пополнение</b>"
    if rows:
        text+="\n\nОткрой карточку, чтобы увидеть условия и результаты."
    else:
        text+="\n\nЗдесь пока нет акций."
    if not archive:
        text+="\n\n🟢 Работает · 📅 По расписанию · 📝 Черновик\n⏸ Пауза · ⌛ Истекла · 🏁 Бюджет исчерпан"
        text+="\n\nНа один платёж действует один самый выгодный бонус. Все даты по Москве."
    if not owner(uid):
        text+="\n\nДоступ для просмотра. Условия меняет владелец."
    return text,kb(*buttons)


def new_view():
    labels={"first":"🎁 +10% за первое пополнение","loyal":"🔁 +5% со второго, от 500 ₽",
            "gift":"💵 +75 ₽ один раз, от 500 ₽","week":"🗓 +7% на неделю, от 1 000 ₽"}
    return ("➕ <b>Новая акция</b>\n\nВыбери отправную точку. Все параметры можно изменить. "
            "Черновик хранится в базе и не виден покупателям до подтверждения запуска.",
            kb(*[(title,f"mk:{key}:{secrets.token_hex(5)}") for key,title in labels.items()],HOME))


def conditions(p,t):
    per="без ограничений" if not p.per_user else str(p.per_user)
    limit=money(p.cap) if p.cap else "без потолка"
    budget=money(p.budget) if p.budget else "без лимита"
    return (f"{STATES[status(p,t)]} · <b>#{p.id} {escape(p.name)}</b>\n\n"
            f"Бонус <b>+{rate(p)}</b> · {AUDIENCES[p.audience].lower()}\n"
            f"Пополнение от {money(p.minimum) if p.minimum else 'минимума способа оплаты'}\n"
            + (f"За платёж — {limit}\n" if p.mode=="percent" else "")
            + f"На человека — {per}\n{methods(p.methods)}\n"
              f"🗓 {schedule(p)} · МСК\n\n"
              f"Бюджет — {budget}\nВыдано {money(t[3])} · в резерве {money(t[4])}"
            + (f"\nСвободно <b>{money(max(0,p.budget-t[3]-t[4]))}</b>" if p.budget else ""))


def card(p,t,uid,notice=""):
    text=(notice+"\n\n" if notice else "")+conditions(p,t)
    text+=f"\nНачислений {t[0]} · покупателей {t[1]}"
    if p.audience=="first":
        text+="\n\nПервое пополнение учитывается за всё время, даже если его сумма ниже порога или способ не подходит."
    rows=[]
    action=lambda task:f"ask:{p.id}:{p.version}:{task}"
    if owner(uid):
        if p.status in ("draft","paused"):
            rows.append(("✏️ Настроить условия",f"edit:{p.id}"))
            rows.append(("▶️ Запустить" if p.status=="draft" else "▶️ Возобновить",action("live")))
        if p.status=="live":
            rows.append(("⏸ Пауза и редактирование",action("pause")))
        if p.status=="paused" and t[5]:
            text+="\nУсловия можно изменить после окончания резервов. Уже выставленные счета защищены до 30 минут."
    rows.append([("👁 Проверить",f"preview:{p.id}"),("📊 Итоги",f"stats:{p.id}")])
    if owner(uid):
        row=[("📋 Копия",action("copy"))]
        if p.status!="closed":
            row.append(("🗄 Завершить",action("close")))
        rows.append(row)
    rows.extend([("🕘 Журнал",f"log:{p.id}"),HOME])
    return text,kb(*rows)


def edit_view(p,t,notice=""):
    if p.status not in ("draft","paused") or t[5]:
        raise ValueError("Редактировать можно черновик или акцию на паузе без действующих резервов.")
    def b(field,title):
        return (title,f"f:{p.id}:{p.version}:{field}")
    rows=[b("name","🏷 Название для админки"),b("audience","👥 "+AUDIENCES[p.audience]),
          [b("mode","₽ или %"),b("value","🎁 +"+rate(p))],
          b("minimum","💳 От "+money(p.minimum) if p.minimum else "💳 С любой суммы")]
    if p.mode=="percent":
        rows.append(b("cap","⬆️ Максимум "+money(p.cap) if p.cap else "⬆️ Без потолка за платёж"))
    if p.audience in ("all","repeat"):
        rows.append(b("per_user","👤 На человека · "+(str(p.per_user) if p.per_user else "без лимита")))
    rows.extend([b("budget","💰 Бюджет · "+(money(p.budget) if p.budget else "без лимита")),
                 b("methods","🏦 Способы оплаты"),[b("starts","📅 Начало"),b("ends","🏁 Срок")],
                 ("👁 Предпросмотр и расчёт",f"preview:{p.id}"),("✅ К карточке и запуску",f"card:{p.id}")])
    return ((notice+"\n\n" if notice else "")+conditions(p,t)
            +"\n\nИзменения сохраняются сразу. Для публикации открой карточку и подтверди запуск.",kb(*rows))


async def prompt(state,p,field):
    if (field not in FIELDS or field=="duration") and field!="test":
        raise ValueError("Неизвестный параметр.")
    if field=="per_user" and p.audience in ("first","once"):
        raise ValueError("В этом варианте бонус выдаётся только один раз.")
    choices=[]
    def btn(title,v,f=field):
        return (title,f"set:{p.id}:{p.version}:{f}:{v}")
    input_needed=field not in ("audience","mode","methods")
    if field=="audience":
        help_text=("Первое — только первый успешный платёж в кошелёк за всё время.\n"
                   "Один раз — первое подходящее пополнение, выигравшее эту акцию.\n"
                   "Со второго — для тех, кто уже пополнял. Любое — включая первое.\n"
                   "Смена аудитории сбросит лимит на человека. История сохранится.")
        choices=[btn(("✓ " if p.audience==k else "")+v,k) for k,v in AUDIENCES.items()]
    elif field=="mode":
        help_text="При смене типа зададим начальную величину и снимем потолок. Для фиксированного бонуса порог будет не ниже подарка."
        choices=[btn("Процент · 10%","percent"),btn("Рубли · 75 ₽","fixed")]
    elif field=="methods":
        help_text="Включи нужные способы. Должен остаться хотя бы один. Кнопки магазина зависят и от настроек самих платежей."
        choices=[btn(("✅ " if p.methods & bit else "◻️ ")+label,str(p.methods^bit)) for bit,label in METHODS.values()]
        choices.append(btn("Все способы","7"))
    elif field in ("starts","ends"):
        help_text="Введи дату и время по Москве, например <code>"+msk(utcnow()+timedelta(days=2))+"</code>."
        if field=="starts":
            choices=[btn("Сразу после запуска","none")]
        else:
            help_text+="\nПериод считается с запуска либо с запланированного начала. Пауза не продлевает срок."
            choices=[[btn("24 часа","24","duration"),btn("48 часов","48","duration")],
                     [btn("3 дня","72","duration"),btn("7 дней","168","duration"),btn("30 дней","720","duration")],
                     btn("Без окончания","none")]
    elif field=="name":
        help_text="Отправь название одной строкой до 40 символов. Его видно только в админке."
    elif field=="test":
        help_text="Введи сумму в рублях. Расчёт не создаёт платёж и не расходует бюджет."
    else:
        percent=field=="value" and p.mode=="percent"
        fixed=field=="value" and not percent
        help_text=("Процент от 0,01 до 100. Например, <code>7,5</code>." if percent else
                   "Сколько рублей добавить? Минимум пополнения автоматически поднимется до суммы бонуса, если он меньше." if fixed else
                   "Сколько раз один человек сможет получить этот бонус? 0 снимает ограничение." if field=="per_user" else
                   "Сумма всех выдаваемых бонусов за всю акцию. Учитываются уже выданные рубли. 0 снимает лимит." if field=="budget" else
                   "Максимум бонуса в рублях за один платёж. 0 снимает потолок." if field=="cap" else
                   "Введи минимальное пополнение в рублях. 0 оставляет минимум способа оплаты.")
        options=([5,10,15] if percent else [50,75,100] if fixed else [1,2,3] if field=="per_user" else
                 [1000,3000,5000] if field=="budget" else [50,100,200] if field=="cap" else [200,500,1000])
        suffix="%" if percent else "" if field=="per_user" else " ₽"
        choices=[[btn(str(v)+suffix,str(v)) for v in options]]
        if field!="value":
            choices.append(btn("Снять ограничение","0"))
        help_text+="\nВыбери кнопку или отправь своё число."
    if input_needed:
        await state.set_state(PromoInput.value)
        await state.set_data(dict(pid=p.id,version=p.version,field=field))
    title=FIELDS.get(field,"Калькулятор")
    choices.append(back(p.id) if field=="test" else ("⬅️ К настройкам",f"edit:{p.id}"))
    return f"<b>#{p.id} · {title}</b>\n\n{help_text}",kb(*choices)


def parse(field,s):
    if field=="name":
        return s.strip()
    if field in ("audience","mode"):
        return s
    if field in ("starts","ends"):
        if s=="none":
            return None
        dt=svc.moment(s)
        if dt<=utcnow():
            raise ValueError("Выбери будущее время по Москве.")
        return dt
    return svc.number(s,integer=field in ("per_user","duration","methods"))


def preview(p,t,cents=None):
    if cents is None:
        cents=max(p.minimum,50000)
    if cents<=0:
        raise ValueError("Для расчёта нужна положительная сумма.")
    amount=svc.reward(p,cents)
    valid=""
    try:
        svc.validate(p,publish=True,totals=t)
    except ValueError as exc:
        valid=f"\n⚠️ {escape(str(exc))}"
    reason=""
    if cents<p.minimum:
        reason="Ниже порога."
    elif p.budget and amount>p.budget-t[3]-t[4]:
        amount=0
        reason="Не хватает свободного бюджета."
    text=(f"👁 <b>Предпросмотр #{p.id}</b>\nДля подходящего покупателя после запуска\n\n"
          f"{svc.display(p)}\n\n💳 Пополнение {money(cents)}\n🎁 Бонус {money(amount)}\n"
          f"На баланс <b>{money(cents+amount)}</b>\n{reason}{valid}\n"
          "Здесь расчёт одной акции. При оплате сработает самое выгодное из подходящих предложений.")
    return text,kb(("🧮 Своя сумма",f"test:{p.id}"),back(p.id),HOME)


def confirm(p,t,task):
    if task=="live":
        svc.validate(p,publish=True,totals=t)
        title="Запустить акцию?"
        action="✅ Подтвердить запуск"
        sample=max(50000,p.minimum)
        extra=svc.reward(p,sample)
        detail=("Новые счета будут получать лучший из доступных бонусов. "
                f"Пример без других акций · {money(sample)} → {money(sample+extra)}.")
        if p.budget and extra>p.budget-t[3]-t[4]:
            detail="При нехватке остатка бюджета бонус по акции не применяется."
        if not p.budget:
            detail+="\n⚠️ Общий бюджет не ограничен."
        if p.audience=="first":
            detail+="\nЕсли первое пополнение не подошло, следующее уже не будет первым."
        if p.audience in ("repeat","all") and not p.per_user:
            detail+="\n⚠️ Лимита на человека нет."
    elif task=="copy":
        title="Сделать копию?"
        action="📋 Создать черновик"
        detail="Скопируем условия без дат. У новой акции будет свой бюджет и свои лимиты. Первое пополнение по-прежнему одно за всё время."
    elif task in ("pause","close"):
        title="Поставить на паузу?" if task=="pause" else "Завершить акцию?"
        action="⏸ Приостановить" if task=="pause" else "🗄 Завершить и убрать в архив"
        detail=("Новые счета перестанут получать эту акцию. Действующие резервы сохранятся до указанного покупателю времени. "
                "Уже начисленные рубли остаются на балансе.")
        if task=="close":
            detail+="\nОбратно включить архивную акцию нельзя. Можно будет создать её копию."
    else:
        raise ValueError("Неизвестное действие.")
    token=secrets.token_hex(5)
    return (f"<b>{title}</b>\n\n{conditions(p,t)}\n\n{detail}",
            kb((action,f"ok:{p.id}:{p.version}:{task}:{token}"),("Отмена",f"card:{p.id}")))


async def stats(db,p,t):
    count,buyers,principal,paid,held,reservations=t
    average=(principal+count//2)//count if count else 0
    share=100*paid/principal if principal else 0
    text=(f"📊 <b>#{p.id} · {escape(p.name)}</b>\n\n"
          f"Пополнений с бонусом — <b>{count}</b>\nПокупателей — {buyers}\n"
          f"Поступило за эти пополнения — <b>{money(principal)}</b>\n"
          f"Среднее пополнение — {money(average)}\nБонусов выдано — <b>{money(paid)}</b> ({share:.2f}%)\n"
          f"Зачислено с бонусами — {money(principal+paid)}\n"
          f"В резерве — {money(held)} · счетов {reservations}")
    if p.budget:
        text+=f"\nСвободно — {money(max(0,p.budget-held-paid))} из {money(p.budget)}"
    last=(await db.scalars(select(Offer).where(Offer.promo_id==p.id,Offer.awarded>0)
                          .order_by(Offer.settled.desc(),Offer.payment_id.desc()).limit(5))).all()
    if last:
        text+="\n\n<b>Последние начисления · МСК</b>"
        for item in last:
            text+=f"\n#{item.payment_id} · {msk(item.settled)} · {money(item.principal)} + {money(item.awarded)}"
    text+="\n\nЗа всё время этой акции с установки раздела. Указаны суммы при зачислении, без вычета комиссий и последующих возвратов."
    return text,kb(("🔄 Обновить",f"stats:{p.id}"),back(p.id),HOME)


async def history(db,p):
    rows=(await db.scalars(select(Change).where(Change.promo_id==p.id)
                          .order_by(Change.version.desc()).limit(12))).all()
    text=f"🕘 <b>Действия по акции #{p.id}</b>\nДо 12 последних изменений · МСК\n"
    if not rows:
        text+="\nНачальная акция создана при установке."
    for row in rows:
        label=row.note
        if " · " in label:
            field,details=label.split(" · ",1)
            label=FIELDS.get(field,field)+" · "+details
        text+=f"\n{msk(row.at)} · <code>{row.actor}</code>\n{escape(label)}\n"
    return text,kb(back(p.id),HOME)


HELP_TEXT="""🎁 <b>Как работают акции</b>

1. Выбери шаблон, укажи условия, проверь расчёт и подтверди запуск. Даты по Москве, окончание исключается. Начало и окончание срабатывают автоматически, без фонового опроса базы.

2. Считаются подтверждённые пополнения кошелька. Оплата заказа напрямую и ручное начисление администратором сюда не входят. Первое пополнение определяется за всю историю пользователя. Для бонуса один раз от нужной суммы выбери «Один раз за акцию».

3. Бот выбирает один самый большой бонус в рублях. При равенстве приоритет у акции с ближайшим окончанием, затем у более раннего номера. Бонус округляется до копейки. После начисления рубли не сгорают.

4. Счёт закрепляет выбранные условия и резервирует бюджет на 30 минут или до окончания акции. Личные лимиты проверяются по порядку подтверждения. Неоплаченный резерв освобождается по сроку или отмене. После срока бонус возможен, если условия не менялись и бюджет ещё есть.

5. Для изменения работающей акции нажми «Пауза» и дождись окончания резервов. Лимиты и статистика при изменении сохраняются. Архив окончательный, а копия создаёт самостоятельную акцию."""


async def panel(db,state,uid,data):
    if not data.startswith("pr:") or len(data)>64:
        raise ValueError("Неизвестная кнопка.")
    bits=data.split(":")
    cmd=bits[1]
    args=bits[2:]
    if uid not in settings.admins or (cmd not in READ and not owner(uid)):
        raise PermissionError()
    await state.clear()
    clear_pending_input(uid)
    if cmd=="home":
        return await listing(db,uid)
    if cmd=="list":
        return await listing(db,uid,args[0],int(args[1]))
    if cmd=="help":
        return HELP_TEXT,kb(HOME)
    if cmd=="new":
        return new_view()
    if cmd=="mk":
        p=await svc.create(db,uid,args[0],token=args[1])
        return edit_view(p,ZERO,"📝 Черновик сохранён.") if p.status=="draft" else card(p,ZERO,uid)
    pid=int(args[0])
    if not 0<pid<2**31:
        raise ValueError("Неизвестная акция.")
    p=await svc.fetch(db,pid)
    t=(await svc.metrics(db,[pid])).get(pid,ZERO)
    if cmd=="card":
        return card(p,t,uid)
    if cmd=="edit":
        return edit_view(p,t)
    if cmd=="preview":
        return preview(p,t)
    if cmd=="stats":
        return await stats(db,p,t)
    if cmd=="log":
        return await history(db,p)
    if cmd=="test":
        return await prompt(state,p,"test")
    version=int(args[1])
    svc.check_version(p,version)
    field=args[2]
    if cmd=="ask":
        return confirm(p,t,field)
    if cmd=="ok":
        if field=="copy":
            copied=await svc.create(db,uid,"",source=p.id,token=args[3])
            return edit_view(copied,ZERO,"📋 Копия сохранена. Проверь даты и бюджет.")
        if field not in ("live","pause","close"):
            raise ValueError("Неизвестная команда.")
        p=await svc.change(db,uid,pid,version,field)
        return card(p,t,uid,"✅ Изменения сохранены.")
    if cmd=="f":
        edit_view(p,t)
        return await prompt(state,p,field)
    if cmd=="set":
        if field not in {"mode","audience","methods","minimum","value","cap","budget","per_user","duration","starts","ends"}:
            raise ValueError("Недопустимый параметр.")
        value=parse(field,args[3])
        if field=="methods" and value==0:
            raise ValueError("Оставь хотя бы один способ оплаты.")
        if field in ("mode","audience") and value==getattr(p,field):
            return edit_view(p,t)
        p=await svc.change(db,uid,pid,version,"edit",field,value)
        if field=="methods":
            return await prompt(state,p,field)
        return edit_view(p,t,"✅ Условия сохранены.")
    raise ValueError("Кнопка устарела.")


@router.message(Command("promos"),F.chat.type=="private")
async def open_promotions(message:Message,session,state:FSMContext):
    uid=message.from_user.id
    if not private(message,uid):
        return
    await state.clear()
    clear_pending_input(uid)
    await show(message,*await listing(session,uid),edit=False)


@router.callback_query(F.data.startswith("pr:"))
async def handle(callback:CallbackQuery,session,state:FSMContext):
    uid=callback.from_user.id
    if not private(callback.message,uid):
        await callback.answer("Нет доступа",show_alert=True)
        return
    try:
        text,buttons=await panel(session,state,uid,callback.data)
    except PermissionError:
        await session.rollback()
        await callback.answer("Условия акций меняет владелец магазина.",show_alert=True)
        return
    except (ValueError,IndexError,KeyError,IntegrityError,StaleDataError,OverflowError) as exc:
        await session.rollback()
        reason=str(exc) if isinstance(exc,ValueError) and str(exc)[:1].isupper() else "Открой акции заново через /promos."
        await callback.answer(reason[:190],show_alert=True)
        return
    await callback.answer()
    await show(callback.message,text,buttons)


@router.message(PromoInput.value,Command("cancel"),F.chat.type=="private")
async def cancel(message:Message,session,state:FSMContext):
    await state.clear()
    if private(message,message.from_user.id):
        await show(message,*await listing(session,message.from_user.id),edit=False)


@router.message(PromoInput.value,F.chat.type=="private",F.text,~F.text.startswith("/"),~F.successful_payment)
async def typed(message:Message,session,state:FSMContext):
    uid=message.from_user.id
    data=await state.get_data()
    field=data.get("field")
    if not private(message,uid) or (field!="test" and not owner(uid)) or not data.get("pid"):
        await state.clear()
        return
    pid=data["pid"]
    try:
        value=parse(field,message.text)
        p=await svc.fetch(session,pid)
        svc.check_version(p,data["version"])
        t=(await svc.metrics(session,[pid])).get(pid,ZERO)
        if field=="test":
            view=preview(p,t,value)
        else:
            p=await svc.change(session,uid,pid,p.version,"edit",field,value)
            view=edit_view(p,t,"✅ Условия сохранены.")
    except (ValueError,IntegrityError,StaleDataError,PermissionError) as exc:
        await session.rollback()
        reason=str(exc) if isinstance(exc,ValueError) else "Открой карточку заново."
        await message.answer(escape(reason),reply_markup=kb(back(pid),HOME))
        return
    await state.clear()
    await show(message,*view,edit=False)
