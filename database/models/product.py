from datetime import datetime
from sqlalchemy import false, true, String, Float, Boolean, ForeignKey, Text, Integer, DateTime
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database.base import Base


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    # Unranked rows follow the manually ordered items, sorted by their original names.
    catalog_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    name: Mapped[str] = mapped_column(String(180))
    price: Mapped[float] = mapped_column(Float, default=0.0)  # retail price
    description: Mapped[str] = mapped_column(Text, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # A nonempty prompt enables manual fulfilment (one Telegram recipient per order).
    category_locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    activation_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Optional preset/custom amount before the recipient. Price is per 1000 in this mode.
    activation_quantity: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    activation_stars_only: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    supplier_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    supplier_product_id: Mapped[int | None] = mapped_column(nullable=True)
    supplier_cost: Mapped[float | None] = mapped_column(Float, nullable=True)  # supplier retail catalog price (not wholesale)
    markup_percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # When set, this retail price is controlled by the admin and supplier sync must not overwrite it.
    manual_price: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    supplier_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    supplier_available: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    supplier_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    category = relationship("Category", back_populates="products")
    keys = relationship("DigitalKey", back_populates="product")
