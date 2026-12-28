from database.models.user import User
from database.models.category import Category
from database.models.product import Product
from database.models.order import Order
from database.models.payment import Payment
from database.models.transaction import Transaction
from database.models.promo import PromoCode
from database.models.referral import Referral
from database.models.supplier import Supplier
from database.models.digital_key import DigitalKey

from database.models.shop_setting import ShopSetting

from database.models.purchase_notice import PurchaseNotice
from database.models.delivery_issue import DeliveryIssue
from database.models.shop_admin import ShopAdmin
from database.models.topup_promotion import TopupPromotion, TopupOffer, PromotionChange

from database.models.mailing import Mailing, MailPreference, MailRecipient

# Explicit re-exports also register mapped tables for create_all().
__all__ = [
    "User",
    "Category",
    "Product",
    "Order",
    "Payment",
    "Transaction",
    "PromoCode",
    "Referral",
    "Supplier",
    "DigitalKey",
    "ShopSetting",
    "PurchaseNotice",
    "DeliveryIssue",
    "ShopAdmin",
    "TopupPromotion",
    "TopupOffer",
    "PromotionChange",
    "Mailing",
    "MailPreference",
    "MailRecipient",
]
