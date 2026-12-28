from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message


class WizardNavigation(BaseMiddleware):
    """Cancel only our own draft on unrelated navigation. Payment events are independent."""
    async def __call__(self, handler, event, data):
        if isinstance(event, CallbackQuery) and event.data=="mailpref:close":
            return await handler(event, data)
        group = (data.get("raw_state") or "").partition(":")[0]
        if group in {"MailingInput", "PromoInput", "Recipient", "ProductWizard", "DeliveryDraft", "TeamInput"}:
            close = False
            if isinstance(event, CallbackQuery):
                keep = ("myname:", "actpay:", "starqty:", "legal:agreement") if group == "Recipient" else ("edititem:",)
                if group == "DeliveryDraft":
                    keep = ("issue:send:",)
                if group == "TeamInput":
                    keep = ("team:",)
                if group == "PromoInput":
                    keep = ("pr:",)
                if group == "MailingInput":
                    keep = ("bc:",)
                close = not (event.data or "").startswith(keep)
            if isinstance(event, Message):
                close = (event.text or "").startswith("/") and event.text.split()[0] != "/cancel"
            if close:
                await data["state"].clear()
                data["raw_state"] = None
        return await handler(event, data)
