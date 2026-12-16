from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import pymupdf


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.pdf_form_editor import (  # noqa: E402
    FIELD_REF_PATTERN,
    PdfFormEditor,
    normalize_text,
)
from tests._pdf_test_support import IsolatedPDFTestCase  # noqa: E402


class NormalizeTextTests(unittest.TestCase):
    def test_normalize_text_rewrites_problem_glyphs_to_pdf_safe_ascii(self) -> None:
        self.assertEqual(
            normalize_text("• “умно” — и\r\nбез сюрпризов"),
            '- "умно" - и\nбез сюрпризов',
        )


class GenericTtrpgFormTests(IsolatedPDFTestCase):
    def test_autosize_rejects_widget_without_geometry(self) -> None:
        from tests.test_pdf_file_state import make_pdf
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sheet.pdf"
            make_pdf(source)
            editor = PdfFormEditor(source)
            self.addCleanup(editor.close)
            with self.assertRaisesRegex(ValueError, "Name"):
                editor.compute_font_size(pymupdf.Widget(), "Label", "Name")

    def test_autosize_persists_font_and_appearance_without_widget_da(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sheet.pdf"
            value = "oversized label expected to shrink"
            with pymupdf.open() as document:
                page = document.new_page()
                widget = pymupdf.Widget()
                widget.field_name = "label"
                widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
                widget.field_value = value
                widget.text_font = "Cour"
                widget.text_fontsize = 32
                widget.text_color = [0.1, 0.2, 0.3]
                widget.rect = pymupdf.Rect(20, 20, 204, 36)
                page.add_widget(widget)
                document.save(source)

            editor = PdfFormEditor(source)
            try:
                self.assertGreater(editor.autosize_text_fields(), 0)
                editor.save()
            finally:
                editor.close()

            with pymupdf.open(source) as saved:
                page = saved[0]
                widget = page.first_widget
                self.assertEqual(value, widget.field_value)
                self.assertEqual("Cour", widget.text_font)
                self.assertEqual([0.1, 0.2, 0.3], widget.text_color)
                self.assertLess(widget.text_fontsize, 32)
                self.assertEqual(value, page.get_text().strip())

    def test_remaster_updates_visible_widgets_and_canonical_parent(self) -> None:
        template = ROOT / "templates/pathfinder-2e/RM_CharacterSheet_Fillable.pdf"
        original = template.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "pathfinder.pdf"
            target.write_bytes(original)
            editor = PdfFormEditor(target)
            try:
                self.assertEqual(editor.template_profile, "pathfinder-2e-remaster-ru")
                editor.set_text("raw:att_cha", "15")
                editor.autosize_text_fields()
                editor.save()
            finally:
                editor.close()
            with pymupdf.open(target) as document:
                pages = list(document)
                widgets = [widget for page in pages for widget in page.widgets() if widget.field_name == "att_cha"]
                self.assertEqual([widget.field_value for widget in widgets], ["15"] * 5)
                for widget in widgets:
                    parent = int(document.xref_get_key(widget.xref, "Parent")[1].split()[0])
                    kids = document.xref_get_key(parent, "Kids")[1]
                    self.assertIn(str(widget.xref), FIELD_REF_PATTERN.findall(kids))
                    self.assertEqual(document.xref_get_key(parent, "V"), ("string", "15"))
        self.assertEqual(template.read_bytes(), original)

    def test_single_digit_field_keeps_large_font_and_enforces_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "digits.pdf"
            with pymupdf.open() as document:
                page = document.new_page()
                widget = pymupdf.Widget()
                widget.field_name = "score.tens"
                widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
                widget.rect = pymupdf.Rect(20, 30, 45, 59)
                widget.text_maxlen = 1
                widget.field_value = "2"
                widget.text_fontsize = 30
                page.add_widget(widget)
                document.save(source)
            editor = PdfFormEditor(source)
            try:
                editor.set_text("score.tens", "3")
                with self.assertRaisesRegex(ValueError, "длину поля"):
                    editor.set_text("score.tens", "35")
                editor.autosize_text_fields("filled")
                editor.save()
            finally:
                editor.close()
            with pymupdf.open(source) as saved:
                page = saved[0]
                widget = next(page.widgets())
                self.assertEqual(widget.field_value, "3")
                self.assertEqual(widget.text_maxlen, 1)
                self.assertGreater(widget.text_fontsize, 20)
                self.assertIn("3", page.get_text())

    def test_other_system_form_roundtrips_without_dnd_skill_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "other-system.pdf"
            with pymupdf.open() as document:
                page = document.new_page(width=300, height=420)
                for name, kind, rect in (
                    ("Performance", pymupdf.PDF_WIDGET_TYPE_TEXT, pymupdf.Rect(20, 30, 180, 55)),
                    ("trained", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.Rect(20, 70, 35, 85)),
                ):
                    widget = pymupdf.Widget()
                    widget.field_name, widget.field_type, widget.rect = name, kind, rect
                    page.add_widget(widget)
                document.save(source)
            editor = PdfFormEditor(source)
            try:
                self.assertIsNone(editor.template_profile)
                editor.set_text("Performance", "Other system")
                editor.set_checkbox("trained", True)
                editor.autosize_text_fields("filled")
                editor.save()
            finally:
                editor.close()
            saved = PdfFormEditor(source)
            try:
                self.assertIsNone(saved.template_profile)
                self.assertEqual(saved.field_value("Performance"), "Other system")
                self.assertTrue(saved.checkbox_checked("trained"))
                self.assertEqual(tuple(saved.pages[0].rect), (0, 0, 300, 420))
                self.assertEqual({field.name for field in saved.list_fields()}, {"Performance", "trained"})
                for ref in saved.widgets_by_name["Performance"]:
                    self.assertEqual(saved.doc.xref_get_key(ref.xref, "V"), ("string", "Other system"))
            finally:
                saved.close()


class LocalizedDndTemplateTests(unittest.TestCase):
    def test_list_fields_preserves_raw_skill_values_for_visual_editor(self) -> None:
        editor = PdfFormEditor(ROOT / "templates" / "dnd-5e-2014" / "DnD_5E_CharacterSheet_Form_Fillable_ru.pdf")
        self.addCleanup(editor.close)
        editor.set_text("raw:Performance", "+7")
        editor.set_text("raw:History ", "+2")

        values = {field.name: field.value for field in editor.list_fields()}
        self.assertEqual(values["Performance"], "+7")
        self.assertEqual(values["History "], "+2")

    def test_dnd5e_2014_ru_profile_maps_logical_skill_rows_and_checkboxes(self) -> None:
        editor = PdfFormEditor(ROOT / "templates" / "dnd-5e-2014" / "DnD_5E_CharacterSheet_Form_Fillable_ru.pdf")
        self.addCleanup(editor.close)

        self.assertEqual(editor.template_profile, "dnd5e_2014_ru_localized")

        editor.set_skill_values({"Performance": "+2"})
        self.assertEqual(editor.field_value("Performance"), "+2")
        self.assertEqual(editor.field_value("raw:History "), "+2")

        editor.set_skill_proficiencies({"Performance": True})
        self.assertTrue(editor.checkbox_checked("skill_prof:Performance"))
        self.assertTrue(editor.checkbox_checked("raw:Check Box 28"))

    def test_raw_prefix_bypasses_dnd5e_2014_logical_skill_remap(self) -> None:
        editor = PdfFormEditor(ROOT / "templates" / "dnd-5e-2014" / "DnD_5E_CharacterSheet_Form_Fillable_ru.pdf")
        self.addCleanup(editor.close)

        editor.set_text("raw:Performance", "+7")
        self.assertEqual(editor.field_value("raw:Performance"), "+7")
        self.assertEqual(editor.field_value("Performance"), "")

    def test_dnd2024_ru_profile_maps_logical_skill_rows_and_checkboxes(self) -> None:
        editor = PdfFormEditor(ROOT / "templates" / "dnd-5e-2024" / "DnD_2024_Character-Sheet-Fillable-RUS.pdf")
        self.addCleanup(editor.close)

        self.assertEqual(editor.template_profile, "dnd2024_ru_anonymous_fields")

        editor.set_skill_values({"Persuasion": "+4"})
        self.assertEqual(editor.field_value("Persuasion"), "+4")
        self.assertEqual(editor.field_value("raw:text_77nads"), "+4")

        editor.set_skill_proficiencies({"Persuasion": True})
        self.assertTrue(editor.checkbox_checked("skill_prof:Persuasion"))
        self.assertTrue(editor.checkbox_checked("raw:checkbox_255ltdr"))

    def test_dnd5e_2014_ru_exposes_expected_image_button_fields(self) -> None:
        editor = PdfFormEditor(ROOT / "templates" / "dnd-5e-2014" / "DnD_5E_CharacterSheet_Form_Fillable_ru.pdf")
        self.addCleanup(editor.close)

        self.assertEqual(
            editor.button_field_names(),
            ["CHARACTER IMAGE", "Faction Symbol Image"],
        )
        self.assertEqual(editor.default_image_field_name(), "CHARACTER IMAGE")

    def test_dnd2024_ru_exposes_no_image_button_fields(self) -> None:
        editor = PdfFormEditor(ROOT / "templates" / "dnd-5e-2024" / "DnD_2024_Character-Sheet-Fillable-RUS.pdf")
        self.addCleanup(editor.close)

        self.assertEqual(editor.button_field_names(), [])
        self.assertIsNone(editor.default_image_field_name())


if __name__ == "__main__":
    unittest.main()
