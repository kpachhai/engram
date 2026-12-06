# ADR 010 - Hybrid retrieval (keyword index, rank fusion, auto-routed search)

## Status

Accepted.

## Context

Ranking by one signal, the distance between a query embedding and each thought's embedding,
leaves two gaps. Measured on the fixed retrieval benchmark (`docs/RETRIEVAL_EVAL.md`: 156
synthetic thoughts, 60 labelled queries, `BAAI/bge-small-en-v1.5`):

1. **Exact tokens are not found reliably.** An error code, flag, config key, file name,
   version or ticket id means little to an embedding, and look-alike ids (`OPS-4127`,
   `OPS-4172`) sit next to each other. Vector-only recall@10 on the identifier queries is
   0.90; the misses are a bare ticket id among look-alikes and two thoughts where the token
   is a small part of a longer sentence.
2. **Filters applied after the top-k starve.** When the index returns the `k` nearest
   thoughts and a prefix, tag or date filter then discards the ones that do not match, a
   filter whose matches are not among the vault's nearest neighbours returns too few rows,
   often none. Vector-only recall@10 on the filtered queries is 0.00 that way.

Callers also need a way to keep a large result page out of their context.

The keyword-plus-vector-plus-rank-fusion shape is a common one in agent memory systems; the
comparison in `docs/COMPARISONS.md` names one.

Constraints that shaped the design:

1. **Pinned invariant 1 (markdown source of truth, SQLite regenerable).** Anything new in the
   index must be rebuildable from the markdown files alone.
2. **MCP wire changes are additive** (ADR 002). New inputs are optional and new outputs are
   new fields.
3. **Portability and pending-embedding exclusions hold in every mode.** Filters are pushed
   down into SQL, and a thought whose embedding is pending is never returned, whichever
   ranking finds it.
4. **Local and small.** No second model and no service; the keyword side runs inside the
   SQLite file the vault already has.

## Decision

1. **Keyword index: `thought_fts`, an FTS5 table in the regenerable index.**
   Columns `thought_id` (stored, not tokenized), `prefix`, `tags` and `body`;
   tokenizer `porter unicode61 remove_diacritics 2`, so "retrying" finds
   "retry" and "cafe" finds "café". The same SQLite transaction that writes a
   `thoughts` row writes, rewrites or deletes its keyword row (capture, body
   edit, prefix or tag change, delete).
2. **Four search modes, named `SearchMode`.** `semantic` ranks by cosine
   similarity; `keyword` ranks the thoughts that match any query term by BM25;
   `hybrid` fuses the two rankings; `auto` picks `hybrid` or `semantic` per
   query. The MCP default is `auto`. The `VaultStorage.search` default is
   `semantic`. The response's `search_mode`
   names the mode that actually ran (`hybrid` or `semantic` for an `auto`
   request).
3. **Hybrid is Reciprocal Rank Fusion.** Each ranking contributes
   `weight / (60 + rank)` per thought, equal weights (`HYBRID_KEYWORD_WEIGHT =
   1.0`), over `max(3 * k, 30)` candidates from each side. RRF reads positions
   only, so a BM25 score and a cosine never share a scale. Hybrid's keyword
   side drops the 33 words of Lucene's default English stop set; `keyword`
   mode keeps every term, so an exact phrase search is unchanged. An optional
   `recency_half_life_days` multiplies each fused score by `0.5 ** (age_days /
   half_life)`, with age measured from `updated_at`; it applies to `hybrid`
   and to an `auto` request that routes to hybrid, and is refused with an
   explicit `semantic` or `keyword` mode.
4. **`auto` routes by the shape of the query's words.** A query goes to
   `hybrid` when any whitespace token is identifier-shaped, and to `semantic`
   otherwise. After stripping surrounding quotes, brackets and `,;!?`, a token
   is identifier-shaped when it is at least two characters and is a
   command-line flag (`--no-verify`, `-k`), has a digit or an underscore
   (`v2`, `SQLITE_BUSY`), has a dot, slash or colon between two letters or
   digits (`engram.lock`, `src/engram`), or has a capital after its first
   character (`FastEmbed`, `ADR`). A word with inner hyphens (`read-only`)
   stays prose. The rule is `identifier_shaped` and `resolve_search_mode` in
   `src/engram/storage/fusion.py`.
5. **Vector search reports true cosine similarity and honours filters.** The
   index is asked for `min(max(10 * k, 100), 4096)` nearest rows, the eligible
   ones among them are kept, and when that yields fewer than `k` while more
   eligible rows exist, every eligible row is ranked by exact cosine. A filter
   therefore returns up to `k` matching rows whether or not they are near the
   query. Ties break by thought id.
6. **Keyword queries are built safely and degrade quietly.** Every term is
   quoted, so FTS5 operators, column filters and prefixes in user text are
   literal; NUL characters separate terms and lone surrogates are dropped. A
   query with no searchable term returns no keyword hits, and hybrid then
   returns the semantic ranking. A read-only open of an index with no
   `thought_fts` table also yields no keyword hits, and so does a query FTS5
   still rejects (absorbed with a warning).
   Any other SQLite error, such as a locked database, propagates.
7. **Cross-vault merges keep the mode's own order.** `semantic` merges by
   similarity; `hybrid` by fused score (rank-based, so comparable across
   vaults); `keyword` by `1 / (60 + rank within its vault)`, because BM25 values
   from different corpora are not comparable. The per-vault floor is
   unchanged.
8. **Results say how they were found.** Each result carries `similarity`
   (true cosine in every mode), `score` (the value the list is ranked by:
   similarity, BM25 or fused score) and `matched_by` (`"semantic"`,
   `"keyword"` or both). `total_found` counts the filter-eligible vector pool
   in `semantic` and `hybrid`, and the keyword matches in `keyword`.
9. **Response budgets.** `search_thoughts` and `list_thoughts` take
   `max_chars` (minimum 200) and `max_chars_per_result` (minimum 50), counted
   over each thought's `content` only, not its metadata. Each body is first
   cut to `max_chars_per_result`; rows are then added in rank order while the
   running total stays within `max_chars`. The row that crosses the limit is
   shortened to what is left when at least 50 characters remain and dropped
   otherwise, and every row after it is dropped, so a smaller later row never
   jumps ahead of a larger, higher-ranked one. The first row is always kept,
   shortened if it alone exceeds `max_chars`, so a budget never turns a
   non-empty page into an empty one. A shortened body ends with ` [...]`, which
   counts toward the limit. The response lists the ids of shortened and
   dropped rows in `truncated_ids` (rank order) and the number dropped in
   `omitted_for_budget`; `total_found` and `total_count` still count every
   match. Budgets run after ranking and paging and never reorder.
10. **The doctor and reindex know about the keyword index.** `engram doctor`
    reports the `fts_index_consistency` row (WARN when the keyword row count
    differs from the thoughts or some thoughts have no keyword row, SKIP when the
    table is absent). `engram reindex` adds missing keyword rows, drops keyword
    rows whose thought is gone, and rewrites the row of a thought whose body
    changed, without re-embedding anything that did not change; `--full`
    rebuilds the table with the rest of the index.

## Alternatives considered

- **Weighted RRF.** A fixed-grid sweep of the keyword weight (1.0, 0.75, 0.5,
  0.35, 0.25) chose 0.35 when hybrid served every query: it kept all three
  quality gates and raised ranking quality on prose. It does not suit `auto`,
  which sends hybrid only the queries that name something exact: at 0.35 and `k=10`, a
  thought that only the keyword ranking finds can never reach the top 10 once
  the vector ranking has 30 candidates above it, so a lone `SQLITE_BUSY` in a
  large vault could miss the one thought that holds it. Measured through
  `auto`, equal weights also rank slightly better (overall MRR@10 0.8035
  against 0.7951). The sweep is recorded in `docs/RETRIEVAL_EVAL.md`.
- **Hybrid as the default for every query.** Measured and rejected: even at the
  sweep's best weight, overall recall@5 was 0.847 against semantic's 0.886, and
  paraphrase recall@10 was 0.86 against 0.96 (at equal weights recall@5 was
  0.839). Thoughts both rankings find on one topic outrank a thought only the
  vector ranking found, which pushes correct paraphrase answers out of the top
  10. `auto` keeps semantic ranking for prose.
- **Convex score blending** (normalise BM25 and cosine, then add with a
  weight). Not built or measured. A BM25 score depends on the corpus and has no
  upper bound, a cosine is bounded, and a blend needs a normalisation whose
  constants would have to be re-tuned per vault; rank fusion needs neither.
- **A reranker model.** Not built or measured. It would add a second model to
  download, hash-pin and run on every query, against the local-and-small
  constraint, for a corpus where the first stage already reaches 0.97
  recall@10 on the benchmark.
- **sqlite-vec metadata columns, or a cosine-metric `vec0` table.** These would
  let the nearest-neighbour query apply filters and cosine natively, but they
  change the embedding table's definition, which means migrating every vault's
  embeddings. Oversampling with an exact fallback returns the same rows with no
  change to that table.

## Consequences

- **An index without the keyword table is rebuilt, not patched.** A read-only
  open (consolidation report mode) neither creates nor fills `thought_fts`;
  keyword search on it returns no hits and hybrid falls back to the semantic
  ranking. `engram reindex --full` rebuilds the table, with the rest of the
  index, from the markdown.
- **FTS5 is a requirement of the Python's SQLite.** A writable open
  checks for it up front and fails with a remediation pointer (a uv-managed
  Python includes it). `engram doctor` reports this on the `sqlite_vec` row,
  which covers sqlite-vec, FTS5 and the stored settings.
- **CJK text written without spaces tokenizes poorly** under `unicode61`: a
  run of such characters is one token, so keyword and hybrid matching on it is
  weak. Semantic ranking is unaffected.
- **Keyword-only `similarity` is 0.0 when no query embedding is passed.** The
  MCP tools embed the query in every mode, so their results carry a real
  cosine; a direct `VaultStorage.search(mode="keyword")` call without an
  embedding reports 0.0. A `keyword` search through the MCP tools whose query
  embedding fails (the model cannot load) runs anyway, logs a warning and
  reports 0.0, because it ranks by exact words and needs no vector. The other
  modes fail with the embedding error.
- **Routing has known limits.** A capitalised acronym (`HTTP`, `API`) or an
  abbreviation with an inner dot (`e.g.`, `i.e.`) sends a natural-language
  question to hybrid. On the benchmark one paraphrase query is routed by
  "HTTP" and loses an answer that vector search ranks 10th, which is the drop
  in `auto` paraphrase recall@10 from 0.96 to 0.91. The rule is not widened to
  rescue one eval query, since that would fit it to the eval; a caller who
  wants meaning alone passes `mode="semantic"`.
- **`similarity` is a true cosine.** For the unit-length vectors the embedder
  produces, ranking by it equals ranking by L2 distance; a client that
  thresholds on `similarity` should pick its cut-off on that scale.
- **The first nearest-neighbour pass ranks by L2.** That equals cosine order
  only for unit vectors, which the shipped embedder guarantees; a different
  embedder would have to normalise its output.
- **A filter returns up to `k` rows**, so result counts for filtered queries
  depend on the filter, not on how near its matches are to the query.
- **Budgeted rows keep a stale `fingerprint`.** A row listed in `truncated_ids`
  carries the stored `fingerprint` of the full body, which no longer matches
  the trimmed `content`. A caller that needs the full body, or a fingerprint
  that matches its content, fetches the thought by id.
- **The index holds a second copy of every body** (the `body` column of
  `thought_fts`). It is regenerable and gitignored with the rest of
  `.indexes/`.
- **The evidence is small and machine-specific.** The routing rule and the
  fusion weight were chosen against 60 queries over 156 synthetic thoughts;
  one query moves a category average by 0.05 to 0.13, and scores near a
  cut-off differ between machines. A change to retrieval is judged by
  re-running `uv run python -m bench.retrieval_eval` on one machine before and
  after.
