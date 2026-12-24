"""An order of the Ukrsalon shop (OpenCart) as the shop's API gives it: GET /api/v1/orders/{id}, the list
GET /api/v1/orders and the request «order.created» the shop sends itself (schema Order in <shop>/api/docs).
OrderUkrsalon(**order) turns it into the order for KeyCRM: model_dump() has the same fields the order of the old
site (InSales) had. `marketing` — where the buyer came from — is the order's `source` of the shop: the last visit
before the order that had a source (UTM labels in the link, or another site the buyer came from)."""

from datetime import datetime
from typing import Optional
from common_funcs import international_phone
from parse.parse_constants import (
    INSTAGRAM_SOURCES,
    PaymentStatus,
    Status,
    payment_ukrsalon_to_crm_id,
    status_ukrsalon_to_db,
)
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_serializer, model_validator


MAX_TEXT_LENGTH = 245
DEFAULT_PAYMENT_CRM_ID = 5  # a payment method of the shop that has no method in the CRM


def is_instagram_source(source: str | None) -> bool:
    """The buyer came from Instagram: the source is one of INSTAGRAM_SOURCES or has the word «instagram» in it
    (m.instagram.com, instagram_stories — the rule the old site's orders were judged by). Facebook is not Instagram."""
    source = (source or '').strip().lower()
    return source in INSTAGRAM_SOURCES or 'instagram' in source


def process_name(name: str | None) -> str:
    return name.strip().capitalize() if name else ''


def full_name(person: dict) -> str:
    """«Прізвище Ім'я По батькові», the parts there are: no patronymic - the person has none or the order is older than
    the field (the shop gives it since 2026-12-24)"""
    parts = (process_name(person.get(key)) for key in ('lastname', 'firstname', 'middlename'))
    return ' '.join(part for part in parts if part)


def product_name(product: dict) -> str:
    """Name with the options the buyer chose: «Диван Eridan (Матеріал: шкірозамінник)»"""
    name = (product.get('name') or '').strip()
    options = '; '.join(f'{o["name"]}: {o["value"]}' for o in product.get('options') or [])
    return f'{name} ({options})'[:MAX_TEXT_LENGTH] if options else name


def delivery_text(order: dict) -> str:
    """Delivery in one line: «Нова Пошта: у відділення — м. Київ, Київська обл., Відділення №1: вул. …»"""
    method = (order.get('shipping_method') or {}).get('name') or ''
    address = order.get('shipping_address') or {}
    parts = []
    for key in ('zone', 'city', 'address_1', 'address_2'):
        part = (address.get(key) or '').strip()
        if part and part not in parts:
            parts.append(part)
    return ' — '.join(text for text in (method.strip(), ', '.join(parts)) if text)


class Client(BaseModel):
    id: Optional[int] = Field(default=None, exclude=True)  # None: the buyer has no account in the shop
    full_name: str
    email: Optional[str] = Field(default=None)
    phone: Optional[str] = Field(default=None)

    model_config = ConfigDict(str_strip_whitespace=True)

    @field_validator('email')
    def empty_to_none(cls, value):
        return value or None

    @field_validator('phone')
    def normalize_phone(cls, value):
        return international_phone(value)


class Product(BaseModel):
    sku: Optional[str] = Field(default=None)
    name: Optional[str] = Field(default=None)
    price: float = Field(default=0)
    quantity: int

    model_config = ConfigDict(str_strip_whitespace=True)


class Shipping(BaseModel):
    """The delivery: one line of it, and the recipient when he is not the buyer («Інший отримувач» of the shop's
    checkout, its `nova_poshta.other_recipient`) — the CRM's recipient fields; none sent when the buyer receives."""

    shipping_receive_point: str = Field(default='')
    recipient_full_name: Optional[str] = Field(default=None)
    recipient_phone: Optional[str] = Field(default=None)

    @field_validator('shipping_receive_point')
    def cut_value(cls, value):
        return value[:MAX_TEXT_LENGTH]

    @field_validator('recipient_phone')
    def normalize_phone(cls, value):
        return international_phone(value) if value else None

    @model_serializer(mode='wrap')
    def without_empty(self, handler):
        return {key: value for key, value in handler(self).items() if value is not None}


class Payment(BaseModel):
    payment_method_id: int
    amount: float
    status: str


class Utm(BaseModel):
    """Where the buyer came from, as the CRM's order takes it (`marketing`). utm_source is always sent ('' — not
    known), as it was for the old site; the other labels only when the link had them."""

    utm_source: str = Field(default='')
    utm_medium: Optional[str] = Field(default=None)
    utm_campaign: Optional[str] = Field(default=None)
    utm_content: Optional[str] = Field(default=None)
    utm_term: Optional[str] = Field(default=None)

    model_config = ConfigDict(str_strip_whitespace=True)

    @field_validator('*', mode='before')
    def cut_value(cls, value):
        return value[:MAX_TEXT_LENGTH] if isinstance(value, str) else value

    @model_serializer(mode='wrap')
    def without_empty(self, handler):
        return {key: value for key, value in handler(self).items() if value is not None}


class OrderUkrsalon(BaseModel):
    is_paid: bool = Field(exclude=True)
    source_id: Optional[int] = Field(default=None)
    source_uuid: int  # the order's number; in this shop it is also the order's id
    manager_DB: Optional[int] = Field(default=None, exclude=True)  # the shop has no manager of an order
    manager_id: Optional[int] = Field(default=None)
    ordered_at: datetime
    products: list[Product]
    discount_amount: float = Field(default=0)
    buyer: Client
    buyer_comment: Optional[str] = Field(default=None)
    shipping: Shipping
    payments: list[Payment]
    marketing: Utm = Field(default_factory=Utm)
    shop_order_id: int = Field(exclude=True)
    total_price: float = Field(default=0, exclude=True)
    status_id: int = Field(exclude=True)

    @model_validator(mode='before')
    @classmethod
    def from_shop_order(cls, order: dict) -> dict:
        customer = order['customer']
        recipient = order.get('shipping_address') or {}
        # the buyer is the customer; the delivery's name only when the order has none of his
        buyer = {key: customer.get(key) or recipient.get(key) for key in ('lastname', 'firstname')}
        buyer['middlename'] = customer.get('middlename')
        shipping = {'shipping_receive_point': delivery_text(order)}
        if (order.get('nova_poshta') or {}).get('other_recipient'):
            # «Інший отримувач»: someone else gets the parcel — his name and phone are the delivery's
            shipping |= {'recipient_full_name': full_name(recipient) or None, 'recipient_phone': recipient.get('telephone') or None}
        # paid / not paid is the order's own field in the shop, not a status: the shop sets it when the buyer has paid
        # online (LiqPay); a paid order goes to the CRM with a paid payment
        is_paid = bool(order.get('paid'))
        payment_code = ((order.get('payment_method') or {}).get('code') or '').split('.')[0]
        # where the buyer came from: the UTM labels of the link; a link without labels — the site he came from
        # (l.instagram.com, www.google.com) stands for utm_source, as the old site's «first source» did
        source = order.get('source') or {}
        return {
            'is_paid': is_paid,
            'source_uuid': order['id'],
            'shop_order_id': order['id'],
            'ordered_at': order['date_added'],  # the shop's own time (Kyiv), no time zone
            'products': [
                {
                    'sku': product.get('sku'),
                    'name': product_name(product),
                    'price': product.get('price') or 0,
                    'quantity': product['quantity'],
                }
                for product in order['products']
            ],
            # bonuses spent, a promo code: the lines of the order's totals that take money off
            'discount_amount': round(-sum(row['value'] for row in order.get('totals') or [] if row['value'] < 0), 2),
            'buyer': {
                'id': customer.get('id'),
                'full_name': full_name(buyer),
                'email': customer.get('email'),
                'phone': customer.get('telephone'),
            },
            'buyer_comment': order.get('comment') or None,
            'shipping': shipping,
            'payments': [
                {
                    'payment_method_id': payment_ukrsalon_to_crm_id.get(payment_code, DEFAULT_PAYMENT_CRM_ID),
                    'amount': order['total'],
                    'status': PaymentStatus.PAID.value if is_paid else PaymentStatus.NOT_PAID.value,
                }
            ],
            'marketing': {
                'utm_source': source.get('utm_source') or source.get('referrer') or '',
                **{key: source.get(key) or None for key in ('utm_medium', 'utm_campaign', 'utm_content', 'utm_term')},
            },
            'total_price': order['total'],
            'status_id': status_ukrsalon_to_db.get(order['status']['id'], Status.OTHER).value,
        }

    @property
    def from_instagram(self) -> bool:
        return is_instagram_source(self.marketing.utm_source)

    @field_validator('ordered_at', mode='before')
    def format_date(cls, value):
        order_datetime = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return order_datetime.replace(tzinfo=None)

    @field_serializer('ordered_at')
    def serialize_ordered_at(self, value: datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
