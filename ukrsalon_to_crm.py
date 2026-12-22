"""Orders of the Ukrsalon shop -> KeyCRM. A new order is kept in table ukrsalon_orders without key_crm_id and waits
UKRSALON_CLAIM_WAIT_SEC for a manager. Taken in that time («Принять» in the orders bot), it goes to the CRM at once
with that manager as the responsible one; nobody took it: it goes without a manager. Who takes it later sets the
manager in the CRM by hand: KeyCRM takes manager_id only when an order is created and silently ignores it in an update
(PUT /order/{id}, checked 2026-12-22, also on an order without a manager).
Who sends an order:
  - the orders bot, when a manager takes it (send_order_to_crm);
  - the process that got the order from the shop, when the time is over (send_to_crm_after_wait);
  - process_ukrsalon_orders.py every minute: what the first two could not send - the CRM did not answer, the process was
    restarted meanwhile (send_waiting_orders_to_crm)."""

import asyncio
import time
from datetime import datetime, timedelta

import constants
from api.key_crm_api import KeyCRM
from db.db_init_async import Session_async
from db.models import UkrsalonOrderDB
from exceptions import response_details_from_exception
from loguru import logger
from parse.parse_constants import insta_ukrsalon_crm_id, ukrsalon_crm_id
from parse.parse_ukrsalon_order import OrderUkrsalon
from sqlalchemy import select


crm = KeyCRM(constants.CRM_API_KEY)

PRODUCT_MIN_PRICE = 0.01
SOURCE_UUID_TAKEN_ERROR = 'The source uuid has already been taken.'
countdowns: set[asyncio.Task] = set()  # asyncio itself keeps only weak references to tasks
waiting_since: dict[int, float] = {}  # shop_order_id -> when send_waiting_orders_to_crm() first saw it (monotonic)


def replace_zero_price(order: OrderUkrsalon) -> None:
    for product in order.products:
        if product.price == 0:
            product.price = PRODUCT_MIN_PRICE


async def process_crm_errors(errors: dict, order: OrderUkrsalon) -> dict | None:
    source_uuid_errors = errors.get('source_uuid', [])
    if SOURCE_UUID_TAKEN_ERROR not in source_uuid_errors:
        logger.error(f'Got unknown error from CRM for order {order.source_uuid} {errors}')
        return None

    logger.info(f'Error inserting order {order.source_uuid} to CRM: {SOURCE_UUID_TAKEN_ERROR}. Trying to get order from CRM...')
    try:
        crm_orders = await asyncio.to_thread(crm.get_orders, filter={'source_uuid': order.source_uuid})
    except Exception as e:
        logger.error(f'Error getting id {order.source_uuid} from CRM => {e}')
        return None

    if not crm_orders:
        logger.error(f'Error getting id {order.source_uuid} from CRM => empty response')
        return None

    logger.info(f'Successfully got id {order.source_uuid} from CRM')

    return crm_orders[0]


def get_crm_errors_from_exception(e: Exception) -> dict:
    response = getattr(e, 'response', None)
    if response is None:
        return {}

    try:
        data = response.json()
    except ValueError:
        return {}

    if not isinstance(data, dict):
        return {}

    return data.get('errors', {})


async def create_or_get_crm_order(order: OrderUkrsalon) -> dict | None:
    if not constants.IS_PRODUCTION_SERVER:
        return {'id': 1}

    replace_zero_price(order)  # CRM doesn't allow 0 price

    try:
        crm_reply = await asyncio.to_thread(crm.new_order, order.model_dump())
    except Exception as e:
        errors = get_crm_errors_from_exception(e)
        if not errors:
            logger.error(f'Error inserting Ukrsalon order {order.source_uuid} to CRM => {response_details_from_exception(e)}')
            return None
    else:
        errors = crm_reply.get('errors', {})
        if not errors:
            return crm_reply
        # {'errors': {'payments.0.amount': ['The payments.0.amount must be at least 0.01.']}, 'message': 'The payments.0.amount must be at least 0.01.'}

    if 'manager_id' in errors and order.manager_id is not None:  # e.g. the user was blocked in the CRM
        logger.error(
            f'CRM did not take manager {order.manager_id} of Ukrsalon order {order.source_uuid}, sending the order '
            f'without a manager => {errors}'
        )
        order.manager_id = None
        return await create_or_get_crm_order(order)
    return await process_crm_errors(errors, order)


def get_crm_manager_id(claimed_by_name: str | None) -> int | None:
    """KeyCRM user id of the manager who took the order in the orders bot (constants.managers has the bot's names)"""
    if not claimed_by_name:
        return None
    manager_tg = next((tg for tg, name in constants.managers.items() if name == claimed_by_name), None)
    crm_id = next((crm_id for crm_id, tg in constants.manager_crm_to_tg.items() if tg == manager_tg), None)
    if crm_id is None:
        logger.error(f'Manager {claimed_by_name} has no KeyCRM id in constants.manager_crm_to_tg')
    return crm_id


async def send_order_to_crm(shop_order_id: int) -> int | None:
    """Creates the order in the CRM and keeps its CRM id. Returns the id; None when there is nothing to do (the order is
    in the CRM already, another process is sending it now) or the CRM did not take it: then the order goes on waiting
    and is tried again in a minute. The row is locked meanwhile, so an order is never sent by two processes at once."""
    async with Session_async.begin() as session:
        stmt = (
            select(UkrsalonOrderDB)
            .where(UkrsalonOrderDB.shop_order_id == shop_order_id, UkrsalonOrderDB.key_crm_id.is_(None))
            .with_for_update(skip_locked=True)
        )
        order_db = (await session.execute(stmt)).scalar_one_or_none()
        if order_db is None:
            return None
        order = OrderUkrsalon(**order_db.json)
        # the CRM's source of the order: «Insta УкрСалон» for a buyer who came from Instagram, else «УкрСалон»
        order.source_id = insta_ukrsalon_crm_id if order.from_instagram else ukrsalon_crm_id
        order.manager_id = get_crm_manager_id(order_db.claimed_by_name)
        crm_reply = await create_or_get_crm_order(order)
        if crm_reply is None:
            return None
        order_db.key_crm_id = crm_reply['id']
        logger.info(
            f'Ukrsalon order {order_db.source_uuid} is in CRM: {order_db.key_crm_id}, '
            f'manager {order_db.claimed_by_name or "none, nobody took it"} ({order.manager_id})'
        )
        return order_db.key_crm_id


async def try_to_send_order_to_crm(shop_order_id: int) -> None:
    try:
        await send_order_to_crm(shop_order_id)
    except Exception as e:
        logger.error(f'Error sending Ukrsalon order {shop_order_id} to CRM: {e}')


async def wait_and_send_to_crm(shop_order_ids: list[int]) -> None:
    await asyncio.sleep(constants.UKRSALON_CLAIM_WAIT_SEC)
    for shop_order_id in shop_order_ids:
        await try_to_send_order_to_crm(shop_order_id)


def send_to_crm_after_wait(shop_order_ids: list[int]) -> None:
    """Starts the countdown for new orders and returns at once: nothing waits for it. The orders are already in the DB.
    What a manager took meanwhile is in the CRM by then and is not sent again."""
    if not shop_order_ids:
        return
    task = asyncio.create_task(wait_and_send_to_crm(shop_order_ids))
    countdowns.add(task)
    task.add_done_callback(countdowns.discard)


async def send_waiting_orders_to_crm() -> None:
    """Orders that are still not in the CRM. A taken one is sent now; one nobody took only when this process has seen it
    waiting for UKRSALON_CLAIM_WAIT_SEC: its countdown may be running in another process.
    Only fresh ones: the table has old rows without key_crm_id."""
    global waiting_since
    async with Session_async() as session:
        stmt = (
            select(UkrsalonOrderDB)
            .where(
                UkrsalonOrderDB.key_crm_id.is_(None),
                UkrsalonOrderDB.ordered_at > datetime.now() - timedelta(days=constants.UKRSALON_NEW_ORDERS_DAYS),
            )
            .order_by(UkrsalonOrderDB.source_uuid)
        )
        waiting = (await session.execute(stmt)).scalars().all()
    now = time.monotonic()
    waiting_since = {order_db.shop_order_id: waiting_since.get(order_db.shop_order_id, now) for order_db in waiting}
    for order_db in waiting:
        if order_db.claimed_by_name or now - waiting_since[order_db.shop_order_id] >= constants.UKRSALON_CLAIM_WAIT_SEC:
            await try_to_send_order_to_crm(order_db.shop_order_id)
