from django.core.validators import RegexValidator
from django.db import models


class Participant(models.Model):
    name = models.CharField("имя", max_length=100)
    telegram_tag = models.CharField("Telegram-тег", max_length=33, unique=True, validators=[
        RegexValidator(r"^@?[A-Za-z0-9_]{1,32}\Z", "Введите Telegram-тег."),
    ])
    chat_id = models.BigIntegerField("ID личного чата", null=True, blank=True, unique=True)
    partner = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="paired_by", verbose_name="парочка",
    )
    editing_recipient = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, related_name="+", editable=False,
    )

    class Meta:
        verbose_name = "участник"
        verbose_name_plural = "участники"
        constraints = [
            models.UniqueConstraint(models.functions.Lower("telegram_tag"), name="unique_telegram_tag"),
        ]

    def clean(self) -> None:
        self.telegram_tag = self.telegram_tag.removeprefix("@").lower()

    def save(self, *args: object, **kwargs: object) -> None:
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} (@{self.telegram_tag})"


class Ballot(models.Model):
    recipient = models.OneToOneField(Participant, on_delete=models.CASCADE, verbose_name="участник")

    class Meta:
        verbose_name = "голосование"
        verbose_name_plural = "голосования"

    def __str__(self) -> str:
        return str(self.recipient)


class Nomination(models.Model):
    author = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="written")
    recipient = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="received")
    text = models.TextField("текст")
    ballot = models.ForeignKey(Ballot, on_delete=models.SET_NULL, related_name="nominations", null=True, blank=True)

    class Meta:
        verbose_name = "номинация"
        verbose_name_plural = "номинации"
        constraints = [
            models.UniqueConstraint(fields=["author", "recipient"], name="one_nomination_per_pair"),
        ]


class Skip(models.Model):
    author = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="skips")
    recipient = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["author", "recipient"], name="one_skip_per_pair"),
        ]


class VotingLaunch(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)


class DemoVotingLaunch(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)


class Delivery(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "В очереди"
        SENDING = "sending", "Отправка требует проверки"
        SENT = "sent", "Отправлен"
        REJECTED = "rejected", "Telegram отклонил отправку"
        ANSWERED = "answered", "Получен голос"

    ballot = models.ForeignKey(Ballot, on_delete=models.CASCADE)
    voter = models.ForeignKey(Participant, on_delete=models.CASCADE)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    poll_id = models.CharField("ID сообщения", max_length=255, unique=True, null=True, blank=True)
    option_ids = models.JSONField(default=list, blank=True)
    is_demo = models.BooleanField("демо", default=False)
    selected_nomination = models.ForeignKey(
        Nomination, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        verbose_name = "доставка"
        verbose_name_plural = "доставки"
        constraints = [
            models.UniqueConstraint(
                fields=["ballot", "voter", "is_demo"], name="one_poll_per_voter_ballot_mode",
            ),
        ]


class Vote(models.Model):
    delivery = models.OneToOneField(Delivery, on_delete=models.CASCADE)
    nomination = models.ForeignKey(Nomination, on_delete=models.CASCADE, related_name="votes")

    class Meta:
        verbose_name = "голос"
        verbose_name_plural = "голоса"


class ProcessedUpdate(models.Model):
    id = models.BigIntegerField(primary_key=True)
