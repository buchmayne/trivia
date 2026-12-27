from datetime import date

from django.conf import settings
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from tinymce.models import HTMLField
from .fields import CloudFrontURLField, S3ImageField, S3VideoField
import secrets
import random
import string


class UserProfile(models.Model):
    """Extended user profile for app-specific data."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    is_game_admin = models.BooleanField(
        default=False, help_text="Can create and edit games"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"Profile for {self.user.email}"

    class Meta:
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"


class Game(models.Model):
    name = models.CharField(max_length=255)
    description = HTMLField(blank=True, null=True)
    created_at = models.DateTimeField(default=timezone.now)

    # Adding password protection
    is_password_protected = models.BooleanField(default=False)
    password = models.CharField(max_length=128, blank=True, null=True)

    game_order = models.IntegerField(default=1, null=True, blank=True)

    # Sequential game numbering
    game_number = models.PositiveIntegerField(
        unique=True,
        null=True,
        blank=True,
        help_text="Auto-assigned sequential number (null for drafts)",
    )
    subtitle = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Optional subtitle displayed after game number",
    )
    original_date = models.DateField(
        null=True,
        blank=True,
        help_text="Original date when this game was first played",
    )
    is_draft = models.BooleanField(
        default=False,
        help_text="Draft games are not published and do not appear in game lists",
    )
    legacy_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Original Month-Year name for gallery display",
    )
    has_been_played = models.BooleanField(
        default=False,
        help_text="Whether this game has ever been hosted/played",
    )

    # Ownership
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="owned_games",
        help_text="User who created/owns this game",
    )
    is_public = models.BooleanField(
        default=True, help_text="Public games can be hosted by any authenticated user"
    )
    is_example_game = models.BooleanField(
        default=False,
        help_text="Example games can be hosted without authentication",
    )

    def __str__(self) -> str:
        return self.name

    def set_password(self, raw_password: str) -> None:
        """Store the password (plain text for simple game access control)."""
        self.password = raw_password if raw_password else None

    def check_password(self, raw_password: str) -> bool:
        """Check if the provided password matches (plain text comparison)."""
        if not self.password:
            return False
        return self.password == raw_password

    def save(self, *args, **kwargs):
        # Auto-assign game_number when publishing a draft or creating a new published game
        if not self.is_draft and not self.game_number:
            max_num = (
                Game.objects.filter(game_number__isnull=False).aggregate(
                    max=models.Max("game_number")
                )["max"]
                or 0
            )
            self.game_number = max_num + 1

        # Auto-compute name from game_number and subtitle
        if self.is_draft:
            self.name = f"Draft: {self.subtitle or 'Untitled'}"
        elif self.game_number:
            if self.subtitle:
                self.name = f"Game {self.game_number}: {self.subtitle}"
            else:
                self.name = f"Game {self.game_number}"

        super().save(*args, **kwargs)

    class Meta:
        ordering = ["-created_at"]


class Category(models.Model):
    games = models.ManyToManyField(Game, related_name="categories", blank=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)

    def __str__(self) -> str:
        return f"{self.name}"


class QuestionType(models.Model):
    name = models.CharField(
        max_length=255
    )  # e.g., "Multiple Choice", "Ranking", "Matching"
    description = models.TextField(blank=True, null=True)

    def __str__(self) -> str:
        return self.name


class QuestionRound(models.Model):
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    round_number = models.IntegerField(default=1)

    class Meta:
        ordering = ["round_number"]

    def __str__(self) -> str:
        return self.name


class Question(models.Model):
    game = models.ForeignKey(
        Game, on_delete=models.CASCADE, related_name="questions", null=True, blank=True
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name="questions",
        blank=True,
        null=True,
    )

    text = models.TextField()
    answer_bank = models.TextField(blank=True, null=True)
    editorial_metadata = models.JSONField(default=dict, blank=True, editable=False)

    question_type = models.ForeignKey(
        QuestionType, on_delete=models.CASCADE, related_name="questions"
    )

    question_image_url = CloudFrontURLField(blank=True, null=True)
    answer_image_url = CloudFrontURLField(blank=True, null=True)

    question_image = S3ImageField(blank=True, null=True)
    answer_image = S3ImageField(blank=True, null=True)

    # Video fields
    question_video_url = CloudFrontURLField(blank=True, null=True)
    answer_video_url = CloudFrontURLField(blank=True, null=True)

    question_video = S3VideoField(blank=True, null=True)
    answer_video = S3VideoField(blank=True, null=True)

    question_number = models.IntegerField(
        null=True, blank=True, help_text="Leave empty for questions in the bank."
    )  # Sequential question number for the entire game

    created_at = models.DateTimeField(auto_now_add=True)

    total_points = models.PositiveIntegerField(
        default=1
    )  # Total points for the question
    game_round = models.ForeignKey(
        QuestionRound,
        on_delete=models.CASCADE,
        related_name="questions",
        null=True,
        blank=True,
    )

    class Meta:
        unique_together = ["game", "question_number"]
        ordering = ["game", "question_number"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        game__isnull=True,
                        question_number__isnull=True,
                        game_round__isnull=True,
                    )
                    | models.Q(
                        game__isnull=False,
                        question_number__isnull=False,
                        question_number__gt=0,
                    )
                ),
                name="question_valid_assignment",
            ),
        ]

    def clean(self):
        super().clean()
        from .question_bank import validate_lineup_change

        validate_lineup_change(self)

    def __str__(self) -> str:
        label = f"Q{self.question_number}" if self.game_id else "Bank"
        return f"{label}: {self.text}"


class Answer(models.Model):
    question = models.ForeignKey(
        Question, on_delete=models.CASCADE, related_name="answers"
    )
    text = models.TextField(blank=True, null=True)

    # These fields are mainly relevant for ranking questions
    display_order = models.PositiveIntegerField(null=True, blank=True)
    correct_rank = models.PositiveIntegerField(null=True, blank=True)

    # Points field is general for all question types
    points = models.PositiveIntegerField(default=1)

    # New fields for answer details:
    answer_text = models.CharField(max_length=255, blank=True, null=True)
    editorial_metadata = models.JSONField(default=dict, blank=True, editable=False)

    question_image_url = CloudFrontURLField(blank=True, null=True)
    answer_image_url = CloudFrontURLField(blank=True, null=True)

    question_image = S3ImageField(blank=True, null=True)
    answer_image = S3ImageField(blank=True, null=True)

    # Video fields
    question_video_url = CloudFrontURLField(blank=True, null=True)
    answer_video_url = CloudFrontURLField(blank=True, null=True)

    question_video = S3VideoField(blank=True, null=True)
    answer_video = S3VideoField(blank=True, null=True)

    def __str__(self) -> str:
        return self.text if self.text else f"Answer for {self.question}"

    class Meta:
        ordering = ["display_order", "id"]

    def save(self, *args, **kwargs):
        # If display_order is not set, set it based on the highest existing order + 1
        if self.display_order is None:
            max_order = (
                Answer.objects.filter(question=self.question).aggregate(
                    max_order=models.Max("display_order")
                )["max_order"]
                or 0
            )
            self.display_order = max_order + 1

        super().save(*args, **kwargs)


class AIDraft(models.Model):
    """Private inbox item; never part of the content fixture."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    bundle_digest = models.CharField(max_length=64)
    payload = models.JSONField()
    # Private staging-time comparison, retained on the approval receipt.
    variant_origin = models.JSONField(null=True, editable=False)
    player_image = models.BinaryField(null=True)
    reveal_image = models.BinaryField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revision = models.PositiveIntegerField(default=0)
    approved_at = models.DateTimeField(null=True)
    approved_question = models.ForeignKey(
        Question, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "bundle_digest"), name="ai_draft_owner_bundle_unique"
            )
        ]


# ANALYTICS MODELS
class GameResult(models.Model):
    game_date = models.DateField()
    players = models.CharField(max_length=300)
    place = models.IntegerField()
    winner = models.BooleanField()
    Round_1 = models.IntegerField()
    Round_2 = models.IntegerField()
    Final = models.IntegerField()
    Total = models.IntegerField()
    pct_rd1 = models.FloatField()
    pct_rd2 = models.FloatField()
    pct_final = models.FloatField()
    pct_total = models.FloatField()
    normalized_total = models.FloatField()
    zscore_total = models.FloatField()

    class Meta:
        unique_together = ["game_date", "players"]


class PlayerStats(models.Model):
    player = models.CharField(max_length=100)
    avg_final_place = models.FloatField()
    total_wins = models.IntegerField()
    avg_zscore_total_points = models.FloatField()
    avg_total_points = models.FloatField()
    avg_pct_total_points = models.FloatField()
    avg_normalized_total_points = models.FloatField()
    avg_pct_rd1_points = models.FloatField()
    avg_pct_rd2_points = models.FloatField()
    avg_pct_final_rd_points = models.FloatField()
    games_played = models.IntegerField()


# SESSION MODELS - Live multiplayer game sessions


class GameSession(models.Model):
    """A live game session where teams compete"""

    class Status(models.TextChoices):
        LOBBY = "lobby", "Waiting for Teams"
        PLAYING = "playing", "Game in Progress"
        PAUSED = "paused", "Paused (Admin Disconnected)"
        SCORING = "scoring", "Scoring Round"
        REVIEWING = "reviewing", "Reviewing Answers"
        LEADERBOARD = "leaderboard", "Showing Leaderboard"
        COMPLETED = "completed", "Game Completed"

    code = models.CharField(max_length=6, unique=True, db_index=True)
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="sessions")
    admin_name = models.CharField(max_length=100)
    admin_token = models.CharField(
        max_length=64, unique=True, default=secrets.token_urlsafe
    )
    host_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hosted_sessions",
        help_text="User who created/hosts this session",
    )

    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.LOBBY
    )
    status_before_pause = models.CharField(
        max_length=20, null=True, blank=True
    )  # For resume after disconnect

    current_question = models.ForeignKey(
        Question, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    current_round = models.ForeignKey(
        QuestionRound,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    max_teams = models.PositiveIntegerField(default=16)
    allow_late_joins = models.BooleanField(default=True)
    allow_team_navigation = models.BooleanField(
        default=False, help_text="Allow teams to navigate between questions in a round"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    admin_last_seen = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.code} - {self.game.name}"

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = self._generate_unique_code()
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_unique_code():
        """Generate a unique 6-character session code"""
        while True:
            code = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
            if not GameSession.objects.filter(code=code).exists():
                return code

    def pause(self):
        """Pause session (admin disconnect)."""
        if self.status not in [self.Status.COMPLETED, self.Status.PAUSED]:
            self.status_before_pause = self.status
            self.status = self.Status.PAUSED
            self.save()

    def resume(self):
        """Resume session (admin reconnect)."""
        if self.status == self.Status.PAUSED and self.status_before_pause:
            self.status = self.status_before_pause
            self.status_before_pause = None
            self.save()


class SessionTeam(models.Model):
    """A team participating in a game session"""

    session = models.ForeignKey(
        GameSession, on_delete=models.CASCADE, related_name="teams", db_index=True
    )
    name = models.CharField(max_length=100)
    token = models.CharField(max_length=64, unique=True, default=secrets.token_urlsafe)
    score = models.IntegerField(default=0)

    joined_at = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)
    joined_late = models.BooleanField(
        default=False
    )  # True if joined after game started

    class Meta:
        unique_together = ["session", "name"]
        ordering = ["-score", "joined_at"]

    def __str__(self) -> str:
        return f"{self.name} ({self.session.code})"


class SessionRound(models.Model):
    """Tracks round state within a session"""

    class Status(models.TextChoices):
        PENDING = "pending", "Not Started"
        ACTIVE = "active", "In Progress"
        LOCKED = "locked", "Answers Locked"
        SCORED = "scored", "Scoring Complete"

    session = models.ForeignKey(
        GameSession, on_delete=models.CASCADE, related_name="session_rounds"
    )
    round = models.ForeignKey(QuestionRound, on_delete=models.CASCADE)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )

    started_at = models.DateTimeField(null=True, blank=True)
    locked_at = models.DateTimeField(null=True, blank=True)
    scored_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ["session", "round"]
        ordering = ["round__round_number"]

    def __str__(self) -> str:
        return f"{self.session.code} - {self.round.name}"


class TeamAnswer(models.Model):
    """A team's answer to a question (or a specific part of a multi-part question)"""

    team = models.ForeignKey(
        SessionTeam, on_delete=models.CASCADE, related_name="answers", db_index=True
    )
    question = models.ForeignKey(Question, on_delete=models.CASCADE, db_index=True)
    session_round = models.ForeignKey(
        SessionRound, on_delete=models.CASCADE, related_name="answers", db_index=True
    )

    # Link to specific answer/part (null for single-answer questions or initial submission)
    answer_part = models.ForeignKey(
        Answer,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="team_answers",
    )

    answer_text = models.TextField(blank=True, default="")
    is_locked = models.BooleanField(default=False)

    # Scoring: null means not yet scored, value is admin-assigned points
    points_awarded = models.IntegerField(null=True, blank=True)
    scored_at = models.DateTimeField(null=True, blank=True)

    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Allow multiple TeamAnswers per team per question (one per part)
        unique_together = ["team", "question", "answer_part"]
        indexes = [
            models.Index(fields=["session_round", "team"]),
            models.Index(fields=["team", "question"]),
        ]

    def __str__(self) -> str:
        part_str = (
            f" (Part {self.answer_part.display_order})" if self.answer_part else ""
        )
        return f"{self.team.name} - Q{self.question.question_number}{part_str}"
