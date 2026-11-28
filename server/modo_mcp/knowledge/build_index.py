"""Build the knowledge index from local Modo code.

Usage:
    python -m modo_mcp.knowledge.build_index \\
        --scripts /path/to/python3kit/extra/Python/Scripts \\
        --repo    /path/to/ShaderTreeToUSD-main \\
        --out     ~/.modo_mcp/index.json

Points at directories rather than shipping a corpus: the collection is the
user's own, it is large, and it keeps growing. Re-run after adding scripts.
"""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

from .index import Document, KnowledgeIndex

# Directories that are vendored third-party code rather than Modo examples --
# indexing PySide6 or exifread would bury the signal completely.
SKIP_DIRS = {"__pycache__", "PySide6", "shiboken6", "exifread", "fnpxr",
             "sitecustomize", ".git", "node_modules", "__MACOSX"}

SDK_PACKAGES = {"modo", "lxu", "lxifc"}


def _should_skip(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _leading_comment(source: str, limit: int = 40) -> str:
    """First comment/docstring block -- usually says what a script is for."""
    lines = []
    for line in source.splitlines()[:limit]:
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith('"""'):
            lines.append(stripped.lstrip("#").strip().strip('"'))
        elif stripped and lines:
            break
    return " ".join(x for x in lines if x)[:400]


def _find_sdk_roots(root: Path) -> list[tuple[Path, Path]]:
    """Locate the SDK inside root, wherever it sits.

    Requiring --scripts to point at the exact directory holding modo/ and lxu/
    was too brittle: one level off produced a silently SDK-less index. Search
    for the packages instead, and accept single-file modules too -- lxifc ships
    as lxifc.py, not as a package.

    Returns (import_root, path) pairs, where import_root is what module names
    are computed relative to.
    """
    found: list[tuple[Path, Path]] = []
    seen: set[Path] = set()

    for name in sorted(SDK_PACKAGES):
        for marker in root.rglob(f"{name}/__init__.py"):
            if _should_skip(marker):
                continue
            package_dir = marker.parent
            if package_dir in seen:
                continue
            seen.add(package_dir)
            found.append((package_dir.parent, package_dir))

        for module in root.rglob(f"{name}.py"):
            if _should_skip(module) or module.parent.name == name:
                continue
            if module in seen:
                continue
            seen.add(module)
            found.append((module.parent, module))

    return found


def index_sdk(root: Path) -> list[Document]:
    """One document per top-level function/class in the bundled SDK."""
    documents: list[Document] = []
    for import_root, target in _find_sdk_roots(root):
        files = ([target] if target.is_file()
                 else sorted(target.rglob("*.py")))
        for path in files:
            if _should_skip(path):
                continue
            source = _read(path)
            if source is None:
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            module = ".".join(path.relative_to(import_root)
                              .with_suffix("").parts)
            lines = source.splitlines()
            for node in tree.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                         ast.ClassDef)):
                    continue
                documents.extend(
                    _sdk_documents(node, module, lines, str(path)))
    return documents


def _sdk_documents(node, module: str, lines: list[str],
                   source_path: str) -> list[Document]:
    text = "\n".join(lines[node.lineno - 1:(node.end_lineno or node.lineno)])
    qualified = f"{module}.{node.name}"
    docs = [Document(
        doc_id=f"sdk:{qualified}",
        category="sdk",
        title=f"{qualified}{'()' if not isinstance(node, ast.ClassDef) else ''}",
        source=source_path,
        text=text,
        qualified_name=qualified,
        meta={"kind": type(node).__name__, "docstring": ast.get_docstring(node) or ""},
    )]
    if isinstance(node, ast.ClassDef):
        # Methods indexed separately: "modo.Scene.items" is what a model asks
        # for, not the whole 900-line class.
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name.startswith("_") and child.name != "__init__":
                    continue
                child_text = "\n".join(
                    lines[child.lineno - 1:(child.end_lineno or child.lineno)])
                child_qualified = f"{qualified}.{child.name}"
                docs.append(Document(
                    doc_id=f"sdk:{child_qualified}",
                    category="sdk",
                    title=f"{child_qualified}()",
                    source=source_path,
                    text=child_text,
                    qualified_name=child_qualified,
                    meta={"kind": "method",
                          "docstring": ast.get_docstring(child) or ""},
                ))
    return docs


def index_scripts(root: Path) -> list[Document]:
    """Standalone scripts and lxserv plugins, split by style.

    The distinction matters: fire-and-forget scripts show the lx.eval idioms a
    model should emit through run_python, while lxserv plugins show the
    BasicCommand/listener patterns used to extend Modo itself.
    """
    documents: list[Document] = []
    for path in sorted(root.rglob("*.py")):
        if _should_skip(path):
            continue
        relative = path.relative_to(root)
        if any(part in SDK_PACKAGES for part in relative.parts[:-1]):
            continue
        if path.stem in SDK_PACKAGES:  # lxifc.py -- already indexed as sdk
            continue
        source = _read(path)
        if source is None or not source.strip():
            continue
        category = "plugin" if "lxserv" in path.parts else "script"
        documents.append(Document(
            doc_id=f"{category}:{path.name}",
            category=category,
            title=path.stem,
            source=str(path),
            text=source,
            qualified_name=path.stem,
            meta={"summary": _leading_comment(source),
                  "lines": source.count("\n") + 1},
        ))
    return documents


_ROUND_RE = re.compile(r"^#{1,4}\s*(Round\s+\d+.*)$", re.M | re.I)


def index_facts(paths: list[Path]) -> list[Document]:
    """Verified API notes from project CLAUDE.md / README files.

    These files record what was actually tested against Modo -- which call
    works, which one silently loses data, which approach was abandoned. That is
    exactly the knowledge a model cannot get from training data, so it is worth
    indexing as its own category.
    """
    documents: list[Document] = []
    for path in paths:
        source = _read(path)
        if source is None:
            continue
        matches = list(_ROUND_RE.finditer(source))
        if matches:
            for i, match in enumerate(matches):
                end = matches[i + 1].start() if i + 1 < len(matches) else len(source)
                body = source[match.start():end].strip()
                if len(body) < 40:
                    continue
                documents.append(Document(
                    doc_id=f"facts:{path.stem}:{i}",
                    category="facts",
                    title=match.group(1).strip()[:100],
                    source=str(path),
                    text=body,
                    meta={"project": path.parent.name},
                ))
        else:
            for i, block in enumerate(_split_sections(source)):
                if len(block.strip()) < 120:
                    continue
                heading = block.strip().splitlines()[0].lstrip("# ").strip()
                documents.append(Document(
                    doc_id=f"facts:{path.stem}:{i}",
                    category="facts",
                    title=heading[:100] or path.stem,
                    source=str(path),
                    text=block.strip(),
                    meta={"project": path.parent.name},
                ))
    return documents


def _split_sections(text: str) -> list[str]:
    parts, current = [], []
    for line in text.splitlines():
        if line.startswith("#") and current:
            parts.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        parts.append("\n".join(current))
    return parts


BUNDLED_FACTS_DIR = Path(__file__).resolve().parent / "facts"


def bundled_facts() -> list[Document]:
    """Facts shipped with the server, plus the known-issues registry.

    Always part of the index, whatever the user points the builder at: these
    are hard-won observations about Modo itself, useful to everyone.
    """
    documents = index_facts(sorted(BUNDLED_FACTS_DIR.glob("*.md")))
    from .. import risky
    documents.append(Document(
        doc_id="facts:bundled:known_issues",
        category="facts",
        title="Known unstable Modo commands",
        source="modo_mcp/risky.py",
        text=risky.as_markdown(),
        meta={"project": "modo-mcp"},
    ))
    for doc in documents:
        if not doc.doc_id.startswith("facts:bundled:"):
            doc.doc_id = "facts:bundled:" + doc.doc_id.split(":", 1)[-1]
    return documents


def build(scripts: list[Path], repos: list[Path], facts: list[Path]) -> KnowledgeIndex:
    documents: list[Document] = bundled_facts()
    for root in scripts:
        documents.extend(index_sdk(root))
        documents.extend(index_scripts(root))
    for root in repos:
        documents.extend(index_scripts(root))
        documents.extend(index_facts(
            [p for p in root.rglob("*.md") if not _should_skip(p)]))
    documents.extend(index_facts(facts))

    seen, unique = set(), []
    for doc in documents:
        if doc.doc_id in seen:
            continue
        seen.add(doc.doc_id)
        unique.append(doc)
    return KnowledgeIndex(unique)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scripts", action="append", type=Path, default=[],
                        help="Modo Scripts dir (contains modo/, lxu/, lxserv/)")
    parser.add_argument("--repo", action="append", type=Path, default=[],
                        help="Plugin/kit repo to index (code + markdown notes)")
    parser.add_argument("--facts", action="append", type=Path, default=[],
                        help="Extra markdown file of verified API notes")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    index = build(args.scripts, args.repo, args.facts)
    index.save(args.out)
    stats = index.stats()
    print(f"Indexed {stats['documents']} documents "
          f"({stats['unique_terms']} terms) -> {args.out}")
    for category in ("sdk", "script", "plugin", "facts"):
        print(f"  {category:8} {stats['by_category'].get(category, 0)}")

    if not stats["by_category"].get("sdk"):
        print("\nWARNING: no SDK entries were indexed.\n"
              "  The sdk category carries the real signatures of modo/ and "
              "lxu/ and is what keeps the\n"
              "  model from inventing API calls -- an index without it is "
              "much less useful.\n"
              "  Pass --scripts pointing at a directory that contains modo/ "
              "and lxu/ somewhere beneath\n"
              "  it, e.g. <python3kit>/extra/Python/Scripts, or your Modo "
              "install's Scripts folder.")


if __name__ == "__main__":
    main()
