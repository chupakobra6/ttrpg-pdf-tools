"""Keep persistent PDF path locks in the test fixture's temporary home."""

from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


class IsolatedPDFTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.test_home = Path(self.enterContext(TemporaryDirectory(prefix="ttrpg-pdf-test-")))
        self.enterContext(patch.object(Path, "home", return_value=self.test_home))

    def isolated_python(self, *args: str) -> list[str]:
        return [sys.executable, __file__, str(self.test_home), *args]


def run_child() -> None:
    test_home, command, *args = sys.argv[1:]
    with patch.object(Path, "home", return_value=Path(test_home)):
        if command == "-c":
            code, *script_args = args
            sys.argv = ["-c", *script_args]
            sys.path[0] = ""
            exec(compile(code, "<string>", "exec"), {"__name__": "__main__"})
        else:
            sys.argv = [command, *args]
            sys.path[0] = str(Path(command).resolve().parent)
            runpy.run_path(command, run_name="__main__")


if __name__ == "__main__":
    run_child()
