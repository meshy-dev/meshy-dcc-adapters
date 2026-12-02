"""The adapter runs on Maya's own Python with nothing beyond meshy-dcc-core.

``mayapy`` does not reliably ship ``packaging``, so neither the runtime nor the
install flow may import it, and the release package must not have to carry it.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.7-3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
SETUP_SCRIPT = ROOT / "skills" / "meshy-dcc-maya-setup" / "scripts" / "setup_meshy_dcc_maya.py"
EMBEDDED_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import\b|import[ \t]+([\w.]+))", re.MULTILINE)


def _runtime_sources():
    sources = set((ROOT / "src").rglob("*.py")) | set((ROOT / "maya").rglob("*.py"))
    return sorted(sources | {ROOT / "maya_bootstrap.py", SETUP_SCRIPT})


def _imported_modules(source):
    """Top-level names of every ``import`` statement, plus code embedded in string literals."""
    tree = ast.parse(source)
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.append(node.module or "")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # ``setup_meshy_dcc_maya.verify_import`` runs a code string inside mayapy.
            for match in EMBEDDED_IMPORT.finditer(node.value):
                names.append(match.group(1) or match.group(2))
    return [name.split(".")[0] for name in names]


def test_declared_runtime_dependencies_are_meshy_dcc_core_only():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names = [re.split(r"[\s<>=!~;\[]", dependency, maxsplit=1)[0] for dependency in project["dependencies"]]

    assert names == ["meshy-dcc-core"]


def test_runtime_and_install_sources_do_not_import_packaging():
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in _runtime_sources()
        if "packaging" in _imported_modules(path.read_text(encoding="utf-8"))
    ]

    assert offenders == []


def test_import_scan_sees_lazy_and_embedded_imports():
    assert _imported_modules("def f():\n    from packaging.version import Version\n") == ["packaging"]
    assert _imported_modules('CODE = """\\nimport packaging.version\\n"""\n') == ["packaging"]


def test_release_package_does_not_bundle_packaging():
    source = (ROOT / "packaging" / "build_package.py").read_text(encoding="utf-8")

    assert re.search(r"[\"']packaging\s*(?:[=<>~!]=?|[\"'])", source) is None


VERSION_CHECKS_WITHOUT_PACKAGING = r"""
import importlib.abc, sys

sys.path.insert(0, sys.argv[1])

class NoPackaging(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "packaging" or fullname.startswith("packaging."):
            raise ImportError("packaging is not available in this mayapy")

sys.meta_path.insert(0, NoPackaging())
for name in [name for name in sys.modules if name == "packaging" or name.startswith("packaging.")]:
    del sys.modules[name]

from meshy_dcc_maya import _version_check, install
from meshy_dcc_maya._version_contract import StableReleaseRange, Version

# Version self-check: PEP 440 normalisation, ordering, and the fallback for non-versions.
assert _version_check._normalize_version("0.9.02") == "0.9.2"
assert _version_check._normalize_version("Unknown") == "unknown"
ordered = sorted(("not-a-version", "0.9.2", "0.9.30rc1", "0.9.30"), key=_version_check._version_sort_key)
assert ordered == ["not-a-version", "0.9.2", "0.9.30rc1", "0.9.30"], ordered

# Install: probe parsing, the Core range, and bundled METADATA identity.
assert install._pep440_version("garbage") is None
assert install._pep440_version(install.MIN_CORE_VERSION) == Version(install.MIN_CORE_VERSION)
specifier = install._core_version_specifier()
assert isinstance(specifier, StableReleaseRange)
assert install.MIN_CORE_VERSION in specifier
assert install.MAX_CORE_VERSION not in specifier
assert install.MIN_CORE_VERSION + "rc1" not in specifier
assert "garbage" not in specifier
name, version = install._parse_unique_core_metadata(
    ("Metadata-Version: 2.1\nName: meshy_dcc.core\nVersion: %s\n" % install.MIN_CORE_VERSION).encode("utf-8")
)
assert version == Version(install.MIN_CORE_VERSION)
try:
    install._parse_unique_core_metadata(b"Metadata-Version: 2.1\nName: meshy-dcc-core\nVersion: not-a-version\n")
except install.LifecycleError:
    pass
else:
    raise AssertionError("an invalid Core METADATA version must be rejected")

assert not any(name == "packaging" or name.startswith("packaging.") for name in sys.modules)
print("ok")
"""


def test_version_checks_run_without_packaging():
    result = subprocess.run(
        [sys.executable, "-I", "-c", VERSION_CHECKS_WITHOUT_PACKAGING, str(ROOT / "src")],
        capture_output=True,
        universal_newlines=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("ok")
