#!/usr/bin/env python3
from __future__ import annotations

import argparse
import time
from collections.abc import Callable
from pathlib import Path

if __package__:
    from .pdf_form_editor import PdfFormEditor
else:
    from pdf_form_editor import PdfFormEditor


def run_once(input_pdf: Path, autosize_mode: str, output_pdf: Path | None = None) -> int:
    editor = PdfFormEditor(input_pdf)
    try:
        updated = editor.autosize_text_fields(autosize_mode)
        if updated > 0 or output_pdf is not None:
            editor.save(output_pdf)
        return updated
    finally:
        editor.close()


def file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def wait_until_file_stable(
    path: Path,
    poll_interval: float,
    checks: int = 2,
) -> tuple[int, int, int] | None:
    initial = file_signature(path)
    if initial is None:
        return None
    for _ in range(checks):
        time.sleep(poll_interval)
        if file_signature(path) != initial:
            return None
    return initial


def pdf_files_in_dir(directory: Path) -> list[Path]:
    return sorted(path for path in directory.iterdir() if path.is_file() and path.suffix.lower() == ".pdf")


def build_output_path(input_pdf: Path, output_dir: Path | None) -> Path | None:
    if output_dir is None:
        return None
    target = output_dir / input_pdf.name
    if target.is_symlink():
        raise ValueError(f"The output PDF must not be a symbolic link: {target}")
    if target.resolve() == input_pdf.resolve():
        raise ValueError(f"--out-dir must differ from the source PDF's directory: {input_pdf}")
    return target


def watch_saves(
    watch_path: Path,
    source_paths: Callable[[], list[Path]],
    autosize_mode: str,
    watch_interval: float,
    output_dir: Path | None,
) -> int:
    signatures = {path: file_signature(path) for path in source_paths()}
    output_note = f" Output dir: {output_dir}." if output_dir is not None else " In-place mode."
    print(
        f"Watching {watch_path} for PDF saves. Autosize mode: {autosize_mode}. "
        f"Only font sizes will change.{output_note} Press Ctrl+C to stop."
    )
    try:
        while True:
            time.sleep(watch_interval)
            current_paths = source_paths()
            for removed_path in signatures.keys() - set(current_paths):
                del signatures[removed_path]

            for path in current_paths:
                current_signature = file_signature(path)
                if current_signature is None or signatures.get(path) == current_signature:
                    continue
                stable_signature = wait_until_file_stable(path, max(0.1, watch_interval / 2))
                if stable_signature is None:
                    signatures.pop(path, None)
                    continue
                signatures[path] = stable_signature
                try:
                    output_pdf = build_output_path(path, output_dir)
                    updated = run_once(path, autosize_mode, output_pdf)
                    if updated and output_pdf is None:
                        # Ignore the in-place write performed by the watcher itself.
                        signatures[path] = file_signature(path)
                    print(
                        f"Autosized {path.name} at {time.strftime('%H:%M:%S')} "
                        f"({updated} fields, source change {stable_signature}"
                        f"{'' if output_pdf is None else f', output {output_pdf}'})."
                    )
                except Exception as exc:
                    print(f"Autosize failed for {path.name} at {time.strftime('%H:%M:%S')}: {exc}")
    except KeyboardInterrupt:
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Autosize fillable PDF text fields only. "
            "This tool never changes field values or checkboxes."
        )
    )
    parser.add_argument("input_pdf", nargs="?", type=Path)
    parser.add_argument(
        "--autosize",
        choices=("none", "filled", "all"),
        default="filled",
        help="How to autosize text fields. Default: filled.",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Watch the input PDF and autosize it again after each real file save.",
    )
    parser.add_argument(
        "--watch-dir",
        type=Path,
        help="Watch PDFs in a directory and write copies to .autosized or --out-dir.",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=0.75,
        help="Polling interval in seconds for watch mode.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        help="Write autosized PDFs to this directory instead of modifying the source file.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.watch_dir is not None:
        if args.input_pdf is not None or args.watch:
            parser.error("--watch-dir cannot be combined with INPUT_PDF or --watch.")
        watch_dir = args.watch_dir
        if not watch_dir.exists() or not watch_dir.is_dir():
            parser.error(f"Watch directory does not exist: {watch_dir}")
        output_dir = args.out_dir or (watch_dir / ".autosized")
        if output_dir.resolve() == watch_dir.resolve():
            parser.error("--out-dir must differ from the watched directory")
        output_dir.mkdir(parents=True, exist_ok=True)
        return watch_saves(watch_dir, lambda: pdf_files_in_dir(watch_dir), args.autosize, args.watch_interval, output_dir)

    if args.input_pdf is None:
        parser.error("INPUT_PDF is required unless --watch-dir is used.")

    input_pdf = args.input_pdf
    try:
        output_pdf = build_output_path(input_pdf, args.out_dir)
    except ValueError as exc:
        parser.error(str(exc))
    if args.watch:
        if file_signature(input_pdf) is None:
            parser.error(f"Input PDF does not exist: {input_pdf}")
        return watch_saves(input_pdf, lambda: [input_pdf], args.autosize, args.watch_interval, args.out_dir)

    updated = run_once(input_pdf, args.autosize, output_pdf)
    if output_pdf is not None:
        print(f"Autosized {input_pdf.name}: {updated} fields updated. Output: {output_pdf}")
    else:
        print(f"Autosized {input_pdf.name}: {updated} fields updated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
