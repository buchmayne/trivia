from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from quiz.models import (
    Category,
    Game,
    GameSession,
    Question,
    QuestionRound,
    QuestionType,
)


class HomeNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.host = get_user_model().objects.create_user(
            username="navigation-host", email="host@example.test"
        )
        EmailAddress.objects.create(
            user=cls.host, email=cls.host.email, primary=True, verified=True
        )
        cls.game = Game.objects.create(subtitle="Navigation Test", is_example_game=True)
        cls.locked = Game.objects.create(
            subtitle="Locked Navigation Test",
            is_password_protected=True,
            password="gallery-test-password",
        )
        category = Category.objects.create(name="General")
        round_ = QuestionRound.objects.create(name="Round One")
        question = Question.objects.create(
            game=cls.game,
            category=category,
            game_round=round_,
            question_type=QuestionType.objects.create(name="Text"),
            text="A synthetic question?",
            question_number=1,
        )
        cls.question_path_args = (cls.game.pk, round_.pk, category.pk, question.pk)
        cls.completed = GameSession.objects.create(
            game=cls.game,
            host_user=cls.host,
            admin_name="Navigation Host",
            status=GameSession.Status.COMPLETED,
        )
        cls.live = GameSession.objects.create(
            game=cls.game, admin_name="Navigation Host"
        )

    def assert_has_home_link(self, response):
        self.assertTemplateUsed(response, "includes/home_link.html")
        self.assertContains(response, f'href="{reverse("home")}"', count=1)
        self.assertContains(response, 'class="site-home-link"', count=1)

    def test_public_routes(self):
        routes = [
            ("home", ()),
            ("quiz:gallery", ()),
            ("quiz:game_overview", (self.game.pk,)),
            ("quiz:game_overview", (self.locked.pk,)),
            ("quiz:question_view", self.question_path_args),
            ("quiz:answer_view", self.question_path_args),
            ("quiz:analytics", ()),
            ("account_login", ()),
            ("account_signup", ()),
            ("account_reset_password", ()),
            ("quiz:session_landing", ()),
            ("quiz:session_host", ()),
            ("quiz:session_join", ()),
            ("quiz:session_rejoin_page", ()),
        ]
        for name, args in routes:
            with self.subTest(name=name, args=args):
                self.assert_has_home_link(self.client.get(reverse(name, args=args)))

    def test_inactive_account_keeps_home_and_account_links(self):
        response = self.client.get(reverse("account_inactive"))
        self.assertTemplateUsed(response, "account/base.html")
        self.assert_has_home_link(response)
        self.assertContains(response, "This account is inactive.")
        for name, label in (
            ("account_login", "Sign In"),
            ("account_signup", "Sign Up"),
        ):
            self.assertContains(
                response, f'<a href="{reverse(name)}">{label}</a>', html=True
            )

    def test_password_gate_and_unlocked_overview_keep_gallery_exit(self):
        overview = reverse("quiz:game_overview", args=[self.locked.pk])
        locked = self.client.get(overview)
        self.assertTemplateUsed(locked, "quiz/verify_password.html")
        unlocked = self.client.post(
            reverse("quiz:verify_password", args=[self.locked.pk]),
            {"password": "gallery-test-password"},
            follow=True,
        )
        self.assertTemplateUsed(unlocked, "quiz/game_overview.html")
        for response in (locked, unlocked):
            self.assert_has_home_link(response)
            self.assertContains(response, f'href="{reverse("quiz:gallery")}"')
            self.assertContains(response, "Back to Games")

    def test_account_and_history_routes_when_signed_in(self):
        self.client.force_login(self.host)
        my_games = reverse("quiz:session_my_games")
        for url in (
            reverse("home"),
            reverse("account_logout"),
            reverse("account_email"),
            reverse("quiz:session_landing"),
            reverse("quiz:session_host"),
            my_games,
        ):
            with self.subTest(url=url):
                self.assert_has_home_link(self.client.get(url))

        results = self.client.get(
            reverse("quiz:session_results", args=[self.completed.code])
        )
        self.assert_has_home_link(results)
        self.assertContains(results, f'<a href="{my_games}"')
        self.assertContains(results, "Back to My Games")

    def test_active_play_does_not_render_site_home_link(self):
        response = self.client.get(reverse("quiz:session_play", args=[self.live.code]))
        self.assertTemplateUsed(response, "quiz/sessions/play.html")
        self.assertTemplateNotUsed(response, "includes/home_link.html")
        self.assertNotContains(response, 'class="site-home-link"')
