# ADR 015 - Documents, pages and voice memos are ingested as markdown thoughts

## Status

Accepted.

## Context

A good part of what someone wants their assistant to remember arrives as a file: a PDF a
colleague sent, a slide deck, a spreadsheet, a saved web page, a voice memo recorded on a
walk. Without a way to ingest it, the only route in is for a client's model to read the file and capture what it
judged worth keeping, which leaves the original's wording behind and costs the model a read
of every page.

[ADR 014](014-external-collections.md) covers folders that keep changing and that engram
should search without owning. This is the other case: a document the person wants turned
into thoughts once, kept in the vault, synced and exported like anything else they captured.

Constraints that shaped the design:

1. **Pinned invariant 1.** Markdown is the source of truth. What lands in the vault must be
   markdown a person can read and edit, not a binary copy of the original.
2. **Pinned invariant 2.** engram calls no model and nothing new reaches the network on its
   own. A converter that sends a file to a web service, or a model that downloads itself on
   first use, is out.
3. **Pinned invariant 3.** A document someone drops in is at least as private as a thought
   they typed, and usually more.
4. **The base install stays small.** Document parsers pull in a long tail of packages; a
   person who never ingests a file should not install them.
5. **Additive wire changes** (ADR 002).

## Decision

1. **A command, never an MCP tool.** `engram ingest` runs at the person's own terminal and
   reads only what they name there. A client's model cannot ask engram to open a path or
   fetch a URL: a tool that did would let any text the model reads, a web page or an email,
   steer engram to a file on the machine.
2. **Behind two optional extras.** `engram-mcp-server[ingest]` installs markitdown with only
   the extras whose converters read a local file (`docx`, `outlook`, `pdf`, `pptx`, `xls`,
   `xlsx`). `engram-mcp-server[voice]` installs faster-whisper. Neither is imported until a
   document or memo is converted, and `import engram` never imports the ingest package, so
   the base install neither needs nor loads them. `tests/ingest/test_extras.py` fails the
   lock when a network-bound markitdown extra appears in it.
3. **One local converter per file type, from an allowlist.** markitdown is built with its
   built-ins and plugins off and handed the one converter `CONVERTER_FOR` names for the
   file's extension. Its audio, image, YouTube, Wikipedia, Bing, zip and Azure converters are
   never registered, and a test proves the allowlist and that list do not meet. Conversion
   is always from bytes engram has already read, never from a path or a URI, so markitdown
   opens no file or connection of its own. A file that fails its converter fails; no other
   converter, plain text least of all, gets to take it and store its raw bytes as text.
4. **Only the converted markdown is stored.** The original file is not copied into the
   vault. The markdown is split at headings, then paragraphs, then lines, into parts of at
   most 24,000 characters, each a thought of its own (`Artifact`, or `Note` for a voice
   memo), so search finds the passage rather than the document and the embedder sees every
   part. Parts after the first link to it. A document that would become more than
   `--max-parts` parts (40 by default) is refused rather than half-ingested.
5. **`sensitive` by default, with provenance.** Every part is captured with the `ingest`
   source, the `ingested` tag and `sensitive` portability unless `--portability` says
   otherwise, and carries one provenance source: the file's name (never its path) with the
   sha256 of its bytes, or the URL the page was finally served from. Ingesting the same
   document again yields the same parts, which the vault recognises as duplicates.
6. **Every write goes through `engram serve`.** Parts are captured with `capture_thought`
   over the same server path as any client capture, so the vault lock, the block routing,
   the embedder and the index behave exactly as they do for a capture from a model.
7. **A URL is fetched only when the person types it.** A plain GET over http or https,
   following at most five redirects, each one checked again: it stays on http or https,
   and a page served over https never redirects to plain http. The body is read in a stream
   and the fetch stops at the size cap whatever the server declared. A URL carrying a user
   name or password is refused, because the credentials would land in the provenance.
   Nothing reads a URL out of a document and fetches it.
8. **The inbox is confined to itself.** `--inbox` reads only regular files directly inside
   one folder, each opened relative to it with `O_NOFOLLOW`; a symlink, subdirectory or
   hidden file is never read. A file still being written waits for a later pass. A file
   taken in moves to `.ingested/`, one that failed to `.failed/` beside a note saying why.
   The folder may not be, contain or sit inside a vault, so an inbox can never read a
   vault's own files. It runs in the `engram ingest` process, never in the vault's daemon,
   so untrusted documents are parsed away from the process that holds the vault.
9. **Voice memos are transcribed on this machine, and the model downloads only when asked.**
   `engram ingest --download-voice-model SIZE` fetches a faster-whisper model and writes the
   sha256 of each file beside it; nothing else ever downloads one. A load reads that one
   directory, refuses a directory missing a file the load needs (without `tokenizer.json`
   faster-whisper would fetch one from the Hub) or a file whose hash no longer matches, and
   tells the Hub client it is offline while the model loads.

## Alternatives considered

- **An MCP tool that ingests a path or URL.** Rejected for the reason in decision 1: the
  person decides what engram reads, never text a model happened to read.
- **Store the original file beside its markdown.** Rejected: binary blobs in a git-synced
  vault, a second copy that bundles and team vaults would have to police, and nothing a
  search or a brief could use.
- **Let markitdown pick a converter.** Rejected: its default list tries converters in turn,
  and the last resort is plain text, which stored a corrupt `.docx` as its raw bytes during
  testing. One converter per type fails loudly instead.
- **Ingest as a collection (ADR 014).** Rejected for this case: a collection is for a folder
  that keeps changing and that engram never owns. An ingested document is meant to become
  the person's own thoughts, synced and exported with the rest.
- **Download the voice model on first use, as faster-whisper does by default.** Rejected
  under invariant 2: a model download is a decision the person makes, as with the embedder.

## Consequences

- `engram ingest` is a CLI command; the MCP surface has no ingest tool.
- The base install gains no dependency. `pip install 'engram-mcp-server[ingest]'` (and
  `[voice]` for memos) is the opt-in, and `engram ingest` names the missing extra when one
  is needed.
- An ingested document is an ordinary set of thoughts: it syncs, exports, appears in search
  and briefs by its portability, and can be edited or deleted like any other.
- `engram doctor` has no ingest row. Ingest keeps no state of its own beyond the inbox's
  `.ingested/` and `.failed/` folders and an optional voice model, which its own command
  checks on every load.
- Known limits: the old `.xls` and Outlook `.msg` converters are tested on their error path
  only, voice transcription is tested against a stub model, and in source mode a `serve`
  process that dies mid-run fails each later source quickly rather than restarting it.
