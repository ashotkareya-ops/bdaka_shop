"""One-time quarantine. Keep the original rows and past publication history."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import DigitalKey, DeliveryIssue, Order, Payment, ShopSetting, Transaction
from services.delivery_data import placeholder


def upgrade(connection):
    with Session(bind=connection, join_transaction_mode="rollback_only") as db:
        marker = "migration_delivery_templates_v1"
        if db.get(ShopSetting, marker):
            return
        affected = set()
        for key in db.scalars(select(DigitalKey).where(
                DigitalKey.status.in_(["AVAILABLE", "SOLD"])).execution_options(yield_per=200)):
            if not placeholder(key.code):
                continue
            if key.order_id:
                affected.add(key.order_id)
            key.status = "INVALID"
        for oid in sorted(affected):
            order = db.get(Order, oid, with_for_update=True)
            if not order or order.recipient_username or order.status != "COMPLETED" or db.get(DeliveryIssue, oid):
                continue
            payment = db.scalar(select(Payment).where(
                Payment.order_id == oid, Payment.user_id == order.user_id, Payment.status == "CONFIRMED"))
            balance = db.scalar(select(Transaction.id).where(
                Transaction.user_id == order.user_id, Transaction.type == "PURCHASE",
                Transaction.description.like(f"Покупка #{oid}:%"),
                Transaction.amount.between(-order.price - .005, -order.price + .005)))
            # Never manufacture a payment for an unverified old test record.
            if not payment and not balance:
                db.add(DeliveryIssue(order_id=oid, historical=True, reason="old_template",
                                     state="REVIEW", notified=True))
                continue
            order.status = "PROCESSING"
            db.add(DeliveryIssue(order_id=oid, historical=True, reason="old_template"))
        db.add(ShopSetting(key=marker, value="done"))
        db.commit()
