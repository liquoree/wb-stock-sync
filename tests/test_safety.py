import io
import json
import logging
from urllib.parse import quote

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
