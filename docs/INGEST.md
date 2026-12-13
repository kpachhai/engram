# Ingesting documents, pages and voice memos

`engram ingest` turns a file you name, a URL you type, the files in an inbox folder or a
voice memo into thoughts. It converts the source to markdown on your machine, splits it
into parts and captures each part through `engram serve`. Only the converted markdown is
stored; the original file never enters the vault. The design and its reasons are in
[ADR 015](adr/015-ingest.md).

It is a command, never an MCP tool: a client's model cannot ask engram to read a file or
fetch a page.

## Install

Ingest is optional and the base install carries none of it. Add the extras you want:

```bash
uv tool install --force 'engram-mcp-server[ingest] @ git+ssh://git@github.com/kpachhai/engram@v1.0.1'        # documents and web pages  # pii-allow:repo-url
uv tool install --force 'engram-mcp-server[ingest,voice] @ git+ssh://git@github.com/kpachhai/engram@v1.0.1'  # and voice memos  # pii-allow:repo-url
```

Without the extra, `engram ingest` stops and names the one to install.

## Files and pages

```bash
engram ingest notes/design-review.pdf slides.pptx
engram ingest https://example.com/handbook --tag handbook
engram ingest report.docx --dry-run          # convert and print; capture nothing
```

Each source becomes one or more thoughts:

- A document is an `[Artifact]`, a voice memo a `[Note]`.
- The text is split at headings, then paragraphs, then lines, into parts of at most
  24,000 characters. Each part is a thought headed `# <title> (part 2 of 5)`, and parts
  after the first link to it. A document that would become more than `--max-parts` parts
  (40 by default) is refused, not half-ingested.
- Every part is tagged `ingested` (and `voice` for a memo), plus any `--tag` you add, and
  carries the source `ingest`.
- Every part records where it came from in its provenance `sources`: the file's name and
  the sha256 of its bytes (never its path), or the URL the page was served from. See
  [PROVENANCE.md](PROVENANCE.md).
- Ingesting the same document again produces the same parts, which the vault recognises
  as duplicates.

The types engram converts, each with one converter that reads only the bytes it is given:

| Type | Extensions |
|---|---|
| Text and markdown | `.md` `.markdown` `.txt` `.text` `.json` |
| Web pages and feeds | `.html` `.htm` `.xhtml` `.rss` `.atom` |
| Office | `.docx` `.xlsx` `.xls` `.pptx` `.msg` |
| Other documents | `.pdf` `.epub` `.ipynb` `.csv` |
| Voice memos (`[voice]` extra) | `.m4a` `.mp3` `.wav` `.ogg` `.oga` `.opus` `.flac` `.webm` `.aac` |

A file of any other type is refused. A file that its converter cannot read fails; it is
never stored as raw text instead. Images, zip archives and markitdown's web-service
converters (speech, image captions, YouTube, Wikipedia, Bing, Azure) are never used.

Files larger than `--max-bytes` (50 MiB by default) are refused before they are read.
A `.docx`, `.xlsx`, `.pptx` or `.epub` is a zip archive inside; one whose members add up
to more than ten times `--max-bytes` uncompressed is refused before it is unpacked, so a
small file cannot inflate into gigabytes while it is parsed.

`.xls` (Excel 97) is read through pandas' xlrd engine, which pandas has deprecated. A pandas
release that drops the engine stops `.xls` ingest; `tests/ingest/test_convert.py` converts a
real `.xls` so that upgrade fails the suite rather than a user's file. Save the workbook as
`.xlsx` if it fails.

### URLs

A URL is fetched only when you type it on the command line; nothing reads a link out of a
document and follows it. The fetch is one GET over http or https, follows at most five
redirects, never drops from https to plain http, and stops as soon as the body passes the
`--max-bytes` cap, the same one files get. A URL with a user name or password in it is
refused, because the credentials would be stored in the thought's provenance. The fragment
(`#section`) is dropped.

## Portability

Ingested thoughts are `sensitive` unless you say otherwise:

```bash
engram ingest contract.pdf                       # sensitive
engram ingest public-talk.pptx --portability portable
engram ingest medical-letter.pdf --portability block
```

`sensitive` keeps them out of cross-vault search and briefs unless a caller asks for them;
`block` keeps them in this vault for good. See [MODEL_BOUNDARY.md](MODEL_BOUNDARY.md#portability).

## The inbox

Drop files into one folder and take them in later:

```bash
engram ingest --inbox                  # one pass
engram ingest --inbox --watch          # a pass every --interval seconds, until Ctrl-C
engram ingest --inbox --inbox-dir ~/Drop
```

The default folder is `inbox/` under engram's data directory:
`~/Library/Application Support/engram/inbox` on macOS,
`$XDG_DATA_HOME/engram/inbox` (default `~/.local/share/engram/inbox`) elsewhere. It is
created readable by you alone.

- Only regular files directly inside the folder are read. Symlinks, subdirectories and
  hidden files are left alone and never followed.
- A file still being written (a browser's `.crdownload` or `.part`, or one modified within
  the last `--settle` seconds, 5 by default) waits for a later pass.
- A file taken in moves to `.ingested/`. One that failed moves to `.failed/`, beside a
  note saying why. Neither is read again; move a file back out to retry it.
- The folder may not be, contain or sit inside a vault.

The inbox runs in the `engram ingest` process you start, not in the vault's daemon.

## Voice memos

Transcription runs on your machine with faster-whisper. The model is downloaded once, by
you, and never on first use:

```bash
engram ingest --download-voice-model base     # about 145 MB, multilingual
engram ingest memo.m4a
```

Sizes: `tiny`, `base` (the default), `small`, `medium`, `large-v3`, `turbo`, and the
English-only `tiny.en`, `base.en`, `small.en`, `medium.en`. Choose one at ingest time with
`--voice-model`. Models live in `whisper/` beside the embedding model (see
[MODEL_BOUNDARY.md](MODEL_BOUNDARY.md#what-runs-on-your-machine)), or under
`--voice-model-dir`.

The download records each file's sha256 beside the model. Every load checks those hashes,
refuses a directory missing a file the load needs, and runs with the Hugging Face client
set offline, so a transcription never reaches the network.

## Output and exit codes

`--json` prints a list with one object per source: its status, title, part count and the
ids of the thoughts it became. The command exits 0 when every source was ingested, 1 when
any failed (the others are still captured), and 2 on a bad argument or a config error. A
document that fails partway leaves the parts it already captured; ingesting it again adds
the rest and recognises the parts already there.

Like every other capture, the thoughts go through `engram serve`, so the daemon can stay
running while you ingest.
