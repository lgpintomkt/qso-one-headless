"""Check the repository's literal COPY paths and ordered context allowlists."""
import fnmatch
from pathlib import Path
import shlex
import unittest

ROOT = Path(__file__).resolve().parent


def included(path, rules):
    parts = path.strip("/").split("/")
    prefixes = ["/".join(parts[:i+1]) for i in range(len(parts))]
    keep = True
    for rule in rules:
        rule = rule.strip()
        if not rule or rule.startswith("#"):
            continue
        pattern = rule.removeprefix("!").strip("/")
        if any(fnmatch.fnmatchcase(p, pattern) for p in prefixes):
            keep = rule.startswith("!")
    return keep


class BuildContext(unittest.TestCase):
    def test_local_copy_sources(self):
        for name in ("Dockerfile", "Dockerfile.reader", "worker/Dockerfile"):
            dockerfile = ROOT / name
            root = dockerfile.parent
            ignore = root / ".dockerignore"
            rules = ignore.read_text().splitlines() if ignore.exists() else []
            for line in dockerfile.read_text().splitlines():
                if not line.startswith("COPY ") or line.startswith("COPY --from="):
                    continue
                for src in shlex.split(line)[1:-1]:
                    with self.subTest(dockerfile=name, source=src):
                        self.assertTrue((root / src).exists(), f"Missing {src}")
                        self.assertTrue(included(src, rules), f"{ignore.name} excludes {src}")
        self.assertTrue(included("reader/classes.dex", (ROOT / ".dockerignore").read_text().splitlines()))


if __name__ == "__main__":
    unittest.main()
