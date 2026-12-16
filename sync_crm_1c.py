import json
import re
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Collection, Literal, Optional
import constants
from api.key_crm_api import KeyCRM
from api.prom_api import PromClient
from config.logging import logger_init
from constants import IS_PRODUCTION_SERVER
from db.db_init import Session, Session_Sync
from db.models import (
    CancelledAfter1CNoticeDB,
    Order1CDB,
    PromCPANoticeDB,
    PromCPARefundOutbox,
    PromCPARefundRevertOutbox,
    PromDeliveryCommissionOutbox,
    PromOrderDB,
    SentSmsDB,
    ShortLinkDB,
)
from db.sql_init import add_ttn_to_db
from loguru import logger
from parse.ai import ai_reorder_names
from parse.parse_constants import (
    FAKE_SUPPLIER,
    FINANCIER_MANAGER,
    TTN_SENT_BY_CAR,
    Document1C,
    PromStatus,
    manager_key_to_1c,
)
from parse.parse_key_crm_order import (
    FakeProductBuyer,
    FakeProductSupplier,
    Order1CBuyer,
    Order1CPostupleniye,
    Order1CRealization,
    Order1CReturnTovarov,
    Order1CReturnTovarovClient,
    Order1CSupplier,
    Order1CSupplierPromCommissionOrder,
    Order1CSupplierUpdate,
    ProductBuyer,
    ProductCommissionProSale,
    ProductCommissionProSaleForOrder,
    ProductCommissionProSaleFreeDelivery,
)
from retry import retry
from send_sms import DO_SEND_SMS, alpha_names, is_sms_accepted, send_sms, send_ttn_sms
from sqlalchemy import or_
from telegram.sender_sync import send_salon_bot_message, send_service_tg_message
from tools.rich_log import RichLog
from tools.tinyurl import shorten


crm = KeyCRM(constants.CRM_API_KEY)
parse_errors_orders_ids = []
last_commission_backfill_date = None
last_prom_cpa_notice_check: Optional[datetime] = None
last_prom_cpa_refund_recheck: Optional[datetime] = None
prom_cpa_refunds_seen: set[int] = set()  # Prom orders whose kept commission the last re-check saw refunded
prom_clients = {shop['name']: PromClient(shop['token']) for shop in constants.prom_shops}
prom_company_ids = {shop['name']: shop['company_id'] for shop in constants.prom_shops}
product_sms_rules = {rule.key: rule for rule in constants.PRODUCT_SMS_RULES}
product_sms_root_ids: dict[int, int] = {}  # CRM sub-order id -> root order id, a parent never changes
product_sms_reported_orders: set[int] = set()  # CRM orders whose product SMS problem was already logged
reload_file = Path(__file__).with_suffix('.reload')
last_sync_file = Path(__file__).with_suffix('.last_sync')  # UTC time of the last fully processed CRM window
constants.JSONS_OUT_PATH.mkdir(parents=True, exist_ok=True)
constants.JSONS_ARCHIVE_PATH.mkdir(parents=True, exist_ok=True)
constants.JSONS_DELAYED_PATH.mkdir(parents=True, exist_ok=True)


def find_all_tree_orders_any_level(order_dict: dict, crm_orders: list[dict]) -> list[dict]:
    orders_map = {order['id']: order for order in crm_orders}
    children_map = {}
    for order in crm_orders:
        children_map.setdefault(order['parent_id'], []).append(order['id'])

    result = []
    stack = [order_dict['id']]

    while stack:
        curr_node_id = stack.pop()
        result.append(orders_map[curr_node_id])

        if curr_node_id in children_map:
            stack.extend(children_map[curr_node_id])

    return result


def find_unique_tree_products(tree_orders: list[dict]) -> list[dict]:
    unique_products = []
    skus = []
    for order in tree_orders:
        for product in order['products']:
            if product['sku'] not in skus:
                unique_products.append(product)
                skus.append(product['sku'])
    return unique_products


def find_root_order_id(order_dict: dict, crm_orders: list[dict]) -> int:
    orders_map = {order['id']: order for order in crm_orders}
    curr_order_id = order_dict['id']
    while True:
        if curr_order := orders_map.get(curr_order_id):
            if curr_order['parent_id'] is None:
                return curr_order['id']
            else:
                curr_order_id = curr_order['parent_id']
        else:
            return find_root_order_id_via_api(curr_order_id)


def find_root_order_id_via_api(order_id: int) -> int:
    order = crm.get_order(order_id)
    while True:
        if order['parent_id'] is None:
            return order['id']
        else:
            order = crm.get_order(order['parent_id'])


def normalize_fio(fio: str) -> str:
    if not IS_PRODUCTION_SERVER:
        return fio

    try:
        new_fio = ai_reorder_names(fio)
    except Exception as e:
        logger.error(f'AI failed to reorder names in {fio} | {str(e)}')
        return fio
    else:
        if not new_fio:
            logger.info(f'AI did not recognized proper names in {fio}')
            return fio
        elif new_fio != fio:
            logger.info(f'AI changed {fio} to {new_fio}')
            return ' '.join([word.capitalize() for word in new_fio.split(' ')])
        else:
            logger.info('AI left name the same')
            return fio


def create_json_file(
    order: Order1CBuyer | Order1CSupplierPromCommissionOrder | Order1CPostupleniye,
    include_keys=None,
    exclude_keys=None,
    wait_for: Collection[str] = (),
) -> str:
    """
    Writes the order JSON for 1C and returns the file name.
    wait_for: names of files in the 1C exchange folder that 1C must load first. Then the file goes to
    JSONS_DELAYED_PATH, the names to <file>.wait next to it, and release_delayed_json_files moves the file to the
    exchange folder once 1C has taken all of them from there.
    """
    if type(order) is Order1CBuyer:
        order.buyer.full_name = normalize_fio(order.buyer.full_name)
    text = json.dumps(
        order.model_dump(mode='json', include=include_keys, exclude=exclude_keys), ensure_ascii=False, indent=4
    )
    json_file = f'{order.key_crm_id}_{order.action}_{datetime.now().timestamp()}.json'
    (constants.JSONS_ARCHIVE_PATH / json_file).write_text(data=text, encoding='utf-8')
    if wait_for:
        # the wait list first: a delayed file without it would be released on the next run
        wait_file = constants.JSONS_DELAYED_PATH / f'{json_file}{constants.JSONS_WAIT_SUFFIX}'
        wait_file.write_text(data='\n'.join(wait_for), encoding='utf-8')
        (constants.JSONS_DELAYED_PATH / json_file).write_text(data=text, encoding='utf-8')
    else:
        (constants.JSONS_OUT_PATH / json_file).write_text(data=text, encoding='utf-8')
    logger.info(
        f'Created JSON file: {json_file} for order: {order.key_crm_id} type: {order.document_type.value}'
        + (f' (waits until 1C takes {", ".join(wait_for)})' if wait_for else '')
    )
    return json_file


def release_delayed_json_files() -> None:
    """Moves each delayed JSON file to the 1C exchange folder once 1C has taken from there every file listed in its
    .wait file (see create_json_file)."""
    for json_path in sorted(constants.JSONS_DELAYED_PATH.glob('*.json')):
        wait_path = json_path.with_name(f'{json_path.name}{constants.JSONS_WAIT_SUFFIX}')
        wait_for = wait_path.read_text(encoding='utf-8').splitlines() if wait_path.exists() else []
        if any((constants.JSONS_OUT_PATH / name).exists() for name in wait_for if name):
            continue
        wait_path.unlink(missing_ok=True)  # before the move: if the move fails, the next run releases the file
        json_path.replace(constants.JSONS_OUT_PATH / json_path.name)
        logger.info(f'Released delayed JSON file to 1C: {json_path.name}')


def add_to_track_and_sms(order: Order1CSupplier, old_ttn_number: Optional[str] = None):
    if not order.send_sms:
        logger.info(f'SMS skipped for order {order.key_crm_id}')
        return
    # try:
    #     if int(order.key_crm_id) < 79000:
    #         logger.info(f'SMS skipped for order {order.key_crm_id}')
    #         return
    # except:
    #     pass
    phone = order.buyer.phone if order.shipping.recipient_phone is None else order.shipping.recipient_phone
    fio = order.buyer.full_name if order.shipping.recipient_full_name is None else order.shipping.recipient_full_name
    if add_ttn_to_db(
        ttn_number=order.tracking_code,
        shop_sql_id=order.shop_sql_id,
        fio=fio,
        phone=phone,
        manager=order.manager,
        old_ttn_number=old_ttn_number,
    ):
        send_ttn_sms(phone=phone, tracking_code=order.tracking_code, shop_sql_id=order.shop_sql_id)


def format_date_time(dt: datetime) -> str:
    return dt.strftime('%Y-%m-%d %H:%M:%S')


@retry(stop_after_delay=120)
def get_active_orders() -> list:
    """
    Returns list of all active orders from CRM.
    Active orders are orders that are not in closing stages.
    """
    orders = []
    r = crm.get_order_stages()['data']
    active_stages = [stage_dict['id'] for stage_dict in r if not stage_dict['is_closing_order']]
    for stage in active_stages:
        stage_orders = crm.get_orders(last_orders_amount=0, filter={'status_id': stage})
        print(f'{len(stage_orders)} orders for stage {stage}\n')
        orders += stage_orders
    return orders


@retry(stop_after_delay=120)
def get_orders_by_stage(stage_id: int = constants.CRM_ORDER_COMPLETED_STAGE_ID) -> list:
    """
    Returns list of all completed orders from CRM.
    Completed orders are orders that have reached the completed stage.
    """
    orders = crm.get_orders(last_orders_amount=constants.CRM_GET_LAST_ORDERS, filter={'status_id': stage_id})
    return orders


@retry(stop_after_delay=120)
def get_interval_orders(
    *, start: datetime, end: Optional[datetime] = None, filter_on: Literal['created', 'updated'] = 'updated'
) -> list:
    end = end or datetime.now(timezone.utc)
    time_window = f'{format_date_time(start)}, {format_date_time(end)}'
    filter_kwargs = {f'{filter_on}_between': time_window}
    orders = crm.get_orders(last_orders_amount=0, filter=filter_kwargs)
    rich_log.print_request(f'{len(orders)} orders were received: {filter_kwargs} UTC')
    return orders


def get_name_words(name: str) -> set[str]:
    return set(re.findall(r'\w+', name.casefold()))


def is_product_name_excluded(name: str) -> bool:
    name_words = get_name_words(name)
    return any(
        all(word.casefold() in name_words for word in words)
        for words in constants.CRM_1C_EXCLUDED_PRODUCT_NAME_WORD_GROUPS
    )


def is_order_proper_filled(order: Order1CBuyer) -> bool:
    """Checks if a client order is valid for processing."""
    return (
        order.push_to_1C
        and order.manager
        and order.buyer
        and order.buyer.phone
        and not order.buyer.has_duplicates
        and not any(is_product_name_excluded(product.name) for product in order.products)
    )


def add_order_to_db(
    order: Order1CBuyer | Order1CSupplier | Order1CSupplierPromCommissionOrder, session: Session
) -> bool:
    """
    Adds the order to the database if it doesn't exist yet.
    :param order: The order to add to the database.
    :return: True if the order was added, False if it already existed.
    """
    if session.query(Order1CDB).filter_by(key_crm_id=order.key_crm_id, document_type=order.document_type).first():
        logger.info(f'Order {order.key_crm_id} type: {order.document_type.value} already exists. Skipping...')
        return False
    if type(order) is Order1CBuyer:
        session.add(Order1CDB(key_crm_id=order.key_crm_id, document_type=order.document_type))
    else:
        session.add(
            Order1CDB(
                key_crm_id=order.key_crm_id,
                parent_id=order.parent_id,
                document_type=order.document_type,
                tracking_code=order.tracking_code,
                supplier_id=order.supplier_id,
            )
        )
    session.flush()
    logger.info(f'Order: {order.key_crm_id} type: {order.document_type.value} added to db. => {order}')
    return True


def process_new_buyer_order(order: Order1CBuyer, session: Session):
    if add_order_to_db(order, session):
        create_json_file(order)


def process_new_supplier_order(
    order: Order1CSupplier | Order1CSupplierPromCommissionOrder, session: Session, send_update: bool = True
):
    """send_update=False: the caller sends the TTN and supplier itself later (send_supplier_order_update)."""
    if order.parent_id is None:
        order.parent_id = order.key_crm_id
    if add_order_to_db(order, session):
        order_copy = order.model_copy(deep=True)
        order_copy.tracking_code = None
        order_copy.supplier_id = None
        create_json_file(order_copy, exclude_keys={'buyer', 'shipping', 'payment'})

    if send_update:
        send_supplier_order_update(order)


def send_supplier_order_update(
    order: Order1CSupplier | Order1CSupplierPromCommissionOrder, wait_for: Collection[str] = ()
) -> None:
    """Sends the TTN and supplier of a supplier order to 1C. wait_for: files 1C must load first, see
    create_json_file."""
    if order.tracking_code or order.supplier_id:
        order_update = order.model_copy(deep=True)
        order_update.action = 'update_supplier_order'
        create_json_file(
            order_update, include_keys={'action', 'key_crm_id', 'tracking_code', 'supplier_id'}, wait_for=wait_for
        )
        if order.tracking_code:
            add_to_track_and_sms(order=order)


def process_existing_supplier_order(order: Order1CSupplierUpdate, db_order: Order1CDB):
    updated = False
    if order.tracking_code and order.tracking_code != db_order.tracking_code:  # order tracking code is new or changed
        add_to_track_and_sms(order=order, old_ttn_number=db_order.tracking_code)
        db_order.tracking_code = order.tracking_code
        updated = True
    if order.supplier_id != db_order.supplier_id:
        db_order.supplier_id = order.supplier_id
        updated = True
    if updated:
        create_json_file(order, include_keys={'action', 'key_crm_id', 'tracking_code', 'supplier_id'})


def get_crm_order_manager(order_dict: dict) -> Optional[str]:
    """1C name of the CRM order manager, as Order1CBuyer parses it. None if not set or not in manager_key_to_1c."""
    crm_manager_id = (order_dict.get('manager') or {}).get('id') or order_dict.get('manager_id')
    return manager_key_to_1c.get(crm_manager_id)


def get_claimed_manager(prom_order: Optional[PromOrderDB]) -> Optional[str]:
    """1C name of the manager who claimed the Prom order in the orders bot: bot name -> Telegram -> CRM id -> 1C."""
    if prom_order is None or not prom_order.claimed_by_name:
        return None
    manager_tg = next((tg for tg, name in constants.managers.items() if name == prom_order.claimed_by_name), None)
    if manager_tg is None:
        return None
    crm_manager_id = next((crm_id for crm_id, tg in constants.manager_crm_to_tg.items() if tg == manager_tg), None)
    return manager_key_to_1c.get(crm_manager_id)


def get_document_manager(crm_manager: Optional[str], prom_order: Optional[PromOrderDB]) -> str:
    """
    Manager of the 1C documents of an order (Prom commission, fake order documents), so that the whole chain is
    under one manager: the CRM order manager, else the manager who claimed the Prom order in the orders bot
    (a cancelled order reaches 1C without a manager in CRM), else Финансист.
    """
    return crm_manager or get_claimed_manager(prom_order) or FINANCIER_MANAGER


def get_later_document_manager(crm_order_id: Optional[str], prom_order_id: int, session: Session) -> str:
    """
    get_document_manager for a commission document created after the order (refund, rebooking): the CRM order is
    asked again. If CRM fails, the document still goes to 1C, from the bot manager or Финансист.
    """
    crm_manager = None
    if crm_order_id:
        try:
            crm_manager = get_crm_order_manager(crm.get_order(crm_order_id))
        except Exception as e:
            logger.warning(f'Manager of CRM order {crm_order_id} not received: {e}')
    return get_document_manager(crm_manager, session.get(PromOrderDB, prom_order_id))


def make_supplier_comission_orders(buyer_order: Order1CBuyer, session: Session):
    prom_order = session.query(PromOrderDB).filter_by(order_id=buyer_order.source_uuid).first()
    if prom_order is not None:  # if order at Prom orders
        manager = get_document_manager(buyer_order.manager, prom_order)
        make_prom_commission_orders(prom_order, buyer_order.key_crm_id, manager, session)


def make_prom_commission_orders(
    prom_order: PromOrderDB,
    parent_id: str,
    manager: str,
    session: Session,
    include_cpa: bool = True,
    include_oc: bool = True,
):
    """Creates supplier order + postupleniye for Prom commissions. Already existing documents are skipped."""
    if include_cpa and prom_order.cpa_commission > 0:  # if order has CPA commission
        commission_order = Order1CSupplierPromCommissionOrder(
            key_crm_id=f'{prom_order.order_id}',
            parent_id=parent_id,
            supplier=f'Просейл {prom_order.shop}',
            products=[ProductCommissionProSale(price=prom_order.cpa_commission)],
            shop=prom_order.shop,
            manager=manager,
        )
        process_new_supplier_order(commission_order, session)
        make_postupleniye_for_commission_order(commission_order, session)

    if include_oc and prom_order.order_commission > 0:  # if order has order commission
        commission_order = Order1CSupplierPromCommissionOrder(
            key_crm_id=f'{prom_order.order_id}_oc',  # oc = order commission
            parent_id=parent_id,
            supplier=f'Просейл {prom_order.shop}',
            products=[ProductCommissionProSaleForOrder(price=prom_order.order_commission)],
            shop=prom_order.shop,
            manager=manager,
        )
        process_new_supplier_order(commission_order, session)
        make_postupleniye_for_commission_order(commission_order, session)


def find_crm_order_by_prom_id(prom_order_id: int) -> Optional[dict]:
    crm_orders = crm.get_orders(filter={'source_uuid': str(prom_order_id)})
    return crm_orders[0] if crm_orders else None


def backfill_cancelled_order_commission(crm_order_dict: dict, order_title: str, session: Session, dry_run: bool) -> bool:
    """
    The fake buyer order for a cancelled order with unreturned Prom commission is normally created when
    process_orders sees the cancelled CRM order. That happens only within CRM_MINUTES_INTERVAL_TO_CHECK after
    the CRM change, and only if Prom status in DB is already CANCELLED. When Prom cancels later, the order
    is never re-read, so retry it here. Returns True if the fake order flow applies to the order.
    """
    if crm_order_dict['parent_id'] or crm_order_dict['status_group_id'] != constants.CRM_ORDER_CANCELLED_STAGE_GROUP_ID:
        return False
    prom_order = session.query(PromOrderDB).filter_by(order_id=int(crm_order_dict['source_uuid'])).first()
    if prom_order is None or not (
        is_prom_order_cancelled_and_has_unreturned_CPA_commission(prom_order)
        or is_prom_order_cancelled_and_has_order_commission(prom_order)
    ):
        return False
    logger.info(f'Commission backfill: cancelled CRM order {crm_order_dict["id"]} for {order_title} => fake order')
    if dry_run:
        return True
    try:
        order = Order1CBuyer(**crm_order_dict)
    except Exception as e:
        logger.error(f'Commission backfill: error parsing CRM order {crm_order_dict["id"]}: {e}')
        return False
    check_and_process_unreturned_commission(order, crm_order_dict, session)
    return True


def backfill_prom_commissions(session: Session, dry_run: bool = False) -> None:
    """
    Prom may assign a commission after the buyer order was already sent to 1C, and then
    make_supplier_comission_orders never sees it. Once a day find recent Prom orders with commission
    but without a commission document in 1C, and create it if the buyer order is already in 1C.
    If the buyer order is not in 1C and the order is cancelled both in CRM and on Prom with commission kept
    by Prom, create the fake buyer order with commission. Other orders are left for the regular flow.
    Documents are created only for orders from the last PROM_COMMISSION_BACKFILL_DAYS. Orders from the last
    PROM_COMMISSION_ALERT_DAYS that are finished but still have no commission in 1C are sent to Telegram.
    """
    now = datetime.now(timezone.utc)
    create_since = now - timedelta(days=constants.PROM_COMMISSION_BACKFILL_DAYS)
    check_since = now - timedelta(days=max(constants.PROM_COMMISSION_ALERT_DAYS, constants.PROM_COMMISSION_BACKFILL_DAYS))
    with session.begin():
        prom_orders = (
            session
            .query(PromOrderDB)
            .filter(
                PromOrderDB.ordered_at >= check_since,
                or_(PromOrderDB.cpa_commission > 0, PromOrderDB.order_commission > 0),
            )
            .all()
        )
        keys = [key for p in prom_orders for key in (str(p.order_id), f'{p.order_id}_oc')]
        existing_keys = {key for (key,) in session.query(Order1CDB.key_crm_id).filter(Order1CDB.key_crm_id.in_(keys))}

        candidates = []  # plain values: ORM objects expire after commit
        for p in prom_orders:
            cpa_key, oc_key = str(p.order_id), f'{p.order_id}_oc'
            # refunded CPA nets to zero on Prom, booking it would only add a commission + return pair
            cpa_missing = p.cpa_commission > 0 and not p.cpa_is_refunded and cpa_key not in existing_keys
            # fake buyer order flow books order commission under the plain key, so check both keys
            oc_missing = p.order_commission > 0 and oc_key not in existing_keys and cpa_key not in existing_keys
            if cpa_missing or oc_missing:
                candidates.append(
                    MissingCommission(
                        prom_order_id=p.order_id,
                        shop=p.shop,
                        prom_status=p.status,
                        can_create=p.ordered_at >= create_since,
                        cpa_missing=cpa_missing,
                        oc_missing=oc_missing,
                        amount=(p.cpa_commission if cpa_missing else 0) + (p.order_commission if oc_missing else 0),
                    )
                )

    created = 0
    alerts = []
    for c in candidates:
        order_title = f'{c.shop}:{c.prom_order_id}'
        try:
            crm_order_dict = find_crm_order_by_prom_id(c.prom_order_id)
        except Exception as e:
            logger.info(f'Commission backfill: failed to find CRM order for {order_title} | {e}')
            continue
        if crm_order_dict is None:
            logger.info(f'Commission backfill: CRM order not found for {order_title}')
            if c.prom_status in (PromStatus.SUCCESS, PromStatus.CANCELLED):
                alerts.append((c, None, 'заказа нет в CRM'))
            continue
        crm_order_id = crm_order_dict['id']

        with session.begin():
            buyer_order_in_1c = (
                session
                .query(Order1CDB)
                .filter_by(key_crm_id=str(crm_order_id), parent_id=None, document_type=Document1C.CLIENT_ORDER)
                .first()
            )
            if buyer_order_in_1c is None:
                if c.can_create and backfill_cancelled_order_commission(crm_order_dict, order_title, session, dry_run):
                    created += 1
                    continue
                logger.info(f'Commission backfill: CRM order {crm_order_id} for {order_title} is not in 1C yet')
                if reason := get_not_in_1c_alert_reason(crm_order_dict, now):
                    alerts.append((c, crm_order_id, reason))
                continue

            if not c.can_create:
                alerts.append((c, crm_order_id, 'заказ клиента в 1С, комиссия не проведена'))
                continue

            what = []
            if c.cpa_missing:
                what.append('CPA')
            if c.oc_missing:
                what.append('order commission')
            logger.info(f'Commission backfill: {order_title} CRM {crm_order_id} => {" + ".join(what)} {c.amount}')
            created += 1
            if dry_run:
                continue
            prom_order = session.get(PromOrderDB, c.prom_order_id)
            manager = get_document_manager(get_crm_order_manager(crm_order_dict), prom_order)
            make_prom_commission_orders(
                prom_order, str(crm_order_id), manager, session, include_cpa=c.cpa_missing, include_oc=c.oc_missing
            )

    logger.info(f'Commission backfill finished: {created} orders {"would be " if dry_run else ""}processed')
    send_missing_commissions_alert(alerts, dry_run)


@dataclass(slots=True)
class MissingCommission:
    prom_order_id: int
    shop: str
    prom_status: PromStatus
    can_create: bool  # order is recent enough to create 1C documents automatically
    cpa_missing: bool
    oc_missing: bool
    amount: float


def get_not_in_1c_alert_reason(crm_order_dict: dict, now: datetime) -> Optional[str]:
    """
    Orders still in work (e.g. in production for weeks) are not reported. Completed orders are reported at once:
    the manager forgot to send them to 1C. Cancelled ones only after PROM_CANCELLED_ALERT_DELAY_DAYS, when Prom
    won't refund the commission anymore and the fake order should have been created automatically.
    """
    status_group = crm_order_dict['status_group_id']
    if status_group == constants.CRM_ORDER_COMPLETED_STAGE_GROUP_ID:
        return 'заказ выполнен, но не отправлен в 1С (нет отметки «Заказ 1С»)'
    if status_group == constants.CRM_ORDER_CANCELLED_STAGE_GROUP_ID:
        changed_at = crm_order_dict.get('status_changed_at') or crm_order_dict.get('updated_at')
        try:
            cancelled_days = (now - datetime.fromisoformat(changed_at)).days
        except (TypeError, ValueError):
            cancelled_days = constants.PROM_CANCELLED_ALERT_DELAY_DAYS
        if cancelled_days >= constants.PROM_CANCELLED_ALERT_DELAY_DAYS:
            return (
                f'заказ отменён в CRM {cancelled_days} дн. назад, по нашей базе Prom комиссию не вернул, '
                f'фиктивный заказ не создан'
            )
    return None


def send_missing_commissions_alert(alerts: list[tuple[MissingCommission, Optional[int], str]], dry_run: bool) -> None:
    if not alerts:
        return
    total = round(sum(c.amount for c, _, _ in alerts), 2)
    lines = [f'Комиссии Prom без документа в 1С: {len(alerts)} заказ(ов) на {total} грн']
    for c, crm_order_id, reason in sorted(alerts, key=lambda a: (a[0].shop, a[0].prom_order_id)):
        crm_link = f'https://ukrsalon.keycrm.app/app/orders/view/{crm_order_id}' if crm_order_id else 'нет в CRM'
        lines.append(f'\n{c.shop} {c.prom_order_id} — {round(c.amount, 2)} грн\n{reason}\nCRM: {crm_link}')
    text = '\n'.join(lines)
    logger.info(f'Commission backfill: alert => {text}')
    if not dry_run:
        send_service_tg_message(text)


def make_postupleniye_for_commission_order(commission_order: Order1CSupplierPromCommissionOrder, session: Session):
    postupleniye = Order1CPostupleniye(
        key_crm_id=commission_order.key_crm_id,
        parent_id=commission_order.key_crm_id,
        supplier=commission_order.supplier,
        products=commission_order.products,
        manager=commission_order.manager,
    )
    if add_order_to_db(postupleniye, session):
        create_json_file(postupleniye)


def get_cpa_commission_key(prom_order_id: int, session: Session) -> str:
    """CPA commission booked again after a reverted refund lives under <id>_rc, a new refund must return it."""
    rebooked_key = f'{prom_order_id}{CPA_REBOOKED_SUFFIX}'
    rebooked = (
        session
        .query(Order1CDB)
        .filter_by(key_crm_id=rebooked_key, document_type=Document1C.POSTUPLENIYE_TOVAROV)
        .first()
    )
    return rebooked_key if rebooked is not None else str(prom_order_id)


def make_vozvrat_tovarov_for_commission_posupleniye(prom_cpa_refund: PromCPARefundOutbox, session: Session):
    key = get_cpa_commission_key(prom_cpa_refund.order_id, session)
    commission = session.query(Order1CDB).filter_by(key_crm_id=key, document_type=Document1C.SUPPLIER_ORDER).first()
    return_tovarov = Order1CReturnTovarov(
        key_crm_id=key,
        parent_id=key,
        supplier=f'Просейл {prom_cpa_refund.shop}',
        products=[ProductCommissionProSale(price=prom_cpa_refund.cpa_commission)],
        manager=get_later_document_manager(commission and commission.parent_id, prom_cpa_refund.order_id, session),
    )
    if add_order_to_db(return_tovarov, session):
        create_json_file(return_tovarov)


def rebook_commission_after_refund_revert(revert: PromCPARefundRevertOutbox, session: Session) -> None:
    """
    Prom reverted the CPA refund (it refunded only a duplicate charge), but the 1C return was already created.
    The return can't be undone through the exchange folder, so the commission is booked again under <id>_rc:
    commission + return + commission = the commission Prom kept.
    """
    key = str(revert.order_id)
    has_return = (
        session.query(Order1CDB).filter_by(key_crm_id=key, document_type=Document1C.RETURN_TOVAROV).first()
    )
    if has_return is None:
        logger.info(f'CPA refund of {revert.shop}:{key} reverted, but no 1C return was created, nothing to book')
        return
    commission = session.query(Order1CDB).filter_by(key_crm_id=key, document_type=Document1C.SUPPLIER_ORDER).first()
    commission_order = Order1CSupplierPromCommissionOrder(
        key_crm_id=f'{key}{CPA_REBOOKED_SUFFIX}',
        parent_id=commission.parent_id if commission is not None else key,
        supplier=f'Просейл {revert.shop}',
        products=[ProductCommissionProSale(price=revert.cpa_commission)],
        shop=revert.shop,
        manager=get_later_document_manager(commission and commission.parent_id, revert.order_id, session),
    )
    logger.info(f'CPA refund of {revert.shop}:{key} reverted by Prom, booking the commission again')
    process_new_supplier_order(commission_order, session)
    make_postupleniye_for_commission_order(commission_order, session)


def update_crm_order(order: Order1CBuyer):
    if not IS_PRODUCTION_SERVER:
        return
    data = {
        'products': [product.model_dump(include={'sku', 'price'}) for product in order.products],
        'discount_amount': 0,
    }
    try:
        crm.update_order(order_id=order.key_crm_id, data=data)
    except Exception as e:
        logger.error(f'Error updating crm order {order.key_crm_id}: {e}')


def is_order_cancelled(order: Order1CBuyer) -> bool:
    return order.stage_group_id == constants.CRM_ORDER_CANCELLED_STAGE_GROUP_ID


def is_prom_order_cancelled_and_has_unreturned_CPA_commission(prom_order: PromOrderDB) -> bool:
    return (
        prom_order.status == PromStatus.CANCELLED and prom_order.cpa_commission > 0 and not prom_order.cpa_is_refunded
    )


def is_prom_order_cancelled_and_has_order_commission(prom_order: PromOrderDB) -> bool:
    return prom_order.status == PromStatus.CANCELLED and prom_order.order_commission > 0


def make_fake_order_documents(
    order: Order1CBuyer, supplier_order: Order1CSupplier, session: Session
) -> Optional[str]:
    """
    A fake order must pass the 1C margin filters, so that the loss from the kept Prom commission shows up as
    negative margin: the fake client order gets a realization and a client return, the fake supplier order gets
    a receipt and a supplier return (the fake goods are sold and returned, only the commission remains).
    Returns the name of the realization JSON file, None if it was sent before. 1C creates its own receipt and
    realization without numbers when it gets a TTN, so the TTN of the fake supplier order goes to 1C only after
    1C has taken the realization file (send_supplier_order_update(wait_for=...)).
    """
    manager = order.manager or FINANCIER_MANAGER  # the caller sets it by get_document_manager
    realization = Order1CRealization(
        key_crm_id=order.key_crm_id, parent_id=order.key_crm_id, shop=order.shop, products=[FakeProductBuyer()],
        manager=manager,
    )
    documents = [
        realization,
        Order1CReturnTovarovClient(key_crm_id=order.key_crm_id, parent_id=order.key_crm_id, shop=order.shop,
                                   products=[FakeProductBuyer()], manager=manager),
        Order1CPostupleniye(key_crm_id=supplier_order.key_crm_id, parent_id=supplier_order.key_crm_id,
                            shop=order.shop, supplier=FAKE_SUPPLIER, products=[FakeProductSupplier()],
                            manager=manager),
        Order1CReturnTovarov(key_crm_id=supplier_order.key_crm_id, parent_id=supplier_order.key_crm_id,
                             shop=order.shop, supplier=FAKE_SUPPLIER, products=[FakeProductSupplier()],
                             manager=manager),
    ]
    realization_file = None
    for document in documents:
        if add_order_to_db(document, session):
            json_file = create_json_file(document)
            if document is realization:
                realization_file = json_file
    return realization_file


def check_and_process_unreturned_commission(order: Order1CBuyer, order_dict: dict, session: Session) -> None:
    prom_order = session.query(PromOrderDB).filter_by(order_id=order.source_uuid).first()
    if prom_order is None:
        return

    products = []
    if is_prom_order_cancelled_and_has_unreturned_CPA_commission(prom_order):
        products.append(ProductCommissionProSale(price=prom_order.cpa_commission))
    if is_prom_order_cancelled_and_has_order_commission(prom_order):
        products.append(ProductCommissionProSaleForOrder(price=prom_order.order_commission))

    if products:
        logger.info(
            f'Start processing unreturned CPA commission or order commission for order {order.key_crm_id} ({prom_order.shop}: {order.source_uuid})'
        )
        manager = get_document_manager(order.manager, prom_order)  # a cancelled order may have no manager in CRM
        order.products = [FakeProductBuyer()]
        order.proveden = True
        order.manager = manager
        msg =f'Заказ для учёта комиссии за заказ пром и (возможно) невозвращенной комиссии по просейл по заказу {prom_order.shop}: {order.source_uuid}'
        order.manager_comment = f'{order.manager_comment}\n{msg}' if order.manager_comment else msg
        process_new_buyer_order(order, session)

        supplier_order = Order1CSupplier(**order_dict)
        supplier_order.products = [FakeProductSupplier()]
        supplier_order.proveden = True  # parsed from the cancelled CRM order it would be False
        supplier_order.supplier = FAKE_SUPPLIER
        supplier_order.manager = manager
        supplier_order.tracking_code = TTN_SENT_BY_CAR
        supplier_order.send_sms = False
        process_new_supplier_order(supplier_order, session, send_update=False)
        realization_file = make_fake_order_documents(order, supplier_order, session)
        send_supplier_order_update(supplier_order, wait_for=[realization_file] if realization_file else [])

        commission_order = Order1CSupplierPromCommissionOrder(
            key_crm_id=f'{prom_order.order_id}',
            parent_id=order.key_crm_id,
            supplier=f'Просейл {prom_order.shop}',
            products=products,
            shop=prom_order.shop,
            manager=manager,
        )
        process_new_supplier_order(commission_order, session)
        make_postupleniye_for_commission_order(commission_order, session)
        mark_cancelled_after_1c_handled(order.key_crm_id, prom_order.order_id, session, is_fake_order=True)


CPA_REBOOKED_SUFFIX = '_rc'  # CPA commission booked again after Prom reverted its refund

PROM_COMMISSION_KINDS = {
    '': ('ProSale', 'cpa_commission'),
    '_oc': ('оплата за заказ', 'order_commission'),
    '_fd': ('доставка', 'delivery_commission'),
    CPA_REBOOKED_SUFFIX: ('ProSale, проведена повторно', 'cpa_commission'),
}


def mark_cancelled_after_1c_handled(crm_order_id: str, prom_order_id: int, session: Session, is_fake_order: bool):
    if session.get(CancelledAfter1CNoticeDB, str(crm_order_id)) is None:
        session.add(
            CancelledAfter1CNoticeDB(
                crm_order_id=str(crm_order_id), prom_order_id=prom_order_id, is_fake_order=is_fake_order
            )
        )
        session.flush()


def is_status_changed_since(order_dict: dict, since: Optional[datetime]) -> bool:
    changed_at = order_dict.get('status_changed_at')
    if since is None or not changed_at:
        return False
    try:
        return datetime.fromisoformat(changed_at) >= since
    except ValueError:
        return False


def get_prom_commission_keys_in_1c(prom_order_id: int, crm_order_id: str, session: Session) -> list[str]:
    keys = [f'{prom_order_id}{suffix}' for suffix in PROM_COMMISSION_KINDS]
    rows = (
        session
        .query(Order1CDB.key_crm_id)
        .filter(
            Order1CDB.document_type == Document1C.SUPPLIER_ORDER,
            Order1CDB.parent_id == str(crm_order_id),
            Order1CDB.key_crm_id.in_(keys),
        )
        .all()
    )
    return sorted(row.key_crm_id for row in rows)


def format_fake_price(product: FakeProductBuyer) -> str:
    return f'{product.quantity:g} шт × {product.price:g} грн'.replace('.', ',')


def make_cancelled_after_1c_text(crm_order_id: str, prom_order: PromOrderDB, commission_keys: list[str]) -> str:
    lines = [
        '⚠ Заказ отменён после выгрузки в 1С',
        f'Заказ CRM {crm_order_id} (Prom {prom_order.shop} {prom_order.order_id})',
        f'https://ukrsalon.keycrm.app/app/orders/view/{crm_order_id}',
        '',
        f'В 1С к нему есть комиссия Prom, поставщик «Просейл {prom_order.shop}»:',
    ]
    for key in commission_keys:
        name, field = PROM_COMMISSION_KINDS[key.removeprefix(str(prom_order.order_id))]
        amount = f'{getattr(prom_order, field):.2f}'.replace('.', ',')
        lines.append(f'• {key} — {name} {amount} грн')
    lines += [  # the same result as the fake order flow (FakeProductBuyer, FakeProductSupplier, FAKE_SUPPLIER)
        '',
        'Не удаляйте этот заказ в 1С — вместе с ним удалится комиссия. Вместо удаления:',
        f'1. В заказе клиента {crm_order_id} замените все товары на «{FakeProductBuyer().name}» '
        f'({format_fake_price(FakeProductBuyer())}) и проведите.',
        f'2. В заказе поставщику {crm_order_id} поставьте поставщика «{FAKE_SUPPLIER}» и замените товары '
        f'на «{FakeProductSupplier().name}» ({format_fake_price(FakeProductSupplier())}).',
        f'3. Документы «Просейл {prom_order.shop}» не трогайте. Если Prom вернёт комиссию, '
        f'возврат придёт в 1С автоматически.',
    ]
    return '\n'.join(lines)


def get_order_manager_tg(order_dict: dict, claimed_by_name: Optional[str]) -> Optional[int]:
    """Telegram id of the order manager in CRM, or else of the manager who claimed the Prom order in the bot."""
    crm_manager_id = (order_dict.get('manager') or {}).get('id') or order_dict.get('manager_id')
    if crm_manager_id in constants.manager_crm_to_tg:
        return constants.manager_crm_to_tg[crm_manager_id]
    manager_tg_by_name = {name: tg for tg, name in constants.managers.items()}
    return manager_tg_by_name.get(claimed_by_name)


def notify_cancelled_after_1c(order: Order1CBuyer, order_dict: dict, session: Session, since: Optional[datetime]):
    """
    When an order already sent to 1C is cancelled, the client order may be deleted in 1C together with its
    subordinate documents, including the Prom commission which Prom keeps. The script can't see 1C, so the order
    manager is warned once, at the moment of cancellation, not to delete the commission documents.
    If the manager can't be found, the message goes to admin only.
    """
    if not order.source_uuid or not is_status_changed_since(order_dict, since):
        return
    if session.get(CancelledAfter1CNoticeDB, str(order.key_crm_id)) is not None:
        return  # already notified, or the commission was created by the fake order flow
    commission_keys = get_prom_commission_keys_in_1c(order.source_uuid, order.key_crm_id, session)
    prom_order = session.query(PromOrderDB).filter_by(order_id=order.source_uuid).first()
    if not commission_keys or prom_order is None:
        return
    mark_cancelled_after_1c_handled(order.key_crm_id, prom_order.order_id, session, is_fake_order=False)
    text = make_cancelled_after_1c_text(order.key_crm_id, prom_order, commission_keys)
    manager_tg = get_order_manager_tg(order_dict, prom_order.claimed_by_name)
    if manager_tg is None:
        text = f'Менеджер заказа не определён — перешлите ответственному.\n\n{text}'
    logger.info(f'Order {order.key_crm_id} cancelled after it was sent to 1C, manager {manager_tg} notified => {text}')
    send_salon_bot_message(text, [manager_tg] if manager_tg else [])


PROM_CPA_NOT_SHIPPED = 'not_shipped'
PROM_CPA_RECEIVED_CANCELLED = 'received_cancelled'
PROM_TTN_NOT_SHIPPED_STATUSES = (None, 'initial')  # no TTN status yet, or TTN created but not handed to the carrier
PROM_TTN_RECEIVED_STATUS = 'delivered'  # buyer received the parcel
PROM_CPA_NOTICE_STATUSES = (PromStatus.NEW, PromStatus.ACCEPTED, PromStatus.PAID, PromStatus.CANCELLED)


@dataclass
class PromCPANoticeCandidate:
    order_id: int
    shop: str
    kind: str
    ordered_day: date
    claimed_by_name: Optional[str]


def format_uah(amount: float) -> str:
    return f'{amount:,.2f}'.replace(',', ' ').replace('.', ',') + ' ₴'


def get_prom_cpa_refund_deadline(ordered_day: date) -> date:
    """Last day to cancel an unshipped order so that Prom returns ProSale commission itself (order day = day 1)."""
    return ordered_day + timedelta(days=constants.PROM_CPA_AUTO_REFUND_DAYS - 1)


def make_prom_cpa_notice_header(c: PromCPANoticeCandidate, crm_order_id: Optional[int]) -> list[str]:
    lines = [
        f'Магазин: {c.shop}',
        f'Заказ Prom: {c.order_id}',
        f'https://my.prom.ua/cms/order/edit/{c.order_id}',
    ]
    if crm_order_id:
        lines += [f'Заказ CRM: {crm_order_id}', f'https://ukrsalon.keycrm.app/app/orders/view/{crm_order_id}']
    else:
        lines.append('Заказ CRM: не найден')
    return lines


def make_not_shipped_text(c: PromCPANoticeCandidate, crm_order_id: Optional[int], commission: float, today: date) -> str:
    deadline = get_prom_cpa_refund_deadline(c.ordered_day)
    day = (today - c.ordered_day).days + 1
    lines = [
        f'⚠️ Заказ Prom не отправлен уже {day}-й день',
        '',
        *make_prom_cpa_notice_header(c, crm_order_id),
        f'Оформлен: {c.ordered_day:%d.%m.%Y}',
        f'Комиссия ProSale: {format_uah(commission)}',
        '',
        f'Если заказ не состоится — отмените его в CRM не позже {deadline:%d.%m.%Y},',
        f'тогда Prom вернёт комиссию автоматически. С {deadline + timedelta(days=1):%d.%m.%Y} она уже не вернётся.',
        'Если заказ будет отправлен — ничего делать не нужно.',
    ]
    return '\n'.join(lines)


def make_received_cancelled_text(
    c: PromCPANoticeCandidate, crm_order_id: Optional[int], commission: float, ttn: Optional[str]
) -> str:
    lines = [
        '📮 Покупатель забрал посылку, но заказ отменён — нужно письмо в Prom',
        '',
        *make_prom_cpa_notice_header(c, crm_order_id),
        f'Накладная: {ttn or "—"}',
        f'Комиссия ProSale: {format_uah(commission)} — автоматически Prom её не вернёт.',
        '',
        f'Отправьте письмо не позже {constants.PROM_REFUND_EMAIL_DAYS} дней с даты получения посылки покупателем.',
        '',
        f'Кому: {constants.PROM_REFUND_EMAIL}',
        f'Тема: Повернення комісії за замовленням №{c.order_id}',
        '',
        'Доброго дня!',
        f'Просимо повернути комісію за замовленням №{c.order_id}.',
        'Покупець отримав замовлення __.__.____ та повернув товар.',
        'Зворотна ЕН: ____',
        'Квитанція про повернення коштів покупцю — у вкладенні.',
        f'ID компанії: {prom_company_ids[c.shop]}',
        '',
        'Дякуємо!',
        '',
        'Обязательно:',
        '• приложите квитанцию о возврате денег покупателю;',
        '• ФИО и телефон отправителя в обратной накладной должны совпадать с покупателем в заказе.',
    ]
    return '\n'.join(lines)


def find_prom_cpa_notice_candidates(session: Session, today: date) -> list[PromCPANoticeCandidate]:
    """
    Prom orders with ProSale commission not refunded yet, which may need a notice: active orders on the days
    from PROM_CPA_NOT_SHIPPED_NOTICE_DAY till the auto refund deadline, and recently cancelled orders.
    Whether the order is shipped or received is checked later with Prom API.
    """
    since = datetime.now(timezone.utc) - timedelta(
        days=max(constants.PROM_CPA_RECEIVED_NOTICE_DAYS, constants.PROM_CPA_AUTO_REFUND_DAYS)
    )
    with session.begin():
        prom_orders = (
            session
            .query(PromOrderDB)
            .filter(
                PromOrderDB.ordered_at >= since,
                PromOrderDB.cpa_commission > 0,
                PromOrderDB.cpa_is_refunded.isnot(True),
                PromOrderDB.status.in_(PROM_CPA_NOTICE_STATUSES),
            )
            .all()
        )
        order_ids = [p.order_id for p in prom_orders]
        noticed = set()
        if order_ids:
            rows = session.query(PromCPANoticeDB.order_id, PromCPANoticeDB.kind).filter(
                PromCPANoticeDB.order_id.in_(order_ids)
            )
            noticed = {(row.order_id, row.kind) for row in rows}

        candidates = []  # plain values: ORM objects expire after commit
        for p in prom_orders:
            ordered_day = p.ordered_at.astimezone().date()
            if p.status == PromStatus.CANCELLED:
                kind = PROM_CPA_RECEIVED_CANCELLED
            elif (
                ordered_day + timedelta(days=constants.PROM_CPA_NOT_SHIPPED_NOTICE_DAY - 1)
                <= today
                <= get_prom_cpa_refund_deadline(ordered_day)
            ):
                kind = PROM_CPA_NOT_SHIPPED
            else:
                continue
            if (p.order_id, kind) not in noticed:
                candidates.append(PromCPANoticeCandidate(p.order_id, p.shop, kind, ordered_day, p.claimed_by_name))
    return candidates


def send_prom_cpa_notices(session: Session) -> None:
    """
    Prom keeps ProSale commission of a cancelled order in two cases, and the order manager is warned once for each:
    - the order is not shipped and is cancelled later than PROM_CPA_AUTO_REFUND_DAYS after ordering: warn on
      PROM_CPA_NOT_SHIPPED_NOTICE_DAY to cancel it in CRM in time (CRM passes the cancellation to Prom);
    - the buyer received the parcel and the order was cancelled: Prom returns the commission only by email
      within PROM_REFUND_EMAIL_DAYS after receiving, so the message carries the email template.
    If the manager can't be found, the message goes to admin only.
    """
    today = datetime.now().date()
    for c in find_prom_cpa_notice_candidates(session, today):
        order_title = f'{c.shop}:{c.order_id}'
        try:
            prom_order = prom_clients[c.shop].get_order(c.order_id)
        except Exception as e:
            logger.info(f'Prom commission notice: failed to get Prom order {order_title} | {e}')
            continue
        cpa = prom_order.get('cpa_commission') or {}
        commission = float(cpa.get('amount') or 0)
        if commission <= 0 or cpa.get('is_refunded'):
            continue
        delivery = prom_order.get('delivery_provider_data') or {}
        ttn, ttn_status = delivery.get('declaration_number'), delivery.get('unified_status')
        prom_status = prom_order.get('status')
        if c.kind == PROM_CPA_NOT_SHIPPED:
            is_shipped = bool(ttn) and ttn_status not in PROM_TTN_NOT_SHIPPED_STATUSES
            if prom_status in ('canceled', 'delivered') or is_shipped:
                continue
        elif prom_status != 'canceled' or ttn_status != PROM_TTN_RECEIVED_STATUS:
            continue

        try:
            crm_order = find_crm_order_by_prom_id(c.order_id)
        except Exception as e:
            logger.info(f'Prom commission notice: failed to find CRM order for {order_title} | {e}')
            continue
        crm_order_id = crm_order['id'] if crm_order else None
        if c.kind == PROM_CPA_NOT_SHIPPED:
            text = make_not_shipped_text(c, crm_order_id, commission, today)
        else:
            text = make_received_cancelled_text(c, crm_order_id, commission, ttn)
        manager_tg = get_order_manager_tg(crm_order or {}, c.claimed_by_name)
        if manager_tg is None:
            text = f'Менеджер заказа не определён — перешлите ответственному.\n\n{text}'
        with session.begin():
            session.add(PromCPANoticeDB(order_id=c.order_id, kind=c.kind, shop=c.shop))
        logger.info(f'Prom commission notice {c.kind} for {order_title}, manager {manager_tg} notified => {text}')
        send_salon_bot_message(text, [manager_tg] if manager_tg else [])


def run_prom_cpa_notices(session: Session) -> None:
    global last_prom_cpa_notice_check
    now = datetime.now()
    start_hour, end_hour = constants.PROM_CPA_NOTICE_HOURS
    if not start_hour <= now.hour < end_hour:
        return
    check_interval = timedelta(minutes=constants.PROM_CPA_NOTICE_CHECK_MINUTES)
    if last_prom_cpa_notice_check is not None and now - last_prom_cpa_notice_check < check_interval:
        return
    last_prom_cpa_notice_check = now
    try:
        with redirect_stdout(rich_log.console_to_rich_log_redirector):
            send_prom_cpa_notices(session)
    except Exception as e:
        logger.error(f'Prom commission notices failed: {e}')


PROM_CPA_REFUNDED = 'refunded'


def find_kept_cpa_orders(session: Session) -> list[PromCPANoticeCandidate]:
    """Cancelled Prom orders from the last PROM_CPA_REFUND_RECHECK_DAYS with the ProSale commission kept by our DB."""
    since = datetime.now(timezone.utc) - timedelta(days=constants.PROM_CPA_REFUND_RECHECK_DAYS)
    with session.begin():
        prom_orders = (
            session
            .query(PromOrderDB)
            .filter(
                PromOrderDB.ordered_at >= since,
                PromOrderDB.status == PromStatus.CANCELLED,
                PromOrderDB.cpa_commission > 0,
                PromOrderDB.cpa_is_refunded.isnot(True),
            )
            .all()
        )
        return [  # plain values: ORM objects expire after commit
            PromCPANoticeCandidate(
                p.order_id, p.shop, PROM_CPA_REFUNDED, p.ordered_at.astimezone().date(), p.claimed_by_name
            )
            for p in prom_orders
        ]


def book_missed_cpa_refund(c: PromCPANoticeCandidate, commission: float, session: Session) -> bool:
    """Mark the commission refunded and queue the 1C return, as process_prom_orders does for a refund it sees.
    Returns False if process_prom_orders has already done it."""
    with session.begin():
        prom_order = session.get(PromOrderDB, c.order_id)
        if prom_order is None or prom_order.cpa_is_refunded:
            return False
        prom_order.cpa_is_refunded = True
        if session.get(PromCPARefundOutbox, c.order_id) is None:
            session.add(PromCPARefundOutbox(order_id=c.order_id, shop=c.shop, cpa_commission=commission))
    return True


def make_cpa_refunded_text(c: PromCPANoticeCandidate, crm_order_id: Optional[int], commission: float) -> str:
    lines = [
        '✅ Prom вернул комиссию ProSale по отменённому заказу',
        '',
        *make_prom_cpa_notice_header(c, crm_order_id),
        f'Комиссия ProSale: {format_uah(commission)}',
        '',
        f'Возврат комиссии поставщику «Просейл {c.shop}» скрипт проведёт в 1С сам.',
    ]
    return '\n'.join(lines)


def recheck_prom_cpa_refunds(session: Session) -> None:
    """
    Prom refunds a kept ProSale commission (e.g. after the manager's email for a received and cancelled order)
    without changing the order's date_modified. process_prom_orders reads only orders modified within
    PROM_TIME_INTERVAL_TO_CHECK_MIN, so it never sees such a refund, and the commission stays booked in 1C.
    So every cancelled order whose commission our DB counts as kept is asked for with Prom API directly.
    A refund is booked only when two checks in a row see it: when Prom refunds only a duplicate charge, the order
    shows is_refunded=true for a while and then false again (see process_prom_orders.process_cpa_refund_revert).
    The order goes to prom_cpa_queue, and process_cpa_refunds creates the 1C return as for any other refund.
    """
    global prom_cpa_refunds_seen
    seen_now = set()
    for c in find_kept_cpa_orders(session):
        order_title = f'{c.shop}:{c.order_id}'
        try:
            prom_order = prom_clients[c.shop].get_order(c.order_id)
        except Exception as e:
            logger.info(f'Prom commission refund re-check: failed to get Prom order {order_title} | {e}')
            if c.order_id in prom_cpa_refunds_seen:
                seen_now.add(c.order_id)
            continue
        cpa = prom_order.get('cpa_commission') or {}
        commission = float(cpa.get('amount') or 0)
        if commission <= 0 or not cpa.get('is_refunded'):
            continue
        if c.order_id not in prom_cpa_refunds_seen:
            seen_now.add(c.order_id)
            logger.info(
                f'Prom commission refund re-check: {order_title} refunded {commission}, waiting for the next check'
            )
            continue
        if not book_missed_cpa_refund(c, commission, session):
            continue

        try:
            crm_order = find_crm_order_by_prom_id(c.order_id)
        except Exception as e:
            logger.info(f'Prom commission refund re-check: failed to find CRM order for {order_title} | {e}')
            crm_order = None
        crm_order_id = crm_order['id'] if crm_order else None
        text = make_cpa_refunded_text(c, crm_order_id, commission)
        manager_tg = get_order_manager_tg(crm_order or {}, c.claimed_by_name)
        if manager_tg is None:
            text = f'Менеджер заказа не определён — перешлите ответственному.\n\n{text}'
        logger.info(
            f'Prom commission refund re-check: {order_title} refund queued, manager {manager_tg} notified => {text}'
        )
        send_salon_bot_message(text, [manager_tg] if manager_tg else [])
    prom_cpa_refunds_seen = seen_now


def run_prom_cpa_refund_recheck(session: Session) -> None:
    global last_prom_cpa_refund_recheck
    now = datetime.now()
    start_hour, end_hour = constants.PROM_CPA_NOTICE_HOURS
    if not start_hour <= now.hour < end_hour:
        return
    check_interval = timedelta(minutes=constants.PROM_CPA_REFUND_RECHECK_MINUTES)
    if last_prom_cpa_refund_recheck is not None and now - last_prom_cpa_refund_recheck < check_interval:
        return
    last_prom_cpa_refund_recheck = now
    try:
        with redirect_stdout(rich_log.console_to_rich_log_redirector):
            recheck_prom_cpa_refunds(session)
    except Exception as e:
        logger.error(f'Prom commission refund re-check failed: {e}')


def is_product_of_sms_rule(product: ProductBuyer, rule: constants.ProductSmsRule) -> bool:
    """The product name is the parsed one: from the product feed by SKU (Ukrainian), else as in CRM."""
    if not (rule.sku_prefix or rule.sku_part) or not (rule.words or rule.name_parts):
        return False  # an incomplete rule would match far too many products
    sku = (product.sku or '').casefold()
    if not sku.startswith(rule.sku_prefix.casefold()) or rule.sku_part.casefold() not in sku:
        return False
    name = product.name.casefold()
    name_words = get_name_words(product.name)
    return (
        all(part.casefold() in name for part in rule.name_parts)
        and all(word.casefold() in name_words for word in rule.words)
        and not any(word.casefold() in name_words for word in rule.exclude_words)
        and not any(part.casefold() in name for part in rule.exclude_name_parts)
    )


def find_order_sms_rules(order: Order1CBuyer) -> list[constants.ProductSmsRule]:
    return [
        rule
        for rule in constants.PRODUCT_SMS_RULES
        if any(is_product_of_sms_rule(product, rule) for product in order.products)
    ]


def is_order_ready_for_product_sms(order_dict: dict) -> bool:
    if order_dict['status_group_id'] in constants.PRODUCT_SMS_EXCLUDED_STAGE_GROUP_IDS:
        return False
    created_day = datetime.fromisoformat(order_dict['created_at']).astimezone().date()  # local (Kyiv) day
    return created_day >= constants.PRODUCT_SMS_ORDERS_CREATED_FROM


def get_product_sms_root_id(order_dict: dict, crm_orders: list[dict]) -> int:
    if order_dict['parent_id'] is None:
        return order_dict['id']
    if order_dict['id'] not in product_sms_root_ids:
        product_sms_root_ids[order_dict['id']] = find_root_order_id(order_dict, crm_orders)
    return product_sms_root_ids[order_dict['id']]


def get_product_sms_phone(order: Order1CBuyer) -> Optional[str]:
    """The recipient's phone if the order has another recipient, else the buyer's, as for TTN SMS."""
    return order.shipping.recipient_phone or (order.buyer.phone if order.buyer else None)


def queue_product_sms(order: Order1CBuyer, order_dict: dict, crm_orders: list[dict], session: Session) -> None:
    """
    Adds the product SMS of constants.PRODUCT_SMS_RULES to sent_sms, once per root CRM order and rule; send_product_sms
    sends them. Each CRM order is checked on its own products and stage: a supplier sub-order often holds the product
    and moves through the stages apart from the root order. Errors are only logged (once per order while it keeps
    changing) and never stop the 1C sync.
    """
    try:
        rules = find_order_sms_rules(order)
        if not rules or not is_order_ready_for_product_sms(order_dict):
            return
        with session.begin_nested():
            root_id = str(get_product_sms_root_id(order_dict, crm_orders))
            new_rules = [rule for rule in rules if session.get(SentSmsDB, (root_id, rule.key)) is None]
            if not new_rules:
                return
            phone = get_product_sms_phone(order)
            if not phone:
                if order_dict['id'] not in product_sms_reported_orders:
                    product_sms_reported_orders.add(order_dict['id'])
                    logger.info(f'Product SMS skipped for order {order.key_crm_id}: no phone')
                return
            for rule in new_rules:
                session.add(
                    SentSmsDB(
                        crm_order_id=root_id,
                        rule=rule.key,
                        product_order_id=order.key_crm_id,
                        shop_sql_id=order.shop_sql_id,
                        phone=phone,
                    )
                )
                logger.info(f'Product SMS {rule.key} queued for order {root_id} (product in order {order.key_crm_id})')
            session.flush()
    except Exception as e:
        log = logger.warning if order_dict['id'] in product_sms_reported_orders else logger.error
        product_sms_reported_orders.add(order_dict['id'])
        log(f'Product SMS: failed to queue SMS for CRM order {order_dict["id"]}: {e}')


class ProductSmsNotSendable(Exception):
    """The SMS can never be sent as it is (its rule is gone, the text is too long), so it isn't tried again."""


def get_short_link(long_url: str, session: Session) -> str:
    if short_url := constants.SHORT_LINKS.get(long_url):
        return short_url
    if link := session.get(ShortLinkDB, long_url):
        return link.short_url
    short_url = shorten(long_url)
    session.add(ShortLinkDB(long_url=long_url, short_url=short_url))
    session.flush()
    logger.info(f'TinyURL short link {short_url} made for {long_url}')
    return short_url


def count_sms_parts(text: str) -> int:
    """Cyrillic (UCS-2) SMS: 70 characters in one SMS, 67 in each part of a longer one."""
    return 1 if len(text) <= 70 else -(-len(text) // 67)


def get_product_sms_shop_value(values: dict[int, str], shop_sql_id: int, what: str) -> str:
    if shop_sql_id not in values:
        raise ProductSmsNotSendable(f'no {what} of shop {shop_sql_id} in constants')
    return values[shop_sql_id]


def make_product_sms_text(rule: constants.ProductSmsRule, shop_sql_id: int, session: Session) -> str:
    long_url = rule.link
    if '{shop}' in long_url or '{share_host}' in long_url:
        long_url = long_url.format(
            shop=get_product_sms_shop_value(constants.PRODUCT_SMS_SHOP_SLUGS, shop_sql_id, 'page'),
            share_host=get_product_sms_shop_value(constants.PRODUCT_SMS_SHARE_HOSTS, shop_sql_id, 'share subdomain'),
        )
    link = get_short_link(long_url, session) if rule.short_link else long_url
    if rule.link_without_https:
        link = link.removeprefix('https://').removeprefix('http://')
    shop_name = ''
    if '{shop_name}' in rule.text:
        shop_name = get_product_sms_shop_value(constants.PRODUCT_SMS_SHOP_NAMES, shop_sql_id, 'name')
    text = rule.text.format(link=link, shop_name=shop_name)
    if count_sms_parts(text) > constants.PRODUCT_SMS_MAX_PARTS:
        raise ProductSmsNotSendable(
            f'text is {len(text)} characters, {count_sms_parts(text)} SMS, more than {constants.PRODUCT_SMS_MAX_PARTS}; '
            f'fix it in constants.PRODUCT_SMS_RULES: {text}'
        )
    return text


def send_one_product_sms(sms: SentSmsDB, session: Session, now: datetime) -> None:
    title = f'Product SMS {sms.rule} for CRM order {sms.crm_order_id}'
    sms.tries += 1
    sms.last_try_at = now
    try:
        rule = product_sms_rules.get(sms.rule)
        if rule is None:
            raise ProductSmsNotSendable('the rule is no longer in constants.PRODUCT_SMS_RULES')
        text = make_product_sms_text(rule, sms.shop_sql_id, session)
        r = send_sms(
            phone=sms.phone, alpha_name=alpha_names[sms.shop_sql_id], text=text, timeout=constants.PRODUCT_SMS_TIMEOUT
        )
        if not is_sms_accepted(r):
            answer = f'HTTP {r.status_code}: {r.text[:300]}' if r is not None else 'no answer'
            raise RuntimeError(f'SMS gateway did not accept the SMS, {answer}')
    except Exception as e:
        sms.last_error = str(e)[:1000]
        if isinstance(e, ProductSmsNotSendable):
            sms.tries = constants.PRODUCT_SMS_MAX_TRIES
        if sms.tries >= constants.PRODUCT_SMS_MAX_TRIES:
            logger.error(f'{title} was not sent to {sms.phone} ({sms.tries} tries), not trying again: {e}')
        else:
            logger.warning(f'{title}: try {sms.tries} failed, will try again | {e}')
        return
    sms.text = text
    sms.sent_at = now
    sms.last_error = None
    logger.info(f'{title} sent to {sms.phone} ({count_sms_parts(text)} SMS) => {text}')


def send_product_sms(session: Session) -> None:
    """Sends the product SMS waiting in sent_sms; a failed one is tried again after PRODUCT_SMS_RETRY_MINUTES."""
    now = datetime.now()
    retry_before = now - timedelta(minutes=constants.PRODUCT_SMS_RETRY_MINUTES)
    with session.begin():
        keys = [
            (sms.crm_order_id, sms.rule)
            for sms in session.query(SentSmsDB)
            .filter(
                SentSmsDB.sent_at.is_(None),
                SentSmsDB.tries < constants.PRODUCT_SMS_MAX_TRIES,
                or_(SentSmsDB.last_try_at.is_(None), SentSmsDB.last_try_at < retry_before),
            )
            .order_by(SentSmsDB.created_at)
        ]
    for key in keys:
        with session.begin():
            send_one_product_sms(session.get(SentSmsDB, key), session, now)


def run_product_sms(session: Session) -> None:
    start_hour, end_hour = constants.PRODUCT_SMS_HOURS
    if not DO_SEND_SMS or not start_hour <= datetime.now().hour < end_hour:
        return  # SMS wait in sent_sms till the allowed hours
    try:
        send_product_sms(session)
    except Exception as e:
        logger.error(f'Product SMS sending failed: {e}')


def read_last_sync_time() -> Optional[datetime]:
    try:
        return datetime.fromisoformat(last_sync_file.read_text(encoding='utf-8').strip())
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.error(f'Cannot read last sync time from {last_sync_file}: {e}')
        return None


def save_last_sync_time(sync_time: datetime) -> None:
    last_sync_file.write_text(sync_time.isoformat(), encoding='utf-8')


def get_sync_start_time(now: datetime) -> datetime:
    """
    Normally CRM changes of the last CRM_MINUTES_INTERVAL_TO_CHECK minutes are read. If the previous successful
    sync was earlier (the script was stopped or failing), start from it, so changes made meanwhile are not lost.
    Catch-up is limited to CRM_MAX_CATCHUP_DAYS.
    """
    start = now - timedelta(minutes=constants.CRM_MINUTES_INTERVAL_TO_CHECK)
    last_sync = read_last_sync_time()
    if last_sync is None:
        return start
    catch_up_start = last_sync - timedelta(minutes=constants.CRM_SYNC_OVERLAP_MINUTES)
    if catch_up_start >= start:
        return start
    earliest = now - timedelta(days=constants.CRM_MAX_CATCHUP_DAYS)
    if catch_up_start < earliest:
        logger.error(
            f'Last successful CRM sync was at {last_sync} UTC, more than {constants.CRM_MAX_CATCHUP_DAYS} days ago. '
            f'Syncing only changes since {earliest} UTC, older changes must be checked manually'
        )
        return earliest
    logger.info(f'Last successful CRM sync was at {last_sync} UTC, catching up CRM changes since {catch_up_start} UTC')
    return catch_up_start


def main():
    now = datetime.now(timezone.utc)
    start_time = get_sync_start_time(now)
    with redirect_stdout(rich_log.console_to_rich_log_redirector):
        crm_orders = get_interval_orders(start=start_time, end=now)
    # crm_orders = get_interval_orders(start=datetime(year=2025, month=7, day=1, tzinfo=timezone.utc), filter_on='created')
    # crm_orders = get_active_orders() + get_orders_by_stage()
    if len(crm_orders) > constants.CRM_MAX_PROCESSING_ORDERS:
        logger.error(f'Too many orders (more than {constants.CRM_MAX_PROCESSING_ORDERS}) to process in CRM')
    release_delayed_json_files()
    with Session_Sync() as session:
        process_orders(crm_orders, session, since=start_time)
        run_prom_cpa_refund_recheck(session)  # before process_cpa_refunds: a found refund is booked in the same run
        process_cpa_refunds(session)
        process_cpa_refund_reverts(session)
        process_delivery_fees(session)
        run_daily_commission_backfill(session)
        run_prom_cpa_notices(session)
        run_product_sms(session)
    save_last_sync_time(now)  # only after all orders of the window were processed without exceptions


def run_daily_commission_backfill(session: Session) -> None:
    global last_commission_backfill_date
    today = datetime.now().date()
    if last_commission_backfill_date == today:
        return
    last_commission_backfill_date = today
    try:
        with redirect_stdout(rich_log.console_to_rich_log_redirector):
            backfill_prom_commissions(session)
    except Exception as e:
        logger.error(f'Commission backfill failed: {e}')


def process_orders(crm_orders: list[dict], session: Session, since: Optional[datetime] = None):
    """since: start of the CRM window; orders cancelled after it may trigger the cancelled-after-1C notice"""
    for order_dict in crm_orders:
        with session.begin():
            try:
                order = Order1CBuyer(**order_dict)
            except Exception as e:
                if order_dict['id'] not in parse_errors_orders_ids:
                    logger.error(f'Error parsing order {order_dict["id"]}: {e} ')
                    parse_errors_orders_ids.append(order_dict['id'])
                continue

            queue_product_sms(order, order_dict, crm_orders, session)

            if not is_order_proper_filled(order) and not is_order_cancelled(order):
                continue  # skip some not properly filled orders

            if not order.parent_id:  # it is Buyer order and POSSIBLY Supplier order
                db_order = session.query(Order1CDB).filter_by(key_crm_id=order.key_crm_id, parent_id=None).first()
                if db_order is None:  # if order doesn't exist in db
                    if is_order_cancelled(order):
                        check_and_process_unreturned_commission(order, order_dict, session)
                        continue
                    # if order.prices_rounded: # uncomment when CRM fixes update
                    #     update_crm_order(order)
                    tree_orders = find_all_tree_orders_any_level(order_dict, crm_orders)
                    tree_products = find_unique_tree_products(tree_orders)
                    extended_order = order.model_copy(deep=True)
                    extended_order.products = [ProductBuyer(**product) for product in tree_products]
                    process_new_buyer_order(extended_order, session)
                    make_supplier_comission_orders(order, session)  # untab this line to process unprocessed commissions
                elif is_order_cancelled(order):
                    notify_cancelled_after_1c(order, order_dict, session, since)

            if order.supplier:  # Supplier present, this is a Supplier order or also a Supplier order
                order = Order1CSupplier(**order_dict)
                db_order = (
                    session
                    .query(Order1CDB)
                    .filter(Order1CDB.key_crm_id == order.key_crm_id, Order1CDB.parent_id.isnot(None))
                    .first()
                )
                if db_order is None:  # if order doesn't exist in db
                    root_id = find_root_order_id(order_dict, crm_orders)
                    order.parent_id = str(root_id)
                    process_new_supplier_order(order=order, session=session)
                else:  # if order exists in db
                    order = Order1CSupplierUpdate(**order_dict)
                    process_existing_supplier_order(order=order, db_order=db_order)


def process_cpa_refunds(session: Session):
    with session.begin():
        all_cpa_refunds = session.query(PromCPARefundOutbox).all()
    for cpa_refund in all_cpa_refunds:
        with session.begin():
            q = session.query(Order1CDB).filter_by(key_crm_id=str(cpa_refund.order_id)).first()
            if q is not None:
                make_vozvrat_tovarov_for_commission_posupleniye(cpa_refund, session)
                session.delete(cpa_refund)


def process_cpa_refund_reverts(session: Session):
    with session.begin():
        reverts = session.query(PromCPARefundRevertOutbox).all()
    for revert in reverts:
        with session.begin():
            rebook_commission_after_refund_revert(revert, session)
            session.delete(revert)


def process_delivery_fees(session: Session):
    with session.begin():
        records = session.query(PromDeliveryCommissionOutbox).all()
    for record in records:
        with session.begin():
            try:
                crm_reply = crm.get_orders(filter={'source_uuid': str(record.order_id)})[0]
                logger.info(f'Successfully got order from CRM for {record.order_id}')
            except Exception as e:
                logger.error(f'Failed to get order from CRM for {record.order_id} | {str(e)}')
                continue
            commission_order = Order1CSupplierPromCommissionOrder(
                key_crm_id=f'{record.order_id}_fd',  # fd = free delivery
                parent_id=str(crm_reply['id']),
                supplier=f'Просейл {record.shop}',
                products=[ProductCommissionProSaleFreeDelivery(price=record.delivery_commission)],
                shop=record.shop,
                manager=get_document_manager(
                    get_crm_order_manager(crm_reply), session.get(PromOrderDB, record.order_id)
                ),
            )
            process_new_supplier_order(commission_order, session)
            make_postupleniye_for_commission_order(commission_order, session)
            session.delete(record)


if __name__ == '__main__':
    rich_log = RichLog(header=f'Синхронизация CRM с 1С - {__file__}', header_style='bold white on cyan')
    logger_init(rich_log=rich_log, log_cut_after='=>')
    logger.info(f'STARTING {__file__}')
    try:
        while True:
            main()
            if not IS_PRODUCTION_SERVER:
                exit(0)
            if reload_file.exists():
                reload_file.unlink(missing_ok=True)
                logger.info(f'SHUTTING DOWN {__file__}')
                exit(0)
            rich_log.sleep(constants.TIME_TO_SLEEP_CRM_1C)
    except Exception as e:
        logger.error(f'Error in {__file__}: {e}')
    finally:
        rich_log.stop()
