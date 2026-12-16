# This mudule is for sending service sync messages through sync telegram library

from collections.abc import Iterable
import telebot
from constants import DO_SEND_TO_BOT, TG_MAX_MESSAGE_LENGTH, admin_tg, tg_token_salon, tg_token_tools

bot = telebot.TeleBot(tg_token_salon)  # SalonSenderbot
bot_tools = telebot.TeleBot(tg_token_tools)


def send_salon_bot_message(text: str, users: Iterable[int]):
    """
    Notices to managers (Prom commission deadlines, orders cancelled after 1C) go through SalonSenderbot, admin gets
    a copy. The orders bot (salon_all_orders_bot) gets only new order notifications.
    """
    text = text[0:TG_MAX_MESSAGE_LENGTH]
    if not DO_SEND_TO_BOT:
        print('===TEST=== ', text)
        return
    for user in dict.fromkeys([*users, admin_tg]):
        try:
            bot.send_message(user, text)
        except Exception as e:
            send_service_tg_message(f'Ошибка отправки сообщения пользователю {user}: {e}')


def send_tg_message(text: str, users: Iterable[int]):
    text = text[0:TG_MAX_MESSAGE_LENGTH]
    if DO_SEND_TO_BOT:
        for user in users:
            try:
                bot.send_message(user, text)
            except Exception as e:
                send_service_tg_message(f'Ошибка отправки сообщения пользователю {user}: {e}')
        bot.send_message(admin_tg, text)
    else:
        print('===TEST=== ', text)


def send_service_tg_message(text: str, silent=False):
    text = text[0:TG_MAX_MESSAGE_LENGTH]
    if DO_SEND_TO_BOT:
        bot_tools.send_message(admin_tg, text, disable_notification=silent)
    else:
        print('===TEST=== ', text)
