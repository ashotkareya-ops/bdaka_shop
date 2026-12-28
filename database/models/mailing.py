"""Private announcements. Tables are created by the shop's existing init_db."""
from datetime import datetime
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base
from utils.timeutil import utcnow


class Mailing(Base):
    __tablename__ = "shop_mailings"
    __table_args__ = (Index("ix_mail_run", "bot_id", "state", "due"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[int] = mapped_column(BigInteger)
    author: Mapped[int] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(Integer, default=1)
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}
    kind: Mapped[str] = mapped_column(String(12))
    segment: Mapped[str] = mapped_column(String(16), default="all")
    body: Mapped[str] = mapped_column(Text)
    button: Mapped[str] = mapped_column(String(16), default="none")
    link: Mapped[str] = mapped_column(String(600), default="")
    state: Mapped[str] = mapped_column(String(16), default="draft")
    created: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    due: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    planned: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    previewed: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(String(200), default="")


class MailRecipient(Base):
    __tablename__ = "shop_mail_recipients"
    __table_args__ = (Index("ix_mail_queue", "mail_id", "state", "telegram_id"),)
    mail_id: Mapped[int] = mapped_column(ForeignKey("shop_mailings.id", ondelete="CASCADE"), primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="waiting")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class MailPreference(Base):
    __tablename__ = "shop_mail_preferences"
    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # NULL means no explicit preference recorded. False always excludes this user.
    news: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    promo: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    changed: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MailRecall(Base):
    """One persistent, resumable recall per mailing. No copy of customer content."""
    __tablename__ = "shop_mail_recalls"
    mail_id: Mapped[int] = mapped_column(ForeignKey("shop_mailings.id", ondelete="CASCADE"), primary_key=True)
    requested_by: Mapped[int] = mapped_column(BigInteger)
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
