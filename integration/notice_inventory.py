"""Inventory locked wheel license and notice files without executing wheel code."""
import argparse
import csv
from hashlib import sha256
from importlib import metadata
import io
import json
from pathlib import Path, PurePosixPath
import re
import sys
import sysconfig


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()

def legal_kind(path):
    name = path.name.lower()
    if path.suffix.lower() in (".py", ".pyi", ".c", ".h", ".cpp", ".rs", ".js"):
        return None
    parts = [part.lower() for part in path.parts[:-1]]
    if re.match(r"^(notice|copyright|authors|patents|third[-_ ]?party)(?:[._ -]|$)", name):
        return "notice"
    if re.match(r"^(licen[cs]e|copying)(?:[._ -]|$)", name):
        return "license"
    if any(p in ("licenses", "licences", "notices") for p in parts) and path.suffix.lower() in ("", ".txt", ".md", ".rst", ".license", ".notice"):
        return "notice" if "notice" in name else "license"
    return None

def signals(data):
    text = data[:262144].decode("utf-8", errors="replace").lower()
    matches = []
    if "permission is hereby granted, free of charge" in text and "the software is provided" in text:
        matches.append("MIT")
    if "apache license" in text and "version 2.0" in text:
        matches.append("Apache-2.0")
    if "redistribution and use in source and binary forms" in text:
        matches.append("BSD-family")
    if "mozilla public license" in text and "2.0" in text:
        matches.append("MPL-2.0")
    if "gnu affero general public license" in text:
        matches.append("AGPL-family")
    elif "gnu lesser general public license" in text:
        matches.append("LGPL-family")
    elif "gnu general public license" in text:
        matches.append("GPL-family")
    if "python software foundation license" in text or ("python software foundation" in text and "this license agreement" in text):
        matches.append("PSF")
    if "permission to use, copy, modify, and/or distribute" in text:
        matches.append("ISC-family")
    return matches

def build(site, lock, platform):
    site = site.resolve()
    lock_text = lock.read_text(encoding="utf-8")
    pins = {}
    for line in lock_text.splitlines():
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)==([^ ;\\]+)", line)
        if m:
            pins[normalized(m.group(1))] = m.group(2)
    packages, seen = [], set()
    for dist in metadata.distributions(path=[str(site)]):
        name = normalized(dist.metadata["Name"])
        if name not in pins:
            continue
        if dist.version != pins[name]:
            raise ValueError("installed version differs from lock: " + name)
        if name in seen:
            raise ValueError("duplicate distribution: " + name)
        seen.add(name)
        files, native, rejected = [], [], 0
        record = dist.read_text("RECORD")
        entries = csv.reader(io.StringIO(record or ""))
        for row in entries:
            if not row:
                continue
            rel = PurePosixPath(row[0].replace("\\", "/"))
            kind = legal_kind(rel)
            shared = bool(re.search(r"\.(?:dll|dylib|so(?:\.[0-9]+)*)$", rel.name, re.I))
            if not kind and not shared:
                continue
            if rel.is_absolute() or ".." in rel.parts:
                rejected += 1
                continue
            path = Path(dist.locate_file(rel)).resolve()
            if not path.is_relative_to(site) or not path.is_file():
                rejected += 1
                continue
            data = path.read_bytes()
            if shared:
                native.append({"path": rel.as_posix(), "sha256": sha256(data).hexdigest()})
            if kind:
                files.append({"path": rel.as_posix(), "kind": kind,
                              "sha256": sha256(data).hexdigest(), "signals": signals(data)})
        files.sort(key=lambda item: item["path"])
        native.sort(key=lambda item: item["path"])
        meta = dist.metadata
        expression = meta.get("License-Expression")
        raw = meta.get("License", "")
        short = raw if re.fullmatch(r"[A-Za-z0-9 .()+/_-]{1,100}", raw) else None
        declared = sorted(meta.get_all("License-File") or [])
        missing = [item for item in declared
                   if not any(f["path"].endswith("/" + item.replace("\\", "/")) for f in files)]
        flags = []
        if native:
            flags.append("native-shared-libraries-review")
        if record is None:
            flags.append("missing-record")
        if rejected:
            flags.append("unreadable-legal-path")
        if missing:
            flags.append("declared-license-file-missing")
        if not any(f["kind"] == "license" for f in files):
            flags.append("no-bundled-license-file")
        elif not any(f["signals"] for f in files if f["kind"] == "license"):
            flags.append("license-text-needs-identification")
        wheel = dist.read_text("WHEEL") or ""
        packages.append({"name": name, "version": dist.version,
                         "wheel_tags": sorted(line[5:].strip() for line in wheel.splitlines() if line.startswith("Tag: ")),
                         "license_expression": expression, "license_summary": short,
                         "license_classifiers": sorted(x for x in (meta.get_all("Classifier") or []) if x.startswith("License ::")),
                         "declared_license_files": declared, "missing_declared_files": missing,
                         "legal_files": files, "shared_libraries": native, "review_flags": flags})
    return {"schema": "rts01.notice-inventory.v1", "platform": platform, "python": "3.13",
            "lock_sha256": sha256(lock_text.encode("utf-8")).hexdigest(),
            "scope": "locked wheel metadata, legal files and shared-library fingerprints",
            "packages": sorted(packages, key=lambda p: p["name"]),
            "not_installed": sorted(set(pins) - seen)}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-packages", type=Path, default=Path(sysconfig.get_path("purelib")))
    parser.add_argument("--platform", choices=("windows-x86_64", "linux-x86_64"), required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--output", type=Path)
    action.add_argument("--check", type=Path)
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 13):
        raise SystemExit("notice inventory requires Python 3.13")
    report = build(args.site_packages, Path(__file__).with_name("requirements.lock"), args.platform)
    expected_missing = {
        "windows-x86_64": ["httpx2-jsfetch"],
        "linux-x86_64": ["httpx2-jsfetch", "tzdata"],
    }
    if report["not_installed"] != expected_missing[args.platform]:
        raise SystemExit("unexpected missing locked distributions")
    if args.check:
        expected = json.loads(args.check.read_text(encoding="utf-8"))
        if report != expected:
            actual_packages = {p["name"]: p for p in report["packages"]}
            expected_packages = {p["name"]: p for p in expected.get("packages", [])}
            changed = sorted(name for name in actual_packages.keys() | expected_packages.keys()
                             if actual_packages.get(name) != expected_packages.get(name))
            raise SystemExit("notice inventory differs; changed packages: " + ", ".join(changed))
        print("Notice inventory matches the locked installation.")
    else:
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
