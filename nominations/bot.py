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
            command = text.split(maxsplit=1)[0].split("@")[0] if text.startswith("/") else ""
            user = callback["from"] if callback else message["from"]
            if user["id"] != chat_id:
                return
            if command == "/start":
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

            response, keyboard = self.nomination_response(participant, command, text, callback)

        if callback:
            self.notify("answerCallbackQuery", callback_query_id=callback["id"])
        if response:
            payload = {"chat_id": chat_id, "text": response}
            if keyboard:
                payload["reply_markup"] = keyboard
            self.notify("sendMessage", **payload)

    def nomination_response(
        self, participant: Participant | None, command: str, text: str, callback: dict | None,
    ) -> tuple:
        if participant is None:
            return "Отправьте /start. Если бот не найдёт ваш Telegram-тег, обратитесь к администратору.", None
        if VotingLaunch.objects.filter(pk=1).exists():
            return "Голосование уже началось. Добавление и редактирование номинаций закрыто.", None

        data = (callback.get("data") or "") if callback else ""
        if command == "/edit":
            self.set_nomination_state(participant)
            recipients = Participant.objects.exclude(pk=participant.pk).order_by("name", "pk")
            nominated = set(participant.written.exclude(text="").values_list("recipient_id", flat=True))
            buttons = [[{
                "text": f"{recipient} {'✅' if recipient.pk in nominated else '❌'}",
                "callback_data": f"edit-recipient:{recipient.pk}",
            }] for recipient in recipients]
            if not buttons:
                return "Других участников пока нет.", None
            return "Выберите участника, чтобы добавить или изменить номинацию.", {"inline_keyboard": buttons}

        if data.startswith(("edit-recipient:", "edit:")):
            action, _, raw_id = data.partition(":")
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 19:
                return "", None
            selected_id = int(raw_id)
            if action == "edit":
                selected_id = participant.written.filter(pk=selected_id).values_list(
                    "recipient_id", flat=True,
                ).first()
            recipient = Participant.objects.exclude(pk=participant.pk).filter(pk=selected_id).first()
            if recipient is None:
                return "Этот участник недоступен. Отправьте /edit, чтобы открыть список.", None

            entry = participant.written.filter(recipient=recipient).first()
            self.set_nomination_state(participant, editing=recipient)
            if entry is None:
                return (
                    f"Для {recipient} у вас ещё нет номинации. Напишите её или нажмите «Отмена».",
                    {"inline_keyboard": [[{
                        "text": "Отмена", "callback_data": f"cancel-edit:{recipient.pk}",
                    }]]},
                )
            return (
                f"Ваша номинация для {recipient}:\n{entry.text}\n\n"
                "Напишите новый текст или нажмите «Оставить как есть».",
                {"inline_keyboard": [[{
                    "text": "Оставить как есть", "callback_data": f"keep:{entry.pk}",
                }]]},
            )

        if data.startswith(("keep:", "cancel-edit:")):
            recipient_id = participant.editing_recipient_id
            if recipient_id is None:
                return "", None
            if data == f"cancel-edit:{recipient_id}":
                self.set_nomination_state(participant)
                return "Добавление номинации отменено.", None
            entry = participant.written.filter(recipient_id=recipient_id).first()
            if entry and data == f"keep:{entry.pk}":
                self.set_nomination_state(participant)
                return "Номинация оставлена как есть.", None
            return "", None

        if command == "/start":
            self.set_nomination_state(participant, collecting=True)
        elif command or not (participant.collecting or participant.editing_recipient_id):
            if text:
                return (
                    "Отправьте /start, чтобы предложить номинации другим участникам, "
                    "или /edit, чтобы выбрать участника и добавить или изменить номинацию.",
                    None,
                )
            return "", None
        elif not callback:
            if not text:
                return "", None
            if option_length(text) > MAX_OPTION_LENGTH or "\n" in text or "\r" in text:
                return "Напишите номинацию в одну строку длиной до 100 символов.", None
            if participant.editing_recipient_id:
                recipient_id = participant.editing_recipient_id
                _, created = participant.written.update_or_create(
                    recipient_id=recipient_id, defaults={"text": text},
                )
                participant.skips.filter(recipient_id=recipient_id).delete()
                self.set_nomination_state(participant)
                return ("Номинация добавлена." if created else "Номинация обновлена."), None

        if not participant.collecting:
            return "", None
        remaining = Participant.objects.exclude(pk=participant.pk).exclude(
            pk__in=participant.written.values("recipient_id"),
        ).exclude(pk__in=participant.skips.values("recipient_id")).order_by("pk")
        recipient = remaining.first()
        if recipient and command != "/start":
            if callback:
                if data != f"skip:{recipient.pk}":
                    return "", None
                Skip.objects.create(author=participant, recipient=recipient)
            else:
                Nomination.objects.create(author=participant, recipient=recipient, text=text)
            recipient = remaining.first()

        if recipient is None:
            self.set_nomination_state(participant)
            return "Вы просмотрели всех участников. Чтобы добавить или изменить номинацию, отправьте /edit.", None
        return self.prompt(recipient)

    def set_nomination_state(
        self, participant: Participant, collecting: bool = False, editing: Participant | None = None,
    ) -> None:
        participant.collecting = collecting
        participant.editing_recipient = editing
        participant.save(update_fields=["collecting", "editing_recipient"])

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
        nomination_id = delivery.option_ids[chosen[0]]
        if Nomination.objects.filter(pk=nomination_id, ballot_id=delivery.ballot_id).exists():
            Vote.objects.update_or_create(delivery=delivery, defaults={"nomination_id": nomination_id})
        delivery.status = Delivery.Status.ANSWERED
        delivery.save(update_fields=["status"])
        if not Delivery.objects.filter(voter_id=delivery.voter_id).exclude(
            status=Delivery.Status.ANSWERED,
        ).exists():
            chat_id = answer["user"]["id"]
            transaction.on_commit(lambda: self.notify(
                "sendMessage", chat_id=chat_id, text="Вы проголосовали за всех участников. Спасибо!",
            ))

    def send_pending_polls(self) -> None:
        if monotonic() < self.retry_at or not VotingLaunch.objects.filter(pk=1).exists():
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
        options = Nomination.objects.filter(ballot_id=delivery.ballot_id).in_bulk(delivery.option_ids)
        option_ids = [pk for pk in delivery.option_ids if pk in options]
        if not option_ids:
            Delivery.objects.filter(pk=delivery.pk, status=Delivery.Status.QUEUED).update(
                status=Delivery.Status.ANSWERED,
            )
            return True
        if not Delivery.objects.filter(pk=delivery.pk, status=Delivery.Status.QUEUED).update(
            status=Delivery.Status.SENDING, option_ids=option_ids,
        ):
            return True
        try:
            result = self.client.call(
                "sendPoll",
                chat_id=delivery.voter.chat_id,
                question=f"Выберите номинацию для {delivery.ballot.recipient}",
                options=[{"text": options[pk].text} for pk in option_ids],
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
