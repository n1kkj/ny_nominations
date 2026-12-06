from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, OuterRef, Prefetch, Q, Subquery
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils.html import format_html_join
from django.urls import path

from .models import Ballot, Delivery, DemoVotingLaunch, Nomination, Participant, Vote, VotingLaunch
from .voting import LaunchError, launch_demo_voting, launch_voting, reset_voting


def format_voters(obj: Nomination) -> str:
    votes = getattr(obj, "real_votes", None)
    if votes is None:
        votes = obj.votes.filter(delivery__is_demo=False).select_related("delivery__voter")
    names = [vote.delivery.voter.name for vote in votes]
    if not names:
        return "—"
    return format_html_join("", "<div>{}</div>", ((name,) for name in names))


class ReceivedNominationInline(admin.TabularInline):
    model = Nomination
    fk_name = "recipient"
    fields = ("author", "text", "vote_count")
    readonly_fields = ("vote_count",)
    extra = 0
    can_delete = True
    verbose_name = "полученная номинация"
    verbose_name_plural = "номинации, которые дали этому участнику"

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(total_votes=Count("votes"))

    @admin.display(description="Голосов")
    def vote_count(self, obj: Nomination) -> int:
        return getattr(obj, "total_votes", 0)

    def has_add_permission(self, request: HttpRequest, obj: Nomination | None = None) -> bool:
        return False


class WrittenNominationInline(admin.TabularInline):
    model = Nomination
    fk_name = "author"
    fields = ("recipient", "text")
    extra = 0
    can_delete = True
    verbose_name = "написанная номинация"
    verbose_name_plural = "номинации, которые этот участник дал"

    def has_add_permission(self, request: HttpRequest, obj: Nomination | None = None) -> bool:
        return False


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    list_display = (
        "name", "partner", "chat_id", "votes_cast", "winning_variant",
    )
    search_fields = ("name", "telegram_tag")
    inlines = [ReceivedNominationInline, WrittenNominationInline]

    def get_queryset(self, request: HttpRequest):
        winning_nominations = Nomination.objects.filter(recipient=OuterRef("pk")).annotate(
            total_votes=Count("votes", filter=Q(votes__delivery__is_demo=False)),
        ).order_by("-total_votes", "pk")
        return super().get_queryset(request).annotate(
            votes_cast_total=Count(
                "delivery__vote", filter=Q(delivery__is_demo=False), distinct=True,
            ),
            winning_variant_text=Subquery(winning_nominations.values("text")[:1]),
            winning_variant_votes=Subquery(winning_nominations.values("total_votes")[:1]),
            winning_variant_author=Subquery(winning_nominations.values("author__name")[:1]),
        )

    @admin.display(description="Голосов отдал", ordering="votes_cast_total")
    def votes_cast(self, obj: Participant | None) -> int:
        return getattr(obj, "votes_cast_total", 0)

    @admin.display(description="Побеждающий вариант", ordering="winning_variant_text")
    def winning_variant(self, obj: Participant | None) -> str:
        text = getattr(obj, "winning_variant_text", None)
        votes = getattr(obj, "winning_variant_votes", 0) or 0
        if not text or not votes:
            return "—"
        author = getattr(obj, "winning_variant_author", "")
        return f"{text} ({votes}) — {author}"


@admin.register(Nomination)
class NominationAdmin(admin.ModelAdmin):
    list_display = ("recipient", "text", "author", "vote_count", "voters")
    list_filter = ("recipient",)
    search_fields = ("text", "recipient__name", "author__name")

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(
            total_votes=Count("votes", filter=Q(votes__delivery__is_demo=False)),
        ).prefetch_related(Prefetch(
            "votes",
            queryset=Vote.objects.filter(delivery__is_demo=False).select_related("delivery__voter"),
            to_attr="real_votes",
        ))

    @admin.display(description="Голосов", ordering="total_votes")
    def vote_count(self, obj: Nomination | None) -> int:
        return getattr(obj, "total_votes", 0)

    @admin.display(description="Кто проголосовал")
    def voters(self, obj: Nomination) -> str:
        return format_voters(obj)


class NominationInline(admin.TabularInline):
    model = Nomination
    fields = ("author", "recipient", "text", "vote_count", "voters")
    readonly_fields = ("author", "recipient", "text", "vote_count", "voters")
    extra = 0

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(
            total_votes=Count("votes", filter=Q(votes__delivery__is_demo=False)),
        ).prefetch_related(Prefetch(
            "votes",
            queryset=Vote.objects.filter(delivery__is_demo=False).select_related("delivery__voter"),
            to_attr="real_votes",
        ))

    @admin.display(description="Голосов")
    def vote_count(self, obj: Nomination) -> int:
        return getattr(obj, "total_votes", 0)

    @admin.display(description="Кто проголосовал")
    def voters(self, obj: Nomination) -> str:
        return format_voters(obj)


@admin.register(Ballot)
class BallotAdmin(admin.ModelAdmin):
    change_list_template = "admin/nominations/ballot/change_list.html"
    inlines = [NominationInline]
    list_display = ("recipient", "nomination_count", "vote_count")
    search_fields = ("recipient__name", "recipient__telegram_tag")

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(
            nomination_total=Count("nominations", distinct=True),
            vote_total=Count(
                "nominations__votes",
                filter=Q(nominations__votes__delivery__is_demo=False),
                distinct=True,
            ),
        )

    @admin.display(description="Номинаций", ordering="nomination_total")
    def nomination_count(self, obj: Ballot | None) -> int:
        return getattr(obj, "nomination_total", 0)

    @admin.display(description="Голосов", ordering="vote_total")
    def vote_count(self, obj: Ballot | None) -> int:
        return getattr(obj, "vote_total", 0)

    def get_urls(self) -> list:
        return [
            path("reset/", self.admin_site.admin_view(self.reset), name="nominations_ballot_reset"),
            path("launch/", self.admin_site.admin_view(self.launch), name="nominations_ballot_launch"),
            path("demo/", self.admin_site.admin_view(self.demo), name="nominations_ballot_demo"),
        ] + super().get_urls()

    def changelist_view(self, request: HttpRequest, extra_context: dict | None = None) -> HttpResponse:
        context = {
            **(extra_context or {}),
            "can_launch_voting": self.has_change_permission(request),
            "can_demo_voting": self.has_change_permission(request),
            "can_reset_voting": request.user.is_superuser and (
                VotingLaunch.objects.filter(pk=1).exists()
                or DemoVotingLaunch.objects.filter(pk=1).exists()
            ),
            "admin_total_votes": Vote.objects.filter(delivery__is_demo=False).count(),
            "admin_answered_deliveries": Delivery.objects.filter(
                is_demo=False, status=Delivery.Status.ANSWERED,
            ).count(),
            "admin_pending_deliveries": Delivery.objects.filter(
                is_demo=False,
            ).exclude(status=Delivery.Status.ANSWERED).count(),
            "admin_participants_count": Participant.objects.count(),
        }
        return super().changelist_view(request, extra_context=context)

    def launch(self, request: HttpRequest) -> HttpResponse:
        if not self.has_change_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        try:
            created = launch_voting()
        except LaunchError as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            if created:
                self.message_user(request, "Голосование запущено. Бот отправит опросы по очереди.")
            else:
                self.message_user(request, "Голосование уже запущено.", messages.INFO)
        return redirect("admin:nominations_ballot_changelist")

    def demo(self, request: HttpRequest) -> HttpResponse:
        if not self.has_change_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        try:
            created = launch_demo_voting()
        except LaunchError as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            if created:
                self.message_user(request, "Демо-голосование запущено для Никиты и Даши.")
            else:
                self.message_user(request, "Демо-голосование уже запущено.", messages.INFO)
        return redirect("admin:nominations_ballot_changelist")

    def reset(self, request: HttpRequest) -> HttpResponse:
        if not request.user.is_superuser:
            raise PermissionDenied
        if request.method == "POST":
            try:
                reset_voting()
            except LaunchError as error:
                self.message_user(request, str(error), messages.ERROR)
            else:
                self.message_user(request, "Голосование сброшено. Сбор номинаций снова открыт.")
            return redirect("admin:nominations_ballot_changelist")
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET", "POST"])
        return TemplateResponse(request, "admin/nominations/ballot/reset.html", {
            **self.admin_site.each_context(request),
            "title": "Сбросить голосование",
        })


class DeliveryForm(forms.ModelForm):
    class Meta:
        model = Delivery
        fields = "__all__"

    def clean_option_ids(self) -> list:
        values = self.cleaned_data["option_ids"]
        if values is None:
            return []
        if not isinstance(values, list) or any(type(pk) is not int or pk <= 0 for pk in values):
            raise ValidationError("Введите список положительных целых ID номинаций.")
        return values


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    form = DeliveryForm
    list_display = ("ballot", "voter", "status", "is_demo", "poll_id")
    list_filter = ("status", "is_demo", "ballot__recipient")
    search_fields = ("voter__name", "ballot__recipient__name")
    list_select_related = ("ballot__recipient", "voter")


@admin.register(Vote)
class VoteAdmin(admin.ModelAdmin):
    list_display = (
        "voter", "recipient", "nomination_text", "nomination_vote_count", "nomination_author",
    )
    list_filter = ("nomination__recipient",)
    search_fields = ("voter__name", "nomination__text", "nomination__recipient__name")
    list_select_related = ("delivery__voter", "nomination__recipient", "nomination__author")

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(
            nomination_total_votes=Count(
                "nomination__votes",
                filter=Q(nomination__votes__delivery__is_demo=False),
                distinct=True,
            ),
        )

    @admin.display(description="Кто голосовал", ordering="delivery__voter")
    def voter(self, obj: Vote | None) -> str:
        return str(obj.delivery.voter) if obj else "—"

    @admin.display(description="За участника", ordering="nomination__recipient")
    def recipient(self, obj: Vote | None) -> str:
        return str(obj.nomination.recipient) if obj else "—"

    @admin.display(description="Вариант")
    def nomination_text(self, obj: Vote | None) -> str:
        return obj.nomination.text if obj else "—"

    @admin.display(description="Всего голосов", ordering="nomination_total_votes")
    def nomination_vote_count(self, obj: Vote | None) -> int:
        return getattr(obj, "nomination_total_votes", 0)

    @admin.display(description="Автор номинации", ordering="nomination__author")
    def nomination_author(self, obj: Vote | None) -> str:
        return str(obj.nomination.author) if obj else "—"
