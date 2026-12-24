import asyncio
import contextlib
import logging
from pathlib import Path

from aiohttp import web
from filelock import FileLock, Timeout

from bot.commands import register_bot_commands
from bot.loader import create_bot, create_dispatcher
from config.settings import settings
from database.engine import init_db, close_db
from payments.webhook import create_payment_app
from utils.logger import setup_logging

log = logging.getLogger(__name__)


async def _cancel(task):
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def main():
    setup_logging()
    # Prevent two local instances from polling Telegram with the same bot token.
    lock_path = Path(__file__).resolve().parent / ".bot_polling.lock"
    polling_lock = FileLock(str(lock_path))
    try:
        polling_lock.acquire(timeout=0)
    except Timeout:
        log.error("Another BDAKA SHOP instance is already running; refusing to start polling.")
        return

    await init_db()
    bot = create_bot()
    dp = create_dispatcher()
    await register_bot_commands(bot, settings.admins)

    runner = None
    tasks: list[asyncio.Task] = []
    try:
        if settings.sandromania_enabled:
            from services.supplier_price_scheduler import supplier_price_sync_loop
            tasks.append(asyncio.create_task(supplier_price_sync_loop()))
            log.info("Sandromania retail price sync started (every %ss)", settings.supplier_sync_interval_seconds)

        from services.partner_order_worker import partner_order_worker
        tasks.append(asyncio.create_task(partner_order_worker(bot)))

        # Re-checks unfinished Platega / Crypto Pay payments and rescues paid-but-undelivered
        # orders. Runs always: it is the safety net when a webhook is lost or unreachable.
        from services.payment_service import payment_poller
        tasks.append(asyncio.create_task(payment_poller(bot)))
        log.info("Payment poller started (every %ss)", settings.payment_poll_interval)

        if settings.platega_enabled or settings.webhook_server_enabled:
            app = create_payment_app(bot)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, settings.platega_webhook_host, settings.platega_webhook_port)
            await site.start()
            log.info(
                "Payment webhook listening on %s:%s%s  (the hosting container port must be %s)",
                settings.platega_webhook_host, settings.platega_webhook_port,
                settings.platega_webhook_path, settings.platega_webhook_port,
            )
        await dp.start_polling(bot)
    finally:
        for task in tasks:
            await _cancel(task)
        if runner:
            await runner.cleanup()
        await bot.session.close()
        await close_db()
        polling_lock.release()


if __name__ == "__main__":
    asyncio.run(main())
