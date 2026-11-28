# Modo 17.1 facts from modo-tools

From modo-tools by its contributors (github.com/scoomboot/agentic-tools, MIT
licence), a Windows project built on this bridge. Each fact was checked in
Modo 17.1v1 there; the dates are theirs. Restated here, not reproduced on our
side unless it says so.

## lx methods carry their signatures as docstrings

`lx` has no source on disk, but every `lx.object` and `lx.service` method has
its signature as `__doc__`: `lx.object.Image.GetPixel.__doc__` is
`GetPixel(integer x,integer y,integer type,data[] pixel {})`, and
`(integer w,integer h) = Size()` shows what a method returns. A `data[]`
argument is a buffer you pass (`lx.object.storage`). Read `__doc__` before
guessing a call.

## scene.open from a script froze Modo

2026-11-08: `scene.open` sent from a script hung Modo (no crash dump,
force-quit). With a bad path it opens a file dialog that `!!` does not stop.
Let the user open scenes from File > Open.

## Reading tool.attr's hints froze Modo; scene.tagAdd's popup crashes it

Reading `Attributes.Hints(i)` on a variable argument (ArgFlags & 8) of a
spawned `tool.attr` opened a dialog and froze Modo. Reading the popup
(`UIValueHints(...).PopCount()`) of `scene.tagAdd` or
`octane.selectOcioColorspaceWhenSaving` crashed it. No try/except catches
either. The bridge never reads argument hints or popups.

## An unknown argument word is silently another value

A word an argument does not know is taken silently, usually as its first
value: `view3d.projection frt` and `view3d.projection front` both set Top --
the word for the Front view is `fnt` (2026-11-11). Words match without case
and by prefix. Check an argument's real words with modo_get_command_info.

## Angles: queries answer radians, commands take degrees

A query answers an angle in radians; a bare number in a command line is
degrees (`transform.channel rot.Y 30` is 30 degrees; a "rad" suffix is
ignored). An operator works on the raw value (`rot.Y ?+30` adds 30 radians).
Distances and percents are raw both ways (`scl.X 1.5` is 150 %).

## item.channel pos.X does not parse; use transform.channel

`item.channel pos.X` does not parse for a locator or mesh on 17.1. Use
`transform.channel pos.X <value>` on the selection, or with `item:<id>`.

## poly.bevel on a whole closed mesh needs group false

`poly.bevel` on a whole closed mesh changes nothing unless the tool's
`group` attribute is false. A polygon count read in the same call right
after the bevel is stale.

## modo.MeshGeometry can read stale or zero positions

`modo.Mesh().geometry` keeps the MeshGeometry it made on first read. After
`poly.subdivide` or an undo it read zeros or old positions, and a primitive
made in the same call could not be read back through it. Read and write
points through a layer scan instead.

## Layer scan writes: mark POSITION and POINTS

Writing points: `ScanAllocateItem(item, f_LAYERSCAN_EDIT_VERTS)` scans that
mesh whether or not it is selected; MeshEdit(0), PointAccessor
`SelectByIndex` and `SetPos`, then `SetMeshChange(0, f_MESHEDIT_POSITION |
f_MESHEDIT_POINTS)` and `Apply()`. With POSITION alone, a later surface
sample and two undos showed only part of the points restored.

## Selection: read the selection service, never mesh select marks

Mesh `select` marks (TestMarks) said a whole cube was selected while one
polygon was. Read the selection service's packets. A scripted
`select.element mesh polygon set 5` silently selects nothing (it wants a
layer index), and a following `delete` empties the whole mesh: select with
`modo.Mesh(item).geometry.polygons[i].select()` after `select.typeFrom
polygon` and `select.drop polygon`.

## A command block loses channel set() to undo

Wrapping a call in a command block (BlockBegin / BlockEnd) made channel
`set()` calls escape undo: the step undid and the channel stayed. The bridge
opens no block; each changing call is one undo step by itself.

## QApplication.processEvents() inside a job crashed Modo

Calling `PySide6.QtWidgets.QApplication.processEvents()` inside a job (code
run by the bridge, inside a Modo command) crashed Modo at once. Never pump
Qt's events from bridge code.

## Holding Ctrl+Z past the step that made a scene crashed Modo

A held Ctrl+Z that undid the `scene.new` step of the current scene crashed
Modo once (2026-11-08); a single undo of that step was safe later. Do not
undo past the steps of the scene you are in.

## Modo draws the viewport only after a quiet moment

`gl.snapshot` grabs the last frame Modo drew, and Modo draws only when no
job has run for a moment: straight after an edit the shot was the old frame
10 of 10 times, after a 0.05 s gap the new one. After an edit of a large mesh
Modo draws later, roughly 5 microseconds a point (0.25 s at 100,000 SubD
points, about 1.1 s at 400,000). modo_capture_viewport and modo_capture_ui
wait for this.

## A busy Modo runs no idle callback

While Modo is busy with its own work (0.6 to 1.35 s after deleting 400,000
points), idle callbacks do not fire, the viewport is not drawn and Python
threads other than the main thread do not run.

## prim.cube and prim.cylinder

`prim.cube` refuses `segmentsR` and `sharp` while `radius` is 0 ("Corner
radius must be non-zero."), so set `radius` first. With a radius and
`segmentsR 1`, `sharp` on (the default) adds holding loops (114 polygons);
`sharp false` makes the plain chamfered box (26). `cenX/Y/Z` and `sizeX/Y/Z`
are centre and full size in metres. `prim.cylinder`'s `sizeX/Y/Z` are half
extents: with `axis 2` (Z), `sizeX` and `sizeY` are the radius and `sizeZ` is
half the length; `polType 0` makes plain faces, `sides` the count round it.

## viewport.fit frames cameras and lights too

`viewport.fit` fits every item, so a distant camera makes the model a small
patch. Select the meshes (`select.itemType mesh`), run
`viewport.fitSelected`, then `select.drop item`.

## SubD levels and the glTF writer

Modo's SubD level counts cuts per side (2 * n * L^2 triangles per n-gon);
Pixar SubD doubles each level (2 * n * 4^(L-1)). The render level is
`mesh.renderSubdiv` for SubD and `mesh.psubRenderSubdiv` for Pixar SubD.
Modo's glTF writer exports a SubD mesh's cage, not its smoothed surface:
freeze before exporting.

## Backdrops

`backdrop.add image:` and `item.link backdropClip` link nothing on 17.1;
`lx.object.ItemGraph(scene.GraphLookup('backdropClip')).AddLink(backdrop,
clip)` does. `clip.addStill` for a path a clip already holds makes no new
clip. A backdrop's `hidePersp` hides it only in the Perspective view.

## Reading pixels

`lx.service.Image().LoadNoCache(path)` loads an image;
`Image.GetPixel(x, y, lx.symbol.iIMV_RGBA, buf)` with
`buf = lx.object.storage('b', 4)` fills the buffer instead of returning the
pixel.
