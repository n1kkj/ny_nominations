import logging
from time import monotonic, sleep

from django.db import transaction
from django.db.models import Exists, OuterRef

from .models import Delivery, Nomination, Participant, ProcessedUpdate, Skip, Vote, VotingLaunch
from .telegram import TelegramClient, TelegramError, TelegramUnavailable
from .voting import MAX_OPTION_LENGTH, option_length

logger = logging.getLogger(__name__)


class Bot:
    def __init__(self, client: TelegramClient) -> None:
        self.client = client
        self.retry_at = 0.0

    def notify(self, method: str, **payload: object) -> None:
        try:
            self.client.call(method, **payload)
        except (TelegramError, TelegramUnavailable) as error:
            logger.warning("Не удалось отправить сообщение: %s", error)

    def handle_update(self, update: dict) -> None:
        with transaction.atomic():
            _, created = ProcessedUpdate.objects.get_or_create(pk=update["update_id"])
            if not created:
                return

            if "poll_answer" in update:
                self.record_vote(update["poll_answer"])
                return

            callback = update.get("callback_query")
            message = callback.get("message", {}) if callback else update.get("message", {})
            chat = message.get("chat", {})
            if chat.get("type") != "private":
                return

            chat_id = chat["id"]
            text = message.get("text", "").strip() if not callback else ""
            start = text.split(maxsplit=1)[0].split("@")[0] == "/start" if text else False
            user = callback["from"] if callback else message["from"]
            if user["id"] != chat_id:
                return
            if start:
                participant = Participant.objects.filter(
                    telegram_tag=user.get("username", "").lower(),
                ).first()
                if participant and participant.chat_id in (None, chat_id):
                    other = Participant.objects.filter(chat_id=chat_id).exclude(pk=participant.pk)
                    if other.exists():
                        participant = None
                    else:
                        participant.chat_id = chat_id
                        participant.save(update_fields=["chat_id"])
                        Delivery.objects.filter(voter=participant, status=Delivery.Status.REJECTED).update(
                            status=Delivery.Status.QUEUED,
                        )
                else:
                    participant = None
            else:
                participant = Participant.objects.filter(chat_id=chat_id).first()

            response, keyboard = self.nomination_response(participant, start, text, callback)

        if callback:
            self.notify("answerCallbackQuery", callback_query_id=callback["id"])
        if response:
            payload = {"chat_id": chat_id, "text": response}
            if keyboard:
                payload["reply_markup"] = keyboard
            self.notify("sendMessage", **payload)

    def nomination_response(
        self, participant: Participant | None, start: bool, text: str, callback: dict | None,
    ) -> tuple:
        if participant is None:
            return "Ваш Telegram-тег не найден. Обратитесь к администратору.", None
        if VotingLaunch.objects.filter(pk=1).exists():
            return ("Голосование уже началось." if start else ""), None

        remaining = Participant.objects.exclude(pk=participant.pk).exclude(
            pk__in=participant.written.values("recipient_id"),
        ).exclude(pk__in=participant.skips.values("recipient_id")).order_by("pk")
        recipient = remaining.first()
        if recipient is None:
            return "Вы просмотрели всех участников.", None

        if callback:
            if callback.get("data") != f"skip:{recipient.pk}":
                return "", None
            Skip.objects.create(author=participant, recipient=recipient)
        elif not start:
            if not text or text.startswith("/"):
                return "", None
            if option_length(text) > MAX_OPTION_LENGTH or "\n" in text or "\r" in text:
                return "Напишите номинацию в одну строку длиной до 100 символов.", None
            Nomination.objects.create(author=participant, recipient=recipient, text=text)
        else:
            return self.prompt(recipient)

        recipient = remaining.first()
        if recipient is None:
            return "Вы просмотрели всех участников.", None
        return self.prompt(recipient)

    def prompt(self, recipient: Participant) -> tuple:
        return (
            f"Предложите номинацию для {recipient}.",
            {"inline_keyboard": [[{"text": "Пропустить", "callback_data": f"skip:{recipient.pk}"}]]},
        )

    def record_vote(self, answer: dict) -> None:
        chosen = answer.get("option_ids", [])
        if len(chosen) != 1 or not answer.get("user"):
            return
        delivery = Delivery.objects.filter(
            poll_id=answer["poll_id"], voter__chat_id=answer["user"]["id"],
            status=Delivery.Status.SENT,
        ).first()
        if delivery is None or not 0 <= chosen[0] < len(delivery.option_ids):
            return
        Vote.objects.create(delivery=delivery, nomination_id=delivery.option_ids[chosen[0]])
        delivery.status = Delivery.Status.ANSWERED
        delivery.save(update_fields=["status"])

    def send_pending_polls(self) -> None:
        if monotonic() < self.retry_at:
            return

        earlier = Delivery.objects.filter(
            voter_id=OuterRef("voter_id"), ballot_id__lt=OuterRef("ballot_id"),
        ).exclude(status=Delivery.Status.ANSWERED)
        pending = Delivery.objects.filter(
            ~Exists(earlier), status=Delivery.Status.QUEUED, voter__chat_id__isnull=False,
        ).select_related("voter", "ballot__recipient").order_by("pk")
        for delivery in pending[:25]:
            if not self.send_poll(delivery):
                break
            sleep(0.05)

    def send_poll(self, delivery: Delivery) -> bool:
        options = Nomination.objects.in_bulk(delivery.option_ids)
        if not Delivery.objects.filter(pk=delivery.pk, status=Delivery.Status.QUEUED).update(
            status=Delivery.Status.SENDING,
        ):
            return True
        try:
            result = self.client.call(
                "sendPoll",
                chat_id=delivery.voter.chat_id,
                question=f"Выберите номинацию для {delivery.ballot.recipient}",
                options=[{"text": options[pk].text} for pk in delivery.option_ids],
                is_anonymous=False,
                allows_multiple_answers=False,
                allows_revoting=False,
            )
        except TelegramError as error:
            if error.code == 429:
                self.retry_at = monotonic() + (error.retry_after or 1)
                Delivery.objects.filter(pk=delivery.pk).update(status=Delivery.Status.QUEUED)
                return False
            if 400 <= error.code < 500:
                Delivery.objects.filter(pk=delivery.pk).update(status=Delivery.Status.REJECTED)
            logger.warning("Не удалось отправить опрос %s: %s", delivery.pk, error)
        except TelegramUnavailable:
            logger.warning("Telegram не подтвердил отправку опроса %s", delivery.pk)
        else:
            Delivery.objects.filter(pk=delivery.pk).update(
                status=Delivery.Status.SENT, poll_id=result["poll"]["id"],
            )
        return True
