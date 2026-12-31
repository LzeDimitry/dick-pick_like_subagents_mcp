"""Opt-in offline cache provisioning from an operator-approved Cargo.lock."""

import hashlib
import re
import tempfile
import tomllib
from pathlib import Path

from checks import CACHE

INDEX = "index.crates.io-1949cf8c6b5b557f"


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        target = Path(tmp) / "file"
        target.write_bytes(data)
        target.replace(path)


def import_locked(lockfile, registry=None, cache=None):
    root = registry or Path.home() / ".cargo/registry"
    dest = cache or CACHE
    source = tomllib.loads(Path(lockfile).read_text())
    copied = 0
    missing = []
    for package in source.get("package", []):
        if (
            package.get("source")
            != "registry+https://github.com/rust-lang/crates.io-index"
        ):
            continue
        name = package.get("name", "")
        version = package.get("version", "")
        if not (
            re.fullmatch("[A-Za-z0-9_-]{1,64}", name)
            and re.fullmatch("[0-9][a-zA-Z0-9.+-]{0,127}", version)
        ):
            raise ValueError("Invalid locked package")
        n = name.lower()
        prefix = (
            str(len(n))
            if len(n) < 3
            else ("3/" + n[0] if len(n) == 3 else n[:2] + "/" + n[2:4])
        )
        index = Path("index") / INDEX / ".cache" / prefix / n
        archive = Path("cache") / INDEX / f"{name}-{version}.crate"
        if not all(
            (root / p).is_file()
            and not (root / p).is_symlink()
            and (root / p).resolve().is_relative_to(root.resolve())
            for p in (archive, index)
        ):
            missing.append(archive.name)
            continue
        data = (root / archive).read_bytes()
        if hashlib.sha256(data).hexdigest() != package.get("checksum"):
            raise ValueError("Checksum mismatch for " + archive.name)
        publish(dest / index, (root / index).read_bytes())
        publish(dest / archive, data)
        copied += 1
    if copied:
        publish(
            dest / "index" / INDEX / "config.json",
            b'{"dl":"https://static.crates.io/crates"}',
        )
    return {"copied": copied, "missing": missing}
