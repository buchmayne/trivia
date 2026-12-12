"""Presentation regressions for the existing Django admin authoring workflow."""

from html.parser import HTMLParser

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from quiz.models import Answer, GameSession, Question, QuestionType
from quiz.tests.test_question_bank import BankTestCase


class ElementParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class AdminAuthoringTest(BankTestCase):
    def setUp(self):
        self.client.force_login(self.admin_user)

    def game_page(self):
        return self.client.get(reverse("admin:quiz_game_change", args=[self.game.pk]))

    def question_page(self, question=None):
        question = question or self.bank_question
        return self.client.get(
            reverse("admin:quiz_question_change", args=[question.pk])
        )

    def answer_data(self, **overrides):
        data = self.question_data()
        data.update(
            {
                "answers-TOTAL_FORMS": 1,
                "answers-INITIAL_FORMS": 0,
                "answers-MIN_NUM_FORMS": 1,
                "answers-MAX_NUM_FORMS": 10,
                "answers-0-text": "The answer",
                "answers-0-points": 1,
            }
        )
        data.update(overrides)
        return data

    def test_game_lineup_precedes_settings_and_preserves_gaps(self):
        self.make_question(1)
        self.make_question(3)
        response = self.game_page()
        html = response.content.decode()
        self.assertLess(
            html.index('id="lineup-heading"'), html.index('id="id_subtitle"')
        )
        self.assertContains(response, "Empty slots: 2")
        self.assertContains(response, "Next available slot: 2")
        self.assertContains(response, "Public hosting")
        self.assertContains(response, "Password protected")
        self.assertContains(response, "Lineup editable")
        summary = html.split('class="authoring-summary"', 1)[1].split("</section>", 1)[
            0
        ]
        self.assertNotIn(self.game.password, summary)

    def test_round_groups_use_stored_rounds_and_keep_unrounded_legacy_questions(self):
        first = self.make_question(1)
        third = self.make_question(3)
        second_round = self.make_question(11)
        second_round.game_round = self.round2
        second_round.save()
        final = self.make_question(20)
        final.game_round = self.final
        final.save()
        legacy = self.make_question(21)
        legacy.game_round = None
        legacy.save()
        groups = self.game_page().context["lineup_rounds"]
        self.assertEqual(
            [group["round"] for group in groups],
            [self.round1, self.round2, self.final, None],
        )
        self.assertEqual(
            [[q.pk for q in group["questions"]] for group in groups],
            [[first.pk, third.pk], [second_round.pk], [final.pk], [legacy.pk]],
        )
        self.assertContains(self.game_page(), "Unspecified round")

    def test_empty_and_new_games_have_useful_guidance(self):
        response = self.game_page()
        self.assertContains(response, "No questions yet.")
        self.assertContains(response, "Next available slot: 1")
        self.assertContains(
            self.client.get(reverse("admin:quiz_game_add")),
            "Save this game first, then add questions",
        )

    def test_locked_game_keeps_edit_links_but_no_assignment_actions(self):
        question = self.make_question(1)
        for played in (True, False):
            with self.subTest(played=played):
                self.game.has_been_played = played
                self.game.save()
                if not played:
                    GameSession.objects.create(game=self.game, admin_name="Host")
                response = self.game_page()
                self.assertContains(response, "Lineup locked")
                self.assertContains(response, "Question content can still be edited")
                self.assertNotContains(response, "Add from question bank")
                self.assertNotContains(response, "Return to bank")
                self.assertContains(
                    response, reverse("admin:quiz_question_change", args=[question.pk])
                )

    def test_game_only_viewer_has_no_question_edit_or_assembly_links(self):
        question = self.make_question(1)
        viewer = User.objects.create_user("game-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_game"))
        self.client.force_login(viewer)
        response = self.game_page()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, question.text)
        self.assertNotContains(
            response, reverse("admin:quiz_question_change", args=[question.pk])
        )
        self.assertNotContains(response, "Add from question bank")
        self.assertNotContains(response, "Return to bank")

    def test_invalid_game_post_summary_still_describes_saved_settings(self):
        self.game.has_been_played = True
        self.game.save()
        response = self.client.post(
            reverse("admin:quiz_game_change", args=[self.game.pk]),
            {"subtitle": "Unsaved subtitle", "game_order": "not a number"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["adminform"].form.errors)
        self.assertContains(response, "Lineup locked")
        self.assertContains(response, "Public hosting")
        self.assertContains(response, "Password protected")
        self.game.refresh_from_db()
        self.assertEqual(response.context["saved_game"].subtitle, self.game.subtitle)
        self.assertNotEqual(self.game.subtitle, "Unsaved subtitle")

    def test_game_settings_still_save_without_changing_the_lineup(self):
        question = self.make_question(1)
        response = self.client.post(
            reverse("admin:quiz_game_change", args=[self.game.pk]),
            {
                "subtitle": "Updated game",
                "owner": self.admin_user.pk,
                "is_public": "on",
                "is_password_protected": "on",
                "password": self.game.password,
                "game_order": 5,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.game.refresh_from_db()
        question.refresh_from_db()
        self.assertEqual(self.game.subtitle, "Updated game")
        self.assertEqual(self.game.game_order, 5)
        self.assertTrue(self.game.check_password("work-in-progress"))
        self.assertEqual(question.game_id, self.game.pk)
        self.assertEqual(question.question_number, 1)
        self.assertEqual(question.game_round_id, self.round1.pk)

    def test_add_only_staff_are_not_offered_a_bank_list_they_cannot_view(self):
        staff = User.objects.create_user("question-creator", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="add_question"))
        self.client.force_login(staff)
        response = self.client.get(reverse("admin:quiz_question_add"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Back to question bank")

    def test_question_fields_wrap_native_answers_in_authoring_order(self):
        response = self.question_page()
        html = response.content.decode()
        fields = [
            "id_text",
            "id_total_points",
            "id_answers-0-text",
            "id_question_image",
            "id_game",
            "id_question_image_url",
        ]
        positions = [html.index(f'id="{field}"') for field in fields]
        self.assertEqual(positions, sorted(positions))
        for field in fields:
            self.assertEqual(html.count(f'id="{field}"'), 1)
        self.assertContains(response, "In question bank")
        fieldsets = {
            fieldset.name: fieldset for fieldset in response.context["adminform"]
        }
        for name in (
            "Question and answer media",
            "Game assignment",
            "Advanced media URLs",
        ):
            self.assertTrue(fieldsets[name].is_collapsible, name)

    def test_new_question_starts_with_exactly_one_stacked_answer(self):
        response = self.client.get(reverse("admin:quiz_question_add"))
        inline = response.context["inline_admin_formsets"][0]
        self.assertEqual(inline.formset.total_form_count(), 1)
        self.assertEqual(inline.opts.template, "admin/edit_inline/stacked.html")
        self.assertContains(response, 'data-inline-type="stacked"')
        self.assertContains(response, "Bank-first authoring")

    def test_existing_answers_do_not_gain_extra_blank_forms(self):
        Answer.objects.create(question=self.bank_question, text="First")
        Answer.objects.create(question=self.bank_question, text="Second")
        formset = self.question_page().context["inline_admin_formsets"][0].formset
        self.assertEqual(formset.initial_form_count(), 2)
        self.assertEqual(formset.total_form_count(), 2)

    def test_native_answer_forms_still_add_update_and_delete(self):
        deleted = Answer.objects.create(question=self.bank_question, text="Remove me")
        kept = Answer.objects.create(question=self.bank_question, text="Keep me")
        response = self.client.post(
            reverse("admin:quiz_question_change", args=[self.bank_question.pk]),
            self.answer_data(
                **{
                    "answers-TOTAL_FORMS": 3,
                    "answers-INITIAL_FORMS": 2,
                    "answers-0-id": deleted.pk,
                    "answers-0-DELETE": "on",
                    "answers-1-id": kept.pk,
                    "answers-1-text": "Updated answer",
                    "answers-1-points": 2,
                    "answers-2-text": "Added answer",
                    "answers-2-points": 3,
                }
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Answer.objects.filter(pk=deleted.pk).exists())
        self.assertEqual(
            list(self.bank_question.answers.values_list("text", "points")),
            [("Updated answer", 2), ("Added answer", 3)],
        )

    def test_ranking_answers_still_save_ranks(self):
        ranking = QuestionType.objects.create(name="Ranking")
        response = self.client.post(
            reverse("admin:quiz_question_add"),
            self.answer_data(question_type=ranking.pk, **{"answers-0-correct_rank": 2}),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            Question.objects.get(text="New bank question").answers.get().correct_rank, 2
        )

    def test_media_errors_expand_optional_fieldset_and_preserve_text(self):
        response = self.client.post(
            reverse("admin:quiz_question_add"),
            self.answer_data(
                question_video=SimpleUploadedFile(
                    "bad.txt", b"not video", content_type="text/plain"
                )
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("question_video", response.context["adminform"].form.errors)
        fieldsets = {
            fieldset.name: fieldset for fieldset in response.context["adminform"]
        }
        self.assertFalse(fieldsets["Question and answer media"].is_collapsible)
        self.assertContains(response, "New bank question")
        self.assertContains(response, "Expected a video file")

    def test_inline_media_errors_expand_answer_media(self):
        response = self.client.post(
            reverse("admin:quiz_question_add"),
            self.answer_data(
                **{
                    "answers-0-question_video": SimpleUploadedFile(
                        "bad.txt", b"not video", content_type="text/plain"
                    )
                }
            ),
        )
        self.assertEqual(response.status_code, 200)
        inline = response.context["inline_admin_formsets"][0]
        answer = next(iter(inline))
        fieldsets = {fieldset.name: fieldset for fieldset in answer}
        self.assertFalse(fieldsets["Answer media"].is_collapsible)
        self.assertContains(response, "Expected a video file")

    def test_assignment_summary_is_saved_state_even_on_invalid_post(self):
        response = self.client.post(
            reverse("admin:quiz_question_change", args=[self.bank_question.pk]),
            self.answer_data(text="", game=self.game.pk, question_number=1),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["saved_question"].game_id)
        self.assertContains(response, "In question bank")
        self.bank_question.refresh_from_db()
        self.assertIsNone(self.bank_question.game_id)

    def test_assigned_question_shows_position_and_permission_aware_navigation(self):
        question = self.make_question(1)
        response = self.question_page(question)
        self.assertContains(response, "Saved assignment")
        self.assertContains(response, "Question 1 · Round one")
        self.assertContains(
            response, reverse("admin:quiz_game_change", args=[self.game.pk])
        )
        staff = User.objects.create_user("question-editor", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_question"))
        self.client.force_login(staff)
        response = self.question_page(question)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response, reverse("admin:quiz_game_change", args=[self.game.pk])
        )
        self.assertNotContains(response, "Return to question bank")

    def test_media_widget_ids_and_labels_are_unique_for_all_answers(self):
        for text in ("First", "Second"):
            Answer.objects.create(question=self.bank_question, text=text)
        response = self.question_page()
        elements = ElementParser(response.content.decode()).elements
        ids = [attrs["id"] for _, attrs in elements if attrs.get("id")]
        self.assertEqual(len(ids), len(set(ids)), "duplicate DOM IDs")
        labels = {attrs.get("for") for tag, attrs in elements if tag == "label"}
        for prefix in (
            "id_question_image",
            "id_answers-0-question_image",
            "id_answers-1-question_image",
            "id_answers-__prefix__-question_image",
        ):
            self.assertIn(f"{prefix}_path", ids)
            self.assertIn(f"{prefix}_path", labels)
        self.assertContains(response, 'src="/static/js/admin_media.js"', count=1)

    def test_question_list_is_concise_with_escaped_assignment_labels(self):
        self.bank_question.text = (
            "A long question " + "word " * 100 + "TAIL-SHOULD-NOT-RENDER"
        )
        self.bank_question.save()
        self.game.subtitle = '<img src=x onerror="alert(1)">'
        self.game.save()
        self.make_question(1)
        response = self.client.get(reverse("admin:quiz_question_changelist"))
        self.assertContains(response, "In question bank")
        self.assertContains(response, "Assigned")
        self.assertContains(response, "Q1")
        self.assertNotContains(response, "TAIL-SHOULD-NOT-RENDER")
        self.assertNotContains(response, self.game.subtitle)
        self.assertContains(response, "&lt;img")
