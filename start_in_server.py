import asyncio
import hashlib
import hmac
import json
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import constants
import uvicorn
from config.logging import logger_init
from db.db_init_async import Session_async
from db.models import UkrsalonOrderDB
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger
from parse.parse_constants import Status, status_db_to_ukrsalon
from parse.parse_key_crm_order import OrderKeyCrmShort
from process_ukrsalon_orders import OrderNotProcessed, process_order, send_message, ukrsalon
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException
from telegram.bot import close_bot_session
from telegram.sender_sync import send_service_tg_message
from ukrsalon_to_crm import send_to_crm_after_wait


if not constants.UKRSALON_PUSH_SECRET:
    raise ValueError('Environment variable UKRSALON_PUSH_SECRET is not set')

reload_file = Path(__file__).with_suffix('.reload')
UKRSALON_EVENT_PING = 'ping'  # the shop checks the address (Apply-OrderPush.ps1 -Test), no order inside
UKRSALON_EVENT_NEW_ORDER = 'order.created'
UKRSALON_SIGNATURE_HEADER = 'x-ukrsalon-signature'
REQUEST_DEBUG_HEADERS = (
    'host',
    'user-agent',
    'cf-connecting-ip',
    'cf-ray',
    'x-forwarded-for',
    'x-forwarded-proto',
    'x-real-ip',
    'x-ukrsalon-event',
    'x-ukrsalon-delivery',
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        yield
    finally:
        await close_bot_session()


app = FastAPI(lifespan=lifespan)


async def reload_file_watcher(server: uvicorn.Server) -> None:
    while True:
        if reload_file.exists():
            reload_file.unlink(missing_ok=True)
            logger.info(f'Found reload file {__file__}, STOPPING server')
            server.should_exit = True
            return
        await asyncio.sleep(2)


async def run_server() -> None:
    config = uvicorn.Config(
        app,
        host='0.0.0.0',
        port=constants.CALLBACK_CRM_PORT,
        reload=False,  # reload=not constants.IS_PRODUCTION_SERVER
    )
    server = uvicorn.Server(config)
    watcher_task = asyncio.create_task(reload_file_watcher(server))
    try:
        await server.serve()
    finally:
        watcher_task.cancel()
        with suppress(asyncio.CancelledError):
            await watcher_task


def get_request_debug_headers(request: Request) -> dict[str, str]:
    return {header: request.headers[header] for header in REQUEST_DEBUG_HEADERS if header in request.headers}


def get_request_route(request: Request) -> str:
    if 'cf-ray' in request.headers or 'cf-connecting-ip' in request.headers:
        return 'Cloudflare'
    return 'direct/unknown'


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(request: Request, e: StarletteHTTPException):
    logger.error(f'[HTTP ERROR] {e}')
    return JSONResponse(status_code=e.status_code, content={'status': 'error', 'message': str(e.detail)})


@app.exception_handler(Exception)
async def handle_exception(request: Request, e: Exception):
    logger.exception(f'[GLOBAL ERROR] {e}')
    return JSONResponse(status_code=500, content={'status': 'error', 'message': 'Internal Server Error'})


def shop_order_changes(status: Status) -> tuple[int | None, bool | None]:
    """What a status of the CRM means for the order in the shop — the rule the old site (InSales) had: the status
    (parse_constants.status_db_to_ukrsalon: «Отправлен» of the CRM is «Оформлено» in the shop) and the mark
    paid / not paid: a completed order is paid, a cancelled one is not, any other status leaves the mark as it is.
    None: no change."""
    status_id = status_db_to_ukrsalon.get(status)
    if status == Status.SUCCESS:
        return status_id, True
    if status == Status.CANCELLED:
        return status_id, False
    return status_id, None


async def update_order_in_shop(order_number: int, status: Status) -> None:
    """The status a manager set in the CRM goes to the order in the shop, where the buyer sees it (no letter is sent).
    An order's number is its id in the shop: the orders moved from the old site (InSales) kept their numbers.
    Only what differs is written: a repeated webhook of the CRM adds nothing to the order's history in the shop."""
    status_id, paid = shop_order_changes(status)
    if status_id is None:
        logger.info(f'Ukrsalon order {order_number}: CRM status {status.name} has no status in the shop, not updated')
        return

    shop_order = await ukrsalon.get_order(order_number)
    if shop_order is None:  # an order of the old site that was not moved to the new shop
        logger.info(f'Ukrsalon order {order_number} is not in the shop, not updated')
        return

    shop_status_id = shop_order['status']['id']
    shop_paid = bool(shop_order.get('paid'))
    new_status_id = status_id if status_id != shop_status_id else None
    new_paid = paid if paid is not None and paid != shop_paid else None
    if new_status_id is None and new_paid is None:
        logger.info(
            f'Ukrsalon order {order_number} has status {shop_status_id}, paid {shop_paid} in the shop already, not updated'
        )
        return

    logger.info(
        f'START updating Ukrsalon order {order_number}: status {shop_status_id} -> {new_status_id or "the same"}, '
        f'paid {shop_paid} -> {"the same" if new_paid is None else new_paid}'
    )
    await ukrsalon.update_order(order_number, status_id=new_status_id, paid=new_paid)
    logger.info(f'SUCCESS updating Ukrsalon order {order_number}')


@app.post('/key_crm')
async def process_request(request: Request):
    try:
        data = await request.json()
    except Exception as e:
        send_service_tg_message(f'ERROR: not json data in key_crm webhook {__file__}\n{str(e)}')
        raise
    else:
        logger.debug(f'Got CRM webhook data: {data}')

    try:
        key_order = OrderKeyCrmShort(**data)
    except Exception as e:
        send_service_tg_message(f'ERROR parsing key_crm webhook data {__file__}\n{str(e)}')
        raise
    else:
        logger.info(f'Got webhook for order: {key_order.key_crm_id}')

    order_number = None
    async with Session_async.begin() as session:
        db_order = (
            (await session.execute(select(UkrsalonOrderDB).filter_by(key_crm_id=key_order.key_crm_id)))
            .scalars()
            .first()
        )
        if db_order is not None:
            logger.info(f'FOUND in DB order {key_order.key_crm_id}')
            db_order.status_id = key_order.status.value
            db_order.manager_id = key_order.manager_id
            if key_order.status == Status.SUCCESS:
                db_order.is_paid = True
            elif key_order.status == Status.CANCELLED:
                db_order.is_paid = False
            order_number = db_order.source_uuid
        else:
            logger.info(f'not found in DB order {key_order.key_crm_id}')

    if order_number is not None:
        await update_order_in_shop(order_number, key_order.status)

    return {'message': 'ok'}


def is_ukrsalon_signature_valid(body: bytes, signature: str | None) -> bool:
    """The shop signs what it sends: sha256=<HMAC-SHA256 of the request body with the key both sides know>"""
    expected = 'sha256=' + hmac.new(constants.UKRSALON_PUSH_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), (signature or '').encode())


@app.post('/ukrsalon_orders')
async def process_ukrsalon_orders(request: Request):
    """The shop sends every new order here as soon as it is made:
    {"event": "order.created", "sent_at": ..., "attempt": 1, "data": <the order as GET /api/v1/orders/{id} gives it>}.
    An answer other than 2xx makes the shop send the order again (for 48 hours, more and more seldom)."""
    body = await request.body()
    request_from = (
        f'via {get_request_route(request)} from {request.client.host if request.client else None} => '
        f'{get_request_debug_headers(request)}'
    )
    if not is_ukrsalon_signature_valid(body, request.headers.get(UKRSALON_SIGNATURE_HEADER)):
        logger.warning(f'Got Ukrsalon request with a WRONG signature {request_from}')
        return JSONResponse(status_code=401, content={'status': 'error', 'message': 'Wrong signature'})

    try:
        data = json.loads(body)
        event = data['event']
    except Exception as e:
        send_service_tg_message(f'ERROR: not json data in ukrsalon_orders webhook {__file__}\n{str(e)}')
        raise

    logger.info(f'Got Ukrsalon request {event}, attempt {data.get("attempt")} {request_from}')
    if event == UKRSALON_EVENT_PING:
        return {'message': 'ok'}
    if event != UKRSALON_EVENT_NEW_ORDER:
        logger.info(f'Ukrsalon event {event} is not processed')
        return {'message': 'ok'}

    order_dict = data['data']
    logger.debug(f'Got Ukrsalon order {order_dict.get("id")}')
    try:
        async with Session_async.begin() as session:
            new_order = await process_order(order_dict, session)
    except OrderNotProcessed:
        return JSONResponse(status_code=503, content={'status': 'error', 'message': 'Order is not processed'})

    if new_order is not None:
        send_to_crm_after_wait([new_order.shop_order_id])
        if new_order.status_id != Status.CANCELLED.value:
            await send_message(new_order)

    return {'message': 'ok'}


if __name__ == '__main__':
    logger_init(log_cut_after='=>')
    logger.info('Starting server for RECEIVING CRM Webhooks')
    try:
        asyncio.run(run_server())
    except Exception as e:
        logger.exception(f'Unexpected error in {__file__}: {e}')
    finally:
        reload_file.unlink(missing_ok=True)
        logger.info(f'SHUTTING DOWN {__file__}')
