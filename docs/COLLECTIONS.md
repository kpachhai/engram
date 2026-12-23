# Collections

A collection is a folder engram searches but does not own: a repository's docs, a notes
folder, a set of runbooks. You declare it in your per-user config; engram indexes its text
files into a separate SQLite file and answers keyword searches over it. Nothing in a
collection becomes a thought, and engram never writes inside the folder. The decision and
its trade-offs are in [ADR 014](adr/014-external-collections.md).

Use a collection when the text already lives somewhere else and should stay there. Use a
thought when engram should keep it: a thought syncs, exports, links and appears in briefs;
a collection's text does none of those.

## Declaring a collection

Collections live in the `collections:` list of `~/.config/engram/config.yaml`:

```yaml
collections:
  - name: runbooks
    path: ~/work/runbooks
    contexts:
      "": operational runbooks for the billing service
      incidents: post-incident write-ups, newest first
  - name: hr-notes
    path: ~/notes/hr
    portability: block
    include: ["**/*.md"]
    exclude: ["drafts/**"]
```

| Field | Default | Meaning |
|---|---|---|
| `name` | required | Lower-case letters, digits, `-` and `_`, starting with a letter or digit, at most 64 characters. It also names the index file. |
| `path` | required | The folder. `~` is expanded. |
| `include` | `**/*.md`, `**/*.markdown`, `**/*.txt` | Glob patterns, relative to `path`, of the files to index. |
| `exclude` | none | Glob patterns of files to leave out, matched after `include`. |
| `portability` | `sensitive` | Decides whether a hit's text reaches an MCP client, through `mcp.withhold_bodies_for`. |
| `contexts` | none | A short description per path prefix, returned with every hit under it. `""` describes the whole collection. |
| `index_path` | `$XDG_CACHE_HOME/engram/collections/<name>.db` | Where the index lives. It may not sit inside the folder. |
| `max_file_bytes` | 1 MiB | Larger files are skipped and counted. |
| `max_files` | 10000 | A folder with more matching files is refused rather than indexed in part. |

In a glob, `*` and `?` stay within one path component, `**` crosses directories, and
brackets are literal: `*.md` matches `a.md` but not `x/a.md`, and `guides/**` matches
`guides/a/b.md` but not `guidesx/a.md`.

A context prefix matches whole path components: `incidents` describes
`incidents/2026-11.md`, never `incidents-old/a.md`. A hit under several prefixes carries
every matching description, widest first.

The config is refused when two collections share a name, or when a collection is, contains
or sits inside a vault on the `vaults:` list. The same overlap check runs again whenever a
collection is indexed or searched, against the vault being served as well, because a vault
opened with `--config` from outside the list is invisible to the config check.

After changing the list, stop the vault's daemon (`engram daemon stop`) so the server reads
it.

## Indexing

```bash
engram collections index            # every collection
engram collections index runbooks   # one
engram collections index --full     # rebuild from nothing
```

Indexing walks the folder and writes only the index. It does not follow symlinks, skips
hidden files and directories, skips files over `max_file_bytes` and files that are not
UTF-8 text, and counts each kind of skip in its report. A file is read again only when its
size or modification time changed; a file whose bytes are unchanged keeps its chunks. A
file that disappears or stops matching leaves the index. The whole run is one transaction,
so a failed run leaves the previous index as it was.

Markdown files are split at headings (a heading inside a fenced code block is code), then
every file is packed into chunks of whole paragraphs of at most 2000 characters, each
covering a contiguous run of lines.

The index file is readable by its owner alone. Two runs on one collection at once are
refused (`is being indexed by another process`). Moving the folder and indexing again
rebuilds the index, because an index records the folder it was built for.

Nothing indexes on its own: run `engram collections index` after the folder changes, or
from a scheduler of your choice. The index can therefore be older than the folder; every
search status and `engram collections list` show when it was built.

## Searching

From an MCP client, once `mcp.serve_search_collections: true` is set (below),
`search_collections(query, collections?, k?)`:

- `query`: the words to look for, at most 1000 characters. Keyword search (BM25, with
  stemming); a heading match counts double.
- `collections`: names to search; every collection when left out. An unknown name is
  refused with the names that exist.
- `k`: most hits to return, 1 to 50, default 10.

Each hit carries the collection, the file's path relative to the folder, the heading it
sits under, its line range, its text, its contexts and its portability. Several
collections' results are merged by rank, because BM25 scores from two indexes do not
share a scale. The response also carries a status per collection searched: when it was
indexed, how many files and chunks it holds, and, when it could not be searched, why (never
indexed, indexed for another folder or by another engram version, overlapping a vault). One
collection that cannot be searched does not stop the others.

From the terminal:

```bash
engram collections search "rotate the signing key"
engram collections search "rotate" -c runbooks -k 5 --json
engram collections list
```

`search` exits 1 when none of the selected collections could be searched; every
subcommand exits 2 on a config error, an unknown name or a bad argument.

The `search_collections` tool is off by default (it was on before 2.0). To offer it to
clients, add this to `~/.config/engram/config.yaml`:

```yaml
mcp:
  serve_search_collections: true
```

A running daemon keeps the tools it registered at start; run `engram daemon stop` after
changing the key, then restart the client. `engram collections` works either way.

## What a client sees

A collection's portability works like a thought's against `mcp.withhold_bodies_for`
([MODEL_BOUNDARY.md](MODEL_BOUNDARY.md)). Collections default to `sensitive`, so with the
default `withhold_bodies_for: [block]` their text reaches the client, and a `block`
collection's hits come back with their file and line range and the text replaced by
`[withheld: portability=block]` (the heading is withheld too). Add `sensitive` to
`withhold_bodies_for` to withhold the default tier as well.

`engram collections search` is your own terminal, so it shows every collection's text,
`block` included.

Collection text never enters a vault, a bundle, a sync, a team vault, `search_thoughts`,
`get_context` or `engram brief`.

## Doctor

`engram doctor` adds one `collection_indexes` row when at least one collection is
configured: FAIL when a collection overlaps a vault, WARN when one cannot be searched yet
(never indexed, or its folder is missing), OK otherwise. The row's detail names each
collection's state. With no collections configured there is no row.

## Limits

- Keyword search only. Collections have no embeddings, so a search for a synonym the text
  never uses finds nothing.
- Text files only. A PDF or an office document is not converted; it is skipped as not
  UTF-8 text, or left out by `include`.
- No watcher. The index is as fresh as the last `engram collections index`.
