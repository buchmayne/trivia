"""Strict, local-only v2 bundle reader. No extraction, network or database I/O."""

import json
import os
import re
import stat
import unicodedata
import zipfile
import zlib
from io import BytesIO
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from PIL import Image, ImageOps

VERSION = 2
MAX_JSON = 16_384
MAX_IMAGE = 4 * 1024 * 1024
MAX_ZIP = 2 * MAX_IMAGE + 64 * 1024
MAX_PIXELS = 12_000_000
MAX_DIMENSION = 6000
SIDES = ("player", "reveal")
FORMATS = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}
IMAGE_NAME = re.compile(r"(player|reveal)\.(png|jpg|jpeg|webp)")
VISUAL_KINDS = ("generated_illustration", "chart", "existing_photo", "screenshot")
MAP_CATEGORY = "Guess the Data"
MAP_TYPE = "Multiple Open Ended"
MAP_TEXT = "Identify the data being shown on the map (5 Points)."


def object_keys(value, path, required, optional=()):
    if (
        not isinstance(value, dict)
        or not set(required) <= value.keys()
        or (value.keys() - {*required, *optional})
    ):
        raise ValidationError(f"{path} has missing or unexpected fields.")


def plain_text(value, path, limit):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or "<" in value
        or ">" in value
        or any(
            unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t\r" for c in value
        )
    ):
        raise ValidationError(f"{path} must be plain text (1–{limit} characters).")
    return value.strip()


def integer(value, path, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValidationError(f"{path} must be an integer from {low} to {high}.")


def source_url(value, path):
    url = plain_text(value, path, 500)
    try:
        URLValidator(schemes=["http", "https"])(url)
        if urlsplit(url).username is not None or any(c.isspace() for c in url):
            raise ValueError
    except (ValidationError, ValueError):
        raise ValidationError(f"{path} must be an HTTP(S) URL without credentials.")
    return url


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def reject_constant(_value):
    raise ValueError


def template_type_issue(category, kind):
    if category.casefold() == MAP_CATEGORY.casefold():
        if category != MAP_CATEGORY or kind != MAP_TYPE:
            return f'Use the exact category "{MAP_CATEGORY}" with type "{MAP_TYPE}".'
    elif kind == MAP_TYPE:
        return f'AI Drafts supports "{MAP_TYPE}" only for "{MAP_CATEGORY}".'
    return None


def format_issues(draft):
    """House rules, also checked for legacy drafts already in the inbox."""
    kind = draft["type"]
    issue = template_type_issue(draft["category"], kind)
    if issue:
        return [issue]
    answers = draft["answers"]
    if kind == "Matching" and (
        any(item["points"] != 1 for item in answers)
        or draft["total_points"] != len(answers)
    ):
        return [
            "Matching requires exactly 1 point per item; set total_points to the item count."
        ]
    if kind != MAP_TYPE:
        return []

    issues = []
    if draft["text"] != MAP_TEXT:
        issues.append(f'Use the exact Guess the Data question text: "{MAP_TEXT}"')
    if (
        len(answers) != 1
        or answers[0]["points"] != 5
        or draft["total_points"] != 5
        or draft["answer_bank"]
    ):
        issues.append(
            "Guess the Data needs one 5-point answer, total_points of 5, and no answer bank."
        )
    if any(draft["visuals"].get(side, {}).get("kind") != "chart" for side in SIDES):
        issues.append(
            'Declare both visuals.player and visuals.reveal with kind "chart".'
        )
    return issues


def validate_payload(draft):
    object_keys(
        draft,
        "Draft",
        (
            "version",
            "type",
            "category",
            "text",
            "total_points",
            "difficulty",
            "answers",
        ),
        ("answer_bank", "visuals"),
    )
    integer(draft["version"], "version", VERSION, VERSION)
    if draft["type"] not in ("Standard", "Matching", MAP_TYPE):
        raise ValidationError(
            "Use Standard, Matching, or Multiple Open Ended for Guess the Data. Ranking is not supported."
        )
    category = plain_text(draft["category"], "category", 150)
    # The existing media storage derives a directory component from category.
    if category.replace(" ", "_").replace("'", "") in ("", ".", "..") or any(
        c in category for c in "/\\\r\n\t"
    ):
        raise ValidationError("category must be a name, not a path.")
    draft["category"] = category
    if issue := template_type_issue(category, draft["type"]):
        raise ValidationError(issue)
    draft["text"] = plain_text(draft["text"], "Question", 2000)
    integer(draft["total_points"], "total_points", 1, 100)
    integer(draft["difficulty"], "Question difficulty", 1, 5)

    bank = draft.setdefault("answer_bank", [])
    if not isinstance(bank, list) or len(bank) > 4:
        raise ValidationError("answer_bank must have at most four choices.")
    bank[:] = [plain_text(choice, "Bank choice", 255) for choice in bank]
    if any(any(c in choice for c in ",\r\n") for choice in bank):
        raise ValidationError("Bank choices cannot contain commas or line breaks.")
    answers = draft["answers"]
    count = 4 if draft["type"] == "Matching" else 1
    if not isinstance(answers, list) or len(answers) != count:
        raise ValidationError(f"{draft['type']} needs exactly {count} answer item(s).")
    for i, answer in enumerate(answers, 1):
        path = f"Answer {i}"
        object_keys(
            answer, path, ("answer_text", "points", "difficulty", "citation"), ("text",)
        )
        if "text" in answer or count == 4:
            answer["text"] = plain_text(answer.get("text"), f"{path} clue", 1000)
        answer["answer_text"] = plain_text(answer["answer_text"], f"{path} key", 255)
        integer(answer["points"], f"{path} points", 1, 100)
        integer(answer["difficulty"], f"{path} difficulty", 1, 5)
        citation = answer["citation"]
        object_keys(citation, f"{path} citation", ("publisher", "url", "locator"))
        citation["publisher"] = plain_text(
            citation["publisher"], f"{path} publisher", 160
        )
        citation["locator"] = plain_text(citation["locator"], f"{path} locator", 250)
        citation["url"] = source_url(citation["url"], f"{path} source")
    if draft["type"] == "Standard" and bank:
        raise ValidationError("Standard questions cannot have an answer bank.")
    if count == 4:
        keys = [answer["answer_text"] for answer in answers]
        if (
            len({choice.casefold() for choice in bank}) != 4
            or set(bank) != set(keys)
            or bank == keys
        ):
            raise ValidationError(
                "Matching needs four distinct bank choices, each used once as a key, in a different order from the clues."
            )
        clues = [answer["text"].casefold() for answer in answers]
        if len(set(clues)) != 4 or any(
            key.casefold() in clue for clue, key in zip(clues, keys)
        ):
            raise ValidationError(
                "Use four distinct clues without their corresponding key in the clue text."
            )

    visuals = draft.setdefault("visuals", {})
    object_keys(visuals, "visuals", (), SIDES)
    for side, visual in visuals.items():
        path = f"{side.capitalize()} visual"
        object_keys(visual, path, ("kind",), ("credit", "source_url"))
        if visual["kind"] not in VISUAL_KINDS:
            raise ValidationError(f"{path}: unsupported kind.")
        if "credit" in visual or visual["kind"] == "existing_photo":
            visual["credit"] = plain_text(
                visual.get("credit"), f"{path} credit/rights", 250
            )
        if "source_url" in visual:
            visual["source_url"] = source_url(visual["source_url"], f"{path} source")
    if issues := format_issues(draft):
        raise ValidationError(issues)
    if sum(answer["points"] for answer in answers) != draft["total_points"]:
        raise ValidationError("Answer points must add up to total_points.")
    return draft


def normalize_image(raw, expected, side):
    """Decode fully and re-encode pixels; discard metadata and trailing bytes."""
    try:
        with Image.open(BytesIO(raw), formats=[expected]) as image:
            width, height = image.size
            if max(width, height) > MAX_DIMENSION or width * height > MAX_PIXELS:
                raise ValidationError(
                    f"{side.capitalize()} image exceeds the dimension or pixel limit."
                )
            if getattr(image, "is_animated", False):
                raise ValidationError(f"{side.capitalize()} image must be static.")
            image.verify()
        with Image.open(BytesIO(raw), formats=[expected]) as image:
            oriented = ImageOps.exif_transpose(image)
            mode = (
                "RGBA"
                if "A" in oriented.getbands() or "transparency" in oriented.info
                else "RGB"
            )
            # Start with a fresh image so no metadata is carried to storage.
            clean = Image.new(mode, oriented.size)
            clean.paste(oriented.convert(mode))
            output = BytesIO()
            clean.save(output, "WEBP", lossless=True)
    except (
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
        RuntimeError,
    ) as error:
        raise ValidationError(
            f"{side.capitalize()} image is not a valid static {expected} within limits."
        ) from error
    if output.tell() > MAX_IMAGE:
        raise ValidationError(
            f"{side.capitalize()} image exceeds 4 MiB after normalization."
        )
    return output.getvalue()


def _read_entry(archive, entry):
    with archive.open(entry) as file:
        data = file.read(entry.file_size + 1)
    if len(data) != entry.file_size:
        raise ValidationError("ZIP entry size does not match its contents.")
    return data


def read_bundle(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ZIP:
                raise ValidationError(
                    "Bundle must be a regular ZIP file of at most 8 MiB + 64 KiB."
                )
            with zipfile.ZipFile(file) as archive:
                entries = archive.infolist()
                if not 1 <= len(entries) <= 3:
                    raise ValidationError(
                        "Bundle needs draft.json and at most one player and one reveal image."
                    )
                json_entry = None
                image_entries = {}
                for entry in entries:
                    name = entry.orig_filename
                    if (
                        entry.flag_bits & 1
                        or stat.S_IFMT(entry.external_attr >> 16)
                        not in (0, stat.S_IFREG)
                        or entry.external_attr & 0x10
                        or entry.compress_type
                        not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    ):
                        raise ValidationError(
                            "Use regular, unencrypted ZIP entries (stored or deflated)."
                        )
                    if (
                        name == "draft.json"
                        and json_entry is None
                        and 0 < entry.file_size <= MAX_JSON
                    ):
                        json_entry = entry
                    else:
                        match = IMAGE_NAME.fullmatch(name)
                        if (
                            not match
                            or not 0 < entry.file_size <= MAX_IMAGE
                            or match[1] in image_entries
                        ):
                            raise ValidationError(
                                "Unexpected, duplicate or oversized ZIP entry; use fixed root filenames within limits."
                            )
                        image_entries[match[1]] = (entry, FORMATS[match[2]])
                if json_entry is None:
                    raise ValidationError("Bundle requires draft.json.")
                payload = validate_payload(
                    json.loads(
                        _read_entry(archive, json_entry).decode("utf-8"),
                        object_pairs_hook=unique_object,
                        parse_constant=reject_constant,
                    )
                )
                if image_entries.keys() - payload["visuals"].keys():
                    raise ValidationError(
                        "Every bundled image must have a matching visuals entry."
                    )
                images = {
                    side: normalize_image(_read_entry(archive, entry), expected, side)
                    for side, (entry, expected) in image_entries.items()
                }
    except (
        OSError,
        zipfile.BadZipFile,
        zlib.error,
        EOFError,
        ValueError,
        RecursionError,
        NotImplementedError,
    ) as error:
        raise ValidationError(
            "Cannot read bundle: use a valid ZIP and UTF-8 JSON with no duplicate keys or non-JSON constants."
        ) from error
    return payload, images
