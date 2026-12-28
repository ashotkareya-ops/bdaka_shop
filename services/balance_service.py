import math

from database.models.transaction import Transaction

async def add_balance(session, user, amount, description, transaction_type="TOPUP"):
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("amount must be positive")
    user.balance = round(float(user.balance) + float(amount), 2)
    session.add(Transaction(user_id=user.id, amount=amount, type=transaction_type,
                            description=description))
