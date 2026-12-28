"""Campaign settings, immutable-per-invoice terms and an operator audit trail."""
from datetime import datetime
from sqlalchemy import (BigInteger, DateTime, ForeignKey, Index, Integer, String,
                        UniqueConstraint, event)
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from utils.timeutil import utcnow


class TopupPromotion(Base):
    __tablename__ = "topup_promotions"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(48), unique=True)
    name: Mapped[str] = mapped_column(String(52))
    status: Mapped[str] = mapped_column(String(16), index=True, default="draft")
    version: Mapped[int] = mapped_column(Integer, default=1)
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}
    audience: Mapped[str] = mapped_column(String(12), default="first")
    mode: Mapped[str] = mapped_column(String(12), default="percent")
    # Integer kopecks for money. 10.00% is 1000 basis points.
    value: Mapped[int] = mapped_column(BigInteger, default=1000)
    minimum: Mapped[int] = mapped_column(BigInteger, default=0)
    cap: Mapped[int] = mapped_column(BigInteger, default=0)
    budget: Mapped[int] = mapped_column(BigInteger, default=0)
    per_user: Mapped[int] = mapped_column(Integer, default=1)
    # Platega, Crypto Bot and Telegram Stars.
    methods: Mapped[int] = mapped_column(Integer, default=7)
    starts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ends: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration: Mapped[int] = mapped_column(Integer, default=0)
    author: Mapped[int] = mapped_column(BigInteger, default=0)
    created: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TopupOffer(Base):
    __tablename__ = "topup_offers"
    __table_args__ = (
        Index("ix_offer_active", "promo_id", "settled", "until"),
        Index("ix_offer_person", "user_id", "promo_id", "awarded"),
    )
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"), primary_key=True)
    promo_id: Mapped[int | None] = mapped_column(ForeignKey("topup_promotions.id"), nullable=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    version: Mapped[int] = mapped_column(Integer, default=0)
    principal: Mapped[int] = mapped_column(BigInteger)
    offered: Mapped[int] = mapped_column(BigInteger, default=0)
    until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    awarded: Mapped[int] = mapped_column(BigInteger, default=0)
    settled: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[str] = mapped_column(String(28), default="pending")


class PromotionChange(Base):
    __tablename__ = "topup_changes"
    __table_args__ = (UniqueConstraint("promo_id", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    promo_id: Mapped[int] = mapped_column(ForeignKey("topup_promotions.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    actor: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str] = mapped_column(String(240))
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


@event.listens_for(TopupPromotion.__table__, "after_create")
def _initial_campaign(table, connection, **kwargs):
    # Runs only for a NEW table. Never re-enable a paused or archived offer at startup.
    connection.execute(table.insert().values(key="welcome10", name="Первое пополнение",
                                             status="live", author=0, starts=None))
