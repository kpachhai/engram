# ADR 004 - Embedding model: BAAI/bge-small-en-v1.5 via FastEmbed

## Status

Accepted.

## Context

engram needs an embedding model for semantic search. The candidates are many (hosted APIs such as OpenAI, Cohere, Voyage and Jina; open models such as the BGE family, MiniLM and GTE). The right answer depends on what engram optimises for: one user, roughly 10K-100K thoughts, on the laptop they already have.

Constraints:

* **Local-only inference.** Embedding text must not send it anywhere. That rules out every hosted API.
* **Fast cold start.** `engram serve` must answer MCP `initialize` within about two seconds, so the model cannot be on the startup path.
* **Small footprint.** The model is the largest part of the install; it should stay around 130MB.
* **CPU-only inference.** No GPU dependency.
* **Quality sufficient for personal-scale search.** This is not a web-scale retrieval system.

## Decision

engram ships `BAAI/bge-small-en-v1.5` as the default embedding model, run through the `fastembed` library (ONNX runtime).

* **Dimensionality:** 384.
* **Quality:** competitive on MTEB at its size tier; measured on engram's own retrieval benchmark in `docs/RETRIEVAL_EVAL.md`.
* **Footprint:** about 130MB on disk.
* **Inference:** ONNX runtime, CPU only.
* **License:** MIT, compatible with engram's Apache-2.0.
* **Download:** the weights download only when the user runs `engram doctor --download-model`, into a persistent per-user folder, and every file is checked against a SHA-256 manifest pinned in `src/engram/embedding/model_hashes.py`. A load never downloads; a missing or mismatched file raises an error that names the download command.

The model is **lazy-loaded on first use** under a `threading.Lock`, so MCP `initialize` stays fast. The first capture or search after a cold start absorbs the load; later calls hit the in-memory model. Under daemon mode (ADR 008) the daemon holds the loaded model across client sessions.

## Consequences

### Positive

* No network traffic at runtime, and none at all after the one explicit download.
* Cold start fits the `initialize` budget because model load is deferred.
* 384 dimensions keep the index small: 10K vectors fit in under 16MB at float32.
* Switching models means setting the embedding model in the vault config and running `engram reindex --full`. The index records the model name, so opening it with a mismatched model raises a clear error pointing at that command.

### Negative

* English-tuned. Multilingual users would want a multilingual model such as `BAAI/bge-m3`; the model is configurable, at the cost of a reindex and a much larger download.
* ONNX runtime stopped shipping Intel Mac (and macOS 13) wheels after 1.23, so engram pins `onnxruntime>=1.17,<1.24` to keep Intel Macs supported. The pin also sets the Python ceiling (3.11-3.13) until it lifts.
* "Quality sufficient" is a judgement backed by the personal-scale use case. A corpus of millions of thoughts would push toward a larger model and a new latency budget.

## Alternatives considered

* **OpenAI text-embedding-3-small or -large (hosted)** - rejected. Network egress, and vendor lock-in on a piece of the stack engram wants to control.
* **`all-MiniLM-L6-v2` via sentence-transformers** - viable and smaller, older quality. BGE small is near parity at a comparable footprint.
* **`BAAI/bge-m3` (multilingual) as the default** - rejected; about 2GB on disk. Available as a configured swap.
* **Embeddings from a local model server (for example through Ollama)** - rejected as the default: it adds a second program to install and run, where installing engram should be self-contained.

## References

* `src/engram/embedding/fastembed.py` - `FastEmbedProvider`.
* `src/engram/embedding/protocol.py` - the `EmbeddingProvider` Protocol, so the storage layer never imports the concrete provider.
* `src/engram/embedding/model_hashes.py` - the pinned SHA-256 manifest.
