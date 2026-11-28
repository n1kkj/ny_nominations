from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.urls import path

from .models import Ballot, Delivery, Nomination, Participant
from .voting import LaunchError, launch_voting


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    list_display = ("name", "telegram_tag", "chat_id")
    readonly_fields = ("chat_id",)
    search_fields = ("name", "telegram_tag")


@admin.register(Nomination)
class NominationAdmin(admin.ModelAdmin):
    list_display = ("recipient", "author", "text", "ballot")
    readonly_fields = ("recipient", "author", "text", "ballot")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Nomination | None = None) -> bool:
        return (
            super().has_delete_permission(request, obj)
            and obj is not None
            and obj.ballot_id is None
        )


class NominationInline(admin.TabularInline):
    model = Nomination
    fields = ("author", "text", "vote_count")
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request: HttpRequest, obj: Ballot | None = None) -> bool:
        return False

    def get_queryset(self, request: HttpRequest):
        return super().get_queryset(request).annotate(total_votes=Count("votes"))

    @admin.display(description="Голосов")
    def vote_count(self, obj: Nomination) -> int:
        return obj.total_votes


@admin.register(Ballot)
class BallotAdmin(admin.ModelAdmin):
    change_list_template = "admin/nominations/ballot/change_list.html"
    inlines = [NominationInline]
    readonly_fields = ("recipient",)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Ballot | None = None) -> bool:
        return False

    def get_urls(self) -> list:
        return [
            path("launch/", self.admin_site.admin_view(self.launch), name="nominations_ballot_launch"),
        ] + super().get_urls()

    def changelist_view(self, request: HttpRequest, extra_context: dict | None = None) -> HttpResponse:
        context = {"can_launch_voting": self.has_change_permission(request), **(extra_context or {})}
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


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    list_display = ("ballot", "voter", "status", "poll_id")
    list_filter = ("status",)
    readonly_fields = ("ballot", "voter", "status", "poll_id", "option_ids")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Delivery | None = None) -> bool:
        return False
