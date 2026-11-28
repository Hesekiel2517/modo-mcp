# Modo 17.1 bugs and pitfalls, with workarounds

Collected in October 2026 from the bridge's forensic log (several thousand
operations), macOS crash reports matched against that log, live tests through
the bridge on Modo 17.1v1 (macOS), notes kept while developing other Python
kits, and scripted test runs observed live through the MCP server. Entries say where they come from. "Community" entries were reported
by others (PixelFondue Discord) and have not been reproduced here.

## Modo 17.1 runs Python 3.10, not 3.9

Verified 2026-10-08: `sys.version` is 3.10.10 in Modo 17.1v1 (Modo 16 ships
3.9). Match statements and `X | Y` type unions work. Kits that ship compiled
wheels need cp310 builds. The bridge reports the version in its handshake and
`modo_bridge_status`, and checks code against it.

## No lzma in Modo's Python

Verified: `import lzma` fails with "No module named '_lzma'"; bz2, gzip and
zipfile work. Use `zipfile.ZIP_DEFLATED`, gzip or bz2 for archives, or run the
step in an external Python through subprocess.

## Modo's Python has an ASCII locale

Verified: `LANG` is unset and `locale.getpreferredencoding()` is US-ASCII, so
`open(path)` without `encoding=` raises UnicodeDecodeError on the first
non-ASCII byte of a UTF-8 file (seen three times in the bridge log while
reading kit sources). Always pass `encoding="utf-8"` to open(),
`Path.read_text()` and `Path.write_text()`. Inside modo_run_python a plain
`open()` already defaults to UTF-8 (the bridge swaps it in); pathlib and code
in other modules do not.

## geometry.vmaps fails with "bad result: FAILED"

Verified 2026-10-08 on meshes that do have maps: every access to
`modo.Mesh(item).geometry.vmaps` fails -- iteration, `len()`, slicing,
`.uvMaps`, `.weightMaps`, `.getMapsByType([...])`. The underlying cause is the
enumeration over "any type": `MeshMap.FilterByType(0)` followed by
`Enumerate` fails, while filtering by one concrete type works.

Workaround inside modo_run_python: `mcp.vmaps(item)` returns
`[{'name', 'type', 'dimension'}]`. Elsewhere, enumerate type by type:

```python
import lx, lxifc
item = lx.object.Item(modo_item.internalItem)
scene = lx.object.Scene(item.Context())
read = lx.object.ChannelRead(scene.Channels(None, 0.0))
mesh = lx.object.Mesh(lx.object.MeshFilter(
    read.ValueObj(item, item.ChannelLookup(lx.symbol.sICHAN_MESH_MESH))).Generate())
maps = lx.object.MeshMap(mesh.MeshMapAccessor())
found = []
class Collect(lxifc.Visitor):
    def vis_Evaluate(self):
        found.append((maps.Name(), maps.Dimension()))
maps.FilterByType(lx.symbol.i_VMAP_TEXTUREUV)   # one concrete type, never 0
maps.Enumerate(lx.symbol.iMARK_ANY, Collect(), 0)
# or: maps.SelectByName(lx.symbol.i_VMAP_TEXTUREUV, "Texture")
```

## LayerScan on a mesh that is not active fails

Observed 2026-10-08: `ScanAllocateItem(item, f_LAYERSCAN_ACTIVE |
f_LAYERSCAN_MARKALL)` raised "bad result: FAILED" for every mesh except the
active one. To read a mesh that is not selected, use the evaluated mesh
(MeshFilter.Generate(), as above). For edits, select the mesh first and run
inside a command context (the bridge's modo_run_python is one).
"Layer scan allocation failed. Did you forget to call setMeshEdits earlier?"
appeared when a mesh was duplicated in the same script that had just edited
it: commit with `geometry.setMeshEdits()`, then do the next step in a separate
call.

## app.undo works from the idle callback, not from a script

Verified (bridge log, twice): inside a script or command app.undo fails with
"This command cannot be used inside a script or another command.
(84800004)" -- and modo_run_python code runs inside one. From the bridge's
idle callback, which is outside any command, it works (found by modo-tools,
verified on macOS 2026-11-16: a test locator and its step were undone). An
undo object recorded with `lx.service.Undo().Record(obj)` inside the command
belongs to that command's undo step; its `undo_Reverse` / `undo_Forward` are
called when the step is undone / redone. The bridge uses both for
modo_undo_last, modo_begin_action / modo_rollback_action and for undoing a
failed call. The undo service has only Apply, Record, ScriptQuery and State.

Limits: a job that runs long lets Modo serve its event loop, and a command
the user runs in that moment can end up in the job's undo step, so undoing
the step undoes it too. A screenshot through mcpBridge.exec leaves an empty
undo entry; the bridge steps over those. Ctrl+Z steps over the read-only
mcpBridge.execRead entries.

## Scene change plus time change in one script crashed Modo

Crash report 2026-10-07 17:29 (SIGABRT), matched to the bridge op running at
that moment: one modo_run_python ran `scene.new`, created a camera and then
called `select.time` and `transform.channel` in a loop. Besides the known GIL
deadlock risk, this combination can crash Modo outright. Run scene changes as
their own modo_run_command call and keep time changes out of the same script.

## Per-command commandservice queries for unknown names crash Modo

See "Per-command queries for unknown names crash Modo" in the verified Modo
behaviour notes. Matched to a crash report on 2026-10-07 17:37: a script
probing guessed names (`item.bake`, `channel.bake`, ...) with
`query commandservice command.username ? <name>`.

## Defining COM servers inside a script crashed Modo

Crash report 2026-10-08 00:15, matched to the bridge op running at that
moment: a modo_run_python script defined an `lxifc.Tool` / `ToolModel` class
and handed it to Modo. Interface implementations Modo calls back into belong
in an lxserv plug-in that is blessed at startup, not in ad-hoc script code;
when one must be created at runtime, keep a reference to the Python object for
as long as Modo may call it (a class attribute), or it is collected while
Modo still holds a pointer.

## Mesh accessors: New() does not select

From the development notes of two mesh-op kits, verified there:

- `point.New(pos)` and `polygon.New(type, storage, n, 0)` return an id but do
  not select the new element on the accessor. Call `Select(id)` before
  `SetMapValue`, `StringTag.Set` or any other per-element call -- without it
  the call raises, and a shared try/except silently ends the whole loop after
  the first element.
- Counts live on the mesh: `mesh.PointCount()`, `PolygonCount()`,
  `EdgeCount()`. Accessors have no `Count()`.
- `polygon.VertexByIndex(i)` returns a point id, not an index.
- UV values belong to polygon corners: select the polygon, then read the map
  for the point id (`MapEvaluate` on the point mostly returns nothing).
- `point.Normal(poly_id)` needs a polygon id; `polygon.Normal()` takes none.
- The face type is `lx.symbol.iPTYP_FACE` (also `iPTYP_SUBD`, `iPTYP_PSUB`,
  `iPTYP_CURVE`); there is no `i_POLYTYPE_FACE`.
- Point-id storage: `lx.object.storage("p", n)` then `.set(tuple(ids))`.
- End with `mesh.SetMeshEdits(f_MESHEDIT_GEOMETRY)`, adding
  `f_MESHEDIT_POL_TAGS` when tags were set.
- Inside a mesh operation never call `lx.eval`, `modo.Scene`, dialogs,
  PySide or threads; never `Remove()` inside `vis_Evaluate` -- collect ids
  first, then remove.

## Raw channel values in scripts

Observed while writing a Python mesh op (2026-10-07): angle channels arrive in
radians, and
percent channels store a fraction (a default of 0.4 means 40 %, not 0.4 %).

## lx.symbol constants that do not exist

Seen in the bridge log: `iSLOPE_LINEAR_IN_OUT` (the real names are
`iSLOPE_LINEAR_IN` and `iSLOPE_LINEAR_OUT`), `iSUB_ANY`. Check with
`[n for n in dir(lx.symbol) if "SLOPE" in n]` before using a constant from
memory; the bridge's error hint lists the existing close matches.

## A plain modo.Item has no transforms

`scene.items()` and `Scene.duplicateItem()` return `modo.Item`, which has no
`.position` / `.rotation` / `.scale`. Wrap it: `modo.Locator(item).position`.

## PySide OpenGL textures crash when freed without a context

Three crash reports on 2026-10-08 (no bridge op running) died in
`QOpenGLContext::areSharing` from `QOpenGLTexture::~QOpenGLTexture`, called by
Python garbage collection. A QOpenGLTexture must be destroyed while its
context is current: call `context.makeCurrent(surface)`, then
`texture.destroy()` explicitly before dropping the last reference (for
example in the widget's cleanup or `aboutToBeDestroyed` handler), instead of
leaving it to the garbage collector.

## Crashes while quitting

About a third of the Modo crash reports in October 2026 happened in
`exit()` -> static `QWidget` destructors -> `QVariant` destructor ->
`std::terminate` -> abort, after Modo had saved its settings. They cost no
work, but macOS shows "Modo quit unexpectedly" every time.

Cause, found and verified 2026-11-19 (macOS, Modo 17.1v1, PySide6 6.3.1):
PySide6 gives every C++ object it wraps a dynamic property
`_PySideInvalidatePtr`, a QVariant whose destructor calls back into Python.
Modo destroys its widgets in `exit()`, after Python has finished, so ONE
access to a Modo widget through PySide -- `QApplication.allWidgets()`,
`topLevelWidgets()`, `activeWindow()`, using Modo's main window as a dialog
parent -- makes Modo crash at quit. Reproduced: a fresh Modo quits cleanly;
after a single `allWidgets()` it crashes on Cmd+Q; with the property removed
again it quits cleanly. `app.restart` does not show it.

Fix: remove the property while Python still runs. Setting it to None
(`widget.setProperty("_PySideInvalidatePtr", None)`) removes it and
invalidates only the Python wrapper (the widget stays; the wrapper then raises
"already deleted"). The MCP bridge kit does this for every widget when the
last window closes, on ShuttingDown (lxifc.SessionListener) and from atexit --
all three fire with Python alive on Cmd+Q. It is installed when Modo starts,
whether or not the bridge runs, so it covers every kit. Off with
`~/.modo_mcp/qtfix.off`. Do not do it during a session: kits holding a
wrapper would lose it. Other leftovers (threads, QOpenGLTexture) can still
crash at quit: stop threads and destroy GL resources on shutdown.

## tool.attr is ignored by tools; use tool.setAttr

Reported from a Windows 11 session (2026-10-23), and earlier by other users
(MrUzu, 2025): a distance set with `tool.attr` reads back correctly, but the
tool does not use it -- seen with Extrude and Edge Chamfer. `tool.setAttr`
with the same arguments works:

```python
lx.eval("tool.set <tool> on")
lx.eval("tool.reset <tool>")
lx.eval("tool.setAttr <tool> <attribute> <value>")  # names: modo_get_command_info
lx.eval("tool.doApply")
lx.eval("tool.set <tool> off")
```

## Mesh reads are wrong while a tool is active

Same session: reading the mesh while a modelling tool was still active
showed points at the origin that were not really there. Switch the tool off
(`tool.set <tool> off`) before reading geometry.

## Extrude can leave new points at the origin

Same session: after an extrude, with the tool switched off, the new points
really were at the origin and had to be placed by script. After an extrude,
read the new points back and check their positions; placing points exactly
by script works reliably.

## Chamfer curve presets cannot be chosen by script

The Edge Chamfer tool's curves menu (the profile presets) could not be set
from a script. Use the plain chamfer settings, or build the profile
geometry yourself.

## Vector3 * Matrix4 raises on 17.1

`modo.Vector3 * modo.Matrix4` raises NotImplementedError ("Please use
Vector3.mulByMatrixAsPoint instead"). Use `vector.mulByMatrixAsPoint(matrix)`
for points (and the matching method for directions), or multiply with
`lx.object.Matrix` yourself.

## Hiding a group does not hide its members

Groups are collections, not parents: hiding a group item does not hide the
items in it. Hide the members themselves (their visibility channels), or put
them under a parent locator and hide that.

## Works reliably on 17.1

From the same Windows session: placing points exactly by script, and
`poly.mirror` (exact in both runs). Windows 11 with the bridge: reachable,
no hangs.

## Community: other 17.1 regressions

- Grouping mesh ops in a MeshOp stack item re-evaluates every op in the stack
  when one channel changes; keep mesh ops flat for performance (Chris Hague,
  Foundry, 2025).
- `LayerService.ScanAllocate(f_LAYERSCAN_ALL)` has been reported to raise
  RuntimeError on 14.2, 16.1 and 17.1. `ScanAllocate(f_LAYERSCAN_EDIT |
  f_LAYERSCAN_ACTIVE)` over the selected meshes inside a command works
  (verified, see "ScanAllocateItem gets slower with every mesh").
- Built-in UI paths (forms) crash more often in 17.1 than custom PySide
  buttons with the same command (Rouven Miller, 2025).
- `lxu.object.MeshElementGroup(obj)` does not work; construct it empty and
  call `.set(obj)`.

## Subdivision level is not an item channel

Scripted test runs, 2026-10-18: the Catmull-Clark level shown in the mesh
properties is stored with the mesh data. None of the 97 channels on a mesh
item is the level (the only match is Octane's `oc_octaneSubd`), and setting
the level by command changes no item channel. `psubLevel` /
`psubRenderLevel` do not exist; reading or writing them fails silently in
wrappers that catch errors.

```python
mesh = lx.object.Mesh(scan.MeshBase(0))     # read, any LayerScan
level = mesh.PSUBGetLevel()                 # PSUBGetCurrentLevel() is the same
mesh = lx.object.Mesh(scan.MeshEdit(0))     # write, inside the edit scan
mesh.PSUBSetLevel(3)                        # also sets the render level
lx.eval('select.item {%s} set' % item.id)   # render level: read by command
lx.eval('mesh.psubRenderSubdiv ?')
```

There is no API call for a render level different from the display level.

## mesh.psubSubdiv / mesh.psubRenderSubdiv can crash Modo

They work in a quiet scene, but crashed Modo 17.1 twice when issued from a
script building a scene (right after mesh LayerScans, and once after all
objects were built, in a scene with pasted Octane materials). Use
`Mesh.PSUBSetLevel` inside the write scan. The bridge asks for a save and
confirmation before running either command; queries (`... ?`) are not gated.

## Edge maps only by command

`Edge.SetMapValue` (subdivision weight, hard edge, edge selection) crashed in
our scripted builds (confirmed again 2026-10-18). modo-tools found it safe
in a call of its own -- 15 runs without a crash, writing the "Subdivision"
edge map (`i_VMAP_SUBDIV`) with `EdgeAccessor.SelectEndpoints` and a
one-float storage -- and saw crashes only when the same call also created
the mesh or added polygons in that scan. Which pair crashes is not isolated.
Safest: After `scan.Apply()` use
`vertMap.setEdgeWeight <p1> <p2> <value>` (no selection needed, raw weight;
crease = sqrt(weight)), `hardedge.set hard selected`,
`select.editSet {Name} add`. Reading with `Edge.MapEvaluate` is safe.

## A light's material is not always there yet

A light made with `scene.addItem('spotLight')` normally has a `lightMaterial`
child right away. During long scripted builds (many items, pasted materials)
it was missing when the colour was set -- 15 lights in one test run --
so setting `lightCol` silently did nothing and the lights stayed white.

```python
lm = next((c for c in light.children() if c.type == 'lightMaterial'), None)
if lm is None:
    lm = scene.addItem('lightMaterial'); lm.setParent(light)
for c, v in zip('RGB', rgb):
    lm.channel('lightCol.' + c).set(v)
```

Modo does not add a second one later.

## Item names are unique and trimmed

A second item named `Dup` becomes `Dup_2`, `Dup_3`. Leading and trailing
spaces are trimmed. Characters above U+FFFF (emoji) are kept. Store a name
that must survive exactly in an item tag (`item.setTag('ORIG', name)`), and
refer to items by id.

## scene.new and scene.close in a script

Worked reliably in the 2026-10-18 tests (empty scenes, no Python mesh
operations) -- the deadlock and crash risk above applies to scenes with
Python mesh ops. Never close a scene in the same call that deleted items
from it (next sections). `scene.new` loads the user's startup scene (here Mesh,
Camera, Directional Light), so a clean scene needs its locators removed
(`scene.removeItems(it, children=True)` for `scene.locators`). Identify the
scene before closing it: `lx.eval('query sceneservice scene.name ? current')`;
`scene.close` returns to the previous scene.

## Replicators accept invalid setups

Modo builds a replicator whose prototype is a group containing the replicator
itself, and instances with NaN / inf matrices, without a warning. Check for
both before exporting such a scene to another host (Cinema 4D crashes on the
cycle).

## Matrix channels return lx.object.Unknown

`modo.Channel.get()` returns `lx.object.Unknown` for matrix channels
(`worldMatrix`, `localMatrix`, ...). When snapshotting or diffing channels,
keep only int, float and str values; read matrices with
`lx.object.Matrix(item.channel('worldMatrix').get())`.

## Long calls are cut off by the client

Calls running longer than about 60 s end on the client side (reported as a
timeout or "deadlocked") while Modo keeps working, so the result is lost and
a retry runs the work twice. The bridge caps modo_run_python and
modo_run_command at 55 s. Split long builds into steps; for a step that must
run long, write a marker file per stage (flushed with `os.fsync`) and poll it
instead of re-running. After a host crash the bridge is simply unreachable
(connection refused on 127.0.0.1:15678); modo_get_bridge_log and
modo_get_crash_reports name the step that was running.

## Selecting vertices one by one through modo.MeshVertices crashed Modo

Crash report 2026-10-15 13:34, matched to the bridge op running at that
moment: on a 100,000-point mesh created with `geometry.vertices.new()` in an
earlier call, a script set vertex selection mode and called
`geometry.vertices.select(n)` in a loop. Observed once, cause not isolated.
For many elements prefer one command over a Python loop (for example
`select.element <layer> vertex add <i>` collected into few calls, or a
selection set written in the edit scan), and avoid selecting on a mesh whose
edits were committed moments before in a different call.

## A timed-out request may still be running

The bridge runs one request at a time. When a request times out, it now says
which case applies: "NotStarted" -- it never ran (Modo was busy with an
earlier request) and has been dropped, so sending it again is safe; or
"StillRunning" -- it is executing inside Modo and its result is lost, so
sending it again would do the work twice. Before October 2026 a request that
timed out while queued still ran later, which together with a retry ran the
same code twice.

## The "deadlocked" message on long calls was wrong

On 2026-10-18 long scripted runs were reported as "deadlocked" eight times;
in every case Modo finished and the bridge answered again without a restart.
The watchdog of bridge versions before 0.3.0 mistook a busy script for the
GIL deadlock. From 0.3.0 a deadlock needs both threads stuck in nearly every
sample, confirmed a few seconds later. Do not force-quit Modo on an older
bridge's "deadlocked" without checking that it really stopped responding.

## World matrix of a mirrored item under a non-uniform parent

Verified 2026-10-18: the evaluated `worldMatrix` equals `parentWorld x
localMatrix` in every case -- rotations, non-uniform scale, shear arising
from the hierarchy, negative scale under a uniform parent -- except one: the
item's world matrix is mirrored (determinant < 0) and its parent's world
matrix is not a rotation times a uniform scale. Then the X axis comes out
right and the other axes are distorted (error of 1.3 units for parent scale
(0.5, 1.5, 1) and child scale (-1, 1, 1)). Two mirrors cancel (child
(-1, -1, 1) is exact). No local matrix produces the wanted world (Modo's
mapping is not "fixed parent matrix times local"), so such items cannot be
placed exactly. Detect and warn: `det3(world) < 0` and the parent world's
axis lengths differ or its axes are not orthogonal.

## Do not read the parent's evaluated world per item

Reading `worldMatrix` through a fresh `ChannelRead` after setting channels
makes Modo re-evaluate the scene. Placing 5000 items with "read parent world,
compute local, set local" took minutes. Compute the parent's world from the
values you set (parent world x compose(decompose(local))) and read back once
at the end to verify.

## ScanAllocateItem gets slower with every mesh in the scene

Measured 2026-10-18: 0.16 ms per call with 50 meshes, 0.36 ms with 200,
1.2 ms with 600, 1.8 ms with 1200 -- one scan per item makes writing N meshes
quadratic. Write them in one scan over the selected layers:

```python
scene.select(items)
scan = lx.object.LayerScan(lx.service.Layer().ScanAllocate(
    lx.symbol.f_LAYERSCAN_EDIT | lx.symbol.f_LAYERSCAN_ACTIVE))
try:
    for i in range(scan.Count()):
        ident = lx.object.Item(scan.MeshItem(i)).Ident()   # map to your item
        mesh = lx.object.Mesh(scan.MeshEdit(i))
        ...                                                 # write
        scan.SetMeshChange(i, lx.symbol.f_MESHEDIT_GEOMETRY)
finally:
    scan.Apply()
```

Together with the two points below, reading 5000 meshes went from 590 s to
21 s.

## modo.Scene() is not free

The constructor creates channel objects whose cost grows with the scene.
Creating one per item (in a helper called for every mesh) cost a 600-item
build 1.8 s. Create it once and pass it on.

## Channel writes fire every scene listener

Each `ChannelWrite.Integer/Double` notifies the installed listeners of all
kits (over 500 000 Python listener calls for 19 200 writes in one test). Do
not write channels that already hold the value -- for example the defaults of
a freshly created item. `modo_set_channels` skips such writes and reports
them as unchanged.

## Validate input before it reaches Modo

Modo accepts NaN and infinite matrices, replicators whose prototype group
contains the replicator itself, and out-of-range indices without a warning.
Check such input in the script first; `modo_set_channels` refuses NaN and
infinite values.

## Subdivision level 0 is stored as 1

`Mesh.PSUBSetLevel(0)` stores 1; the lowest Catmull-Clark level is 1.

## Speed reference

Mac, Modo 17.1, 2026-10-18: a CAD scene with 153 objects (140 meshes with
point clouds, 8 replicators, 2029 instances, 132 MB) read, rebuilt and
verified in 46 s; 1 million quads built in 10 s and read in 13 s; 5000 cubes
in 19 s and 15 s. Plan calls with these numbers against the 55 s limit.

## Octane for Modo

Observed 2026-10-18:

- An "Octane error occurred" notice is a dialog of Octane's own, which the
  bridge cannot suppress. It blocks Modo until it is closed; afterwards the
  script continues or ends silently. Check what was done before re-running.
- Octane reads anisotropy only through the legacy float channel
  `anisotropy`; `anisotropyTexture` exists only on the standard surface.
- There is no channel for `useRestAttributes`, `stepIncrease`, the chaos
  grid pins or the "Fuzz" sheen BRDF.
- A composite material as Octane writes it: `Material N` (dynamic type 7),
  `Material N enabled` (1), `Material N mask` (5), and `materialCount` with
  5 slots.
- Composite texture: dynamic pins must follow the static ones in ascending
  order and `layerCount` must equal the declared slots, otherwise the layers
  arrive empty.

## Deleting items and then closing the scene in one script crashes Modo

Verified 2026-10-18 and reproduced without any bridge code: a script that
creates a cube (prim.cube tool), runs `item.delete` and then `scene.close` in
the same script run crashes Modo 17.1. Without memory checks it shows up as
SIGABRT `free_list_checksum_botch` (the heap was corrupted earlier); with
`MallocScribble=1` it is a use after free (SIGSEGV at 0x5555555555555b2,
called from command execution) -- a Modo bug. It did not happen every time
in the first runs, and `scene.removeItems` crashes the same way.

Safe: delete in one script run and close in the next one, or by hand
(Delete, then File > Close). Not enough: `QApplication.processEvents()`
between the two.

Everything sent in one modo_run_python call is one script run, executed
inside the bridge's own command. A guess, not established: the enclosing
command keeps the deleted item alive until the close. The bridge refuses a
`scene.close` that follows a delete in the same call, and the server asks
for the call to be split before sending it.

## Polygon tags on an existing mesh: collect IDs first

Verified 2026-10-18: setting `StringTag(polygon).Set(i_POLYTAG_MATERIAL, ...)`
while walking polygons with `SelectByIndex(i)` skipped polygons -- the
polygon list can reorder when a tag changes. Collect the polygon IDs first,
then `polygon.Select(id)` for each. The polygon index order is not the
creation order either: match polygons to faces by their sorted point indices.

## Octane: a wrong value kind on a pin blocks Modo

Verified 2026-10-18: pasting an Octane node graph in which a pin declared as
float (PT_FLOAT) gets an RGB colour node (node type 33) -- for example
`emptyTileColor` on an Image tiles node -- opens a modal Octane error window
("Node type 33 is either unknown, a linker or incompatible to static pin
..."). It blocks Modo and the bridge until it is closed; the bridge cannot
suppress it, the watchdog reports a modal dialog. Check value node kinds
against the pin types before pasting (an RGB value on a float pin becomes a
float value node, type 6). Octane for Modo writes no log file; the error is
only in that window. Modo's own crash reports are in
`~/Library/Logs/DiagnosticReports/Modo17.1v1-*.ips` (read them with
modo_get_crash_reports).
