"""New orders of the Ukrsalon shop (OpenCart) -> the DB and a notice to managers in Telegram. An order goes to KeyCRM
as soon as a manager takes it, or without a manager if nobody did in the first seconds (ukrsalon_to_crm.py).
An order comes in one of two ways and is taken once, whichever is first:
  - the shop sends every new order itself, at once: start_in_server.py, /ukrsalon_orders -> process_order();
  - this script asks the shop's API for its last orders once a minute and takes the ones that did not arrive
    (the shop could not reach the server, the server was down).
Until the move to OpenCart the shop was on InSales; the orders it had there keep their numbers in the new shop."""

import asyncio
import platform
from datetime import datetime, timedelta
from pathlib import Path
import constants
import httpx
from api.ukrsalon_api import ORDERS_PER_PAGE, UkrsalonShop
from config.logging import logger_init
from db.db_init_async import AsyncSession, Session_async, create_tables
from db.models import UkrsalonOrderDB
from loguru import logger
from parse.parse_constants import Status, status_ukrsalon_to_db
from parse.parse_ukrsalon_order import OrderUkrsalon
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from telegram.bot import close_bot_session
from telegram.sender import send_notification
from telegram.types import Notification
from tools.rich_log import RichLog
from ukrsalon_to_crm import send_to_crm_after_wait, send_waiting_orders_to_crm


ukrsalon = UkrsalonShop(constants.UKRSALON_API_URL, constants.UKRSALON_API_KEY)

reload_file = Path(__file__).with_suffix('.reload')
NOT_ACCEPTED_STATUSES = (Status.NEW.value,)  # no manager has taken the order yet
SAME_ORDER_MAX_DATES_DIFFERENCE_DAYS = 2
API_KEY_PROBLEM = 0  # reported once, like a problem of an order

reported_problems: set[int] = set()


class OrderNotProcessed(Exception):
    """A new order was not taken (the reason is in the log already): it has to be brought again"""


def report_problem(number: int, text: str) -> None:
    """An error goes to Telegram, so it is an error only the first time: the same order comes again every minute"""
    if number in reported_problems:
        logger.info(text)
    else:
        reported_problems.add(number)
        logger.error(text)


async def send_message(order: OrderUkrsalon):
    message_text = generate_message_text(order)
    await send_notification(
        Notification(
            source='ukrsalon',
            order_id=order.shop_order_id,
            source_uuid=order.source_uuid,
            shop_name='УкрСалон',
            text=message_text,
            button=True,
        )
    )


def generate_message_text(order: OrderUkrsalon) -> str:
    send_text = (
        f'НОВЫЙ заказ {order.source_uuid} на Укрсалоне =>\n'
        f'Сумма: {round(order.total_price)} грн.\n'
        f'Клиент: {order.buyer.full_name}\n'
        f'Телефон: {order.buyer.phone}\n'
    )
    if constants.UKRSALON_ADMIN_URL:
        admin_url = constants.UKRSALON_ADMIN_URL.rstrip('/')
        send_text += f'Админка: {admin_url}/index.php?route=sale/order.info&order_id={order.shop_order_id}\n'
    return send_text


def is_number_of_another_order(order_db: UkrsalonOrderDB, order_dict: dict) -> bool:
    """The number is in the DB, but with an order made on the old site (InSales) at another time: the shop gave a new
    order a number the old site had used. It must not happen: when the orders of the old site are moved, the numbers
    of the new shop start after the last number of the old site."""
    if order_db.shop_order_id == order_dict['id'] or order_db.ordered_at is None:
        return False
    ordered_at = datetime.fromisoformat(order_dict['date_added']).replace(tzinfo=None)
    return abs(ordered_at - order_db.ordered_at) > timedelta(days=SAME_ORDER_MAX_DATES_DIFFERENCE_DAYS)


def update_waiting_order(order_db: UkrsalonOrderDB, order_dict: dict) -> None:
    """The order is not in the CRM yet: what has changed in the shop meanwhile (paid online, cancelled) is kept, so that
    the CRM gets the order as it is by then"""
    if order_db.key_crm_id is not None or order_db.shop_order_id != order_dict['id'] or order_db.json == order_dict:
        return
    try:
        order = OrderUkrsalon(**order_dict)
    except Exception as e:  # the order stays as it came first
        report_problem(order_dict['id'], f'Error parsing changed Ukrsalon order {order_dict["id"]}: {e}')
        return
    order_db.json = order_dict
    order_db.total_price = order.total_price
    order_db.status_id = order.status_id
    order_db.is_paid = order.is_paid


async def process_order(order_dict: dict, session: AsyncSession) -> OrderUkrsalon | None:
    """Takes an order as the shop's API gives it. A new order goes to the DB, where it waits for the CRM
    (ukrsalon_to_crm.py), and is returned for the notice to managers. A known order: None. A new order that could not be
    taken: OrderNotProcessed, nothing is written.
    An order is known by its number (source_uuid): the orders moved from the old site have the number they had there,
    and those are in the DB since then."""
    number = order_dict['id']
    q = (await session.execute(select(UkrsalonOrderDB).filter_by(source_uuid=number))).scalars().first()
    if q is not None:
        if is_number_of_another_order(q, order_dict):
            report_problem(
                number,
                f'Ukrsalon order {number} of {order_dict["date_added"]} has the number of an order of the old site '
                f'({q.ordered_at}): it is NOT sent to CRM and managers get NO notice. Process it by hand and move the '
                f'numbers of the shop after the last number of the old site.',
            )
            raise OrderNotProcessed(number)
        if not q.is_accepted:
            status = status_ukrsalon_to_db.get(order_dict['status']['id'], Status.OTHER)
            if status.value not in NOT_ACCEPTED_STATUSES:
                q.is_accepted = True
        update_waiting_order(q, order_dict)
        return None

    try:
        order = OrderUkrsalon(**order_dict)
    except Exception as e:
        report_problem(number, f'Error parsing Ukrsalon order {number}: {e}')
        raise OrderNotProcessed(number) from e
    logger.info(f'Got new order {order.source_uuid} => {order}')
    try:
        async with session.begin_nested():
            session.add(
                UkrsalonOrderDB(
                    source_uuid=order.source_uuid,
                    shop_order_id=order.shop_order_id,
                    ordered_at=order.ordered_at,
                    total_price=order.total_price,
                    manager_id=order.manager_DB,
                    status_id=order.status_id,
                    is_paid=order.is_paid,
                    is_accepted=order.status_id not in NOT_ACCEPTED_STATUSES,
                    json=order_dict,
                )
            )
            await session.flush()
    except IntegrityError:
        logger.info(f'Order {order.shop_order_id} already inserted concurrently. Skipping duplicate insert.')
        return None
    return order


async def process_orders(orders: list[dict]) -> list[OrderUkrsalon]:
    notifications = []
    async with Session_async.begin() as session:
        for order_dict in reversed(orders):  # the shop gives the newest first
            try:
                notification = await process_order(order_dict, session)
            except OrderNotProcessed:
                continue  # the next round asks for it again
            if notification is not None:
                notifications.append(notification)
    return notifications


async def check_orders() -> list[OrderUkrsalon]:
    """Asks the shop for its last orders and takes the new ones. A page is enough while the shop sends its orders
    itself; after a long stop of everything the next pages are read too, as long as a whole page was new."""
    date_from = datetime.now() - timedelta(days=constants.UKRSALON_NEW_ORDERS_DAYS)
    notifications = []
    for page in range(1, constants.UKRSALON_NEW_ORDERS_MAX_PAGES + 1):
        orders = await ukrsalon.get_orders(page=page, date_from=date_from.strftime('%Y-%m-%dT%H:%M:%S'))
        rich_log.print_request(f'{len(orders)} last orders were received' + (f', page {page}' if page > 1 else ''))
        new_orders = await process_orders(orders)
        notifications += new_orders
        if len(orders) < ORDERS_PER_PAGE or len(new_orders) < len(orders):
            break
    return sorted(notifications, key=lambda order: order.source_uuid)


async def worker() -> None:
    while True:
        try:
            notifications = await check_orders()
        except httpx.HTTPStatusError as e:
            text = f'Ukrsalon orders polling skipped: {type(e).__name__} {e}'
            if e.response.status_code in (401, 403):  # the shop does not take the key: nothing will come this way
                report_problem(API_KEY_PROBLEM, text)
            else:
                logger.info(text)
        except (httpx.HTTPError, ValueError, KeyError) as e:
            logger.info(f'Ukrsalon orders polling skipped: {type(e).__name__} {e}')
        else:
            reported_problems.discard(API_KEY_PROBLEM)
            send_to_crm_after_wait([order.shop_order_id for order in notifications])
            for order in notifications:
                if order.status_id != Status.CANCELLED.value:
                    await send_message(order)

        try:
            await send_waiting_orders_to_crm()
        except Exception as e:
            logger.error(f'Ukrsalon orders waiting for the CRM were not checked: {e}')

        if reload_file.exists():
            logger.info(f'Found reload file {__file__}, STOPPING Ukrsalon orders sync')
            return
        await asyncio.to_thread(rich_log.sleep, constants.TIME_TO_SLEEP_UKRSALON_CRM)


async def main() -> None:
    try:
        await create_tables()
        await worker()
    finally:
        await close_bot_session()


if __name__ == '__main__':
    rich_log = RichLog(header=f'Заказы и синхронизация Укрсалона с CRM - {__file__}')
    logger_init(rich_log=rich_log, log_cut_after='=>')
    logger.info(f'STARTING {__file__}')

    if platform.system() == 'Windows':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(main())
    except Exception as e:
        logger.exception(f'Error in {__file__}: {e}')
    finally:
        reload_file.unlink(missing_ok=True)
        rich_log.stop()
        logger.info(f'SHUTTING DOWN {__file__}')
