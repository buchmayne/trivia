"""Private staging and one-time promotion into the ordinary question bank."""

import json
import logging
from hashlib import sha256
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import (
    PermissionDenied,
    SuspiciousFileOperation,
    ValidationError,
)
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from .ai_draft_bundle import SIDES, format_issues
from .models import AIDraft, Answer, Category, Question, QuestionType
from .question_bank import save_question

logger = logging.getLogger(__name__)
MAX_PENDING = 20
IMAGE_FIELDS = {"player": "question_image", "reveal": "answer_image"}
REVIEW_PERMS = ("quiz.add_question", "quiz.add_answer")


def can_review(user):
    return user.is_active and user.is_staff and user.has_perms(REVIEW_PERMS)


def can_view_evidence(user):
    return (
        user.is_active
        and user.is_staff
        and all(
            user.has_perm(f"quiz.view_{model}") or user.has_perm(f"quiz.change_{model}")
            for model in ("question", "answer")
        )
    )


def inbox_for(user):
    if not can_review(user):
        raise PermissionDenied
    # No implicit cross-reviewer access for superusers.
    return AIDraft.objects.filter(owner=user)


def missing_visuals(payload, available):
    return [
        side for side in SIDES if side in payload["visuals"] and not available.get(side)
    ]


def _structure(payload):
    return {
        "type": payload["type"],
        "category": payload["category"],
        "total_points": payload["total_points"],
        "items": [[item["points"], "text" in item] for item in payload["answers"]],
        "visuals": {
            side: visual["kind"] for side, visual in payload["visuals"].items()
        },
    }


def _ordered_keys(payload):
    return [item["answer_text"] for item in payload["answers"]]


def _variant_snapshot(drafts, source_id):
    source = (
        drafts.select_for_update()
        .only("approved_at", "payload")
        .filter(pk=source_id)
        .first()
    )
    if source is None:
        raise ValidationError(
            "Variant origin not found in this reviewer's AI Drafts inbox."
        )
    if source.approved_at:
        raise ValidationError(
            "New variants need a pending origin; approved receipts do not retain the full format."
        )
    if issues := format_issues(source.payload):
        raise ValidationError(
            ["Stage a correctly formatted origin before creating a variant.", *issues]
        )
    return {
        "draft_id": source.pk,
        "difficulty": source.payload["difficulty"],
        "structure": _structure(source.payload),
        "bank": sorted(source.payload["answer_bank"]),
        "ordered_keys": _ordered_keys(source.payload),
    }


def variant_key_issue(payload, origin):
    if not origin:
        return None
    if "ordered_keys" not in origin:
        return "This variant has no ordered key snapshot. Discard it and restage against the pending origin."
    if _ordered_keys(payload) != origin["ordered_keys"]:
        return "Keep the origin's exact answer key in each item slot; do not reorder items."
    return None


def _validate_variant(payload, origin):
    if not origin:
        return
    if payload["difficulty"] == origin["difficulty"]:
        raise ValidationError(
            "A variant must change the origin's question difficulty (1–5)."
        )
    if _structure(payload) != origin["structure"]:
        raise ValidationError(
            "Keep the origin's type, category, scoring, answer/clue structure and visual declarations."
        )
    # A valid Matching payload uses every bank choice once as a key.
    if sorted(payload["answer_bank"]) != origin["bank"]:
        raise ValidationError(
            "Keep the origin's Matching bank choices; only the bank order may change."
        )
    if issue := variant_key_issue(payload, origin):
        raise ValidationError(issue)


def _validate_format(payload):
    if issues := format_issues(payload):
        raise ValidationError(issues)


@transaction.atomic
def stage_draft(reviewer, payload, images, *, variant_of=None):
    # Serialize the deduplication and quota check per reviewer, not globally.
    user = get_user_model().objects.select_for_update().get(pk=reviewer.pk)
    drafts = inbox_for(user)
    digest = sha256(json.dumps(payload, sort_keys=True).encode("ascii"))
    for side in SIDES:
        digest.update(sha256(images.get(side, b"")).digest())
    if variant_of is not None:
        # Preserve existing ordinary bundle digests. A linked copy is scoped
        # to its origin and cannot deduplicate into that origin or an unlinked copy.
        digest.update(f"\0variant-of:{variant_of}".encode("ascii"))
    bundle_digest = digest.hexdigest()
    existing = (
        drafts.filter(bundle_digest=bundle_digest)
        .defer("player_image", "reveal_image")
        .first()
    )
    if existing:
        if not existing.approved_at and (
            issue := variant_key_issue(payload, existing.variant_origin)
        ):
            raise ValidationError(issue)
        return existing, False
    _validate_format(payload)
    origin = _variant_snapshot(drafts, variant_of) if variant_of is not None else None
    _validate_variant(payload, origin)
    if drafts.filter(approved_at__isnull=True).count() >= MAX_PENDING:
        raise ValidationError(
            f"This reviewer already has {MAX_PENDING} pending drafts."
        )
    return (
        AIDraft.objects.create(
            owner=user,
            bundle_digest=bundle_digest,
            payload=payload,
            variant_origin=origin,
            **{f"{side}_image": images.get(side) for side in SIDES},
        ),
        True,
    )


def _remaining_draft(user, draft_id, revision):
    try:
        draft = inbox_for(user).select_for_update().get(pk=draft_id)
    except AIDraft.DoesNotExist as error:
        raise Http404 from error
    if draft.approved_at:
        return draft
    _check_revision(draft, revision)
    return draft


def _check_revision(draft, revision):
    if revision is None:
        raise ValidationError(
            "No valid draft revision was submitted. Reload it before trying again."
        )
    if draft.revision != revision:
        raise ValidationError("This draft changed. Reload it before trying again.")


def setup_issues(payload, type_count, category_count):
    issues = []
    if type_count != 1:
        issues.append(
            f"Configure exactly one {payload['type']} question type before approving."
        )
    if category_count > 1:
        issues.append(
            "More than one category has this name. Resolve it before approving."
        )
    return issues


def _bank_setup(payload):
    # Serialize category lookup/creation across pilot approvals. Manual
    # category management is unchanged; ambiguous names are rejected here.
    QuestionType.objects.select_for_update().order_by("pk").values_list(
        "pk", flat=True
    ).first()
    types = list(QuestionType.objects.filter(name=payload["type"]).order_by("pk")[:2])
    categories = list(
        Category.objects.filter(name=payload["category"]).order_by("pk")[:2]
    )
    issues = setup_issues(payload, len(types), len(categories))
    if issues:
        raise ValidationError(issues)
    category = (
        categories[0]
        if categories
        else Category.objects.create(name=payload["category"])
    )
    return types[0], category


@transaction.atomic
def discard_draft(user, draft_id, revision):
    # Use the same row lock as approval. Re-check status after taking it.
    draft = (
        inbox_for(user)
        .select_for_update()
        .only("approved_at", "revision")
        .filter(pk=draft_id)
        .first()
    )
    if draft is None or draft.approved_at:
        raise Http404
    _check_revision(draft, revision)
    draft.delete()


@transaction.atomic
def save_edits(user, draft_id, revision, payload):
    draft = _remaining_draft(user, draft_id, revision)
    if not draft.approved_at:
        _validate_format(payload)
        _validate_variant(payload, draft.variant_origin)
        draft.payload = payload
        draft.revision += 1
        draft.save(update_fields=["payload", "revision"])
    return draft


def approve_draft(user, draft_id, revision, payload):
    question = None
    try:
        with transaction.atomic(durable=True):
            draft = _remaining_draft(user, draft_id, revision)
            if draft.approved_at:
                return draft, False
            _validate_format(payload)
            _validate_variant(payload, draft.variant_origin)
            images = {side: getattr(draft, f"{side}_image") for side in SIDES}
            missing = missing_visuals(payload, images)
            if missing:
                raise ValidationError(
                    f"Needs visual: missing {', '.join(missing)} image(s). Stage a complete bundle before approving."
                )
            kind, category = _bank_setup(payload)
            question = Question(
                category=category,
                question_type=kind,
                text=payload["text"],
                total_points=payload["total_points"],
                answer_bank=", ".join(payload["answer_bank"]),
                editorial_metadata={
                    key: payload[key] for key in ("version", "difficulty", "visuals")
                },
            )
            for side, field in IMAGE_FIELDS.items():
                if images[side]:
                    setattr(
                        question,
                        field,
                        ContentFile(
                            bytes(images[side]), name=f"ai-{uuid4().hex[:16]}.webp"
                        ),
                    )
            question._ai_draft_image_upload = True
            try:
                save_question(question)
            finally:
                del question._ai_draft_image_upload
            for i, item in enumerate(payload["answers"], 1):
                Answer.objects.create(
                    question=question,
                    display_order=i,
                    text=item.get("text"),
                    answer_text=item["answer_text"],
                    points=item["points"],
                    editorial_metadata={
                        key: item[key] for key in ("difficulty", "citation")
                    },
                )
            draft.approved_question = question
            draft.approved_at = timezone.now()
            # Keep approval-time evidence for the original owner. This is not
            # a grant to read the bank question or any later edits to it.
            draft.payload = {
                "text": payload["text"],
                "evidence": {
                    "difficulty": payload["difficulty"],
                    "visuals": payload["visuals"],
                    "items": [
                        {
                            key: answer[key]
                            for key in ("answer_text", "difficulty", "citation")
                        }
                        for answer in payload["answers"]
                    ],
                },
            }
            draft.player_image = draft.reveal_image = None
            draft.save(
                update_fields=(
                    "approved_question",
                    "approved_at",
                    "payload",
                    "player_image",
                    "reveal_image",
                )
            )
            return draft, True
    except Exception as error:
        # File storage is not transactional. Clean up only newly committed
        # uploads from this attempt; never touch existing bank objects.
        if question is not None:
            for field in IMAGE_FIELDS.values():
                file = getattr(question, field)
                if file and file._committed:
                    try:
                        file.storage.delete(file.name)
                    except Exception:
                        logger.exception(
                            "Could not clean up failed AI draft upload: %s", file.name
                        )
        if isinstance(error, (OSError, SuspiciousFileOperation)):
            raise ValidationError(
                "Could not save the draft images to question bank storage."
            ) from error
        raise
