import hashlib
from pathlib import Path
import tempfile
import unittest

from integration.notice_inventory import build, legal_kind, normalized, signals


class NoticeInventoryTests(unittest.TestCase):
    def test_legal_names_and_signals(self):
        self.assertEqual(normalized("Example_Pkg.Name"), "example-pkg-name")
        self.assertEqual(legal_kind(Path("pkg.dist-info/licenses/LICENSE-MIT")), "license")
        self.assertEqual(legal_kind(Path("pkg.dist-info/NOTICE.txt")), "notice")
        self.assertIsNone(legal_kind(Path("pkg/license_helpers.py")))
        self.assertIn("MIT", signals(b"Permission is hereby granted, free of charge. The software is provided"))
        self.assertIn("PSF", signals(b"This LICENSE AGREEMENT is between the Python Software Foundation"))

    def test_locked_metadata_files_and_missing_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            site = root / "site"
            info = site / "example_pkg-1.0.dist-info"
            info.mkdir(parents=True)
            (info / "METADATA").write_text(
                "Metadata-Version: 2.4\nName: example-pkg\nVersion: 1.0\n"
                "License-Expression: MIT\nLicense-File: LICENSE\n", encoding="utf-8")
            (info / "WHEEL").write_text("Tag: py3-none-any\n", encoding="utf-8")
            license_file = info / "LICENSE"
            license_file.write_bytes(b"Permission is hereby granted, free of charge. The software is provided")
            (site / "libexample.so").write_bytes(b"synthetic native library")
            (info / "RECORD").write_text(
                "example_pkg-1.0.dist-info/METADATA,,\n"
                "example_pkg-1.0.dist-info/WHEEL,,\n"
                "example_pkg-1.0.dist-info/LICENSE,,\n"
                "libexample.so,,\n../outside/LICENSE,,\n", encoding="utf-8")
            lock = root / "requirements.lock"
            lock.write_text("example-pkg==1.0\n", encoding="utf-8")
            package = build(site, lock, "synthetic")["packages"][0]
            self.assertEqual(package["license_expression"], "MIT")
            self.assertEqual(package["legal_files"][0]["sha256"], hashlib.sha256(license_file.read_bytes()).hexdigest())
            self.assertEqual(package["shared_libraries"][0]["path"], "libexample.so")
            self.assertIn("unreadable-legal-path", package["review_flags"])
            self.assertIn("native-shared-libraries-review", package["review_flags"])
            lock.write_text("example-pkg==2.0\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "differs from lock"):
                build(site, lock, "synthetic")


if __name__ == "__main__":
    unittest.main()
