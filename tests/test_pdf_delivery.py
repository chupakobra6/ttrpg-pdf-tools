from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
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

import scripts.pdf_delivery as delivery_module

from scripts.pdf_delivery import (  # noqa: E402
    DELIVERY_DPI,
    DELIVERY_SUFFIX,
    DeliveryError,
    delivery_filename,
    prepare_for_apple,
    send_saved,
)
from tests._pdf_test_support import IsolatedPDFTestCase  # noqa: E402


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class AppleDeliveryTests(IsolatedPDFTestCase):
    def test_prepare_preserves_source_and_creates_image_only_pages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Пип - лист.pdf"
            with pymupdf.open() as document:
                first = document.new_page(width=603, height=774)
                first.insert_text((24, 42), "Character sheet page one")
                widget = pymupdf.Widget()
                widget.field_name = "character_name"
                widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
                widget.field_value = "Pip"
                widget.rect = pymupdf.Rect(24, 60, 180, 90)
                first.add_widget(widget)
                second = document.new_page(width=420, height=300)
                second.insert_text((24, 42), "Character sheet page two")
                document.save(source)

            original_hash = digest(source)
            result = prepare_for_apple(source)
            output = Path(result["output"])

            self.assertEqual(digest(source), original_hash)
            self.assertEqual(output.name, f"Пип_лист{DELIVERY_SUFFIX}.pdf")
            self.assertEqual(result["forms"], 0)
            self.assertEqual(result["fonts"], 0)
            self.assertEqual(result["dpi"], DELIVERY_DPI)
            with pymupdf.open(output) as delivery:
                self.assertFalse(delivery.is_form_pdf)
                self.assertEqual(delivery.page_count, 2)
                for page in delivery:
                    self.assertEqual(list(page.widgets() or ()), [])
                    self.assertEqual(list(page.annots() or ()), [])
                    self.assertEqual(page.get_fonts(full=True), [])
                    self.assertEqual(page.get_text(), "")
                    self.assertEqual(len(page.get_images(full=True)), 1)
                    image, = page.get_images()
                    self.assertEqual(page.get_image_rects(image[0]), [page.rect])

    def test_export_reads_source_from_read_only_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = root / "readonly"
            source_dir.mkdir()
            source = source_dir / "sheet.pdf"
            with pymupdf.open() as doc:
                doc.new_page(width=72, height=72)
                doc.save(source)
            source.chmod(0o444)
            source_dir.chmod(0o555)
            try:
                result = prepare_for_apple(source, root / "output")
                self.assertTrue(Path(result["output"]).is_file())
                self.assertEqual(list(source_dir.iterdir()), [source])
            finally:
                source_dir.chmod(0o755)
                source.chmod(0o644)

    def test_export_does_not_reclassify_publication_after_source_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sheet.pdf"
            with pymupdf.open() as doc:
                doc.new_page(width=72, height=72)
                doc.save(source)
            original_hash = digest(source)
            replace = os.replace
            def remove_after_publication(temporary, target):
                replace(temporary, target)
                source.unlink()
            with patch("scripts.pdf_file_state.os.replace", side_effect=remove_after_publication):
                result = prepare_for_apple(source)
            self.assertEqual(result["source_sha256"], original_hash)
            self.assertEqual(result["output_sha256"], digest(Path(result["output"])))

    def test_failed_preparation_keeps_existing_output_and_source(self) -> None:
        for failure in ("source_changed", "source_removed", "output_changed", "write", "cancel"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "sheet.pdf"
                with pymupdf.open() as doc:
                    doc.new_page(width=72, height=72).insert_text((5, 20), "First")
                    doc.save(source)
                target = Path(prepare_for_apple(source)["output"])
                old_output, old_source = target.read_bytes(), source.read_bytes()
                validate = delivery_module._validate_image_only_pdf
                def interrupt(path, dimensions, images):
                    validate(path, dimensions, images)
                    if failure == "source_changed":
                        with pymupdf.open(source) as doc:
                            doc[0].insert_text((5, 40), "External")
                            doc.saveIncr()
                    elif failure == "source_removed":
                        source.unlink()
                    elif failure == "output_changed":
                        target.write_bytes(old_output + b"\n% externally replaced copy")
                    elif failure == "cancel":
                        raise KeyboardInterrupt()
                with patch.object(delivery_module, "_validate_image_only_pdf", side_effect=interrupt):
                    if failure == "write":
                        with patch("scripts.pdf_file_state.os.replace", side_effect=OSError("full disk")):
                            with self.assertRaises(OSError):
                                prepare_for_apple(source)
                    else:
                        with self.assertRaises(KeyboardInterrupt if failure == "cancel" else DeliveryError):
                            prepare_for_apple(source)
                self.assertEqual(target.read_bytes(), old_output + (b"\n% externally replaced copy" if failure == "output_changed" else b""))
                if failure not in ("source_changed", "source_removed"):
                    self.assertEqual(source.read_bytes(), old_source)
                self.assertFalse(list(target.parent.glob("*.tmp.pdf")))

    def test_batch_refuses_shared_output_and_preserves_existing_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = [root / "form-one.pdf", root / "form one.pdf"]
            output = root / "iphone-ipad"
            output.mkdir()
            existing = output / delivery_filename(sources[0])
            existing.write_bytes(b"existing delivery")
            for source in sources:
                self._write_sheet(source)
            source_hashes = [digest(source) for source in sources]

            status, stdout, stderr = self._run_batch(sources, output)
            self.assertEqual(status, 2)
            self.assertEqual(stdout, "")
            self.assertIn("Conflicting delivery path", stderr)
            self.assertEqual([digest(source) for source in sources], source_hashes)
            self.assertEqual(existing.read_bytes(), b"existing delivery")
            self.assertEqual(list(output.iterdir()), [existing])

    def test_batch_refuses_any_output_that_is_another_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "sheet.pdf"
            second = root / delivery_filename(first)
            for source in (first, second):
                self._write_sheet(source)
            before = {path.name: digest(path) for path in (first, second)}

            status, stdout, stderr = self._run_batch([first, second], root)
            self.assertEqual(status, 2)
            self.assertEqual(stdout, "")
            self.assertIn("Input PDF", stderr)
            self.assertEqual({path.name: digest(path) for path in root.iterdir()}, before)

    def test_batch_uses_destination_case_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            left, right = root / "one" / "Form.pdf", root / "two" / "form.pdf"
            for source in (left, right):
                source.parent.mkdir()
                self._write_sheet(source)
            sentinel = root / "check-case"
            sentinel.touch()
            output = root / "release"
            status, stdout, stderr = self._run_batch([left, right], output)
            if (root / "CHECK-CASE").exists():
                self.assertEqual(status, 2)
                self.assertEqual(stdout, "")
                self.assertIn("Conflicting delivery path", stderr)
                self.assertFalse(output.exists())
            else:
                self.assertEqual(status, 0)
                self.assertEqual(len(list(output.glob("*.pdf"))), 2)
            self.assertFalse(list(root.glob(".delivery-plan-*")))

    def test_batch_keeps_copies_in_distinct_default_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sources = [root / "one" / "form-one.pdf", root / "two" / "form one.pdf"]
            for source in sources:
                source.parent.mkdir()
                self._write_sheet(source)
            status, stdout, _ = self._run_batch(sources)
            self.assertEqual(status, 0)
            outputs = [json.loads(line) for line in stdout.splitlines()]
            self.assertEqual(len(outputs), 2)
            self.assertNotEqual(outputs[0]["output"], outputs[1]["output"])
            for source, output in zip(sources, outputs, strict=True):
                target = Path(output["output"])
                self.assertEqual(target.parent, source.resolve().parent / "iphone-ipad")
                self.assertEqual(digest(target), output["output_sha256"])

    def test_batch_prepares_all_pdfs_before_sending(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "first.pdf", root / "second.pdf"
            self._write_sheet(first)
            second.write_bytes(b"not a PDF")
            with patch.object(sys, "argv", ["pdf_delivery.py", str(first), str(second), "--send-saved"]), \
                    patch.object(delivery_module, "send_saved") as send:
                with self.assertRaises(pymupdf.FileDataError):
                    delivery_module.main()
            send.assert_not_called()
            self.assertTrue((root / "iphone-ipad" / delivery_filename(first)).is_file())

    def test_batch_does_not_send_a_prepared_copy_after_its_source_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "first.pdf", root / "second.pdf"
            for source in (first, second):
                self._write_sheet(source)

            prepare = delivery_module._prepare_delivery

            def prepare_then_edit(source, target):
                result = prepare(source, target)
                if source == second.resolve():
                    with pymupdf.open(first) as document:
                        document[0].insert_text((5, 40), "Newer edit")
                        document.saveIncr()
                return result

            with patch.object(sys, "argv", ["pdf_delivery.py", str(first), str(second), "--send-saved"]), \
                    patch.object(delivery_module, "_prepare_delivery", side_effect=prepare_then_edit), \
                    patch.object(delivery_module, "send_saved") as send:
                with self.assertRaisesRegex(DeliveryError, "Source PDF changed before sending"):
                    delivery_module.main()
            send.assert_not_called()

    def test_batch_stops_at_unknown_outcome_and_preserves_verified_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "telegram-harvest"
            helper.write_text(
                f"#!{sys.executable}\n"
                """import json, sys, time
from pathlib import Path

pdf = Path(sys.argv[sys.argv.index("--file") + 1])
case = pdf.stem.removesuffix("_iPhone_iPad")
with Path(__file__).with_name("attempts").open("a") as log:
    print(pdf.name, file=log)

response = {
    "destination": "saved_messages",
    "profile": {"username": "Pheik13"},
    "message": {"message_id": 42, "attachments": [{
        "file_name": pdf.name, "mime_type": "application/pdf", "size": pdf.stat().st_size,
    }]},
    "verified": True,
}
if case == "malformed":
    print("SYNTHETIC_PRIVATE_HELPER_OUTPUT")
    sys.exit(0)
if case == "invalid_utf8":
    sys.stdout.buffer.write(b"\\xff")
    sys.exit(0)
if case == "bad_shape":
    response["profile"] = []
if case == "wrong_file":
    response["message"]["attachments"][0]["file_name"] = "other.pdf"
if case == "missing_id":
    del response["message"]["message_id"]
if case == "invalid_id":
    response["message"]["message_id"] = True
print(json.dumps(response), flush=True)
if case == "failed":
    print("SYNTHETIC_PRIVATE_HELPER_OUTPUT", file=sys.stderr)
    sys.exit(5)
if case == "stalled":
    time.sleep(30)
""",
                encoding="utf-8",
            )
            helper.chmod(0o700)
            launch = """
import functools, sys
from pathlib import Path
from scripts import pdf_delivery

pdf_delivery.send_saved = functools.partial(pdf_delivery.send_saved, helper=Path(sys.argv.pop(1)))
# Allow a cold Python startup under concurrent test load.
pdf_delivery.TELEGRAM_SEND_TIMEOUT_SECONDS = 5
raise SystemExit(pdf_delivery.main())
"""

            def run_cli(executable, *args):
                return subprocess.run(
                    self.isolated_python("-c", launch, str(executable), *map(str, args)),
                    cwd=ROOT, capture_output=True, text=True, timeout=20,
                )

            attempts = root / "attempts"
            for case in ("stalled", "failed", "malformed", "invalid_utf8", "bad_shape", "wrong_file", "missing_id", "invalid_id"):
                with self.subTest(case=case):
                    workspace = root / case
                    workspace.mkdir()
                    sources = [workspace / f"{stem}.pdf" for stem in ("first", case, "remaining")]
                    for source in sources:
                        self._write_sheet(source)
                    original_hashes = [digest(source) for source in sources]
                    attempts.write_text("", encoding="utf-8")

                    completed = run_cli(helper, *sources, "--send-saved")

                    expected_names = [delivery_filename(source) for source in sources]
                    self.assertEqual(completed.returncode, 1, completed.stderr)
                    self.assertIn(expected_names[1], completed.stderr)
                    self.assertEqual("timed out" in completed.stderr, case == "stalled")
                    self.assertIn("outcome is unknown", completed.stderr)
                    self.assertIn("Check Saved Messages before retrying", completed.stderr)
                    self.assertNotIn("Traceback", completed.stderr)
                    self.assertNotIn("SYNTHETIC_PRIVATE_HELPER_OUTPUT", completed.stderr)
                    self.assertNotIn("Версия для iPhone/iPad", completed.stderr)
                    receipt, = (json.loads(row) for row in completed.stdout.splitlines())
                    self.assertEqual(receipt["telegram"]["file_name"], expected_names[0])
                    self.assertEqual(receipt["telegram"]["message_id"], 42)
                    self.assertTrue(receipt["telegram"]["verified"])
                    self.assertEqual(attempts.read_text().splitlines(), expected_names[:2])
                    self.assertEqual([digest(source) for source in sources], original_hashes)
                    for name in expected_names:
                        self.assertTrue((workspace / "iphone-ipad" / name).is_file())

            source = root / "failed.pdf"
            self._write_sheet(source)
            caption = "SYNTHETIC_PRIVATE_CAPTION"
            completed = run_cli(helper, source, "--send-saved", "--caption", caption)
            self.assertEqual(completed.returncode, 1, completed.stderr)
            self.assertIn("outcome is unknown", completed.stderr)
            self.assertNotIn(caption, completed.stderr)
            self.assertEqual(completed.stdout, "")

            missing = root / "missing-harvest"
            unlaunchable = root / "unlaunchable-harvest"
            unlaunchable.touch()
            for executable, diagnostic in [(missing, "helper not found"), (unlaunchable, "helper could not start")]:
                with self.subTest(executable=executable):
                    completed = run_cli(executable, source, "--send-saved")
                    self.assertEqual(completed.returncode, 1, completed.stderr)
                    self.assertIn(diagnostic, completed.stderr)
                    self.assertIn(delivery_filename(source), completed.stderr)
                    self.assertNotIn("outcome is unknown", completed.stderr)
                    self.assertNotIn("Traceback", completed.stderr)
                    self.assertEqual(completed.stdout, "")

    @staticmethod
    def _run_batch(sources: list[Path], output: Path | None = None) -> tuple[int, str, str]:
        argv = ["pdf_delivery.py", *map(str, sources)]
        if output is not None:
            argv.extend(["--out-dir", str(output)])
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                status = delivery_module.main()
            except SystemExit as error:
                if not isinstance(error.code, int):
                    raise AssertionError(f"Expected a numeric exit status: {error.code!r}") from error
                status = error.code
        return status, stdout.getvalue(), stderr.getvalue()

    @staticmethod
    def _write_sheet(path: Path) -> None:
        with pymupdf.open() as document:
            document.new_page(width=72, height=72).insert_text((5, 20), path.name)
            document.save(path)

    def test_delivery_filename_is_telegram_safe_and_stable(self) -> None:
        self.assertEqual(
            delivery_filename(Path("Тилли Кнопка - лист персонажа.pdf")),
            "Тилли_Кнопка_лист_персонажа_iPhone_iPad.pdf",
        )


class TelegramDeliveryTests(unittest.TestCase):
    def test_send_saved_uses_main_self_helper_and_verifies_readback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "telegram-harvest"
            helper.touch()
            pdf = root / "Пип_iPhone_iPad.pdf"
            pdf.write_bytes(b"%PDF-test")
            response = {
                "destination": "saved_messages",
                "profile": {"username": "Pheik13"},
                "message": {
                    "message_id": 42,
                    "attachments": [
                        {
                            "file_name": pdf.name,
                            "mime_type": "application/pdf",
                            "size": pdf.stat().st_size,
                        }
                    ],
                },
                "verified": True,
            }
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(response), stderr=""
            )
            with patch("scripts.pdf_delivery.subprocess.run", return_value=completed) as run:
                payload = send_saved(pdf, "caption", helper)

            self.assertTrue(payload["verified"])
            run.assert_called_once_with(
                [
                    str(helper.resolve()),
                    "--profile",
                    "main",
                    "send-saved",
                    "--file",
                    str(pdf.resolve()),
                    "--caption",
                    "caption",
                    "--json",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=delivery_module.TELEGRAM_SEND_TIMEOUT_SECONDS,
            )

    def test_send_saved_rejects_wrong_filename(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "telegram-harvest"
            helper.touch()
            pdf = root / "Тилли_iPhone_iPad.pdf"
            pdf.write_bytes(b"%PDF-test")
            response = {
                "destination": "saved_messages",
                "profile": {"username": "Pheik13"},
                "message": {
                    "attachments": [
                        {
                            "file_name": "wrong.pdf",
                            "mime_type": "application/pdf",
                            "size": pdf.stat().st_size,
                        }
                    ]
                },
                "verified": True,
            }
            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(response), stderr=""
            )
            with patch("scripts.pdf_delivery.subprocess.run", return_value=completed):
                with self.assertRaises(DeliveryError):
                    send_saved(pdf, "caption", helper)


if __name__ == "__main__":
    unittest.main()
