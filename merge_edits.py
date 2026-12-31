"""Conservative line-based three-way merge for staged source bytes."""

from bisect import bisect_left


def _lines(data):
    p = data.split(b"\n")
    return [x + b"\n" for x in p[:-1]] + ([p[-1]] if p[-1] else [])


def _changes(old, new):
    out, stack, budget = (
        [],
        [(0, len(old), 0, len(new))],
        8 * (len(old) + len(new)) + 64,
    )
    while stack:
        a0, a1, b0, b1 = stack.pop()
        while a0 < a1 and b0 < b1 and old[a0] == new[b0]:
            a0 += 1
            b0 += 1
        while a0 < a1 and b0 < b1 and old[a1 - 1] == new[b1 - 1]:
            a1 -= 1
            b1 -= 1
        if a0 == a1 and b0 == b1:
            continue
        anchors, cost = [], a1 - a0 + b1 - b0
        if a0 < a1 and b0 < b1 and budget >= cost:
            budget -= cost
            ca, cb = {}, {}
            for line in old[a0:a1]:
                ca[line] = ca.get(line, 0) + 1
            for line in new[b0:b1]:
                cb[line] = cb.get(line, 0) + 1
            pos = {
                old[i]: i
                for i in range(a0, a1)
                if ca[old[i]] == 1 and cb.get(old[i]) == 1
            }
            seq = [(pos[new[j]], j) for j in range(b0, b1) if new[j] in pos]
            tails, at, prev = [], [], [-1] * len(seq)
            for idx, (ai, _) in enumerate(seq):
                k = bisect_left(tails, ai)
                if k == len(tails):
                    tails.append(ai)
                    at.append(idx)
                else:
                    tails[k] = ai
                    at[k] = idx
                if k:
                    prev[idx] = at[k - 1]
            if at:
                idx = at[-1]
                while idx >= 0:
                    anchors.append(seq[idx])
                    idx = prev[idx]
                anchors.reverse()
        if anchors:
            pa, pb = a0, b0
            for ai, bj in anchors:
                stack.append((pa, ai, pb, bj))
                pa, pb = ai + 1, bj + 1
            stack.append((pa, a1, pb, b1))
        else:
            out.append((a0, a1, b0, b1))
    return sorted(out)


def _ambiguous(old, new, hunks):
    for a1, a2, b1, b2 in hunks:
        if a1 < a2 and b1 == b2:
            start, end, block = a1, a2, old[a1:a2]
        elif a1 == a2 and b1 < b2:
            start, end, block = a1, a1, new[b1:b2]
        else:
            continue
        k = len(block)
        if (
            (start >= k and old[start - k : start] == block)
            or (end + k <= len(old) and old[end : end + k] == block)
            or (
                all(x == block[0] for x in block)
                and (
                    (start and old[start - 1] == block[0])
                    or (end < len(old) and old[end] == block[0])
                )
            )
        ):
            return True
    return False


def merge(name, base, left, right):
    if left == right:
        return left
    if left == base:
        return right
    if right == base:
        return left
    if base is None or left is None or right is None:
        raise ValueError("Overlapping edits: " + name)
    # A textual merge inside one recognized function requires human review.
    from symbols import inspect_changes

    def touched(content):
        rows = inspect_changes({name: base}, {name: content})["files"]
        return set(rows[0]["symbols"]) if rows else set()

    if touched(left) & touched(right):
        raise ValueError("Overlapping edits: " + name)
    old, lv, rv = _lines(base), _lines(left), _lines(right)
    lh, rh = _changes(old, lv), _changes(old, rv)
    if _ambiguous(old, lv, lh) or _ambiguous(old, rv, rh):
        raise ValueError("Overlapping edits: " + name)
    i = j = 0
    events = []
    while i < len(lh) or j < len(rh):
        if i == len(lh):
            events.append((rh[j], rv))
            j += 1
            continue
        if j == len(rh):
            events.append((lh[i], lv))
            i += 1
            continue
        x, y = lh[i], rh[j]
        if x[:2] == y[:2] and lv[x[2] : x[3]] == rv[y[2] : y[3]]:
            events.append((x, lv))
            i += 1
            j += 1
            continue
        a1, a2, _, _ = x
        c1, c2, _, _ = y
        if a1 == a2 and c1 == c2:
            hit = a1 == c1
        elif a1 == a2:
            hit = c1 <= a1 <= c2
        elif c1 == c2:
            hit = a1 <= c1 <= a2
        else:
            hit = a1 < c2 and c1 < a2
        if hit:
            raise ValueError("Overlapping edits: " + name)
        if a2 <= c2:
            events.append((x, lv))
            i += 1
        else:
            events.append((y, rv))
            j += 1
    events.sort(key=lambda event: event[0][:2])
    out, pos = [], 0
    for (a1, a2, b1, b2), lines in events:
        out.extend(old[pos:a1])
        out.extend(lines[b1:b2])
        pos = a2
    out.extend(old[pos:])
    return b"".join(out)
