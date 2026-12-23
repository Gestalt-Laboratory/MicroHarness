"""Write-time checks against the technical profile (ck-standards.yml).

Naming of newly declared symbols, newly imported packages, forbidden patterns, and dependency
installs in shell commands. Only what a call *introduces* is judged: names/imports already present
in the replaced text, the removed patch lines or the previous file content are not, so legacy code
never blocks a fix that does not touch it. Analysis is lexical (fragments of code rarely parse) and
synchronous, so it can run inside a tool guard; the ``forbidden_pattern`` of a repository, which can take
for ever, are searched in a process of their own (``_search_patterns``), so call it from a thread.

Port of Context Kernel's ``standards-guard/src/analysis.ts``. JavaScript regex semantics are kept:
``\\w``/``\\d``/``\\b`` are ASCII, ``\\s`` is JavaScript's whitespace set and ``^`` in multiline
patterns also matches after ``\\r``, U+2028 and U+2029.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from micro_harness.command_env import command_environ
from micro_harness.strict.python_stdlib import PYTHON_STDLIB
from micro_harness.strict.standards import LoadedStandards, js_str
from micro_harness.strict.versions import JS_WS_CLASS, js_trim, satisfies_pep440, satisfies_semver

Lang = Literal["python", "typescript"]

_WS = JS_WS_CLASS
_DOT = r"[^\n\r\u2028\u2029]"  # JavaScript's `.` without the `s` flag
_BOL = r"(?:(?<![\s\S])|(?<=[\n\r\u2028\u2029]))"  # JavaScript's `^` with the `m` flag


@dataclass
class WriteIntent:
    path: str
    """Absolute path of the file being written."""
    added: str
    """Text the call adds (new file content, ``new_string``/``new_text``, ``+`` patch lines)."""
    removed: str
    """Text it replaces (old content, ``old_string``/``old_text``, ``-`` patch lines): its names/imports are not "new"."""
    is_new_file: bool


@dataclass
class Violation:
    rule: str
    """Rule identifier, e.g. ``engine.naming.function``, ``engine.dependencies``, ``rules.no-print``."""
    message: str


# --------------------------------------------------------------------------- what a call writes


def _read_if_exists(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except (OSError, ValueError):
        return None


_PATCH_SECTION = re.compile(rf"\*\*\* (Add File|Update File|Delete File): ({_DOT}+)")
_PATCH_MOVE = re.compile(rf"\*\*\* Move to: ({_DOT}+)")


def _parse_patch(text: str, abs_: Callable[[str], str]) -> list[WriteIntent]:
    intents: list[WriteIntent] = []
    current: WriteIntent | None = None
    for line in re.split(r"\r?\n", text):
        section = _PATCH_SECTION.fullmatch(line)
        if section:
            if section[1] == "Delete File":
                current = None
            else:
                current = WriteIntent(abs_(js_trim(section[2])), "", "", section[1] == "Add File")
                intents.append(current)
            continue
        move = _PATCH_MOVE.fullmatch(line)
        if move and current:
            current.path = abs_(js_trim(move[1]))
            current.is_new_file = True  # a moved file gets a new name
            continue
        if not current or line.startswith("***"):
            continue
        if line.startswith("+"):
            current.added += f"{line[1:]}\n"
        elif line.startswith("-"):
            current.removed += f"{line[1:]}\n"
    return intents


def extract_writes(
    tool_name: str,
    args: Any,
    workspace: str,
    read: Callable[[str], str | None] = _read_if_exists,
) -> list[WriteIntent]:
    """Files a tool call writes and what it adds to each, or ``[]`` for non-writing calls.

    Understands dsh's argument names (``file_path``, ``old_string``/``new_string``,
    ``str_replace_editor``, ``apply_patch``) and MicroHarness's core tools (``write`` with
    ``path``/``content``, ``edit`` with ``path``/``old_text``/``new_text``).
    """
    a: dict[str, Any] = args if isinstance(args, dict) else {}

    def string(*keys: str) -> str | None:
        for key in keys:
            value = a.get(key)
            if isinstance(value, str):
                return value
        return None

    def abs_(p: str) -> str:
        return p if os.path.isabs(p) else os.path.abspath(os.path.join(workspace, p))

    def whole(path: str, content: str) -> WriteIntent:
        existing = read(abs_(path))
        return WriteIntent(abs_(path), content, existing if existing is not None else "", existing is None)

    if tool_name == "write":
        path = string("file_path") or string("path")
        return [whole(path, string("content") or "")] if path else []
    if tool_name == "edit":
        path = string("file_path") or string("path")
        if not path:
            return []
        return [WriteIntent(abs_(path), string("new_string", "new_text") or "", string("old_string", "old_text") or "", False)]
    if tool_name == "str_replace_editor":
        path = string("path")
        if not path:
            return []
        command = string("command")
        if command == "create":
            return [whole(path, string("file_text") or "")]
        if command in ("str_replace", "insert"):
            return [WriteIntent(abs_(path), string("new_str") or "", string("old_str") or "", False)]
        return []
    if tool_name == "apply_patch":
        return _parse_patch(string("input") or "", abs_)
    return []


# --------------------------------------------------------------------------- naming

_STYLES: dict[str, re.Pattern[str]] = {
    "snake_case": re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*"),
    "camelCase": re.compile(r"[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)*"),
    "PascalCase": re.compile(r"[A-Z][a-z0-9]*(?:[A-Z][a-z0-9]*)*"),
    "UPPER_SNAKE_CASE": re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*"),
    "kebab-case": re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"),
}


def follows_style(name: str, style: str) -> bool:
    """Same semantics as the profile generator.

    Leading ``_``/``$`` (private) and trailing ``_`` (keyword avoidance: ``delete_``, ``class_``)
    are ignored, dunders are exempt.
    """
    if name.startswith("__") and name.endswith("__"):
        return True
    bare = re.sub(r"_+\Z", "", re.sub(r"\A[_$]+", "", name))
    rx = _STYLES.get(style)
    return not bare or rx is None or rx.fullmatch(bare) is not None


def _blank(text: str, fill: str) -> str:
    return "".join(ch if ch == "\n" else fill for ch in text)


def strip_noise(code: str, lang: Lang, strings: bool) -> str:
    """Mask comments (always) and string-literal contents (when ``strings``) with same-length filler.

    Prose like ``// class Foo`` or ``'function Foo() {}'`` is then not taken for code while every
    position still maps to the original text. A single left-to-right scan: a ``//`` or ``#`` inside
    a string is not a comment, and a quote inside a comment does not open a string.
    """
    out: list[str] = []
    i = 0
    n = len(code)
    python = lang == "python"
    while i < n:
        c = code[i]
        if (c == "#") if python else code.startswith("//", i):
            end = code.find("\n", i)
            stop = n if end == -1 else end
            out.append(_blank(code[i:stop], " "))
            i = stop
            continue
        if not python and code.startswith("/*", i):
            end = code.find("*/", i + 2)
            stop = n if end == -1 else end + 2
            out.append(_blank(code[i:stop], " "))
            i = stop
            continue
        # Strings: Python triple quotes, '…', "…", and TS template literals.
        triple = code[i : i + 3] if python and (code.startswith('"""', i) or code.startswith("'''", i)) else ""
        if triple or c in ('"', "'") or (not python and c == "`"):
            quote = triple or c
            j = i + len(quote)
            while j < n and not code.startswith(quote, j):
                if code[j] == "\\":
                    j += 1
                elif not triple and quote != "`" and code[j] == "\n":
                    break  # unterminated single-line string
                j += 1
            closed = j < n and code.startswith(quote, j)
            stop = j + len(quote) if closed else j
            body = code[i + len(quote) : j if closed else stop]
            if strings:
                out.append(f"{quote}{_blank(body, 'x')}{quote if closed else ''}")
            else:
                out.append(code[i:stop])
            i = stop
            continue
        out.append(c)
        i += 1
    return "".join(out)


_IDENT_TS = r"([A-Za-z_$][\w$]*)"

_DECLARATIONS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "python": [
        ("function", re.compile(rf"{_BOL}[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)", re.ASCII)),
        ("class", re.compile(rf"{_BOL}[ \t]*class[ \t]+([A-Za-z_]\w*)", re.ASCII)),
    ],
    "typescript": [
        ("function", re.compile(rf"\bfunction\b{_WS}*\*?{_WS}*{_IDENT_TS}", re.ASCII)),
        ("class", re.compile(rf"\bclass{_WS}+{_IDENT_TS}", re.ASCII)),
        ("interface", re.compile(rf"\binterface{_WS}+{_IDENT_TS}", re.ASCII)),
        ("type", re.compile(rf"\btype{_WS}+{_IDENT_TS}{_WS}*(?:<[^;{{}}]*?>)?{_WS}*=", re.ASCII)),
        ("enum", re.compile(rf"\benum{_WS}+{_IDENT_TS}", re.ASCII)),
        ("namespace", re.compile(rf"\bnamespace{_WS}+{_IDENT_TS}", re.ASCII)),
    ],
}


def declared_names(code: str, lang: Lang) -> dict[str, str]:
    """Declared symbol name -> kind (``function``, ``class``, ``interface``…), in discovery order."""
    clean = strip_noise(code, lang, True)
    found: dict[str, str] = {}
    for kind, rx in _DECLARATIONS[lang]:
        for m in rx.finditer(clean):
            found[m[1]] = kind
    return found


# --------------------------------------------------------------------------- imports

_PY_IMPORT = re.compile(rf"{_BOL}[ \t]*import[ \t]+([\w.]+(?:[ \t]*,[ \t]*[\w.]+)*)", re.ASCII)
_PY_FROM = re.compile(rf"{_BOL}[ \t]*from[ \t]+([\w.]+)[ \t]+import\b", re.ASCII)
_TS_SPECS = [
    re.compile(rf"(?:^|[;\n}}]){_WS}*(?:import|export){_WS}[^'\"`;]*?\bfrom{_WS}*['\"]([^'\"\n]+)['\"]", re.ASCII),
    re.compile(rf"(?:^|[;\n}}]){_WS}*import{_WS}*['\"]([^'\"\n]+)['\"]", re.ASCII),
    re.compile(rf"\b(?:require|import){_WS}*\({_WS}*['\"]([^'\"\n]+)['\"]{_WS}*\)", re.ASCII),
]


def imported_modules(code: str, lang: Lang) -> list[str]:
    """Top-level Python modules, or TS/JS import specifiers, that ``code`` imports.

    Unique and in discovery order (the TS ``Set`` iteration order), so violations are reported
    deterministically.
    """
    # Match on the masked text (string contents hidden, same positions) so code *inside* a string is
    # not an import, then read each specifier back from the original text at the same offsets.
    masked = strip_noise(code, lang, True)
    found: dict[str, None] = {}
    if lang == "python":
        for m in _PY_IMPORT.finditer(masked):
            for mod in m[1].split(","):
                found[js_trim(mod).split(".")[0]] = None
        for m in _PY_FROM.finditer(masked):
            if not m[1].startswith("."):
                found[m[1].split(".")[0]] = None
    else:
        for rx in _TS_SPECS:
            for m in rx.finditer(masked):
                start, end = m.span(1)
                found[code[start:end]] = None
    return list(found)


# `require('node:module').builtinModules` of Node 24.
NODE_BUILTIN_MODULES: frozenset[str] = frozenset(
    {
        "_http_agent", "_http_client", "_http_common", "_http_incoming", "_http_outgoing", "_http_server",
        "_stream_duplex", "_stream_passthrough", "_stream_readable", "_stream_transform", "_stream_wrap",
        "_stream_writable", "_tls_common", "_tls_wrap", "assert", "assert/strict", "async_hooks", "buffer",
        "child_process", "cluster", "console", "constants", "crypto", "dgram", "diagnostics_channel", "dns",
        "dns/promises", "domain", "events", "fs", "fs/promises", "http", "http2", "https", "inspector",
        "inspector/promises", "module", "net", "os", "path", "path/posix", "path/win32", "perf_hooks",
        "process", "punycode", "querystring", "readline", "readline/promises", "repl", "stream",
        "stream/consumers", "stream/promises", "stream/web", "string_decoder", "sys", "timers",
        "timers/promises", "tls", "trace_events", "tty", "url", "util", "util/types", "v8", "vm", "wasi",
        "worker_threads", "zlib", "node:sea", "node:sqlite", "node:test", "node:test/reporters",
    }
)  # fmt: skip

_NON_PACKAGE = re.compile(r"(\.|/|#|~|@/)")


def package_of(spec: str, runtime: str | None = None) -> str | None:
    """npm package name of a specifier, or None for local/aliased/builtin/protocol imports."""
    if _NON_PACKAGE.match(spec):
        return None
    if ":" in spec:
        return None  # node:fs, bun:test, virtual:… are not packages
    name = "/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]
    if name in NODE_BUILTIN_MODULES:
        return None
    if name == "bun" and runtime == "bun":
        return None
    return name


# Import names that differ from the distribution name on PyPI.
PY_IMPORT_ALIASES: dict[str, str] = {
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "PIL": "pillow",
    "sklearn": "scikit-learn",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "attr": "attrs",
    "dotenv": "python-dotenv",
    "jwt": "pyjwt",
    "google": "protobuf",
    "docx": "python-docx",
    "fitz": "pymupdf",
    "pymupdf": "pymupdf",
    "multipart": "python-multipart",
    "python_multipart": "python-multipart",
    "pptx": "python-pptx",
    "Crypto": "pycryptodome",
    "OpenSSL": "pyopenssl",
    "serial": "pyserial",
    "usb": "pyusb",
    "magic": "python-magic",
    "slugify": "python-slugify",
    "jose": "python-jose",
    "ldap": "python-ldap",
    "win32api": "pywin32",
    "win32com": "pywin32",
}


def _norm_py(name: str) -> str:
    return re.sub(r"[-.]", "_", name.lower())


def _first_party_python(component_dir: str) -> set[str]:
    """Top-level modules of the component itself (flat and src/ layouts, tests included)."""
    names: set[str] = set()
    for base in (component_dir, os.path.join(component_dir, "src")):
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        for entry in entries:
            if entry.endswith(".py"):
                names.add(entry[:-3])
            else:
                try:
                    if os.path.isdir(os.path.join(base, entry)) and not entry.startswith("."):
                        names.add(entry)
                except OSError:
                    pass  # ignore races
    return names


# --------------------------------------------------------------------------- per-write checks

_LANG_BY_EXT: dict[str, Lang] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mjs": "typescript",
    ".cjs": "typescript",
}


def _as_dict(value: Any) -> dict[Any, Any]:
    return value if isinstance(value, dict) else {}


def _component_lang(comp: dict[str, Any]) -> Lang | None:
    """Lenguaje que el guard sabe analizar en un componente: los demás (C#) no se juzgan al escribir."""
    name = _as_dict(comp.get("language")).get("name")
    if name == "python":
        return "python"
    if name in ("typescript", "javascript"):
        return "typescript"
    return None


def _component_for(rel: str, profile: dict[str, Any]) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_len = -1
    for comp in profile["components"]:
        path: str = comp["path"]
        base = "" if path == "." else (path[:-1] if path.endswith("/") else path)
        inside = base == "" or rel == base or rel.startswith(f"{base}/")
        if inside and len(base) > best_len:
            best = comp
            best_len = len(base)
    return best


FILE_STEM_EXEMPT = frozenset({"index", "__init__", "__main__", "conftest"})


def _dep_keys(comp: dict[str, Any], section: str) -> list[str]:
    return [js_str(k) for k in _as_dict(_as_dict(comp.get("dependencies")).get(section))]


def _relative(root: str, path: str) -> str | None:
    """``path.relative`` with ``/`` separators, or None when no relative path exists (other drive)."""
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return None
    rel = rel.replace("\\", "/")
    return "" if rel == "." else rel


#: How long the ``forbidden_pattern`` of a profile may take, all together, with one write.
RULES_TIMEOUT_S = 5.0

# One line per pattern, as soon as it is known: what it finds in the added text and not in the removed one, or null.
_PATTERNS_WORKER = """import json, re, sys
patterns, added, removed = json.load(sys.stdin)
for pattern in patterns:
    try:
        rx = re.compile(pattern, re.MULTILINE | re.ASCII)
    except re.error:
        rx = None  # an invalid pattern is a profile problem, not the agent's
    hit = rx.search(added) if rx else None
    print(json.dumps(hit[0][:60] if hit and not rx.search(removed) else None), flush=True)
"""


def _search_patterns(patterns: list[str], write: WriteIntent) -> list[str | None]:
    """What each pattern forbids in *write* (None: nothing). Shorter than *patterns* when the next one took too long:
    they come with the repository, and ``re`` holds the interpreter while it backtracks, so one such as ``(a+)+$``
    stopped every chat."""
    if not patterns:
        return []
    call = json.dumps([patterns, write.added, write.removed])
    if getattr(sys, "frozen", False):  # the packaged app is no Python to run `-c` with
        out: list[str | None] = []
        for pattern in patterns:
            try:
                rx = re.compile(pattern, re.MULTILINE | re.ASCII)
            except re.error:
                out.append(None)
                continue
            hit = rx.search(write.added)
            out.append(hit[0][:60] if hit and not rx.search(write.removed) else None)
        return out
    try:
        printed = subprocess.run(
            [sys.executable, "-I", "-c", _PATTERNS_WORKER], input=call.encode("ascii"), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=RULES_TIMEOUT_S, env=command_environ(), check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        printed = exc.stdout or b""
    return [json.loads(line) for line in printed.split(b"\n")[:-1]]


def check_write(write: WriteIntent, loaded: LoadedStandards) -> list[Violation]:
    """Violations a write introduces against a loaded (``kind == 'ok'``) profile."""
    if loaded.kind != "ok" or loaded.profile is None:
        return []
    profile = loaded.profile
    root = os.path.dirname(loaded.path)
    rel = _relative(root, write.path)
    if rel is None or rel.startswith("..") or os.path.isabs(rel):
        return []  # outside the repository the profile governs
    violations: list[Violation] = []
    comp = _component_for(rel, profile)
    lang = _LANG_BY_EXT.get(os.path.splitext(write.path)[1].lower())
    comp_lang = _component_lang(comp) if comp else None

    if comp and lang and lang == comp_lang:
        comp_id = comp["id"]

        # Rules whose `exclude` prefixes cover this file do not apply to it.
        def excluded(rule: Any) -> bool:
            for prefix in _as_dict(rule).get("exclude") or []:
                p = re.sub(r"\A\./", "", js_str(prefix))
                if rel.startswith(p if p.endswith("/") else f"{p}/"):
                    return True
            return False

        naming = {kind: rule for kind, rule in _as_dict(comp.get("naming")).items() if not excluded(rule)}

        def style_of(kind: str) -> str | None:
            style = _as_dict(naming.get(kind)).get("style")
            return js_str(style) if style else None

        # Naming of newly declared symbols.
        before = declared_names(write.removed, lang)
        for name, kind in declared_names(write.added, lang).items():
            style = style_of(kind)
            if style and name not in before and not follows_style(name, style):
                violations.append(Violation(f"{comp_id}.naming.{kind}", f"{kind} `{name}` en {rel} debe ser {style}"))
        # Naming of new files.
        stem = os.path.basename(write.path).split(".")[0]
        file_style = style_of("module_file")
        if write.is_new_file and file_style and stem not in FILE_STEM_EXEMPT and not follows_style(stem, file_style):
            violations.append(Violation(f"{comp_id}.naming.module_file", f"el archivo {rel} debe llamarse en {file_style}"))
        # Newly imported third-party packages must be declared dependencies.
        deps = [*_dep_keys(comp, "runtime"), *_dep_keys(comp, "dev")]
        previous = imported_modules(write.removed, lang)
        manifest = comp.get("manifest")
        manifest = js_str(manifest) if manifest is not None else comp["path"]
        package_name = comp.get("package_name")
        if lang == "python":
            allowed = {_norm_py(d) for d in deps}
            if package_name:
                allowed.add(_norm_py(js_str(package_name)))
            local = _first_party_python(os.path.join(root, comp["path"]))
            for mod in imported_modules(write.added, lang):
                if mod in previous or mod in PYTHON_STDLIB or mod == "__future__" or mod in local:
                    continue
                dist = _norm_py(PY_IMPORT_ALIASES.get(mod, mod))
                if dist not in allowed and _norm_py(mod) not in allowed:
                    violations.append(
                        Violation(f"{comp_id}.dependencies", f"import `{mod}` en {rel}: no es una dependencia declarada de {manifest}")
                    )
        else:
            allowed = set(deps)
            if package_name:
                allowed.add(js_str(package_name))
            runtime_name = _as_dict(_as_dict(comp.get("language")).get("runtime")).get("name")
            runtime = js_str(runtime_name) if runtime_name is not None else None
            previous_pkgs = {package_of(s, runtime) for s in previous}
            for spec in imported_modules(write.added, lang):
                pkg = package_of(spec, runtime)
                if not pkg or pkg in previous_pkgs or pkg in allowed:
                    continue
                # `@types/x` declares typings for `x`; a dependency on it covers type-only imports.
                if "@types/" + re.sub(r"\A@", "", pkg).replace("/", "__", 1) in allowed:
                    continue
                violations.append(
                    Violation(
                        f"{comp_id}.dependencies",
                        f"import `{spec}` en {rel}: `{pkg}` no es una dependencia declarada de {manifest}",
                    )
                )

    # Human-written forbidden patterns (only on the added text).
    rules = []
    for rule in profile.get("rules") or []:
        if not rule.get("forbidden_pattern"):
            continue
        paths = rule.get("paths") or []
        if paths and not any(rel.startswith(re.sub(r"\A\./", "", js_str(p))) for p in paths):
            continue
        rules.append(rule)
    hits = _search_patterns([js_str(rule["forbidden_pattern"]) for rule in rules], write)
    for rule, hit in zip(rules, hits):
        if hit is not None:
            violations.append(Violation(f"rules.{rule['id']}", f"{rule['description']} (en {rel}: `{hit}`)"))
    if len(hits) < len(rules):  # not judged: refused
        violations.append(Violation(
            f"rules.{rules[len(hits)]['id']}",
            f"no se ha podido comprobar {rel}: el `forbidden_pattern` de esta regla tarda demasiado con este texto. "
            "Díselo al usuario: hay que simplificarlo en el perfil (cuantificadores anidados como `(a+)+`).",
        ))
    return violations


# --------------------------------------------------------------------------- shell installs

_NODE_ADD: dict[str, tuple[str, ...]] = {
    "npm": ("install", "i", "add", "isntall"),
    "pnpm": ("add", "install", "i"),
    "yarn": ("add",),
    "bun": ("add", "install", "i"),
}

# Flags whose next token is a value, not a package.
_VALUE_FLAGS = frozenset(
    {
        "-r", "--requirement", "-c", "--constraint", "-e", "--editable", "--index-url", "-i",
        "--extra-index-url", "--group", "--optional", "--prefix", "--filter", "-w", "--workspace", "--cwd",
    }
)  # fmt: skip

_LOCAL_OR_URL = re.compile(r"(\.|/|[A-Za-z]:\\|file:|git\+|https?:)")


def _strip_version_python(spec: str) -> str:
    return re.split(r"[<>=!~;\[ ]", spec)[0]


def _packages_after(tokens: list[str], start: int) -> list[str]:
    out: list[str] = []
    i = start
    while i < len(tokens):
        t = tokens[i]
        if t in _VALUE_FLAGS:
            i += 2
            continue
        i += 1
        if t.startswith("-"):
            continue
        if _LOCAL_OR_URL.match(t) or "\\" in t:
            continue  # local paths / URLs
        out.append(t)
    return out


@dataclass
class InstallRef:
    """A package an install command names, plus the exact version it pins (``foo@1.2.3``, ``foo==1.2``)."""

    name: str
    pin: str | None = None


_NODE_PIN = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", re.ASCII)


def _node_ref(token: str) -> InstallRef:
    at = token.find("@", 1 if token.startswith("@") else 0)
    if at <= 0:
        return InstallRef(token)
    ver = token[at + 1 :]
    return InstallRef(token[:at], ver if _NODE_PIN.fullmatch(ver) else None)


_PY_PIN = re.compile(rf"([A-Za-z0-9._-]+){_WS}*(?:\[[^\]]*\])?{_WS}*(?:==|===){_WS}*(\d[\w.]*)", re.ASCII)


def _python_ref(token: str) -> InstallRef:
    m = _PY_PIN.fullmatch(token)
    if m:
        return InstallRef(m[1], m[2])
    return InstallRef(_strip_version_python(token))


_SEGMENTS = re.compile(r"&&|\|\||[;\n|]")
_SPACES = re.compile(f"{_WS}+")
_QUOTE_EDGES = re.compile(r"\A['\"]|['\"]\Z")
_PIP = re.compile(r"pip3?")


@dataclass
class InstalledVersions:
    node: list[InstallRef]
    python: list[InstallRef]


@dataclass
class InstalledPackages:
    node: list[str]
    python: list[str]


def installed_versions(command: str) -> InstalledVersions:
    """Packages a shell command line would add per ecosystem, keeping any pinned version."""
    result = InstalledVersions([], [])
    for segment in _SEGMENTS.split(command):
        tokens = [t for t in (_QUOTE_EDGES.sub("", t) for t in _SPACES.split(js_trim(segment))) if t]
        if len(tokens) < 2:
            continue
        tool, sub = tokens[0], tokens[1]
        if tool in _NODE_ADD and sub in _NODE_ADD[tool]:
            result.node.extend(_node_ref(t) for t in _packages_after(tokens, 2))
        elif tool in ("uv", "poetry") and sub == "add":
            result.python.extend(_python_ref(t) for t in _packages_after(tokens, 2))
        else:
            pip_at = next(
                (i for i, t in enumerate(tokens) if _PIP.fullmatch(t) and i + 1 < len(tokens) and tokens[i + 1] == "install"),
                -1,
            )
            if pip_at >= 0:
                result.python.extend(_python_ref(t) for t in _packages_after(tokens, pip_at + 2))
    return result


def installed_packages(command: str) -> InstalledPackages:
    """Package names a shell command line would add, per ecosystem."""
    v = installed_versions(command)
    return InstalledPackages([r.name for r in v.node], [r.name for r in v.python])


def _declared_ranges(comps: Iterable[dict[str, Any]], ecosystem: Lang) -> dict[str, list[str]]:
    ranges: dict[str, list[str]] = {}
    for comp in comps:
        if _component_lang(comp) != ecosystem:
            continue
        deps = _as_dict(comp.get("dependencies"))
        for section in ("runtime", "dev"):
            for name, range_ in _as_dict(deps.get(section)).items():
                key = _norm_py(js_str(name)) if ecosystem == "python" else js_str(name)
                ranges.setdefault(key, []).append(js_str(range_))
    return ranges


def check_shell(command: str, loaded: LoadedStandards) -> list[Violation]:
    """Violations of a shell command line that installs packages the profile does not allow."""
    if loaded.kind != "ok" or loaded.profile is None:
        return []
    installs = installed_versions(command)
    if not installs.node and not installs.python:
        return []
    components = loaded.profile["components"]
    node_allowed: set[str] = set()
    py_allowed: set[str] = set()
    for comp in components:
        names = [*_dep_keys(comp, "runtime"), *_dep_keys(comp, "dev")]
        if comp.get("package_name"):
            names.append(js_str(comp["package_name"]))
        lang = _component_lang(comp)
        if not lang:
            continue  # los paquetes NuGet no autorizan un `npm install` ni un `pip install`
        for n in names:
            if lang == "python":
                py_allowed.add(_norm_py(n))
            else:
                node_allowed.add(n)
    node_ranges = _declared_ranges(components, "typescript")
    py_ranges = _declared_ranges(components, "python")
    violations: list[Violation] = []
    for pkg in installs.node:
        if pkg.name not in node_allowed:
            violations.append(
                Violation("dependencies.install", f"instalar `{pkg.name}`: no es una dependencia permitida por el perfil")
            )
        elif pkg.pin:
            ranges = node_ranges.get(pkg.name, [])
            if ranges and not any(satisfies_semver(pkg.pin, r) for r in ranges):
                violations.append(
                    Violation(
                        "dependencies.version",
                        f"instalar `{pkg.name}@{pkg.pin}`: fuera del rango declarado en el perfil ({' | '.join(ranges)})",
                    )
                )
    for pkg in installs.python:
        if _norm_py(pkg.name) not in py_allowed:
            violations.append(
                Violation("dependencies.install", f"instalar `{pkg.name}`: no es una dependencia permitida por el perfil")
            )
        elif pkg.pin:
            ranges = py_ranges.get(_norm_py(pkg.name), [])
            if ranges and not any(satisfies_pep440(pkg.pin, r) for r in ranges):
                violations.append(
                    Violation(
                        "dependencies.version",
                        f"instalar `{pkg.name}=={pkg.pin}`: fuera del rango declarado en el perfil ({' | '.join(ranges)})",
                    )
                )
    return violations


def format_violations(violations: Iterable[Violation], profile_path: str) -> str:
    """Denial message the model receives."""
    return "\n".join(
        [
            f"Viola el perfil técnico ({os.path.basename(profile_path)}):",
            *(f"- [{v.rule}] {v.message}" for v in violations),
            "Ajusta el código al perfil. Si la regla es incorrecta, pide a una persona que actualice el perfil (tú no puedes modificarlo).",
        ]
    )


__all__ = [
    "FILE_STEM_EXEMPT",
    "NODE_BUILTIN_MODULES",
    "PY_IMPORT_ALIASES",
    "InstallRef",
    "InstalledPackages",
    "InstalledVersions",
    "Violation",
    "WriteIntent",
    "check_shell",
    "check_write",
    "declared_names",
    "extract_writes",
    "follows_style",
    "format_violations",
    "imported_modules",
    "installed_packages",
    "installed_versions",
    "package_of",
    "satisfies_pep440",
    "satisfies_semver",
    "strip_noise",
]
