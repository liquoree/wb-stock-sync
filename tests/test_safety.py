import io
import json
import logging
from urllib.parse import quote

import pytest

from wb_stock_sync.safety import MASK, RedactingFormatter, Redactor


def test_recursive_secrets_and_encoded_echo() -> None:
    token = "fixture/with+special?chars"
    original = {
        "Authorization": "Bearer hidden",
        "nested": [
            {"set-cookie": "session=hidden", "api_key": "hidden", "refreshToken": "hidden"},
            {"echo": token, "encoded": quote(token, safe=""), "count": 0},
        ],
    }
    output = Redactor(token).json(original)
    assert "hidden" not in output and token not in output and quote(token, safe="") not in output
    assert json.loads(output)["nested"][1]["count"] == 0
    assert original["Authorization"] == "Bearer hidden"


def test_text_and_exception_are_redacted() -> None:
    redactor = Redactor("fixture-secret")
    for value in (
        "Authorization: Bearer hidden\nCookie: sid=other",
        'WB_TOKEN="hidden" password=other api-key=third',
        "request failed: fixture-secret",
        '{"Authorization": "Bearer hidden", "Cookie": "other"}',
        "Authorization=Bearer hidden",
        "client_secret_key=hidden",
    ):
        output = redactor.text(value)
        assert all(
            secret not in output for secret in ("hidden", "other", "third", "fixture-secret")
        )
        assert MASK in output
    assert "fixture-secret" not in str(redactor.clean(ValueError("fixture-secret")))


def test_logging_args_and_traceback_are_cleaned() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter(Redactor("fixture-secret")))
    logger = logging.Logger("test-redaction")
    logger.addHandler(handler)
    try:
        raise RuntimeError("fixture-secret")
    except RuntimeError:
        logger.exception("request %s", "fixture-secret")
    assert "fixture-secret" not in stream.getvalue()
    assert MASK in stream.getvalue()


@pytest.mark.parametrize("secret", ['fixture"tail', "fixture\\tail", "fixture\ttail"])
def test_json_escaped_known_secret_is_removed(secret: str) -> None:
    redactor = Redactor(secret)
    payload = json.dumps({"echo": secret, "status": 200})
    assert json.loads(redactor.text(payload)) == {"echo": MASK, "status": 200}
    assert secret not in redactor.text("response=" + payload)
    assert json.dumps(secret)[1:-1] not in redactor.text("response=" + payload)


def test_json_unknown_secret_with_escape_preserves_other_fields() -> None:
    payload = '{"token":"prefix\\"suffix-secret", "status":200, "duration":1}'
    cleaned = json.loads(Redactor().text(payload))
    assert cleaned == {"token": MASK, "status": 200, "duration": 1}
    assert "suffix-secret" not in Redactor().text("response=" + payload)


def test_json_header_cleaning_preserves_diagnostics() -> None:
    payload = '{"Authorization":"Bearer fixture", "status":200,"duration":1}'
    assert json.loads(Redactor().text(payload)) == {
        "Authorization": MASK,
        "status": 200,
        "duration": 1,
    }


def test_header_pair_sequences_are_redacted() -> None:
    headers = [("Cookie", "sid=fixture-cookie"), ("Content-Type", "application/json")]
    assert json.loads(Redactor().json(headers)) == [
        ["Cookie", MASK],
        ["Content-Type", "application/json"],
    ]
    assert Redactor().clean({"header": ("Authorization", "Bearer fixture")}) == {
        "header": ["Authorization", MASK]
    }


@pytest.mark.parametrize("secret", ['["fixture-secret"]', '{"echo": 123}', '"fixture-secret"'])
def test_known_json_shaped_secret_cannot_bypass_redaction(secret: str) -> None:
    redactor = Redactor(secret)
    assert redactor.text(secret) == MASK
    assert secret not in redactor.json(json.loads(secret))
    assert secret not in redactor.text("response=" + secret)


@pytest.mark.parametrize(
    "secret,value",
    [
        ("12345", 12345),
        ("234", 12345),
        ("false", False),
        ("null", None),
        ('["fixture"]', ["fixture"]),
    ],
)
def test_json_redaction_preserves_valid_serialization(secret: str, value: object) -> None:
    output = Redactor(secret).json({"value": value, "status": "safe"})
    report = json.loads(output)
    assert report["status"] == "safe" and secret not in output
