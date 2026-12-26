"""Inventory installed locked distributions without exporting local paths."""
import argparse
from importlib import metadata
import json
from pathlib import Path, PurePosixPath
import platform
import re

def inventory(lock):
    pins = {}
    for line in lock.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)==([^ ;\\]+)", line)
        if match:
            pins[match.group(1).lower().replace("_", "-")] = match.group(2)
    packages, absent = [], []
    for name, version in sorted(pins.items()):
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            absent.append({"name": name, "locked": version})
            continue
        if dist.version != version:
            raise ValueError(f"installed version differs for {name}")
        meta = dist.metadata
        expression = meta.get("License-Expression")
        raw = meta.get("License", "")
        short = raw if re.fullmatch(r"[A-Za-z0-9 .()+/_-]{1,100}", raw) else None
        classifiers = sorted(x for x in (meta.get_all("Classifier") or [])
                             if x.startswith("License ::"))
        files = sorted({PurePosixPath(x.replace("\\", "/")).name
                        for x in (meta.get_all("License-File") or [])})
        bundled = sorted({p.name for p in (dist.files or [])
                          if ".dist-info/" in str(p).replace("\\", "/")
                          and p.name.lower().startswith(("license", "licence", "copying", "notice"))})
        packages.append({"name": name, "version": version,
                         "license_expression": expression, "license_summary": short,
                         "license_classifiers": classifiers, "license_files": files,
                         "bundled_license_files": bundled})
    return {"scope": "installed wheel metadata, not legal clearance",
            "platform": platform.system(), "python": platform.python_version(),
            "packages": packages, "not_installed_on_this_platform": absent}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = inventory(Path(__file__).with_name("requirements.lock"))
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")

if __name__ == "__main__":
    main()
