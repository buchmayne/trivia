import json
import stat
import warnings
from copy import deepcopy
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile, ZipInfo

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from quiz.ai_drafts import MAX_PENDING
from quiz.models import (
    AIDraft,
    Answer,
    Category,
    Game,
    Question,
    QuestionRound,
    QuestionType,
)
from quiz.question_bank import add_from_bank
from quiz.scoring import MultipleOpenEndedScorer
from quiz.serializers import QuestionSerializer, QuestionWithAnswersSerializer
from quiz.session_api import serialize_question_for_play


def raster(color, format="PNG", size=(32, 24)):
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format)
    return buf.getvalue()


@override_settings(AWS_CLOUDFRONT_DOMAIN="/media")
class AIDraftTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.standard = QuestionType.objects.create(name="Standard")
        cls.matching = QuestionType.objects.create(name="Matching")
        perms = Permission.objects.filter(codename__in=["add_question", "add_answer"])
        cls.reviewer = User.objects.create_user("reviewer", is_staff=True)
        cls.reviewer.user_permissions.set(perms)
        cls.other = User.objects.create_user("other", is_staff=True)
        cls.other.user_permissions.set(perms)
        cls.viewer = User.objects.create_user("viewer", is_staff=True)
        cls.viewer.user_permissions.add(Permission.objects.get(codename="add_question"))
        cls.root = User.objects.create_superuser("root")

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.reviewer)
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.media = self.workspace / "media"
        self.enterContext(override_settings(MEDIA_ROOT=self.media))
        self.enterContext(
            patch.dict(
                "os.environ",
                DJANGO_SETTINGS_MODULE="pub_trivia.local_settings",
                TRIVIA_WORKER="1",
            )
        )
        storage = FileSystemStorage(location=self.media)
        for field in ("question_image", "answer_image"):
            self.enterContext(
                patch.object(Question._meta.get_field(field), "storage", storage)
            )
        self.bundle = self.workspace / "bundle.zip"
        self.payload = {
            "version": 2,
            "type": "Standard",
            "category": "Example category",
            "text": "What does this diagram illustrate?",
            "total_points": 2,
            "difficulty": 3,
            "answers": [
                {
                    "answer_text": "Synthetic solution",
                    "points": 2,
                    "difficulty": 2,
                    "citation": {
                        "publisher": "Test archive",
                        "url": "https://example.invalid/reference",
                        "locator": "Section A, row 3",
                    },
                }
            ],
            "visuals": {
                "player": {"kind": "chart"},
                "reveal": {
                    "kind": "existing_photo",
                    "credit": "Test photographer; CC0",
                },
            },
        }
        self.assets = {
            "player.png": raster("red"),
            "reveal.jpeg": raster("blue", "JPEG"),
        }

    def package(self, payload=None, entries=None, *, raw=None):
        with ZipFile(self.bundle, "w") as archive:
            archive.writestr(
                "draft.json",
                (
                    raw
                    if raw is not None
                    else json.dumps(self.payload if payload is None else payload)
                ),
            )
            for name, data in (self.assets.items() if entries is None else entries):
                archive.writestr(name, data)

    def stage(self, reviewer=None, **options):
        out = StringIO()
        call_command(
            "stage_ai_draft",
            str(self.bundle),
            reviewer=reviewer or self.reviewer.username,
            stdout=out,
            **options,
        )
        return out.getvalue()

    def route(self, name, draft=None, *args):
        return reverse(
            f"admin:quiz_aidraft_{name}",
            args=() if draft is None else (draft.pk, *args),
        )

    def edit_data(self, draft, **overrides):
        data = {
            "text": draft.payload["text"],
            "difficulty": draft.payload["difficulty"],
            "revision": draft.revision,
        }
        for i, item in enumerate(draft.payload["answers"]):
            for key in ("text", "answer_text", "difficulty"):
                if key in item:
                    data[f"item_{i}_{key}"] = item[key]
        return {**data, **overrides}

    def post(self, name, draft, data):
        self.client.get(self.route("review", draft) + "?view=reveal")
        return self.client.post(
            self.route(name, draft),
            {"csrfmiddlewaretoken": self.client.cookies["csrftoken"].value, **data},
        )

    def assert_raster(self, raw, expected_color):
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual(image.format, "WEBP")
            self.assertEqual(image.size, (32, 24))
            pixel = image.convert("RGB").getpixel((10, 10))
            expected = {"red": (255, 0, 0), "blue": (0, 0, 255)}[expected_color]
            self.assertTrue(
                all(abs(a - b) <= 8 for a, b in zip(pixel, expected)), pixel
            )

    def test_packaged_visuals_approval_and_fixture_round_trip(self):
        self.package()
        self.assertIn("Draft staged", self.stage())
        self.assertIn("Bundle already staged", self.stage())
        draft = AIDraft.objects.get()
        self.assertFalse(Question.objects.exists())
        self.assertFalse(Answer.objects.exists())
        self.assertFalse(Category.objects.exists())
        self.assertContains(self.client.get(self.route("inbox")), "Ready for review")
        for side, color, view in [
            ("player", "red", ""),
            ("reveal", "blue", "?view=reveal"),
        ]:
            url = self.route("image", draft, side)
            page = self.client.get(self.route("review", draft) + view)
            self.assertContains(page, f'src="{url}"')
            self.assertContains(
                page, f'href="{url}" target="_blank" rel="noopener noreferrer"'
            )
            self.assertContains(page, self.payload["text"])
            visual = self.client.get(url)
            self.assertEqual(visual.status_code, 200)
            self.assertEqual(visual["Content-Type"], "image/webp")
            self.assertIn("no-store", visual["Cache-Control"])
            self.assert_raster(visual.content, color)
            if side == "player":
                self.assertNotContains(page, "Synthetic solution")
                self.assertNotContains(page, "Test archive")
            else:
                self.assertContains(page, "Synthetic solution")
                self.assertContains(
                    page, 'href="https://example.invalid/reference"', count=1
                )
                self.assertContains(page, "Section A, row 3")
                self.assertContains(page, "Test photographer; CC0")

        data = self.edit_data(
            draft, text="Revised diagram prompt?", difficulty=4, item_0_difficulty=5
        )
        self.assertRedirects(
            self.post("approve", draft, data), self.route("review", draft)
        )
        self.assertRedirects(
            self.post("approve", draft, data), self.route("review", draft)
        )
        self.assertIn("Bundle already approved", self.stage())
        self.assertEqual(AIDraft.objects.count(), 1)
        question = Question.objects.get()
        answer = question.answers.get()
        self.assertEqual(
            (question.game_id, question.question_number, question.game_round_id),
            (None, None, None),
        )
        self.assertEqual(question.text, "Revised diagram prompt?")
        self.assertEqual(
            question.editorial_metadata,
            {"version": 2, "difficulty": 4, "visuals": self.payload["visuals"]},
        )
        self.assertEqual(
            answer.editorial_metadata,
            {"difficulty": 5, "citation": self.payload["answers"][0]["citation"]},
        )
        for field, color in [("question_image", "red"), ("answer_image", "blue")]:
            asset = getattr(question, field)
            self.assertTrue(asset.name.startswith("question-bank/ai-drafts/"))
            with asset.open("rb") as saved:
                self.assert_raster(saved.read(), color)
            self.assertTrue(getattr(question, f"{field}_url").endswith(asset.name))
        draft.refresh_from_db()
        self.assertIsNone(draft.player_image)
        self.assertEqual(
            self.client.get(self.route("image", draft, "player")).status_code, 404
        )
        receipt = self.client.get(self.route("review", draft))
        self.assertContains(receipt, 'data-testid="draft-receipt"')
        self.assertContains(receipt, "Question difficulty: 4")
        self.assertContains(receipt, "Item difficulty: 5")
        self.assertContains(receipt, "Section A, row 3")
        self.assertContains(receipt, "Test photographer; CC0")
        for wire in [
            QuestionSerializer(question).data,
            QuestionWithAnswersSerializer(question).data,
            serialize_question_for_play(question),
        ]:
            self.assertNotIn("editorial_metadata", json.dumps(wire))
            self.assertNotIn("example.invalid", json.dumps(wire))

        game = Game.objects.create(subtitle="Visual demo")
        round_ = QuestionRound.objects.create(name="Round one", round_number=1)
        question = add_from_bank(question.pk, game, 1)
        question.refresh_from_db()
        for route, image, key_visible in [
            ("question_view", question.question_image_url, False),
            ("answer_view", question.answer_image_url, True),
        ]:
            page = self.client.get(
                reverse(
                    f"quiz:{route}",
                    args=(game.pk, round_.pk, question.category_id, question.pk),
                )
            )
            self.assertContains(page, f'src="{image}"')
            self.assertNotContains(page, "Question type not defined")
            self.assertNotContains(page, "Test archive")
            if key_visible:
                self.assertContains(page, "Synthetic solution")
            else:
                self.assertNotContains(page, "Synthetic solution")

        # Include a second pending draft: neither staged payload nor receipt exports.
        self.package({**self.payload, "text": "Private unpublished copy"})
        self.stage()
        fixture = self.workspace / "approved.json"
        call_command("export_content", output=str(fixture), stdout=StringIO())
        self.assertNotIn("quiz.aidraft", fixture.read_text())
        self.assertNotIn("Private unpublished copy", fixture.read_text())
        call_command("seed_db", fixture=str(fixture), force=True, stdout=StringIO())
        reloaded = Question.objects.get()
        self.assertEqual(reloaded.editorial_metadata, question.editorial_metadata)
        self.assertEqual(
            reloaded.answers.get().editorial_metadata, answer.editorial_metadata
        )
        self.assertEqual(reloaded.question_image_url, question.question_image_url)
        draft.refresh_from_db()
        self.assertIsNone(draft.approved_question_id)
        receipt = self.client.get(self.route("review", draft))
        self.assertContains(receipt, "Sources and ratings at approval")
        self.assertContains(receipt, "Section A, row 3")
        self.assertNotContains(receipt, "Open question")
        self.package()
        self.assertIn("Bundle already approved", self.stage())
        self.assertEqual(Question.objects.count(), 1)

        # Authorization and evidence survive both a force reload and the
        # absence of any private history (as in a fresh fixture import).
        AIDraft.objects.all().delete()
        manual = Question.objects.create(
            category=reloaded.category,
            question_type=reloaded.question_type,
            text="Manual question without evidence?",
        )
        index_url = self.route("evidence_index")
        detail_url = self.route("evidence_detail", reloaded)
        self.assertEqual(self.client.get(index_url).status_code, 403)
        self.assertEqual(self.client.get(detail_url).status_code, 403)
        auditor = User.objects.create_user("auditor", is_staff=True)
        auditor.user_permissions.add(Permission.objects.get(codename="view_question"))
        self.client.force_login(auditor)
        self.assertEqual(self.client.get(index_url).status_code, 403)
        self.assertEqual(self.client.get(detail_url).status_code, 403)
        auditor.user_permissions.add(Permission.objects.get(codename="change_answer"))
        index = self.client.get(index_url)
        self.assertContains(index, detail_url)
        self.assertContains(index, reloaded.text)
        self.assertNotContains(index, manual.text)
        self.assertEqual(
            self.client.get(self.route("evidence_detail", manual)).status_code, 404
        )
        detail = self.client.get(detail_url)
        self.assertContains(detail, 'data-testid="saved-evidence-detail"')
        self.assertContains(detail, 'href="https://example.invalid/reference"')
        self.assertContains(detail, "Section A, row 3")
        self.assertContains(detail, "Item difficulty: 5")
        self.assertContains(detail, "Test photographer; CC0")
        self.assertContains(
            self.client.get(reverse("admin:quiz_question_changelist")), index_url
        )

    def test_approved_media_urls_are_fetchable_for_long_and_hash_categories(self):
        game = Game.objects.create(subtitle="Approval image routes")
        round_ = QuestionRound.objects.create(name="Round one", round_number=1)
        for number, category in enumerate(("Science #2", "C" * 150), 1):
            with self.subTest(category=category):
                self.package({**self.payload, "category": category})
                self.stage()
                draft = AIDraft.objects.get(approved_at__isnull=True)
                self.assertEqual(
                    self.post("approve", draft, self.edit_data(draft)).status_code, 302
                )
                draft.refresh_from_db()
                add_from_bank(draft.approved_question_id, game, number)
                question = Question.objects.get(pk=draft.approved_question_id)
                self.assertEqual(question.category.name, category)
                for field, route, color in (
                    ("question_image", "question_view", "red"),
                    ("answer_image", "answer_view", "blue"),
                ):
                    url = getattr(question, f"{field}_url")
                    parsed = urlsplit(url)
                    self.assertEqual((parsed.query, parsed.fragment), ("", ""))
                    self.assertRegex(
                        parsed.path,
                        r"^/media/question-bank/ai-drafts/ai-[0-9a-f]{16}\.webp$",
                    )
                    asset = getattr(question, field)
                    key = parsed.path.removeprefix("/media/")
                    self.assertEqual(asset.name, key)
                    self.assertEqual(asset.storage.url(key), url)
                    self.assertLessEqual(len(key), asset.field.max_length)
                    with asset.storage.open(key, "rb") as image:
                        self.assert_raster(image.read(), color)
                    page = self.client.get(
                        reverse(
                            f"quiz:{route}",
                            args=(
                                game.pk,
                                round_.pk,
                                question.category_id,
                                question.pk,
                            ),
                        )
                    )
                    self.assertContains(page, f'src="{url}"')

    def matching_payload(self):
        payload = {
            **self.payload,
            "type": "Matching",
            "total_points": 4,
            "visuals": {"player": {"kind": "chart"}},
        }
        keys = ["Alpha", "Bravo", "Charlie", "Delta"]
        clues = ["First flag", "Second flag", "Third flag", "Fourth flag"]
        payload["answers"] = [
            {
                **self.payload["answers"][0],
                "answer_text": key,
                "text": clue,
                "points": 1,
            }
            for key, clue in zip(keys, clues)
        ]
        payload["answer_bank"] = ["Charlie", "Alpha", "Delta", "Bravo"]
        return payload

    def test_matching_preview_and_editor_preserve_shuffled_bank(self):
        payload = self.matching_payload()
        self.package(payload, [("player.webp", raster("red", "WEBP"))])
        self.stage()
        draft = AIDraft.objects.get()
        player = self.client.get(self.route("review", draft))
        self.assertContains(player, "Charlie, Alpha, Delta, Bravo")
        self.assertContains(player, "First flag")
        self.assertNotContains(player, "First flag —")
        self.assertNotContains(player, 'name="item_0_answer_text"')
        reveal = self.client.get(self.route("review", draft) + "?view=reveal")
        self.assertContains(reveal, "First flag — <strong>Alpha</strong>")
        self.assertContains(
            reveal, self.route("image", draft, "player")
        )  # same visual when no reveal was declared
        stale = self.edit_data(draft)
        self.assertEqual(
            self.post(
                "edit", draft, {**stale, "item_0_answer_text": "Echo"}
            ).status_code,
            302,
        )
        self.assertFalse(Question.objects.exists())
        denied = self.post("approve", draft, stale)
        self.assertContains(denied, "This draft changed", status_code=400)
        draft.refresh_from_db()
        self.assertEqual(
            draft.payload["answer_bank"], ["Charlie", "Echo", "Delta", "Bravo"]
        )
        denied = self.post(
            "approve", draft, self.edit_data(draft, item_0_text="Echo, the first flag")
        )
        self.assertContains(denied, "without their corresponding key", status_code=400)
        self.assertFalse(Question.objects.exists())
        self.assertEqual(
            self.post("approve", draft, self.edit_data(draft)).status_code, 302
        )
        self.assertEqual(
            Question.objects.get().answer_bank, "Charlie, Echo, Delta, Bravo"
        )
        self.assertEqual(Answer.objects.first().answer_text, "Echo")

    def map_payload(self):
        return {
            **self.payload,
            "type": "Multiple Open Ended",
            "category": "Guess the Data",
            "text": "Identify the data being shown on the map (5 Points).",
            "total_points": 5,
            "answers": [{**self.payload["answers"][0], "points": 5}],
            "visuals": {side: {"kind": "chart"} for side in ("player", "reveal")},
        }

    def test_map_house_format_save_approval_and_gallery(self):
        QuestionType.objects.create(name="Multiple Open Ended")
        payload = self.map_payload()
        self.package(payload, [("player.png", self.assets["player.png"])])
        self.assertIn("Needs visual", self.stage())
        incomplete = AIDraft.objects.get()
        self.assertContains(
            self.post("approve", incomplete, self.edit_data(incomplete)),
            "missing reveal image",
            status_code=400,
        )
        self.package(payload)
        self.stage()
        draft = AIDraft.objects.latest("pk")
        player = self.client.get(self.route("review", draft))
        self.assertContains(player, payload["text"])
        self.assertContains(player, self.route("image", draft, "player"))
        self.assertNotContains(player, "Synthetic solution")
        self.assertNotContains(player, "Answer bank")
        reveal = self.client.get(self.route("review", draft) + "?view=reveal")
        self.assertContains(reveal, "Synthetic solution")
        self.assertContains(reveal, self.route("image", draft, "reveal"))
        self.assertContains(
            self.post("approve", draft, self.edit_data(draft, text="Other map prompt")),
            "Use the exact Guess the Data question text",
            status_code=400,
        )
        self.assertEqual(
            self.post("edit", draft, self.edit_data(draft, difficulty=4)).status_code,
            302,
        )
        draft.refresh_from_db()
        self.assertEqual(draft.payload["difficulty"], 4)
        self.assertEqual(
            self.post("approve", draft, self.edit_data(draft)).status_code, 302
        )
        question = Question.objects.get()
        answer = question.answers.get()
        self.assertEqual(question.question_type.name, "Multiple Open Ended")
        self.assertEqual(question.category.name, "Guess the Data")
        self.assertEqual(question.text, payload["text"])
        self.assertEqual(
            (question.total_points, answer.points, question.answer_bank), (5, 5, "")
        )
        self.assertIsNone(answer.text)
        self.assertTrue(MultipleOpenEndedScorer().is_multi_part(question))
        wire = serialize_question_for_play(question)
        self.assertEqual(wire["question_type"], "Multiple Open Ended")
        game = Game.objects.create(subtitle="Map demo")
        round_ = QuestionRound.objects.create(name="Round one", round_number=1)
        question = add_from_bank(question.pk, game, 1)
        question.refresh_from_db()
        args = (game.pk, round_.pk, question.category_id, question.pk)
        player = self.client.get(reverse("quiz:question_view", args=args))
        self.assertContains(player, f'src="{question.question_image_url}"')
        self.assertNotContains(player, "Synthetic solution")
        reveal = self.client.get(reverse("quiz:answer_view", args=args))
        self.assertContains(reveal, f'src="{question.answer_image_url}"')
        self.assertContains(
            reveal,
            '<div class="answer-text"><strong>Synthetic solution</strong></div>',
            html=True,
        )

    def test_wrong_templates_rejected_and_legacy_staged_items_need_format(self):
        payload = self.map_payload()
        legacy = {**payload, "type": "Standard", "answer_bank": []}
        for candidate, error in [
            (legacy, 'with type "Multiple Open Ended"'),
            ({**payload, "category": "Bird's Eye View"}, 'only for "Guess the Data"'),
            ({**payload, "total_points": 4}, "one 5-point answer"),
            ({**payload, "answer_bank": ["Choice"]}, "no answer bank"),
            ({**payload, "visuals": {"player": {"kind": "chart"}}}, "Declare both"),
            ({**payload, "type": "Ranking"}, "Ranking is not supported"),
        ]:
            with self.subTest(candidate=candidate):
                self.package(candidate)
                with self.assertRaisesMessage(CommandError, error):
                    self.stage()
        self.assertFalse(AIDraft.objects.exists())
        legacy_draft = AIDraft.objects.create(
            owner=self.reviewer, bundle_digest="legacy", payload=legacy
        )
        self.assertContains(self.client.get(self.route("inbox")), "Needs format")
        self.assertContains(
            self.client.get(self.route("review", legacy_draft)),
            'data-testid="draft-needs-format"',
        )
        self.assertContains(
            self.post("approve", legacy_draft, self.edit_data(legacy_draft)),
            "Use the exact category",
            status_code=400,
        )
        self.assertFalse(Question.objects.exists())

    def test_matching_rejects_non_unit_points_even_when_total_adds_up(self):
        payload = self.matching_payload()
        payload["answers"][0]["points"] = 2
        payload["total_points"] = 5
        self.package(payload, [("player.png", self.assets["player.png"])])
        with self.assertRaisesMessage(CommandError, "exactly 1 point per item"):
            self.stage()
        self.assertFalse(AIDraft.objects.exists())

    def test_matching_variant_is_private_distinct_and_idempotent(self):
        payload = {**self.matching_payload(), "difficulty": 2}
        entries = [("player.png", self.assets["player.png"])]
        self.package(payload, entries)
        self.stage()
        origin = AIDraft.objects.get()
        with self.assertRaisesMessage(
            CommandError, "must change the origin's question difficulty"
        ):
            self.stage(variant_of=origin.pk)
        variant_payload = deepcopy(payload)
        variant_payload["difficulty"] = 3
        variant_payload["answers"][0]["text"] = "A revised clue"
        variant_payload["answer_bank"].reverse()
        self.package(variant_payload, entries)
        with self.assertRaisesMessage(CommandError, "not found in this reviewer's"):
            self.stage(self.other.username, variant_of=origin.pk)
        with self.assertRaisesMessage(CommandError, "Reviewer must be active staff"):
            self.stage(self.viewer.username, variant_of=origin.pk)
        self.stage()
        self.assertIn("Draft staged", self.stage(variant_of=origin.pk))
        self.assertIn("Bundle already staged", self.stage(variant_of=origin.pk))
        variant = AIDraft.objects.get(variant_origin__isnull=False)
        self.assertEqual(AIDraft.objects.count(), 3)
        self.assertContains(
            self.client.get(self.route("inbox")), 'data-testid="draft-difficulty">2/5'
        )
        self.assertContains(
            self.client.get(self.route("inbox")), 'data-testid="draft-difficulty">3/5'
        )
        review = self.client.get(self.route("review", variant))
        self.assertContains(
            review, f'href="{self.route("review", origin)}">Draft #{origin.pk}'
        )
        self.assertContains(review, "2/5 → 3/5")
        for user in (self.other, self.root):
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(self.route("review", variant)).status_code, 404
            )
            self.assertNotContains(self.client.get(self.route("inbox")), "2/5 → 3/5")
        self.client.force_login(self.reviewer)
        self.assertContains(
            self.post("edit", variant, self.edit_data(variant, difficulty=2)),
            "must change the origin",
            status_code=400,
        )
        swapped = deepcopy(variant_payload)
        swapped["answers"][0]["answer_text"] = "Bravo"
        swapped["answers"][1]["answer_text"] = "Alpha"
        reordered = {**variant_payload, "answers": variant_payload["answers"][::-1]}
        for candidate, error in [
            (swapped, "exact answer key in each item slot"),
            (reordered, "exact answer key in each item slot"),
            (
                {**variant_payload, "category": "Other category"},
                "Keep the origin's type, category",
            ),
            (
                {
                    **variant_payload,
                    "answer_bank": ["Foxtrot", *payload["answer_bank"][1:]],
                    "answers": [
                        (
                            {**item, "answer_text": "Foxtrot"}
                            if item["answer_text"] == "Charlie"
                            else item
                        )
                        for item in variant_payload["answers"]
                    ],
                },
                "Matching bank choices",
            ),
        ]:
            self.package(candidate, entries)
            with self.assertRaisesMessage(CommandError, error):
                self.stage(variant_of=origin.pk)
        self.assertFalse(Question.objects.exists())
        self.assertContains(
            self.client.get(self.route("review", variant) + "?view=reveal"),
            'value="Alpha" maxlength="255" required disabled',
        )
        forged_keys = {"item_0_answer_text": "Bravo", "item_1_answer_text": "Alpha"}
        self.assertEqual(
            self.post(
                "edit",
                variant,
                self.edit_data(
                    variant,
                    difficulty=4,
                    item_0_text="Another revised clue",
                    **forged_keys,
                ),
            ).status_code,
            302,
        )
        variant.refresh_from_db()
        self.assertEqual(variant.payload["answers"][0]["text"], "Another revised clue")
        self.assertEqual(variant.payload["difficulty"], 4)
        keys = ["Alpha", "Bravo", "Charlie", "Delta"]
        self.assertEqual(
            [item["answer_text"] for item in variant.payload["answers"]], keys
        )
        for _ in range(2):
            self.assertEqual(
                self.post(
                    "approve", variant, self.edit_data(variant, **forged_keys)
                ).status_code,
                302,
            )
        self.assertEqual(
            list(
                Answer.objects.order_by("display_order").values_list(
                    "answer_text", flat=True
                )
            ),
            keys,
        )
        self.package(variant_payload, entries)
        self.assertIn("Bundle already approved", self.stage(variant_of=origin.pk))
        self.assertContains(self.client.get(self.route("review", variant)), "2/5 → 4/5")
        self.assertEqual(Question.objects.count(), 1)
        origin.refresh_from_db()
        self.assertIsNone(origin.approved_at)
        self.assertEqual(origin.revision, 0)
        self.assertEqual(origin.payload, payload)
        self.assertEqual(
            self.post("discard", origin, {"revision": origin.revision}).status_code, 302
        )
        self.assertContains(
            self.client.get(self.route("review", variant)), "no longer available"
        )
        self.assertIn("Bundle already approved", self.stage(variant_of=origin.pk))

    def test_single_answer_variant_cannot_change_its_key(self):
        self.package()
        self.stage()
        origin = AIDraft.objects.get()
        payload = {**self.payload, "difficulty": 4}
        replacement = {**self.payload["answers"][0], "answer_text": "Different key"}
        self.package({**payload, "answers": [replacement]})
        with self.assertRaisesMessage(
            CommandError, "exact answer key in each item slot"
        ):
            self.stage(variant_of=origin.pk)
        self.package(payload)
        self.stage(variant_of=origin.pk)
        variant = AIDraft.objects.exclude(pk=origin.pk).get()
        self.assertEqual(
            self.post(
                "edit",
                variant,
                self.edit_data(variant, item_0_answer_text="Different key"),
            ).status_code,
            302,
        )
        variant.refresh_from_db()
        self.assertEqual(
            variant.payload["answers"][0]["answer_text"], "Synthetic solution"
        )
        # Server validation also detects a persisted mismatch independent of the form.
        AIDraft.objects.filter(pk=variant.pk).update(
            payload={**variant.payload, "answers": [replacement]}
        )
        for action in ("edit", "approve"):
            self.assertContains(
                self.post(action, variant, self.edit_data(variant)),
                "exact answer key in each item slot",
                status_code=400,
            )
        self.assertFalse(Question.objects.exists())
        AIDraft.objects.filter(pk=variant.pk).update(payload=variant.payload)
        self.assertEqual(
            self.post(
                "approve",
                variant,
                self.edit_data(variant, item_0_answer_text="Different key"),
            ).status_code,
            302,
        )
        self.assertEqual(Answer.objects.get().answer_text, "Synthetic solution")

    def test_older_pending_variant_without_key_snapshot_must_be_restaged(self):
        self.package()
        self.stage()
        origin = AIDraft.objects.get()
        self.package({**self.payload, "difficulty": 4})
        self.stage(variant_of=origin.pk)
        variant = AIDraft.objects.exclude(pk=origin.pk).get()
        variant.variant_origin.pop("ordered_keys")
        variant.save(update_fields=["variant_origin"])
        self.assertContains(
            self.client.get(self.route("review", variant)), "Needs format"
        )
        with self.assertRaisesMessage(CommandError, "no ordered key snapshot"):
            self.stage(variant_of=origin.pk)
        self.assertContains(
            self.post("approve", variant, self.edit_data(variant)),
            "no ordered key snapshot",
            status_code=400,
        )
        self.assertFalse(Question.objects.exists())

    def test_missing_declared_image_is_visible_and_blocks_approval(self):
        self.package(entries=[("player.png", self.assets["player.png"])])
        self.assertIn("Needs visual", self.stage())
        draft = AIDraft.objects.get()
        self.assertContains(self.client.get(self.route("inbox")), "Needs visual")
        self.assertContains(
            self.client.get(self.route("review", draft)), "Missing reveal image"
        )
        review = self.client.get(self.route("review", draft) + "?view=reveal")
        self.assertContains(review, 'data-testid="draft-missing-visual"')
        self.assertContains(review, " disabled")
        self.assertNotContains(review, 'data-testid="draft-image"')
        self.assertContains(
            self.post("approve", draft, self.edit_data(draft)),
            "Needs visual",
            status_code=400,
        )
        self.assertFalse(Question.objects.exists())
        self.assertFalse(Answer.objects.exists())

    def test_reviewer_permissions_csrf_and_owner_scope(self):
        self.package()
        for name in ["viewer", "missing"]:
            with self.assertRaisesMessage(
                CommandError, "Reviewer must be active staff"
            ):
                self.stage(name)
        self.assertFalse(AIDraft.objects.exists())
        self.stage()
        draft = AIDraft.objects.get()
        self.assertEqual(self.client.get(self.route("approve", draft)).status_code, 405)
        self.assertEqual(
            self.client.post(
                self.route("approve", draft), self.edit_data(draft)
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                self.route("edit", draft), self.edit_data(draft)
            ).status_code,
            403,
        )
        for user in [self.other, self.root, self.viewer]:
            self.client.force_login(user)
            status = 403 if user == self.viewer else 404
            self.assertEqual(
                self.client.get(self.route("review", draft)).status_code, status
            )
            self.assertEqual(
                self.client.get(self.route("image", draft, "player")).status_code,
                status,
            )
            inbox = self.client.get(self.route("inbox"))
            if user == self.viewer:
                self.assertEqual(inbox.status_code, 403)
            else:
                self.assertNotContains(inbox, self.payload["text"])
                client = Client()
                client.force_login(user)
                self.assertEqual(
                    client.post(
                        self.route("approve", draft), self.edit_data(draft)
                    ).status_code,
                    404,
                )
        self.client.logout()
        self.assertEqual(
            self.client.get(self.route("image", draft, "player")).status_code, 302
        )
        self.assertFalse(Question.objects.exists())

    def test_invalid_bundles_never_reach_inbox(self):
        symlink = ZipInfo("player.png")
        symlink.create_system = 3
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        cases = [
            ("path", {"entries": [("../player.png", b"x")]}),
            ("duplicate", {"entries": [("player.png", b"x"), ("player.png", b"y")]}),
            ("extra", {"entries": [*self.assets.items(), (".DS_Store", b"x")]}),
            ("symlink", {"entries": [(symlink, b"outside.png")]}),
            ("wrong format", {"entries": [("player.png", self.assets["reveal.jpeg"])]}),
            (
                "truncated",
                {"entries": [("player.png", self.assets["player.png"][:50])]},
            ),
            ("pixels", {"entries": [("player.png", raster("red", size=(4000, 3500)))]}),
            ("asset size", {"entries": [("player.png", b"x" * (4 * 1024 * 1024 + 1))]}),
            (
                "duplicate JSON key",
                {"raw": '{"version":2,' + json.dumps(self.payload)[1:]},
            ),
            ("unexpected field", {"payload": {**self.payload, "game_id": 1}}),
            ("version type", {"payload": {**self.payload, "version": True}}),
            ("missing declaration", {"payload": {**self.payload, "visuals": {}}}),
            (
                "category as path",
                {"payload": {**self.payload, "category": "../escape"}},
            ),
            (
                "missing photo credit",
                {
                    "payload": {
                        **self.payload,
                        "visuals": {"reveal": {"kind": "existing_photo"}},
                    }
                },
            ),
        ]
        unsafe = deepcopy(self.payload)
        unsafe["answers"][0]["citation"]["url"] = "javascript:alert(1)"
        cases.append(("unsafe link", {"payload": unsafe}))
        for label, kwargs in cases:
            with self.subTest(label=label), warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Duplicate name:")
                self.package(**kwargs)
                with self.assertRaises(CommandError):
                    self.stage()
        self.assertFalse(AIDraft.objects.exists())
        self.assertFalse(Question.objects.exists())
        self.assertFalse(self.media.exists())

    def test_owner_can_discard_pending_draft_to_recover_at_quota(self):
        incomplete = {**self.payload, "answer_bank": []}
        AIDraft.objects.bulk_create(
            [
                AIDraft(owner=self.reviewer, bundle_digest=str(i), payload=incomplete)
                for i in range(MAX_PENDING)
            ]
        )
        self.package()
        with self.assertRaisesMessage(
            CommandError, f"already has {MAX_PENDING} pending drafts"
        ):
            self.stage()
        draft = AIDraft.objects.first()
        discard_url = self.route("discard", draft)
        self.assertEqual(self.client.get(discard_url).status_code, 405)
        self.assertEqual(self.client.post(discard_url).status_code, 403)
        other_client = Client()
        other_client.force_login(self.other)
        self.assertEqual(
            other_client.post(discard_url, {"revision": draft.revision}).status_code,
            404,
        )
        self.assertEqual(AIDraft.objects.count(), MAX_PENDING)
        review = self.client.get(self.route("review", draft))
        self.assertContains(review, 'data-testid="draft-discard"')
        self.assertRedirects(
            self.post("discard", draft, {"revision": draft.revision}),
            self.route("inbox"),
        )
        self.assertFalse(AIDraft.objects.filter(pk=draft.pk).exists())
        self.assertIn("Draft staged", self.stage())
        self.assertEqual(AIDraft.objects.count(), MAX_PENDING)
        self.assertFalse(Question.objects.exists())

    def test_stale_or_missing_revision_cannot_discard_edited_draft(self):
        self.package()
        self.stage()
        draft = AIDraft.objects.get()
        stale_revision = draft.revision
        review_url = self.route("review", draft)
        self.assertContains(
            self.client.get(review_url), f'name="revision" value="{stale_revision}"'
        )
        self.assertEqual(
            self.post(
                "edit", draft, self.edit_data(draft, text="Updated in a different tab?")
            ).status_code,
            302,
        )
        for data, message in [
            ({"revision": stale_revision}, "This draft changed"),
            ({}, "No valid draft revision was submitted"),
        ]:
            self.assertRedirects(
                self.post("discard", draft, data),
                review_url,
                fetch_redirect_response=False,
            )
            self.assertContains(self.client.get(review_url), message)
            draft.refresh_from_db()
            self.assertEqual(draft.payload["text"], "Updated in a different tab?")
            self.assertTrue(draft.player_image)
        self.assertRedirects(
            self.post("discard", draft, {"revision": draft.revision}),
            self.route("inbox"),
        )
        self.assertFalse(AIDraft.objects.exists())

    def test_receipt_never_reads_live_evidence_for_add_only_owner(self):
        self.package()
        self.stage()
        draft = AIDraft.objects.get()
        self.assertEqual(
            self.post("approve", draft, self.edit_data(draft)).status_code, 302
        )
        question = Question.objects.get()
        answer = question.answers.get()
        question.text = "New private bank prompt"
        question.save(update_fields=["text"])
        answer.answer_text = "New private key"
        answer.editorial_metadata = {
            "difficulty": 1,
            "citation": {
                "publisher": "New private archive",
                "url": "https://example.invalid/new",
                "locator": "New page",
            },
        }
        answer.save(update_fields=["answer_text", "editorial_metadata"])
        receipt = self.client.get(self.route("review", draft))
        self.assertContains(receipt, "Synthetic solution")
        self.assertContains(receipt, "Section A, row 3")
        self.assertNotContains(receipt, "New private")
        self.assertNotContains(receipt, "Open question")
        self.assertNotContains(receipt, self.route("evidence_detail", question))
        self.assertNotContains(receipt, 'data-testid="draft-discard"')
        self.assertEqual(self.post("discard", draft, {}).status_code, 404)
        self.assertTrue(
            AIDraft.objects.filter(pk=draft.pk, approved_at__isnull=False).exists()
        )
        self.assertEqual(
            self.client.get(self.route("evidence_detail", question)).status_code, 403
        )
        self.assertNotContains(
            self.client.get(self.route("inbox")), 'data-testid="saved-evidence-link"'
        )
        # A receipt from before snapshots were implemented must not use the
        # current Question/Answers as a fallback, either.
        AIDraft.objects.filter(pk=draft.pk).update(
            payload={"text": self.payload["text"]}
        )
        legacy = self.client.get(self.route("review", draft))
        self.assertContains(legacy, "No approval-time evidence was captured")
        self.assertNotContains(legacy, "New private")
        self.client.force_login(self.root)
        self.assertEqual(self.client.get(self.route("review", draft)).status_code, 404)
        self.assertContains(
            self.client.get(self.route("evidence_detail", question)),
            "New private archive",
        )

    def test_setup_is_flagged_in_inbox_and_rechecked_on_approval(self):
        self.package()
        self.stage()
        draft = AIDraft.objects.get()
        data = self.edit_data(draft)
        url = self.route("review", draft) + "?view=reveal"
        self.assertContains(self.client.get(url), "Ready for review")
        self.standard.delete()
        type_error = "Configure exactly one Standard question type"
        for issue in ("missing type", "duplicate type", "ambiguous category"):
            with self.subTest(issue=issue):
                message = (
                    type_error
                    if issue != "ambiguous category"
                    else "More than one category has this name."
                )
                self.assertContains(self.client.get(self.route("inbox")), "Needs setup")
                page = self.client.get(url)
                self.assertContains(page, 'data-testid="draft-needs-setup"')
                self.assertContains(page, message)
                self.assertContains(
                    page, f'formaction="{self.route("approve", draft)}" disabled'
                )
                response = self.post("approve", draft, data)
                self.assertContains(response, message, status_code=400)
                self.assertFalse(Question.objects.exists())
                self.assertFalse(list(self.media.rglob("*.webp")))
                if issue == "missing type":
                    QuestionType.objects.create(name="Standard")
                    duplicate = QuestionType.objects.create(name="Standard")
                elif issue == "duplicate type":
                    duplicate.delete()
                    Category.objects.create(name=self.payload["category"])
                    extra = Category.objects.create(name=self.payload["category"])
        extra.delete()
        self.assertContains(self.client.get(url), "Ready for review")
        self.assertEqual(self.post("approve", draft, data).status_code, 302)
        self.assertEqual(Question.objects.count(), 1)

    def test_approval_failure_rolls_back_content_and_cleans_new_uploads(self):
        self.package()
        self.stage()
        draft = AIDraft.objects.get()
        with patch(
            "quiz.ai_drafts.Answer.objects.create",
            side_effect=ValidationError("Simulated failure"),
        ):
            response = self.post("approve", draft, self.edit_data(draft))
        self.assertContains(response, "Simulated failure", status_code=400)
        self.assertFalse(Question.objects.exists())
        self.assertFalse(Category.objects.exists())
        self.assertFalse(list(self.media.rglob("*.webp")))
        draft.refresh_from_db()
        self.assertIsNone(draft.approved_at)
        self.assertTrue(draft.player_image)

    def test_manual_add_change_forms_stay_ordinary(self):
        self.client.force_login(self.root)
        category = Category.objects.create(name="Manual category")
        question = Question.objects.create(
            category=category,
            question_type=self.standard,
            text="Manual?",
            editorial_metadata={"citation": "Private question notes"},
        )
        Answer.objects.create(
            question=question,
            answer_text="Yes",
            editorial_metadata={"citation": "Private answer notes"},
        )
        for route, args in [("add", []), ("change", [question.pk])]:
            page = self.client.get(reverse(f"admin:quiz_question_{route}", args=args))
            self.assertContains(page, 'name="text"')
            self.assertContains(page, 'name="total_points"')
            self.assertNotContains(page, "editorial_metadata")
            self.assertNotContains(page, "Private question notes")
            self.assertNotContains(page, "Private answer notes")
            self.assertNotContains(page, self.route("inbox"))
        self.assertContains(
            self.client.get(reverse("admin:quiz_question_changelist")),
            self.route("inbox"),
        )
