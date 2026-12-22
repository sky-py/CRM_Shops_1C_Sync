import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from dotenv import load_dotenv
from parse.parse_constants import Shops

load_dotenv('/etc/env/tg.env')
load_dotenv('/etc/env/crm.env')
load_dotenv('/etc/env/dev.env')
load_dotenv('/etc/env/ai.env')
load_dotenv('/etc/env/db.env')


def get_env(var: str) -> str:
    v = os.getenv(var)
    if v is None:
        raise ValueError(f'Environment variable {var} is not set')
    return v


def get_env_int(var: str) -> int:
    return int(get_env(var))


def get_env_bool(var: str) -> bool:
    value = get_env(var).lower()
    if value in {'1', 'true', 'yes', 'on'}:
        return True
    if value in {'0', 'false', 'no', 'off'}:
        return False
    raise ValueError(f'Environment variable {var} must be boolean, got {value!r}')


# ================================================= DEV =============================================
IS_PRODUCTION_SERVER = get_env_bool('IS_PRODUCTION_SERVER')
CALLBACK_CRM_PORT = get_env_int('CALLBACK_CRM_PORT')
LOG_DIR = Path(__file__).resolve().parent / 'log'
# ================================================= KEY_CRM =============================================
CRM_API_KEY = get_env('KEY_CRM_API_KEY')
CRM_GET_LAST_ORDERS = 200
CRM_MAX_PROCESSING_ORDERS = 500
CRM_MINUTES_INTERVAL_TO_CHECK = 120
CRM_SYNC_OVERLAP_MINUTES = 10  # re-read this much before the last successful sync when catching up
CRM_MAX_CATCHUP_DAYS = 7  # after a longer stop only the last days are synced (error is sent to Telegram)
CRM_ORDER_COMPLETED_STAGE_ID = 12
CRM_ORDER_NEW_STAGE_GROUP_ID = 1  # Новий
CRM_ORDER_ACCEPTED_STAGE_GROUP_ID = 2  # Прийнят у роботу, Виставлен рахунок
CRM_ORDER_COMPLETED_STAGE_GROUP_ID = 5
CRM_ORDER_CANCELLED_STAGE_GROUP_ID = 6  # canceled, ДУБЛЬ, Передумав and other cancel stages
PROM_COMMISSION_BACKFILL_DAYS = 60  # days back to look for Prom commissions missing in 1C (checked once a day)
PROM_COMMISSION_ALERT_DAYS = 90  # days back to report finished orders with Prom commission missing in 1C
PROM_CANCELLED_ALERT_DELAY_DAYS = 14  # report a cancelled order only after Prom can no longer refund commission

# Each group excludes a product name containing all its words, in any order.
CRM_1C_EXCLUDED_PRODUCT_NAME_WORD_GROUPS: tuple[tuple[str, ...], ...] = (
    ('комплект', 'меблів'),
)

TIME_TO_SLEEP_CRM_1C = 40  # sec
JSONS_OUT_PATH = Path('C:/Obmen/CRM/IN')
JSONS_ARCHIVE_PATH = Path(get_env('backup_root_path')) / 'Backup_Json'
# A JSON file that 1C must load only after other files (the TTN of a fake supplier order after the realization of
# the fake order) waits here until 1C takes those files from IN. Their names are in <file>.json.wait. The folder is
# one level above IN (C:/Obmen/CRM/DELAYED next to C:/Obmen/CRM/IN), not inside it
JSONS_DELAYED_PATH = JSONS_OUT_PATH.parent / 'DELAYED'
JSONS_WAIT_SUFFIX = '.wait'
# ================================================= PRODUCT SMS =============================================


@dataclass(frozen=True)
class ProductSmsRule:
    """SMS to the buyer when a CRM order has a product that meets all the conditions set in the rule:
    - SKU starts with sku_prefix and/or has sku_part anywhere;
    - name has all `words` (whole words) and all `name_parts` (anywhere, also inside a word);
    - name has no `exclude_words` (whole words) and no `exclude_name_parts` (anywhere: 'гофр' stops гофра, гофри).
    All are compared in any case. A rule needs at least one SKU and one name condition, else it never matches.
    The name is the one the 1C sync uses: from the product feed by SKU (Ukrainian), else as in CRM."""
    key: str  # kept in table sent_sms as the rule name: don't change it after the rule was used
    text: str  # '{link}' -> TinyURL short link of `link`, '{shop_name}' -> shop name of PRODUCT_SMS_SHOP_NAMES
    link: str  # '{shop}' -> shop slug of PRODUCT_SMS_SHOP_SLUGS, '{share_host}' -> PRODUCT_SMS_SHARE_HOSTS
    sku_prefix: str = ''
    sku_part: str = ''
    words: tuple[str, ...] = ()
    name_parts: tuple[str, ...] = ()
    exclude_words: tuple[str, ...] = ()
    exclude_name_parts: tuple[str, ...] = ()
    link_without_https: bool = False  # 'tinyurl.com/…' instead of 'https://tinyurl.com/…', 8 characters shorter


PRODUCT_SMS_RULES: tuple[ProductSmsRule, ...] = (
    ProductSmsRule(
        key='chair_hydraulics',
        sku_prefix='VM_',
        words=('крісло',),
        exclude_words=('мийка', 'очікування', 'педикюрне'),  # крісло-мийка gets the sink SMS
        text=(  # 3 SMS
            'До Вашого замовлення: подбали про легке збирання крісла на гідравліці. '
            'Перегляньте відеоінструкцію перед монтажем: {link}'
        ),
        link='https://www.youtube.com/watch?v=Ccy4UY7W_fw',
    ),
    ProductSmsRule(
        key='sink_mounting',
        sku_prefix='VM_',
        words=('мийка',),
        text=(  # 3 SMS
            'До Вашого замовлення: подбали про легке збирання перукарської мийки. '
            'Перегляньте відеоінструкцію перед монтажем: {link}'
        ),
        link='https://www.youtube.com/watch?v=ZVKpyBOM2WI',
    ),
    ProductSmsRule(
        key='fusion_care',
        sku_part='fusion',
        name_parts=('fusion',),
        exclude_name_parts=('фільтр', 'гофр', 'насадк'),  # filters, hose, nozzle: accessories, not the hood
        text='Дякуємо, що обрали {shop_name}! Гід з експлуатації та догляду за витяжкою Fusion {link}',  # 2 SMS
        link='https://{share_host}/fusion_{shop}.html',  # pages: share_pages/make_share_pages.py; short links below
    ),
)
# shop_sql_id (as for TTN SMS, it also picks the SMS sender name) -> shop slug in the links of the shop's own pages
PRODUCT_SMS_SHOP_SLUGS = {1: 'ukrsalon', 2: 'ukrstil', 3: 'beauty', 4: 'klimazon', 5: 'krasunia'}
# shop_sql_id -> the shop's share subdomain. All of them serve the same folder E:\Share (the pages of every shop)
PRODUCT_SMS_SHARE_HOSTS = {
    1: 'share.ukrsalon.com.ua',
    2: 'share.ukrstil.com',
    3: 'share.beauty-market.com.ua',
    4: 'share.klimazon.com',
    5: 'share.krasunia.com',
}
# shop_sql_id -> shop name in SMS texts
PRODUCT_SMS_SHOP_NAMES = {1: 'Укрсалон', 2: 'УкрСтиль', 3: "Б'юті-Маркет", 4: 'Клімазон', 5: 'Красуня'}
# Short links made by hand: used as they are, TinyURL isn't asked for them.
# Fusion guide of each shop on the shop's own share subdomain (made 2026-12-16; the Укрсалон one is the old link:
# TinyURL gave it back for the same long link)
SHORT_LINKS = {
    'https://share.ukrsalon.com.ua/fusion_ukrsalon.html': 'https://tinyurl.com/4mrpfz24',
    'https://share.ukrstil.com/fusion_ukrstil.html': 'https://tinyurl.com/mpkxu9bz',
    'https://share.beauty-market.com.ua/fusion_beauty.html': 'https://tinyurl.com/bp9a9jsu',
    'https://share.klimazon.com/fusion_klimazon.html': 'https://tinyurl.com/mtj99ay6',
    'https://share.krasunia.com/fusion_krasunia.html': 'https://tinyurl.com/5ywc3nma',
}
# SMS is not sent while the order (the CRM order or sub-order that has the product) is in these stage groups
PRODUCT_SMS_EXCLUDED_STAGE_GROUP_IDS = (
    CRM_ORDER_NEW_STAGE_GROUP_ID,
    CRM_ORDER_ACCEPTED_STAGE_GROUP_ID,
    CRM_ORDER_CANCELLED_STAGE_GROUP_ID,
)
PRODUCT_SMS_ORDERS_CREATED_FROM = date(2026, 11, 25)  # launch day: older orders get no product SMS
# A Cyrillic SMS holds 70 characters, a longer text goes as parts of 67; a text of more parts is not sent, admin is told
PRODUCT_SMS_MAX_PARTS = 3
PRODUCT_SMS_HOURS = (9, 20)  # SMS are sent only from 9:00 till 20:00 local time, others wait in sent_sms
PRODUCT_SMS_MAX_TRIES = 5  # failed tries of one SMS, then admin is told
PRODUCT_SMS_RETRY_MINUTES = 10
PRODUCT_SMS_TIMEOUT = 30  # sec, SMS gateway request
# ================================================= DB =============================================
POSTGRES_USER = get_env('POSTGRES_user')
POSTGRES_PASSWORD = get_env('POSTGRES_password')
SALON_DB = get_env('SALON_db')
POSTGRES_HOST = 'localhost'
# ================================================= TELEGRAM =============================================
DO_SEND_TO_BOT = get_env_bool('DO_SEND_TO_BOT')
TG_MAX_MESSAGE_LENGTH = 4096
tg_token_salon = get_env('tg_token_salon')
tg_token_orders = get_env('tg_token_orders')
tg_token_tools = get_env('tg_token_tools')

admin_tg = get_env_int('admin_tg')
director_tg = get_env_int('director_tg')
ukrsalon_tg = get_env_int('ukrsalon_tg')
ukrstil_tg = get_env_int('ukrstil_tg')
beauty_tg = get_env_int('beauty_tg')
klimazon_tg = get_env_int('klimazon_tg')
krasunia_tg = get_env_int('krasunia_tg')
lida_tg = get_env_int('lida_tg')
olexandra_tg = get_env_int('olexandra_tg')
evgenia_tg = get_env_int('evgenia_tg')
oksana_tg = get_env_int('oksana_tg')
rop_tg = get_env_int('rop_tg')

# ================================================= MANAGERS =============================================
managers: dict[int, str] = {
    ukrstil_tg: 'Вика',
    beauty_tg: 'Наталья',
    krasunia_tg: 'Елена',
    lida_tg: 'Лида',
    olexandra_tg: 'Олександра',
    evgenia_tg: 'Євгенія',
    oksana_tg: 'Оксана',
    # ukrsalon_tg: 'УкрСалон',
    # klimazon_tg: 'Климазон',
}

additional_receivers = {rop_tg: 'Галина', admin_tg: 'Админ'}

# KeyCRM user id of the order manager -> Telegram id in managers (names as in manager_key_to_1c)
manager_crm_to_tg: dict[int, int] = {
    5: ukrstil_tg,  # Вика
    6: beauty_tg,  # Наталья
    12: krasunia_tg,  # Елена
    7: lida_tg,  # Лида
    27: olexandra_tg,  # Олександра
    29: evgenia_tg,  # Євгенія
    32: oksana_tg,  # Оксана
}
# ================================================== UKRSALON =============================================
# The shop is on OpenCart (before the move: InSales). It sends every new order itself to start_in_server.py
# (/ukrsalon_orders); process_ukrsalon_orders.py asks the shop's API for the orders that did not arrive that way.
# These variables are checked by the two scripts that need them, not here: the other scripts work without them.
UKRSALON_API_URL = os.getenv('UKRSALON_API_URL', '')  # https://<shop>/api/v1
UKRSALON_API_KEY = os.getenv('UKRSALON_API_KEY', '')  # key of the shop's API user `ukrsalon`
UKRSALON_PUSH_SECRET = os.getenv('UKRSALON_PUSH_SECRET', '')  # the shop signs the orders it sends with this key
UKRSALON_ADMIN_URL = os.getenv('UKRSALON_ADMIN_URL', '')  # the shop's admin panel, for the link in a notice; optional
TIME_TO_SLEEP_UKRSALON_CRM = 60  # sec
UKRSALON_NEW_ORDERS_DAYS = 7  # the API is asked for orders created in these last days; older ones are never new
UKRSALON_NEW_ORDERS_MAX_PAGES = 10  # pages of 50 orders read at once when everything read so far was new
# A new order waits so long for a manager to take it in the orders bot: then it goes to the CRM with that manager.
# Nobody took it: it goes without a manager (ukrsalon_to_crm.py)
UKRSALON_CLAIM_WAIT_SEC = 10
# ================================================= PROM =============================================
PROM_SLEEP_TIME = 5  # sec
PROM_STOP_TRIES_AFTER_DELAY_SEC = 2500  # sec
PROM_TIME_INTERVAL_TO_CHECK_MIN = 1320  # minutes (twenty-four hours)
PROM_CONSIDER_ORDER_FINISHED_DAYS = 60  # days: older orders are not taken as NEW ones
PROM_UPDATE_EXISTING_ORDERS_DAYS = 180  # days: orders already in DB keep getting status/commission updates
# Prom returns ProSale commission itself only if an unshipped order is cancelled by this day (order day = day 1)
PROM_CPA_AUTO_REFUND_DAYS = 10
PROM_CPA_NOT_SHIPPED_NOTICE_DAY = 8  # day of the order when the manager is warned that it is still not shipped
PROM_CPA_RECEIVED_NOTICE_DAYS = 30  # days back to look for cancelled orders whose parcel the buyer received
PROM_CPA_NOTICE_CHECK_MINUTES = 30
PROM_CPA_NOTICE_HOURS = (9, 20)  # notices are sent only from 9:00 till 20:00 local time
PROM_REFUND_EMAIL = 'sp@prom.ua'
PROM_REFUND_EMAIL_DAYS = 14  # days after the buyer received the parcel to ask Prom for the commission by email
# Prom refunds a kept ProSale commission by email without changing the order, so cancelled orders with the commission
# kept are asked for directly: orders from the last PROM_CPA_REFUND_RECHECK_DAYS, every PROM_CPA_REFUND_RECHECK_MINUTES
# within PROM_CPA_NOTICE_HOURS
PROM_CPA_REFUND_RECHECK_DAYS = 90
PROM_CPA_REFUND_RECHECK_MINUTES = 60

prom_shops = [
    {
        'name': Shops.UKRSTIL.value,
        'company_id': 773753,  # Prom company ID, asked in emails to Prom support
        'token': get_env('prom_ukrstil_orders_r'),
        'managers': managers | additional_receivers,
    },
    {
        'name': Shops.BEAUTY_MARKET.value,
        'company_id': 2102405,
        'token': get_env('prom_beauty_orders_r'),
        'managers': managers | additional_receivers,
    },
    {
        'name': Shops.KRASUNIA.value,
        'company_id': 2872959,
        'token': get_env('prom_krasunia_orders_r'),
        'managers': managers | additional_receivers,
    },
]
# ================================================= HOROSHOP =============================================
HOROSHOP_TIME_INTERVAL_TO_CHECK = 20000  # 1440  # minutes (twenty-four hours)
HOROSHOP_SLEEP_TIME = 5  # sec
HOROSHOP_STOP_TRIES_AFTER_DELAY = 200  # sec
horoshop_shops = [
    {
        'name': Shops.KLIMAZON.value,
        'url': 'https://klimazon.com',
        'login': get_env('HOROSHOP_LOGIN'),
        'password': get_env('HOROSHOP_PASSWORD'),
        'managers': managers | additional_receivers,
    }
]
# ================================================= AI =============================================
OPENAI_UKRSALON_API_KEY = get_env('OPENAI_UKRSALON_API_KEY')
