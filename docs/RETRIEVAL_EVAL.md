# Retrieval evaluation

A fixed benchmark for how well `search_thoughts` finds the right thought. A change to retrieval (a new search mode, a ranking rule, a different embedding model) is judged by scores measured before and after on the same data, not by a handful of hand-picked queries.

The design these numbers support is recorded in [ADR 010](adr/010-hybrid-retrieval.md). The scores that decide the MCP default are in [Auto mode](#auto-mode-the-mcp-default); the sections before it are the measurements that led there, in the order they were taken.

## What it measures

`bench/retrieval_eval.py` builds a throwaway vault from 156 synthetic thoughts using the real embedding model (`BAAI/bge-small-en-v1.5`), runs 60 labelled queries through `VaultStorage.search` with `k=10` in each search mode (`semantic`, `keyword`, `hybrid`, `auto`, passing the query's embedding and its text), and scores each result list against the thoughts that answer the query.

| Metric | Meaning |
|---|---|
| recall@5, recall@10 | share of the labelled answers found in the top 5 or top 10 |
| MRR@10 | reciprocal rank of the first labelled answer in the top 10; 0 when none appears |

Scores are averaged per query, then per category and overall. The queries come in four categories:

| Category | Queries | What the query looks like |
|---|---:|---|
| `paraphrase` | 20 | says what the thought says in other words; shares no rare word with it |
| `identifier` | 20 | contains an exact token (error code, flag, config key, file name, version, ticket id) found in one or two thoughts |
| `filtered` | 12 | carries a metadata filter (a prefix, a list of prefixes or a creation date) and its answers are not among the 10 nearest neighbours of the query overall |
| `mixed` | 8 | natural language plus one identifier |

## Fixtures

- `bench/fixtures/retrieval_corpus.jsonl`: 156 thoughts across all 15 canonical prefixes, created between 2025-11 and 2026-10. Topic clusters (database locking, flaky network calls, CI, migrations, git hygiene) hold near-duplicates and several Decision and Lesson thoughts on one topic, so a prefix filter changes the answer. Ticket ids, version strings and error codes come in look-alike families (`OPS-4127`, `OPS-4172`, `OPS-4217`, `v2.4.1`, `E0425`, `E0432`). Line format: `{"key", "content", "tags", "created_at", "portability"}`.
- `bench/fixtures/retrieval_queries.jsonl`: `{"id", "query", "category", "relevant", "filter"}`. `relevant` lists corpus keys; `filter` takes the fields of the MCP `Filter` model or is null.

The content is synthetic: no real names, addresses, paths or employers.

Each `relevant` list was audited against the strongest unlabelled results from both a vector ranking and a keyword ranking. Where a second thought also answered a query it was added or the query was reworded. `tests/bench/test_retrieval_fixtures.py` keeps the checkable properties from drifting: identifier queries carry a token that occurs in at most two thoughts, paraphrase queries share no rare word with their answers, and filtered answers match their filter.

One property needs the model and so is not a test: every `filtered` answer ranks 19th or lower among all 156 thoughts, measured once when the fixtures were built. On a search that filters after taking the 10 nearest neighbours, the `filtered` row must read 0.00; any other value there means an answer has entered the global top 10.

## Running it

```bash
uv run python -m bench.retrieval_eval [--modes semantic,keyword,hybrid,auto] [--json out.json]
```

- It takes a few seconds once the model is cached; the first run downloads it.
- `--modes` defaults to all four; an unknown mode is refused before the model loads.
- `--json` writes the full result: `per_mode[mode]` over all queries and `per_category[category][mode]`, each holding `queries`, `recall@5`, `recall@10` and `mrr@10`, plus `corpus_size`, `query_count`, `k`, `embedding_model` and `modes`.
- Scores depend on the embedding model, so regenerate the baseline after changing it.
- Baselines are machine-specific: five labelled answers in the baseline below sit within 0.003 similarity of a rank 5 or rank 10 cutoff, so small numeric differences between machines can move them across it. Compare runs from one machine.
- One query moves a category average by 0.05 to 0.13 (one in 20, 12 or 8), so read gaps smaller than that as noise.

## Baseline (vector-only, before hybrid)

Measured 2026-10-15: 156 thoughts, 60 queries, top 10, `BAAI/bge-small-en-v1.5`. Only plain vector search existed, so `keyword` and `hybrid` were skipped.

| mode | category | queries | recall@5 | recall@10 | MRR@10 |
|---|---|---:|---:|---:|---:|
| semantic | paraphrase | 20 | 0.86 | 0.96 | 0.68 |
| semantic | identifier | 20 | 0.80 | 0.90 | 0.78 |
| semantic | filtered | 12 | 0.00 | 0.00 | 0.00 |
| semantic | mixed | 8 | 1.00 | 1.00 | 0.88 |
| semantic | overall | 60 | 0.69 | 0.75 | 0.60 |

Reading it:

- `filtered` is 0.00 because search ranks first and filters second. The answers never reach the 10 nearest neighbours, so nothing survives the filter. A search that filters before ranking should lift this row.
- `identifier` stops at 0.90 recall@10 because three answers fall below the cutoff: a bare ticket id among look-alike ids, and two thoughts where the token is a small part of a longer sentence. This is the headroom for exact-match retrieval.
- `paraphrase` already scores 0.96 recall@10. Its queries share no rare word with their answers, so a drop here after adding exact-match retrieval means keyword noise is displacing correct vector hits.
- `mixed` already reaches 1.00 recall@10, so recall there can only show regressions; MRR@10 (0.88) still has room.

## Semantic, filter-correct

Measured 2026-10-15 on the same machine as the baseline, after vector search started applying the filter before taking the nearest rows (a filter returns up to `k` eligible rows even when none is among the vault's nearest neighbours).

| mode | category | queries | recall@5 | recall@10 | MRR@10 |
|---|---|---:|---:|---:|---:|
| semantic | paraphrase | 20 | 0.86 | 0.96 | 0.68 |
| semantic | identifier | 20 | 0.80 | 0.90 | 0.78 |
| semantic | filtered | 12 | 1.00 | 1.00 | 0.60 |
| semantic | mixed | 8 | 1.00 | 1.00 | 0.88 |
| semantic | overall | 60 | 0.89 | 0.95 | 0.72 |

Only `filtered` moved: from 0.00 to 1.00 recall@10, every answer now inside the top 10. The other three categories match the baseline exactly, since an unfiltered search ranks the same rows as before. This row, not the 0.00 baseline, is the floor the hybrid `filtered` row is held to.

## After hybrid

Measured 2026-10-15, same machine. `keyword` ranks the thoughts matching any query term by BM25. `hybrid` takes the top 30 of each ranking (`max(3k, 30)`), leaves English function words out of its keyword ranking, and fuses the two with Reciprocal Rank Fusion (`k = 60`) at equal weights (`HYBRID_KEYWORD_WEIGHT = 1.0` in `src/engram/storage/fusion.py`). The function-word tuning and the weight sweep are described below; the sweep's choice of 0.35 was later set back to 1.0 once `auto` became the MCP default. The `semantic` rows are the filter-correct ones above.

| mode | category | queries | recall@5 | recall@10 | MRR@10 |
|---|---|---:|---:|---:|---:|
| keyword | paraphrase | 20 | 0.35 | 0.37 | 0.23 |
| keyword | identifier | 20 | 0.95 | 1.00 | 0.85 |
| keyword | filtered | 12 | 0.71 | 0.75 | 0.67 |
| keyword | mixed | 8 | 1.00 | 1.00 | 1.00 |
| keyword | overall | 60 | 0.71 | 0.74 | 0.63 |
| hybrid | paraphrase | 20 | 0.59 | 0.86 | 0.41 |
| hybrid | identifier | 20 | 0.97 | 1.00 | 1.00 |
| hybrid | filtered | 12 | 0.92 | 1.00 | 0.71 |
| hybrid | mixed | 8 | 1.00 | 1.00 | 0.94 |
| hybrid | overall | 60 | 0.84 | 0.95 | 0.74 |

The gates hybrid is held to, recall@10 against filter-correct semantic (they also decide the keyword weight below; the MCP default is now `auto`, held to the five gates in [Auto mode](#auto-mode-the-mcp-default)):

| Gate | Semantic | Hybrid | Result |
|---|---:|---:|---|
| overall: hybrid at least semantic | 0.9528 | 0.9528 | pass, an exact tie (343/360 each) |
| `identifier`: hybrid above semantic | 0.90 | 1.00 | pass |
| `filtered`: hybrid at least semantic | 1.00 | 1.00 | pass |

Beyond the gates, against filter-correct semantic: overall MRR@10 is higher (0.7370 against 0.7225), and overall recall@5 is lower (0.8389 against 0.8861).

Reading it:

- Hybrid trades two paraphrase answers for three identifier answers. It finds the three identifier answers vector search missed (a bare ticket id among look-alikes, and two thoughts where the token is a small part of a longer sentence) and reaches 1.00 MRR@10 there.
- The two paraphrase losses are answers that vector search ranks 8th and 10th. Their queries share no word with them by design, so only the vector ranking finds them. Thoughts that both rankings find on the same topic outrank a thought only one ranking found that low, and push them out of the top 10.
- Paraphrase is where ranking quality inside the top 10 is lost: recall@5 0.86 to 0.59 and MRR@10 0.68 to 0.41 against semantic, which is what an assistant reading only the first few results notices. Explicit `hybrid` mode makes that trade, paraphrase ranking for identifier recall, on every query; `auto` makes it only for queries that name something exact.
- The overall gate passes on a tie. One query moves the overall average by about 0.017, and the machine-to-machine note above applies, so on another machine this gate can fall either side of equal.
- At equal weights a thought only the keyword ranking finds, ranked first there, scores `1 / 61`, as much as the vector ranking's first, so it reaches the top 10 even when the vector ranking puts it below its 30 candidates. With a keyword weight below 61/90 (about 0.68) and the default `k=10` it could not: it would score at most `weight / 61`, under the 30th vector candidate's `1 / 90`. That reachability is why the shipped weight is 1.0 (see the end of the weight sweep).
- `keyword` mode alone finds every identifier answer but only 0.37 of the paraphrase answers.

### Tuning: function words left out of hybrid's keyword ranking

Before this tuning, hybrid's keyword ranking used every query term, as `keyword` mode does, and both rankings counted equally. That run failed two gates:

| mode | category | queries | recall@5 | recall@10 | MRR@10 |
|---|---|---:|---:|---:|---:|
| hybrid | paraphrase | 20 | 0.62 | 0.86 | 0.44 |
| hybrid | identifier | 20 | 0.97 | 1.00 | 1.00 |
| hybrid | filtered | 12 | 0.75 | 0.92 | 0.69 |
| hybrid | mixed | 8 | 1.00 | 1.00 | 0.94 |
| hybrid | overall | 60 | 0.81 | 0.94 | 0.74 |

Overall recall@10 was 0.9361 against 0.9528, and `filtered` was 0.92 against 1.00. Three queries lost an answer that vector search had in its top 10. In each, function words such as "is", "a", "for", "to", "it" and "that" made the ORed keyword query match 28 to 144 of the 156 thoughts. Thoughts that matched only those words then took keyword ranks high enough to push a correct vector hit (ranked 3rd, 8th and 10th) out of the top 10.

The change: hybrid search drops a fixed list of 33 English function words from its keyword ranking, the default English stop set of the Lucene search library's `EnglishAnalyzer` (`ENGLISH_STOPWORDS` in `src/engram/storage/sqlite_queries.py`). The list was taken as published, not fitted to these queries. `keyword` mode still uses every term, so an exact phrase search is unchanged, and a hybrid query made only of function words falls back to the vector ranking. With this alone (keyword weight 1.0, the first rows of the sweep below) every gate passed: `filtered` back to 1.00 and overall level with semantic. The two remaining paraphrase losses do not depend on function words, since their keyword queries still match 40 and 65 thoughts on content words such as "one", "request", "what" and "should".

### Tuning: weight of the keyword ranking

With function words out, the gates passed, but paraphrase ranking quality stayed low (recall@5 0.59, MRR@10 0.41 against semantic's 0.86 and 0.68): thoughts that matched content words in the keyword ranking outranked vector answers inside the top 10. Recall@10 alone does not show this, so the keyword ranking's weight in the fusion was swept for ranking quality.

The grid and the rule were fixed before any result was read:

- Grid: keyword weights 1.0, 0.75, 0.5, 0.35 and 0.25 (the vector ranking stays at 1.0), each with the function-word list in place, each a full run of this eval.
- Rule: among the weights where all three gates hold, take the highest overall MRR@10; break ties by overall recall@5, then by the larger weight.

Hybrid rows per weight, four decimals so the overall gate is readable (filter-correct semantic overall: recall@5 0.8861, recall@10 0.9528, MRR@10 0.7225):

| keyword weight | category | recall@5 | recall@10 | MRR@10 |
|---:|---|---:|---:|---:|
| 1.0 | paraphrase | 0.5917 | 0.8583 | 0.4111 |
| 1.0 | identifier | 0.9750 | 1.0000 | 1.0000 |
| 1.0 | filtered | 0.9167 | 1.0000 | 0.7083 |
| 1.0 | mixed | 1.0000 | 1.0000 | 0.9375 |
| 1.0 | **overall** | 0.8389 | 0.9528 | 0.7370 |
| 0.75 | paraphrase | 0.5917 | 0.8583 | 0.4215 |
| 0.75 | identifier | 0.9750 | 1.0000 | 1.0000 |
| 0.75 | filtered | 0.9167 | 1.0000 | 0.7500 |
| 0.75 | mixed | 1.0000 | 1.0000 | 0.8750 |
| 0.75 | **overall** | 0.8389 | 0.9528 | 0.7405 |
| 0.5 | paraphrase | 0.6167 | 0.8583 | 0.4340 |
| 0.5 | identifier | 0.9750 | 1.0000 | 1.0000 |
| 0.5 | filtered | 0.9167 | 1.0000 | 0.7083 |
| 0.5 | mixed | 1.0000 | 1.0000 | 0.8750 |
| 0.5 | **overall** | 0.8472 | 0.9528 | 0.7363 |
| 0.35 | paraphrase | 0.6167 | 0.8583 | 0.4844 |
| 0.35 | identifier | 0.9750 | 1.0000 | 1.0000 |
| 0.35 | filtered | 0.9167 | 1.0000 | 0.7083 |
| 0.35 | mixed | 1.0000 | 1.0000 | 0.8750 |
| 0.35 | **overall** | 0.8472 | 0.9528 | 0.7531 |
| 0.25 | paraphrase | 0.7417 | 0.8417 | 0.5130 |
| 0.25 | identifier | 0.9750 | 1.0000 | 1.0000 |
| 0.25 | filtered | 0.9167 | 1.0000 | 0.7083 |
| 0.25 | mixed | 1.0000 | 1.0000 | 0.8750 |
| 0.25 | **overall** | 0.8889 | 0.9472 | 0.7627 |

Applying the rule, with the gate comparisons made on exact fractions:

| keyword weight | overall recall@10 gate | identifier gate | filtered gate | overall MRR@10 |
|---:|---|---|---|---:|
| 1.0 | pass (343/360) | pass | pass | 0.7370 |
| 0.75 | pass (343/360) | pass | pass | 0.7405 |
| 0.5 | pass (343/360) | pass | pass | 0.7363 |
| 0.35 | pass (343/360) | pass | pass | 0.7531 |
| 0.25 | fail (341/360) | pass | pass | 0.7627 |

0.25 drops out on the overall gate (one more answer leaves the top 10). Of the four that keep every gate, 0.35 has the highest overall MRR@10, with no tie to break, so the rule chose it. Against equal weights it raised paraphrase MRR@10 from 0.41 to 0.48 and overall recall@5 from 0.84 to 0.85, with recall@10 unchanged. Even so, overall recall@5 (0.8472) stayed below semantic's (0.8861); only 0.25 brought it level (0.8889), and it fails the overall recall@10 gate. Hybrid therefore did not become the MCP default; `auto` below routes each query to hybrid or semantic instead.

The shipped weight is 1.0, not 0.35. The sweep measured hybrid serving every query, where a lower keyword weight protects natural-language questions. Under `auto`, hybrid serves only queries that carry an identifier-shaped token, where an exact keyword match is the strongest signal, and at 0.35 a thought only the keyword ranking finds can never reach the top 10 once the vector ranking has 30 candidates above it: a lone `SQLITE_BUSY` in a large vault could miss the one thought that contains it. Measured through `auto`, equal weights also rank better: overall MRR@10 0.8035 against 0.7951 at 0.35, recall unchanged. The table above stays as the record of the experiment.

To reproduce one grid point, set `HYBRID_KEYWORD_WEIGHT` and run the eval.

## Auto mode (the MCP default)

`auto` routes each query to one of the two rankings by the shape of its words, and is what `search_thoughts` runs when no `mode` is given (the `VaultStorage.search` default stays `semantic`). A query runs `hybrid` when any whitespace token is identifier-shaped and `semantic` otherwise. A token is identifier-shaped when, after stripping surrounding quotes, brackets and `,;!?`, it is at least two characters with a letter or digit in it and is a command-line flag (a run of `-` followed by a letter: `--no-verify`, `-k`), has a digit or an underscore (`v2`, `0.7.0`, `SQLITE_BUSY`), a dot, slash or colon between two letters or digits (`engram.lock`, `src/engram`), or a capital after its first character (`FastEmbed`, `ADR`). A word with inner hyphens (`read-only`) stays prose. The rule is `identifier_shaped` and `resolve_search_mode` in `src/engram/storage/fusion.py`; it was written before the queries' text was looked at, and the flag clause was added afterwards for a token family the first rule missed. The response's `search_mode` names the mode that ran, and `recency_half_life_days` applies only when the query routes to hybrid.

Routing of the 60 queries:

| Category | to hybrid | to semantic |
|---|---:|---:|
| `paraphrase` | 1 | 19 |
| `identifier` | 20 | 0 |
| `filtered` | 2 | 10 |
| `mixed` | 8 | 0 |

Measured 2026-10-15, same machine, hybrid at equal weights, before the top-rank bonus (see the next section; `auto` is unchanged by it):

| mode | category | queries | recall@5 | recall@10 | MRR@10 |
|---|---|---:|---:|---:|---:|
| semantic | paraphrase | 20 | 0.86 | 0.96 | 0.68 |
| semantic | identifier | 20 | 0.80 | 0.90 | 0.78 |
| semantic | filtered | 12 | 1.00 | 1.00 | 0.60 |
| semantic | mixed | 8 | 1.00 | 1.00 | 0.88 |
| semantic | overall | 60 | 0.89 | 0.95 | 0.72 |
| hybrid | overall | 60 | 0.84 | 0.95 | 0.74 |
| auto | paraphrase | 20 | 0.86 | 0.91 | 0.68 |
| auto | identifier | 20 | 0.97 | 1.00 | 1.00 |
| auto | filtered | 12 | 1.00 | 1.00 | 0.60 |
| auto | mixed | 8 | 1.00 | 1.00 | 0.94 |
| auto | overall | 60 | 0.94 | 0.97 | 0.80 |

Acceptance gates for the MCP default, `auto` against filter-correct semantic (exact fractions):

| Gate | Semantic | Auto | Result |
|---|---:|---:|---|
| overall recall@10: auto at least semantic | 343/360 (0.9528) | 349/360 (0.9694) | pass |
| `identifier` recall@10: auto above semantic | 9/10 | 1 | pass |
| `filtered` recall@10: auto at least semantic | 1 | 1 | pass |
| overall recall@5: auto at least semantic | 319/360 (0.8861) | 17/18 (0.9444) | pass |
| overall MRR@10: auto at least semantic | 289/400 (0.7225) | 1157/1440 (0.8035) | pass |

Reading it:

- Auto keeps semantic's ranking for natural-language queries and hybrid's for queries that name something exact, so it beats both on every overall metric.
- Every identifier query routes to hybrid, including the two whose only exact token is a command-line flag (`--no-verify`, `--force-with-lease`).
- The two filtered queries routed to hybrid (by "API") keep full recall.
- Known routing limit: a capitalised acronym routes a natural-language question to hybrid, and so does an abbreviation with an inner dot, such as "e.g." or "i.e." (a dot between two letters). The one paraphrase query routed to hybrid is routed by "HTTP"; it loses its answer, which vector search ranks 10th, as it does under hybrid, and that is the drop from 0.96 to 0.91 paraphrase recall@10. The rule is left as it is, since changing it to rescue one eval query would fit it to the eval. To rank such a question by meaning alone, pass `mode="semantic"`.

## Top-rank bonus and a cross-encoder reranker

Measured 2026-12-04 on a Linux machine that cannot download the pinned quantised model. These runs used an fp32 export of the same `BAAI/bge-small-en-v1.5` weights, with the same tokenizer, through the `embedder` argument of `run_eval`; it reproduces the 2026-10-15 tables to four places (semantic 0.8861 / 0.9528 / 0.7225, hybrid 0.8389 / 0.9528 / 0.7370, auto 0.9444 / 0.9694 / 0.8035). The pinned model was not re-run for these grids; rerun the eval on a machine that has it before reading the last digit.

### Top-rank bonus (shipped)

Reciprocal Rank Fusion lets a thought that both rankings placed in the middle overtake one that a single ranking placed first. `rrf_fuse` takes a `top_rank_bonus`: a thought adds the largest bonus that any ranking gave its position, and ranks past the list earn nothing. Hybrid passes `HYBRID_TOP_RANK_BONUS = (0.02, 0.01, 0.01)`; plain RRF with no bonus is the default.

The rule, fixed before the grid was read: keep a variant only if, on `auto`, overall recall@10 and MRR@10 do not drop and identifier and filtered recall@10 do not drop; among those, take the best hybrid MRR@10, and keep it only if that beats no bonus.

| bonus (rank 1 / ranks 2-3) | hybrid recall@5 | hybrid recall@10 | hybrid MRR@10 | auto recall@5 | auto recall@10 | auto MRR@10 |
|---|---:|---:|---:|---:|---:|---:|
| none | 0.8389 | 0.9528 | 0.7370 | 0.9444 | 0.9694 | 0.8035 |
| 0.05 / 0.02 | 0.8972 | 0.9528 | 0.7338 | 0.9361 | 0.9694 | 0.7924 |
| **0.02 / 0.01** | 0.8972 | 0.9528 | 0.7524 | 0.9444 | 0.9694 | 0.8035 |
| 0.01 / 0.005 | 0.8639 | 0.9528 | 0.7370 | 0.9444 | 0.9694 | 0.8035 |
| 0.005 / 0.0025 | 0.8472 | 0.9528 | 0.7371 | 0.9444 | 0.9694 | 0.8035 |

0.05 / 0.02 fails the `auto` MRR gate. 0.02 / 0.01 has the best hybrid MRR@10 of the rest. `auto` is unchanged, because its identifier queries already rank their answer first; the gain lands on an explicit `mode="hybrid"`, where recall@5 rises from 0.84 to 0.90 and MRR@10 from 0.737 to 0.752. Identifier and filtered recall@10 stay at 1.0 throughout.

### Cross-encoder reranker (not shipped)

Candidate: `Xenova/ms-marco-MiniLM-L-6-v2` through fastembed's `TextCrossEncoder`, scoring each (query, thought) pair over the top N of the mode's own ranking (with the bonus above), then cutting to 10. It runs on the device, but it was tested here against a copy whose file hashes could not be checked against the model's published source. Variants: N of 10, 20 or 30, reranking every query or skipping identifier-shaped ones.

The rule, fixed before the grid was read: keep it as an opt-in only if some variant raises `auto` overall MRR@10 by at least 0.02 without lowering overall, identifier or filtered recall@10.

| variant | auto recall@5 | auto recall@10 | auto MRR@10 | filtered recall@10 | ms per query |
|---|---:|---:|---:|---:|---:|
| none | 0.9444 | 0.9694 | 0.8035 | 1.0 | 0 |
| N10, all | 0.9139 | 0.9694 | 0.7921 | 1.0 | 126 |
| N10, skip identifiers | 0.9056 | 0.9694 | 0.7810 | 1.0 | 81 |
| N20, all | 0.8639 | 0.9361 | 0.7736 | 1.0 | 210 |
| N20, skip identifiers | 0.8556 | 0.9361 | 0.7625 | 1.0 | 145 |
| N30, all | 0.8306 | 0.9194 | 0.7700 | 0.9167 | 305 |
| N30, skip identifiers | 0.8222 | 0.9194 | 0.7589 | 0.9167 | 281 |

No variant passes: every one lowers `auto` MRR@10, and the deeper ones lower recall too. On explicit hybrid, N10 does raise MRR@10 (0.752 to 0.782) while lowering recall@5, which is not enough to ship a second model for. The reranker was trained on web search passages, and these thoughts are short first-person notes; a model fitted to this kind of text might do better, and this section is the baseline it would have to beat.

### Chunking long thoughts (not shipped)

The embedding model reads at most 512 tokens and drops the rest without a word, so a fact near the end of a long thought cannot reach its vector. The candidate split a long thought into windows of 400 tokens overlapping by 80 and scored it by its best window. Every corpus row above is one window, so this eval cannot move; the check was a separate corpus built before measuring: for each of the 60 queries, one thought made of 20 rows unrelated to it plus its answer, placed last ("late", past the 512-token window) or first ("early"). These thoughts run 624 to 731 tokens, about two windows each. Vector ranking only.

The rule, fixed before the run: ship only if "late" recall@10 rises by at least 0.2 and "early" recall@10 and MRR@10 drop by no more than 0.02.

| answer placed | ranking | recall@10 | MRR@10 |
|---|---|---:|---:|
| late | one vector, truncated | 0.0833 | 0.0332 |
| late | best of windows | 0.1500 | 0.0743 |
| early | one vector, truncated | 0.6667 | 0.4861 |
| early | best of windows | 0.6333 | 0.3126 |

It fails on both counts: "late" gains 0.07, and "early" MRR@10 falls by 0.17, because a window that holds only unrelated rows now competes on equal terms with the whole thought. A thought that matters for one fact is better captured as that fact. Long thoughts stay one vector, truncated; their full text is still found by keyword and hybrid search, which index every word.
