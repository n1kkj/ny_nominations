from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .bot import Bot
from .models import Ballot, Delivery, Nomination, Participant, Skip, Vote
from .telegram import TelegramClient, TelegramError, TelegramUnavailable
from .voting import LaunchError, launch_voting


class BotFlowTests(TestCase):
    def setUp(self) -> None:
        self.alice = Participant.objects.create(name="Алиса", telegram_tag="@Alice")
        self.bob = Participant.objects.create(name="Борис", telegram_tag="bob")
        self.carol = Participant.objects.create(name="Вера", telegram_tag="carol")
        self.dan = Participant.objects.create(name="Даниил", telegram_tag="dan")
        self.telegram = Mock(spec=TelegramClient)
        self.polls = []
        self.telegram.call.side_effect = self.telegram_call
        self.bot = Bot(self.telegram)
        self.update_id = 0
        self.client.force_login(get_user_model().objects.create_superuser("admin"))

    def telegram_call(self, method: str, **payload: object) -> dict:
        if method == "sendPoll":
            self.polls.append(payload)
            return {"poll": {"id": str(len(self.polls))}}
        return {}

    def update(self, **data: object) -> dict:
        self.update_id += 1
        update = {"update_id": self.update_id, **data}
        self.bot.handle_update(update)
        return update

    def message(self, chat_id: int, tag: str, text: str) -> dict:
        return self.update(message={
            "chat": {"type": "private", "id": chat_id},
            "from": {"id": chat_id, "username": tag},
            "text": text,
        })

    def vote(self, chat_id: int, poll_id: str, option: int) -> dict:
        return self.update(poll_answer={
            "poll_id": poll_id,
            "user": {"id": chat_id},
            "option_ids": [option],
        })

    @patch("nominations.bot.sleep")
    def test_nomination_and_voting_flow(self, sleep_mock: Mock) -> None:
        self.message(11, "ALICE", "/start")
        buttons = self.telegram.call.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertCountEqual(
            [row[0]["callback_data"] for row in buttons],
            [f"edit-recipient:{person.pk}" for person in (self.bob, self.carol, self.dan)],
        )
        self.alice.refresh_from_db()
        self.assertEqual(self.alice.chat_id, 11)

        self.message(11, "alice", "Текст без выбора участника")
        self.assertIn("/start", self.telegram.call.call_args.kwargs["text"])
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.message(11, "alice", "⭐" * 101)
        self.assertEqual(Nomination.objects.count(), 0)
        nomination_update = self.message(11, "alice", "За доброту")
        self.bot.handle_update(nomination_update)
        buttons = self.telegram.call.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertIn(f"{self.bob} ✅", [row[0]["text"] for row in buttons])
        nomination = Nomination.objects.get()
        self.assertEqual((nomination.author, nomination.recipient, nomination.text), (
            self.alice, self.bob, "За доброту",
        ))

        self.message(12, "bob", "/start")
        self.click(12, f"edit-recipient:{self.alice.pk}")
        self.message(12, "bob", "За помощь")
        self.message(13, "carol", "/start")
        self.click(13, f"edit-recipient:{self.alice.pk}")
        self.message(13, "carol", "За юмор")

        listing = reverse("admin:nominations_ballot_changelist")
        launch = reverse("admin:nominations_ballot_launch")
        self.assertContains(self.client.get(listing), "Запустить голосование")
        self.assertEqual(self.client.get(launch).status_code, 405)
        for _ in range(2):
            self.assertRedirects(self.client.post(launch), listing)
        self.assertEqual(Ballot.objects.count(), 2)
        self.assertEqual(Delivery.objects.count(), 6)

        self.bot.send_pending_polls()
        self.bot.send_pending_polls()
        self.assertEqual(len(self.polls), 3)
        carol_first = Delivery.objects.get(voter=self.carol, ballot__recipient=self.alice)
        self.assertEqual(
            self.polls[int(carol_first.poll_id) - 1]["options"],
            [{"text": "За помощь"}, {"text": "За юмор"}],
        )
        self.assertTrue(all(not poll["is_anonymous"] for poll in self.polls))
        self.assertTrue(all(not poll["allows_multiple_answers"] for poll in self.polls))
        self.assertTrue(all(poll["allows_revoting"] for poll in self.polls))
        self.assertFalse(any(poll["chat_id"] is None for poll in self.polls))
        self.assertFalse(Delivery.objects.filter(voter=self.alice, ballot__recipient=self.alice).exists())

        self.vote(12, carol_first.poll_id, 0)
        self.assertEqual(Vote.objects.count(), 0)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            answer = self.vote(13, carol_first.poll_id, 1)
        self.assertEqual(callbacks, [])
        self.bot.handle_update(answer)
        self.vote(13, carol_first.poll_id, 0)
        self.bot.handle_update(answer)
        self.bot.send_pending_polls()
        self.assertEqual(len(self.polls), 4)
        self.assertEqual(self.polls[-1]["chat_id"], 13)
        self.assertIn("Борис", self.polls[-1]["question"])
        self.assertEqual(self.polls[-1]["options"], [{"text": "За доброту"}])
        self.assertEqual(Vote.objects.get().nomination.text, "За помощь")

        carol_last = Delivery.objects.get(voter=self.carol, ballot__recipient=self.bob)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            last_answer = self.vote(13, carol_last.poll_id, 0)
            self.bot.handle_update(last_answer)
            self.vote(13, carol_last.poll_id, 0)
        self.assertEqual(len(callbacks), 1)
        self.telegram.call.assert_called_with(
            "sendMessage", chat_id=13, text="Вы проголосовали за всех участников. Спасибо!",
        )

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.update(poll_answer={
                "poll_id": carol_first.poll_id, "user": {"id": 13}, "option_ids": [],
            })
            self.assertFalse(Vote.objects.filter(delivery=carol_first).exists())
            self.vote(13, carol_first.poll_id, 1)
        self.assertEqual(callbacks, [])
        self.bot.send_pending_polls()
        self.assertEqual(len(self.polls), 4)

        page = self.client.get(reverse("admin:nominations_ballot_change", args=[carol_first.ballot_id]))
        inline = page.context["inline_admin_formsets"][0]
        counts = {form.instance.text: form.instance.total_votes for form in inline.formset.forms}
        self.assertContains(page, "Голосов")
        self.assertEqual(counts, {"За помощь": 0, "За юмор": 1})

        self.message(14, "dan", "/start")
        self.bot.send_pending_polls()
        self.assertEqual(len(self.polls), 5)
        self.assertEqual(self.polls[-1]["chat_id"], 14)

    @patch("nominations.bot.sleep")
    def test_superuser_can_reset_and_launch_new_vote(self, sleep_mock: Mock) -> None:
        self.message(11, "alice", "/start")
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.message(11, "alice", "За доброту")
        nomination = Nomination.objects.get()
        launch = reverse("admin:nominations_ballot_launch")
        reset = reverse("admin:nominations_ballot_reset")
        listing = reverse("admin:nominations_ballot_changelist")
        self.client.post(launch)
        self.bot.send_pending_polls()
        old_poll = Delivery.objects.get(voter=self.alice).poll_id
        self.vote(11, old_poll, 0)
        self.assertEqual(Vote.objects.count(), 1)

        self.assertContains(self.client.get(listing), "Сбросить голосование")
        self.assertContains(self.client.get(reset), "Подтвердить сброс")
        self.assertEqual(Vote.objects.count(), 1)
        self.assertRedirects(self.client.post(reset), listing)
        self.assertFalse(Vote.objects.exists())
        self.assertFalse(Delivery.objects.exists())
        self.assertFalse(Ballot.objects.exists())
        nomination.refresh_from_db()
        self.assertIsNone(nomination.ballot_id)
        self.assertEqual(Participant.objects.count(), 4)

        self.client.post(launch)
        self.bot.send_pending_polls()
        new_poll = Delivery.objects.get(voter=self.alice).poll_id
        self.assertNotEqual(new_poll, old_poll)
        self.vote(11, old_poll, 0)
        self.assertFalse(Vote.objects.exists())
        self.vote(11, new_poll, 0)
        self.assertEqual(Vote.objects.get().nomination, nomination)

        delete = reverse("admin:nominations_nomination_delete", args=[nomination.pk])
        self.assertRedirects(self.client.post(delete, {"post": "yes"}), reverse(
            "admin:nominations_nomination_changelist",
        ))
        self.assertFalse(Nomination.objects.exists())
        self.assertFalse(Vote.objects.exists())

    def click(self, chat_id: int, data: str) -> dict:
        return self.update(callback_query={
            "id": str(self.update_id + 1),
            "from": {"id": chat_id},
            "message": {"chat": {"type": "private", "id": chat_id}},
            "data": data,
        })

    def test_edit_nomination(self) -> None:
        self.message(11, "alice", "/start")
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.message(11, "alice", "За доброту")
        entry = Nomination.objects.get(author=self.alice)
        other = Nomination.objects.create(author=self.bob, recipient=self.alice, text="За помощь")

        self.message(11, "alice", "/edit")
        buttons = self.telegram.call.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            {row[0]["callback_data"]: row[0]["text"] for row in buttons},
            {
                f"edit-recipient:{self.bob.pk}": f"{self.bob} ✅",
                f"edit-recipient:{self.carol.pk}": f"{self.carol} ❌",
                f"edit-recipient:{self.dan.pk}": f"{self.dan} ❌",
            },
        )
        self.message(11, "alice", "Случайное сообщение")
        self.assertIn("/edit", self.telegram.call.call_args.kwargs["text"])
        self.click(11, f"edit:{other.pk}")
        self.assertNotIn(other.text, self.telegram.call.call_args.kwargs["text"])

        self.click(11, f"edit:{entry.pk}")
        self.assertIn(entry.text, self.telegram.call.call_args.kwargs["text"])
        self.click(11, f"keep:{entry.pk}")
        self.message(11, "alice", "Текст после отмены")
        entry.refresh_from_db()
        self.assertEqual(entry.text, "За доброту")

        self.message(11, "alice", "/edit")
        self.click(11, f"edit:{entry.pk}")
        self.message(11, "alice", "я" * 101)
        entry.refresh_from_db()
        self.assertEqual(entry.text, "За доброту")
        update = self.message(11, "alice", "За поддержку")
        self.bot.handle_update(update)
        entry.refresh_from_db()
        self.assertEqual(entry.text, "За поддержку")
        self.assertEqual(Nomination.objects.count(), 2)

        self.message(11, "alice", "/start")
        buttons = self.telegram.call.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertIn(f"{self.carol} ❌", [row[0]["text"] for row in buttons])
        self.message(11, "alice", "/edit")
        self.click(11, f"edit:{entry.pk}")
        self.client.post(reverse("admin:nominations_ballot_launch"))
        self.message(11, "alice", "Текст после запуска")
        self.assertIn("редактирование номинаций закрыто", self.telegram.call.call_args.kwargs["text"])
        self.click(11, f"edit:{entry.pk}")
        self.message(11, "alice", "/edit")
        entry.refresh_from_db()
        self.assertEqual(entry.text, "За поддержку")

    def test_start_lists_previously_skipped_recipient_after_nomination_deletion(self) -> None:
        Skip.objects.create(author=self.alice, recipient=self.bob)
        nomination = Nomination.objects.create(author=self.alice, recipient=self.bob, text="Удалённая номинация")
        delete = reverse("admin:nominations_nomination_delete", args=[nomination.pk])
        self.client.post(delete, {"post": "yes"})
        self.assertFalse(Nomination.objects.filter(pk=nomination.pk).exists())

        self.message(11, "alice", "/start")
        buttons = self.telegram.call.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertIn(f"{self.bob} ❌", [row[0]["text"] for row in buttons])

        self.click(11, f"edit-recipient:{self.alice.pk}")
        self.assertIn("недоступен", self.telegram.call.call_args.kwargs["text"])
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.assertIn("ещё нет номинации", self.telegram.call.call_args.kwargs["text"])
        self.click(11, f"cancel-edit:{self.bob.pk}")
        self.assertTrue(Skip.objects.filter(author=self.alice, recipient=self.bob).exists())

        self.click(11, f"edit-recipient:{self.bob.pk}")
        update = self.message(11, "alice", "За отзывчивость")
        self.bot.handle_update(update)
        self.assertEqual(Nomination.objects.get(author=self.alice, recipient=self.bob).text, "За отзывчивость")
        self.assertFalse(Skip.objects.filter(author=self.alice, recipient=self.bob).exists())

        self.click(11, f"edit-recipient:{self.carol.pk}")
        launch_voting()
        self.message(11, "alice", "После запуска")
        self.assertFalse(Nomination.objects.filter(recipient=self.carol).exists())

    @patch("nominations.bot.sleep")
    def test_ambiguous_delivery_is_not_retried(self, sleep_mock: Mock) -> None:
        self.message(11, "alice", "/start")
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.message(11, "alice", "За доброту")
        self.message(13, "carol", "/start")
        launch_voting()
        self.telegram.call.reset_mock()
        self.telegram.call.side_effect = TelegramUnavailable()
        self.bot.send_pending_polls()
        self.bot.send_pending_polls()
        self.assertEqual(self.telegram.call.call_count, 2)
        self.assertEqual(Delivery.objects.filter(status=Delivery.Status.SENDING).count(), 2)

    @patch("nominations.bot.sleep")
    def test_definite_rate_limit_requeues_delivery(self, sleep_mock: Mock) -> None:
        self.message(11, "alice", "/start")
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.message(11, "alice", "За доброту")
        launch_voting()
        self.telegram.call.side_effect = TelegramError(429, retry_after=10)
        self.bot.send_pending_polls()
        self.assertEqual(Delivery.objects.get(voter=self.alice).status, Delivery.Status.QUEUED)
        self.telegram.call.side_effect = self.telegram_call
        with patch("nominations.bot.monotonic", return_value=self.bot.retry_at + 1):
            self.bot.send_pending_polls()
        self.assertEqual(Delivery.objects.get(voter=self.alice).status, Delivery.Status.SENT)

    def test_too_many_options_rolls_back_launch(self) -> None:
        for index in range(13):
            author = Participant.objects.create(name=f"Участник {index}", telegram_tag=f"voter{index}")
            Nomination.objects.create(author=author, recipient=self.bob, text=f"Номинация {index}")
        with self.assertRaises(LaunchError):
            launch_voting()
        self.assertEqual(Ballot.objects.count(), 0)
        Nomination.objects.last().delete()
        self.assertTrue(launch_voting())

    def test_partners_do_not_receive_each_others_ballots(self) -> None:
        self.alice.partner = self.bob
        self.alice.save(update_fields=["partner"])
        self.bob.partner = self.alice
        self.bob.save(update_fields=["partner"])
        Nomination.objects.create(author=self.carol, recipient=self.alice, text="За доброту")
        Nomination.objects.create(author=self.carol, recipient=self.bob, text="За помощь")
        Nomination.objects.create(author=self.alice, recipient=self.carol, text="За юмор")

        self.assertTrue(launch_voting())

        deliveries = set(Delivery.objects.values_list("ballot__recipient_id", "voter_id"))
        self.assertNotIn((self.alice.pk, self.alice.pk), deliveries)
        self.assertNotIn((self.alice.pk, self.bob.pk), deliveries)
        self.assertNotIn((self.bob.pk, self.alice.pk), deliveries)
        self.assertNotIn((self.bob.pk, self.bob.pk), deliveries)
        self.assertIn((self.carol.pk, self.alice.pk), deliveries)
        self.assertIn((self.carol.pk, self.bob.pk), deliveries)


class TelegramClientTests(TestCase):
    @patch("nominations.telegram.HTTPSConnection")
    def test_all_methods_use_configured_connect_tunnel(self, connect: Mock) -> None:
        connection = connect.return_value
        connection.getresponse.return_value.read.return_value = b'{"ok":true,"result":{}}'
        client = TelegramClient("test", "http://telegram-xray:10809")
        for method in ("getMe", "getUpdates", "sendMessage", "sendPoll"):
            client.call(method)
            connect.assert_called_with("telegram-xray", 10809, timeout=35)
            connection.set_tunnel.assert_called_with("api.telegram.org", port=443)
            self.assertEqual(connection.request.call_args.args[1], f"/bottest/{method}")
