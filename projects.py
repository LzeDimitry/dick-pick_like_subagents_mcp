"""Approved project snapshots and explicit, revision-pinned handoffs."""

import json
import re
import shutil
import time
import uuid
from pathlib import Path

import worker as w


def project(key):
    w.require(re.fullmatch("[0-9a-f]{12}", key), "Invalid context")
    root = w.ROOT / ".projects" / key
    w.require((root / "project.json").is_file(), "Unknown context")
    return root, json.loads((root / "project.json").read_text())


def create(cwd, files, brief=""):
    root = Path(cwd)
    w.require(
        root.is_absolute() and root.is_dir() and len(brief) <= 8000,
        "Need project directory and brief up to 8000 chars",
    )
    root = root.resolve(strict=True)
    key = uuid.uuid4().hex[:12]
    folder = w.ROOT / ".projects" / key
    folder.mkdir(parents=True)
    try:
        w.stage(folder, root, files)
        shutil.rmtree(folder / "work")
        selected = w.snapshot(folder / "base")
        index = {}
        for name, data in selected.items():
            # Lightweight hints only. No evaluation of project code or traversal of imports.
            index[name] = re.findall(
                r"(?m)^\s*(?:pub\s+)?(?:use|import|from|mod)\s+([\w.:]+)", data.decode()
            )[:8]
        w.save(
            folder / "project.json",
            {"cwd": str(root), "files": list(selected), "brief": brief},
        )
        return {"context": key, "files": len(selected), "imports": index}
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def seed(folder, context, parents, mode):
    """Called under the job lock. Only combine approved stage files within one project."""
    from merge_edits import merge

    base = w.snapshot(folder / "base")
    combined = base.copy()
    for key, rev in parents.items():
        upstream = w.jobdir(key)
        j = w.state(upstream)
        w.require(
            j.get("context") == context
            and j["status"] == "done"
            and j.get("revision") == rev
            and not j.get("blocked")
            and j.get("passed") is not False,
            "Dependency changed or blocked",
        )
        old = w.snapshot(upstream / "base")
        w.require(old == base, "Dependency snapshot mismatch")
        if j["mode"] == "review":
            continue
        after = w.snapshot(w.stages.version(upstream, rev))
        for name in old.keys() | after.keys():
            content = merge(name, base.get(name), combined.get(name), after.get(name))
            if content is None:
                combined.pop(name, None)
            else:
                combined[name] = content
    for name in base.keys() | combined.keys():
        if base.get(name) == combined.get(name):
            continue
        path = w.safe_file(folder / "work", name)
        if name not in combined:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(combined[name])
    w.snapshot(folder / "work")
    if mode == "review":
        shutil.rmtree(folder / "base")
        shutil.copytree(folder / "work", folder / "base")
    _, data = w.patch(folder)
    return w.stages.checkpoint(folder, data)


def inverse(key, expected):
    """Prepare a new unapplied reverse patch. Refuse moved or modified originals."""
    with w.lock():
        src = w.jobdir(key)
        original = w.state(src)
        w.require(
            original.get("applied") and original["status"] == "done", "Need applied job"
        )
        changed, data = w.patch(src)
        w.require(
            data == (src / "changes.diff").read_bytes()
            and w.revision(data) == expected,
            "Stale applied patch",
        )
        root = Path(original["cwd"])
        w.require(root.resolve(strict=True) == root, "Source directory moved")
        before = w.snapshot(src / "base")
        after = w.snapshot(src / "work")
        for name in changed:
            path = w.safe_file(root, name)
            w.require(
                (w.read_text_file(path) if path.exists() else None) == after.get(name),
                "Local conflict: " + name,
            )
        new = uuid.uuid4().hex[:10]
        dest = w.ROOT / new
        dest.mkdir()
        try:
            for tree, files, old in [("base", after, "work"), ("work", before, "base")]:
                (dest / tree).mkdir()
                for name in changed:
                    if name in files:
                        path = dest / tree / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src / old / name, path)
            changed, patch = w.patch(dest)
            rev = w.stages.checkpoint(dest, patch)
            (dest / "changes.diff").write_bytes(patch)
            (dest / "1").mkdir()
            j = {
                "id": new,
                "turn": 1,
                "start": time.time(),
                "mode": "edit",
                "name": "undo-" + key,
                "cwd": str(root),
                "tools": 0,
                "revision": rev,
                "changed": changed,
                "review_required": True,
                "inverse_of": key,
                "answer": "Reverse patch prepared. Review before applying.",
            }
            w.finish(dest, j, "done")
            return {
                "id": new,
                "revision": rev,
                "reverses": key,
                "review_required": True,
                "changed": changed,
            }
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
