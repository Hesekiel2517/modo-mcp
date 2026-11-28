"""Knowledge index: SDK discovery, ranking and lookup.

The failure this guards against is silent: an index built without the sdk
category still works, just much worse, and nothing in the tool output says so.
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from modo_mcp.knowledge.build_index import build, index_sdk
from modo_mcp.knowledge.index import Document, KnowledgeIndex

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


# A miniature SDK laid out like the real one: packages nested a few levels
# down, plus a single-file module (lxifc ships as lxifc.py, not a package).
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    scripts = root / "extra" / "Python" / "Scripts"
    (scripts / "modo").mkdir(parents=True)
    (scripts / "lxu").mkdir()
    (scripts / "lxserv").mkdir()

    (scripts / "modo" / "__init__.py").write_text("")
    (scripts / "modo" / "scene.py").write_text(
        "class Scene:\n"
        "    def items(self, itype=None):\n"
        "        '''All items of a type.'''\n"
        "        return []\n"
        "    def addItem(self, itype):\n"
        "        return None\n")
    (scripts / "modo" / "item.py").write_text(
        "class Item:\n"
        "    def childAtIndex(self, index):\n"
        "        '''Child at index.'''\n"
        "        return None\n")
    (scripts / "lxu" / "__init__.py").write_text("")
    (scripts / "lxu" / "command.py").write_text(
        "class BasicCommand:\n"
        "    def dyna_Add(self, name, type):\n"
        "        pass\n")
    (scripts / "lxifc.py").write_text(
        "class Visitor:\n"
        "    def vis_Evaluate(self):\n"
        "        pass\n")
    (scripts / "ppi_select.py").write_text(
        "# Randomly select polygons\n"
        "import lx\n"
        "lx.eval('select.type polygon')\n")
    (scripts / "lxserv" / "myCmd.py").write_text(
        "import lxu.command\n"
        "class Cmd(lxu.command.BasicCommand):\n"
        "    pass\n")

    print("\n== SDK is found wherever --scripts points ==")
    for label, path in (("exact Scripts dir", scripts),
                        ("one level up", scripts.parent),
                        ("archive root", root)):
        count = len(index_sdk(path))
        check(f"SDK found from {label}", count > 0, f"got {count}")

    print("\n== categories are all populated ==")
    index = build([root], [], [])
    stats = index.stats()
    by_category = stats["by_category"]
    for category in ("sdk", "script", "plugin"):
        check(f"{category} indexed", by_category.get(category, 0) > 0,
              str(by_category))
    check("single-file module indexed as sdk, not script",
          any(d.qualified_name.startswith("lxifc.")
              for d in index.documents if d.category == "sdk"),
          str([d.qualified_name for d in index.documents
               if d.category == "sdk"]))
    check("lxifc.py not double-counted as a script",
          not any(d.title == "lxifc" and d.category == "script"
                  for d in index.documents))
    check("lxserv file classed as plugin",
          any(d.category == "plugin" and d.title == "myCmd"
              for d in index.documents))

    print("\n== dotted names rank correctly ==")
    # The module segment is routinely omitted when naming a method.
    for query, expected in (("modo.Scene.items", "modo.scene.Scene.items"),
                            ("childAtIndex", "modo.item.Item.childAtIndex"),
                            ("Scene.addItem", "modo.scene.Scene.addItem")):
        hits = index.search(query, limit=3)
        top = hits[0][0].qualified_name if hits else None
        check(f"search {query!r}", top == expected, f"got {top}")

    print("\n== direct lookup tolerates omitted segments ==")
    for query in ("modo.scene.Scene.items", "modo.Scene.items", "Scene.items"):
        doc = index.get(query)
        check(f"get {query!r}",
              doc is not None and doc.qualified_name == "modo.scene.Scene.items",
              str(doc.qualified_name if doc else None))

    print("\n== round trip through disk ==")
    path = root / "index.json"
    index.save(path)
    reloaded = KnowledgeIndex.load(path)
    check("save/load preserves documents",
          len(reloaded.documents) == len(index.documents))
    check("search works after reload",
          reloaded.search("childAtIndex", limit=1)[0][0].qualified_name
          == "modo.item.Item.childAtIndex")
    check("missing index file loads empty, does not raise",
          len(KnowledgeIndex.load(root / "nope.json").documents) == 0)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
