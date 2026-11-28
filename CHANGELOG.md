# Changelog

## 0.5.0

- Several Modo instances, several chats. Each bridge takes the first free
  port from 15678 on (explicit `port:` still means exactly that port) and
  announces itself in `~/.modo_mcp/instances/`. The server picks a free
  instance per chat and claims it with a lease file; claims lapse when the
  chat's server quits or after `MODO_MCP_LEASE_S` (600 s) idle. New tools:
  `modo_list_instances`, `modo_use_instance` (take_over only after asking
  the user), `modo_launch_instance` (starts Modo with `-dbon:noconfig`).
  `MODO_MCP_PORT` pins a server to one Modo as before; with kits older than
  0.5.0 the default port is used as before.
- The connection checks Modo's process id, so a port that a restarted or
  other instance took over is not mistaken for the old Modo.
- `modo_restart` relaunches with `open -n` on macOS (plain `open` only
  brought another running Modo to the front) and keeps `-dbon:noconfig` for
  extra instances.
- The shared bridge log carries each line's process id; the log tool shows
  only the own instance's lines, and crash reports are matched to the
  instance that crashed.

## 0.4.3

- Fixes Modo's "quit unexpectedly" crash on macOS when quitting. PySide6
  gives every object it wraps a property whose destructor calls into
  Python; Modo destroys its widgets after Python has finished, so a single
  access to Modo's windows from any kit made Modo crash at quit. The kit now
  removes that property from all widgets when the last window closes, on
  shutdown and from atexit, while Python still runs. Installed at Modo
  start, even when the bridge is not running, so it covers all kits. Off
  with `~/.modo_mcp/qtfix.off`. Reproduced and verified live (Modo 17.1v1,
  macOS 27): crash after one `allWidgets()`, clean quit with the fix.
- `modo_restart` verified live: Modo restarted itself and the bridge was
  back after 12 s.
- Verified that extra Modo instances started with `-dbon:noconfig` leave
  Modo's settings file untouched when they quit (groundwork for several
  Modo instances).

## 0.4.2

- `modo_list_dialogs` / `modo_close_dialog` tell the two macOS permissions
  apart -- Accessibility, and Automation for System Events (-1743) -- and
  show macOS's own message. Both belong to the Python that runs the server,
  not to the Claude app (Claude starts MCP servers through a helper that
  makes them responsible for their own permissions); the messages and the
  docs now say so and name that Python. macOS also wants /usr/bin/osascript
  switched on under Accessibility. Verified live on macOS 27: listing a
  dialog, closing it with Escape and pressing a named button. Verified live in 0.4.0/0.4.1: undo of the
  assistant's step, rollback of a failed call, UI capture, and the restart
  refusal with unsaved changes.

## 0.4.1

- `modo_list_dialogs` and `modo_close_dialog`: read the dialogs open in
  Modo (title, text, buttons) and close one -- by default with Cancel /
  Escape, or by pressing a named button. They run in the MCP server through
  the operating system (macOS: System Events, needs Accessibility
  permission for the Claude app once; Windows: the process's windows), so
  they work while a dialog blocks Modo and the bridge. Nothing is closed
  automatically. The watchdog and the timeout message point to them.

## 0.4.0

- Undo of the assistant's own work. Every changing call is one undo step
  and records an undo marker; `modo_undo_last` undoes the newest step,
  `modo_begin_action` / `modo_commit_action` / `modo_rollback_action` group
  several calls. The undo runs from the bridge's idle callback, outside any
  command (inside one Modo refuses `app.undo`), and checks the marker: when
  the step on top is the user's, it is redone at once and nothing of the
  user's is lost. A failed `modo_run_python` / `modo_run_command` call is
  undone before it answers (`rollback_on_error=false` keeps its partial
  changes). Approach from modo-tools, verified on macOS.
- Screenshots wait until Modo has drawn: at least 0.1 s without a job, and
  after an edit about 5 microseconds per point of the largest mesh (at most
  5 s). Before, `modo_capture_viewport` could return the frame from before
  the last change. Measurements from modo-tools.
- `modo_capture_ui`: screenshot of Modo's interface (main window, or every
  visible window) through Qt, with optional crop -- for kit development.
  Works without screen-recording permission; viewports included.
- `modo_restart`: restarts Modo (its own `app.restart`, or end and start
  again when the user agreed to discard unsaved changes), waits for the new
  bridge and reports. Refuses while changes are unsaved, and when the bridge
  does not start with Modo.
- `scene.open` is gated (froze Modo from a script, found by modo-tools); new
  notes for `processEvents()` and `select.element ... set <n>`; facts from
  modo-tools in `from_modo_tools.md`; the edge-weight entry now records that
  modo-tools wrote edge weights safely in a call of their own.
- The kit's handshake reports Modo's process id.

## 0.3.0

- Crash guard: on Modo 17.1 a per-command commandservice query
  (`query commandservice command.<attr> ? {name}`) for an unknown name
  crashes Modo. The bridge now checks every such query against the command
  list before Modo sees it: in its own lookups, in `modo_capture_viewport`'s
  `command` argument, in `modo_run_command`, and in anything code sent
  through `modo_run_python` evaluates via `lx.eval`/`evalN`/`eval1`. Names
  that cannot be verified (command list unavailable) are refused too;
  previously the lookup fell back to querying them.
- A request that times out before it starts is dropped instead of running
  later. Previously it still ran once Modo was free -- and, with the retry
  the model had sent meanwhile, the same code ran twice. Timeouts now say
  which case applies: `NotStarted` (dropped, safe to retry, names the
  operation Modo was busy with) or `StillRunning` (do not retry).
- The hang watchdog no longer reports busy scripts as deadlocked. It used to
  match a mutex wait and a GIL waiter anywhere in the sampled call graph,
  which every long script that calls into Modo shows briefly. A deadlock now
  needs both threads stuck in nearly every sample, confirmed by a second
  sample a few seconds later.
- Deleting items and then closing the scene in the same call crashes Modo
  17.1 (a Modo bug, reproduced without the bridge). The server asks for such
  code to be split before sending it, and the kit refuses a `scene.close`
  that follows `item.delete` within one operation.
- Modelling tools are now driven with `tool.setAttr` in every hint, tool
  description and usage list: a Windows 11 user found that values set with
  `tool.attr` read back correctly but are ignored by Extrude and Edge
  Chamfer. Code that uses `tool.attr` gets a note, as do the related
  findings (mesh reads wrong while a tool is active, extrude leaving new
  points at the origin). Further facts: chamfer curve presets cannot be set
  by script, Vector3 * Matrix4 raises (hint points to mulByMatrixAsPoint),
  hiding a group does not hide its members.
- `modo_set_channels` skips writes that would not change the value (every
  channel write fires all installed scene listeners) and refuses NaN and
  infinite values, which Modo would accept silently.
- More error hints from the forensic log: plain `modo.Item` without
  geometry or matrices, matrix channels returning `lx.object.Unknown`,
  "No 3D view selected".
- Modo 17.1 runs Python 3.10.10, not 3.9 as assumed so far. The kit reports
  its interpreter (and Modo's version) in the handshake and in
  `modo_bridge_status`, and the server checks code against that version
  instead of rejecting valid 3.10 code. The kit itself stays 3.9-compatible
  for Modo 16.
- Workarounds for Modo 17.1 bugs found in real sessions:
  `mcp.vmaps(item)` in `modo_run_python` lists vertex maps where
  `geometry.vmaps` fails on every access; `open()` in `modo_run_python`
  defaults to UTF-8 because Modo's Python runs with an ASCII locale.
- Error hints for further pitfalls: `app.undo` from scripts, missing lzma,
  ASCII decoding, LayerScan allocation, NOACCESS writes, plain `modo.Item`
  transforms, and misremembered `lx.symbol` constants (with the real names).
- Advisory notes on code that walks into a known pitfall (vmaps, app.undo,
  lzma, pathlib text without encoding, Edge.SetMapValue, psubLevel channels,
  lightCol without a lightMaterial); community-reported ones only on failure.
- `mesh.psubSubdiv` and `mesh.psubRenderSubdiv` gated like
  `deformer.freeze` (crashed Modo during scripted builds); queries are not.
- `modo_get_crash_reports`: reads Modo's macOS crash and hang reports,
  classifies them and names the bridge operation that never finished. Works
  while Modo is down. `modo_bridge_status` mentions crashes of the last 24 h.
- The kit enables faulthandler (`~/.modo_mcp/faulthandler.log`, off with
  `~/.modo_mcp/faulthandler.off`) and stops the bridge from an atexit hook.
- `modo_run_python` and `modo_run_command` are capped at 55 s: clients cut
  calls off after about 60 s while Modo keeps working.
- New facts document "Modo 17.1 bugs and pitfalls" in the knowledge base.

## 0.2.0

First public release.

- Jobs run inside `mcpBridge.exec` (declared `fCMD_MODEL | fCMD_UNDO`), so
  geometry edits work. Running them directly in the idle callback could not
  open a LayerScan and could crash Modo.
- Dialogs are suppressed for everything an operation runs, including code
  sent through `modo_run_python`. A modal dialog blocks Modo's main thread and
  with it the bridge.
- Pump refuses re-entry and runs one job per idle tick.
- Forensic log at `~/.modo_mcp/bridge.log`, written before each operation;
  readable via `modo_get_bridge_log` after a crash.
- `deformer.freeze` is gated behind `acknowledge_risk=true`.
- Verified Modo facts ship with the server and are merged into every index.
- `mcpBridge.start` stops its own previous instance, also across kit reloads;
  a port held by another process gets a clear message.
- Viewport capture builds `gl.snapshot` from its real signature.
- Command introspection probes undocumented attributes safely and remembers
  the ones that do not exist.
- Index builder finds the SDK recursively and warns when none was found.
- `MODO_MCP_MAX_CHARS` and `MODO_MCP_ALLOW_CAPTURE` for local models.
- `modo-mcp setup` registers the server with Claude Desktop or LM Studio:
  absolute interpreter path, backup first, only its own entry touched,
  nested `mcpServers` blocks moved to the top level, invalid JSON never
  overwritten. Replaces the standalone config-repair script.
- The bridge requires a token by default, created in
  `~/.modo_mcp/bridge_token` (owner-only) and read by the server; nothing
  needs configuring. Compared in constant time.
- Toolsets (`MODO_MCP_TOOLSETS`): `readonly` preset or individual groups.
- Every operation is announced in Modo's event log (`announce:false` to
  silence).
- Menu: a button in Modo's modes bar opens a popover with Start / Stop /
  Status, checkboxes for the running state and event-log announcements
  (remembered across sessions), and diagnostics. Built on the yt_bridge
  kit's working menu and toggle patterns. New commands: `mcpBridge.running`,
  `mcpBridge.announce`, `mcpBridge.log`, `mcpBridge.openFolder`.
- The command category is only honoured from a separate config file
  (Configs/mcp_bridge_cmdhelp.cfg); moved into the kit's index.cfg it was
  ignored and the commands fell back to Uncategorized.
- One button at the start of Modo's top toolbar (TemplateModesToolbar head;
  with the EOL kit, left of Experimental Features): **MCP**, orange while
  the bridge runs, opens the menu when clicked. Modo paints only toggles
  orange, so `mcpBridge.menu` is one: its query reports the bridge state, but
  a click opens the menu instead of toggling. A state notifier (pattern from
  Foundry's cmd_AlertSystem.py) makes Modo refresh it on every start and
  stop. Attached with InCategory rather than redefining the toolbar, so it
  coexists with the EOL kit. The menu is no longer under Kits.
- Windows: the listening socket uses SO_EXCLUSIVEADDRUSE instead of
  SO_REUSEADDR, which on Windows would let another program bind the bridge's
  port and read the token. Paths inside Modo command strings (screenshot,
  save, render) use forward slashes. Documentation is explicit that the
  token file's owner-only permissions apply on macOS and Linux only.
- `purpose`: `modo_run_python` requires, and `modo_run_command` accepts, one
  sentence saying what the call does. It comes first in the client's approval
  prompt and replaces the code in Modo's event-log announcements; the
  forensic log keeps both.
- Start with Modo: an opt-in checkbox; Modo runs `mcpBridge.boot` at startup
  via `StartupCommands` (the mechanism Foundry's own alertsPopover.cfg uses),
  which starts the bridge only when the option is on.
- Command list: every bridge command has a name, description and argument
  help (`CommandHelp`, as in Foundry's msgscripteditor.cfg) and the category
  `mcpBridge` (`CommandCategories`, as in cmdhelptools.cfg) instead of
  "Uncategorized". Tests keep the help in step with the declared arguments.
- Documentation page shipped inside the kit, opened from the menu or Modo's
  Help menu (`mcpBridge.help`). Self-contained and offline; tests keep it in
  step with the kit's commands, menu entries and version.
- Fixed: the kit's index.cfg declared XML version "0.2.0" after a version
  bump replaced too much.
- Security section in the README; the bridge logs a warning in Modo on start.
- Fixed: `modo_find_commands` and `modo_get_command_info` found nothing on a
  real Modo. The commandservice attribute names had been guessed wrong
  (`command.name ? all`, `cmd.arg*`); the real forms (`commands ?`,
  `command.arg*`) were verified live on 17.1. The test fake had copied the
  wrong names, so tests passed; it now mirrors observed Modo behaviour.
- Watchdog: when Modo stops answering, the server samples it (macOS) and
  recognises the GIL deadlock, a modal dialog, or a long Python operation.
  A deadlock is reported within seconds instead of a silent timeout.
- Deadlock-prone commands (`scene.new/open/close`, `select.time`,
  `viewport.fit*`, `item.delete`) get a note in the result.
- Forensic log entries include a preview of the command or code.
- `tools/deadlock_repro.py` compares bridge and native telnet execution.
- Modelling tools (`poly.bevel`, `prim.cube` ...) are not commands and do not
  appear in the command list (verified on 17.1). Tool descriptions, hints and
  facts now teach `tool.set` / `tool.attr` / `tool.doApply`; the old example
  `poly.bevel inset:0.01` taught the model a command that does not exist.
- Unknown command names get better suggestions: truncated names and swapped
  names (`time.set` -> `select.time`) are matched, not only misspellings.
- Required arguments are labelled as such even when they are also queryable.
- Tool introspection: `modo_get_command_info` on a tool name (poly.bevel,
  prim.cube ...) returns its attributes with types and defaults plus the
  tool.set / tool.attr / tool.doApply pattern; `modo_find_commands` lists
  matching tools. Read via the Host service, verified on 17.1. Only the
  requested tool is spawned, and only once per session.

## 0.1.0

Internal prototype.
