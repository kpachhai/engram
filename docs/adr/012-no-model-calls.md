# ADR 012 - engram calls no model

## Status

Accepted.

## Context

engram is installed as an MCP server, so a model is already in the loop: the client's. Many
features of a memory system invite a second model call of its own - summarising a thought,
synthesising an answer across several, judging whether two thoughts contradict each other,
drafting a merge, extracting memories from a transcript. Each such call would add a vendor
dependency, a network path out of the machine, credentials and a cost cap the user has to
secure, a portability gate deciding which thoughts each provider may read, and failure modes
of its own. And each duplicates judgement the client's model can already make.

## Decision

engram calls no model and imports no vendor SDK. The only model it runs is the on-device
embedder (FastEmbed, `BAAI/bge-small-en-v1.5`, ADR 004), pinned by hash, whose weights
download only on `engram doctor --download-model`, into a persistent per-user folder.

Where judgement is useful, the pattern is **serve, then record**: engram serves the material,
the MCP client's model judges, and engram records what the client sends back. Where that
pattern does not fit, engram does without the feature.

| Where a model's judgement helps | What engram does |
|---|---|
| Summarising or synthesising thoughts | The client summarises what `search_thoughts`, `fetch` and `get_context` return. |
| Contradiction candidates | `engram consolidate` reports pairs in a similarity band, unjudged (ADR 009). |
| Merging near-duplicates | Clusters are reported for review; engram writes no merged draft (ADR 009). |
| Proposing memories from a transcript | Fixed-rule extractors, plus client proposals that must quote the transcript (ADR 011). |
| Checking a thought against its sources | The client checks; `verify_thought` records that it did (ADR 013). |

## Enforcement

- `tests/test_no_vendor_sdks.py` fails when a vendor SDK is declared as a dependency or
  imported anywhere under `src/`.
- The offline guard in `tests/conftest.py` fails any non-`integration` test, or any child
  process it starts, that opens an internet socket or resolves a name.

## Consequences

- Portability governs where a thought goes rather than which provider may read it: `block`
  never leaves its vault, and `sensitive` stays out of cross-vault search and `get_context`
  unless asked for. `mcp.withhold_bodies_for` is the way to keep a tier's text out of the
  client's model (`docs/MODEL_BOUNDARY.md`).
- Features that want a model's judgement grow as serve-then-record tools, so the client
  supplies the model and engram keeps the record.
- engram has no provider configuration, no API keys and no per-day cost to track.
