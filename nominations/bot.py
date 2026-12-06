import logging
from time import monotonic, sleep

from django.db import transaction
from django.db.models import Exists, OuterRef

from .models import Delivery, Nomination, Participant, ProcessedUpdate, Vote, VotingLaunch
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
        next_delivery = None
        remove_markup = False
        callback_answer = ""
        with transaction.atomic():
            _, created = ProcessedUpdate.objects.get_or_create(pk=update["update_id"])
            if not created:
                return

            if "poll_answer" in update:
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

            data = (callback.get("data") or "") if callback else ""
            if callback and data.startswith((
                "vote:", "demo-vote:", "edit-vote:", "demo-edit-vote:",
            )):
                response, keyboard, next_delivery, remove_markup, callback_answer = self.voting_response(
                    participant, callback,
                )
            else:
                response, keyboard = self.nomination_response(participant, command, text, callback)

        if callback:
            if remove_markup:
                message_id = callback.get("message", {}).get("message_id")
                if message_id is not None:
                    self.notify(
                        "editMessageReplyMarkup",
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup={"inline_keyboard": []},
                    )
            payload = {"callback_query_id": callback["id"]}
            if callback_answer:
                payload["text"] = callback_answer
            self.notify("answerCallbackQuery", **payload)
        if next_delivery:
            self.send_inline_poll(next_delivery)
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
        if command in ("/start", "/edit"):
            self.set_nomination_state(participant)
            return self.recipient_list(participant)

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

        if callback or not text:
            return "", None
        if command or not participant.editing_recipient_id:
            return "Отправьте /start или /edit и выберите участника из списка номинаций.", None
        if option_length(text) > MAX_OPTION_LENGTH or "\n" in text or "\r" in text:
            return "Напишите номинацию в одну строку длиной до 100 символов.", None

        recipient_id = participant.editing_recipient_id
        _, created = participant.written.update_or_create(
            recipient_id=recipient_id, defaults={"text": text},
        )
        participant.skips.filter(recipient_id=recipient_id).delete()
        self.set_nomination_state(participant)
        confirmation = "Номинация добавлена." if created else "Номинация обновлена."
        response, keyboard = self.recipient_list(participant)
        return f"{confirmation}\n\n{response}", keyboard

    def recipient_list(self, participant: Participant) -> tuple:
        recipients = Participant.objects.exclude(pk=participant.pk).order_by("name", "pk")
        nominated = set(participant.written.exclude(text="").values_list("recipient_id", flat=True))
        buttons = [[{
            "text": f"{recipient} {'✅' if recipient.pk in nominated else '❌'}",
            "callback_data": f"edit-recipient:{recipient.pk}",
        }] for recipient in recipients]
        if not buttons:
            return "Других участников пока нет.", None
        return "Выберите участника, чтобы добавить или изменить номинацию.", {"inline_keyboard": buttons}

    def set_nomination_state(self, participant: Participant, editing: Participant | None = None) -> None:
        participant.editing_recipient = editing
        participant.save(update_fields=["editing_recipient"])

    def voting_response(self, participant: Participant | None, callback: dict) -> tuple:
        if participant is None:
            return "", None, None, False, ""

        data = callback.get("data") or ""
        is_demo = data.startswith("demo-")
        edit_prefix = "demo-edit-vote:" if is_demo else "edit-vote:"
        if data.startswith(edit_prefix):
            parts = data.split(":")
            if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdecimal():
                return "", None, None, False, ""
            delivery = Delivery.objects.filter(
                pk=int(parts[1]), voter=participant, is_demo=is_demo,
                status=Delivery.Status.ANSWERED,
            ).select_for_update().first()
            if delivery is None:
                return "", None, None, False, ""
            delivery.status = Delivery.Status.QUEUED
            delivery.save(update_fields=["status"])
            next_delivery = delivery
            return "", None, next_delivery, False, "Открыт режим редактирования голосов."

        prefix = "demo-vote:" if is_demo else "vote:"
        if not data.startswith(prefix):
            return "", None, None, False, ""
        parts = data.split(":")
        if len(parts) != 3 or any(not part.isascii() or not part.isdecimal() for part in parts[1:]):
            return "", None, None, False, ""

        delivery = Delivery.objects.filter(
            pk=int(parts[1]), voter=participant, is_demo=is_demo,
        ).select_for_update().select_related("ballot__recipient").first()
        if delivery is None:
            return "", None, None, False, ""
        if delivery.status != Delivery.Status.SENT:
            return "", None, None, True, "Этот голос уже принят."

        nomination_id = int(parts[2])
        if nomination_id not in delivery.option_ids:
            return "", None, None, False, ""
        if not Nomination.objects.filter(pk=nomination_id, ballot_id=delivery.ballot_id).exists():
            return "", None, None, False, ""

        if delivery.is_demo:
            delivery.selected_nomination_id = nomination_id
            delivery.save(update_fields=["selected_nomination"])
        else:
            Vote.objects.update_or_create(delivery=delivery, defaults={"nomination_id": nomination_id})
        delivery.status = Delivery.Status.ANSWERED
        delivery.save(update_fields=["status"])

        next_delivery = Delivery.objects.filter(
            voter=participant, is_demo=delivery.is_demo, status=Delivery.Status.QUEUED,
        ).order_by("pk").first()
        if next_delivery:
            return "", None, next_delivery, True, "Голос принят."

        response, keyboard = self.voting_summary(participant, delivery.is_demo)
        return response, keyboard, None, True, "Голос принят."

    def voting_summary(self, participant: Participant, is_demo: bool) -> tuple:
        deliveries = Delivery.objects.filter(
            voter=participant, is_demo=is_demo,
        ).select_related("ballot__recipient", "selected_nomination").order_by("pk")
        votes = {
            vote.delivery_id: vote.nomination.text
            for vote in Vote.objects.filter(delivery__in=deliveries).select_related("nomination")
        }
        lines = []
        for delivery in deliveries:
            text = delivery.selected_nomination.text if is_demo and delivery.selected_nomination else ""
            if not is_demo:
                text = votes.get(delivery.pk, "")
            if text:
                lines.append(f"{delivery.ballot.recipient.name} — {text}")
        title = "Демо-голосование завершено. Голоса не будут учтены." if is_demo else "Голосование завершено."
        response = f"{title}\n\nВаши голоса:\n" + "\n".join(lines)
        response += "\n\nВыберите участника, за которого хотите переголосовать."
        prefix = "demo-edit-vote" if is_demo else "edit-vote"
        buttons = []
        for delivery in deliveries:
            text = delivery.selected_nomination.text if is_demo and delivery.selected_nomination else ""
            if not is_demo:
                text = votes.get(delivery.pk, "")
            buttons.append([{
                "text": f"{delivery.ballot.recipient.name} — {text}",
                "callback_data": f"{prefix}:{delivery.pk}",
            }])
        return response, {"inline_keyboard": buttons}

    def send_pending_polls(self) -> None:
        if monotonic() < self.retry_at:
            return

        earlier = Delivery.objects.filter(
            voter_id=OuterRef("voter_id"), is_demo=OuterRef("is_demo"),
            ballot_id__lt=OuterRef("ballot_id"),
        ).exclude(status=Delivery.Status.ANSWERED)
        pending = Delivery.objects.filter(
            ~Exists(earlier), status=Delivery.Status.QUEUED, voter__chat_id__isnull=False,
        ).select_related("voter", "ballot__recipient").order_by("pk")
        for delivery in pending[:25]:
            if not self.send_inline_poll(delivery):
                break
            sleep(0.05)

    def send_inline_poll(self, delivery: Delivery) -> bool:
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
        prefix = "demo-vote" if delivery.is_demo else "vote"
        question = f"Выберите номинацию для {delivery.ballot.recipient}"
        question += "\n\n" + "\n".join(
            f"{index}. {options[pk].text}"
            for index, pk in enumerate(option_ids, start=1)
        )
        if delivery.is_demo:
            question = "ДЕМО-ГОЛОСОВАНИЕ\n\n" + question
        buttons = []
        row = []
        for index, pk in enumerate(option_ids, start=1):
            row.append({
                "text": str(index),
                "callback_data": f"{prefix}:{delivery.pk}:{pk}",
            })
            if len(row) == 5:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        try:
            result = self.client.call(
                "sendMessage",
                chat_id=delivery.voter.chat_id,
                text=question,
                reply_markup={"inline_keyboard": buttons},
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
            logger.warning("Telegram не подтвердил отправку сообщения %s", delivery.pk)
        else:
            fields = {"status": Delivery.Status.SENT}
            if isinstance(result, dict) and result.get("message_id") is not None:
                fields["poll_id"] = str(result["message_id"])
            Delivery.objects.filter(pk=delivery.pk).update(**fields)
        return True
