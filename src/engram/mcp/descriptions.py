"""The MCP tool descriptions, written once for both server builders.

:func:`engram.mcp.server.build_server` serves each ``*_DOC`` text as it stands.
:func:`engram.mcp.server.build_multivault_server` serves the same text, followed for
eight tools by a ``*_MULTI_NOTE`` that holds only what is true under multi-vault
serving (see :func:`multi_vault`). ``tests/docs/test_tool_surface_docs.py`` fails when
one builder's text is edited without the other's.
"""

from __future__ import annotations

#: What both builders advertise for ``capture_thought``.
CAPTURE_DOC = """Write a new thought to the vault and return its identity.

Content convention: open the body with a bracketed prefix marker,
e.g. ``[Lesson] Always run engram doctor after install``. The
prefix names the thought's category and picks its storage
directory; the 15 canonical prefixes are Lesson, Pattern,
Decision, Friction, Resolution, Action Item, Parked, Notice,
Domain, Workflow, Style, Artifact, Session Summary, Meta, and
Note. Unmarked content is filed as Note.

Classify at capture via ``metadata.portability``: ``portable``
may travel anywhere; ``sensitive`` stays out of cross-vault search,
briefs and bundles unless asked for, and out of team vaults whose
policy refuses it; ``block`` never leaves this vault, by sync, bundle
or cross-vault read. When omitted, portability defaults by prefix (Domain
and Artifact default to sensitive, every other prefix to
portable). The response echoes the resolved ``prefix``, ``portability``
and ``source`` so a misclassified capture is visible immediately.

Identical content is stored once in a primary vault: a repeat returns the
existing thought with ``deduplicated: true`` (its tags gain the request's
and a stricter ``portability`` is applied, never a looser one; it keeps its
stored prefix and source, which the response reports), and a new
thought's response lists close existing thoughts as ``similar``;
deduplication is best-effort, not a uniqueness guarantee.

``metadata.links`` records typed links from the new thought to thoughts
already in the vault it lands in (``relates_to``, ``resolves``,
``derived_from``); a duplicate adds them to the stored thought. A link to
an id that vault does not hold is an error and nothing is written.

A new ``[Resolution]`` capture with no ``resolves`` link also lists
``resolve_candidates``: open loops in the same vault that nothing
resolves yet (the brief's open-loop prefixes and Friction), closest
first. Close one with ``link_thoughts(from_id=<new id>,
to_id=<candidate id>, link_type="resolves")``."""

#: What both builders advertise for ``search_thoughts``.
SEARCH_DOC = """Search the vault and return the top-k thoughts.

``mode`` picks the ranking; ``auto`` is the default:

- ``auto``: ``hybrid`` when a word in the query looks like an identifier (a flag,
  a digit, an underscore, a dot, slash or colon inside it, or a capital after its
  first letter: ``--no-verify``, ``SQLITE_BUSY``, ``engram.lock``, ``v2``, ``ADR``),
  else ``semantic``. An acronym in a prose question routes it to hybrid; pass
  ``mode="semantic"`` to rank such a question by meaning alone.
- ``hybrid``: meaning and exact words together, two rankings fused by rank.
- ``semantic``: meaning only, by cosine similarity of embeddings.
- ``keyword``: exact words only (identifiers, error codes, flags), by BM25. If the
  query cannot be embedded it still runs, with ``similarity`` 0.0 on every result.

``recency_half_life_days`` (hybrid ranking only; with ``auto`` it applies when the
query routes to hybrid) halves a result's fused score for every that many days
since the thought was last updated, so newer thoughts rank higher. Each result
carries ``similarity`` (cosine, in every mode), ``score`` (what the list is ranked
by) and ``matched_by`` (the rankings that found it). ``search_mode`` in the
response is the mode that ran: ``hybrid`` or ``semantic`` for an ``auto`` request.

``expand_links`` (hybrid ranking only, like recency) considers the thoughts one
typed link away from the top results, up to ``k // 2``, each at half the score
of the result it is linked to (or its own fused score when higher) and with
``"link"`` added to its ``matched_by``; they pass the same ``filter``. The list
is cut back to ``k``, so a linked thought appears only when its score beats the
weakest result kept.

``max_chars`` caps the total characters of the result bodies and
``max_chars_per_result`` caps any one body, so a large page does not flood your
context. A shortened body ends with ``" [...]"``; ``truncated_ids`` lists the
results shortened or left out and ``omitted_for_budget`` counts those left out.
``total_found`` still counts every match.

A result of a tier this server withholds keeps its id and metadata; its ``content``
reads ``[withheld: portability=<tier>]`` and its id is listed in ``withheld_ids``."""

#: What both builders advertise for ``list_thoughts``.
LIST_DOC = """Filtered + sorted + paginated list of thoughts.

Use it to browse by filter or date; use ``search_thoughts`` to find thoughts by what
they say. ``sort`` is ``created_at_desc`` (default), ``created_at_asc`` or
``updated_at_desc``. ``limit`` is 0 to 500, default 50.

``max_chars`` caps the total characters of the result bodies and
``max_chars_per_result`` caps any one body, so a large page does not flood your
context. A shortened body ends with ``" [...]"``; ``truncated_ids`` lists the
results shortened or left out and ``omitted_for_budget`` counts those left out.
``total_count`` still counts every match. When paging with a budget, advance
``offset`` by the number of results returned, not by ``limit``: the results left
out are the end of the page.

A result of a tier this server withholds keeps its id and metadata; its ``content``
reads ``[withheld: portability=<tier>]`` and its id is listed in ``withheld_ids``."""

#: What both builders advertise for ``thought_stats``.
STATS_DOC = """Aggregate counts and timestamps for the entire vault.

Use it to see what the vault holds before filtering a search or a list. Returns
``total_count``; counts ``by_prefix``, ``by_portability``, ``by_source``, ``by_vault``
and ``by_entity`` (the 100 most named entities at most); the ``oldest`` and ``newest``
timestamps; ``index_size_bytes``; and ``vault_paths``."""

#: What both builders advertise for ``fetch``.
FETCH_DOC = """Lookup a single thought by id. Returns ``thought: null`` if absent.

A found thought comes with ``links`` (the typed links it records: target ``id``
and ``type``) and ``backlinks`` (the links other thoughts record to it: source
``id`` and ``type``). A thought of a tier this server withholds comes back with
``content`` ``[withheld: portability=<tier>]`` and its id in ``withheld_ids``."""

#: What both builders advertise for ``delete_thought``.
DELETE_DOC = """Delete a thought permanently from the vault.

Call with ``confirm=False`` first to preview the thought
(returns prefix, portability, created_at, and the first ~200 chars
of the body). Show the preview to the user. Only call again with
``confirm=True`` after the user has explicitly approved the
deletion. Deletion removes the markdown file, the SQLite row, and
the embedding, and enqueues a git commit so the change propagates
to other machines on the next pull.

Unknown ids return ``deleted: false`` with a ``"Not found"``
message (not an error). Each ``delete_thought`` call deletes at
most one thought; bulk deletion requires N explicit confirmed
calls."""

#: What both builders advertise for ``supersede_thought``.
SUPERSEDE_DOC = """Replace a stored thought whose fact changed or was wrong.

Use it when a thought you saved is no longer true (a decision was
reversed, a number was corrected); use ``capture_thought`` for a new
fact. ``content`` is the replacement text and becomes a new thought
that records the id it supersedes. The original is archived, not
deleted: its file moves to ``archive/`` in the vault, stays in git
history, and leaves search and listings.

Omit the ``[Prefix]`` marker and ``metadata.prefix`` to keep the
original's prefix; ``metadata.tags`` defaults to the original's tags.
The replacement's ``portability`` is never looser than the original's,
whatever ``metadata.portability`` asks for; the response reports the
tier written. Unlike ``capture_thought`` it never deduplicates. The
replacement keeps the original's typed links, adds ``metadata.links``,
and takes over the links other thoughts recorded to the original.

Acts on the primary vault. Unknown or already-archived ids, a
read-only vault and other vault errors return ``superseded: false``
with a message (not an error). The message ends "no replacement was
written" unless the replacement was written but the original could
not be archived; then ``new_id`` names the live replacement and the
message says so. An id that was already superseded is named with its
replacement ("<id> was superseded by <new id>; use that id"). Each call
replaces one thought."""

#: What both builders advertise for ``link_thoughts``.
LINK_DOC = """Add (or, with ``remove=True``, remove) a typed link between two thoughts.

``link_type`` is ``relates_to`` (default, a plain association),
``resolves`` (``from_id`` closes ``to_id``: a Resolution for a Friction)
or ``derived_from`` (``from_id`` was built from ``to_id``). The link is
recorded in ``from_id``'s frontmatter and synced like any other change;
``fetch`` shows it as a link on ``from_id`` and a backlink on ``to_id``.
``list_thoughts`` with ``filter.unresolved: true`` and ``filter.prefix:
"Friction"`` lists the Frictions no ``resolves`` link closes.

``changed`` reports whether anything changed. A link already present, and
one to remove that is not there, return ``changed: false`` (not an error).
An unknown id (``Not found``), a self-link (``Refused``) and a read-only
vault also return ``changed: false`` with a message saying why; an id that
was superseded is named with its replacement, the id to use instead."""

#: What both builders advertise for ``verify_thought``.
VERIFY_DOC = """Record that a thought's evidence was checked and still says what it says.

engram reads no source: check the evidence first, then call this. Each recorded source
named in ``refs`` (all of them when omitted) gets ``checked_at`` = now; ``sources`` are
added. ``recheck_after``, ``recheck_when`` and ``status`` replace what the thought
records; a ``recheck_after`` date already reached is cleared unless a new one is given.
The thought's text and ``updated_at`` do not change.

``search_thoughts`` and ``fetch`` show each thought's ``sources`` and a ``freshness``
flag: ``recheck_due`` once ``recheck_after`` has arrived, else ``sourced`` or
``unsourced``. Acts on the primary vault. An unknown id, a ref the thought does not
record, ``status`` on a thought that is not a Decision, nothing to record, and a
read-only vault return ``verified: false`` with a message (not an error)."""

#: What both builders advertise for ``get_context``.
CONTEXT_DOC = """Return a compact brief of the vault to start a session from.

The brief holds core thoughts (Style, Workflow, Domain), open loops no
``resolves`` link closes, recent decisions and lessons, and, when ``query`` is
given, the thoughts that match it. ``text`` is markdown; ``included_ids`` names
every thought shown, ``sections`` lists each section's title and ids, and
``omitted`` counts candidates the ``max_chars`` budget left out.

Only portable thoughts are used: ``block`` thoughts are never included, and
``sensitive`` thoughts are excluded unless ``include_sensitive`` is set. Leave it
unset when the brief will reach a hosted model. A tier this server withholds is
never used. If ``query`` cannot be embedded the brief is still built, matching by
exact words."""

#: What both builders advertise for ``memory_files``.
MEMORY_FILES_DOC = """Read and edit a small tree of text files under /memories, kept in the vault.

Each file is a thought (prefix ``Note``, tag ``memory-file``, its path recorded as the
thought's ``legacy_id``), so ``search_thoughts``, ``get_context`` and git sync see it
like any other. ``view`` lists a directory one level deep or shows a file with line
numbers; ``create`` writes a whole file; ``str_replace`` replaces text that occurs
exactly once; ``insert`` adds text after a line; ``delete`` and ``rename`` act on a
file or a whole directory. A new file is captured ``sensitive``. Paths outside
/memories are refused.

``text`` is what to read; ``is_error`` marks a refusal, such as a missing file, an
ambiguous replacement or a read-only vault, which changed nothing. A file in a tier
this server withholds is listed, renamed, overwritten or deleted, but its text is
never shown, so ``view``, ``str_replace`` and ``insert`` refuse it. Acts on the
primary vault."""

#: What both builders advertise for ``search_collections``.
SEARCH_COLLECTIONS_DOC = """Search folders engram indexes but does not own, by keyword.

A collection is a folder of Markdown or text files (a repository's docs, a notes
folder) that the user declared in engram's config; engram keeps a keyword index of it
outside the folder and never writes into it. A hit is not a thought: it has no id and
is never stored. Each hit gives the collection, the file's path inside it, the heading
and line range it sits under, its text, and ``contexts``: the user's descriptions of
the folders that path sits in, widest first.

Matching is by keyword (BM25), not by meaning, so name words the text would contain.
``collections`` limits the search to those names; an unknown name is an error that
lists the configured ones. Each searched collection reports its ``indexed_at`` and, in
``problem``, why it returned nothing it could have (never indexed, or indexed for a
different folder). A collection in a tier this server withholds still gives each
hit's path and lines, but its text and heading are withheld. Nothing here reaches a
thought, a vault or a bundle."""

#: What the multi-vault builder adds to ``CAPTURE_DOC`` for ``capture_thought``.
CAPTURE_MULTI_NOTE = """Routing precedence:

1. ``portability=block`` always lands in primary.
2. Explicit ``metadata.vault`` arg wins.
3. If ``auto_route=true`` and a routing rule matches the first
   prefix, the rule's target_vault wins.
4. Otherwise -> primary.

For team-write targets, the capture gate verifies member
enrollment + policy refuse-or-pass + stamps ``captured_by``
before the write."""

#: What the multi-vault builder adds to ``SEARCH_DOC`` for ``search_thoughts``.
SEARCH_MULTI_NOTE = """Each vault expands through its own links only.

Without a vault filter the primary is searched. ``filter.vault`` set to
another vault's name searches that vault, a list of several names searches
those, and ``filter.vault == "*"`` searches every mounted vault. Those
searches return ``portable`` thoughts only, whatever
``filter.portability`` says. Naming only the primary is an ordinary
primary search. A cross-vault response merges the
vaults in the mode's own order (cosine for ``semantic``, fused score
for ``hybrid``, rank within each vault for ``keyword``), and its
``mode_used`` is the aggregator's execution mode (``ATTACH`` or
``SEQUENTIAL``), not the search mode."""

#: What the multi-vault builder adds to ``LIST_DOC`` for ``list_thoughts``.
LIST_MULTI_NOTE = """Defaults to the primary vault; a single name in ``filter.vault`` routes to
that vault, and lists the thoughts stored under that vault name. A list of
names does not: it still reads the primary only."""

#: What the multi-vault builder adds to ``STATS_DOC`` for ``thought_stats``.
STATS_MULTI_NOTE = """Under multi-vault serving it counts the primary vault only."""

#: What the multi-vault builder adds to ``FETCH_DOC`` for ``fetch``.
FETCH_MULTI_NOTE = """Targets the primary vault; cross-vault id lookup is not
currently supported (the composite key (vault, id) makes
single-id ambiguous when the same UUID exists in two vaults
which can only happen via id collision - already refused at
bundle import).

Backlinks come from the primary vault only."""

#: What the multi-vault builder adds to ``DELETE_DOC`` for ``delete_thought``.
DELETE_MULTI_NOTE = """Targets the primary vault. Cross-vault delete is not yet
supported via MCP; operators delete from non-primary vaults via
``engram delete --vault <name>``."""

#: What the multi-vault builder adds to ``SUPERSEDE_DOC`` for ``supersede_thought``.
SUPERSEDE_MULTI_NOTE = """Targets the primary vault only, and ``metadata.vault`` is ignored. An id
held by another mounted vault returns ``superseded: false`` with a message."""

#: What the multi-vault builder adds to ``LINK_DOC`` for ``link_thoughts``.
LINK_MULTI_NOTE = """Both thoughts must be in the primary vault: a link never crosses vaults. An
unknown id's message names the vault that holds it when another mounted vault does."""


def multi_vault(doc: str, note: str) -> str:
    """Return the multi-vault description: the shared ``doc``, a blank line, then ``note``."""
    return f"{doc}\n\n{note}"
