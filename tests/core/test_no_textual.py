"""The core library, and the fake server the CLI uses, import without Textual (decisions D6)."""

import subprocess
import sys

# Runs in a fresh interpreter, because this test process has already imported Textual. It
# blocks every textual module, checks that the block works, then imports every module in
# mail_archive.core and mail_archive.demo, so modules added later are covered too.
SCRIPT = """
import importlib
import pkgutil
import sys


class BlockTextual:
    def find_spec(self, name, path=None, target=None):
        if name == "textual" or name.startswith("textual."):
            raise ModuleNotFoundError(f"Textual is blocked: {name}")
        return None


sys.meta_path.insert(0, BlockTextual())
try:
    import textual
except ModuleNotFoundError:
    pass
else:
    raise SystemExit("the block on Textual didn't work")

import mail_archive.core
import mail_archive.demo

imported = []
for package in (mail_archive.core, mail_archive.demo):
    for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
        importlib.import_module(module.name)
        imported.append(module.name)
assert not any(name.split(".")[0] == "textual" for name in sys.modules)
print("\\n".join(imported))
"""


def test_core_imports_with_textual_blocked() -> None:
    """Every module in core and demo imports while Textual can't be imported."""
    result = subprocess.run(  # noqa: S603 - runs this interpreter on a fixed script
        [sys.executable, "-c", SCRIPT], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr
    imported = result.stdout.split()
    assert "mail_archive.core.imap" in imported
    assert "mail_archive.core.models" in imported
    assert "mail_archive.demo.fake_server" in imported
