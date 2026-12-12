"""Integrity checks for the retrieval-evaluation fixtures.

The fixtures decide whether a retrieval change counts as an improvement, so the properties
their labels rely on are asserted here without loading the embedding model. The one
property that needs the model - every ``filtered`` answer lies beyond the global top 10 -
shows up as the ``filtered`` row of ``python -m bench.retrieval_eval`` reading 0.00 while
search filters after ranking.
"""

from __future__ import annotations

import re
from collections import Counter

from bench.retrieval_eval import CorpusRow, load_fixtures

from engram.models.frontmatter import CANONICAL_PREFIXES
from engram.models.mcp import Filter
from engram.storage.facade import parse_prefix_from_content

#: A word is rare when it occurs in this many corpus thoughts or fewer.
RARE_DOCUMENT_FREQUENCY = 3
#: An identifier appears in at most this many corpus thoughts.
MAX_IDENTIFIER_THOUGHTS = 2


def _docs_containing(token: str, corpus: list[CorpusRow]) -> set[str]:
    pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", re.IGNORECASE)
    return {row.key for row in corpus if pattern.search(row.content)}


def _looks_like_identifier(token: str) -> bool:
    """Error codes, flags, config keys, file names, versions and ticket ids, not plain words."""
    return bool(
        re.search(r"[0-9_.]", token)
        or token.startswith("--")
        or re.search(r"[A-Z]{2,}[a-z]|[a-z][A-Z]", token)
        or (token.isupper() and len(token) >= 4)
        or ("-" in token and any(char.isupper() for char in token))
    )


def _has_rare_token(
    query: str, relevant: set[str], corpus: list[CorpusRow], *, covers_all_answers: bool
) -> bool:
    """Whether an identifier-shaped query token is in one or two thoughts, an answer among them."""
    for raw in query.split():
        token = raw.strip("?.,:;()'\"")
        if not token or not _looks_like_identifier(token):
            continue
        found = _docs_containing(token, corpus)
        if not 1 <= len(found) <= MAX_IDENTIFIER_THOUGHTS:
            continue
        if covers_all_answers:
            token_points_at_answers = relevant <= found
        else:
            token_points_at_answers = bool(relevant & found)
        if token_points_at_answers:
            return True
    return False


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _words(text: str) -> set[str]:
    return {_stem(word) for word in re.findall(r"[a-z]{4,}", text.lower())}


def _shared_rare_words(query: str, content: str, document_frequency: Counter[str]) -> set[str]:
    shared = _words(query) & _words(content)
    return {word for word in shared if document_frequency[word] <= RARE_DOCUMENT_FREQUENCY}


def _admits(flt: Filter, row: CorpusRow) -> bool:
    """Mirror of the filter fields the fixtures use, with the same strict date bounds."""
    assert set(flt.model_dump(exclude_none=True)) <= {
        "prefix",
        "tags",
        "created_after",
        "created_before",
    }
    if flt.prefix is not None:
        allowed = [flt.prefix] if isinstance(flt.prefix, str) else flt.prefix
        if parse_prefix_from_content(row.content) not in allowed:
            return False
    if flt.tags and not set(flt.tags) & set(row.tags):
        return False
    if flt.created_after is not None and not row.created_at > flt.created_after:
        return False
    return flt.created_before is None or row.created_at < flt.created_before


def test_corpus_covers_every_canonical_prefix_across_twelve_months() -> None:
    corpus, _ = load_fixtures()
    assert all(row.content.startswith("[") for row in corpus)
    assert {parse_prefix_from_content(row.content) for row in corpus} == set(CANONICAL_PREFIXES)
    months = {(row.created_at.year, row.created_at.month) for row in corpus}
    assert len(months) == 12
    assert min(months) == (2025, 11)
    assert max(months) == (2026, 10)


def test_category_mix_is_20_20_12_8_and_exactly_the_filtered_queries_carry_a_filter() -> None:
    _, queries = load_fixtures()
    assert Counter(query.category for query in queries) == {
        "paraphrase": 20,
        "identifier": 20,
        "filtered": 12,
        "mixed": 8,
    }
    assert all((query.filter is not None) == (query.category == "filtered") for query in queries)


def test_query_texts_are_unique() -> None:
    _, queries = load_fixtures()
    assert len({query.query for query in queries}) == len(queries)


def test_identifier_and_mixed_queries_carry_a_rare_exact_token() -> None:
    corpus, queries = load_fixtures()
    without_token = [
        query.id
        for query in queries
        if query.category in ("identifier", "mixed")
        and not _has_rare_token(
            query.query,
            set(query.relevant),
            corpus,
            covers_all_answers=query.category == "identifier",
        )
    ]
    assert without_token == []


def test_paraphrase_queries_share_no_rare_word_with_their_answers() -> None:
    corpus, queries = load_fixtures()
    by_key = {row.key: row for row in corpus}
    document_frequency = Counter(word for row in corpus for word in _words(row.content))
    offenders = {
        (query.id, key): sorted(
            _shared_rare_words(query.query, by_key[key].content, document_frequency)
        )
        for query in queries
        if query.category == "paraphrase"
        for key in query.relevant
        if _shared_rare_words(query.query, by_key[key].content, document_frequency)
    }
    assert offenders == {}


def test_filtered_answers_all_match_their_filter() -> None:
    corpus, queries = load_fixtures()
    by_key = {row.key: row for row in corpus}
    outside_filter = [
        (query.id, key)
        for query in queries
        if query.filter is not None
        for key in query.relevant
        if not _admits(query.filter, by_key[key])
    ]
    assert outside_filter == []


def test_rare_token_rule_rejects_a_query_without_one() -> None:
    corpus, queries = load_fixtures()
    query = next(query for query in queries if query.query == "OPS-4127")
    answers = set(query.relevant)
    assert _has_rare_token(query.query, answers, corpus, covers_all_answers=True)
    # An ordinary rare word is not an identifier, and SQLSTATE occurs in three thoughts.
    assert not _has_rare_token(
        "what happened with the pager", answers, corpus, covers_all_answers=True
    )
    assert not _has_rare_token("SQLSTATE", {"c094"}, corpus, covers_all_answers=True)


def test_rare_word_rule_flags_a_shared_distinctive_word() -> None:
    document_frequency = Counter({"vacuum": 1, "lock": 9})
    assert _shared_rare_words("vacuum lock", "vacuum lock", document_frequency) == {"vacuum"}


def test_filter_rule_rejects_a_row_outside_the_filter() -> None:
    corpus, _ = load_fixtures()
    decision = next(row for row in corpus if row.content.startswith("[Decision]"))
    assert _admits(Filter(prefix="Decision"), decision)
    assert not _admits(Filter(prefix="Lesson"), decision)
    assert not _admits(Filter(created_after=decision.created_at), decision)
