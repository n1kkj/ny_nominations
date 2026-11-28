import logging
import os
from argparse import ArgumentParser
from time import sleep

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections

from nominations.bot import Bot
from nominations.telegram import TelegramClient, TelegramError, TelegramUnavailable

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Запускает Telegram-бота в режиме polling"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--get-me", action="store_true", help="Проверить подключение и вывести имя бота")

    def handle(self, *args: object, **options: object) -> None:
        token = os.getenv("TELEGRAM_BOT_TOKEN")
        if not token:
            raise CommandError("Задайте TELEGRAM_BOT_TOKEN.")
        try:
            client = TelegramClient(token, os.getenv("TELEGRAM_PROXY_URL", ""))
            identity = client.call("getMe")
        except (TelegramError, TelegramUnavailable, ValueError) as error:
            raise CommandError(f"Не удалось подключиться к Telegram: {error}") from None

        self.stdout.write(f"Бот: @{identity['username']}")
        if options["get_me"]:
            return

        bot = Bot(client)
        offset = 0
        while True:
            try:
                close_old_connections()
                bot.send_pending_polls()
                updates = client.call(
                    "getUpdates", offset=offset, timeout=5,
                    allowed_updates=["message", "callback_query", "poll_answer"],
                )
                for update in updates:
                    bot.handle_update(update)
                    offset = update["update_id"] + 1
                bot.send_pending_polls()
            except TelegramError as error:
                logger.warning("Telegram вернул ошибку при получении обновлений: %s", error)
                sleep(error.retry_after or 3)
            except (TelegramUnavailable, OperationalError):
                logger.warning("Временный сбой при обработке обновлений. Повтор через три секунды.")
                sleep(3)
