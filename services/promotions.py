"""Top-up promotion rules. All timestamps here are naive UTC, the UI uses Moscow time.
Lock order: payment, wallet, then campaigns in id order. No network calls under these locks.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape
import re
import secrets

from sqlalchemy import select, func, or_, case, distinct
from config.settings import settings
from database.models import Payment, Transaction, TopupPromotion as Promo, TopupOffer as Offer, PromotionChange as Change
from utils.timeutil import utcnow

MSK = timedelta(hours=3)
HOLD = timedelta(minutes=30)
AUDIENCES = {"first":"Первое пополнение", "once":"Один раз за акцию",
             "repeat":"Со второго пополнения", "all":"Любое пополнение"}
METHODS = {"platega":(1,"СБП / Platega"), "cryptobot":(2,"Crypto Bot"),
           "telegram_stars":(4,"Telegram Stars")}
STATES = {"draft":"📝 Черновик", "paused":"⏸ Пауза", "live":"🟢 Активна",
          "later":"📅 Запланирована", "ended":"⌛ Срок истёк", "closed":"🗄 В архиве",
          "spent":"🏁 Бюджет исчерпан"}
TEMPLATES = {
    "first":("Первое пополнение","first","percent",1000,0,0,1),
    "loyal":("Для постоянных покупателей","repeat","percent",500,50000,15000,0),
    "gift":("Подарок к пополнению","once","fixed",7500,50000,0,1),
    "week":("Бонус недели","all","percent",700,100000,25000,0),
}
KIND = "FIRST_TOPUP_BONUS"
ADMIN_CREDIT = "Пополнение баланса администратором"
REWARD_KIND = "TOPUP_BONUS"
FIELDS = ("name","audience","mode","value","minimum","cap","budget","per_user","methods",
          "starts","ends","duration")
ZERO = (0,0,0,0,0,0)  # paid, distinct customers, principal, bonuses, holds, hold count


def owner(uid):
    return uid in getattr(settings, "owner_ids", settings.admins)


def money(k, full=False):
    a,b = divmod(int(k),100)
    s = f"{a:,}".replace(",", " ")
    return (s + (f".{b:02d}" if b or full else "") + " ₽")


def rate(p):
    if p.mode == "fixed":
        return money(p.value)
    return f"{p.value // 100}.{p.value % 100:02d}".rstrip("0").rstrip(".") + "%"


def methods(mask):
    return "Все способы" if mask == 7 else ", ".join(label for bit,label in METHODS.values() if bit & mask)


def msk(t):
    return (t + MSK).strftime("%d.%m.%Y %H:%M")


def moment(s):
    try:
        dt = datetime.strptime(s.strip(), "%d.%m.%Y %H:%M") - MSK
        if dt.year > 2100 or dt.year < 2020:
            raise ValueError()
        return dt
    except (ValueError, OverflowError):
        raise ValueError("Укажи дату и время по Москве в формате ДД.ММ.ГГГГ ЧЧ:ММ.") from None


def number(s, *, integer=False):
    raw = s.strip().replace(",",".").replace(" ","").replace("\u00a0","")
    if not re.fullmatch(r"[0-9]{1,9}" + ("" if integer else r"(?:\.[0-9]{1,2})?"), raw):
        raise ValueError("Введи целое число." if integer else "Введи сумму или процент цифрами, до двух знаков после запятой.")
    return int(raw) if integer else int(Decimal(raw)*100)


def reward(p, cents):
    if cents < p.minimum or cents <= 0:
        return 0
    value = p.value if p.mode == "fixed" else (cents * p.value + 5000) // 10000
    return min(value, p.cap) if p.cap else value


def schedule(p):
    start = msk(p.starts) if p.starts else "с запуска"
    end = msk(p.ends) if p.ends else (f"{p.duration} ч с запуска" if p.duration else "без окончания")
    return f"{start} · {end}"


def status(p, totals=ZERO, now=None):
    now = now or utcnow()
    if p.status in ("draft","closed"):
        return p.status
    if p.ends and p.ends <= now:
        return "ended"
    if p.status == "paused":
        return "paused"
    if p.starts and p.starts > now:
        return "later"
    if p.budget and p.budget - totals[3] < max(1,reward(p,p.minimum or 1)):
        return "spent"
    return "live"


def allowed(p, first, used):
    if p.audience == "first" and not first:
        return False
    if p.audience == "repeat" and first:
        return False
    return not p.per_user or used < p.per_user


def validate(p, *, publish=False, totals=ZERO, now=None):
    now = now or utcnow()
    if p.audience not in AUDIENCES or p.mode not in ("fixed","percent") or not 1 <= p.methods <= 7:
        raise ValueError("Проверь тип, аудиторию и способы оплаты.")
    if not p.name.strip() or len(p.name)>40 or any(not x.isprintable() for x in p.name):
        raise ValueError("Название должно занимать одну строку от 1 до 40 символов.")
    if not 0 < p.value <= (10000 if p.mode=="percent" else 99999999999):
        raise ValueError("Допустимый процент от 0,01 до 100. Фиксированный бонус должен быть больше нуля.")
    if not 0 <= p.per_user <= 999999 or (p.audience in ("once","first") and p.per_user != 1):
        raise ValueError("Проверь число начислений на человека.")
    if any(not 0 <= k <= 99999999999 for k in (p.minimum,p.cap,p.budget)):
        raise ValueError("Неверная сумма в рублях.")
    if p.mode=="fixed" and p.cap:
        raise ValueError("Фиксированная сумма уже задаёт предел.")
    if p.duration not in (0,24,48,72,168,336,720) or (p.ends and p.duration):
        raise ValueError("Проверь срок действия.")
    if p.ends and p.starts and p.ends <= p.starts:
        raise ValueError("Дата окончания должна быть позже начала.")
    if not publish:
        return
    if p.ends and p.ends <= now:
        raise ValueError("Дата окончания прошла. Измени её перед запуском.")
    if p.mode=="fixed" and p.value > p.minimum:
        raise ValueError("Установи минимальное пополнение не меньше фиксированного бонуса.")
    if p.budget and p.budget - totals[3] - totals[4] < max(1, reward(p, p.minimum or 1)):
        raise ValueError("Бюджета недостаточно даже для одного бонуса. Увеличь бюджет с учётом уже выданного.")


async def first_eligible(db, uid, skip_payment=None):
    if uid is None:
        return False
    paid = select(Payment.id).where(
        Payment.user_id==uid, Payment.order_id.is_(None), Payment.amount>0,
        Payment.provider.not_in(("manual","admin","balance")),
        or_(Payment.status=="CONFIRMED",Payment.confirmed_at.is_not(None)))
    if skip_payment is not None:
        paid = paid.where(Payment.id!=skip_payment)
    ledger = select(Transaction.id).where(Transaction.user_id==uid, Transaction.amount>0,
        or_(Transaction.type.in_((KIND,REWARD_KIND)),
            (Transaction.type=="TOPUP") & (func.coalesce(Transaction.description,"")!=ADMIN_CREDIT)))
    return not await db.scalar(select(or_(paid.exists(),ledger.exists())))


def held(now):
    # Unknown intermediate provider states must not silently release a reservation.
    return (Offer.settled.is_(None) & (Offer.until>now) & Payment.confirmed_at.is_(None) &
            Payment.status.not_in(("CANCELLED","CANCELED","FAILED","EXPIRED","DECLINED","REJECTED",
                                   "CHARGEBACK","CHARGEBACKED","DISPUTED","PARTIALLY_REFUNDED")))


async def metrics(db, ids, now=None, skip=None):
    if not ids:
        return {}
    holding = held(now or utcnow())
    paid = Offer.awarded>0
    stmt = select(Offer.promo_id, func.count(case((paid,1))),
        func.count(distinct(case((paid, Offer.user_id)))),
        func.sum(case((paid, Offer.principal),else_=0)),func.sum(Offer.awarded),
        func.sum(case((holding,Offer.offered),else_=0)),func.count(case((holding,1)))).join(
            Payment,Payment.id==Offer.payment_id).where(Offer.promo_id.in_(ids))
    if skip is not None:
        stmt = stmt.where(Offer.payment_id!=skip)
    return {r[0]:tuple(int(x or 0) for x in r[1:]) for r in (await db.execute(stmt.group_by(Offer.promo_id)))}


async def fetch(db, pid, *, lock=False):
    row = await db.get(Promo, pid, with_for_update=lock, populate_existing=True)
    if not row:
        raise ValueError("Акция не найдена. Вернись в список.")
    return row


def human(p,field,value):
    if field in ("starts","ends"):
        return msk(value) if value else "автоматически"
    if field=="duration":
        return f"{value} ч" if value else "без окончания"
    if field=="mode":
        return "процент" if value=="percent" else "рубли"
    if field=="audience":
        return AUDIENCES.get(value,"—")
    if field=="value" and p.mode=="percent":
        return f"{value/100:g}%"
    if field=="methods":
        return methods(value)
    if field in ("minimum","cap","budget","value"):
        return money(value) if value else "без лимита"
    return str(value)


def note(db,p,actor,text):
    db.add(Change(promo_id=p.id,actor=actor,version=p.version,note=text[:240]))


async def create(db, actor, template, *, source=None, token=None):
    if not owner(actor):
        raise PermissionError()
    if source:
        parent = await fetch(db,source)
        fields = {k:getattr(parent,k) for k in FIELDS}
        fields.update(name=("Копия · "+parent.name)[:40], starts=None, ends=None, duration=0)
        text = f"Создана копия #{source}. Лимиты отсчитываются заново."
    else:
        if template not in TEMPLATES:
            raise ValueError("Шаблон не найден.")
        name,audience,mode,value,minimum,cap,per = TEMPLATES[template]
        fields = dict(name=name,audience=audience,mode=mode,value=value,minimum=minimum,cap=cap,
                      per_user=per,duration=168 if template=="week" else 0)
        text = "Создан черновик"
    key = f"d{actor}-{token}" if token else secrets.token_hex(14)
    existing = await db.scalar(select(Promo).where(Promo.key==key))
    if existing:
        return existing
    p=Promo(**fields,author=actor,key=key,status="draft")
    db.add(p)
    await db.flush()
    note(db,p,actor,text)
    await db.commit()
    return p


def check_version(p,version):
    if p.version != version:
        raise ValueError("Условия уже менялись. Открой актуальную карточку.")


async def change(db, actor, pid, version, action, field=None, value=None):
    if not owner(actor):
        raise PermissionError()
    p=await fetch(db,pid,lock=True)
    check_version(p,version)
    now=utcnow()
    total=(await metrics(db,[pid],now)).get(pid,ZERO)
    if action=="edit":
        if p.status not in ("draft","paused"):
            raise ValueError("Для редактирования сначала поставь акцию на паузу.")
        if total[5]:
            raise ValueError("Ещё есть счета с резервом. Дождись окончания резерва или создай копию.")
        if field not in FIELDS:
            raise ValueError("Неизвестный параметр.")
        before=getattr(p,field)
        setattr(p,field,value)
        if field=="audience":
            p.per_user=1 if value in ("first","once") else 0
        if field=="mode":
            p.cap=0
            p.value=1000 if value=="percent" else 7500
            if value=="fixed":
                p.minimum=max(p.minimum,p.value)
        if field=="value" and p.mode=="fixed":
            p.minimum=max(p.minimum,p.value)
        if field=="duration":
            p.ends=None
        if field=="ends":
            p.duration=0
        if p.budget and p.budget<total[3]:
            raise ValueError("Бюджет меньше уже начисленной суммы.")
        validate(p)
        text=f"{field} · {human(p,field,before)} → {human(p,field,value)}"
    elif action=="live" and p.status in ("draft","paused"):
        if p.duration:
            p.ends=max(p.starts or now, now)+timedelta(hours=p.duration)
            p.duration=0
        validate(p,publish=True,totals=total,now=now)
        p.status="live"
        text="Запуск" if not p.starts or p.starts<=now else "Запуск по расписанию"
    elif action=="pause" and p.status=="live":
        p.status="paused"
        text="Пауза"
    elif action=="close" and p.status!="closed":
        p.status="closed"
        text="Завершена"
    else:
        raise ValueError("Действие больше недоступно.")
    p.version+=1
    note(db,p,actor,text)
    await db.commit()
    return p


def limits(p):
    items=[]
    if p.minimum:
        items.append("от "+money(p.minimum))
    if p.cap:
        items.append("бонус до "+money(p.cap))
    if p.per_user and p.audience not in ("first","once"):
        items.append(f"до {p.per_user} раз на человека")
    if p.methods!=7:
        items.append(methods(p.methods))
    if p.ends:
        items.append("до "+msk(p.ends)+" МСК")
    if p.budget:
        items.append("пока есть бюджет")
    return " · ".join(items)


def display(p):
    title = AUDIENCES[p.audience]
    detail = limits(p)
    return (f"🎁 <b>+{rate(p)} · {escape(title)}</b>"
            + (f"\n{detail}" if detail else ""))


async def candidates(db, uid, *, lock=False, skip=None, provider=None):
    if not uid:
        return []
    q = select(Promo).where(Promo.status=="live").order_by(Promo.id)
    if lock:
        q=q.with_for_update()
    rows=(await db.scalars(q.execution_options(populate_existing=True))).all()
    now=utcnow()
    rows=[p for p in rows if status(p,now=now)=="live" and
          (not provider or p.methods & METHODS[provider][0])]
    if not rows:
        return []
    if any(p.audience in ("first","repeat") for p in rows):
        first=await first_eligible(db,uid,skip)
        rows=[p for p in rows if allowed(p,first,0)]
    limited=[p.id for p in rows if p.per_user and p.audience!="first"]
    counts={}
    if limited:
        counts=dict((await db.execute(select(Offer.promo_id,func.count()).where(Offer.promo_id.in_(limited),
                 Offer.user_id==uid,Offer.awarded>0).group_by(Offer.promo_id))).all())
    financial=[p.id for p in rows if p.budget]
    totals=await metrics(db,financial,now,skip)
    result=[]
    for p in rows:
        if p.per_user and counts.get(p.id,0)>=p.per_user:
            continue
        t=totals.get(p.id,ZERO)
        left=p.budget-t[3]-t[4] if p.budget else None
        if left is not None and left<max(1,reward(p,p.minimum or 1)):
            continue
        result.append((p,left))
    return result


def best(items, cents):
    # A single reward. If equal, prefer the earliest end, then the oldest campaign.
    choices=[]
    for p,left in items:
        amount=reward(p,cents)
        if amount and (left is None or amount<=left):
            choices.append((p,amount))
    if not choices:
        return None,0
    return min(choices,key=lambda pair:(-pair[1],pair[0].ends or datetime.max,pair[0].id))


async def banner(db,uid):
    items=await candidates(db,uid)
    if not items:
        return ""
    items.sort(key=lambda i:(i[0].minimum, i[0].id))
    lines=[display(p) for p,_ in items[:2]]
    if len(items)>2:
        lines.append(f"Ещё предложений — {len(items)-2}.")
    if len(items)>1:
        lines.append("Для выбранной суммы и способа применим один самый выгодный бонус.")
    else:
        p,left=items[0]
        example=max(50000,p.minimum)
        bonus=reward(p,example)
        if bonus and (left is None or left>=bonus):
            lines.append(f"Например, {money(example)} → {money(example+bonus)} на баланс.")
    if any(p.audience=="first" and (p.minimum or p.methods!=7) for p,_ in items):
        lines.append("Первое пополнение засчитывается даже при сумме ниже порога или другом способе оплаты.")
    lines.append("Бонус в рублях на любые товары, без срока действия.")
    return "\n".join(lines)+"\n\n"


def describe(p,amount,extra,until=None):
    if not p:
        return f"На баланс поступит <b>{money(amount,True)}</b>."
    advertised = ("до " + money(p.cap)) if p.cap and extra==p.cap else ("+"+rate(p))
    text=(f"🎁 {AUDIENCES[p.audience]} · {advertised}\n"
          f"С бонусом: {money(amount,True)} + {money(extra,True)} = <b>{money(amount+extra,True)}</b>.")
    if until:
        text+=f"\nУсловия закреплены до {msk(until)} МСК. Позже — по доступности этой акции."
        if p.audience=="first":
            text+=" Только для первого подтверждённого пополнения."
        elif p.per_user:
            text+=f" Лимит на человека — {p.per_user}. Учитываем в порядке оплаты."
    return text


def reserve_until(p,now):
    return min(now+HOLD,p.ends or datetime.max)


async def issue(db,payment):
    """Call after payment.flush(), before commit and before contacting a provider."""
    if payment.provider not in METHODS or payment.order_id is not None or not payment.id:
        raise ValueError("Expected a flushed wallet invoice")
    amount=int((Decimal(str(payment.amount))*100).to_integral_value(rounding="ROUND_HALF_UP"))
    if amount<=0:
        raise ValueError("Bad top-up")
    options=await candidates(db,payment.user_id,lock=True,provider=payment.provider)
    p,extra=best(options,amount)
    now=utcnow()
    until=reserve_until(p,now) if p else None
    db.add(Offer(payment_id=payment.id,user_id=payment.user_id,principal=amount,
                 promo_id=p.id if p else None,version=p.version if p else 0,
                 offered=extra,until=until))
    text=describe(p,amount,extra,until)
    if not p:
        higher=sorted(r.minimum for r,left in options if r.minimum>amount)
        if higher:
            text+=f"\nДля бонуса выбери пополнение от {money(higher[0])}."
        if any(r.audience=="first" and r.minimum>amount for r,_ in options):
            text+=" Первое пополнение ниже порога тоже засчитывается."
    return text


async def settle(db,payment,cents):
    """The payment and wallet are already locked. Return (bonus kopecks, promo, reason)."""
    uid=payment.user_id
    offer=await db.get(Offer,payment.id,populate_existing=True)
    if not offer:
        # Invoices issued by an older release have no reservation. Only the original
        # first-deposit offer can apply to pre-upgrade invoices, never a later campaign.
        options=await candidates(db,uid,lock=True,skip=payment.id,provider=payment.provider)
        options=[(p,x) for p,x in options if (p.key=="welcome10" and p.version==1) or
                 (payment.created_at and payment.created_at>=p.created)]
        p,extra=best(options,cents)
        offer=Offer(payment_id=payment.id,user_id=uid,principal=cents,promo_id=p.id if p else None,
                    version=p.version if p else 0,offered=extra,until=None)
        db.add(offer)
    elif offer.settled:
        raise ValueError("Offer already settled")
    p=await fetch(db,offer.promo_id,lock=True) if offer.promo_id else None
    now=utcnow()
    reason="none"
    bonus=0
    if offer.user_id!=uid or offer.principal!=cents:
        reason="changed"
    elif p and offer.offered:
        in_time=offer.until and offer.until>now
        reason="paid"
        if not in_time and (status(p,now=now)!="live" or p.version!=offer.version):
            reason="expired"
        elif not (p.methods & METHODS[payment.provider][0]) or reward(p,cents)!=offer.offered:
            reason="changed"
        else:
            first=await first_eligible(db,uid,payment.id) if p.audience in ("first","repeat") else False
            used=0
            if p.per_user and p.audience!="first":
                used=await db.scalar(select(func.count()).select_from(Offer).where(
                    Offer.promo_id==p.id,Offer.user_id==uid,Offer.awarded>0))
            if not allowed(p,first,used):
                reason="limit"
            elif p.budget:
                totals=(await metrics(db,[p.id],now,payment.id)).get(p.id,ZERO)
                if totals[3]+totals[4]+offer.offered>p.budget:
                    reason="budget"
        if reason=="paid":
            bonus=offer.offered
    offer.settled=now
    offer.awarded=bonus
    offer.outcome=reason
    return bonus,p,reason
