from django.db import OperationalError, transaction

from .models import Ballot, Delivery, Nomination, Participant, VotingLaunch

MAX_OPTIONS = 12
MAX_OPTION_LENGTH = 100


class LaunchError(Exception):
    pass


def option_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def launch_voting() -> bool:
    try:
        with transaction.atomic():
            _, created = VotingLaunch.objects.get_or_create(pk=1)
            if not created:
                return False

            nominations = Nomination.objects.order_by("recipient_id", "pk")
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

            for entries in options.values():
                if len(entries) > MAX_OPTIONS:
                    raise LaunchError(
                        f"У участника {entries[0].recipient} больше {MAX_OPTIONS} номинаций. "
                        "Уменьшите их число перед запуском."
                    )

            for recipient_id, entries in options.items():
                ballot = Ballot.objects.create(recipient_id=recipient_id)
                option_ids = [entry.pk for entry in entries]
                nominations.filter(pk__in=option_ids).update(ballot=ballot)
                voters = Participant.objects.exclude(pk=recipient_id).values_list("pk", flat=True)
                Delivery.objects.bulk_create(
                    Delivery(ballot=ballot, voter_id=voter_id, option_ids=option_ids)
                    for voter_id in voters
                )
            return True
    except OperationalError as error:
        raise LaunchError("База данных временно занята. Повторите запуск.") from error
