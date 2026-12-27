from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.contrib.admin import SimpleListFilter
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import User
from django.utils.html import format_html, strip_tags
from django.utils.text import Truncator
from .models import (
    Game,
    Category,
    Question,
    Answer,
    QuestionType,
    QuestionRound,
    GameSession,
    SessionTeam,
    SessionRound,
    TeamAnswer,
    UserProfile,
)
from .widgets import S3ImageUploadWidget, S3VideoUploadWidget
from .ai_drafts import can_review, can_view_evidence
from .question_bank import (
    add_from_bank,
    assignment,
    lineup_is_locked,
    next_question_number,
    return_to_bank,
    round_for_number,
    save_question,
)

# ============================================================================
# USER PROFILE ADMIN
# ============================================================================


class UserProfileInline(admin.StackedInline):
    """Inline UserProfile in User admin."""

    model = UserProfile
    can_delete = False
    verbose_name_plural = "Profile"
    fk_name = "user"


class UserAdmin(BaseUserAdmin):
    """Extended User admin with UserProfile inline."""

    inlines = (UserProfileInline,)
    list_display = (
        "email",
        "first_name",
        "last_name",
        "is_staff",
        "is_game_admin",
        "date_joined",
    )
    list_select_related = ("profile",)

    def is_game_admin(self, obj):
        """Display if user is a game admin."""
        if hasattr(obj, "profile"):
            return obj.profile.is_game_admin
        return False

    is_game_admin.boolean = True
    is_game_admin.short_description = "Game Admin"

    def get_inline_instances(self, request, obj=None):
        if not obj:
            return list()
        return super().get_inline_instances(request, obj)


# Re-register User with new UserAdmin
admin.site.unregister(User)
admin.site.register(User, UserAdmin)


# Custom filter for alphabetically sorted categories
class AlphabeticalCategoryFilter(SimpleListFilter):
    title = "category"  # Display name in the admin sidebar
    parameter_name = "category"  # URL parameter name

    def lookups(self, request, model_admin):
        # Get all categories used in questions, ordered alphabetically
        categories = (
            Category.objects.filter(questions__isnull=False).distinct().order_by("name")
        )
        return [(cat.id, cat.name) for cat in categories]

    def queryset(self, request, queryset):
        # Filter the queryset based on the selected category
        if self.value():
            return queryset.filter(category__id=self.value())
        return queryset


class QuestionAdminForm(forms.ModelForm):
    new_category_name = forms.CharField(
        required=False,
        help_text="Enter a new category name, or leave blank to select an existing category.",
    )

    class Meta:
        model = Question
        fields = "__all__"
        help_texts = {
            "question_image_url": "Enter only the S3 path (e.g., /2021/March/image.jpg). CloudFront domain will be added automatically.",
            "answer_image_url": "Enter only the S3 path (e.g., /2021/March/image.jpg). CloudFront domain will be added automatically.",
        }
        widgets = {
            "text": forms.Textarea(attrs={"rows": 5, "cols": 80}),
            "answer_bank": forms.Textarea(attrs={"rows": 3, "cols": 80}),
            "question_image": S3ImageUploadWidget(field_name="question_image"),
            "answer_image": S3ImageUploadWidget(field_name="answer_image"),
            "question_video": S3VideoUploadWidget(field_name="question_video"),
            "answer_video": S3VideoUploadWidget(field_name="answer_video"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_assignment = assignment(self.instance)
        # Order categories alphabetically by name
        if "category" in self.fields:
            self.fields["category"].queryset = Category.objects.all().order_by("name")

        if not self.instance.pk:
            # Set a default placeholder
            self.fields["question_number"].widget.attrs["placeholder"] = "..."

    def clean(self):
        cleaned_data = super().clean()
        category = cleaned_data.get("category")
        new_category_name = cleaned_data.get("new_category_name")

        # Ensure either an existing category or a new category name is provided
        if not category and not new_category_name:
            raise forms.ValidationError(
                "Please select an existing category or provide a new category name."
            )

        game = cleaned_data.get("game")
        if game is None and "game" not in self.errors:
            cleaned_data["question_number"] = None
            cleaned_data["game_round"] = None
        elif game is not None and "question_number" not in self.errors:
            number = cleaned_data.get("question_number")
            if number is None:
                number = next_question_number(game.pk)
                cleaned_data["question_number"] = number
            if number > 0 and (
                self.original_assignment[:2] != (game.pk, number)
                or not cleaned_data.get("game_round")
            ):
                cleaned_data["game_round"] = round_for_number(number)
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        new_category_name = self.cleaned_data.get("new_category_name")
        if new_category_name:
            instance.category, _ = Category.objects.get_or_create(
                name=new_category_name
            )
        if commit:
            save_question(instance, expected_assignment=self.original_assignment)
            self.save_m2m()
        return instance

    class Media:
        js = (
            "js/question_admin.js",
            "js/category_defaults.js",
            "js/conditional_fields.js",
        )


class AnswerInlineForm(forms.ModelForm):
    class Meta:
        model = Answer
        fields = "__all__"
        widgets = {
            "text": forms.Textarea(attrs={"rows": 3, "cols": 80}),
            "question_image": S3ImageUploadWidget(field_name="question_image"),
            "answer_image": S3ImageUploadWidget(field_name="answer_image"),
            "question_video": S3VideoUploadWidget(field_name="question_video"),
            "answer_video": S3VideoUploadWidget(field_name="answer_video"),
        }

    def save(self, commit=True):
        instance = super().save(commit=False)

        # Save the instance first to generate IDs, etc.
        if commit:
            instance.save()
            # After saving, update the URL fields to match the file fields
            if instance.question_image:
                instance.question_image_url = instance.question_image.name

            if instance.answer_image:
                instance.answer_image_url = instance.answer_image.name

            if instance.question_video:
                instance.question_video_url = instance.question_video.name

            if instance.answer_video:
                instance.answer_video_url = instance.answer_video.name

            # Save again to update URLs
            instance.save()

        return instance


class AnswerInline(admin.StackedInline):
    model = Answer
    form = AnswerInlineForm
    extra = 0
    min_num = 1
    max_num = 10
    verbose_name = "Answer"
    verbose_name_plural = "Answers"
    fieldsets = (
        (None, {"fields": ("text", "answer_text", "points", "correct_rank")}),
        (
            "Answer media",
            {
                "fields": (
                    "question_image",
                    "answer_image",
                    "question_video",
                    "answer_video",
                ),
                "classes": ("collapse",),
            },
        ),
    )

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)

        # Add initialization for the formset to handle ordering
        original_init = formset.__init__

        def __init__(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            for i, form in enumerate(self.forms):
                if not form.instance.pk and not form.initial.get("display_order"):
                    form.initial["display_order"] = i + 1

        formset.__init__ = __init__
        return formset


class BankAssignmentFilter(SimpleListFilter):
    title = "assignment"
    parameter_name = "assignment"

    def lookups(self, request, model_admin):
        return [("bank", "In question bank"), ("assigned", "Assigned to a game")]

    def queryset(self, request, queryset):
        if self.value() == "bank":
            return queryset.filter(game__isnull=True)
        if self.value() == "assigned":
            return queryset.filter(game__isnull=False)
        return queryset


# Admin customization for Question
class QuestionAdmin(admin.ModelAdmin):
    form = QuestionAdminForm
    list_display = (
        "question_summary",
        "assignment_status",
        "category",
        "question_type",
        "total_points",
    )
    fieldsets = (
        (
            "Question",
            {"fields": ("text", "question_type", "category", "new_category_name")},
        ),
        (
            "Scoring and answer bank",
            {"fields": ("total_points", "answer_bank")},
        ),
        (
            "Question and answer media",
            {
                "fields": (
                    "question_image",
                    "answer_image",
                    "question_video",
                    "answer_video",
                ),
                "classes": ("collapse", "after-answers"),
            },
        ),
        (
            "Game assignment",
            {
                "fields": ("game", "question_number", "game_round"),
                "description": "Leave game blank to keep this question in the bank. "
                "Choose a game to assign a number and round.",
                "classes": ("collapse", "after-answers"),
            },
        ),
        (
            "Advanced media URLs",
            {
                "fields": (
                    "question_image_url",
                    "answer_image_url",
                    "question_video_url",
                    "answer_video_url",
                ),
                "description": "Optional path overrides for existing media. "
                "Ordinary uploads do not require these fields.",
                "classes": ("collapse", "after-answers"),
            },
        ),
    )
    list_filter = (
        BankAssignmentFilter,
        "game",
        AlphabeticalCategoryFilter,
        "question_type",
    )
    search_fields = ["text"]

    inlines = [AnswerInline]  # Inline answers in the question form

    # Order by game_order (descending, most recent first), then question_number (descending)
    ordering = ["-game__game_order", "-question_number"]
    list_select_related = ("game", "category", "question_type", "game_round")
    change_list_template = "admin/quiz/question/change_list.html"
    change_form_template = "admin/quiz/question/change_form.html"
    actions = None  # Deletion must use the protected per-question permission check.

    class Media:
        css = {"all": ("css/admin_authoring.css",)}

    @admin.display(description="Question", ordering="text")
    def question_summary(self, obj):
        return Truncator(" ".join(strip_tags(obj.text).split())).chars(140)

    @admin.display(description="Assignment", ordering="game__game_order")
    def assignment_status(self, obj):
        if obj.game_id is None:
            return format_html(
                '<span class="authoring-badge">{}</span>', "In question bank"
            )
        return format_html(
            '<span class="authoring-badge">Assigned</span>'
            '<span class="authoring-assignment">{} · Q{} · {}</span>',
            obj.game,
            obj.question_number,
            obj.game_round or "Unspecified round",
        )

    def get_urls(self):
        return [
            path(
                "<int:question_id>/return-to-bank/",
                self.admin_site.admin_view(self.return_to_bank_view),
                name="quiz_question_return_to_bank",
            ),
        ] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(
            request,
            {
                **(extra_context or {}),
                "can_review_ai_drafts": can_review(request.user),
                "can_view_saved_evidence": can_view_evidence(request.user),
            },
        )

    def save_model(self, request, obj, form, change):
        if assignment(obj) != form.original_assignment:
            game_ids = {obj.game_id, form.original_assignment[0]} - {None}
            game_admin = self.admin_site._registry[Game]
            for game in Game.objects.filter(pk__in=game_ids):
                if not game_admin.has_change_permission(request, game):
                    raise PermissionDenied
        save_question(obj, expected_assignment=form.original_assignment)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # A concurrent assignment can invalidate a form after its validation.
        # The parent admin view rolls back its transaction before we redirect.
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except ValidationError as error:
            self.message_user(request, " ".join(error.messages), messages.ERROR)
            return HttpResponseRedirect(request.path)

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        context["round_ids"] = {
            str(round.round_number): round.pk for round in QuestionRound.objects.all()
        }
        # ModelForm validation mutates obj even on an invalid POST. Summaries
        # and action availability must describe persisted state, not those edits.
        saved = (
            Question.objects.select_related("game", "game_round")
            .filter(pk=obj.pk)
            .first()
            if obj and obj.pk
            else None
        )
        context["saved_question"] = saved
        context["can_view_question_bank"] = self.has_view_or_change_permission(request)
        context["lineup_locked"] = bool(
            saved and saved.game_id and lineup_is_locked(saved.game)
        )
        context["can_view_game"] = bool(
            saved
            and saved.game_id
            and self.admin_site._registry[Game].has_view_or_change_permission(
                request, saved.game
            )
        )
        context["can_return_to_bank"] = bool(
            saved
            and saved.game_id
            and not context["lineup_locked"]
            and self.has_change_permission(request, saved)
            and self.admin_site._registry[Game].has_change_permission(
                request, saved.game
            )
        )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.game_id and lineup_is_locked(obj.game):
            return False
        return super().has_delete_permission(request, obj)

    def return_to_bank_view(self, request, question_id):
        question = get_object_or_404(
            Question.objects.select_related("game"), pk=question_id
        )
        if not self.has_change_permission(request, question):
            raise PermissionDenied
        game = question.game
        if game and not self.admin_site._registry[Game].has_change_permission(
            request, game
        ):
            raise PermissionDenied
        form = ReturnToBankForm(
            request.POST if request.method == "POST" else None,
            initial={"expected_game_id": question.game_id},
        )
        if request.method == "POST" and form.is_valid():
            try:
                return_to_bank(
                    question.pk, expected_game_id=form.cleaned_data["expected_game_id"]
                )
            except ValidationError as error:
                form.add_error(None, " ".join(error.messages))
            else:
                self.message_user(request, "Question returned to the bank.")
                return HttpResponseRedirect(
                    reverse("admin:quiz_game_change", args=[game.pk])
                )
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": "Return question to bank",
            "question": question,
            "form": form,
            "game": game,
            "lineup_locked": bool(game and lineup_is_locked(game)),
        }
        return TemplateResponse(
            request, "admin/quiz/question/return_to_bank.html", context
        )


class ReturnToBankForm(forms.Form):
    expected_game_id = forms.IntegerField(widget=forms.HiddenInput)


class BankAssignmentForm(forms.Form):
    question_number = forms.IntegerField(min_value=1, label="Question number")

    def __init__(self, *args, game, question, **kwargs):
        self.game = game
        self.question = question
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        if self.question.game_id is not None:
            raise ValidationError(
                "This question is no longer in the bank. Choose another question."
            )
        if lineup_is_locked(self.game):
            raise ValidationError(
                "This game's lineup is locked because it has been played or has a session."
            )
        number = data.get("question_number")
        if number is not None:
            if self.game.questions.filter(question_number=number).exists():
                self.add_error(
                    "question_number", "That slot is occupied. Choose an empty slot."
                )
            data["game_round"] = round_for_number(number)
        return data


# Admin customization for Game
class GameAdminForm(forms.ModelForm):
    class Meta:
        model = Game
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Set a default placeholder for new games
        if not self.instance.pk:
            self.fields["game_order"].widget.attrs["placeholder"] = "..."

    class Media:
        js = ("js/game_admin.js",)


class GameAdmin(admin.ModelAdmin):
    form = GameAdminForm
    list_display = (
        "name",
        "owner",
        "has_been_played",
        "is_public",
        "is_password_protected",
        "created_at",
    )
    list_filter = (
        "is_draft",
        "has_been_played",
        "is_password_protected",
        "is_public",
        "is_example_game",
        "owner",
    )
    readonly_fields = ("name", "game_number")
    fieldsets = (
        (
            "Game details",
            {"fields": ("name", "subtitle", "description")},
        ),
        (
            "Access and hosting",
            {
                "fields": ("owner", "is_public", "is_example_game"),
                "description": "Hosting access and game passwords are separate settings.",
            },
        ),
        (
            "Password protection",
            {
                "fields": ("is_password_protected", "password"),
                "classes": ("collapse",),
            },
        ),
        (
            "History and advanced settings",
            {
                "fields": (
                    "game_number",
                    "has_been_played",
                    "original_date",
                    "legacy_name",
                    "game_order",
                    "is_draft",
                ),
                "classes": ("collapse",),
                "description": "Legacy naming, ordering, and draft settings. "
                "Ordinary game assembly does not require draft status.",
            },
        ),
    )
    ordering = ["-game_order"]
    autocomplete_fields = ["owner"]
    change_form_template = "admin/quiz/game/change_form.html"

    class Media:
        css = {"all": ("css/admin_authoring.css",)}

    def get_urls(self):
        return [
            path(
                "<int:game_id>/question-bank/",
                self.admin_site.admin_view(self.question_bank_view),
                name="quiz_game_question_bank",
            ),
            path(
                "<int:game_id>/question-bank/<int:question_id>/",
                self.admin_site.admin_view(self.add_question_view),
                name="quiz_game_add_question",
            ),
        ] + super().get_urls()

    def _assembly_game(self, request, game_id):
        game = get_object_or_404(Game, pk=game_id)
        if not self.has_change_permission(request, game):
            raise PermissionDenied
        if not self.admin_site._registry[Question].has_change_permission(request):
            raise PermissionDenied
        return game

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        game = Game.objects.filter(pk=obj.pk).first() if obj and obj.pk else None
        context["saved_game"] = game
        if game:
            questions = list(
                game.questions.select_related("category", "game_round").order_by(
                    "question_number"
                )
            )
            numbers = {question.question_number for question in questions}
            rounds = {}
            for question in questions:
                group = rounds.setdefault(
                    question.game_round_id,
                    {"round": question.game_round, "questions": []},
                )
                group["questions"].append(question)
            question_admin = self.admin_site._registry[Question]
            context.update(
                {
                    "lineup_rounds": sorted(
                        rounds.values(),
                        key=lambda group: (
                            group["round"] is None,
                            group["round"].round_number if group["round"] else 0,
                        ),
                    ),
                    "lineup_count": len(questions),
                    "empty_slots": [
                        number
                        for number in range(1, max(numbers, default=0) + 1)
                        if number not in numbers
                    ],
                    "next_slot": next_question_number(game.pk),
                    "lineup_locked": lineup_is_locked(game),
                    "can_view_questions": question_admin.has_view_or_change_permission(
                        request
                    ),
                    "can_assemble": self.has_change_permission(request, game)
                    and question_admin.has_change_permission(request),
                }
            )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def question_bank_view(self, request, game_id):
        game = self._assembly_game(request, game_id)
        questions = (
            Question.objects.filter(game__isnull=True)
            .select_related("category", "question_type")
            .order_by("-created_at", "-pk")
        )
        query = request.GET.get("q", "").strip()
        if query:
            questions = questions.filter(text__icontains=query)
        category = request.GET.get("category", "")
        question_type = request.GET.get("question_type", "")
        if category.isdecimal():
            questions = questions.filter(category_id=int(category))
        if question_type.isdecimal():
            questions = questions.filter(question_type_id=int(question_type))
        page = Paginator(questions, 25).get_page(request.GET.get("page"))
        params = request.GET.copy()
        params.pop("page", None)
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Add from question bank: {game}",
            "game": game,
            "page_obj": page,
            "query": query,
            "categories": Category.objects.order_by("name"),
            "question_types": QuestionType.objects.order_by("name"),
            "selected_category": category,
            "selected_type": question_type,
            "page_query": params.urlencode(),
            "lineup_locked": lineup_is_locked(game),
        }
        return TemplateResponse(request, "admin/quiz/game/question_bank.html", context)

    def add_question_view(self, request, game_id, question_id):
        game = self._assembly_game(request, game_id)
        question = get_object_or_404(Question, pk=question_id)
        if not self.admin_site._registry[Question].has_change_permission(
            request, question
        ):
            raise PermissionDenied
        number = next_question_number(game.pk)
        form = BankAssignmentForm(
            request.POST if request.method == "POST" else None,
            initial={"question_number": number},
            game=game,
            question=question,
        )
        if request.method == "POST" and form.is_valid():
            try:
                add_from_bank(question.pk, game, form.cleaned_data["question_number"])
            except ValidationError as error:
                form.add_error(None, " ".join(error.messages))
            else:
                self.message_user(
                    request,
                    f"Question added to {game} at slot {form.cleaned_data['question_number']}.",
                )
                return HttpResponseRedirect(
                    reverse("admin:quiz_game_change", args=[game.pk])
                )
        proposed_round = (
            form.cleaned_data.get("game_round")
            if form.is_bound and hasattr(form, "cleaned_data")
            else None
        )
        if not form.is_bound:
            try:
                proposed_round = round_for_number(number)
            except ValidationError as error:
                proposed_round = " ".join(error.messages)
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Add question to {game}",
            "game": game,
            "question": question,
            "form": form,
            "proposed_round": proposed_round,
            "round_names": {
                str(round.round_number): round.name
                for round in QuestionRound.objects.all()
            },
            "lineup_locked": lineup_is_locked(game),
        }
        return TemplateResponse(request, "admin/quiz/game/add_question.html", context)

    def save_model(self, request, obj, form, change):
        # Password is stored as plain text for simple game access control
        super().save_model(request, obj, form, change)


class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "get_games")
    list_filter = ("games",)
    search_fields = ["name"]

    # Custom method to display related games
    def get_games(self, obj):
        return ", ".join([game.name for game in obj.games.all()])

    get_games.short_description = "Games"


# Registering the models with custom admin interfaces
admin.site.register(Game, GameAdmin)
admin.site.register(Category, CategoryAdmin)
admin.site.register(Question, QuestionAdmin)
admin.site.register(QuestionType)
admin.site.register(QuestionRound)


# ============================================================================
# SESSION ADMIN CUSTOMIZATION
# ============================================================================


class SessionTeamInline(admin.TabularInline):
    """Inline display of teams within a game session"""

    model = SessionTeam
    extra = 0
    fields = (
        "name",
        "score",
        "joined_at",
        "joined_late",
        "last_seen",
    )
    readonly_fields = ("token", "joined_at", "last_seen")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        # Don't allow adding teams through admin (should use API)
        return False


class SessionRoundInline(admin.TabularInline):
    """Inline display of rounds within a game session"""

    model = SessionRound
    extra = 0
    fields = (
        "round",
        "status",
        "started_at",
        "locked_at",
        "scored_at",
    )
    readonly_fields = ("started_at", "locked_at", "scored_at")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        # Rounds are auto-created when session is created
        return False


class SessionStatusFilter(SimpleListFilter):
    """Custom filter for session status"""

    title = "session status"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return GameSession.Status.choices

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(status=self.value())
        return queryset


class GameSessionAdmin(admin.ModelAdmin):
    """Admin interface for GameSession"""

    list_display = (
        "code",
        "game",
        "host_user",
        "admin_name",
        "status",
        "team_count",
        "created_at",
        "started_at",
    )
    list_filter = (
        SessionStatusFilter,
        "game",
        "host_user",
        "created_at",
        "allow_late_joins",
    )
    search_fields = ("code", "admin_name", "game__name", "host_user__email")
    readonly_fields = (
        "code",
        "admin_token",
        "created_at",
        "started_at",
        "completed_at",
        "admin_last_seen",
        "display_admin_token",
    )
    fieldsets = (
        (
            "Session Info",
            {
                "fields": (
                    "code",
                    "game",
                    "host_user",
                    "admin_name",
                    "status",
                    "status_before_pause",
                )
            },
        ),
        (
            "Game State",
            {
                "fields": (
                    "current_round",
                    "current_question",
                )
            },
        ),
        (
            "Settings",
            {
                "fields": (
                    "max_teams",
                    "allow_late_joins",
                )
            },
        ),
        (
            "Security & Timestamps",
            {
                "fields": (
                    "display_admin_token",
                    "created_at",
                    "started_at",
                    "completed_at",
                    "admin_last_seen",
                ),
                "classes": ("collapse",),
            },
        ),
    )

    inlines = [SessionTeamInline, SessionRoundInline]
    ordering = ["-created_at"]

    actions = ["end_session", "recalculate_team_scores"]

    def team_count(self, obj):
        """Display number of teams"""
        return obj.teams.count()

    team_count.short_description = "Teams"

    def display_admin_token(self, obj):
        """Display admin token with copy button"""
        if obj.admin_token:
            return format_html(
                '<input type="text" value="{}" readonly style="width: 300px;" '
                "onclick=\"this.select(); document.execCommand('copy');\" "
                'title="Click to copy" />',
                obj.admin_token,
            )
        return "-"

    display_admin_token.short_description = "Admin Token (click to copy)"

    def end_session(self, request, queryset):
        """Custom action to end selected sessions"""
        from django.utils import timezone

        count = 0
        for session in queryset:
            if session.status != GameSession.Status.COMPLETED:
                session.status = GameSession.Status.COMPLETED
                session.completed_at = timezone.now()
                session.save()
                count += 1

        self.message_user(request, f"{count} session(s) marked as completed.")

    end_session.short_description = "End selected sessions"

    def recalculate_team_scores(self, request, queryset):
        """Recalculate all team scores for selected sessions"""
        from django.db.models import Sum

        count = 0
        for session in queryset:
            for team in session.teams.all():
                team.score = (
                    team.answers.filter(points_awarded__isnull=False).aggregate(
                        total=Sum("points_awarded")
                    )["total"]
                    or 0
                )
                team.save()
                count += 1

        self.message_user(request, f"Recalculated scores for {count} team(s).")

    recalculate_team_scores.short_description = "Recalculate team scores"


class TeamAnswerInline(admin.TabularInline):
    """Inline display of answers within a team"""

    model = TeamAnswer
    extra = 0
    fields = (
        "question",
        "answer_text",
        "points_awarded",
        "is_locked",
        "submitted_at",
    )
    readonly_fields = ("submitted_at", "updated_at", "scored_at")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        # Don't allow adding answers through admin
        return False


class SessionTeamAdmin(admin.ModelAdmin):
    """Admin interface for SessionTeam"""

    list_display = (
        "name",
        "session_code",
        "score",
        "joined_at",
        "joined_late",
        "answer_count",
    )
    list_filter = ("joined_late", "session__game", "session__status")
    search_fields = ("name", "session__code", "session__game__name")
    readonly_fields = ("token", "joined_at", "last_seen", "display_token")
    fieldsets = (
        (
            "Team Info",
            {
                "fields": (
                    "session",
                    "name",
                    "score",
                )
            },
        ),
        (
            "Status",
            {
                "fields": (
                    "joined_late",
                    "joined_at",
                    "last_seen",
                )
            },
        ),
        (
            "Security",
            {
                "fields": ("display_token",),
                "classes": ("collapse",),
            },
        ),
    )

    inlines = [TeamAnswerInline]
    ordering = ["-session__created_at", "-score"]

    def session_code(self, obj):
        """Display session code"""
        return obj.session.code

    session_code.short_description = "Session"
    session_code.admin_order_field = "session__code"

    def answer_count(self, obj):
        """Display number of answers submitted"""
        return obj.answers.count()

    answer_count.short_description = "Answers"

    def display_token(self, obj):
        """Display team token with copy button"""
        if obj.token:
            return format_html(
                '<input type="text" value="{}" readonly style="width: 300px;" '
                "onclick=\"this.select(); document.execCommand('copy');\" "
                'title="Click to copy" />',
                obj.token,
            )
        return "-"

    display_token.short_description = "Team Token (click to copy)"


class RoundStatusFilter(SimpleListFilter):
    """Custom filter for round status"""

    title = "round status"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return SessionRound.Status.choices

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(status=self.value())
        return queryset


class SessionRoundAdmin(admin.ModelAdmin):
    """Admin interface for SessionRound"""

    list_display = (
        "session_code",
        "round_name",
        "round_number",
        "status",
        "started_at",
        "scored_at",
    )
    list_filter = (RoundStatusFilter, "session__game")
    search_fields = ("session__code", "round__name")
    readonly_fields = ("started_at", "locked_at", "scored_at")
    fieldsets = (
        (
            "Round Info",
            {
                "fields": (
                    "session",
                    "round",
                    "status",
                )
            },
        ),
        (
            "Timestamps",
            {
                "fields": (
                    "started_at",
                    "locked_at",
                    "scored_at",
                )
            },
        ),
    )

    ordering = ["-session__created_at", "round__round_number"]

    def session_code(self, obj):
        """Display session code"""
        return obj.session.code

    session_code.short_description = "Session"
    session_code.admin_order_field = "session__code"

    def round_name(self, obj):
        """Display round name"""
        return obj.round.name

    round_name.short_description = "Round"
    round_name.admin_order_field = "round__name"

    def round_number(self, obj):
        """Display round number"""
        return obj.round.round_number

    round_number.short_description = "#"
    round_number.admin_order_field = "round__round_number"


class TeamAnswerAdmin(admin.ModelAdmin):
    """Admin interface for TeamAnswer"""

    list_display = (
        "team_name",
        "session_code",
        "question_number",
        "answer_preview",
        "points_awarded",
        "is_locked",
        "submitted_at",
    )
    list_filter = (
        "is_locked",
        "session_round__session__game",
        "session_round__status",
    )
    search_fields = (
        "team__name",
        "team__session__code",
        "question__text",
        "answer_text",
    )
    readonly_fields = ("submitted_at", "updated_at", "scored_at")
    fieldsets = (
        (
            "Answer Info",
            {
                "fields": (
                    "team",
                    "question",
                    "session_round",
                    "answer_text",
                )
            },
        ),
        (
            "Scoring",
            {
                "fields": (
                    "points_awarded",
                    "is_locked",
                    "scored_at",
                )
            },
        ),
        (
            "Timestamps",
            {
                "fields": (
                    "submitted_at",
                    "updated_at",
                ),
                "classes": ("collapse",),
            },
        ),
    )

    ordering = ["-submitted_at"]

    def team_name(self, obj):
        """Display team name"""
        return obj.team.name

    team_name.short_description = "Team"
    team_name.admin_order_field = "team__name"

    def session_code(self, obj):
        """Display session code"""
        return obj.team.session.code

    session_code.short_description = "Session"

    def question_number(self, obj):
        """Display question number"""
        return f"Q{obj.question.question_number}"

    question_number.short_description = "Question"
    question_number.admin_order_field = "question__question_number"

    def answer_preview(self, obj):
        """Display truncated answer text"""
        if obj.answer_text:
            return (
                obj.answer_text[:50] + "..."
                if len(obj.answer_text) > 50
                else obj.answer_text
            )
        return "(empty)"

    answer_preview.short_description = "Answer"


# Register session models
admin.site.register(GameSession, GameSessionAdmin)
admin.site.register(SessionTeam, SessionTeamAdmin)
admin.site.register(SessionRound, SessionRoundAdmin)
admin.site.register(TeamAnswer, TeamAnswerAdmin)
