import os

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse

from quiz.ai_draft_bundle import read_bundle
from quiz.ai_drafts import can_review, missing_visuals, stage_draft


class Command(BaseCommand):
    help = "Stage one local v2 ZIP bundle for a named AI Drafts reviewer."

    def add_arguments(self, parser):
        parser.add_argument("bundle")
        parser.add_argument("--reviewer", required=True, help="Exact Django username")
        parser.add_argument(
            "--variant-of",
            type=int,
            metavar="DRAFT_ID",
            help="Pending origin in the reviewer's inbox",
        )

    def handle(self, *args, bundle, reviewer, variant_of=None, **options):
        if (
            os.environ.get("DJANGO_SETTINGS_MODULE") != "pub_trivia.local_settings"
            or os.environ.get("TRIVIA_WORKER") != "1"
        ):
            raise CommandError(
                "Use the isolated local worker launcher to stage drafts."
            )
        user_model = get_user_model()
        user = user_model.objects.filter(username=reviewer).first()
        if user is None or not can_review(user):
            raise CommandError(
                "Reviewer must be active staff with Add Question and Add Answer permissions."
            )
        try:
            if variant_of is not None and variant_of < 1:
                raise ValidationError("--variant-of requires a positive draft ID.")
            payload, images = read_bundle(bundle)
            draft, created = stage_draft(user, payload, images, variant_of=variant_of)
        except (ValidationError, PermissionDenied, user_model.DoesNotExist) as error:
            raise CommandError(
                " ".join(error.messages)
                if isinstance(error, ValidationError)
                else "Reviewer is no longer eligible."
            ) from error
        status = "Draft staged" if created else "Bundle already staged"
        if draft.approved_at:
            status = "Bundle already approved"
        elif missing_visuals(payload, images):
            status += " · Needs visual"
        self.stdout.write(
            f"{status}: {reverse('admin:quiz_aidraft_review', args=[draft.pk])}"
        )
