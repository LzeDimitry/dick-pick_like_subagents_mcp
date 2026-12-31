"""Heuristic function-level change inspection for Rust, Python and JS/TS."""

import difflib
import re
from collections import defaultdict, deque
from itertools import accumulate

_PY = re.compile(r"^(\s*)(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(")
_RUST = re.compile(
    r'^\s*(?:(?:pub(?:\([^)]*\))?|default|const|async|unsafe|extern(?:\s+"[^"]*")?)\s+)*fn\s+([A-Za-z_]\w*)'
)
_JS_FN = re.compile(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\(")
_JS_VAR = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|(?:<[^>]*>\s*)?\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)"
)
_JS_METHOD = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|readonly|override|abstract|get|set)\s+)*\*?\s*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^;{}]*\)\s*(?::\s*[^={;]+)?\{"
)
_SKIP = {
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "function",
    "return",
    "typeof",
    "else",
    "do",
    "try",
    "with",
    "new",
    "delete",
    "void",
    "throw",
    "case",
    "it",
    "test",
    "describe",
    "beforeEach",
    "afterEach",
    "beforeAll",
    "afterAll",
}
_TEST, _ATTR, _JSTEST = (
    re.compile(r"^test(?:$|_|[A-Z])"),
    re.compile(r"#\[.*\btest\b"),
    re.compile(r"^\s*(?:it|test)(?:\.(?:only|skip|each))?\s*\("),
)
_HUNK = re.compile(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@(.*)$")
_LANGS = {
    ".rs": "rust",
    ".py": "python",
    ".pyw": "python",
    ".js": "js",
    ".jsx": "js",
    ".ts": "js",
    ".tsx": "js",
    ".mjs": "js",
    ".cjs": "js",
}


def _clean(lines, lang):
    p = re.compile(
        r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`'
        + (r"|'(?:\\.|[^'\\])*'" if lang == "js" else ""),
        re.DOTALL,
    )
    return p.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), "\n".join(lines)).split(
        "\n"
    )


def _pairs(c):
    st, m = [], {}
    for li, s in enumerate(c):
        for ci, ch in enumerate(s):
            if ch == "{":
                st.append((li, ci))
            elif ch == "}" and st:
                m[st.pop()] = (li, ci)
    return m


def _span(clean, pairs, i, pos):
    for j in range(i, min(len(clean), i + 60)):
        s, k = clean[j], pos if j == i else 0
        a, b = s.find("{", k), s.find(";", k)
        if b >= 0 and not s[b + 1 :].strip() and (a < 0 or b < a):
            return j
        if a >= 0:
            return pairs.get((j, a), (j, 0))[0]
    return i


def _indent(s):
    t = s.lstrip()
    return len(s[: len(s) - len(t)].expandtabs(4))


def _py_funcs(lines):
    n = len(lines)
    ind = [_indent(s) if s.strip() else None for s in lines]
    nxt, st, out = [n] * n, [], []
    for i in range(n - 1, -1, -1):
        if ind[i] is None:
            continue
        while st and ind[st[-1]] > ind[i]:
            st.pop()
        nxt[i] = st[-1] if st else n
        st.append(i)
    for i, s in enumerate(lines):
        if not (m := _PY.match(s)):
            continue
        start, e = i, nxt[i] - 1
        while start > 0 and lines[start - 1].strip().startswith("@"):
            start -= 1
        while e > i and not lines[e].strip():
            e -= 1
        out.append((m.group(2), start + 1, e + 1, bool(_TEST.match(m.group(2)))))
    return out


def _rust_funcs(lines):
    clean = _clean(lines, "rust")
    pairs = _pairs(clean)
    out = []
    for i, s in enumerate(clean):
        if not (m := _RUST.match(s)):
            continue
        s0 = i
        while s0 > 0 and clean[s0 - 1].strip().startswith("#["):
            s0 -= 1
        test = any(_ATTR.search(clean[k]) for k in range(s0, i))
        out.append((m.group(1), s0 + 1, _span(clean, pairs, i, m.end()) + 1, test))
    return out


def _js_funcs(lines):
    clean = _clean(lines, "js")
    pairs = _pairs(clean)
    out = []
    for i, s in enumerate(clean):
        found = []
        m = _JS_FN.search(s)
        if m:
            rp = s.find(")", m.end())
            b = s.find("{", rp + 1) if rp >= 0 else -1
            found.append((m.group(1), _span(clean, pairs, i, b if b >= 0 else m.end())))
        m = _JS_VAR.match(s)
        if m and all(m.group(1) != x[0] for x in found):
            found.append((m.group(1), _span(clean, pairs, i, m.end())))
        m = _JS_METHOD.match(s)
        if m and m.group(1) not in _SKIP and all(m.group(1) != x[0] for x in found):
            found.append((m.group(1), _span(clean, pairs, i, m.end() - 1)))
        out += [(name, i + 1, e + 1, bool(_TEST.match(name))) for name, e in found]
    return out


def _lang(p):
    q = p.lower()
    return next((v for k, v in _LANGS.items() if q.endswith(k)), "")


def _parse(lines, p, lang):
    return {"rust": _rust_funcs, "python": _py_funcs, "js": _js_funcs}.get(
        lang, lambda x: []
    )(lines)


def _diff(a, b, ab, bb, p):
    out = list(difflib.unified_diff(a, b, "a/" + p, "b/" + p, lineterm="", n=3))
    for i, s in enumerate(out):
        if m := _HUNK.match(s):
            out[i] = (
                f"@@ -{int(m[1]) + ab}{m[2] or ''} "
                f"+{int(m[3]) + bb}{m[4] or ''} @@{m[5]}"
            )
    return "\n".join(out) + ("\n" if out else "")


def _anchors(ops, no, nn):
    oa, na = [0] * (nn + 1), [0] * (no + 1)
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            oa[j1:j2], na[i1:i2] = range(i1, i2), range(j1, j2)
        else:
            oa[j1:j2], na[i1:i2] = [i1] * (j2 - j1), [j1] * (i2 - i1)
    oa[nn], na[no] = no, nn
    return oa, na


def inspect_changes(
    before: dict[str, bytes],
    after: dict[str, bytes],
    path: str | None = None,
    symbol: str | None = None,
) -> dict:
    """Summarise changed files/functions; include a unified patch when path or symbol is given."""
    if path is not None and path not in before and path not in after:
        raise ValueError(f"unknown path: {path}")

    def text(d, p):
        v = d.get(p, b"")
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)

    files, recs, total = [], [], 0
    for p in sorted(set(before) | set(after)):
        ot, nt = text(before, p), text(after, p)
        if ot == nt and (p in before) == (p in after):
            continue
        ol, nl, lang = ot.splitlines(), nt.splitlines(), _lang(p)
        ops = difflib.SequenceMatcher(None, ol, nl, autojunk=True).get_opcodes()
        oc, nc = [0] * len(ol), [0] * len(nl)
        for tag, i1, i2, j1, j2 in ops:
            if tag != "equal":
                oc[i1:i2] = [1] * (i2 - i1)
                nc[j1:j2] = [1] * (j2 - j1)
        added, removed = sum(nc), sum(oc)
        po, pn = [0] + list(accumulate(oc)), [0] + list(accumulate(nc))
        of, nf = _parse(ol, p, lang), _parse(nl, p, lang)
        q = defaultdict(deque)
        n2o, o2n = [-1] * len(nf), [-1] * len(of)
        for i, f in enumerate(of):
            q[f[0]].append(i)
        for j, g in enumerate(nf):
            if q[g[0]]:
                i = q[g[0]].popleft()
                n2o[j], o2n[i] = i, j
        changes, syms = [], []
        for j, g in enumerate(nf):
            if (
                (i := n2o[j]) < 0
                or po[of[i][2]] - po[of[i][1] - 1]
                or pn[g[2]] - pn[g[1] - 1]
            ):
                changes.append((g[0], of[i] if i >= 0 else None, g))
                syms.append(g[0])
        for i, f in enumerate(of):
            if o2n[i] < 0:
                changes.append((f[0], f, None))
                syms.append(f[0])
        syms = list(dict.fromkeys(syms))
        t = sum(g[3] for j, g in enumerate(nf) if n2o[j] < 0)
        if lang == "js":
            t += sum(
                1
                for tag, i1, i2, j1, j2 in ops
                if tag in ("insert", "replace")
                for k in range(j1, j2)
                if _JSTEST.match(nl[k])
            )
        files.append(
            {
                "path": p,
                "added": added,
                "removed": removed,
                "symbols": syms,
                "tests_added": t,
            }
        )
        recs.append((p, ol, nl, ops, changes))
        total += t
    if symbol is not None:
        found = any(
            f[0] == symbol
            for p in ([path] if path is not None else set(before) | set(after))
            for src in (before, after)
            for f in _parse(text(src, p).splitlines(), p, _lang(p))
        )
        if not found:
            raise ValueError(f"unknown symbol: {symbol}")
    result = {
        "files": files,
        "tests_added": total,
        "counts": {
            "files": len(files),
            "added": sum(f["added"] for f in files),
            "removed": sum(f["removed"] for f in files),
            "symbols": sum(len(f["symbols"]) for f in files),
            "tests_added": total,
        },
    }
    if path is not None or symbol is not None:
        parts = []
        for p, ol, nl, ops, changes in recs:
            if path is not None and p != path:
                continue
            if symbol is None:
                parts.append(_diff(ol, nl, 0, 0, p))
                continue
            oa, na = _anchors(ops, len(ol), len(nl))
            for name, f, g in changes:
                if name != symbol:
                    continue
                if f is None:
                    a, ab, b, bb = [], oa[g[1] - 1], nl[g[1] - 1 : g[2]], g[1] - 1
                elif g is None:
                    a, ab, b, bb = ol[f[1] - 1 : f[2]], f[1] - 1, [], na[f[1] - 1]
                else:
                    a, ab, b, bb = (
                        ol[f[1] - 1 : f[2]],
                        f[1] - 1,
                        nl[g[1] - 1 : g[2]],
                        g[1] - 1,
                    )
                parts.append(_diff(a, b, ab, bb, p))
        result["patch"] = "".join(parts)
    return result
