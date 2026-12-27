"""Dedicated admin views; the manual content forms do not participate."""

from copy import deepcopy

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.views.decorators.http import require_POST, require_safe

from .ai_draft_bundle import MAP_TYPE, SIDES, VERSION, format_issues, validate_payload
from .ai_drafts import (
    approve_draft,
    can_review,
    can_view_evidence,
    discard_draft,
    inbox_for,
    missing_visuals,
    save_edits,
    setup_issues,
    variant_key_issue,
)
from .models import Category, Question, QuestionType


def difficulty(label="Difficulty"):
    return forms.IntegerField(
        label=label,
        min_value=1,
        max_value=5,
        widget=forms.Select(choices=[(n, n) for n in range(1, 6)]),
    )


class DraftRevisionForm(forms.Form):
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)


class ReviewForm(DraftRevisionForm):
    text = forms.CharField(
        label="Question", max_length=2000, widget=forms.Textarea(attrs={"rows": 3})
    )
    difficulty = difficulty("Question difficulty (1–5)")

    def __init__(self, draft, data=None):
        self.payload = draft.payload
        initial = {**self.payload, "revision": draft.revision}
        super().__init__(data, initial=initial)
        self.items = []
        for i, item in enumerate(self.payload["answers"]):
            row = {"citation": item["citation"]}
            for field in ("text", "answer_text", "difficulty"):
                if field not in item:
                    continue
                name = f"item_{i}_{field}"
                self.initial[name] = item[field]
                if field == "difficulty":
                    self.fields[name] = difficulty("Item difficulty (1–5)")
                elif field == "text":
                    label = (
                        "Clue"
                        if self.payload["type"] in ("Matching", MAP_TYPE)
                        else "Answer note (not shown on Player)"
                    )
                    self.fields[name] = forms.CharField(
                        label=label,
                        max_length=1000,
                        widget=forms.Textarea(attrs={"rows": 2}),
                    )
                else:
                    linked = bool(draft.variant_origin)
                    self.fields[name] = forms.CharField(
                        label="Key (locked to origin)" if linked else "Key",
                        max_length=255,
                        disabled=linked,
                    )
                row[field] = self[name]
            self.items.append(row)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        payload = deepcopy(self.payload)
        for field in ("text", "difficulty"):
            payload[field] = data[field]
        changes = {}
        for i, item in enumerate(payload["answers"]):
            original = item["answer_text"]
            for field in ("text", "answer_text", "difficulty"):
                if field in item:
                    item[field] = data[f"item_{i}_{field}"]
            changes[original] = item["answer_text"]
        # Keep the existing shuffled order while reflecting any changed keys.
        payload["answer_bank"] = [changes[key] for key in payload["answer_bank"]]
        data["payload"] = validate_payload(payload)
        return data


def _summaries(user):
    return (
        inbox_for(user)
        .defer("player_image", "reveal_image")
        .annotate(
            has_player=Q(player_image__isnull=False),
            has_reveal=Q(reveal_image__isnull=False),
        )
    )


def _available(draft):
    return {side: getattr(draft, f"has_{side}") for side in SIDES}


def _setup_for(drafts):
    pending = [draft for draft in drafts if not draft.approved_at]
    if not pending:
        return {}

    def counts(model, field):
        names = {draft.payload[field] for draft in pending}
        return dict(
            model.objects.filter(name__in=names)
            .order_by()
            .values_list("name")
            .annotate(Count("pk"))
        )

    types = counts(QuestionType, "type")
    categories = counts(Category, "category")
    return {
        draft.pk: setup_issues(
            draft.payload,
            types.get(draft.payload["type"], 0),
            categories.get(draft.payload["category"], 0),
        )
        for draft in pending
    }


def _format_for(draft):
    if draft.approved_at:
        return []
    issues = format_issues(draft.payload)
    if issue := variant_key_issue(draft.payload, draft.variant_origin):
        issues.append(issue)
    return issues


def _status(draft, setup=(), format_errors=()):
    if draft.approved_at:
        return "Approved"
    if format_errors:
        return "Needs format"
    if setup:
        return "Needs setup"
    if missing_visuals(draft.payload, _available(draft)):
        return "Needs visual"
    return "Ready for review"


def _available_origins(user, drafts):
    ids = {draft.variant_origin["draft_id"] for draft in drafts if draft.variant_origin}
    return set(inbox_for(user).filter(pk__in=ids).values_list("pk", flat=True))


def _context(request, **kwargs):
    return {**admin.site.each_context(request), **kwargs}


@require_safe
def inbox(request):
    drafts = _summaries(request.user).order_by("-created_at", "-pk")
    page = Paginator(drafts, 20).get_page(request.GET.get("page"))
    setup = _setup_for(page)
    origins = _available_origins(request.user, page)
    return render(
        request,
        "admin/quiz/ai_drafts/inbox.html",
        _context(
            request,
            title="AI Drafts",
            page=page,
            rows=[
                (
                    draft,
                    _status(
                        draft,
                        setup.get(draft.pk),
                        _format_for(draft),
                    ),
                    bool(
                        draft.variant_origin
                        and draft.variant_origin["draft_id"] in origins
                    ),
                )
                for draft in page
            ],
            can_view_evidence=can_view_evidence(request.user),
        ),
    )


def _credits(visuals):
    return [
        (side, visual)
        for side, visual in visuals.items()
        if "credit" in visual or "source_url" in visual
    ]


def _render_review(request, draft, *, reveal=False, form=None, status=200):
    issues = _setup_for([draft]).get(draft.pk, [])
    format_errors = _format_for(draft)
    context = dict(
        title="Review AI draft",
        draft=draft,
        status_label=_status(draft, issues, format_errors),
        format_issues=format_errors,
        origin_available=bool(_available_origins(request.user, [draft])),
        reveal=reveal,
    )
    if draft.approved_at:
        evidence = draft.payload.get("evidence")
        context.update(
            evidence=evidence,
            photo_credits=_credits(evidence["visuals"]) if evidence else [],
            can_open_question=can_view_evidence(request.user),
        )
    else:
        available = _available(draft)
        payload = draft.payload
        missing = missing_visuals(payload, available)
        side = "reveal" if reveal and "reveal" in payload["visuals"] else "player"
        context.update(
            payload=payload,
            missing=missing,
            setup_issues=issues,
            image_missing=side in missing,
            image_side=side if available[side] else None,
            photo_credits=_credits(payload["visuals"]),
        )
        if reveal:
            context["form"] = form if form is not None else ReviewForm(draft)
    return render(
        request,
        "admin/quiz/ai_drafts/review.html",
        _context(request, **context),
        status=status,
    )


def _edit(request, draft_id, *, approve):
    draft = get_object_or_404(_summaries(request.user), pk=draft_id)
    if draft.approved_at:
        return redirect("admin:quiz_aidraft_review", draft_id)
    form = ReviewForm(draft, request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            if approve:
                _, created = approve_draft(
                    request.user, draft_id, data["revision"], data["payload"]
                )
                if created:
                    messages.success(
                        request, "Approved and added to the question bank."
                    )
                return redirect("admin:quiz_aidraft_review", draft_id)
            saved = save_edits(
                request.user, draft_id, data["revision"], data["payload"]
            )
            if not saved.approved_at:
                messages.success(request, "Draft edits saved.")
            return redirect(
                reverse("admin:quiz_aidraft_review", args=[draft_id]) + "?view=reveal"
            )
        except ValidationError as error:
            form.add_error(None, error)
    return _render_review(request, draft, reveal=True, form=form, status=400)


@require_safe
def review(request, draft_id):
    draft = get_object_or_404(_summaries(request.user), pk=draft_id)
    return _render_review(request, draft, reveal=request.GET.get("view") == "reveal")


@require_POST
def edit(request, draft_id):
    return _edit(request, draft_id, approve=False)


@require_POST
def approve(request, draft_id):
    return _edit(request, draft_id, approve=True)


@require_POST
def discard(request, draft_id):
    form = DraftRevisionForm(request.POST)
    revision = form.cleaned_data["revision"] if form.is_valid() else None
    try:
        discard_draft(request.user, draft_id, revision)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
        return redirect("admin:quiz_aidraft_review", draft_id)
    messages.success(request, "Pending draft discarded.")
    return redirect("admin:quiz_aidraft_inbox")


def _evidence_questions(user):
    if not can_view_evidence(user):
        raise PermissionDenied
    return Question.objects.filter(editorial_metadata__version=VERSION).only(
        "text", "editorial_metadata"
    )


@require_safe
def evidence_index(request):
    questions = _evidence_questions(request.user).order_by("-pk")
    page = Paginator(questions, 20).get_page(request.GET.get("page"))
    return render(
        request,
        "admin/quiz/ai_drafts/evidence_index.html",
        _context(
            request,
            title="Saved evidence",
            page=page,
            can_review=can_review(request.user),
        ),
    )


@require_safe
def evidence_detail(request, question_id):
    question = get_object_or_404(_evidence_questions(request.user), pk=question_id)
    metadata = question.editorial_metadata
    items = [
        {
            "answer_text": answer.answer_text,
            "difficulty": answer.editorial_metadata.get("difficulty"),
            "citation": answer.editorial_metadata.get("citation"),
        }
        for answer in question.answers.only("answer_text", "editorial_metadata")
    ]
    return render(
        request,
        "admin/quiz/ai_drafts/evidence_detail.html",
        _context(
            request,
            title="Saved evidence",
            question=question,
            evidence={"difficulty": metadata.get("difficulty"), "items": items},
            photo_credits=_credits(metadata.get("visuals", {})),
        ),
    )


@require_safe
def image(request, draft_id, side):
    drafts = inbox_for(request.user)
    if side not in SIDES:
        raise Http404
    field = f"{side}_image"
    body = (
        drafts.filter(pk=draft_id, approved_at__isnull=True)
        .values_list(field, flat=True)
        .first()
    )
    if not body:
        raise Http404
    response = HttpResponse(bytes(body), content_type="image/webp")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def admin_urls():
    views = [
        ("", inbox, "inbox"),
        ("evidence/", evidence_index, "evidence_index"),
        ("evidence/<int:question_id>/", evidence_detail, "evidence_detail"),
        ("<int:draft_id>/", review, "review"),
        ("<int:draft_id>/discard/", discard, "discard"),
        ("<int:draft_id>/edit/", edit, "edit"),
        ("<int:draft_id>/approve/", approve, "approve"),
        ("<int:draft_id>/image/<str:side>/", image, "image"),
    ]
    urls, app_name, namespace = admin.site.urls
    return (
        [
            path(
                f"quiz/ai-drafts/{route}",
                admin.site.admin_view(view),
                name=f"quiz_aidraft_{name}",
            )
            for route, view, name in views
        ]
        + urls,
        app_name,
        namespace,
    )
