"""Whitelist AST & Python 2.7 validators for `.rpy` creations, YAML recipes, and mini-MCP tools."""
from __future__ import annotations

import ast
from dataclasses import asdict, dataclass, field
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple
import yaml

from backend.security.guard import FORBIDDEN_ACTIONS, _SANDBOX_ACTIONS

EM_API_ALLOWED_PATHS: Tuple[str, ...] = (
    "/api/profile",
    "/api/mood",
    "/api/reminders",
    "/api/dashboard/overview",
    "/api/tools/weather",
    "/api/smarthome/status",
)

SAFE_IMPORTS: frozenset[str] = frozenset({
    "math",
    "random",
    "datetime",
    "json",
    "re",
    "time",
    "collections",
})

SAFE_BUILTINS: frozenset[str] = frozenset({
    "abs",
    "all",
    "any",
    "bool",
    "chr",
    "dict",
    "divmod",
    "enumerate",
    "filter",
    "float",
    "format",
    "hex",
    "int",
    "isinstance",
    "len",
    "list",
    "map",
    "max",
    "min",
    "oct",
    "bin",
    "ord",
    "pow",
    "range",
    "round",
    "set",
    "sorted",
    "str",
    "sum",
    "tuple",
    "unicode",
    "xrange",
    "zip",
    "True",
    "False",
    "None",
})

SAFE_RENPY_UI_FUNCTIONS: frozenset[str] = frozenset({
    "em_api_get",
    "Function",
    "Show",
    "Hide",
    "ToggleScreen",
    "Return",
    "Jump",
    "Call",
    "SetScreenVariable",
    "ToggleScreenVariable",
    "SetVariable",
    "ToggleVariable",
    "Notify",
    "NullAction",
    "SensitiveIf",
    "SelectedIf",
    "If",
    "Confirm",
    "At",
    "Transform",
    "Play",
    "Stop",
    "Queue",
    "Solid",
    "Text",
    # Standard Ren'Py screen position/alignment constants
    "truecenter",
    "center",
    "left",
    "right",
    "top",
    "bottom",
    "topleft",
    "topright",
    "offscreenleft",
    "offscreenright",
    "reset",
})

SAFE_RENPY_ATTRS: frozenset[str] = frozenset({
    "notify",
    "random",
    "restart_interaction",
    "play",
    "music",
    "sound",
    "show_screen",
    "hide_screen",
    "get_screen",
    "get_widget",
    "set_focus",
    "pause",
})

SAFE_UI_ATTRS: frozenset[str] = frozenset({
    "timer",
    "text",
    "vbox",
    "hbox",
    "frame",
    "textbutton",
    "bar",
    "close",
})

BANNED_NAMES: frozenset[str] = frozenset({
    "getattr",
    "setattr",
    "delattr",
    "hasattr",
    "vars",
    "dir",
    "globals",
    "locals",
    "file",
    "__builtins__",
    "__builtin__",
    "builtins",
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "input",
    "raw_input",
    "execfile",
    "reload",
    "breakpoint",
    "memoryview",
    "object",
    "type",
    "super",
    "os",
    "sys",
    "subprocess",
    "shutil",
    "pathlib",
    "socket",
    "urllib",
    "urllib2",
    "requests",
    "httpx",
    "ctypes",
    "importlib",
    "pickle",
    "cPickle",
    "marshal",
    "io",
    "codecs",
    "tempfile",
    "glob",
    "sqlite3",
    "persistent",
    "store",
})

BANNED_ATTR_ROOTS: frozenset[str] = frozenset({
    "os",
    "sys",
    "subprocess",
    "shutil",
    "pathlib",
    "socket",
    "ctypes",
    "importlib",
    "pickle",
    "marshal",
    "builtins",
    "__builtin__",
    "persistent",
    "store",
    "config",
    "sqlite3",
})

BANNED_RENPY_ATTRS: frozenset[str] = frozenset({
    "file",
    "open_file",
    "save",
    "load",
    "unlink_save",
    "rename_save",
    "copy_save",
    "quit",
    "full_restart",
    "utter_restart",
    "eval",
    "exec",
})

# Strict AST node whitelist. Any node type outside this tuple (including JoinedStr/AnnAssign/Await/Match/NamedExpr)
# is rejected by default.
_BASE_ALLOWED_AST_TYPES: Tuple[type, ...] = (
    ast.Module,
    ast.Interactive,
    ast.Expression,
    ast.Suite if hasattr(ast, "Suite") else ast.Module,
    ast.FunctionDef,
    ast.ClassDef,
    ast.Return,
    ast.Delete,
    ast.Assign,
    ast.AugAssign,
    ast.For,
    ast.While,
    ast.If,
    ast.Raise,
    ast.Try,
    ast.ExceptHandler,
    ast.Assert,
    ast.Import,
    ast.ImportFrom,
    ast.Expr,
    ast.Pass,
    ast.Break,
    ast.Continue,
    ast.BoolOp,
    ast.BinOp,
    ast.UnaryOp,
    ast.Lambda,
    ast.IfExp,
    ast.Dict,
    ast.Set,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.comprehension,
    ast.Compare,
    ast.Call,
    ast.Constant,
    ast.Attribute,
    ast.Subscript,
    ast.Name,
    ast.List,
    ast.Tuple,
    ast.Slice,
    ast.Load,
    ast.Store,
    ast.Del,
    ast.And,
    ast.Or,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.LShift,
    ast.RShift,
    ast.BitOr,
    ast.BitXor,
    ast.BitAnd,
    ast.Invert,
    ast.Not,
    ast.UAdd,
    ast.USub,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
    ast.arguments,
    ast.arg,
    ast.keyword,
    ast.alias,
)
# Include legacy Python <3.12 compatibility nodes only on older interpreters to avoid deprecation warnings
_COMPAT_NAMES: Tuple[str, ...] = (
    ("Num", "Str", "Bytes", "NameConstant", "Index", "ExtSlice", "TryExcept", "TryFinally")
    if sys.version_info < (3, 12)
    else ("Index", "ExtSlice", "TryExcept", "TryFinally")
)
ALLOWED_AST_NODE_TYPES: Tuple[type, ...] = _BASE_ALLOWED_AST_TYPES + tuple(
    getattr(ast, name) for name in _COMPAT_NAMES if hasattr(ast, name)
)

_LABEL_RE = re.compile(r"^\s*label\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\((.*)\))?\s*:\s*$")
_SCREEN_RE = re.compile(r"^\s*screen\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\((.*)\))?\s*:\s*$")
_TRANSFORM_RE = re.compile(r"^\s*transform\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\((.*)\))?\s*:\s*$")
_DEFINE_DEFAULT_RE = re.compile(r"^\s*(define|default)\s+([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.+)$")
_INIT_PYTHON_RE = re.compile(
    r"^(\s*)init(?:\s+[+-]?\d+)?\s+python(?:\s+(?:hide|early|in\s+[A-Za-z0-9_.]+))*\s*:\s*$"
)
_PLAIN_PYTHON_RE = re.compile(
    r"^(\s*)python(?:\s+(?:hide|early|in\s+[A-Za-z0-9_.]+))*\s*:\s*$"
)
_EARLY_PYTHON_DIRECTIVE_RE = re.compile(
    r"^\s*init\s+-\d+\b|^\s*(?:init(?:\s+[+-]?\d+)?\s+)?python\b.*\bearly\b"
)
_DOLLAR_PY_RE = re.compile(r"^\s*\$\s+(.+)$")
_SCREEN_USE_RE = re.compile(r"^\s*use\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*\((.*)\))?\s*$")
_SCREEN_CLAUSE_KEYWORDS = frozenset({
    "action",
    "hovered",
    "unhovered",
    "sensitive",
    "selected",
    "alternate",
    "tooltip",
    "value",
    "range",
    "text",
    "textbutton",
    "label",
    "timer",
    "repeat",
    "add",
    "key",
    "at",
    "xpos",
    "ypos",
    "xalign",
    "yalign",
    "xsize",
    "ysize",
    "size",
    "color",
    "spacing",
    "modal",
    "zorder",
    "xfill",
    "yfill",
    "pos",
    "align",
    "anchor",
    "offset",
    "area",
})
_SCREEN_STOP_KEYWORDS = _SCREEN_CLAUSE_KEYWORDS | frozenset({
    "style",
    "text_style",
    "style_prefix",
    "id",
    "tag",
    "keysym",
    "outlines",
    "font",
    "bold",
    "italic",
    "xminimum",
    "yminimum",
    "xmaximum",
    "ymaximum",
    "xpadding",
    "ypadding",
    "padding",
    "background",
    "hover_background",
    "insensitive_background",
    "selected_background",
    "mouse",
    "focus",
    "focus_mask",
    "scrollbars",
    "draggable",
    "mousewheel",
    "cols",
    "rows",
    "properties",
    "auto",
    "idle",
    "hover",
    "insensitive",
    "selected_idle",
    "selected_hover",
})
_SCREEN_CONTROL_RE = re.compile(r"^\s*(if|elif)\s+(.+?)\s*:\s*$")
_SCREEN_FOR_RE = re.compile(r"^\s*for\s+(.+?)\s+in\s+(.+?)\s*:\s*$")
_STRING_LIT_RE = re.compile(
    r'(?:[uUrR]{0,2})(?:"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
)


def _extract_screen_clauses(line: str) -> List[Tuple[str, str]]:
    """Extract `(clause_name, expr)` pairs from a Ren'Py screen line respecting brackets and quotes."""
    results: List[Tuple[str, str]] = []
    tokens: List[Tuple[int, int, str]] = []
    i = 0
    n = len(line)
    depth = 0
    in_q: Optional[str] = None
    esc = False
    while i < n:
        ch = line[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and in_q is not None:
            esc = True
            i += 1
            continue
        if ch in ('"', "'"):
            if in_q is None:
                in_q = ch
            elif in_q == ch:
                in_q = None
            i += 1
            continue
        if in_q is not None:
            i += 1
            continue
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (line[j].isalnum() or line[j] == "_"):
                j += 1
            word = line[i:j]
            if word in _SCREEN_STOP_KEYWORDS:
                tokens.append((i, j, word))
            i = j
            continue
        i += 1

    for idx, (start, end, word) in enumerate(tokens):
        if word not in _SCREEN_CLAUSE_KEYWORDS:
            continue
        next_start = tokens[idx + 1][0] if idx + 1 < len(tokens) else len(line)
        expr = line[end:next_start].strip()
        if expr.endswith(":"):
            expr = expr[:-1].strip()
        if expr:
            results.append((word, expr))
    return results


@dataclass
class ValidationResult:
    valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    screens: List[str] = field(default_factory=list)
    uses_em_api: bool = False
    py27_checked: bool = False
    sha256: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _strip_comment_outside_strings(line: str) -> str:
    in_quote: Optional[str] = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote is not None:
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _extract_interpolations(string_literal: str) -> List[str]:
    """Extract Ren'Py `[expr]` interpolations from a string literal while skipping `[[` escapes."""
    inner = string_literal
    for prefix in ("ur", "ru", "u", "r", "U", "R"):
        if inner.startswith(prefix):
            inner = inner[len(prefix):]
            break
    if (inner.startswith('"""') and inner.endswith('"""')) or (inner.startswith("'''") and inner.endswith("'''")):
        inner = inner[3:-3]
    elif (inner.startswith('"') and inner.endswith('"')) or (inner.startswith("'") and inner.endswith("'")):
        inner = inner[1:-1]

    exprs: List[str] = []
    i = 0
    n = len(inner)
    while i < n:
        if inner[i] == "[":
            if i + 1 < n and inner[i + 1] == "[":
                i += 2
                continue
            depth = 1
            j = i + 1
            in_q: Optional[str] = None
            esc = False
            while j < n and depth > 0:
                ch = inner[j]
                if esc:
                    esc = False
                elif ch == "\\" and in_q is not None:
                    esc = True
                elif ch in ('"', "'"):
                    if in_q is None:
                        in_q = ch
                    elif in_q == ch:
                        in_q = None
                elif in_q is None:
                    if ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                j += 1
            if depth == 0:
                raw_expr = inner[i + 1 : j - 1].strip()
                # Strip top-level Ren'Py conversion / format suffixes (`!t`, `!q`, `:02d`)
                expr_clean = _strip_renpy_interp_suffix(raw_expr)
                if expr_clean:
                    exprs.append(expr_clean)
                i = j
                continue
        i += 1
    return exprs


def _strip_renpy_interp_suffix(raw_expr: str) -> str:
    depth = 0
    in_q: Optional[str] = None
    esc = False
    for idx, ch in enumerate(raw_expr):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_q is not None:
            esc = True
            continue
        if ch in ('"', "'"):
            if in_q is None:
                in_q = ch
            elif in_q == ch:
                in_q = None
            continue
        if in_q is not None:
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and ch in ("!", ":"):
            if ch == "!" and idx + 1 < len(raw_expr) and raw_expr[idx + 1] == "=":
                continue
            return raw_expr[:idx].strip()
    return raw_expr.strip()


SAFE_GLOBAL_NAMES: frozenset[str] = SAFE_BUILTINS | SAFE_RENPY_UI_FUNCTIONS | SAFE_IMPORTS | frozenset({"renpy", "ui"})


def _collect_target_names(target: ast.AST, out: Set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_target_names(target.value, out)


def _collect_block_declarations(stmts: List[ast.stmt], out: Set[str], *, recursive_blocks: bool = False) -> None:
    """Collect locally bound symbol names in a statement list without crossing into nested def/class."""
    for stmt in stmts:
        if isinstance(stmt, ast.FunctionDef):
            out.add(stmt.name)
        elif isinstance(stmt, ast.ClassDef):
            out.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                _collect_target_names(t, out)
        elif isinstance(stmt, ast.AugAssign):
            _collect_target_names(stmt.target, out)
        elif isinstance(stmt, ast.For):
            _collect_target_names(stmt.target, out)
            if recursive_blocks:
                _collect_block_declarations(stmt.body, out, recursive_blocks=True)
                _collect_block_declarations(stmt.orelse, out, recursive_blocks=True)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                out.add(bound)
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    out.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.If) and recursive_blocks:
            _collect_block_declarations(stmt.body, out, recursive_blocks=True)
            _collect_block_declarations(stmt.orelse, out, recursive_blocks=True)
        elif isinstance(stmt, ast.While) and recursive_blocks:
            _collect_block_declarations(stmt.body, out, recursive_blocks=True)
            _collect_block_declarations(stmt.orelse, out, recursive_blocks=True)
        elif isinstance(stmt, ast.Try) and recursive_blocks:
            _collect_block_declarations(stmt.body, out, recursive_blocks=True)
            _collect_block_declarations(stmt.orelse, out, recursive_blocks=True)
            _collect_block_declarations(stmt.finalbody, out, recursive_blocks=True)
            for h in stmt.handlers:
                if h.name:
                    out.add(h.name)
                _collect_block_declarations(h.body, out, recursive_blocks=True)


class _AstWhitelistVisitor(ast.NodeVisitor):
    """Strict whitelist AST checker blocking `_` attrs, dynamic reflection, Py3 syntax, and unsafe calls."""

    def __init__(
        self,
        *,
        allow_em_api: bool = True,
        line_offset: int = 0,
        known_symbols: Optional[Set[str]] = None,
    ) -> None:
        self.allow_em_api = allow_em_api
        self.line_offset = line_offset
        self.errors: List[str] = []
        self.uses_em_api = False
        self._scope_stack: List[Set[str]] = [set(known_symbols or ())]

    def _err(self, node: ast.AST, msg: str) -> None:
        ln = getattr(node, "lineno", 1) + self.line_offset
        self.errors.append(f"Строка {ln}: {msg}")

    def _is_known_symbol(self, ident: str) -> bool:
        if ident in SAFE_GLOBAL_NAMES:
            return True
        return any(ident in scope for scope in self._scope_stack)

    def generic_visit(self, node: ast.AST) -> None:
        if not isinstance(node, ALLOWED_AST_NODE_TYPES):
            self._err(node, f"Запрещённая конструкция AST ({type(node).__name__}); допускается только безопасный Python 2.7")
            return
        super().generic_visit(node)

    def visit_Module(self, node: ast.Module) -> None:
        _collect_block_declarations(node.body, self._scope_stack[0], recursive_blocks=True)
        for stmt in node.body:
            self.visit(stmt)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name.startswith("_") or node.name.startswith("mas_"):
            self._err(node, f"Недопустимое имя функции: {node.name!r}")
        if getattr(node, "returns", None) is not None:
            self._err(node, "Type hints (аннотации возврата) запрещены в Python 2.7")
        args = node.args
        if getattr(args, "kwonlyargs", None):
            self._err(node, "Keyword-only аргументы запрещены в Python 2.7")
        if getattr(args, "posonlyargs", None):
            self._err(node, "Positional-only аргументы запрещены в Python 2.7")
        local_scope: Set[str] = set()
        for arg in list(args.args) + ([args.vararg] if args.vararg else []) + ([args.kwarg] if args.kwarg else []):
            if arg is not None and getattr(arg, "annotation", None) is not None:
                self._err(node, f"Type hint у аргумента {arg.arg!r} запрещён в Python 2.7")
            if arg is not None and getattr(arg, "arg", "").startswith("_"):
                self._err(node, f"Недопустимое имя аргумента: {arg.arg!r}")
            elif arg is not None and getattr(arg, "arg", ""):
                local_scope.add(arg.arg)
        for dec in node.decorator_list:
            self.visit(dec)
        for default_expr in list(args.defaults) + [d for d in getattr(args, "kw_defaults", []) if d is not None]:
            self.visit(default_expr)
        _collect_block_declarations(node.body, local_scope, recursive_blocks=True)
        self._scope_stack.append(local_scope)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_stack.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        args = node.args
        if getattr(args, "kwonlyargs", None) or getattr(args, "posonlyargs", None):
            self._err(node, "Недопустимые Python 3 аргументы lambda в Python 2.7")
        local_scope: Set[str] = set()
        for arg in list(args.args) + ([args.vararg] if args.vararg else []) + ([args.kwarg] if args.kwarg else []):
            if arg is not None and getattr(arg, "arg", "").startswith("_"):
                self._err(node, f"Недопустимое имя аргумента lambda: {arg.arg!r}")
            elif arg is not None and getattr(arg, "arg", ""):
                local_scope.add(arg.arg)
        for default_expr in args.defaults:
            self.visit(default_expr)
        self._scope_stack.append(local_scope)
        try:
            self.visit(node.body)
        finally:
            self._scope_stack.pop()

    def _visit_comprehension(self, generators: List[ast.comprehension], body_nodes: List[ast.AST]) -> None:
        local_scope: Set[str] = set()
        self._scope_stack.append(local_scope)
        try:
            for gen in generators:
                self.visit(gen.iter)
                _collect_target_names(gen.target, local_scope)
                self.visit(gen.target)
                for cond in gen.ifs:
                    self.visit(cond)
            for b in body_nodes:
                self.visit(b)
        finally:
            self._scope_stack.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, [node.key, node.value])

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name.startswith("_") or node.name.startswith("mas_"):
            self._err(node, f"Недопустимое имя класса: {node.name!r}")
        if node.keywords:
            self._err(node, "Python 3 class keywords запрещены в Python 2.7")
        for base in node.bases:
            self.visit(base)
        for dec in node.decorator_list:
            self.visit(dec)
        class_scope: Set[str] = set()
        _collect_block_declarations(node.body, class_scope, recursive_blocks=True)
        self._scope_stack.append(class_scope)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_stack.pop()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root_mod = alias.name.split(".", 1)[0]
            if root_mod not in SAFE_IMPORTS:
                self._err(node, f"Запрещённый импорт модуля {alias.name!r}")
            if alias.asname and alias.asname.startswith("_"):
                self._err(node, f"Недопустимый алиас импорта {alias.asname!r}")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level and node.level > 0:
            self._err(node, "Относительные импорты запрещены")
            return
        mod = (node.module or "").split(".", 1)[0]
        if mod not in SAFE_IMPORTS:
            self._err(node, f"Запрещённый импорт из модуля {node.module!r}")
            return
        for alias in node.names:
            if alias.name == "*":
                self._err(node, "Wildcard-импорт (`*`) запрещён")
            elif alias.name.startswith("_"):
                self._err(node, f"Запрещённый импорт приватного имени {alias.name!r}")
            if alias.asname and alias.asname.startswith("_"):
                self._err(node, f"Недопустимый алиас импорта {alias.asname!r}")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_"):
            self._err(node, f"Запрещено обращение к приватному/dunder атрибуту {node.attr!r}")
        if isinstance(node.value, ast.Name):
            root = node.value.id
            if root in BANNED_ATTR_ROOTS:
                self._err(node, f"Запрещено обращение к модулю/объекту {root}.{node.attr}")
            elif root == "renpy":
                if node.attr in BANNED_RENPY_ATTRS or node.attr not in SAFE_RENPY_ATTRS:
                    self._err(node, f"Недопустимый вызов/атрибут renpy.{node.attr}")
            elif root == "ui":
                if node.attr not in SAFE_UI_ATTRS:
                    self._err(node, f"Недопустимый атрибут ui.{node.attr}")
        self.visit(node.value)

    def visit_Name(self, node: ast.Name) -> None:
        ident = node.id
        if ident in BANNED_NAMES:
            self._err(node, f"Запрещённый идентификатор {ident!r}")
            return
        if ident.startswith("_"):
            if not (ident == "_" and isinstance(node.ctx, ast.Store)):
                self._err(node, f"Запрещённый идентификатор с префиксом `_`: {ident!r}")
                return
        if ident.startswith("mas_"):
            self._err(node, f"Запрещено вмешательство в пространство имён MAS: {ident!r}")
            return
        if isinstance(node.ctx, ast.Load) and not self._is_known_symbol(ident):
            self._err(node, f"Неразрешённый идентификатор (отсутствует в whitelist): {ident!r}")

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            fn_name = node.func.id
            if fn_name in BANNED_NAMES:
                self._err(node, f"Запрещённый вызов {fn_name}()")
            elif fn_name == "em_api_get":
                if not self.allow_em_api:
                    self._err(node, "em_api_get() недоступен в этом контексте")
                self.uses_em_api = True
                if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                    self._err(node, "em_api_get(path) требует строковый литерал пути из белого списка")
                else:
                    api_path = node.args[0].value.strip()
                    if not any(api_path == p or api_path.startswith(p + "?") for p in EM_API_ALLOWED_PATHS):
                        self._err(node, f"Путь {api_path!r} отсутствует в read-only белом списке em_api_get()")
            elif fn_name in ("SetVariable", "ToggleVariable"):
                if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                    self._err(node, f"{fn_name} требует строковое имя переменной с префиксом em_creation_")
                else:
                    var_name = node.args[0].value.strip()
                    if not var_name.startswith("em_creation_"):
                        self._err(node, f"{fn_name} может изменять только переменные `em_creation_*`, получено {var_name!r}")

        self.visit(node.func)
        for arg in node.args:
            self.visit(arg)
        for kw in node.keywords:
            if kw.arg is None:
                # Reject `**kwargs` unpacking on sensitive calls? Allow general python, but visit value
                pass
            self.visit(kw.value)


class RpyAstValidator:
    """Whitelist static analyzer + real Python 2.7 parser check for Emerald Mind `.rpy` creations."""

    def __init__(self, py27_executable: Optional[str] = None) -> None:
        self.py27_executable = py27_executable

    def find_py27_executable(self) -> Optional[str]:
        candidates: List[Path] = []
        if self.py27_executable:
            candidates.append(Path(self.py27_executable))
        env_py27 = os.getenv("MONIKA_PY27_EXECUTABLE", "").strip()
        if env_py27:
            candidates.append(Path(env_py27))
        try:
            from backend.config import PROJECT_ROOT, config

            cfg_py27 = str(getattr(getattr(config, "sandbox", None), "py27_executable", "") or "").strip()
            if cfg_py27:
                candidates.append(Path(cfg_py27))
            candidates.append(PROJECT_ROOT / "lib" / "windows-i686" / "python.exe")
        except Exception:
            pass
        candidates.append(Path(r"C:\games\Monya 12.18\lib\windows-i686\python.exe"))
        for cand in candidates:
            try:
                if not cand.is_file():
                    continue
                probe = subprocess.run(
                    [str(cand), "-O", "-S", "-c", "compile('1', '<probe>', 'eval')"],
                    capture_output=True,
                    timeout=3,
                )
                if probe.returncode == 0:
                    return str(cand)
            except Exception:
                continue
        return None

    def _check_with_py27(self, blocks: List[Tuple[int, str]], errors: List[str], warnings: List[str]) -> bool:
        py27_exe = self.find_py27_executable()
        if not py27_exe:
            warnings.append("Встроенный Python 2.7 не найден — выполнена только Python 3 AST whitelist проверка")
            return False

        pylib27 = Path(py27_exe).resolve().parent.parent / "pythonlib2.7"
        sys_path_prefix = f"sys.path.insert(0, {repr(str(pylib27))}); " if pylib27.is_dir() else ""

        for start_line, code in blocks:
            stripped = code.strip()
            if not stripped:
                continue
            normalized = code.replace("\r\n", "\n").replace("\r", "\n")
            payload = "# -*- coding: utf-8 -*-\n" + normalized + "\n"
            script = (
                "import sys; "
                + sys_path_prefix
                + "compile(sys.stdin.read().replace('\\r\\n', '\\n'), '<rpy>', 'exec')"
            )
            try:
                proc = subprocess.run(
                    [py27_exe, "-O", "-S", "-c", script],
                    input=payload.encode("utf-8"),
                    capture_output=True,
                    timeout=5,
                )
            except Exception as exc:
                warnings.append(f"Не удалось запустить проверку Python 2.7: {exc}")
                return False
            if proc.returncode != 0:
                err_txt = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
                last_line = err_txt.splitlines()[-1] if err_txt else "SyntaxError"
                errors.append(f"Строка {start_line}: ошибка парсера Python 2.7: {last_line}")
        return True

    def validate_python_snippet(self, code: str, *, allow_em_api: bool = True, line_offset: int = 0) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []
        uses_em_api = False
        try:
            tree = ast.parse(code, mode="exec")
        except SyntaxError as exc:
            ln = (exc.lineno or 1) + line_offset
            errors.append(f"Строка {ln}: синтаксическая ошибка Python ({exc.msg})")
            return ValidationResult(
                valid=False,
                errors=errors,
                warnings=warnings,
                sha256=hashlib.sha256(code.encode("utf-8")).hexdigest(),
            )
        visitor = _AstWhitelistVisitor(allow_em_api=allow_em_api, line_offset=line_offset)
        visitor.visit(tree)
        errors.extend(visitor.errors)
        uses_em_api = visitor.uses_em_api
        py27_checked = False
        if not errors:
            py27_checked = self._check_with_py27([(line_offset + 1, code)], errors, warnings)
        return ValidationResult(
            valid=(len(errors) == 0),
            errors=errors,
            warnings=warnings,
            uses_em_api=uses_em_api,
            py27_checked=py27_checked,
            sha256=hashlib.sha256(code.encode("utf-8")).hexdigest(),
        )

    def validate(
        self,
        source: str,
        filename: str = "em_creation_widget.rpy",
        *,
        run_py27_check: bool = True,
    ) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []
        labels: List[str] = []
        screens: List[str] = []
        uses_em_api = False

        if not isinstance(source, str) or not source.strip():
            return ValidationResult(valid=False, errors=["Пустой .rpy файл"], sha256="")

        base_name = Path(filename).name
        if not base_name.startswith("em_creation_") or not base_name.endswith(".rpy"):
            errors.append(f"Имя файла должно соответствовать маске `em_creation_*.rpy`, получено {base_name!r}")

        lines = source.splitlines()
        extracted_blocks: List[Tuple[int, str]] = []
        expr_checks: List[Tuple[int, str, str]] = []  # (lineno, kind, code)

        idx = 0
        total = len(lines)
        in_screen_indent: Optional[int] = None

        while idx < total:
            raw_line = lines[idx]
            lineno = idx + 1
            no_comment = _strip_comment_outside_strings(raw_line)
            stripped = no_comment.strip()
            indent = len(raw_line) - len(raw_line.lstrip(" "))

            if in_screen_indent is not None and stripped and indent <= in_screen_indent:
                in_screen_indent = None

            if not stripped:
                idx += 1
                continue

            # Reject dangerous init priorities / python early (do NOT skip block extraction below)
            if _EARLY_PYTHON_DIRECTIVE_RE.match(no_comment):
                errors.append(f"Строка {lineno}: запрещена директива ранней инициализации (`init -N` / `python early`)")

            # Check labels / screens / transforms prefix and optional parameter list
            m_lbl = _LABEL_RE.match(no_comment)
            if m_lbl:
                lbl_name = m_lbl.group(1)
                labels.append(lbl_name)
                if not lbl_name.startswith("em_creation_"):
                    errors.append(f"Строка {lineno}: label `{lbl_name}` обязан начинаться с `em_creation_`")
                if m_lbl.group(2):
                    extracted_blocks.append((lineno, f"def _sig({m_lbl.group(2)}): pass"))
                idx += 1
                continue

            m_scr = _SCREEN_RE.match(no_comment)
            if m_scr:
                scr_name = m_scr.group(1)
                screens.append(scr_name)
                if not scr_name.startswith("em_creation_"):
                    errors.append(f"Строка {lineno}: screen `{scr_name}` обязан начинаться с `em_creation_`")
                if m_scr.group(2):
                    extracted_blocks.append((lineno, f"def _sig({m_scr.group(2)}): pass"))
                in_screen_indent = indent
                idx += 1
                continue

            m_tr = _TRANSFORM_RE.match(no_comment)
            if m_tr:
                tr_name = m_tr.group(1)
                if not tr_name.startswith("em_creation_"):
                    errors.append(f"Строка {lineno}: transform `{tr_name}` обязан начинаться с `em_creation_`")
                if m_tr.group(2):
                    extracted_blocks.append((lineno, f"def _sig({m_tr.group(2)}): pass"))
                idx += 1
                continue

            # Extract string interpolations `[...]` on non-comment line portion
            for lit_match in _STRING_LIT_RE.finditer(no_comment):
                for interp in _extract_interpolations(lit_match.group(0)):
                    expr_checks.append((lineno, "interp", interp))

            # `init python:` or `python:` block
            m_py = _INIT_PYTHON_RE.match(no_comment) or _PLAIN_PYTHON_RE.match(no_comment)
            if m_py:
                base_indent = len(m_py.group(1))
                block_start = lineno + 1
                block_lines: List[str] = []
                j = idx + 1
                min_inner_indent: Optional[int] = None
                while j < total:
                    nxt = lines[j]
                    if not nxt.strip():
                        block_lines.append("")
                        j += 1
                        continue
                    nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                    if nxt_indent <= base_indent:
                        break
                    if min_inner_indent is None or nxt_indent < min_inner_indent:
                        min_inner_indent = nxt_indent
                    block_lines.append(nxt)
                    j += 1
                if block_lines:
                    dedent_n = min_inner_indent if min_inner_indent is not None else (base_indent + 4)
                    dedented = "\n".join(ln[dedent_n:] if len(ln) >= dedent_n else ln for ln in block_lines)
                    extracted_blocks.append((block_start, dedented))
                    # Also inspect string literals inside python blocks for `[...]` just in case Ren'Py evaluates them
                    for b_offset, b_line in enumerate(block_lines):
                        clean_b = _strip_comment_outside_strings(b_line)
                        for lit_match in _STRING_LIT_RE.finditer(clean_b):
                            for interp in _extract_interpolations(lit_match.group(0)):
                                expr_checks.append((block_start + b_offset, "interp", interp))
                idx = j
                continue

            # `$ statement`
            m_dollar = _DOLLAR_PY_RE.match(no_comment)
            if m_dollar:
                extracted_blocks.append((lineno, m_dollar.group(1)))
                idx += 1
                continue

            # `define` / `default`
            m_def = _DEFINE_DEFAULT_RE.match(no_comment)
            if m_def:
                kw_kind, target_var, rhs_expr = m_def.group(1), m_def.group(2), m_def.group(3).strip()
                if not target_var.startswith("em_creation_"):
                    errors.append(
                        f"Строка {lineno}: {kw_kind} `{target_var}` обязан начинаться с `em_creation_` "
                        f"(перезапись persistent/MAS переменных запрещена)"
                    )
                expr_checks.append((lineno, kw_kind, rhs_expr))
                idx += 1
                continue

            # Screen clauses (`action`, `sensitive`, `text`, `value`, `use`, `if`, `for`, etc.)
            if in_screen_indent is not None:
                m_use = _SCREEN_USE_RE.match(no_comment)
                if m_use:
                    use_name = m_use.group(1)
                    if not use_name.startswith("em_creation_"):
                        errors.append(f"Строка {lineno}: `use {use_name}` обязан ссылаться на экран `em_creation_*`")
                    if m_use.group(2) is not None and m_use.group(2).strip():
                        expr_checks.append((lineno, "screen_use", f"Show('em_creation_use', {m_use.group(2)})"))
                m_if = _SCREEN_CONTROL_RE.match(no_comment)
                if m_if:
                    expr_checks.append((lineno, "screen_if", m_if.group(2)))
                m_for = _SCREEN_FOR_RE.match(no_comment)
                if m_for:
                    expr_checks.append((lineno, "screen_for", f"for {m_for.group(1)} in {m_for.group(2)}: pass"))
                for clause_name, clause_expr in _extract_screen_clauses(no_comment):
                    expr_checks.append((lineno, f"screen_{clause_name}", clause_expr))

            idx += 1

        # Pre-collect file-level declared symbols across `define`/`default`, `init python:`, `$`, `for`, `SetScreenVariable`
        declared_symbols: Set[str] = set()
        for ln_num, line_txt in enumerate(lines):
            nc = _strip_comment_outside_strings(line_txt)
            md = _DEFINE_DEFAULT_RE.match(nc)
            if md:
                declared_symbols.add(md.group(2).split(".", 1)[0])
        for _, code in extracted_blocks:
            try:
                bt = ast.parse(code, mode="exec")
            except SyntaxError:
                continue
            if code.startswith("def _sig("):
                for arg in bt.body[0].args.args:  # type: ignore[attr-defined]
                    declared_symbols.add(arg.arg)
            else:
                _collect_block_declarations(bt.body, declared_symbols, recursive_blocks=True)
        for _, kind, expr_src in expr_checks:
            if kind == "screen_for":
                try:
                    ft = ast.parse(expr_src, mode="exec")
                    _collect_block_declarations(ft.body, declared_symbols, recursive_blocks=False)
                except SyntaxError:
                    pass
            elif kind.startswith("screen_"):
                try:
                    et = ast.parse(expr_src, mode="eval")
                    for sub in ast.walk(et):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Name)
                            and sub.func.id in ("SetScreenVariable", "ToggleScreenVariable")
                            and sub.args
                            and isinstance(sub.args[0], ast.Constant)
                            and isinstance(sub.args[0].value, str)
                        ):
                            vname = sub.args[0].value.strip()
                            if vname and not vname.startswith("_") and not vname.startswith("mas_"):
                                declared_symbols.add(vname)
                except SyntaxError:
                    pass

        # Validate extracted Python blocks via AST whitelist
        for start_line, code in extracted_blocks:
            try:
                tree = ast.parse(code, mode="exec")
            except SyntaxError as exc:
                ln = start_line + (exc.lineno or 1) - 1
                errors.append(f"Строка {ln}: синтаксическая ошибка Python ({exc.msg})")
                continue
            if code.startswith("def _sig("):
                # Validate only parameter defaults & safe names on label/screen/transform signatures
                fn_node = tree.body[0]
                if isinstance(fn_node, ast.FunctionDef):
                    visitor = _AstWhitelistVisitor(
                        allow_em_api=True,
                        line_offset=start_line - 1,
                        known_symbols=declared_symbols,
                    )
                    for d in fn_node.args.defaults:
                        visitor.visit(d)
                    errors.extend(visitor.errors)
                    if visitor.uses_em_api:
                        uses_em_api = True
                continue
            visitor = _AstWhitelistVisitor(
                allow_em_api=True,
                line_offset=start_line - 1,
                known_symbols=declared_symbols,
            )
            visitor.visit(tree)
            errors.extend(visitor.errors)
            if visitor.uses_em_api:
                uses_em_api = True

        # Validate extracted expressions (`[...]`, `define`, `default`, screen clauses)
        py27_extra_blocks: List[Tuple[int, str]] = []
        for ln, kind, expr_src in expr_checks:
            mode = "exec" if kind == "screen_for" else "eval"
            try:
                tree = ast.parse(expr_src, mode=mode)
            except SyntaxError as exc:
                errors.append(f"Строка {ln} ({kind}): синтаксическая ошибка выражения ({exc.msg})")
                continue
            visitor = _AstWhitelistVisitor(
                allow_em_api=True,
                line_offset=ln - 1,
                known_symbols=declared_symbols,
            )
            visitor.visit(tree)
            errors.extend(visitor.errors)
            if visitor.uses_em_api:
                uses_em_api = True
            if mode == "eval":
                py27_extra_blocks.append((ln, f"__v = ({expr_src})"))
            else:
                py27_extra_blocks.append((ln, expr_src))

        py27_checked = False
        if run_py27_check and not errors:
            py27_checked = self._check_with_py27(extracted_blocks + py27_extra_blocks, errors, warnings)

        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        return ValidationResult(
            valid=(len(errors) == 0),
            errors=errors,
            warnings=warnings,
            labels=labels,
            screens=screens,
            uses_em_api=uses_em_api,
            py27_checked=py27_checked,
            sha256=digest,
        )


class YamlRecipeValidator:
    """Validator for custom `monika_*.yaml` recipes."""

    ALLOWED_RECIPE_TOOLS: frozenset[str] = frozenset({
        "search_web",
        "fetch_url",
        "get_weather",
        "get_date_context",
        "system_info",
        "read_note",
        "list_notes",
        "list_reminders",
        "search_memory",
        "read_diary",
        "search_screen_memory",
        "ha_list_devices",
        "ha_get_state",
        "write_note",
        "set_reminder",
    })

    def validate(self, yaml_text: str) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []
        if not isinstance(yaml_text, str) or not yaml_text.strip():
            return ValidationResult(valid=False, errors=["Пустой YAML-рецепт"], sha256="")

        try:
            data = yaml.safe_load(yaml_text)
        except yaml.YAMLError as exc:
            return ValidationResult(
                valid=False,
                errors=[f"Ошибка парсинга YAML: {exc}"],
                sha256=hashlib.sha256(yaml_text.encode("utf-8")).hexdigest(),
            )

        if not isinstance(data, dict):
            return ValidationResult(valid=False, errors=["Корень YAML-рецепта должен быть объектом (mapping)"])

        rid = str(data.get("id") or "").strip()
        if not rid or not re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", rid):
            errors.append("Поле `id` обязательно (3–64 символа: буквы, цифры, `_`, `.`, `-`)")
        if not str(data.get("title") or "").strip():
            errors.append("Поле `title` обязательно")

        allowed_tools = data.get("allowed_tools")
        if allowed_tools is not None:
            if not isinstance(allowed_tools, list):
                errors.append("Поле `allowed_tools` должно быть списком")
            else:
                for t in allowed_tools:
                    tname = str(t or "").strip()
                    if tname in FORBIDDEN_ACTIONS or tname in _SANDBOX_ACTIONS:
                        errors.append(f"Инструмент {tname!r} запрещён в пользовательских рецептах")
                    elif tname not in self.ALLOWED_RECIPE_TOOLS:
                        errors.append(f"Инструмент {tname!r} не входит в белый список рецептов")

        steps = data.get("steps")
        if not isinstance(steps, list) or not steps:
            errors.append("Поле `steps` должно быть непустым списком шагов")
        elif len(steps) > 25:
            errors.append("Слишком много шагов в рецепте (максимум 25)")

        return ValidationResult(
            valid=(len(errors) == 0),
            errors=errors,
            warnings=warnings,
            sha256=hashlib.sha256(yaml_text.encode("utf-8")).hexdigest(),
        )


class MiniMcpValidator:
    """AST whitelist validator for read-only mini-MCP Python utilities."""

    def validate(self, source: str) -> ValidationResult:
        errors: List[str] = []
        warnings: List[str] = []
        if not isinstance(source, str) or not source.strip():
            return ValidationResult(valid=False, errors=["Пустой код мини-MCP утилиты"], sha256="")

        try:
            tree = ast.parse(source, mode="exec")
        except SyntaxError as exc:
            return ValidationResult(
                valid=False,
                errors=[f"Строка {exc.lineno or 1}: синтаксическая ошибка Python ({exc.msg})"],
                sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
            )

        visitor = _AstWhitelistVisitor(allow_em_api=False, line_offset=0)
        visitor.visit(tree)
        errors.extend(visitor.errors)

        lower_src = source.lower()
        for sensitive in (".env", "memory.db", "docker.sock"):
            if sensitive in lower_src:
                errors.append(f"Упоминание защищённого ресурса `{sensitive}` запрещено в мини-MCP утилите")

        has_handler = any(
            isinstance(node, ast.FunctionDef) and node.name in ("run", "handle", "query")
            for node in tree.body
        )
        if not has_handler:
            errors.append("Мини-MCP утилита должна определять read-only функцию `run(...)`, `handle(...)` или `query(...)`")

        return ValidationResult(
            valid=(len(errors) == 0),
            errors=errors,
            warnings=warnings,
            sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        )


def validate_rpy_source(
    source: str,
    filename: str = "em_creation_widget.rpy",
    *,
    run_py27_check: bool = True,
    py27_executable: Optional[str] = None,
) -> ValidationResult:
    return RpyAstValidator(py27_executable=py27_executable).validate(
        source, filename=filename, run_py27_check=run_py27_check
    )


def validate_yaml_recipe(yaml_text: str) -> ValidationResult:
    return YamlRecipeValidator().validate(yaml_text)


def validate_mini_mcp(source: str) -> ValidationResult:
    return MiniMcpValidator().validate(source)
