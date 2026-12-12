"""Question assignment rules shared by ordinary admin edits and bank actions."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import Game, Question, QuestionRound


def assignment(question):
    return (question.game_id, question.question_number, question.game_round_id)


def next_question_number(game_id):
    numbers = set(
        Question.objects.filter(game_id=game_id).values_list(
            "question_number", flat=True
        )
    )
    number = 1
    while number in numbers:
        number += 1
    return number


def round_for_number(number):
    round_number = 1 if number <= 10 else 2 if number <= 19 else 3
    try:
        return QuestionRound.objects.get(round_number=round_number)
    except (QuestionRound.DoesNotExist, QuestionRound.MultipleObjectsReturned):
        raise ValidationError(
            f"Configure exactly one round with round number {round_number} before adding this question."
        )


def lineup_is_locked(game):
    return game.has_been_played or game.sessions.exists()


def validate_lineup_change(question, original=None):
    """Also called during ModelForm validation, before any writes occur."""
    if question.game_id is None:
        if question.question_number is not None or question.game_round_id is not None:
            raise ValidationError(
                "Questions in the bank cannot have a number or round."
            )
    elif not isinstance(question.question_number, int) or question.question_number < 1:
        raise ValidationError(
            {"question_number": "Assigned questions need a positive number."}
        )

    if original is None and question.pk:
        original = Question.objects.filter(pk=question.pk).first()
    if original is not None and assignment(original) == assignment(question):
        return
    game_ids = {question.game_id}
    if original is not None:
        game_ids.add(original.game_id)
    for game in Game.objects.filter(pk__in=game_ids - {None}):
        if lineup_is_locked(game):
            raise ValidationError(
                f"The lineup for {game} cannot change because it has been played or has a session."
            )


def _locked_question(question_id):
    # Question's default ordering joins nullable game; do not lock that join.
    question = (
        Question.objects.select_for_update()
        .filter(pk=question_id)
        .order_by("pk")
        .first()
    )
    if question is None:
        raise ValidationError("This question was deleted. Refresh and try again.")
    return question


def save_question(question, *, expected_assignment=None):
    """Save content and assignment together, rejecting stale/occupied placements.

    Lock the question and affected games before rechecking. Game locks also
    serialize competing slot assignments; the unique constraint is the final
    safeguard. Never move media when an assignment changes.
    """
    try:
        with transaction.atomic():
            original = None
            if question.pk:
                original = _locked_question(question.pk)
                if (
                    expected_assignment is not None
                    and assignment(original) != expected_assignment
                ):
                    raise ValidationError(
                        "This question's assignment changed. Refresh and try again."
                    )
            game_ids = {question.game_id}
            if original is not None:
                game_ids.add(original.game_id)
            # Stable lock order for moves involving two games.
            list(
                Game.objects.select_for_update()
                .filter(pk__in=game_ids - {None})
                .order_by("pk")
            )
            question.full_clean()
            question.save()
            if question.category_id and question.game_id:
                question.category.games.add(question.game_id)
            return question
    except IntegrityError as error:
        raise ValidationError(
            "That game slot is no longer available. Refresh and choose an empty slot."
        ) from error


@transaction.atomic
def add_from_bank(question_id, game, number):
    question = _locked_question(question_id)
    if question.game_id is not None:
        raise ValidationError(
            "This question is no longer in the bank. Choose another question."
        )
    question.game = game
    question.question_number = number
    question.game_round = round_for_number(number)
    return save_question(question, expected_assignment=(None, None, None))


@transaction.atomic
def return_to_bank(question_id, *, expected_game_id):
    question = _locked_question(question_id)
    if question.game_id is None or question.game_id != expected_game_id:
        raise ValidationError(
            "This question's assignment changed. Refresh and try again."
        )
    previous = assignment(question)
    question.game = None
    question.question_number = None
    question.game_round = None
    return save_question(question, expected_assignment=previous)
