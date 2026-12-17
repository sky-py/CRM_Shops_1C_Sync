from sqlalchemy import Column, String, Integer, func, Boolean, DateTime, Float, Enum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import declarative_base
from parse.parse_constants import PromStatus, Document1C

Base = declarative_base()


class UkrsalonOrderDB(Base):
    __tablename__ = 'ukrsalon_orders'
    id = Column(Integer, primary_key=True)
    source_uuid = Column(Integer)
    key_crm_id = Column(Integer)
    ordered_at = Column(DateTime, default=func.now())
    total_price = Column(Float)
    manager_id = Column(Integer)
    # manager = Column(sqlalchemy.Enum(Manager))
    status_id = Column(Integer)
    is_paid = Column(Boolean, default=False)
    is_accepted = Column(Boolean, default=False)
    claimed_by_name = Column(String, nullable=True, default=None)
    claimed_at = Column(DateTime, nullable=True, default=None)
    # The order's id in the shop. The column keeps its old name: until the shop moved to OpenCart it held the id of
    # the order on InSales (4 119 728 and more). On OpenCart an order's id is its number, the same as source_uuid.
    shop_order_id = Column('insales_id', Integer, unique=True)
    json = Column(JSONB)

    def __repr__(self):
        return (f'{self.id} Ukrsalon:{self.source_uuid} KeyCRM:{self.key_crm_id} Manager:{self.manager_id} '
                f'Date:{self.ordered_at} Status:{self.status_id} Paid:{self.is_paid}')


class Order1CDB(Base):
    __tablename__ = 'orders_1c'
    id = Column(Integer, primary_key=True)
    document_type = Column(Enum(Document1C))
    key_crm_id = Column(String(20), default=None, index=True)
    parent_id = Column(String(20), default=None)
    tracking_code = Column(String, default=None)
    supplier_id = Column(String, default=None)

    def __repr__(self):
        return (f'{self.id} key_crm_id:{self.key_crm_id} parent_id:{self.parent_id} doc_type:{self.document_type.value} '
                f'TTN:{self.tracking_code} supplier_id:{self.supplier_id}')


class PromOrderDB(Base):
    __tablename__ = 'prom_orders'
    order_id = Column(Integer, primary_key=True)
    status = Column(Enum(PromStatus), nullable=False)
    shop = Column(String)
    is_accepted = Column(Boolean, default=False)
    claimed_by_name = Column(String, nullable=True, default=None)
    claimed_at = Column(DateTime, nullable=True, default=None)
    cpa_commission = Column(Float, default=0.0)
    cpa_is_refunded = Column(Boolean, default=False)
    ordered_at = Column(DateTime(timezone=True), default=func.now())
    delivery_commission = Column(Float, default=0.0)
    order_commission = Column(Float, default=0.0)

    def __repr__(self):
        return (f'Order {self.order_id} ordered_at:{self.ordered_at} status:{self.status.value} shop:{self.shop} '
                f'is_accepted:{self.is_accepted} CPA commission:{self.cpa_commission} '
                f'CPA is refunded:{self.cpa_is_refunded} delivery commission:{self.delivery_commission}')


class PromCPARefundOutbox(Base):
    __tablename__ = 'prom_cpa_queue'
    order_id = Column(Integer, primary_key=True)
    shop = Column(String)
    cpa_commission = Column(Float, default=0.0)

    def __repr__(self):
        return f'Order {self.order_id} Shop:{self.shop} CPA:{self.cpa_commission}'


class PromCPARefundRevertOutbox(Base):
    """Orders whose CPA refund flag went back to False on Prom after it had been True: Prom refunded only a
    duplicate charge (or charged again), so the commission is kept and must be booked in 1C again."""
    __tablename__ = 'prom_cpa_refund_revert_queue'
    order_id = Column(Integer, primary_key=True)
    shop = Column(String)
    cpa_commission = Column(Float, default=0.0)

    def __repr__(self):
        return f'Order {self.order_id} Shop:{self.shop} CPA:{self.cpa_commission}'


class PromDeliveryCommissionOutbox(Base):
    __tablename__ = 'prom_delivery_commission_outbox'
    order_id = Column(Integer, primary_key=True)
    shop = Column(String)
    delivery_commission = Column(Float, default=0.0)

    def __repr__(self):
        return f'Order {self.order_id} Shop:{self.shop} CPA:{self.delivery_commission}'


class CancelledAfter1CNoticeDB(Base):
    """CRM orders cancelled after they were sent to 1C, already handled: the accountant was warned not to delete
    the Prom commission documents in 1C, or the fake order flow created the commission (is_fake_order)."""
    __tablename__ = 'cancelled_after_1c_notices'
    crm_order_id = Column(String(20), primary_key=True)
    prom_order_id = Column(Integer)
    is_fake_order = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())


class PromCPANoticeDB(Base):
    """Prom orders whose manager was already warned that the ProSale commission may be lost: kind 'not_shipped'
    (order is still not shipped close to the auto refund deadline) or 'received_cancelled' (buyer received
    the parcel and the order was cancelled, the commission can be returned only by email to Prom)."""
    __tablename__ = 'prom_cpa_notices'
    order_id = Column(Integer, primary_key=True)
    kind = Column(String(30), primary_key=True)
    shop = Column(String)
    created_at = Column(DateTime, default=func.now())


class SentSmsDB(Base):
    """Product SMS to buyers (constants.PRODUCT_SMS_RULES), one per CRM order and rule. A row is added when the order
    got a product of the rule and is waiting to be sent; sent_at is set when the SMS gateway accepted the SMS."""
    __tablename__ = 'sent_sms'
    crm_order_id = Column(String(20), primary_key=True)  # root CRM order (the buyer order)
    rule = Column(String(50), primary_key=True)  # ProductSmsRule.key
    product_order_id = Column(String(20))  # CRM order with the product: the root order or its supplier sub-order
    shop_sql_id = Column(Integer)  # chooses the SMS sender name, as for TTN SMS
    phone = Column(String(20))
    text = Column(String, nullable=True, default=None)  # text as sent
    tries = Column(Integer, nullable=False, default=0)
    last_try_at = Column(DateTime, nullable=True, default=None)
    last_error = Column(String, nullable=True, default=None)
    created_at = Column(DateTime, default=func.now())
    sent_at = Column(DateTime, nullable=True, default=None)

    def __repr__(self):
        return (f'SMS {self.rule} for order {self.crm_order_id} (product in {self.product_order_id}) '
                f'tries:{self.tries} sent_at:{self.sent_at}')


class ShortLinkDB(Base):
    """TinyURL short links, made once for each long link: TinyURL makes a new short link on every request."""
    __tablename__ = 'short_links'
    long_url = Column(String, primary_key=True)
    short_url = Column(String, nullable=False)
    created_at = Column(DateTime, default=func.now())
