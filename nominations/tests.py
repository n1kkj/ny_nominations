from unittest.mock import Mock, patch

from django.contrib import admin
from django.test import TestCase

from .admin import BallotAdmin, NominationAdmin, NominationInline, ParticipantAdmin, VoteAdmin
from .bot import Bot
from .models import Ballot, Delivery, DemoVotingLaunch, Nomination, Participant, Skip, Vote, VotingLaunch
from .telegram import TelegramClient, TelegramError, TelegramUnavailable
from .voting import launch_demo_voting, launch_voting, reset_voting


class BotFlowTests(TestCase):
    def setUp(self) -> None:
        self.alice = Participant.objects.create(name="Алиса", telegram_tag="@Alice")
        self.bob = Participant.objects.create(name="Борис", telegram_tag="bob")
        self.carol = Participant.objects.create(name="Вера", telegram_tag="carol")
        self.dan = Participant.objects.create(name="Даниил", telegram_tag="dan")
        self.telegram = Mock(spec=TelegramClient)
        self.messages = []
        self.telegram.call.side_effect = self.telegram_call
        self.bot = Bot(self.telegram)
        self.update_id = 0

    def telegram_call(self, method: str, **payload: object) -> dict:
        if method == "sendMessage":
            self.messages.append(payload)
            return {"message_id": len(self.messages)}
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

    def click(self, chat_id: int, data: str) -> dict:
        return self.update(callback_query={
            "id": str(self.update_id + 1),
            "from": {"id": chat_id},
            "message": {
                "chat": {"type": "private", "id": chat_id},
                "message_id": 1,
            },
            "data": data,
        })

    def register_chat(self, participant: Participant, chat_id: int) -> None:
        participant.chat_id = chat_id
        participant.save(update_fields=["chat_id"])

    def test_nomination_flow(self) -> None:
        self.message(11, "alice", "/start")
        buttons = self.messages[-1]["reply_markup"]["inline_keyboard"]
        self.assertIn(f"edit-recipient:{self.bob.pk}", [row[0]["callback_data"] for row in buttons])
        self.click(11, f"edit-recipient:{self.bob.pk}")
        self.message(11, "alice", "За доброту")
        nomination = Nomination.objects.get()
        self.assertEqual(nomination.text, "За доброту")
        self.message(11, "alice", "/edit")
        self.click(11, f"edit:{nomination.pk}")
        self.click(11, f"keep:{nomination.pk}")
        self.assertEqual(Nomination.objects.get(pk=nomination.pk).text, "За доброту")

    def test_custom_voting_accepts_one_click_and_supports_editing(self) -> None:
        first = Nomination.objects.create(author=self.bob, recipient=self.alice, text="Первый выбор")
        second = Nomination.objects.create(author=self.carol, recipient=self.alice, text="Второй выбор")
        other = Nomination.objects.create(author=self.carol, recipient=self.bob, text="Выбор Бориса")
        self.register_chat(self.carol, 13)

        self.assertTrue(launch_voting())
        self.bot.send_pending_polls()
        first_delivery = Delivery.objects.get(voter=self.carol, ballot__recipient=self.alice)
        first_message = self.messages[-1]
        self.assertIn("1. Первый выбор", first_message["text"])
        self.assertIn("2. Второй выбор", first_message["text"])
        self.assertEqual(
            [button["text"] for row in first_message["reply_markup"]["inline_keyboard"] for button in row],
            ["1", "2"],
        )
        first_callback = first_message["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.click(13, first_callback)
        self.assertEqual(Vote.objects.get(delivery=first_delivery).nomination, first)
        self.assertEqual(first_delivery.refresh_from_db(), None)
        self.assertEqual(first_delivery.status, Delivery.Status.ANSWERED)

        self.click(13, first_callback)
        self.assertEqual(Vote.objects.count(), 1)
        second_delivery = Delivery.objects.get(voter=self.carol, ballot__recipient=self.bob)
        second_callback = self.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertIn(str(other.pk), second_callback)
        self.click(13, second_callback)
        self.assertEqual(Vote.objects.count(), 2)
        self.assertIn("Алиса — Первый выбор", self.messages[-1]["text"])
        self.assertIn("Борис — Выбор Бориса", self.messages[-1]["text"])

        self.click(13, self.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        edit_message = self.messages[-1]
        edit_buttons = edit_message["reply_markup"]["inline_keyboard"]
        self.assertEqual(edit_buttons[0][0]["text"], "1")
        self.assertIn("1. Первый выбор", edit_message["text"])
        self.click(13, edit_buttons[0][1]["callback_data"])
        self.click(13, self.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        first_delivery.refresh_from_db()
        self.assertEqual(Vote.objects.get(delivery=first_delivery).nomination, second)
        self.assertEqual(Vote.objects.count(), 2)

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

    def test_fifteen_nominations_are_allowed(self) -> None:
        for index in range(15):
            author = Participant.objects.create(name=f"Участник {index}", telegram_tag=f"voter{index}")
            Nomination.objects.create(author=author, recipient=self.bob, text=f"Номинация {index}")

        self.assertTrue(launch_voting())
        delivery = Delivery.objects.filter(ballot__recipient=self.bob).first()
        self.assertIsNotNone(delivery)
        self.assertEqual(len(delivery.option_ids), 15)

    def test_demo_voting_is_only_for_nikita_and_dasha_and_does_not_count(self) -> None:
        nikita = Participant.objects.create(name="Никита", telegram_tag="nikita")
        dasha = Participant.objects.create(name="Даша", telegram_tag="dasha")
        nomination = Nomination.objects.create(author=self.bob, recipient=self.alice, text="Демо номинация")
        self.register_chat(nikita, 15)
        self.register_chat(dasha, 16)

        self.assertTrue(launch_demo_voting())
        self.assertTrue(DemoVotingLaunch.objects.filter(pk=1).exists())
        self.assertFalse(VotingLaunch.objects.filter(pk=1).exists())
        self.assertFalse(Delivery.objects.filter(is_demo=False).exists())
        self.assertEqual(
            set(Delivery.objects.values_list("voter__name", flat=True)), {"Никита", "Даша"},
        )

        self.bot.send_pending_polls()
        demo_delivery = Delivery.objects.get(voter=nikita, ballot__recipient=self.alice)
        callback = self.messages[-2]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.click(15, callback)
        self.assertEqual(demo_delivery.refresh_from_db(), None)
        self.assertEqual(demo_delivery.selected_nomination, nomination)
        self.assertFalse(Vote.objects.exists())
        self.assertIn("Голоса не будут учтены", self.messages[-1]["text"])

    def test_reset_removes_real_and_demo_voting_data(self) -> None:
        Participant.objects.create(name="Никита", telegram_tag="nikita")
        Participant.objects.create(name="Даша", telegram_tag="dasha")
        Nomination.objects.create(author=self.alice, recipient=self.bob, text="Номинация")
        launch_demo_voting()
        launch_voting()
        self.assertTrue(Delivery.objects.exists())

        reset_voting()

        self.assertFalse(VotingLaunch.objects.exists())
        self.assertFalse(DemoVotingLaunch.objects.exists())
        self.assertFalse(Delivery.objects.exists())
        self.assertFalse(Ballot.objects.exists())
        self.assertIsNone(Nomination.objects.get().ballot_id)

    @patch("nominations.bot.sleep")
    def test_rate_limit_requeues_inline_delivery(self, sleep_mock: Mock) -> None:
        Nomination.objects.create(author=self.alice, recipient=self.bob, text="Номинация")
        self.register_chat(self.alice, 11)
        launch_voting()
        self.telegram.call.side_effect = TelegramError(429, retry_after=10)
        self.bot.send_pending_polls()
        self.assertEqual(Delivery.objects.get(voter=self.alice).status, Delivery.Status.QUEUED)

    @patch("nominations.bot.sleep")
    def test_unavailable_inline_delivery_stays_sending(self, sleep_mock: Mock) -> None:
        Nomination.objects.create(author=self.alice, recipient=self.bob, text="Номинация")
        self.register_chat(self.alice, 11)
        launch_voting()
        self.telegram.call.side_effect = TelegramUnavailable()
        self.bot.send_pending_polls()
        self.assertEqual(Delivery.objects.get(voter=self.alice).status, Delivery.Status.SENDING)

    def test_deleted_nomination_keeps_recipient_skipped(self) -> None:
        Skip.objects.create(author=self.alice, recipient=self.bob)
        nomination = Nomination.objects.create(author=self.alice, recipient=self.bob, text="Удалённая")
        nomination.delete()
        self.message(11, "alice", "/start")
        buttons = self.messages[-1]["reply_markup"]["inline_keyboard"]
        self.assertIn(f"{self.bob} ❌", [row[0]["text"] for row in buttons])


class TelegramClientTests(TestCase):
    @patch("nominations.telegram.HTTPSConnection")
    def test_all_methods_use_configured_connect_tunnel(self, connect: Mock) -> None:
        connection = connect.return_value
        connection.getresponse.return_value.read.return_value = b'{"ok":true,"result":{}}'
        client = TelegramClient("test", "http://telegram-xray:10809")
        for method in ("getMe", "getUpdates", "sendMessage", "editMessageReplyMarkup"):
            client.call(method)
            connect.assert_called_with("telegram-xray", 10809, timeout=35)
            connection.set_tunnel.assert_called_with("api.telegram.org", port=443)
            self.assertEqual(connection.request.call_args.args[1], f"/bottest/{method}")


class AdminDisplayTests(TestCase):
    def test_admin_displays_votes_and_voters(self) -> None:
        voter = Participant.objects.create(name="Голосующий", telegram_tag="voter")
        recipient = Participant.objects.create(name="Получатель", telegram_tag="recipient")
        ballot = Ballot.objects.create(recipient=recipient)
        winning = Nomination.objects.create(
            author=voter, recipient=recipient, text="Победившая номинация", ballot=ballot,
        )
        delivery = Delivery.objects.create(
            ballot=ballot, voter=voter, status=Delivery.Status.ANSWERED,
            option_ids=[winning.pk],
        )
        Vote.objects.create(delivery=delivery, nomination=winning)

        participant_admin = ParticipantAdmin(Participant, admin.site)
        voter_row = participant_admin.get_queryset(None).get(pk=voter.pk)
        participant = participant_admin.get_queryset(None).get(pk=recipient.pk)
        self.assertEqual(participant_admin.votes_cast(voter_row), 1)
        self.assertEqual(
            participant_admin.winning_variant(participant),
            "Победившая номинация (1) — Голосующий",
        )

        nomination_admin = NominationAdmin(Nomination, admin.site)
        nomination = nomination_admin.get_queryset(None).get(pk=winning.pk)
        self.assertEqual(nomination_admin.vote_count(nomination), 1)
        self.assertIn(voter.name, str(nomination_admin.voters(nomination)))

        ballot_admin = BallotAdmin(Ballot, admin.site)
        ballot_row = ballot_admin.get_queryset(None).get(pk=ballot.pk)
        self.assertEqual(ballot_admin.nomination_count(ballot_row), 1)
        self.assertEqual(ballot_admin.vote_count(ballot_row), 1)

        inline = NominationInline(Nomination, admin.site)
        self.assertIn(str(voter), str(inline.voters(winning)))

        vote_admin = VoteAdmin(Vote, admin.site)
        vote = vote_admin.get_queryset(None).get(pk=delivery.vote.pk)
        self.assertEqual(vote_admin.nomination_text(vote), "Победившая номинация")
        self.assertEqual(vote_admin.nomination_vote_count(vote), 1)
        self.assertEqual(vote_admin.nomination_author(vote), voter.name)
