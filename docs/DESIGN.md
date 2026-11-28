# Design notes

How the bridge works and why it is built the way it is. Most of these
decisions were forced by something going wrong in a live Modo session; the
reasoning is kept here so the constraints are not rediscovered the hard way.

## Architecture

```
LLM client  --MCP/stdio-->  modo_mcp  --NDJSON/TCP-->  mcp_bridge kit
                           (Python 3.10+)  127.0.0.1    (Modo's Python: 3.10 on 17.1)
                                                        socket thread
                                                             | queue
                                                        main thread -> lx / modo
```

The **kit** runs inside Modo: a localhost socket listener, a job queue, and a
pump that executes jobs on Modo's main thread. It is stdlib-only and Python 3.9
compatible because it runs in Modo's bundled interpreter (3.10 on Modo 17.1,
3.9 on Modo 16).

The **server** is an ordinary Python package. It defines the MCP tools,
validates input, checks Python code against the interpreter version the kit reports before
sending it,
shapes responses for an LLM context budget, and owns the knowledge index. The
index never crosses the socket.

Binary data does not cross the socket either: screenshots and renders are
written to a temp file by the kit and read back by the server, so both halves
must share a filesystem.

## Main-thread pumping and the command context

Two separate constraints, both non-negotiable.

**Thread safety.** Modo's API is not thread-safe. The socket thread never
touches `lx`; it queues work that the main thread executes.

**Command context.** Modo only permits geometry edits inside a command
execution context. Outside one, a `LayerScan` cannot be opened for *any* mesh,
and pushing the edit through anyway can take the application down. An idle
callback is not such a context — so the idle visitor does not run jobs itself.
It fires `mcpBridge.exec`, declared `fCMD_MODEL | fCMD_UNDO`, and that command
drains one job. Read-only work goes through `mcpBridge.execRead` (`fCMD_UI`)
so querying the scene adds no undo entries.

`mcpBridge.status` reports `command_context`. If it ever reads `false`, the
executor command did not run the queued job — the kit halves are out of step.
Reload with `mcpBridge.start reload:true`. Mesh edits fail in that state, but
they fail visibly rather than stalling.

If `pump=manual`, bind `mcpBridge.pump` to a key or a form button — it carries
the same model flags, so manual pumping supports geometry edits too.

## Modal dialogs

Every command run during an operation is prefixed with `!!`, the convention
used throughout the reference kits to suppress dialogs. This matters more here
than in a normal script: a modal dialog blocks Modo's main thread, which is the
thread the bridge executes jobs on. The bridge stops answering entirely and
only a human clicking OK in Modo can release it. An error return is strictly
better than a hung bridge.

Wrapping only the bridge's own calls was not enough — code sent through
`modo_run_python` calls `lx.eval` itself, and injecting a wrapper into the
execution namespace does not help because that code usually does its own
`import lx`. So `lx.eval`/`lx.evalN` are patched for the duration of each
operation and restored afterwards. Safe because bridge jobs are serialised on
the main thread. The one exception is the `query <service>` form, left
untouched so command introspection — which the model depends on for
correctness — keeps working exactly as before.

The same reasoning drives `modo_capture_viewport`: it asks the command service
what arguments `gl.snapshot` actually takes and builds the command from that,
rather than guessing. Guessed arguments are rejected, and a rejection opens a
dialog. If the command has no size arguments on your build, the response says
so instead of implying the requested size was honoured.

## Crash forensics

The kit writes every operation to `~/.modo_mcp/bridge.log` and fsyncs *before*
running it. A hard crash takes the event log and the socket with it; this file
survives. An `op_start` with no matching `op_ok` means Modo died inside that
operation -- usually the executed code rather than the transport.

The pump runs one job per idle tick and refuses re-entry. A long job can cause
Modo to service its event loop, firing the idle visitor again while the first
job is still running; Modo commands nested inside one another crash the
application.

## Known-unstable commands

`server/modo_mcp/risky.py` lists commands observed to crash Modo. The server
refuses them on the first attempt and asks for the scene to be saved and the
call repeated with `acknowledge_risk=true`. A crash loses every unsaved change,
so one extra round trip is the cheaper failure. The same entries are indexed
as facts, so `modo_search_examples` surfaces them as well.

## Why the index matters

This is the one place where a Modo MCP has to work harder than a Blender one.
Models know `bpy` well because the web is full of it; Modo's API is thinly
represented in training data, so a model will confidently invent command names
and argument spellings.

Three mechanisms push back:

- **`modo_get_command_info`** reads Modo's live command service. Argument names
  and types come from the running application, not from recall.
- **`modo_find_commands`** covers "I don't even know what it's called", and a
  failed command suggests near-miss names automatically.
- **`modo_search_examples`** searches your own corpus in four categories:
  `script` (lx.eval idioms), `plugin` (lxserv patterns), `sdk` (real signatures
  from the bundled `modo/`/`lxu/` sources), and `facts` — notes mined from
  project `CLAUDE.md`/README files recording what was actually tested against
  Modo. That last category is knowledge no model can have.

Indexing the two reference repos yields ~3 600 documents. BM25, pure stdlib, no
embedding service.

Check the `sdk` count after building: it should be in the thousands. `--scripts`
is searched recursively, so pointing at a kit root or at the `Scripts` folder
itself both work — but if `sdk` comes back as 0, that path contains no `modo/`
or `lxu/` and the index is missing its most valuable half. The builder warns
when this happens.

Facts shipped with the server live in `server/modo_mcp/knowledge/facts/` and
are merged into every index at load time, so a new release reaches users
without a rebuild.

## Running against a local model

The defaults assume a large context window. For a locally hosted model, trim
both the response size and the tool surface:

```json
{
  "mcpServers": {
    "modo": {
      "command": "modo-mcp",
      "env": {
        "MODO_MCP_INDEX": "/home/you/.modo_mcp/index.json",
        "MODO_MCP_MAX_CHARS": "10000",
        "MODO_MCP_ALLOW_CAPTURE": "0"
      }
    }
  }
}
```

LM Studio reads the same `mcpServers` shape from `~/.lmstudio/mcp.json`, so the
block transfers unchanged.

`MODO_MCP_ALLOW_CAPTURE=0` matters for text-only models: `modo_capture_viewport`
can only return an image, and some clients error on image content rather than
skipping it. Dropping it costs the visual verification loop, so prefer keeping
it on with a vision-capable model.

Expect single clear steps ("list the meshes", "set rough to 0.4 on mat001") to
work well below frontier scale, and long autonomous chains to need more model.
`modo_search_examples` and `modo_get_command_info` help most here — they replace
recall the model does not have.

## Ported code

The scene walker and channel reader come from [**ShaderTreeToUSD**](https://github.com/SylvainBergeon/ShaderTreeToUSD) by
Sylvain Bergeon, generalised
from shader-tree-only to any item hierarchy. Carried over deliberately:

- `ChannelTriple` handling, including the `name.split(".")[0]` step without
  which a triple is read as three separate channels;
- gradient channels read via `modo.Channel.envelope`, because `modo/channel.py`
  uses the SETUP action for gradstack channels — a workaround for a real Modo
  bug where keyframe edits are lost on reopen;
- independent per-component key lists for RGB(A) gradients, alpha read as a
  fourth channel;
- `shadeLoc` item-graph traversal, which pulls in texture locators and image
  stills that a plain child walk cannot see.

Two deliberate departures: failures return structured `{"error", "traceback"}`
instead of the string `"There was an error!"` (a model needs the real reason),
and the `sTYPE_COLOR1` branch is fixed — upstream referenced an undefined
`matrix` local and built a bogus `Matrix4`, raising a `NameError` that the bare
`except` swallowed, so colour storage channels silently exported as errors.

`ShaderFilters/filters.py` is revived as `filters_table.py`. It had gone unused
upstream (its `preFilterChannels` flag no longer existed) and now serves as the
default channel view, extended with entries for non-shader item types.
