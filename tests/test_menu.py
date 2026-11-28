"""Menu configuration: everything it references must exist.

A mistake here fails silently in Modo -- a misspelt command gives a dead
button, a missing icon an empty one -- so the references are checked here.
"""

import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "kit" / "mcp_bridge"
PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


print("\n== configuration files ==")
cfgs = sorted(KIT.rglob("*.cfg"))
for cfg in cfgs:
    text = cfg.read_text(encoding="utf-8")
    declaration = re.match(r'<\?xml version="([^"]+)"', text)
    # An earlier version bump rewrote this to "0.2.0" by accident.
    check(f"{cfg.name} declares XML 1.0",
          declaration is not None and declaration.group(1) == "1.0",
          declaration.group(0) if declaration else "no declaration")
    try:
        ET.parse(cfg)
        check(f"{cfg.name} is well-formed", True)
    except ET.ParseError as exc:
        check(f"{cfg.name} is well-formed", False, str(exc))

imports = [node.text for node in ET.parse(KIT / "index.cfg").getroot().findall("import")]
check("index.cfg imports Configs", "Configs" in imports, str(imports))
# The command category only took effect from a separate config file; merged
# into index.cfg it was ignored on Modo 17.1.
cmdhelp_root = ET.parse(KIT / "Configs" / "mcp_bridge_cmdhelp.cfg").getroot()
check("command categories live in their own config file",
      cmdhelp_root.find("atom[@type='CommandCategories']") is not None)
for cfg in cfgs:
    for comment in re.findall(r"<!--(.*?)-->", cfg.read_text(encoding="utf-8"), re.S):
        if "--" in comment:
            check(f"{cfg.name}: no '--' inside comments (invalid XML)", False, comment[:60])
            break
    else:
        check(f"{cfg.name}: no '--' inside comments (invalid XML)", True)

print("\n== commands referenced by the menu ==")
menu = ET.parse(KIT / "Configs" / "mcp_bridge_menu.cfg").getroot()
plugin_source = (KIT / "Scripts" / "lxserv" / "mcp_bridge_cmds.py").read_text()
blessed = set(re.findall(r'lx\.bless\(\w+,\s*"([^"]+)"\)', plugin_source))
blessed.discard("mcpBridge.notifier")  # a notifier, not a command
check("bless calls found", len(blessed) >= 10, str(blessed))

controls = [node.get("val") for node in menu.iter("list")
            if node.get("type") == "Control"]
commands = [val.split()[1] for val in controls if val.startswith("cmd ")]
check("menu has command controls", len(commands) >= 8, str(commands))
for name in commands:
    check(f"menu command {name} exists", name in blessed)

for val in controls:
    if val.startswith("cmd ") and val.endswith(" ?"):
        name = val.split()[1]
        class_name = re.search(r'lx\.bless\((\w+),\s*"%s"\)' % re.escape(name),
                               plugin_source).group(1)
        check(f"checkbox {name} is a queryable toggle",
              re.search(r"class %s\(_Toggle\)" % class_name, plugin_source)
              is not None, class_name)

print("\n== sheets and structure ==")
sheets = {node.get("key") for node in menu.iter("hash") if node.get("type") == "Sheet"}
for val in controls:
    if val.startswith("sub "):
        target = val.split()[1]
        check(f"sub-sheet {target} is defined", target in sheets)
hashes = [node.text for node in menu.iter("atom") if node.get("type") == "Hash"]
dividers = [h for h in hashes if h.endswith(":control")]
check("divider hashes are unique", len(dividers) == len(set(dividers)), str(dividers))
tail = [node for node in menu.iter("hash")
        if node.get("type") == "InCategory" and node.get("key") == "modoModesTail#tail"]
check("no entry under Kits any more", len(tail) == 0)


def sheet(key):
    return next(node for node in menu.iter("hash")
                if node.get("type") == "Sheet" and node.get("key") == key)


placed_sheets = [node for node in menu.iter("hash") if node.get("type") == "Sheet"
                 and any(c.get("type") == "InCategory" and
                         c.get("key").startswith("TemplateModesToolbar")
                         for c in node.findall("hash"))]
check("exactly one sheet in the top toolbar", len(placed_sheets) == 1,
      str([n.get("key") for n in placed_sheets]))
top_sheet = sheet("mcpBridge_TopBar:sheet")
cats = [c.get("key") for c in top_sheet.findall("hash") if c.get("type") == "InCategory"]
# TemplateModesToolbar#head is verified to show on Modo 17.1; the head of
# TemplateModesToolbarLeft (right of the EOL kit's button) does not.
check("attaches to the verified top-toolbar anchor",
      cats == ["TemplateModesToolbar#head"], str(cats))
check("no kit-wide override of TemplateModesToolbar",
      not any(node.get("key") == "TemplateModesToolbar" for node in menu.iter("hash")
              if node.get("type") == "Sheet"))
buttons = top_sheet.findall("list")
check("exactly one button", [b.get("val") for b in buttons] == ["cmd mcpBridge.menu ?"],
      str([b.get("val") for b in buttons]))
check("button reads MCP",
      buttons and buttons[0].find("atom[@type='Label']").text == "MCP")
check("button is drawn as a toggle button, so Modo paints it orange when on",
      buttons and buttons[0].find("atom[@type='BooleanStyle']").text == "button")
check("button shows text, not an icon",
      top_sheet.find("atom[@type='IconMode']").text == "text")

# A sheet embedded with "sub" in two places vanished from both, including the
# Kits popover where it had worked. "sub" places a sheet once; reuse is "ref".
subs = [val.split()[1] for val in controls if val.startswith("sub ")]
twice = sorted({s_ for s_ in subs if subs.count(s_) > 1})
check("no sheet is embedded with 'sub' twice", not twice, str(twice))
all_hashes = [node.text for node in menu.iter("atom") if node.get("type") == "Hash"]
dupes = sorted({h for h in all_hashes if all_hashes.count(h) > 1})
check("control hashes are unique", not dupes, str(dupes))

# A toolbar button in icon-only mode whose icon fails to resolve is drawn
# empty: invisible. So a sheet placed in one of Modo's bars may be icon-only
# only if every control in it names an icon this kit defines.
_icon_cfg = ET.parse(KIT / "Configs" / "mcp_bridge_icons.cfg").getroot()
_defined_icons = {node.get("key") for node in _icon_cfg.iter("hash")
                  if node.get("type") == "Icon"}
for node in menu.iter("hash"):
    if node.get("type") != "Sheet":
        continue
    placed = [c for c in node.findall("hash") if c.get("type") == "InCategory"
              and not c.get("key").startswith("ExtensionHelp")]
    mode = node.find("atom[@type='IconMode']")
    if placed and mode is not None and mode.text == "icon":
        for control in node.findall("list"):
            fixed = control.find("atom[@type='IconResource']")
            if fixed is not None:
                names = [fixed.text]
            else:
                # Icon chosen at runtime: every name basic_Icon can return.
                command = control.get("val").split()[1]
                cls = re.search(r'lx\.bless\((\w+),\s*"%s"\)' % re.escape(command),
                                plugin_source).group(1)
                body = re.search(r"class %s\(.*?(?=\nclass |\nlx\.bless|\Z)" % cls,
                                 plugin_source, re.S).group(0)
                icon_fn = re.search(r"def basic_Icon\(self\):(.*?)(?=\n    def |\Z)",
                                    body, re.S)
                names = re.findall(r'"(mcpBridge\.[\w.]+)"', icon_fn.group(1)) if icon_fn else []
            check(f"{control.get('val')}: every icon it can show is defined",
                  bool(names) and all(n + "_20" in _defined_icons and
                                      n + "_32" in _defined_icons for n in names),
                  str(names))

print("\n== icons ==")
icons = ET.parse(KIT / "Configs" / "mcp_bridge_icons.cfg").getroot()
images = {node.get("key"): node.text for node in icons.iter("hash")
          if node.get("type") == "Image"}
defined = {}
for node in icons.iter("hash"):
    if node.get("type") == "Icon":
        defined[node.get("key")] = (node.find("atom[@type='Source']").text,
                                    node.find("atom[@type='Grid']").text)
resources = {node.text for node in menu.iter("atom")
             if node.get("type") == "IconResource" and node.text}
for resource in sorted(resources):
    for size in (20, 32):
        key = f"{resource}_{size}"
        check(f"icon {key} defined", key in defined)
        if key not in defined:
            continue
        source, grid = defined[key]
        alias = images.get(source, "")
        check(f"{key} uses this kit's alias", alias.startswith("kit_mcp_bridge:"), alias)
        path = KIT / alias.split(":", 1)[1]
        check(f"{key} image exists", path.is_file(), str(path))
        if path.is_file():
            from PIL import Image
            width, height = Image.open(path).size
            gx, gy, gw, gh = (int(v) for v in grid.split())
            check(f"{key} grid fits the image", gx + gw <= width and gy + gh <= height,
                  f"grid {grid} vs {width}x{height}")

print("\n== installer ==")
with tempfile.TemporaryDirectory() as tmp:
    result = subprocess.run([sys.executable, str(KIT / "build_lpk.py"), "--out", tmp],
                            capture_output=True, text=True)
    (KIT / "index.xml").unlink(missing_ok=True)
    lpk = Path(tmp) / "mcp_bridge.lpk"
    names = zipfile.ZipFile(lpk).namelist() if lpk.exists() else []
    for needed in ("index.cfg", "Configs/mcp_bridge_menu.cfg",
                   "Configs/mcp_bridge_icons.cfg", "Configs/mcp_bridge_cmdhelp.cfg",
                   "images/icons_20.png", "images/icons_32.png", "docs/index.html"):
        check(f"installer ships {needed}", needed in names)

print("\n== command help, categories, startup ==")
help_cfg = cmdhelp_root
help_entries = {}
for node in help_cfg.iter("hash"):
    if node.get("type") == "Command":
        name = node.get("key").split("@")[0]
        help_entries[name] = [arg.get("key") for arg in node.findall("hash")
                              if arg.get("type") == "Argument"]
categories = {node.get("key").split(":", 1)[1]: node.text
              for node in help_cfg.iter("hash") if node.get("type") == "C"}

# Arguments each command really declares, read from the plugin source.
class_of = dict((name, cls) for cls, name in
                re.findall(r'lx\.bless\((\w+),\s*"([^"]+)"\)', plugin_source))
declared = {}
for name, cls in class_of.items():
    body = re.search(r"class %s\(([^)]*)\):(.*?)(?=\nclass |\nlx\.bless|\Z)" % cls,
                     plugin_source, re.S)
    bases, text = body.group(1), body.group(2)
    args = re.findall(r'dyna_Add\("(\w+)"', text)
    if not args and "_Toggle" in bases:
        args = ["state"]
    declared[name] = args

for name in sorted(blessed):
    check(f"{name} has a description in the command list", name in help_entries)
    check(f"{name} has a category", categories.get(name) == "mcpBridge",
          str(categories.get(name)))
    if name in help_entries:
        check(f"{name} documents exactly its arguments",
              help_entries[name] == declared.get(name, []),
              f"help {help_entries[name]} vs code {declared.get(name)}")

startup = [node.text for node in help_cfg.iter("list") if node.get("type") == "Command"]
check("one startup command", startup == ["mcpBridge.boot"], str(startup))
check("startup command exists", all(c in blessed for c in startup))

print("\n== documentation page ==")
from html.parser import HTMLParser

doc_path = KIT / "docs" / "index.html"
doc = doc_path.read_text(encoding="utf-8")


class Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.anchors, self.external = set(), [], []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.add(attrs["id"])
        href = attrs.get("href") or ""
        if href.startswith("#"):
            self.anchors.append(href[1:])
        # Anything loaded (not merely linked) must be inside the file.
        for key in ("src",):
            if attrs.get(key, "").startswith(("http:", "https:", "//")):
                self.external.append(attrs[key])
        if tag == "link" and attrs.get("href", "").startswith(("http", "//")):
            self.external.append(attrs["href"])


collector = Collector()
collector.feed(doc)
check("page loads nothing from the internet",
      not collector.external and "@import" not in doc and "url(http" not in doc,
      str(collector.external))
missing = [a for a in collector.anchors if a not in collector.ids]
check("every in-page link has a target", not missing, str(missing))

for name in sorted(blessed):
    check(f"{name} is documented", name in doc)

kit_version = re.search(r'version="([^"]+)">', (KIT / "index.cfg").read_text()).group(1)
check("documented version matches the kit",
      f"Version {kit_version}" in doc and f"version {kit_version}" in doc, kit_version)
for label in re.findall(r'<atom type="Label">([^<]+)</atom>', (KIT / "Configs" /
                        "mcp_bridge_menu.cfg").read_text()):
    if label in ("MCP Bridge", "MCP Bridge Kit Help", "MCP Bridge Menu"):
        continue
    check(f"menu entry '{label}' appears in the documentation", label in doc)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
