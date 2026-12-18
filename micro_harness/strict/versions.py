"""Minimal satisfiability for the version ranges a profile declares: semver (npm) and PEP 440 (PyPI).

Deliberately conservative: anything it cannot parse with confidence is treated as satisfied — a
false denial from the guard costs an agent-loop turn, a missed pin only reaches the VERIFY checks.
Port of Context Kernel's ``standards-guard/src/versions.ts``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# JavaScript's `\s` / String.prototype.trim() whitespace set.
JS_WS = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
JS_WS_CLASS = "[" + re.escape(JS_WS) + "]"


def js_trim(text: str) -> str:
    """``String.prototype.trim`` (JS whitespace, not Python's)."""
    return text.strip(JS_WS)


Triple = tuple[int, int, int]


@dataclass(frozen=True)
class Semver:
    parts: Triple
    pre: str = ""


_SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", re.ASCII)


def _parse_semver(v: str) -> Semver | None:
    m = _SEMVER.fullmatch(js_trim(v))
    if not m:
        return None
    return Semver((int(m[1]), int(m[2]), int(m[3])), m[4] or "")


_DIGITS = re.compile(r"\d+", re.ASCII)


def _cmp_prerelease(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return 1  # a release outranks any prerelease
    if not b:
        return -1
    xs = a.split(".")
    ys = b.split(".")
    for i in range(max(len(xs), len(ys))):
        if i >= len(xs):
            return -1  # a prefix of b is smaller
        if i >= len(ys):
            return 1
        x, y = xs[i], ys[i]
        if x == y:
            continue
        nx = _DIGITS.fullmatch(x) is not None
        ny = _DIGITS.fullmatch(y) is not None
        if nx and ny:
            return int(x) - int(y)
        if nx:
            return -1  # numeric identifiers rank below alphanumeric ones
        if ny:
            return 1
        return -1 if x < y else 1
    return 0


def _cmp_semver(a: Semver, b: Semver) -> int:
    for i in range(3):
        if a.parts[i] != b.parts[i]:
            return -1 if a.parts[i] < b.parts[i] else 1
    return _cmp_prerelease(a.pre, b.pre)


@dataclass
class _Bound:
    lower: Semver | None = None
    upper: Semver | None = None
    exclusive_lower: bool = False
    exclusive_upper: bool = False


_Any = Literal["any"]

_PARTIAL = re.compile(
    r"v?(\d+|x|\*)(?:\.(\d+|x|\*))?(?:\.(\d+|x|\*))?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?",
    re.ASCII,
)


def _pad_partial(v: str) -> Triple | _Any | None:
    """Partial version (``1``, ``1.2``, ``1.2.x``) padded with zeros; ``'any'`` for full wildcards."""
    m = _PARTIAL.fullmatch(js_trim(v))
    if not m or m[1] in ("x", "*"):
        return "any"

    def num(s: str | None) -> int:
        return 0 if not s or s in ("x", "*") else int(s)

    return (num(m[1]), num(m[2]), num(m[3]))


def _bump(p: Triple, at: int) -> Semver:
    parts = tuple(n + 1 if i == at else 0 if i > at else n for i, n in enumerate(p))
    return Semver(parts, "0")  # type: ignore[arg-type]  # exclusive upper bound: also excludes the base's prereleases


def _specific_count(target: str) -> int:
    return len([s for s in target.split(".") if s not in ("x", "*") and "-" not in s and "+" not in s])


def _caret(target: str) -> _Bound | _Any | None:
    base = _pad_partial(target)
    if base == "any":
        return "any"
    if base is None:
        return None
    segs = _specific_count(target)
    if segs >= 3:
        at = 0 if base[0] > 0 else 1 if base[1] > 0 else 2
    elif segs == 2:
        at = 0 if base[0] > 0 else 1
    else:
        at = 0
    return _Bound(lower=_parse_semver(target) or Semver(base), upper=_bump(base, at), exclusive_upper=True)


def _tilde(target: str) -> _Bound | _Any | None:
    base = _pad_partial(target)
    if base == "any":
        return "any"
    if base is None:
        return None
    at = 1 if _specific_count(target) >= 2 else 0
    return _Bound(lower=_parse_semver(target) or Semver(base), upper=_bump(base, at), exclusive_upper=True)


_COMPARATOR = re.compile(r"(>=|<=|>|<|=)?" + JS_WS_CLASS + r"*([^\n\r\u2028\u2029]+)")


def _comparator_bounds(atom: str) -> _Bound | _Any | None:
    """One comparator (``^1.2.3``, ``~1.2``, ``>=1.2``, ``1.2``, ``*``) as bounds, ``'any'``, or None if unparsable."""
    m = _COMPARATOR.fullmatch(js_trim(atom))
    if not m:
        return "any"
    op, target = m[1], m[2]
    if not target or target in ("*", "latest", "x") or (not op and _specific_count(target) == 0):
        return "any"
    if " - " in target:
        return None  # hyphen ranges are out of scope
    if target.startswith("^"):
        return _caret(target[1:])
    if target.startswith("~"):
        return _tilde(target[1:])
    base = _pad_partial(target)
    if base == "any":
        return "any"
    if base is None:
        return None
    if op:
        bound = Semver(base)
        if op == ">=":
            return _Bound(lower=bound)
        if op == ">":
            return _Bound(lower=bound, exclusive_lower=True)
        if op == "<=":
            return _Bound(upper=bound)
        if op == "<":
            return _Bound(upper=bound, exclusive_upper=True)
        return None
    exact = _parse_semver(target)
    if exact:
        return _Bound(lower=exact, upper=exact)
    return _Bound(lower=Semver(base), upper=_bump(base, min(_specific_count(target) - 1, 2)), exclusive_upper=True)


def _in_bounds(v: Semver, b: _Bound) -> bool:
    if b.lower:
        c = _cmp_semver(v, b.lower)
        if c < 0 or (c == 0 and b.exclusive_lower):
            return False
    if b.upper:
        c = _cmp_semver(v, b.upper)
        if c > 0 or (c == 0 and b.exclusive_upper):
            return False
    return True


_WS_SPLIT = re.compile(JS_WS_CLASS + "+")


def satisfies_semver(version: str, range_: str) -> bool:
    """npm-semver satisfiability over the range subset profiles declare (``^``, ``~``, comparators, ``||``)."""
    v = _parse_semver(version)
    if not v:
        return True
    for clause in js_trim(range_).split("||"):
        atoms = [a for a in _WS_SPLIT.split(js_trim(clause)) if a]
        ok = len(atoms) > 0
        prerelease_admitted = not v.pre
        for atom in atoms:
            b = _comparator_bounds(atom)
            if b is None:
                return True  # unparsable comparator: never deny on a doubt
            if b != "any":
                if not _in_bounds(v, b):
                    ok = False
                    break
                for edge in (b.lower, b.upper):
                    if edge and edge.pre and _cmp_semver(Semver(v.parts), Semver(edge.parts)) == 0:
                        prerelease_admitted = True
        if ok and prerelease_admitted:
            return True
    return False


_PEP = re.compile(r"\d+(?:\.\d+)*", re.ASCII)


def _parse_pep(v: str) -> list[int] | None:
    t = js_trim(v)
    if not _PEP.fullmatch(t):
        return None  # prereleases/post/epoch: out of scope, allow
    return [int(p) for p in t.split(".")]


def _cmp_pep(a: list[int], b: list[int]) -> int:
    for i in range(max(len(a), len(b))):
        x = a[i] if i < len(a) else 0
        y = b[i] if i < len(b) else 0
        if x != y:
            return -1 if x < y else 1
    return 0


_MARKER = re.compile(r";[^\n\r\u2028\u2029]*\Z")
_CLAUSE = re.compile(r"(==|===|~=|>=|<=|!=|>|<)?" + JS_WS_CLASS + r"*([\w.*+!-]+)", re.ASCII)


def satisfies_pep440(version: str, specifier: str) -> bool:
    """PEP 440 clause satisfiability (``==x``, ``>=x``, ``~=x.y``, ``!=x``, comma-separated conjunctions)."""
    v = _parse_pep(version)
    if not v:
        return True
    spec = js_trim(re.sub(r"['\"]", "", _MARKER.sub("", specifier, count=1)))  # drop markers, quotes
    if not spec or spec == "*":
        return True
    for raw in spec.split(","):
        clause = js_trim(raw)
        if not clause:
            continue
        m = _CLAUSE.fullmatch(clause)
        if not m:
            return True
        op, target = m[1], m[2]
        if op is None or op == "==":
            if target.endswith(".*"):
                pv = _parse_pep(target[:-2])
                if not pv:
                    return True
                if _cmp_pep(v[: len(pv)], pv) != 0:
                    return False
                continue
            t = _parse_pep(target)
            if not t:
                return True
            if _cmp_pep(v, t) != 0:
                return False
            continue
        if op == "===":
            return True  # arbitrary equality: out of scope
        t = _parse_pep(target)
        if not t:
            return True
        if op == "~=":
            if len(t) < 2 or _cmp_pep(v, t) < 0 or _cmp_pep(v[: len(t) - 1], t[:-1]) != 0:
                return False
            continue
        c = _cmp_pep(v, t)
        if op == ">=" and c < 0:
            return False
        if op == "<=" and c > 0:
            return False
        if op == ">" and c <= 0:
            return False
        if op == "<" and c >= 0:
            return False
        if op == "!=" and c == 0:
            return False
    return True
