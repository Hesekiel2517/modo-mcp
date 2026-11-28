"""Minimal fake of Modo's Python API, enough to exercise the bridge.

This is NOT an attempt to emulate Modo. It models just enough of lx / lxu /
modo for the bridge's plumbing -- dispatch, threading, walker recursion,
channel reading, error shaping, protocol framing -- to run end to end in CI.

What it does validate: everything except the correctness of the actual Modo
calls. Whether a given command exists or accepts an argument on a real build
can only be settled in Modo -- which is why the kit asks the command service
instead of assuming.
"""

import sys
import types



class FakeModoCrash(BaseException):
    """Stands in for Modo crashing outright. Never catch it in kit code."""

class _Symbol:
    """lx.symbol -- item type and channel type constants."""
    sITYPE_ADVANCEDMATERIAL = "advancedMaterial"
    sITYPE_MASK = "mask"
    sITYPE_IMAGEMAP = "imageMap"
    sITYPE_VIDEOSTILL = "videoStill"
    sITYPE_TEXTURELOC = "textureLoc"
    sITYPE_DEFAULTSHADER = "defaultShader"
    sITYPE_RENDEROUTPUT = "renderOutput"
    sITYPE_CONSTANT = "constant"
    sITYPE_POLYRENDER = "polyRender"
    sITYPE_NOISE = "noise"
    sITYPE_CELLULAR = "cellular"
    sITYPE_FALLOFF = "falloff"
    sITYPE_GRADIENT = "gradient"

    sGRAPH_SHADELOC = "shadeLoc"

    iCHANTYPE_NONE = 0
    iCHANTYPE_INTEGER = 1
    iCHANTYPE_FLOAT = 2
    iCHANTYPE_GRADIENT = 3
    iCHANTYPE_STORAGE = 4
    iCHANTYPE_EVAL = 5

    sTYPE_MATRIX4 = "matrix4"
    sTYPE_COLOR1 = "color1"
    sTYPE_INTEGER = "integer"
    sTYPE_STRING = "string"
    sTYPE_BOOLEAN = "boolean"

    iSLOPE_AUTO = 0
    iSLOPE_DIRECT = 1
    iSLOPE_FLAT = 2
    iSLOPE_LINEAR_IN = 3
    iSLOPE_LINEAR_OUT = 4
    iSLOPE_STEPPED = 5

    u_TOOL = "tool"
    i_TYPE_INTEGER = 1
    i_TYPE_FLOAT = 2
    i_TYPE_STRING = 3

    fCMDNOTIFY_CHANGE_ALL = 7

    fCMD_UI = 1
    fCMD_MODEL = 2
    fCMD_UNDO = 4
    # Values verified live on Modo 17.1 (lx.symbol dump).
    fCMDARG_OPTIONAL = 1
    fCMDARG_QUERY = 2
    fCMDARG_READONLY = 4
    fCMDARG_VARIABLE = 8
    fCMDARG_HIDDEN = 64


class FakeChannel:
    def __init__(self, name, value, ctype=None, storage_type="float",
                 eval_type="float"):
        self.name = name
        self._value = value
        self.type = ctype if ctype is not None else _Symbol.iCHANTYPE_FLOAT
        self.storageType = storage_type
        self.evalType = eval_type

    def get(self):
        return self._value

    def set(self, value):
        self._value = value


class FakeItem:
    def __init__(self, name, item_id, item_type, channels=None, parent=None):
        self.name = name
        self.id = item_id
        self.type = item_type
        self._channels = channels or {}
        self._children = []
        self.parent = parent
        if parent is not None:
            parent._children.append(self)

    def channels(self):
        return list(self._channels.values())

    def channel(self, name):
        return self._channels.get(name)

    def childCount(self):
        return len(self._children)

    def childAtIndex(self, index):
        return self._children[index]

    def itemGraphNames(self):
        return ["shadeLoc"] if self.type == _Symbol.sITYPE_IMAGEMAP else []

    def itemGraph(self, name):
        return FakeGraph(self)

    def __repr__(self):
        return "<FakeItem %s (%s)>" % (self.name, self.id)


class FakeGraph:
    def __init__(self, item):
        self._item = item

    def forward(self, _name=None):
        return getattr(self._item, "_shadeloc", [])

    def reverse(self, _name=None):
        return []


class FakeScene:
    def __init__(self):
        self.filename = "/projects/demo/demo.lxo"
        self.name = "demo"
        self.fps = 24.0
        self.sceneRange = (0, 120)
        self.currentRange = (0, 120)
        self.selected = []
        self._items = []
        self.renderCamera = None

    def add(self, item):
        self._items.append(item)
        return item

    def iterItems(self, itype=None, name=None, superType=True):
        for item in self._items:
            if itype and item.type != itype:
                continue
            if name and item.name != name:
                continue
            yield item

    def items(self, itype=None, name=None, superType=True):
        return list(self.iterItems(itype, name, superType))

    def itemCount(self, itype):
        return len([i for i in self._items if i.type == itype])

    def item(self, ref, asSubType=True):
        for item in self._items:
            if item.id == ref:
                return item
        return None


class ChannelTriple:
    """modo.ChannelTriple -- three linked channels behaving as one."""

    def __init__(self, name, values, ctype=None):
        self.name = name
        self._values = values
        self.type = ctype if ctype is not None else _Symbol.iCHANTYPE_FLOAT
        self.storageType = "float"
        self.evalType = "float"

    def get(self):
        return tuple(self._values)

    def set(self, value):
        self._values = list(value)


class Matrix4:
    def __init__(self, raw):
        self._raw = raw
        self.position = (0.0, 0.0, 0.0)

    def asEuler(self, degrees=False):
        return (0.0, 0.0, 0.0)

    def scale(self):
        return types.SimpleNamespace(x=1.0, y=1.0, z=1.0)


class Channel:
    """modo.Channel(name, item) -- used for gradient envelope access."""

    def __init__(self, name, item):
        self.name = name
        self.item = item
        chan = item.channel(name.split(".")[0])
        if chan is None:
            raise ValueError("no channel %s" % name)
        self._chan = chan

    @property
    def envelope(self):
        raise AttributeError("no envelope on this fake channel")


# --------------------------------------------------------------------------
# Command engine
# --------------------------------------------------------------------------

class CommandEngine:
    """Records evaluated commands and answers a small set of queries."""

    def __init__(self):
        self.log = []
        self.commands = {
            "item.create": {"username": "Create Item",
                            "args": [("type", "string", False),
                                     ("name", "string", True)]},
            # poly.bevel is a TOOL on a real Modo, not a command (verified on
            # 17.1). The tool commands that drive it are listed instead.
            "tool.set": {"username": "Set Tool",
                         "args": [("preset", "string", False),
                                  ("mode", "string", True)]},
            "tool.attr": {"username": "Tool Attribute",
                          "args": [("tool", "string", False),
                                   ("attr", "string", False),
                                   ("value", "string", True)]},
            "tool.doApply": {"username": "Apply Tool", "args": []},
            "poly.flip": {"username": "Flip Polygons", "args": []},
            "select.type": {"username": "Selection Type",
                            "args": [("mode", "string", False)]},
            "select.item": {"username": "Select Item",
                            "args": [("item", "string", False),
                                     ("mode", "string", True)]},
            "scene.save": {"username": "Save Scene", "args": []},
            "scene.close": {"username": "Close Scene", "args": []},
            "item.delete": {"username": "Delete Item", "args": []},
            "scene.saveAs": {"username": "Save Scene As",
                             "args": [("filename", "string", False)]},
            "app.undoGroupOpen": {"username": "Open Undo Group", "args": []},
            "app.undoGroupClose": {"username": "Close Undo Group", "args": []},
            # Real signature on Modo 17.1: a filename and nothing else.
            # Passing width/height is what produced "Command does not have an
            # argument named width" and a blocking modal dialog.
            "gl.snapshot": {"username": "GL Snapshot",
                            "args": [("filename", "string", False)]},
            "app.undo": {"username": "Undo", "args": []},
            "app.redo": {"username": "Redo", "args": []},
            "app.restart": {"username": "Restart", "args": []},
            "mcpBridge.exec": {"username": "Run Queued Job", "args": []},
            "mcpBridge.execRead": {"username": "Run Queued Read", "args": []},
        }
        # Set by install() so lx.eval("mcpBridge.exec") reaches the pump, the
        # way a blessed command would inside Modo.
        self.executors = {}
        self.unknown_attribute_queries = []
        self.crashes = []
        self.select_mode = "item"
        self.fail_on = set()
        # Undo stack as Modo keeps it, as far as the bridge can tell:
        # mcpBridge.exec is one step; undo objects recorded while it runs
        # belong to that step; app.undo / app.redo are refused while a
        # command runs and otherwise reverse / restore the top step,
        # calling its undo objects (verified on 17.1, 2026-11-16).
        self.undo_steps = []          # [{"owner", "markers", "reversed"}]
        self.in_command = 0
        self.restarted = 0

    def eval(self, command):
        self.log.append(command)
        # '!!' suppresses dialogs; strip it the way Modo does before dispatch.
        stripped = command.lstrip("!")
        name = stripped.split()[0] if stripped.split() else stripped

        if name in self.fail_on:
            raise RuntimeError("command failed: %s" % name)

        if name in ("app.undo", "app.redo"):
            if self.in_command:
                raise RuntimeError("This command cannot be used inside a "
                                   "script or another command. (84800004)")
            return self._undo() if name == "app.undo" else self._redo()
        if name == "app.restart":
            self.restarted += 1
            return None
        if name in self.executors:
            if name == "mcpBridge.exec":
                self._push({"owner": "bridge", "markers": [],
                            "reversed": False})
            self.in_command += 1
            try:
                return self.executors[name]()
            finally:
                self.in_command -= 1
        if stripped.startswith("query commandservice"):
            return self._query_commandservice(stripped)
        if stripped.startswith("query layerservice"):
            return self._query_layerservice(stripped)
        if name == "gl.snapshot":
            return self._gl_snapshot(stripped, command)
        if stripped.startswith("select.type"):
            rest = stripped.split()[1:]
            if rest and rest[0] != "?":
                self.select_mode = rest[0]
                return None
            return self.select_mode
        if name not in self.commands:
            raise RuntimeError("unknown command '%s'" % name)
        return None

    def _push(self, step):
        # A new step drops the redo list, as in Modo.
        while self.undo_steps and self.undo_steps[-1]["reversed"]:
            self.undo_steps.pop()
        self.undo_steps.append(step)

    def user_edit(self):
        """An edit the user makes by hand: a step with no bridge marker."""
        self._push({"owner": "user", "markers": [], "reversed": False})

    def record_undo(self, marker):
        if not self.undo_steps or not self.in_command:
            # Outside a command Modo has no step to put it in.
            self.undo_steps.append({"owner": "loose", "markers": [],
                                    "reversed": False})
        self.undo_steps[-1]["markers"].append(marker)

    def _undo(self):
        for step in reversed(self.undo_steps):
            if not step["reversed"]:
                step["reversed"] = True
                for marker in reversed(step["markers"]):
                    marker.undo_Reverse()
                return None
        raise RuntimeError("nothing to undo")

    def _redo(self):
        for step in self.undo_steps:
            if step["reversed"]:
                step["reversed"] = False
                for marker in step["markers"]:
                    marker.undo_Forward()
                return None
        raise RuntimeError("nothing to redo")

    def evalN(self, command):
        result = self.eval(command)
        if result is None:
            return []
        return result if isinstance(result, list) else [result]

    def _gl_snapshot(self, stripped, original):
        """Reject unknown arguments the way Modo does -- with a dialog.

        Without the '!!' prefix that dialog is modal and blocks the main
        thread, which is what hung the bridge.
        """
        for token in stripped.split()[1:]:
            if ":" in token:
                arg = token.split(":", 1)[0]
                if arg not in ("filename",):
                    raise RuntimeError(
                        'Command does not have an argument named "%s".' % arg)
        positional = [t for t in stripped.split()[1:] if ":" not in t]
        if len(positional) > 1:
            raise RuntimeError("Too many arguments.")
        target = None
        for token in stripped.split()[1:]:
            if token.startswith("filename:"):
                target = token.split(":", 1)[1]
            elif ":" not in token:
                target = token
        if target:
            path = target.strip('"')
            try:
                import os
                directory = os.path.dirname(path)
                if directory and not os.path.isdir(directory):
                    os.makedirs(directory)
                with open(path, "wb") as handle:
                    handle.write(b"\x89PNG\r\n\x1a\n" + b"fake" * 8)
            except Exception:
                pass
        self.dialogs_suppressed = original.startswith("!")
        return None

    # Mirrors what Modo 17.1 actually answered when probed live -- including
    # the failures. An earlier version of this fake implemented the attribute
    # names the bridge *guessed* ('command.name ? all', 'cmd.argNames'), so
    # every test passed while every lookup failed on a real Modo. A fake must
    # copy observed behaviour, never the code under test's assumptions.
    _PER_COMMAND = {
        "command.username", "command.desc", "command.tooltip", "command.help",
        "command.example", "command.flags", "command.argNames",
        "command.argUsernames", "command.argTypes", "command.argTypeNames",
        "command.argDescs", "command.argFlags", "command.argExamples",
    }

    def _query_commandservice(self, command):
        parts = command.split()
        attribute = parts[2] if len(parts) > 2 else ""

        if attribute == "commands":
            return sorted(self.commands)
        # Observed on 17.1: these forms do not exist.
        if attribute == "command.name" or attribute.startswith("cmd."):
            raise RuntimeError("command argument parsing failed")
        if attribute not in self._PER_COMMAND:
            self.unknown_attribute_queries.append(attribute)
            raise RuntimeError('ScriptQuery: Unknown attribute "%s"' % attribute)

        # Target may be written with or without braces; both work on 17.1.
        tail = command.split("?", 1)[1].strip() if "?" in command else ""
        target = tail.strip("{} ")
        entry = self.commands.get(target)
        if entry is None:
            # Observed on 17.1 (2026-10-07, twice): a per-command query for
            # an unknown name does not raise -- Modo crashes. FakeModoCrash
            # derives from BaseException so no 'except Exception' in the code
            # under test can swallow it, just as nothing can catch the real
            # crash.
            self.crashes.append(command)
            raise FakeModoCrash("Modo crashed: %s" % command)

        args = entry["args"]
        if attribute == "command.username":
            return [entry["username"]]
        if attribute == "command.desc":
            return ["Fake description for %s" % target]
        if attribute in ("command.tooltip", "command.help", "command.example"):
            return [""]
        if attribute == "command.flags":
            return [100663296]
        if attribute == "command.argNames":
            return [a[0] for a in args]
        if attribute == "command.argUsernames":
            return [a[0].title() for a in args]
        if attribute == "command.argTypeNames":
            return [a[1] for a in args]
        if attribute == "command.argTypes":
            return [3 for _ in args]
        if attribute == "command.argDescs":
            return ["Description of %s" % a[0] for a in args]
        if attribute == "command.argExamples":
            return ["" for _ in args]
        if attribute == "command.argFlags":
            # fCMDARG_OPTIONAL = 1, fCMDARG_QUERY = 2 (verified values).
            return [1 if a[2] else 2 for a in args]
        raise RuntimeError("unreachable")

    def _query_layerservice(self, command):
        if "polys ?" in command:
            return [0, 1, 2, 3, 4]
        if "verts ?" in command:
            return [0, 1, 2]
        if "edges ?" in command:
            return [0, 1]
        if "layer.name" in command:
            return "Mesh"
        if "layer.index" in command:
            return 0
        raise RuntimeError("unsupported layerservice query")


# --------------------------------------------------------------------------
# Tools (Host service + Attributes)
#
# Attribute names, types and defaults copied from what Modo 17.1 returned for
# poly.bevel and prim.cube when spawned through the Host service.
# --------------------------------------------------------------------------

TOOLS = {
    "poly.bevel": [("shift", "distance", 2, 0.0), ("inset", "distance", 2, 0.0),
                   ("segs", "integer", 1, 0), ("group", "boolean", 1, 0),
                   ("matName", "string", 3, "")],
    "prim.cube": [("sizeX", "distance", 2, 1.0), ("sizeY", "distance", 2, 1.0),
                  ("sizeZ", "distance", 2, 1.0), ("segmentsX", "integer", 1, 1),
                  ("sharp", "boolean", 1, 1)],
    "edge.bevel": [("inset", "distance", 2, 0.0)],
    "xfrm.transform": [("SX", "percent", 2, 1.0)],
}


class FakeToolInstance:
    def __init__(self, attributes):
        self._attributes = attributes

    def Count(self):
        return len(self._attributes)

    def Name(self, index):
        return self._attributes[index][0]

    def TypeName(self, index):
        return self._attributes[index][1]

    def Type(self, index):
        return self._attributes[index][2]

    def GetInt(self, index):
        return int(self._attributes[index][3])

    def GetFlt(self, index):
        return float(self._attributes[index][3])

    def GetString(self, index):
        return str(self._attributes[index][3])


class FakeFactory:
    def __init__(self, name):
        self._name = name
        self.spawned = 0

    def Name(self):
        return self._name

    def UserName(self):
        return self._name

    def Spawn(self):
        self.spawned += 1
        return FakeToolInstance(TOOLS[self._name])


class FakeHost:
    def __init__(self):
        self.factories = {name: FakeFactory(name) for name in sorted(TOOLS)}

    def NumServers(self, interface):
        return len(self.factories) if interface == _Symbol.u_TOOL else 0

    def ServerByIndex(self, interface, index):
        return list(self.factories.values())[index]

    def LookupServer(self, interface, name, allow_load):
        if name not in self.factories:
            raise LookupError("no server %s" % name)
        return self.factories[name]


# --------------------------------------------------------------------------
# Module installation
# --------------------------------------------------------------------------

def install():
    """Register fake lx / lxu / lxifc / modo modules in sys.modules."""
    engine = CommandEngine()
    scene = FakeScene()

    lx = types.ModuleType("lx")
    lx.symbol = _Symbol
    lx.eval = engine.eval
    lx.evalN = engine.evalN
    lx.eval1 = lambda command: (engine.evalN(command) or [None])[0]
    lx.out = lambda *args: print(" ".join(str(a) for a in args))
    host = FakeHost()
    lx.service = types.SimpleNamespace(
        Log=lambda: (_ for _ in ()).throw(RuntimeError("no log service")),
        Platform=lambda: (_ for _ in ()).throw(RuntimeError("no platform")),
        Host=lambda: host,
        NotifySys=lambda: notify_sys,
        Undo=lambda: types.SimpleNamespace(
            State=lambda: 1, Record=engine.record_undo),
        Listener=lambda: listener_svc,
    )
    # Session listeners, as lx.service.Listener().AddListener registers them.
    listener_svc = types.SimpleNamespace(added=[])
    listener_svc.AddListener = lambda com: listener_svc.added.append(com)
    class ValueArray:
        """Stand-in for the array Modo passes to cmd_Query."""

        def __init__(self):
            self.target = None

        def set(self, other):
            self.target = other

        def AddInt(self, value):
            self.target.append(int(value))

    class CommandEvent:
        """Wraps a UI client; Event() is what makes a button redraw."""
        fired = []

        def __init__(self, client):
            self.client = client

        def Event(self, flags):
            CommandEvent.fired.append((self.client, flags))

    class SpawnedNotifier:
        def __init__(self):
            self.clients = []

        def AddClient(self, client):
            self.clients.append(client)

        def RemoveClient(self, client):
            if client in self.clients:
                self.clients.remove(client)

    notify_sys = types.SimpleNamespace(spawned=[])

    def spawn(name, args):
        notifier = SpawnedNotifier()
        notify_sys.spawned.append((name, notifier))
        return notifier

    notify_sys.Spawn = spawn

    lx.object = types.SimpleNamespace(Attributes=lambda obj: obj,
                                      Unknown=lambda obj: obj,
                                      ValueArray=ValueArray,
                                      CommandEvent=CommandEvent)
    lx.result = types.SimpleNamespace(OK=0)
    lx.host = host
    lx.bless = lambda cls, name: None
    lx.engine = engine

    lxu = types.ModuleType("lxu")
    lxu.command = types.ModuleType("lxu.command")

    class BasicCommand:
        """Mirrors lxu.command.BasicCommand + lxu.attributes.DynamicAttributes.

        Faithful enough to catch the mistakes that matter: arguments must be
        declared with dyna_Add before basic_SetFlags refers to them by index,
        and the index passed to basic_SetFlags must match the declaration
        order. Both are silent bugs in Modo and easy to get wrong.
        """

        def __init__(self):
            self._names = []
            self._types = []
            self._flags = []
            self._values = {}

        def dyna_Add(self, name, arg_type):
            self._names.append(name)
            self._types.append(arg_type)
            self._flags.append(0)

        def basic_SetFlags(self, index, flags):
            if index >= len(self._flags):
                raise IndexError(
                    "basic_SetFlags(%d) called before dyna_Add defined that "
                    "argument (only %d declared)" % (index, len(self._flags)))
            self._flags[index] = flags

        def dyna_IsSet(self, index):
            return index in self._values

        def dyna_Int(self, index, value=0):
            return self._values.get(index, value)

        def dyna_Float(self, index, value=0.0):
            return self._values.get(index, value)

        def dyna_String(self, index, value=""):
            return self._values.get(index, value)

        def dyna_Bool(self, index, value=False):
            return self._values.get(index, value)

        def cmd_Flags(self):
            return 0

        def basic_Enable(self, msg):
            return True

    lxu.command.BasicCommand = BasicCommand
    lxu.select = types.ModuleType("lxu.select")

    lxifc = types.ModuleType("lxifc")

    class Visitor:
        pass

    class Notifier:
        pass

    class Undo:
        pass

    lxifc.Visitor = Visitor
    lxifc.Notifier = Notifier
    lxifc.Undo = Undo

    class SessionListener:
        pass

    lxifc.SessionListener = SessionListener

    modo = types.ModuleType("modo")
    modo.scene = types.ModuleType("modo.scene")
    modo.scene.current = lambda: scene
    modo.ChannelTriple = ChannelTriple
    modo.Matrix4 = Matrix4
    modo.Channel = Channel
    modo.Item = FakeItem
    modo.the_scene = scene

    for name, module in (("lx", lx), ("lxu", lxu), ("lxu.command", lxu.command),
                         ("lxu.select", lxu.select), ("lxifc", lxifc),
                         ("modo", modo), ("modo.scene", modo.scene)):
        sys.modules[name] = module

    return types.SimpleNamespace(lx=lx, modo=modo, scene=scene, engine=engine,
                                 listeners=listener_svc)


def build_demo_scene(scene):
    """A small scene with hierarchy, a shader tree and a shadeLoc link."""
    S = _Symbol

    def channels(**kwargs):
        out = {}
        for key, value in kwargs.items():
            if isinstance(value, int) and not isinstance(value, bool):
                out[key] = FakeChannel(key, value, S.iCHANTYPE_INTEGER,
                                       "integer", "integer")
            elif isinstance(value, str):
                out[key] = FakeChannel(key, value, S.iCHANTYPE_STORAGE,
                                       "string", "string")
            else:
                out[key] = FakeChannel(key, value)
        return out

    root = FakeItem("Table", "item001", "mesh",
                    channels(visible=1.0, wireframe=0.0))
    scene.add(root)

    for index in range(4):
        leg = FakeItem("Leg%d" % (index + 1), "item00%d" % (index + 2), "mesh",
                       channels(visible=1.0), parent=root)
        scene.add(leg)

    camera = FakeItem("Camera", "cam001", "camera",
                      channels(focalLen=50.0, fStop=5.6))
    scene.add(camera)
    scene.renderCamera = camera

    renderer = FakeItem("Render", "render001", S.sITYPE_POLYRENDER,
                        channels(res=1.0))
    scene.add(renderer)

    material = FakeItem("Wood", "mat001", S.sITYPE_ADVANCEDMATERIAL,
                        channels(diffAmt=0.8, rough=0.35, metallic=0.0,
                                 brdfType=1),
                        parent=renderer)
    scene.add(material)

    imagemap = FakeItem("WoodDiffuse", "tex001", S.sITYPE_IMAGEMAP,
                        channels(effect="diffuse", opacity=1.0, blend=1),
                        parent=renderer)
    scene.add(imagemap)

    locator = FakeItem("WoodDiffuse Locator", "loc001", S.sITYPE_TEXTURELOC,
                       channels(projType=1, uvMap="Texture"))
    scene.add(locator)
    still = FakeItem("wood.png", "still001", S.sITYPE_VIDEOSTILL,
                     channels(filename="/tex/wood.png"))
    scene.add(still)
    imagemap._shadeloc = [locator, still]

    scene.selected = [root]
    return scene
