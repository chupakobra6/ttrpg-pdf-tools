from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._pdf_test_support import IsolatedPDFTestCase
from scripts.pdf_form_tool import wait_until_file_stable, watch_saves


class AutosizeCliTests(IsolatedPDFTestCase):
    def test_explicit_output_directory_cannot_overwrite_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sheet.pdf"
            with pymupdf.open() as document:
                document.new_page()
                document.save(source)
            original = source.read_bytes()
            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            script = str(ROOT / "scripts" / "pdf_form_tool.py")
            for args in ([str(source)], ["--watch", str(source)], ["--watch-dir", str(root)]):
                with self.subTest(args=args):
                    result = subprocess.run(
                        self.isolated_python(script, *args, "--out-dir", str(alias)),
                        capture_output=True, text=True, timeout=3,
                    )
                    self.assertEqual(result.returncode, 2, result)
                    self.assertIn("must differ", result.stderr)
                    self.assertEqual(source.read_bytes(), original)

            copies = root / "copies"
            copies.mkdir()
            (copies / source.name).symlink_to(source)
            result = subprocess.run(
                self.isolated_python(script, str(source), "--out-dir", str(copies)),
                capture_output=True, text=True, timeout=3,
            )
            self.assertEqual(result.returncode, 2, result)
            self.assertIn("symbolic link", result.stderr)
            self.assertEqual(source.read_bytes(), original)

    def test_removed_source_does_not_stop_directory_watch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            removed, next_pdf = root / "gone.pdf", root / "next.pdf"
            for path in (removed, next_pdf):
                path.write_bytes(b"watch initial")
            output = root / "copies"

            def poll_actions():
                removed.write_bytes(b"changed, then removed")
                next_pdf.write_bytes(b"new state")
                yield
                removed.unlink()
                yield
                # The next source gets its two stability checks.
                for _ in range(2):
                    yield
                raise KeyboardInterrupt

            actions = poll_actions()
            with (
                patch("scripts.pdf_form_tool.time.sleep", side_effect=lambda _: next(actions)),
                patch("scripts.pdf_form_tool.run_once", return_value=2) as render,
            ):
                self.assertEqual(watch_saves(root, lambda: sorted(root.glob("*.pdf")), "filled", 0.75, output), 0)
            render.assert_called_once_with(next_pdf, "filled", output / next_pdf.name)

    def test_changing_source_yields_to_the_next_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sheet.pdf"
            source.write_bytes(b"watch initial")
            with patch("scripts.pdf_form_tool.time.sleep", side_effect=lambda _: source.write_bytes(b"second write")):
                self.assertIsNone(wait_until_file_stable(source, 0.1))

    def test_output_copy_exists_even_when_autosize_changes_no_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sheet.pdf"
            with pymupdf.open() as document:
                page = document.new_page()
                page.insert_text((30, 30), "TTRPG reference")
                document.save(source)
            original = source.read_bytes()
            output_dir = root / "copies"
            result = subprocess.run(
                self.isolated_python(
                    str(ROOT / "scripts" / "pdf_form_tool.py"),
                    str(source), "--autosize", "none", "--out-dir", str(output_dir),
                ),
                capture_output=True, text=True, check=True,
            )
            self.assertIn("0 fields updated", result.stdout)
            self.assertEqual(source.read_bytes(), original)
            with pymupdf.open(output_dir / source.name) as output:
                self.assertEqual(output.page_count, 1)
                self.assertIn("TTRPG reference", output[0].get_text())


if __name__ == "__main__":
    unittest.main()
