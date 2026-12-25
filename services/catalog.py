from sqlalchemy import select
from database.models.category import Category
from database.models.product import Product


async def get_categories(session):
    return (await session.scalars(select(Category).where(Category.is_active.is_(True)))).all()


def catalog_order():
    return (Product.catalog_position.asc().nulls_last(), Product.name, Product.id)


async def get_products(session, category_id):
    return (await session.scalars(select(Product).where(
        Product.category_id == category_id, Product.is_active.is_(True), Product.price > 0
    ).order_by(*catalog_order()))).all()
