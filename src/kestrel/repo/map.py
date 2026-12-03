"""Lean, mtime-cached structural RepoMap (AST for Python + regex for JS/TS/Go/Rust)."""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".kestrel",
    }
)
_SUPPORTED_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".rb", ".c", ".h", ".cpp"}
)
_MAX_FILE_BYTES = 512 * 1024

_GENERIC_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:pub\s+)?"
    r"(?:function|class|interface|type|struct|enum|trait|fn|func|def)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_GENERIC_IMPORT_RE = re.compile(
    r"^\s*(?:import\s+.*?\s+from\s+['\"]([^'\"]+)['\"]|import\s+['\"]([^'\"]+)['\"]|use\s+([A-Za-z0-9_:]+))",
    re.MULTILINE,
)


@dataclass(frozen=True)
class SymbolEntry:
    path: str
    name: str
    kind: str  # class | function | method | type
    line: int
    signature: str = ""


@dataclass(frozen=True)
class FileIndex:
    path: str
    symbols: tuple[SymbolEntry, ...]
    imports: tuple[str, ...]
    line_count: int


class RepoMap:
    """Fast mtime-cached repository symbol and import index (~250 lines vs v0.5's 5,207 lines)."""

    def __init__(self, root: Path, *, cache_db: Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve()
        self.cache_db = cache_db
        self._conn: sqlite3.Connection | None = None
        if cache_db is not None:
            cache_db.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(cache_db), check_same_thread=False)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_cache (
                    rel_path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size     INTEGER NOT NULL,
                    data_json TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def scan(self, *, max_files: int = 2_000) -> list[FileIndex]:
        """Incrementally index repository files using (mtime_ns, size) cache validation."""
        indexed: list[FileIndex] = []
        seen_paths: set[str] = set()
        for path in sorted(self.root.rglob("*")):
            if len(indexed) >= max_files:
                break
            if any(part in _SKIP_DIRS for part in path.relative_to(self.root).parts):
                continue
            if not path.is_file() or path.suffix.lower() not in _SUPPORTED_SUFFIXES:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size > _MAX_FILE_BYTES:
                continue
            rel = path.relative_to(self.root).as_posix()
            seen_paths.add(rel)

            cached = self._load_cached(rel, st.st_mtime_ns, st.st_size)
            if cached is not None:
                indexed.append(cached)
                continue

            entry = _parse_file(path, rel)
            self._save_cached(rel, st.st_mtime_ns, st.st_size, entry)
            indexed.append(entry)

        if self._conn is not None and seen_paths:
            existing = {
                row[0] for row in self._conn.execute("SELECT rel_path FROM file_cache").fetchall()
            }
            stale = existing - seen_paths
            if stale:
                self._conn.executemany(
                    "DELETE FROM file_cache WHERE rel_path = ?", [(p,) for p in stale]
                )
                self._conn.commit()
        return indexed

    def find_symbol(self, name: str, *, limit: int = 20) -> list[SymbolEntry]:
        needle = name.lower()
        exact: list[SymbolEntry] = []
        partial: list[SymbolEntry] = []
        for fi in self.scan():
            for sym in fi.symbols:
                low = sym.name.lower()
                if low == needle:
                    exact.append(sym)
                elif needle in low:
                    partial.append(sym)
        return (exact + partial)[:limit]

    def find_references(self, symbol: str, *, limit: int = 40) -> list[dict[str, object]]:
        pattern = re.compile(rf"\b{re.escape(symbol)}\b")
        hits: list[dict[str, object]] = []
        for fi in self.scan():
            try:
                text = (self.root / fi.path).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for idx, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    hits.append({"path": fi.path, "line": idx, "text": line.strip()[:160]})
                    if len(hits) >= limit:
                        return hits
        return hits

    def tests_for(self, target_path: str) -> list[str]:
        """Find likely test files covering target_path by stem and import graph."""
        stem = Path(target_path).stem
        files = self.scan()
        matches: list[str] = []
        for fi in files:
            low = fi.path.lower()
            if "test" not in low:
                continue
            if stem and (stem.lower() in low or any(stem in imp for imp in fi.imports)):
                matches.append(fi.path)
        return sorted(set(matches))

    def render_prompt_map(self, *, max_chars: int = 4_000) -> str:
        """Render a compact structural repository outline for LLM planning prompts."""
        lines: list[str] = [f"Repository: {self.root.name}"]
        used = len(lines[0])
        for fi in self.scan():
            sym_names = ", ".join(f"{s.name}:{s.line}" for s in fi.symbols[:10])
            row = f"- {fi.path} ({fi.line_count}L)" + (f" -> {sym_names}" if sym_names else "")
            if used + len(row) + 1 > max_chars:
                lines.append("... (truncated)")
                break
            lines.append(row)
            used += len(row) + 1
        return "\n".join(lines)

    def _load_cached(self, rel: str, mtime_ns: int, size: int) -> FileIndex | None:
        if self._conn is None:
            return None
        row = self._conn.execute(
            "SELECT mtime_ns, size, data_json FROM file_cache WHERE rel_path = ?", (rel,)
        ).fetchone()
        if row is None or int(row[0]) != mtime_ns or int(row[1]) != size:
            return None
        raw = json.loads(row[2])
        return FileIndex(
            path=rel,
            symbols=tuple(SymbolEntry(**s) for s in raw["symbols"]),
            imports=tuple(raw["imports"]),
            line_count=int(raw["line_count"]),
        )

    def _save_cached(self, rel: str, mtime_ns: int, size: int, fi: FileIndex) -> None:
        if self._conn is None:
            return
        payload = json.dumps(
            {
                "symbols": [
                    {"path": s.path, "name": s.name, "kind": s.kind, "line": s.line, "signature": s.signature}
                    for s in fi.symbols
                ],
                "imports": list(fi.imports),
                "line_count": fi.line_count,
            }
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO file_cache(rel_path, mtime_ns, size, data_json) VALUES (?, ?, ?, ?)",
            (rel, mtime_ns, size, payload),
        )
        self._conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _parse_file(path: Path, rel: str) -> FileIndex:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return FileIndex(path=rel, symbols=(), imports=(), line_count=0)
    line_count = text.count("\n") + (1 if text else 0)
    if path.suffix.lower() == ".py":
        return _parse_python(text, rel, line_count)
    symbols = [
        SymbolEntry(
            path=rel,
            name=m.group(1),
            kind="symbol",
            line=text[: m.start()].count("\n") + 1,
        )
        for m in _GENERIC_DEF_RE.finditer(text)
    ]
    imports = sorted(
        {next(g for g in m.groups() if g) for m in _GENERIC_IMPORT_RE.finditer(text) if any(m.groups())}
    )
    return FileIndex(path=rel, symbols=tuple(symbols), imports=tuple(imports), line_count=line_count)


def _parse_python(text: str, rel: str, line_count: int) -> FileIndex:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return FileIndex(path=rel, symbols=(), imports=(), line_count=line_count)
    symbols: list[SymbolEntry] = []
    imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            symbols.append(SymbolEntry(path=rel, name=node.name, kind="class", line=node.lineno))
            for child in node.body:
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    symbols.append(
                        SymbolEntry(
                            path=rel,
                            name=f"{node.name}.{child.name}",
                            kind="method",
                            line=child.lineno,
                        )
                    )
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = ", ".join(a.arg for a in node.args.args[:6])
            symbols.append(
                SymbolEntry(
                    path=rel,
                    name=node.name,
                    kind="function",
                    line=node.lineno,
                    signature=f"def {node.name}({args})",
                )
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
    return FileIndex(path=rel, symbols=tuple(symbols), imports=tuple(sorted(imports)), line_count=line_count)
