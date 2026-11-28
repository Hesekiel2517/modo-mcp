# Verified Modo behaviour

Observations from driving Modo 17.1 (Python 3.10) through the bridge. Each one
cost a crash, a hang or a wrong guess to find. Shipped with the server and
always merged into the knowledge index.

## Geometry edits need a command execution context

Mesh edits are only legal while a command is executing. Outside one -- in an
idle callback, a timer, a listener -- a LayerScan cannot be opened for any
mesh, and forcing the edit anyway can crash Modo. Scene-modifying commands must
declare `lx.symbol.fCMD_MODEL | lx.symbol.fCMD_UNDO` in `cmd_Flags()`; a command
declared `fCMD_UI` tells Modo it will not touch the scene. The bridge runs every
job inside `mcpBridge.exec` for exactly this reason, so code sent through
modo_run_python can edit geometry normally.

## Modal dialogs block the main thread

A failed command normally opens a modal requester. Modo's main thread waits on
it -- and that is the thread the bridge executes on, so the bridge stops
answering until someone clicks OK. Prefix commands with `!!` to get an error
return instead of a dialog. The bridge patches `lx.eval`/`lx.evalN` during each
operation to do this automatically, including for code sent through
modo_run_python.

## Rejected arguments open dialogs too

Passing an argument a command does not declare fails with "Command does not
have an argument named ..." -- as a dialog when not suppressed. Check the real
signature with modo_get_command_info before using a command for the first
time. Two cases hit in practice on 17.1:

- `gl.snapshot` takes a filename only. No width or height arguments; the
  image is the current viewport size.
- `render.animation` does not accept `first:`/`last:`. Set the frame with
  `select.time <frame>` and call `render`.

## Command introspection: the real query forms

Verified live on Modo 17.1. The plausible-looking forms `command.name ? all`
and `cmd.argNames` do not exist and fail with "command argument parsing
failed".

- All command names: `query commandservice commands ?` (about 3600 on 17.1)
- Per command: `query commandservice command.<attr> ? {name}` (braces
  optional), with `username`, `desc`, `tooltip`, `help`, `example`, `flags`
- Per argument, one list for all arguments at once: `command.argNames`,
  `command.argUsernames`, `command.argTypes`, `command.argTypeNames`,
  `command.argDescs`, `command.argFlags`, `command.argExamples`
- `command.argFlags` bits: 1 = optional (`fCMDARG_OPTIONAL`), 2 = queryable
  (`fCMDARG_QUERY`), 4 = read-only, 8 = variable, 64 = hidden. An argument
  without bit 1 is required.

## Per-command queries for unknown names crash Modo

Observed twice on Modo 17.1 (2026-10-07): a per-command query with a command
name that does not exist, for example
`query commandservice command.username ? {no.such.command}`, crashes Modo.
It does not fail with an error and `!!` does not help. Only query names that
are in `query commandservice commands ?` (that list query is safe). The
bridge enforces this: it refuses such queries for unverified names, including
inside `modo_run_python`. `modo_get_command_info` and `modo_find_commands`
only query verified names and are the safe way to look a command up.

## Modelling tools are not commands

Bevel, extrude, primitives and transforms are tools. They do not appear in
`query commandservice commands ?` -- on 17.1 `poly.bevel` is not a command,
and `poly.bevel inset:0.01` fails. Verified pattern, as used in the bundled
pushingpoints and Luxology scripts:

```python
lx.eval("tool.set prim.cube on")
lx.eval("tool.reset prim.cube")
lx.eval("tool.setAttr prim.cube sizeX 1.0")
lx.eval("tool.doApply")
lx.eval("tool.set prim.cube off")
```

Use `tool.setAttr`, not `tool.attr`: on 17.1 a distance set with `tool.attr`
reads back correctly while the tool ignores it (see "Modo 17.1 bugs and
pitfalls"). `tool.apply` also occurs in those scripts.

Tools cannot be listed through the command service, but the Host service
lists all of them (325 on 17.1), and spawning one exposes its attributes with
types and defaults:

```python
host = lx.service.Host()
names = [host.ServerByIndex(lx.symbol.u_TOOL, i).Name()
         for i in range(host.NumServers(lx.symbol.u_TOOL))]
attrs = lx.object.Attributes(
    host.LookupServer(lx.symbol.u_TOOL, "poly.bevel", 0).Spawn())
[(attrs.Name(i), attrs.TypeName(i)) for i in range(attrs.Count())]
```

poly.bevel has 28 attributes, among them `inset`, `shift` (distance) and
`segs` (integer). Distances are in metres. `modo_get_command_info` does this
automatically for any tool name.

## Item creation

There is no `mesh.new` or `<type>.new` for items: items are created with
`item.create <type>`, for example `item.create mesh` or `item.create locator`.

## Unknown commandservice attributes raise dialogs

`query commandservice <attribute> ? ...` with an attribute that does not exist
fails with "ScriptQuery: Unknown attribute" as a dialog. Not every attribute
name one might expect exists; probe with `!!` and treat a failure as "not
available" rather than as an error.

## deformer.freeze is unstable

Observed to fail intermittently and to crash Modo when run through the bridge.
The trigger has not been isolated. Save the scene first and run it on its own,
not inside a longer script. The server asks for confirmation
(acknowledge_risk=true) before running it.

## Custom command names use exactly one dot

Every command in the reference kits follows `category.name` (item.create,
poly.bevel, playblast.run). Names with two dots are outside the convention;
the bridge's own commands are `mcpBridge.start`, `mcpBridge.stop`,
`mcpBridge.status`, `mcpBridge.pump`, `mcpBridge.exec`, `mcpBridge.execRead`.

## Kit configuration for Python plugins

A kit's index.cfg must `<import>Scripts</import>` so Modo scans
`Scripts/lxserv` for Python plugins. `<atom type="Extensions64"><list
type="AutoScan">` is for compiled binary plugins and does not register Python
commands; using it produces "Unknown Command". Kits need a Modo restart to
load (`restart="YES"` in the .lpk index.xml).

## Heavy imports at plugin scan time

Importing large modules at the top level of an lxserv file, while Modo parses
the kit at startup, has been observed to crash Modo on Windows. Defer them to
the first command execution.

## GIL deadlock with Python-based mesh operations

`liblxPython3` does not release the GIL while `lx.eval` waits inside Modo. If
a command waits for scene evaluation (`scene.new`, `scene.open`,
`scene.close`, time changes, viewport framing, deletions) while an evaluation
thread runs a Python mesh operation, the two threads wait on each other
forever and Modo must be force-quit. It is a race; most calls succeed.
Observed three times on 17.1 with the qkCableKit. The same command chosen
from the menu is safe, because no Python holds the GIL while it waits.
Keep such commands out of long Python scripts: one per call, last in a task.

## Modo's telnet server listens on all interfaces

`telnet.listen port raw open` exists on 17.1 and executes commands natively,
but binds to every network interface (`*:port`), has no password and no
option to restrict it to localhost. Anyone on the same network can send it
commands, including script calls, while it is open. `cmdpipe.listen` fails on
macOS.
