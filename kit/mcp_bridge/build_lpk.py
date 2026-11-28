#!/usr/bin/env python3
"""Package the bridge kit as a .lpk installer.

An .lpk is a zip carrying an index.xml manifest; Modo installs it on
double-click or via drag-and-drop, so users never touch their kit folder by
hand. Manifest shape follows lpkIndexCreator.py / ShaderTreeToUSD's build_lpk.py.

    python build_lpk.py [--version 1710] [--out dist/]
"""

import argparse
import os
import zipfile
from pathlib import Path

KIT_NAME = "mcp_bridge"
KIT_ROOT = Path(__file__).resolve().parent

# Nothing here needs shipping and __pycache__ actively breaks reinstalls by
# leaving stale bytecode behind.
EXCLUDE_DIRS = {"__pycache__", ".git", "__MACOSX", "dist"}
EXCLUDE_FILES = {".DS_Store", "build_lpk.py", "index.xml"}  # index.xml is generated, not shipped as a source


def collect_files(root: Path) -> list[Path]:
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in EXCLUDE_DIRS for part in path.relative_to(root).parts):
            continue
        if path.name in EXCLUDE_FILES or path.suffix == ".pyc":
            continue
        files.append(path)
    return files


def build_index_xml(files: list[Path], root: Path, version: str,
                    message: str) -> str:
    lines = ['<?xml version="1.0" encoding="utf-8"?>',
             '<package version="%s">' % version,
             '\t<kit name="%s" restart="YES">' % KIT_NAME]
    for path in files:
        relative = path.relative_to(root).as_posix()
        lines.append('\t\t<source target="%s/%s">%s</source>'
                     % (KIT_NAME, relative, relative))
    lines.append('\t</kit>')
    lines.append('\t<message button="OK">%s</message>' % message)
    lines.append('</package>')
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="1710",
                        help="minimum Modo version, e.g. 1710 for 17.1")
    parser.add_argument("--out", type=Path, default=KIT_ROOT / "dist")
    args = parser.parse_args()

    files = collect_files(KIT_ROOT)
    if not files:
        raise SystemExit("no files found to package")

    message = (
        "Modo MCP bridge installed.\n\n"
        "Start it with the command:  mcpBridge.start\n"
        "Check it with:              mcpBridge.status\n\n"
        "If status reports pump=manual, bind mcpBridge.pump to a key or "
        "form button -- queued requests only run when it fires."
    )
    index_xml = build_index_xml(files, KIT_ROOT, args.version, message)
    (KIT_ROOT / "index.xml").write_text(index_xml, encoding="utf-8")

    args.out.mkdir(parents=True, exist_ok=True)
    lpk_path = args.out / ("%s.lpk" % KIT_NAME)
    with zipfile.ZipFile(lpk_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("index.xml", index_xml)
        for path in files:
            archive.write(path, path.relative_to(KIT_ROOT).as_posix())

    size_kb = os.path.getsize(lpk_path) / 1024
    print("Built %s (%d files, %.1f kB)" % (lpk_path, len(files), size_kb))
    print("Install: double-click the .lpk, or drag it into a Modo viewport.")


if __name__ == "__main__":
    main()
