from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path

from .models import Ballot, Delivery, DemoVotingLaunch, Nomination, Participant, Vote, VotingLaunch
from .voting import LaunchError, launch_demo_voting, launch_voting, reset_voting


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
        "name", "partner", "telegram_tag", "chat_id", "given_nominations", "received_nominations",
    )
    readonly_fields = ("given_nominations", "received_nominations")
    search_fields = ("name", "telegram_tag")
    inlines = [ReceivedNominationInline, WrittenNominationInline]

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(
            given_total=Count("written", distinct=True),
            received_total=Count("received", distinct=True),
        )

    @admin.display(description="Сколько номинаций дал", ordering="given_total")
    def given_nominations(self, obj: Participant | None) -> int:
        return getattr(obj, "given_total", 0)

    @admin.display(description="Сколько номинаций получил", ordering="received_total")
    def received_nominations(self, obj: Participant | None) -> int:
        return getattr(obj, "received_total", 0)


@admin.register(Nomination)
class NominationAdmin(admin.ModelAdmin):
    list_display = ("recipient", "author", "text", "ballot")


class NominationInline(admin.TabularInline):
    model = Nomination
    fields = ("author", "recipient", "text", "vote_count")
    readonly_fields = ("author", "recipient", "text", "vote_count")
    extra = 0

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(total_votes=Count("votes"))

    @admin.display(description="Голосов")
    def vote_count(self, obj: Nomination) -> int:
        return getattr(obj, "total_votes", 0)


@admin.register(Ballot)
class BallotAdmin(admin.ModelAdmin):
    change_list_template = "admin/nominations/ballot/change_list.html"
    inlines = [NominationInline]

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
    list_filter = ("status",)


@admin.register(Vote)
class VoteAdmin(admin.ModelAdmin):
    list_display = ("delivery", "nomination")
