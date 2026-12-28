from types import SimpleNamespace as NS
from decimal import Decimal
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import select
from bot.handlers import balance, start, profile
from services import first_topup as reward
from services.payment_service import process_cryptobot_invoice, process_platega_callback
from database.engine import SessionLocal
from database.models import User, Transaction, Payment
from tests.conftest import BUYER_TG, FakeBot, seed_order, confirmed
from utils.timeutil import utcnow


async def ledger(expected):
    async with SessionLocal() as db:
        u = await db.get(User, 1)
        assert u.balance == pytest.approx(expected)
        return [(t.type, t.amount) for t in (await db.scalars(select(Transaction).order_by(Transaction.id))).all()]


async def crypto(rub=450.05):
    async with SessionLocal() as db:
        p = Payment(user_id=1, amount=rub, provider="cryptobot", external_id="123", status="PENDING")
        db.add(p)
        await db.flush()
        p.payload = f"crypto-topup-{p.id}-usd5"
        inv = dict(invoice_id=123, payload=p.payload, status='paid', currency_type='fiat', fiat='USD', amount='5')
        await db.commit()
        return inv


async def test_two_providers_only_first_confirmed_receives_bonus():
    await seed_order(with_order=False, price=500)
    inv = await crypto()
    bot = FakeBot()
    with pytest.raises(ValueError):
        await process_cryptobot_invoice(dict(inv, amount=4), bot)
    with pytest.raises(ValueError):
        await process_platega_callback(confirmed(400), bot)
    assert await ledger(0) == []
    await process_cryptobot_invoice(inv, bot)
    await process_cryptobot_invoice(inv, bot)
    assert await ledger(495.06) == [('TOPUP',450.05), (reward.KIND,45.01)]
    await process_platega_callback(confirmed(500), bot)
    await process_platega_callback(confirmed(500), bot)
    assert await ledger(995.06) == [('TOPUP',450.05), (reward.KIND,45.01), ('TOPUP', 500)]
    assert len(bot.to(BUYER_TG)) == 2
    assert '+45.01' in bot.to(BUYER_TG)[0] and 'Бонус' not in bot.to(BUYER_TG)[1]


async def test_admin_credit_and_previous_order_allow_reward():
    await seed_order(payment_status='CONFIRMED', order_status='COMPLETED')
    async with SessionLocal() as db:
        u = await db.get(User, 1)
        u.balance = 12.35
        db.add(Transaction(user_id=1, type='TOPUP', amount=12.35, description=reward.ADMIN_CREDIT))
        db.add(Payment(user_id=1, amount=20, status='CANCELLED', provider='platega'))
        db.add(Payment(user_id=1, amount=500, provider='platega', external_id='tx-2', payload='topup-3'))
        await db.commit()
        assert await reward.eligible(db, 1)
    bot = FakeBot()
    pay = confirmed(500, id='tx-2')
    await process_platega_callback(pay,bot)
    assert await ledger(562.35) == [('TOPUP',12.35),('TOPUP',500),(reward.KIND,50)]
    assert '550.00' in bot.to(BUYER_TG)[0] and '562.35' in bot.to(BUYER_TG)[0]
    await process_platega_callback(dict(pay, status='CANCELLED'), bot)
    await process_platega_callback(pay,bot)
    assert len(await ledger(562.35)) == 3


@pytest.mark.parametrize('history',['payment','ledger','reversal','bonus'])
async def test_returning_zero_balance_does_not_get_another_bonus(history):
    await seed_order(with_order=False,price=500)
    async with SessionLocal() as db:
        if history in ('payment','reversal'):
            db.add(Payment(user_id=1, amount=100, provider='telegram_stars',
                    status='CONFIRMED' if history=='payment' else 'CHARGEBACKED',
                    confirmed_at=None if history=='payment' else utcnow()))
        else:
            db.add(Transaction(user_id=1, type='TOPUP' if history=='ledger' else reward.KIND, amount=30))
        await db.commit()
        assert not await reward.banner(db,1)
        assert '550' not in await reward.preview(db,1,500)
    bot = FakeBot()
    await process_platega_callback(confirmed(500),bot)
    assert (await ledger(500))[-1] == ('TOPUP',500)
    assert 'Бонус' not in bot.to(BUYER_TG)[0]


async def test_stars_invoice_and_purchase_and_wrong_owner():
    user = NS(id=BUYER_TG,username='shopper',full_name='Buyer')
    m = NS(from_user=user, answer_invoice=AsyncMock(), answer=AsyncMock())
    async with SessionLocal() as db:
        u = await start.ensure_user(db,user)
        assert u.balance==0 and getattr(u,'welcome_credit',0)==0
        assert '10%' in await reward.banner(db,u.id)
        await balance._create_stars_invoice(m,db,BUYER_TG,500)
        invoice = m.answer_invoice.await_args.kwargs
        assert '550.00' in m.answer.await_args.args[0]
        m.successful_payment = NS(invoice_payload=invoice['payload'],currency='XTR',
                                total_amount=invoice['prices'][0].amount, telegram_payment_charge_id='stars_charge')
        user.id = 987
        await balance.receive_successful_stars_payment(m,db)
        await db.rollback()
        assert await ledger(0) == []
        user.id = BUYER_TG
        await balance.receive_successful_stars_payment(m,db)
        assert '+50.00' in m.answer.await_args.args[0]
        await balance.receive_successful_stars_payment(m,db)
        assert 'ранее' in m.answer.await_args.args[0]
        assert not await reward.banner(db,1)
    assert await ledger(550) == [('TOPUP',500),(reward.KIND,50)]


async def test_rollback_allows_next_topup():
    await seed_order(with_order=False,price=10)
    async with SessionLocal() as db:
        p=await db.get(Payment,1)
        await reward.credit(db,p)
        await db.flush()
        await db.rollback()
        assert await reward.eligible(db,1)
    await process_platega_callback(confirmed(10),FakeBot(fail_for={BUYER_TG}))
    assert await ledger(11)==[('TOPUP',10),(reward.KIND,1)]


async def test_start_profile_topup_and_history(monkeypatch):
    from bot.handlers import transactions
    await seed_order(with_order=False,price=500)
    mock=AsyncMock()
    for module in (start,profile,balance,transactions):
        monkeypatch.setattr(module,'send_section',mock)
    m=NS(from_user=NS(id=BUYER_TG,first_name='Test'), bot=FakeBot(), text='/start')
    monkeypatch.setattr(start,'check_subscription',AsyncMock(return_value=(True,[],None,None)))
    for offer in [True,False]:
        async with SessionLocal() as db:
            u=await db.get(User,1)
            await start.start(m,db)
            await profile._send_profile(m,u,db)
            await balance.balance_help(m,db)
            assert all(('10%' in arg.args[2])==offer for arg in mock.await_args_list[-3:])
            if not offer:
                await transactions.transactions_command(m,db)
                assert '+50.00' in mock.await_args.args[2] and '+500.00' in mock.await_args.args[2]
        if offer:
            await process_platega_callback(confirmed(500),m.bot)


def test_decimal():
    assert reward.bonus_for(0.05)==Decimal('0.01')
    assert reward.bonus_for(10000)==Decimal('1000.00')


@pytest.mark.parametrize('route', ['platega','cryptobot'])
async def test_real_invoice_preview_no_change_to_request(monkeypatch, route):
    from payments.providers.platega import PlategaClient
    from payments.providers.cryptobot import CryptoBotClient
    from services import payment_watch
    from services.exchange_rate import set_usd_rub_rate
    await seed_order(payment_status='CANCELLED',with_order=False)
    m = NS(answer=AsyncMock())
    monkeypatch.setattr(payment_watch, 'watch', lambda *args: None)
    async with SessionLocal() as db:
        if route=='platega':
            send = AsyncMock(return_value={'external_id':'pl-1','url':'https://example.com/buy'})
            monkeypatch.setattr(PlategaClient,'create_invoice',send)
            await balance._create_platega_topup(m,db,BUYER_TG,500)
            assert send.await_args.kwargs['amount']==500
        else:
            await set_usd_rub_rate(db,Decimal('100.00'))
            send = AsyncMock(return_value={'invoice_id':120,'pay_url':'https://example.com/buy'})
            monkeypatch.setattr(CryptoBotClient,'create_invoice',send)
            await balance._create_crypto_topup(m,db,BUYER_TG,5)
            assert send.await_args.args[0]==5
        assert '550.00' in m.answer.await_args.args[0]
        assert (await db.get(Payment,2)).amount==500
        assert await reward.eligible(db,1)
    assert await ledger(0)==[]


async def test_registration_gate_has_no_separate_credit(monkeypatch):
    show=AsyncMock()
    monkeypatch.setattr(start, 'check_subscription', AsyncMock(return_value=(True,[],None,None)))
    monkeypatch.setattr(start, 'send_section', show)
    who = NS(id=BUYER_TG, first_name='Foo', full_name='Foo', username='foo')
    c=NS(data='subscription:check', bot=FakeBot(), from_user=who, message=NS(delete=AsyncMock()),answer=AsyncMock())
    async with SessionLocal() as db:
        await start.subscription_check(c,db)
        await start.subscription_check(c,db)
        u=await db.get(User,1)
        assert getattr(u,'welcome_credit',0)==0 and u.balance==0
        assert '10%' in show.await_args.args[2] and '75 ₽' not in show.await_args.args[2]
        assert await reward.eligible(db,1)
        assert len((await db.scalars(select(User))).all())==1
