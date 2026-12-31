"""Build the backend-only Hamnet integration ZIP from this checkout."""
import re
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent


def build(path):
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as out:
        for name in ("API.md", "NETWORKS.md", "HAMNET.md", "LICENSE", "NOTICE", "requirements.txt"):
            out.write(ROOT / name, name)
        out.writestr("pyproject.toml", """[build-system]
requires = ["setuptools>=65"]
build-backend = "setuptools.build_meta"

[project]
name = "qso-headless"
version = "0.9.0"
requires-python = ">=3.11"
dependencies = ["aiohttp>=3.12,<4"]

[tool.setuptools]
packages = ["qso_headless"]
""")
        out.writestr("qso_headless/__init__.py",
                     "from .network_client import NetworkCall, serve_network\nfrom .lifecycle import RadioFailure\nfrom .hamnet_dmr import DMRCall, serve_dmr, standby\n")
        for module in ("network_client", "routes", "client", "check_station", "lifecycle", "hamnet_dmr"):
            src = (ROOT / (module + ".py")).read_text()
            src = re.sub(r"^from (routes|client|check_station|lifecycle) import ", r"from .\1 import ", src, flags=re.M)
            compile(src, module, "exec")
            out.writestr("qso_headless/" + module + ".py", src)


if __name__ == "__main__":
    build("qso-headless-0.9.0.zip")
