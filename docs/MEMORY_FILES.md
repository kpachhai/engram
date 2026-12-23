# Memory files

Some clients give their model a file-shaped memory: a small directory under `/memories`
that it lists, reads and edits with six commands. engram serves that directory from a
vault, so a file the model writes there is a thought that engram searches, briefs from and
syncs like any other. Markdown stays the source of truth.

There are two ways in:

| You run | Use |
|---|---|
| An MCP client connected to `engram serve` | the `memory_files` tool, once turned on ([below](#over-mcp)) |
| Your own program on a model API whose memory tool runs client-side | `engram.adapters.memory_tool` |

Both run the same commands over the same files, so a file written one way is read the
other.

## The commands

| Command | Arguments | Does |
|---|---|---|
| `view` | `path`, optional `view_range: [start, end]` | Lists a directory one level deep, or shows a file numbered by line. `end` of `-1` reads to the end |
| `create` | `path`, `file_text` | Creates a file, or overwrites one. Missing directories need no creating |
| `str_replace` | `path`, `old_str`, `new_str` | Replaces text that occurs exactly once in the file |
| `insert` | `path`, `insert_line`, `insert_text` | Inserts a line after line `insert_line`; `0` puts it first |
| `delete` | `path` | Deletes a file, or a directory and every file under it |
| `rename` | `old_path`, `new_path` | Moves a file or a directory; the destination must not exist |

Every path is absolute and under `/memories`. A path that leaves it, including by `..`, is
refused. A refusal (a missing file, a string found twice, a file over the capture size limit)
comes back as text with an error flag, never as an exception, so the model can read it and
try again.

## What a file becomes

Each file is one `[Note]` thought with `source: memory-file`, the tag `memory-file`, and its
path as its `legacy_id`. Directories are not stored: a directory exists while a file sits
under it. Editing a file rewrites its thought in place, so its id and links survive. Renaming
changes only the `legacy_id`.

A new file is captured `sensitive` unless the caller says otherwise. A thought whose tier
is listed in `mcp.withhold_bodies_for` (by default `block`) is listed in `view` but its text
is never returned, and an edit that would need to read it is refused.

Two machines that each create the same path before they sync leave two thoughts with that
path. The earlier one is the file the commands read and edit; `delete` removes
both.

## Over MCP

The `memory_files` tool is off by default (it was on before 2.0). To offer it to clients,
add this to `~/.config/engram/config.yaml`:

```yaml
mcp:
  serve_memory_files: true
```

A running daemon keeps the tools it registered at start; run `engram daemon stop` after
changing the key, then restart the client.

```
memory_files(command="create", path="/memories/preferences.md", file_text="Aisle seats\n")
memory_files(command="view", path="/memories")
```

The tool returns `{text, is_error}` and acts on the primary vault. A read-only vault answers
`view` and refuses every change.

## From your own program

`MemoryToolHandler` takes a command as the `input` of the model's `tool_use` block, or as any
object with `model_dump()`, and returns the text for the `tool_result`. It imports no SDK.

```python
from engram.adapters.memory_tool import TOOL_DEFINITION, MemoryToolHandler

with MemoryToolHandler.open() as memory:  # the primary vault; open("name") for another
    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        tools=[dict(TOOL_DEFINITION)],
        messages=messages,
    )
    results = []
    for block in response.content:
        if block.type == "tool_use" and block.name == "memory":
            outcome = memory.result(block.input)
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": outcome.text,
                    "is_error": outcome.is_error,
                }
            )
```

An SDK that offers an abstract memory tool with one method per command can delegate to the
handler's methods of the same names (`view`, `create`, `str_replace`, `insert`, `delete`,
`rename`), each of which takes that SDK's command object.

`open()` reads the per-user config the CLI reads. It refuses with `VaultBusyError` while
`engram serve` or the daemon holds the vault, because two writers would race; a program
running beside a live server should use the MCP tool instead. A vault mounted
`role: read-only` is served read-only, and the vault's `withhold_bodies_for` applies.

To hand it a vault you already have open, construct it directly:

```python
memory = MemoryToolHandler(storage, embedder=embedder, portability="portable")
```

Without an embedder, files are stored with `embedding_status: pending` until
`engram doctor --repair`.
