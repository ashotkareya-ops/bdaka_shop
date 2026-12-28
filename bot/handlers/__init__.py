from bot.handlers.admin.mailing import router as mailing_router
from bot.handlers.admin.promotions import router as promotions_router
from bot.handlers.start import router as start_router
from bot.handlers.catalog import router as catalog_router
from bot.handlers.products import router as products_router
from bot.handlers.orders import router as orders_router
from bot.handlers.profile import router as profile_router
from bot.handlers.balance import router as balance_router
from bot.handlers.purchases import router as purchases_router
from bot.handlers.transactions import router as transactions_router
from bot.handlers.useful_links import router as links_router
from bot.handlers.legal import router as legal_router
from bot.handlers.admin.team import router as team_router
from bot.handlers.admin.dashboard import router as admin_router
from bot.handlers.admin.recovery import router as recovery_router

from bot.handlers.activation import router as activation_router
from bot.handlers.admin.products import router as product_admin_router
from bot.handlers.admin.activations import router as queue_router
from bot.handlers.admin.positions import router as positions_router
from bot.handlers.admin.delivery import router as delivery_router
from bot.handlers.admin.publications import router as publications_router


def setup_routers(dp):
    for router in (
        mailing_router,
        promotions_router, start_router, team_router, catalog_router, products_router, activation_router, product_admin_router, queue_router,
        positions_router, publications_router, delivery_router, orders_router,
        profile_router, balance_router, purchases_router, transactions_router,
        links_router, legal_router, admin_router, recovery_router
    ):
        dp.include_router(router)
