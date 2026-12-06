"""Redaction of secret-shaped strings."""

from __future__ import annotations

import pytest

from engram.harvest import redact

FILLER = "A" * 30


@pytest.mark.parametrize(
    ("secret", "kind"),
    [
        (f"sk-ant-{FILLER}", "anthropic"),
        (f"sk-{FILLER}", "openai"),
        (f"ghp_{FILLER}", "github"),
        (f"github_pat_{FILLER}", "github"),
        ("AKIA" + "B" * 16, "aws"),
        ("xoxb-" + "1" * 12, "slack"),
        (f"eyJ{'a' * 12}.{'b' * 12}.{'c' * 12}", "jwt"),
    ],
)
def test_each_token_kind_is_redacted(secret: str, kind: str) -> None:
    text, kinds = redact(f"before {secret} after")
    assert text == f"before [REDACTED:{kind}] after"
    assert kinds == [kind]


def test_private_key_block_is_redacted_across_lines() -> None:
    block = (
        "-----BEGIN RSA PRIVATE KEY-----\nAAAA\nBBBB\n"  # pii-allow: synthetic redaction fixture
        "-----END RSA PRIVATE KEY-----"
    )
    text, kinds = redact(f"key:\n{block}\ndone")
    assert text == "key:\n[REDACTED:private-key]\ndone"
    assert kinds == ["private-key"]


def test_multiple_kinds_listed_once_in_first_seen_order() -> None:
    text, kinds = redact(f"a AKIA{'B' * 16} b sk-ant-{FILLER} c AKIA{'C' * 16} d ghp_{FILLER}")
    assert kinds == ["aws", "anthropic", "github"]
    assert text.count("[REDACTED:aws]") == 2
    assert "AKIA" not in text


def test_clean_text_is_unchanged() -> None:
    original = "Nothing secret here; token budget is a concept."
    assert redact(original) == (original, [])


def test_assignment_keeps_key_name_and_redacts_value() -> None:
    text, kinds = redact("set api_key=supersecretvalue now")
    assert text == "set api_key=[REDACTED:assignment] now"
    assert kinds == ["assignment"]


def test_assignment_with_colon_and_other_names() -> None:
    text, kinds = redact("password: hunter2hunter2")
    assert text == "password: [REDACTED:assignment]"
    assert kinds == ["assignment"]


def test_short_assignment_value_is_left_alone() -> None:
    assert redact("token=short") == ("token=short", [])


def test_assignment_whose_value_is_a_known_key_gets_one_marker() -> None:
    text, kinds = redact(f"api_key = sk-{FILLER}")
    assert text.count("[REDACTED:") == 1
    assert "sk-" not in text
    assert kinds == ["openai"]


# Realistic-shaped synthetic bodies: hyphens and underscores where the
# pattern's character class allows them.
SHAPED_SECRETS = [
    ("sk-ant-api03-" + "Ab_" * 10, "anthropic"),
    ("sk-proj-" + "Ab_-" * 8, "openai"),
    ("sk-svcacct-" + "Zz9_" * 8, "openai"),
    ("sk-admin-" + "Zz9-" * 8, "openai"),
    ("github_pat_" + "Ab_9" * 10, "github"),
    ("ghs_" + "a1" * 16, "github"),
    ("xoxb-123-456-abcdef", "slack"),  # pii-allow: synthetic redaction fixture
    ("eyJ" + "a-_" * 5 + "." + "b-_" * 5 + "." + "c-_" * 5, "jwt"),
    # Mixed case and digits where the class allows them.
    ("sk-" + "aB3" * 8, "openai"),
    ("ghp_" + "aZ09" * 8, "github"),
    ("AKIA" + "Z9Y8X7W6V5U4T3S2", "aws"),
]


@pytest.mark.parametrize(("secret", "kind"), SHAPED_SECRETS)
def test_realistic_shaped_tokens_are_redacted_whole(secret: str, kind: str) -> None:
    text, kinds = redact(f"x {secret} y")
    assert text == f"x [REDACTED:{kind}] y"
    assert kinds == [kind]


@pytest.mark.parametrize(
    "near_miss",
    [
        "sk-ant-" + "A" * 19,
        "sk-" + "A" * 19,
        "sk-proj-" + "A" * 19,
        "ghp_" + "A" * 29,
        "github_pat_" + "A" * 29,
        "AKIA" + "B" * 15,
        "xoxb-" + "1" * 9,
        "eyJ" + "a" * 9 + "." + "b" * 10 + "." + "c" * 10,
        "eyJ" + "a" * 10 + "." + "b" * 9 + "." + "c" * 10,
        "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 9,
        "password=short12",
    ],
)
def test_just_below_minimum_length_is_not_redacted(near_miss: str) -> None:
    assert redact(near_miss) == (near_miss, [])


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("API_KEY=supersecretvalue", "API_KEY=[REDACTED:assignment]"),
        ("Password: supersecretvalue", "Password: [REDACTED:assignment]"),
        ("secret=supersecretvalue", "secret=[REDACTED:assignment]"),
        ("token=supersecretvalue", "token=[REDACTED:assignment]"),
        ("passwd=supersecretvalue", "passwd=[REDACTED:assignment]"),
        ("api-key=supersecretvalue", "api-key=[REDACTED:assignment]"),
        ("apikey=supersecretvalue", "apikey=[REDACTED:assignment]"),
        ("DB_PASSWORD=supersecretvalue", "DB_PASSWORD=[REDACTED:assignment]"),
        ("GITHUB_TOKEN=supersecretvalue", "GITHUB_TOKEN=[REDACTED:assignment]"),
        ("my_token=supersecretvalue", "my_token=[REDACTED:assignment]"),
        ('"token": "supersecretvalue"', '"token": "[REDACTED:assignment]"'),
        ("'secret' = 'supersecretvalue'", "'secret' = '[REDACTED:assignment]'"),
    ],
)
def test_assignment_shapes_redact_the_value_and_keep_the_key(line: str, expected: str) -> None:
    assert redact(line) == (expected, ["assignment"])


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('{"token": "abcdefgh12"}', '{"token": "[REDACTED:assignment]"}'),
        ("password = 'abcdefgh12'", "password = '[REDACTED:assignment]'"),
        ('secret: "abcdefgh"', 'secret: "[REDACTED:assignment]"'),
        ('password: "correct horse battery"', 'password: "[REDACTED:assignment]"'),
        ("""token: "it's-a-secret" ok""", 'token: "[REDACTED:assignment]" ok'),
        ("token=abcdefgh12 rest", "token=[REDACTED:assignment] rest"),
        # A backslash-escaped quote is part of the value, not its end.
        ('"password": "ab\\"cdefghijkl"', '"password": "[REDACTED:assignment]"'),
        ('"password": "abcdefgh\\"ijk"', '"password": "[REDACTED:assignment]"'),
    ],
)
def test_quoted_value_keeps_its_closing_quote_and_unquoted_keeps_the_run(
    line: str, expected: str
) -> None:
    assert redact(line) == (expected, ["assignment"])


@pytest.mark.parametrize("line", ['"token": "short12"', "secret = 'short12'", 'token: ""'])
def test_quoted_value_shorter_than_eight_is_left_alone(line: str) -> None:
    assert redact(line) == (line, [])


def test_unterminated_quoted_value_runs_to_the_end_of_its_line() -> None:
    text, kinds = redact('"token": "abcdefgh12 tail\nnext line')
    assert text == '"token": "[REDACTED:assignment]\nnext line'
    assert kinds == ["assignment"]


def test_quoted_assignment_whose_value_is_a_known_key_gets_one_marker() -> None:
    text, kinds = redact(f'"api_key": "sk-{FILLER}"')
    assert text == '"api_key": "[REDACTED:openai]"'
    assert kinds == ["openai"]


def test_key_name_as_the_tail_of_a_word_is_not_an_assignment() -> None:
    # "mytoken" has an alphanumeric before "token": the lookbehind rejects it.
    assert redact("mytoken=supersecretvalue") == ("mytoken=supersecretvalue", [])


def test_key_name_as_word_prefix_without_separator_is_not_an_assignment() -> None:
    # "tokenizer" is not followed by a separator, so the pattern never matches.
    assert redact("tokenizer = 12345678") == ("tokenizer = 12345678", [])


@pytest.mark.parametrize("label", ["RSA ", "EC ", "OPENSSH ", ""])
def test_private_key_header_variants(label: str) -> None:
    block = f"-----BEGIN {label}PRIVATE KEY-----\nAAAA\n-----END {label}PRIVATE KEY-----"
    assert redact(block) == ("[REDACTED:private-key]", ["private-key"])


def test_token_inside_private_key_block_gives_one_marker() -> None:
    block = (
        "-----BEGIN PRIVATE KEY-----\n"  # pii-allow: synthetic redaction fixture
        f"AKIA{'B' * 16}\nsk-{FILLER}\n-----END PRIVATE KEY-----"
    )
    assert redact(block) == ("[REDACTED:private-key]", ["private-key"])


def test_unterminated_private_key_block_is_redacted_to_the_end() -> None:
    header = "-----BEGIN OPENSSH PRIVATE KEY-----"  # pii-allow: synthetic redaction fixture
    text, kinds = redact(f"notes\n{header}\nAAAA\nBBBB")
    assert text == "notes\n[REDACTED:private-key]"
    assert kinds == ["private-key"]


def test_assignment_swallowing_an_aws_marker_lists_assignment_then_aws() -> None:
    # Regression: this input used to raise ValueError. Kinds are ordered by
    # first match position in the input: assignment at 0, the aws key at 11.
    text, kinds = redact("password=xxAKIA" + "B" * 16)
    assert text == "password=[REDACTED:assignment]"
    assert "AKIA" not in text
    assert kinds == ["assignment", "aws"]


def test_key_name_glued_to_a_token_lists_the_token_then_assignment() -> None:
    # "token" sits right after the aws key, so in the input the assignment
    # lookbehind fails; it matches only once the key became a marker, and a
    # kind with no match in the input sorts last.
    text, kinds = redact("AKIA" + "B" * 16 + "token=supersecretvalue")
    assert text == "[REDACTED:aws]token=[REDACTED:assignment]"
    assert kinds == ["aws", "assignment"]


def test_kinds_ordered_by_input_position_not_pattern_order() -> None:
    _, kinds = redact(f"AKIA{'B' * 16} then sk-{FILLER}")
    assert kinds == ["aws", "openai"]


def test_user_written_marker_text_does_not_affect_order() -> None:
    # A literal aws marker opens the text, but the first real aws key comes
    # after the openai key, so openai is listed first.
    _, kinds = redact(f"[REDACTED:aws] sk-{FILLER} AKIA{'B' * 16}")
    assert kinds == ["openai", "aws"]


# A JSON object printed inside another JSON string has its quotes escaped.
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            '{\\"password\\": \\"supersecretvalue\\"}',
            '{\\"password\\": \\"[REDACTED:assignment]\\"}',
        ),
        (
            '{\\"api_key\\":\\"abcdefgh12\\", \\"user\\": \\"x\\"}',
            '{\\"api_key\\":\\"[REDACTED:assignment]\\", \\"user\\": \\"x\\"}',
        ),
        ("{\\'token\\': \\'abcdefgh12\\'}", "{\\'token\\': \\'[REDACTED:assignment]\\'}"),
    ],
)
def test_backslash_escaped_json_assignments_are_redacted(line: str, expected: str) -> None:
    assert redact(line) == (expected, ["assignment"])


def test_backslash_escaped_value_shorter_than_eight_is_left_alone() -> None:
    line = '{\\"token\\": \\"short12\\"}'
    assert redact(line) == (line, [])


def test_an_unquoted_value_opening_with_a_backslash_is_still_redacted() -> None:
    assert redact("password=\\\\host\\share1") == ("password=[REDACTED:assignment]", ["assignment"])


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Authorization: Bearer abc.def-ghi_123", "Authorization: Bearer [REDACTED:authorization]"),
        ("authorization: bearer abc.def-ghi_123", "authorization: bearer [REDACTED:authorization]"),
        (
            "Authorization: Basic dXNlcjpwYXNzd29yZA==",
            "Authorization: Basic [REDACTED:authorization]",
        ),
        (
            "curl -H 'Authorization: Bearer abcdefgh12345' https://example.test",
            "curl -H 'Authorization: Bearer [REDACTED:authorization]' https://example.test",
        ),
        (
            '{"Authorization": "Bearer abcdefgh12345"}',
            '{"Authorization": "Bearer [REDACTED:authorization]"}',
        ),
        (
            '{\\"authorization\\": \\"Basic dXNlcjpwYXNz\\"}',
            '{\\"authorization\\": \\"Basic [REDACTED:authorization]\\"}',
        ),
        (
            "Proxy-Authorization: Basic dXNlcjpwYXNz",
            "Proxy-Authorization: Basic [REDACTED:authorization]",
        ),
    ],
)
def test_authorization_header_credentials_are_redacted(line: str, expected: str) -> None:
    assert redact(line) == (expected, ["authorization"])


@pytest.mark.parametrize(
    "prose",
    [
        "Send a Bearer token in the request header.",
        "The bearer of the key signs the release.",
        "Basic auth is off; use a Bearer scheme instead.",
    ],
)
def test_bearer_in_prose_without_a_header_is_left_alone(prose: str) -> None:
    assert redact(prose) == (prose, [])
