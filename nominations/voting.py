from django.db import OperationalError, transaction

from .models import Ballot, Delivery, DemoVotingLaunch, Nomination, Participant, VotingLaunch

MAX_OPTION_LENGTH = 100
DEMO_PARTICIPANT_NAMES = ("Никита", "Даша")


class LaunchError(Exception):
    pass


def option_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def collect_options() -> dict:
    nominations = Nomination.objects.select_related("recipient").order_by("recipient_id", "pk")
    options = {}
    for nomination in nominations:
        if not 1 <= option_length(nomination.text) <= MAX_OPTION_LENGTH:
            raise LaunchError(
                f"Номинация №{nomination.pk} должна содержать от 1 до "
                f"{MAX_OPTION_LENGTH} символов."
            )
        options.setdefault(nomination.recipient_id, []).append(nomination)
    if not options:
        raise LaunchError("Добавьте хотя бы одну номинацию перед запуском.")
    return options


def create_deliveries(options: dict, is_demo: bool) -> None:
    for recipient_id, entries in options.items():
        ballot, _ = Ballot.objects.get_or_create(recipient_id=recipient_id)
        option_ids = [entry.pk for entry in entries]
        Nomination.objects.filter(pk__in=option_ids).update(ballot=ballot)
        voters = Participant.objects.exclude(pk=recipient_id)
        partner_id = entries[0].recipient.partner_id
        if partner_id is not None:
            voters = voters.exclude(pk=partner_id)
        if is_demo:
            voters = voters.filter(name__in=DEMO_PARTICIPANT_NAMES)
        Delivery.objects.bulk_create(
            (
                Delivery(
                    ballot=ballot,
                    voter_id=voter_id,
                    option_ids=option_ids,
                    is_demo=is_demo,
                )
                for voter_id in voters.values_list("pk", flat=True)
            ),
            ignore_conflicts=True,
        )


def launch_voting() -> bool:
    try:
        with transaction.atomic():
            _, created = VotingLaunch.objects.get_or_create(pk=1)
            if not created:
                return False
            options = collect_options()
            create_deliveries(options, is_demo=False)
            return True
    except OperationalError as error:
        raise LaunchError("База данных временно занята. Повторите запуск.") from error


def launch_demo_voting() -> bool:
    try:
        with transaction.atomic():
            if VotingLaunch.objects.filter(pk=1).exists():
                raise LaunchError("Основное голосование уже запущено.")
            _, created = DemoVotingLaunch.objects.get_or_create(pk=1)
            if not created:
                return False
            if not Participant.objects.filter(name__in=DEMO_PARTICIPANT_NAMES).exists():
                raise LaunchError("Добавьте участников Никита и Даша перед запуском демо.")
            options = collect_options()
            create_deliveries(options, is_demo=True)
            return True
    except OperationalError as error:
        raise LaunchError("База данных временно занята. Повторите запуск демо.") from error


def reset_voting() -> None:
    try:
        with transaction.atomic():
            VotingLaunch.objects.filter(pk=1).delete()
            DemoVotingLaunch.objects.filter(pk=1).delete()
            Ballot.objects.all().delete()
    except OperationalError as error:
        raise LaunchError("База данных временно занята. Повторите сброс.") from error
