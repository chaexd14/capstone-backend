import re

from rest_framework import serializers

PHONE_DIGITS_ONLY_PATTERN = re.compile(r"^\d+$")
MIN_PHONE_DIGITS = 11
MAX_PHONE_DIGITS = 15


def validate_phone_number(value: str, *, required: bool = False) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        if required:
            raise serializers.ValidationError(
                "Phone number is required (for example, 09171234567)."
            )
        return ""
    if not PHONE_DIGITS_ONLY_PATTERN.match(cleaned):
        raise serializers.ValidationError(
            "Phone number must contain numbers only (no spaces, dashes, or symbols)."
        )
    if len(cleaned) < MIN_PHONE_DIGITS:
        raise serializers.ValidationError(
            f"Phone number must be at least {MIN_PHONE_DIGITS} digits (for example, 09171234567)."
        )
    if len(cleaned) > MAX_PHONE_DIGITS:
        raise serializers.ValidationError(
            f"Phone number cannot exceed {MAX_PHONE_DIGITS} digits."
        )
    return cleaned
