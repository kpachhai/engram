"""Tests for engram.logging - structlog configuration writing only to stderr."""

from __future__ import annotations

import io
import json
import logging as stdlib_logging
import sys

import pytest
import structlog

from engram import logging as engram_logging


@pytest.fixture(autouse=True)
def _reset_structlog_state():
    """Reset structlog and stdlib logging state between tests to avoid bleed."""
    yield
    structlog.reset_defaults()
    root = stdlib_logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stdlib_logging.getLogger("engram").setLevel(stdlib_logging.NOTSET)


def test_logs_go_to_stderr_not_stdout(capsys):
    engram_logging.configure_logging(level="INFO", log_format="text")
    log = engram_logging.get_logger("test")
    log.info("hello_event", thing="world")

    captured = capsys.readouterr()
    assert captured.out == "", "MCP stdio reserves stdout; logger must never write there"
    assert "hello_event" in captured.err
    assert "world" in captured.err


def test_secret_keys_are_redacted(capsys):
    engram_logging.configure_logging(level="INFO", log_format="text")
    log = engram_logging.get_logger("test")
    log.info(
        "auth_attempt",
        api_key="sk-leak-1234567890abcdef",
        access_token="tok-2222-leak",
        password="hunter2",
        authorization="Bearer leak-3333",
        regular_field="safe-value",
    )

    captured = capsys.readouterr()
    assert "sk-leak-1234567890abcdef" not in captured.err
    assert "tok-2222-leak" not in captured.err
    assert "hunter2" not in captured.err
    assert "leak-3333" not in captured.err
    assert "<redacted>" in captured.err
    assert "safe-value" in captured.err


def test_json_format_produces_parseable_lines(capsys):
    engram_logging.configure_logging(level="INFO", log_format="json")
    log = engram_logging.get_logger("test")
    log.info("event_name", numeric_field=42, str_field="hello")

    captured = capsys.readouterr()
    assert captured.out == ""
    last_line = captured.err.strip().splitlines()[-1]
    parsed = json.loads(last_line)
    assert parsed["event"] == "event_name"
    assert parsed["numeric_field"] == 42
    assert parsed["str_field"] == "hello"


def test_default_level_is_info_and_filters_debug(capsys, monkeypatch):
    monkeypatch.delenv("ENGRAM_LOG_LEVEL", raising=False)
    monkeypatch.delenv("ENGRAM_LOG_FORMAT", raising=False)
    engram_logging.configure_logging()
    log = engram_logging.get_logger("test")
    log.debug("should_not_appear")
    log.info("should_appear")

    captured = capsys.readouterr()
    assert "should_appear" in captured.err
    assert "should_not_appear" not in captured.err


def test_env_var_overrides_default_level(capsys, monkeypatch):
    monkeypatch.setenv("ENGRAM_LOG_LEVEL", "DEBUG")
    engram_logging.configure_logging()
    log = engram_logging.get_logger("test")
    log.debug("debug_should_appear")

    captured = capsys.readouterr()
    assert "debug_should_appear" in captured.err


def test_env_var_overrides_format(capsys, monkeypatch):
    monkeypatch.setenv("ENGRAM_LOG_FORMAT", "json")
    monkeypatch.setenv("ENGRAM_LOG_LEVEL", "INFO")
    engram_logging.configure_logging()
    log = engram_logging.get_logger("test")
    log.info("via_env")

    captured = capsys.readouterr()
    last_line = captured.err.strip().splitlines()[-1]
    parsed = json.loads(last_line)
    assert parsed["event"] == "via_env"


def test_explicit_kwargs_override_env(capsys, monkeypatch):
    monkeypatch.setenv("ENGRAM_LOG_LEVEL", "DEBUG")
    engram_logging.configure_logging(level="WARNING", log_format="text")
    log = engram_logging.get_logger("test")
    log.info("info_should_be_filtered")
    log.warning("warning_should_appear")

    captured = capsys.readouterr()
    assert "info_should_be_filtered" not in captured.err
    assert "warning_should_appear" in captured.err


def test_get_logger_works_without_configure(capsys):
    """Calling get_logger before configure_logging must not crash; default to INFO/text."""
    log = engram_logging.get_logger("test")
    # Calling info() pre-configure should not raise.
    log.info("pre_configure_event")
    # Caller is responsible for stream destination if they bypass configure.
    sys.stderr.flush()


def _last_json(err: str) -> dict[str, object]:
    parsed: dict[str, object] = json.loads(err.strip().splitlines()[-1])
    return parsed


def test_stdlib_engram_logger_is_redacted_and_rendered_as_json(capsys):
    engram_logging.configure_logging(level="INFO", log_format="json")
    stdlib_logging.getLogger("engram.x").info(
        "capture_failed", extra={"api_key": "sk-leak-1", "vault": "v"}
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    parsed = _last_json(captured.err)
    assert parsed["event"] == "capture_failed"
    assert parsed["api_key"] == "<redacted>"
    assert parsed["vault"] == "v"
    assert parsed["level"] == "info"
    assert parsed["logger"] == "engram.x"
    assert "sk-leak-1" not in captured.err


def test_stdlib_text_format_redacts_too(capsys):
    engram_logging.configure_logging(level="INFO", log_format="text")
    stdlib_logging.getLogger("engram.x").info("auth_attempt", extra={"access_token": "tok-leak-2"})
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "tok-leak-2" not in captured.err
    assert "<redacted>" in captured.err
    assert "auth_attempt" in captured.err


def test_stdlib_level_follows_configured_level(capsys):
    engram_logging.configure_logging(level="WARNING", log_format="text")
    log = stdlib_logging.getLogger("engram.x")
    log.info("info_filtered")
    log.warning("warning_shown")
    err = capsys.readouterr().err
    assert "info_filtered" not in err
    assert "warning_shown" in err


def test_configuring_twice_does_not_duplicate_lines(capsys):
    engram_logging.configure_logging(level="INFO", log_format="text")
    engram_logging.configure_logging(level="INFO", log_format="text")
    stdlib_logging.getLogger("engram.x").info("once_only")
    assert capsys.readouterr().err.count("once_only") == 1


def test_third_party_info_stays_silent(capsys):
    engram_logging.configure_logging(level="INFO", log_format="text")
    stdlib_logging.getLogger("httpx").info("third_party_noise")
    stdlib_logging.getLogger("httpx").warning("third_party_warning")
    err = capsys.readouterr().err
    assert "third_party_noise" not in err
    assert "third_party_warning" in err


def test_stdlib_exception_is_rendered(capsys):
    engram_logging.configure_logging(level="INFO", log_format="json")
    try:
        1 / 0  # noqa: B018 - raises on purpose
    except ZeroDivisionError:
        stdlib_logging.getLogger("engram.x").exception("boom")
    parsed = _last_json(capsys.readouterr().err)
    assert parsed["event"] == "boom"
    assert "ZeroDivisionError" in str(parsed["exception"])


def test_another_handlers_formatter_attrs_do_not_leak_into_the_json_line():
    """A plain Formatter earlier in the chain sets ``message`` and ``asctime`` on the record."""
    plain_out, json_out = io.StringIO(), io.StringIO()
    plain = stdlib_logging.StreamHandler(plain_out)
    plain.setFormatter(stdlib_logging.Formatter("%(asctime)s %(message)s"))
    rendered = stdlib_logging.StreamHandler(json_out)
    rendered.setFormatter(engram_logging.stdlib_formatter("json"))
    logger = stdlib_logging.getLogger("engram.test_formatter_attrs")
    logger.propagate = False
    logger.setLevel(stdlib_logging.INFO)
    logger.addHandler(plain)
    logger.addHandler(rendered)
    try:
        logger.info("hello", extra={"vault": "primary"})
    finally:
        logger.removeHandler(plain)
        logger.removeHandler(rendered)
    assert "hello" in plain_out.getvalue()
    parsed = json.loads(json_out.getvalue().strip())
    assert parsed["event"] == "hello"
    assert parsed["vault"] == "primary"
    assert "message" not in parsed
    assert "asctime" not in parsed
