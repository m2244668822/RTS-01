import re
import unittest
from pathlib import Path


class DocumentationLinksTest(unittest.TestCase):
    def test_local_markdown_links_resolve(self):
        root = Path(__file__).resolve().parents[1]
        documents = [root / "README.md", *root.glob("docs/**/*.md"), *root.glob("examples/**/*.md")]
        missing = []
        for document in documents:
            text = document.read_text(encoding="utf-8")
            for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
                if "://" in target or target.startswith(("#", "mailto:")):
                    continue
                local = target.split("#", 1)[0]
                if local and not (document.parent / local).exists():
                    missing.append(f"{document.relative_to(root)}: {target}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
