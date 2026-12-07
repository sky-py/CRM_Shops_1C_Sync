from enum import Enum, StrEnum

ukrsalon_crm_id = 10  # Ідентифікатор джерела Укрсалон
insta_ukrsalon_crm_id = 5  # Ідентифікатор джерела Инстаграм Укрсалон
# Where the buyer of the Ukrsalon shop came from (the order's `source` in the shop's API: the UTM label utm_source, and
# when the link had no labels — the site he came from) that makes the order an order of «Insta УкрСалон». The owner's
# list of 2026-12-07; Facebook is NOT Instagram. is_instagram_source() in parse_ukrsalon_order.py compares with it.
# «ig» is what Meta's advertising writes for Instagram when the link has utm_source={{site_source_name}} («fb» is Facebook).
INSTAGRAM_SOURCES = ('instagram.com', 'l.instagram.com', 'insta', 'instagram', 'ig')
sku_to_name_xml_file = 'c:/Quad Solutions/files/1_ main/ukrstil_ua.xml'
TTN_SENT_BY_CAR = '00000000000000'
FAKE_SUPPLIER = 'Фиктивный поставщик'
FINANCIER_MANAGER = 'Финансист'  # 1C manager of commission and fake order documents when the order manager is unknown


class Status(Enum):
    NEW = 2
    ACCEPTED = 3
    SUCCESS = 1
    CANCELLED = 0
    PRODUCTION = 4   # Оформлен
    DISPATCHED = 5
    PAID = 6
    OTHER = 10


class PromStatus(Enum):
    NEW = 'New'
    ACCEPTED = 'Accepted'
    SUCCESS = 'Success'
    CANCELLED = 'Cancelled'
    PAID = 'Paid'
    DRAFT = 'Draft'
    OTHER = 'Other'
    DISPATCHED = 'Dispatched'
    
    
class PaymentStatus(StrEnum):
    PAID = 'paid'
    NOT_PAID = 'not_paid'


class Shops(Enum):
    UKRSALON = 'УкрСалон'
    UKRSTIL = 'УкрСтиль'
    BEAUTY_MARKET = 'Бьюти Маркет'
    KLIMAZON = 'Климазон'
    KRASUNIA = 'Красуня'


class Document1C(Enum):
    CLIENT_ORDER = 'Заказ Клиента'
    SUPPLIER_ORDER = 'Заказ поставщику'
    POSTUPLENIYE_TOVAROV = 'Поступление товаров и услуг'
    RETURN_TOVAROV = 'Возврат товаров поставщику'
    REALIZATION_TOVAROV = 'Реализация товаров и услуг'
    RETURN_TOVAROV_CLIENT = 'Возврат товаров от клиента'


status_prom_to_db = {
    'pending': PromStatus.NEW,
    'received': PromStatus.ACCEPTED,
    'delivered': PromStatus.SUCCESS,
    'canceled': PromStatus.CANCELLED,
    'paid': PromStatus.PAID,
    'draft': PromStatus.DRAFT,
}

status_horoshop_to_db = {
    1: PromStatus.NEW,
    2: PromStatus.ACCEPTED,
    3: PromStatus.SUCCESS,
    4: PromStatus.CANCELLED,
    6: PromStatus.DISPATCHED,
}

manager_key_to_db = {    # TODO 2
    4: 1,   # Ira
    5: 2,   # Vika
    6: 3,  # Natasha
    7: 4,    # Lida
    11: 5,    # Yulia
    12: 6,    # Olena
    17: 7,    # Lilia
    18: 8,    # Galina
    22: 9,    # Ilona
    28: 10,    # Olga
    32: 11,    # Oksana
    27: 12,    # Alexandra
    24: 13,    # Svetlana
    2: 14,    # Sergey
    29: 15,    # Євгенія
}


manager_key_to_1c = {
    4: 'Мен. № 2 - Ирина Т.',
    5: 'Мен. № 3 -Вика',
    6: 'Мен. № 8 - Наталья',
    7: 'Мен. № 10 - Лида',
    11: 'Мен. № 12 - Юлия',
    12: 'Мен. № 11 - Елена',
    17: 'Мен. № 14 - Лилия',
    18: 'Мен. № 15 - Галина',
    22: 'Мен. № 16 - Илона',
    28: 'Мен. № 17 - Ольга',
    32: 'Мен. № 18 - Оксана',
    27: 'Мен. № 19 - Александра',
    29: 'Мен. № 20 - Евгения',
    24: 'Светлана',
    2: 'Сергей',
}


status_key_group_to_db = {
    # via group status number
    6: Status.CANCELLED,
    5: Status.SUCCESS,
    1: Status.NEW,
    2: Status.ACCEPTED,
    3: Status.PRODUCTION,  # У вировництві -> Оформлен
    4: Status.DISPATCHED   # Отправлен -> Оформлен
}

# Order statuses of the Ukrsalon shop (OpenCart; admin: Система → Локалізація → Статуси замовлень) -> status in DB.
# The shop has the five statuses of the old site (InSales) and no others. Paid / not paid is not a status there but
# the order's own field `paid`. A status that is not here is taken as Status.OTHER.
status_ukrsalon_to_db = {
    1: Status.NEW,  # Новий
    2: Status.ACCEPTED,  # Прийнято
    15: Status.PRODUCTION,  # Оформлено
    5: Status.SUCCESS,  # Виконано
    7: Status.CANCELLED,  # Скасовано
}

# Status of the CRM -> status of the order in the shop: the same rule the old site had. «Отправлен» of the CRM is
# «Оформлено» in the shop (the shop has no «sent» status); the order becomes «Виконано» when the CRM says so.
status_db_to_ukrsalon = {
    Status.NEW: 1,
    Status.ACCEPTED: 2,
    Status.PRODUCTION: 15,
    Status.DISPATCHED: 15,
    Status.SUCCESS: 5,
    Status.CANCELLED: 7,
}

shop_key_to_1c = {
    1: Shops.KLIMAZON.value,
    2: Shops.UKRSTIL.value,
    3: Shops.BEAUTY_MARKET.value,
    4: Shops.KRASUNIA.value,
    5: 'Insta ' + Shops.UKRSALON.value,
    6: 'Insta ' + Shops.UKRSTIL.value,
    7: 'Insta ' + Shops.BEAUTY_MARKET.value,
    8: 'Insta ' + Shops.KLIMAZON.value,
    9: 'Insta ' + Shops.KRASUNIA.value,
    10: Shops.UKRSALON.value,
    11: Shops.KLIMAZON.value,
}

shop_crm_id_to_sql_shop_id = {  # CRM order source -> shop in the TTN DB; also picks the SMS sender name
    1: 4,  # Климазон (old Prom shop, not used)
    2: 2,
    3: 3,
    4: 5,
    5: 1,
    6: 2,
    7: 3,
    8: 4,
    9: 5,
    10: 1,
    11: 4,  # Климазон Хорошоп
}


# Payment method of the Ukrsalon shop (the code of the method in an order, before the dot) -> payment method of the CRM.
# The ids are the ones the same methods had on the old site (InSales), where they were found by the method's title.
# A method that is not here goes to the CRM as method 5, as it did on the old site:
# ukrsalon_pumb_parts (ПУМБ), ukrsalon_otp_parts (ОТП Банк), ukrsalon_izi_parts (izibank).
payment_ukrsalon_to_crm_id = {
    'ukrsalon_invoice': 8,  # Оплата за рахунком
    'ukrsalon_paylater': 9,  # Розстрочка «Плати пізніше»
    'ukrsalon_cod': 6,  # Накладеним платежем
    'ukrsalon_card': 11,  # Банківською картою / Приват24 / LiqPay / Google Pay / Apple Pay
    'ukrsalon_mono_parts': 17,  # Монобанк «Купівля частинами»
    'ukrsalon_privat_parts': 12,  # ПриватБанк «Оплата частинами»
    'ukrsalon_privat_instant': 14,  # ПриватБанк «Миттєва розстрочка»
    'ukrsalon_abank_parts': 23,  # А-Банк «Оплата частинами»
    'ukrsalon_sense_parts': 22,  # Сенс Банк (the former Альфа-Банк) «Оплата частинами»
    'ukrsalon_ukrsib_parts': 21,  # Укрсиббанк «Оплата частинами»
}


payment_crm_id_to_1c = {
    1: 'Оплачено',
    3: 'Выслан счёт',
    8: 'Выслан счёт',
    7: 'Промоплата',
    16: 'Промоплата',
    6: 'НК (наложка на компанию)',
    25: 'НК (наложка на компанию)',
    29: 'НК (наложка на компанию)',
    11: 'Ликпей',
    9: 'ОПЛАТА ЧАСТЯМИ',
    12: 'ОПЛАТА ЧАСТЯМИ',
    13: 'ОПЛАТА ЧАСТЯМИ',
    14: 'ОПЛАТА ЧАСТЯМИ',
    15: 'ОПЛАТА ЧАСТЯМИ',
    17: 'ОПЛАТА ЧАСТЯМИ',
    18: 'ОПЛАТА ЧАСТЯМИ',
    19: 'ОПЛАТА ЧАСТЯМИ',
    20: 'ОПЛАТА ЧАСТЯМИ',
    21: 'ОПЛАТА ЧАСТЯМИ',
    22: 'ОПЛАТА ЧАСТЯМИ',
    23: 'ОПЛАТА ЧАСТЯМИ',
    24: 'ОПЛАТА ЧАСТЯМИ',
    27: 'ОПЛАТА ЧАСТЯМИ',
    28: 'ОПЛАТА ЧАСТЯМИ',
    31: 'ОПЛАТА ЧАСТЯМИ',
    32: 'ОПЛАТА ЧАСТЯМИ',
    34: 'ОПЛАТА ЧАСТЯМИ',
    37: 'ОПЛАТА ЧАСТЯМИ',
    35: 'WayForPay',
    36: 'WayForPay',
}

paid_by_card_methods = ['Промоплата', 'Ликпей', 'WayForPay']


def get_key_by_value(mdict: dict, val):
    for key, value in mdict.items():
        if val == value:
            return key



