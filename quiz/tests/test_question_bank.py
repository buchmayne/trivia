"""Bank-first authoring, transactional placement, and gameplay isolation."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
from threading import Barrier
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from PIL import Image
from django.urls import reverse
from rest_framework.test import APIClient

from quiz.admin import QuestionAdminForm
from quiz.models import (
    Answer,
    Category,
    Game,
    GameSession,
    Question,
    QuestionRound,
    QuestionType,
    UserProfile,
)
from quiz.question_bank import (
    add_from_bank,
    assignment,
    next_question_number,
    return_to_bank,
    save_question,
)
from quiz.upload_helpers import get_upload_path
from quiz.views import get_next_question


class BankTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.game = Game.objects.create(
            subtitle="In progress",
            is_password_protected=True,
            password="work-in-progress",
        )
        cls.category = Category.objects.create(name="Science")
        cls.kind = QuestionType.objects.create(name="Open ended")
        cls.round1 = QuestionRound.objects.create(name="Round one", round_number=1)
        cls.round2 = QuestionRound.objects.create(name="Round two", round_number=2)
        cls.final = QuestionRound.objects.create(name="Final", round_number=3)
        cls.bank_question = Question.objects.create(
            text="An unused question", question_type=cls.kind, category=cls.category
        )
        cls.admin_user = User.objects.create_superuser(
            "bank-admin", "bank@example.com", "testpass123"
        )

    def make_question(self, number, **kwargs):
        return Question.objects.create(
            game=self.game,
            question_number=number,
            game_round=self.round1,
            text=f"Question {number}",
            question_type=self.kind,
            category=self.category,
            **kwargs,
        )

    def question_data(self, **overrides):
        data = {
            "text": "New bank question",
            "category": self.category.pk,
            "question_type": self.kind.pk,
            "total_points": 1,
            "game": "",
            "question_number": "",
            "game_round": "",
        }
        data.update(overrides)
        return data


class QuestionBankModelTest(BankTestCase):
    def test_multiple_bank_questions_have_no_assignment(self):
        other = Question.objects.create(
            text="Another unused question", question_type=self.kind
        )
        self.bank_question.full_clean()
        other.full_clean()
        self.assertEqual(assignment(other), (None, None, None))
        self.assertEqual(str(other), "Bank: Another unused question")
        self.assertIsNone(get_next_question(other))

    def test_database_rejects_invalid_assignment_states(self):
        invalid_states = [
            {"question_number": 1},
            {"game_round": self.round1},
            {"game": self.game},
            {"game": self.game, "question_number": 0},
            {"game": self.game, "question_number": -1},
        ]
        for state in invalid_states:
            with (
                self.subTest(state=state),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
                Question.objects.create(
                    text="Invalid", question_type=self.kind, **state
                )

    def test_model_validation_reports_invalid_number_instead_of_crashing(self):
        question = Question(
            game=self.game,
            question_number="not a number",
            text="Invalid",
            question_type=self.kind,
        )
        with self.assertRaises(ValidationError):
            question.full_clean()

    def test_uniqueness_remains_per_game(self):
        self.make_question(1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_question(1)
        other_game = Game.objects.create(subtitle="Other")
        Question.objects.create(
            game=other_game, question_number=1, text="Valid", question_type=self.kind
        )

    def test_assign_to_gap_and_preserve_password(self):
        self.make_question(1)
        self.make_question(3)
        self.assertEqual(next_question_number(self.game.pk), 2)
        result = add_from_bank(self.bank_question.pk, self.game, 2)
        self.assertEqual(assignment(result), (self.game.pk, 2, self.round1.pk))
        self.assertIn(self.game, self.category.games.all())
        self.game.refresh_from_db()
        self.assertTrue(self.game.is_password_protected)
        self.assertTrue(self.game.check_password("work-in-progress"))
        self.assertFalse(self.game.is_draft)
        self.assertIsNotNone(self.game.game_number)

    def test_round_inference_uses_round_numbers(self):
        for number, expected in [
            (10, self.round1),
            (11, self.round2),
            (19, self.round2),
            (20, self.final),
            (21, self.final),
        ]:
            question = Question.objects.create(text="Unused", question_type=self.kind)
            with self.subTest(number=number):
                self.assertEqual(
                    add_from_bank(question.pk, self.game, number).game_round, expected
                )

    def test_occupied_slot_and_stale_selection_leave_bank_unchanged(self):
        self.make_question(1)
        with self.assertRaises(ValidationError):
            add_from_bank(self.bank_question.pk, self.game, 1)
        self.bank_question.refresh_from_db()
        self.assertEqual(assignment(self.bank_question), (None, None, None))
        add_from_bank(self.bank_question.pk, self.game, 2)
        other_game = Game.objects.create(subtitle="Other")
        with self.assertRaisesMessage(ValidationError, "no longer in the bank"):
            add_from_bank(self.bank_question.pk, other_game, 1)
        self.bank_question.refresh_from_db()
        self.assertEqual(self.bank_question.game, self.game)
        self.assertFalse(other_game.questions.exists())

    def test_missing_or_ambiguous_round_fails_without_assignment(self):
        self.round2.delete()
        with self.assertRaisesMessage(ValidationError, "Configure exactly one round"):
            add_from_bank(self.bank_question.pk, self.game, 11)
        QuestionRound.objects.create(round_number=1, name="Duplicate")
        with self.assertRaisesMessage(ValidationError, "Configure exactly one round"):
            add_from_bank(self.bank_question.pk, self.game, 1)
        self.bank_question.refresh_from_db()
        self.assertIsNone(self.bank_question.game_id)

    def test_return_preserves_content_and_leaves_gap(self):
        first = self.make_question(
            1,
            question_image_url="original/image.webp",
            question_image="original/image.webp",
        )
        neighbor = self.make_question(2)
        answer = Answer.objects.create(
            question=first, text="The answer", answer_image="original/answer.webp"
        )
        returned = return_to_bank(first.pk, expected_game_id=self.game.pk)
        self.assertEqual(assignment(returned), (None, None, None))
        self.assertEqual(returned.text, first.text)
        self.assertEqual(returned.category_id, self.category.pk)
        self.assertEqual(returned.question_image.name, "original/image.webp")
        answer.refresh_from_db()
        self.assertEqual(answer.question_id, first.pk)
        self.assertEqual(answer.answer_image.name, "original/answer.webp")
        neighbor.refresh_from_db()
        self.assertEqual(neighbor.question_number, 2)
        self.assertEqual(next_question_number(self.game.pk), 1)

    def test_stale_return_does_not_remove_new_assignment(self):
        add_from_bank(self.bank_question.pk, self.game, 1)
        other_game = Game.objects.create(subtitle="Other")
        with self.assertRaisesMessage(ValidationError, "assignment changed"):
            return_to_bank(self.bank_question.pk, expected_game_id=other_game.pk)
        self.bank_question.refresh_from_db()
        self.assertEqual(self.bank_question.game_id, self.game.pk)

    def test_stale_save_and_database_conflicts_are_actionable(self):
        previous = assignment(self.bank_question)
        add_from_bank(self.bank_question.pk, self.game, 1)
        with self.assertRaisesMessage(ValidationError, "assignment changed"):
            save_question(self.bank_question, expected_assignment=previous)
        question = Question.objects.create(text="Unused", question_type=self.kind)
        with patch.object(
            Question, "save", side_effect=IntegrityError("concurrent slot conflict")
        ):
            with self.assertRaisesMessage(
                ValidationError, "slot is no longer available"
            ):
                add_from_bank(question.pk, self.game, 2)
        question.refresh_from_db()
        self.assertIsNone(question.game_id)

    def test_deleted_question_is_an_actionable_stale_submission(self):
        question_id = self.bank_question.pk
        self.bank_question.delete()
        with self.assertRaisesMessage(ValidationError, "was deleted"):
            add_from_bank(question_id, self.game, 1)
        with self.assertRaisesMessage(ValidationError, "was deleted"):
            return_to_bank(question_id, expected_game_id=self.game.pk)

    def test_played_game_rejects_assignment_and_return(self):
        first = self.make_question(1)
        self.game.has_been_played = True
        self.game.save()
        with self.assertRaisesMessage(ValidationError, "cannot change"):
            add_from_bank(self.bank_question.pk, self.game, 2)
        with self.assertRaisesMessage(ValidationError, "cannot change"):
            return_to_bank(first.pk, expected_game_id=self.game.pk)
        first.refresh_from_db()
        self.assertEqual(first.game_id, self.game.pk)

    def test_waiting_session_also_protects_lineup(self):
        first = self.make_question(1)
        GameSession.objects.create(game=self.game, admin_name="Host")
        for operation in [
            lambda: add_from_bank(self.bank_question.pk, self.game, 2),
            lambda: return_to_bank(first.pk, expected_game_id=self.game.pk),
        ]:
            with self.assertRaisesMessage(ValidationError, "cannot change"):
                operation()
        first.text = "Edited content without a lineup change"
        save_question(first)
        first.question_number = 2
        with self.assertRaisesMessage(ValidationError, "cannot change"):
            first.full_clean()

    def test_bank_upload_paths_for_question_and_answer(self):
        answer = Answer(question=self.bank_question)
        for item in [self.bank_question, answer]:
            self.assertEqual(
                get_upload_path(item, "image.webp"), "question-bank/Science/image.webp"
            )
        add_from_bank(self.bank_question.pk, self.game, 1)
        self.bank_question.refresh_from_db()
        self.assertEqual(
            get_upload_path(self.bank_question, "new.webp"),
            f"game-{self.game.game_number}/Science/new.webp",
        )

    def test_content_export_reload_round_trips_bank_assignments(self):
        assigned = self.make_question(1)
        Answer.objects.create(question=self.bank_question, text="Preserved answer")
        with TemporaryDirectory() as directory:
            fixture = str(Path(directory) / "content.json")
            call_command("export_content", output=fixture, stdout=StringIO())
            add_from_bank(self.bank_question.pk, self.game, 2)
            call_command("loaddata", fixture, stdout=StringIO())
        self.bank_question.refresh_from_db()
        assigned.refresh_from_db()
        self.assertEqual(assignment(self.bank_question), (None, None, None))
        self.assertEqual(assigned.question_number, 1)
        self.assertEqual(self.bank_question.answers.get().text, "Preserved answer")


class QuestionBankFormTest(BankTestCase):
    def test_new_question_defaults_to_bank_and_commit_false_does_not_save(self):
        form = QuestionAdminForm(data=self.question_data())
        self.assertTrue(form.is_valid(), form.errors)
        question = form.save(commit=False)
        self.assertIsNone(question.pk)
        self.assertEqual(assignment(question), (None, None, None))
        save_question(question)
        self.assertIsNotNone(question.pk)

    def test_new_category_can_be_created_in_bank(self):
        form = QuestionAdminForm(
            data=self.question_data(category="", new_category_name="History")
        )
        self.assertTrue(form.is_valid(), form.errors)
        question = form.save()
        self.assertEqual(question.category.name, "History")
        self.assertFalse(question.category.games.exists())

    def test_direct_game_creation_uses_next_number_and_round(self):
        self.make_question(1)
        form = QuestionAdminForm(data=self.question_data(game=self.game.pk))
        self.assertTrue(form.is_valid(), form.errors)
        question = form.save()
        self.assertEqual(assignment(question), (self.game.pk, 2, self.round1.pk))

    def test_clearing_game_also_clears_position(self):
        question = self.make_question(1)
        form = QuestionAdminForm(
            instance=question,
            data=self.question_data(question_number=1, game_round=self.round1.pk),
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(assignment(form.save()), (None, None, None))

    def test_generic_form_cannot_change_protected_lineup(self):
        question = self.make_question(1)
        GameSession.objects.create(game=self.game, admin_name="Host")
        for changes in [
            {},
            {"game": self.game.pk, "question_number": 2, "game_round": self.round1.pk},
            {"game": self.game.pk, "question_number": 1, "game_round": self.round2.pk},
        ]:
            question.refresh_from_db()
            form = QuestionAdminForm(
                instance=question, data=self.question_data(**changes)
            )
            self.assertFalse(form.is_valid())
            self.assertIn("cannot change", str(form.errors))


class QuestionBankAdminTest(BankTestCase):
    def setUp(self):
        self.client.force_login(self.admin_user)

    def test_bank_filter_and_picker_show_only_available_questions(self):
        self.make_question(1)
        response = self.client.get(
            reverse("admin:quiz_question_changelist"), {"assignment": "bank"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].queryset), [self.bank_question])
        response = self.client.get(
            reverse("admin:quiz_game_question_bank", args=[self.game.pk])
        )
        self.assertContains(response, "Choose question")
        self.assertEqual(list(response.context["page_obj"]), [self.bank_question])
        response = self.client.get(
            reverse("admin:quiz_game_question_bank", args=[self.game.pk]),
            {"q": "no match"},
        )
        self.assertContains(response, "No bank questions match")

    def test_picker_category_type_filters_and_pagination(self):
        other_category = Category.objects.create(name="History")
        Question.objects.create(
            text="Other category", question_type=self.kind, category=other_category
        )
        url = reverse("admin:quiz_game_question_bank", args=[self.game.pk])
        response = self.client.get(
            url, {"category": self.category.pk, "question_type": self.kind.pk}
        )
        self.assertEqual(list(response.context["page_obj"]), [self.bank_question])
        for index in range(26):
            Question.objects.create(text=f"Unused {index}", question_type=self.kind)
        response = self.client.get(url, {"page": 2})
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertContains(response, "Previous")
        self.assertEqual(self.client.get(url, {"category": "invalid"}).status_code, 200)

    def test_game_lineup_shows_gaps_and_add_link(self):
        self.make_question(1)
        self.make_question(3)
        response = self.client.get(
            reverse("admin:quiz_game_change", args=[self.game.pk])
        )
        self.assertContains(response, "Question lineup (2 questions)")
        self.assertContains(response, "Empty slots: 2")
        self.assertContains(response, "Add from question bank")

    def test_single_question_add_then_return_flow(self):
        url = reverse(
            "admin:quiz_game_add_question", args=[self.game.pk, self.bank_question.pk]
        )
        response = self.client.get(url)
        self.assertContains(response, "Round one")
        self.assertEqual(response.context["form"].initial["question_number"], 1)
        response = self.client.post(url, {"question_number": 11})
        self.assertRedirects(
            response, reverse("admin:quiz_game_change", args=[self.game.pk])
        )
        self.bank_question.refresh_from_db()
        self.assertEqual(
            assignment(self.bank_question), (self.game.pk, 11, self.round2.pk)
        )
        return_url = reverse(
            "admin:quiz_question_return_to_bank", args=[self.bank_question.pk]
        )
        self.assertContains(
            self.client.get(return_url), "other questions will not be renumbered"
        )
        response = self.client.post(return_url, {"expected_game_id": self.game.pk})
        self.assertRedirects(
            response, reverse("admin:quiz_game_change", args=[self.game.pk])
        )
        self.bank_question.refresh_from_db()
        self.assertEqual(assignment(self.bank_question), (None, None, None))

    def test_occupied_and_stale_picker_posts_show_validation_errors(self):
        self.make_question(1)
        url = reverse(
            "admin:quiz_game_add_question", args=[self.game.pk, self.bank_question.pk]
        )
        self.assertContains(
            self.client.post(url, {"question_number": 1}), "That slot is occupied"
        )
        add_from_bank(self.bank_question.pk, self.game, 2)
        self.assertContains(
            self.client.post(url, {"question_number": 3}), "no longer in the bank"
        )

    def test_concurrent_slot_conflict_after_form_validation_is_not_a_500(self):
        url = reverse(
            "admin:quiz_game_add_question", args=[self.game.pk, self.bank_question.pk]
        )
        with patch(
            "quiz.admin.add_from_bank",
            side_effect=ValidationError({"game": "Slot changed; try another"}),
        ):
            self.assertContains(
                self.client.post(url, {"question_number": 1}),
                "Slot changed; try another",
            )

    def test_admin_create_bank_question_with_answer(self):
        data = self.question_data()
        data.update(
            {
                "answers-TOTAL_FORMS": 1,
                "answers-INITIAL_FORMS": 0,
                "answers-MIN_NUM_FORMS": 1,
                "answers-MAX_NUM_FORMS": 10,
                "answers-0-text": "New answer",
                "answers-0-points": 1,
                "_save": "Save",
            }
        )
        response = self.client.post(reverse("admin:quiz_question_add"), data)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))
        question = Question.objects.get(text="New bank question")
        self.assertEqual(assignment(question), (None, None, None))
        self.assertEqual(question.answers.get().text, "New answer")
        self.assertContains(
            self.client.get(reverse("admin:quiz_question_change", args=[question.pk])),
            "question-round-ids",
        )

    def test_admin_uploads_question_and_answer_media_before_assignment(self):
        storage = InMemoryStorage()
        image_data = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(image_data, "PNG")
        data = self.question_data()
        data.update(
            {
                "question_image": SimpleUploadedFile(
                    "question.png", image_data.getvalue(), content_type="image/png"
                ),
                "answers-TOTAL_FORMS": 1,
                "answers-INITIAL_FORMS": 0,
                "answers-MIN_NUM_FORMS": 1,
                "answers-MAX_NUM_FORMS": 10,
                "answers-0-text": "Answer",
                "answers-0-points": 1,
                "answers-0-answer_image": SimpleUploadedFile(
                    "answer.png", image_data.getvalue(), content_type="image/png"
                ),
            }
        )
        with (
            patch.object(
                Question._meta.get_field("question_image"), "storage", storage
            ),
            patch.object(Answer._meta.get_field("answer_image"), "storage", storage),
        ):
            response = self.client.post(reverse("admin:quiz_question_add"), data)
        self.assertEqual(response.status_code, 302)
        question = Question.objects.get(text="New bank question")
        answer = question.answers.get()
        for item, name in [(question, "question_image"), (answer, "answer_image")]:
            key = getattr(item, name).name
            self.assertTrue(key.startswith("question-bank/Science/"))
            self.assertTrue(key.endswith(".webp"))
            self.assertTrue(getattr(item, f"{name}_url").endswith(key))
            with storage.open(key) as uploaded:
                self.assertEqual(Image.open(uploaded).format, "WEBP")
        question_key, answer_key = (
            question.question_image.name,
            answer.answer_image.name,
        )
        add_from_bank(question.pk, self.game, 1)
        return_to_bank(question.pk, expected_game_id=self.game.pk)
        question.refresh_from_db()
        answer.refresh_from_db()
        self.assertEqual(question.question_image.name, question_key)
        self.assertEqual(answer.answer_image.name, answer_key)

    def test_protected_lineup_rejects_custom_actions_and_delete(self):
        assigned = self.make_question(1)
        GameSession.objects.create(game=self.game, admin_name="Host")
        url = reverse(
            "admin:quiz_game_add_question", args=[self.game.pk, self.bank_question.pk]
        )
        self.assertContains(
            self.client.post(url, {"question_number": 2}), "lineup is locked"
        )
        url = reverse("admin:quiz_question_return_to_bank", args=[assigned.pk])
        self.assertContains(
            self.client.post(url, {"expected_game_id": self.game.pk}), "cannot change"
        )
        self.assertEqual(
            self.client.post(
                reverse("admin:quiz_question_delete", args=[assigned.pk]),
                {"post": "yes"},
            ).status_code,
            403,
        )
        self.assertTrue(Question.objects.filter(pk=assigned.pk).exists())

    def test_staff_without_permissions_cannot_assemble(self):
        staff = User.objects.create_user("restricted", is_staff=True)
        self.client.force_login(staff)
        urls = [
            reverse("admin:quiz_game_question_bank", args=[self.game.pk]),
            reverse(
                "admin:quiz_game_add_question",
                args=[self.game.pk, self.bank_question.pk],
            ),
            reverse("admin:quiz_question_return_to_bank", args=[self.bank_question.pk]),
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(
                    self.client.post(url, {"question_number": 1}).status_code, 403
                )

    def test_question_editor_also_needs_game_permission(self):
        staff = User.objects.create_user("questions-only", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_question"))
        self.client.force_login(staff)
        assigned = self.make_question(1)
        self.assertEqual(
            self.client.get(
                reverse("admin:quiz_question_return_to_bank", args=[assigned.pk])
            ).status_code,
            403,
        )
        response = self.client.post(
            reverse("admin:quiz_question_change", args=[assigned.pk]),
            self.question_data(),
        )
        self.assertEqual(response.status_code, 403)
        assigned.refresh_from_db()
        self.assertEqual(assigned.game_id, self.game.pk)


class QuestionBankGameplayTest(BankTestCase):
    def test_bank_is_excluded_from_gameplay_api_for_all_roles(self):
        assigned = self.make_question(1)
        normal = User.objects.create_user("player")
        game_admin = User.objects.create_user("game-author")
        UserProfile.objects.update_or_create(
            user=game_admin, defaults={"is_game_admin": True}
        )
        client = APIClient()
        for user in [normal, game_admin, self.admin_user]:
            client.force_authenticate(user)
            with self.subTest(user=user.username):
                response = client.get(reverse("quiz:question-list"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [q["id"] for q in response.data["results"]], [assigned.pk]
                )
                self.assertEqual(
                    client.get(
                        reverse("quiz:question-detail", args=[self.bank_question.pk])
                    ).status_code,
                    404,
                )

    def test_direct_gallery_views_reject_bank_or_wrong_game(self):
        assigned = self.make_question(1)
        other_game = Game.objects.create(subtitle="Other")
        for view in ["quiz:question_view", "quiz:answer_view"]:
            for game, question in [
                (self.game, self.bank_question),
                (other_game, assigned),
            ]:
                with self.subTest(view=view, game=game.pk, question=question.pk):
                    url = reverse(
                        view,
                        args=[game.pk, self.round1.pk, self.category.pk, question.pk],
                    )
                    self.assertEqual(self.client.get(url).status_code, 404)

    def test_bank_first_question_lookup_without_game_is_not_found(self):
        response = self.client.get(
            reverse("quiz:first_question", args=[self.round1.pk])
        )
        self.assertEqual(response.status_code, 404)


@skipUnlessDBFeature("has_select_for_update")
class QuestionBankConcurrencyTest(TransactionTestCase):
    """Exercise real concurrent transactions, not mocked locking behavior."""

    def setUp(self):
        self.game = Game.objects.create(subtitle="Concurrent assembly")
        self.other_game = Game.objects.create(subtitle="Other game")
        kind = QuestionType.objects.create(name="Open ended")
        QuestionRound.objects.create(name="Round one", round_number=1)
        self.first = Question.objects.create(text="First", question_type=kind)
        self.second = Question.objects.create(text="Second", question_type=kind)

    def race(self, placements):
        barrier = Barrier(len(placements))

        def place(placement):
            close_old_connections()
            try:
                # Bound lock waits so a deadlock cannot hang the suite.
                with connections["default"].cursor() as cursor:
                    cursor.execute("SET statement_timeout = '10s'")
                question_id, game_id = placement
                game = Game.objects.get(pk=game_id)
                barrier.wait(timeout=10)
                try:
                    add_from_bank(question_id, game, 1)
                    return "assigned"
                except ValidationError:
                    return "rejected"
            finally:
                connections["default"].close()

        with ThreadPoolExecutor(max_workers=len(placements)) as executor:
            results = list(executor.map(place, placements))
        self.assertCountEqual(results, ["assigned", "rejected"])

    def test_two_questions_cannot_take_the_same_slot(self):
        self.race([(self.first.pk, self.game.pk), (self.second.pk, self.game.pk)])
        self.assertEqual(self.game.questions.count(), 1)
        self.assertEqual(Question.objects.filter(game__isnull=True).count(), 1)

    def test_one_question_cannot_be_assigned_to_two_games(self):
        self.race([(self.first.pk, self.game.pk), (self.first.pk, self.other_game.pk)])
        self.first.refresh_from_db()
        self.assertIn(self.first.game_id, [self.game.pk, self.other_game.pk])
        self.assertEqual(Question.objects.filter(game__isnull=False).count(), 1)
