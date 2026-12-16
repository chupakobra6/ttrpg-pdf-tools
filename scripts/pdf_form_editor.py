#!/usr/bin/env python3
from __future__ import annotations

import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pymupdf

if __package__:
    from .pdf_file_state import FileConflict, file_version, publish, read_snapshot
    from .template_profiles import PROJECT_ROOT, FormProfile, detect_profile, load_profiles
else:
    from pdf_file_state import FileConflict, file_version, publish, read_snapshot
    from template_profiles import PROJECT_ROOT, FormProfile, detect_profile, load_profiles

MIN_FONT_SIZE = 4.0
MAX_FONT_SIZE = 36.0
MULTILINE_HEIGHT_THRESHOLD = 28.0
MULTILINE_MAX_FONT_SIZE = 12.0
CONSERVATIVE_MULTILINE_MAX_FONT_SIZE = 11.0
DEFAULT_DA = "0 g /Helv 10 Tf"
COMPACT_ROW_Y_TOLERANCE = 1.0
SINGLELINE_MIN_WIDTH_PADDING = 2.0
SINGLELINE_MAX_WIDTH_PADDING = 8.0
SINGLELINE_HEIGHT_PADDING = 2.0
MULTILINE_WIDTH_PADDING = 2.0
MULTILINE_HEIGHT_PADDING = 2.0
CONSERVATIVE_MULTILINE_WIDTH_PADDING = 4.0
CONSERVATIVE_MULTILINE_HEIGHT_PADDING = 4.0
SINGLELINE_HEIGHT_FACTOR = 0.92
EXPLICIT_MULTILINE_LINE_HEIGHT = 1.10
WRAPPED_MULTILINE_LINE_HEIGHT = 1.08
CONSERVATIVE_EXPLICIT_MULTILINE_LINE_HEIGHT = 1.18
CONSERVATIVE_WRAPPED_MULTILINE_LINE_HEIGHT = 1.14
FIELD_REF_PATTERN = re.compile(r"(\d+)\s+0\s+R")
WIDGET_KIDS_PATTERN = re.compile(r"\[\s*(?:\d+\s+0\s+R\s*)*\]")
WIDGET_RECT_TOLERANCE = 0.0001
EDITABLE_FIELD_TYPES = frozenset({"Text", "CheckBox", "ComboBox", "Button"})
DA_PATTERN = re.compile(
    r"^(?P<prefix>.*?)(?P<font>/\S+)\s+(?P<size>[0-9]+(?:\.[0-9]+)?)\s+Tf(?P<suffix>.*)$"
)
UNSUPPORTED_PDF_GLYPH_MAP = str.maketrans({
    "—": "-",
    "–": "-",
    "‑": "-",
    "‒": "-",
    "−": "-",
    "•": "-",
    "·": "-",
    "●": "-",
    "«": "\"",
    "»": "\"",
    "“": "\"",
    "”": "\"",
    "„": "\"",
    "‟": "\"",
    "’": "'",
    "‘": "'",
    "‚": "'",
    "‛": "'",
})

RAW_FIELD_PREFIX = "raw:"
SKILL_PROFICIENCY_PREFIX = "skill_prof:"


def normalize_text(value: str | None) -> str:
    return (
        str(value or "")
        .translate(UNSUPPORTED_PDF_GLYPH_MAP)
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def build_font(font_name: str | None) -> pymupdf.Font:
    candidates = [font_name, font_name.lower() if font_name else None, "helv"]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            return pymupdf.Font(candidate)
        except Exception:
            continue
    return pymupdf.Font("Helvetica")


def wrap_paragraph(paragraph: str, font: pymupdf.Font, size: float, width: float) -> list[str]:
    if not paragraph:
        return [""]

    words = paragraph.split()
    if not words:
        return [""]

    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if font.text_length(candidate, size) <= width:
            current = candidate
            continue
        lines.append(current)
        current = word
    lines.append(current)
    return lines


def wrapped_lines(text: str, font: pymupdf.Font, size: float, width: float) -> list[str]:
    lines: list[str] = []
    for paragraph in normalize_text(text).split("\n"):
        lines.extend(wrap_paragraph(paragraph, font, size, width))
    return lines or [""]


def fits_single_line(
    text: str,
    font: pymupdf.Font,
    size: float,
    width: float,
    height: float,
) -> bool:
    return font.text_length(text, size) <= width and size <= height * SINGLELINE_HEIGHT_FACTOR


def singleline_width_padding(rect: pymupdf.Rect) -> float:
    return min(SINGLELINE_MAX_WIDTH_PADDING, max(SINGLELINE_MIN_WIDTH_PADDING, rect.width * 0.08))


def fits_multiline(
    text: str,
    font: pymupdf.Font,
    size: float,
    width: float,
    height: float,
    *,
    explicit_line_height: float = EXPLICIT_MULTILINE_LINE_HEIGHT,
    wrapped_line_height: float = WRAPPED_MULTILINE_LINE_HEIGHT,
) -> bool:
    normalized = normalize_text(text)
    raw_lines = normalized.split("\n")
    explicit_linebreaks = "\n" in normalized

    if explicit_linebreaks:
        for raw_line in raw_lines:
            if font.text_length(raw_line, size) > width:
                return False
        line_count = max(1, len(raw_lines))
        return line_count * size * explicit_line_height <= height

    for raw_line in raw_lines:
        for word in raw_line.split():
            if font.text_length(word, size) > width:
                return False

    lines = wrapped_lines(text, font, size, width)
    if any(font.text_length(line, size) > width for line in lines):
        return False
    return len(lines) * size * wrapped_line_height <= height


def format_font_size(size: float) -> str:
    return f"{size:.1f}".rstrip("0").rstrip(".")


def build_da(existing_da: str, size: float) -> str:
    da = (existing_da or "").strip()
    match = DA_PATTERN.match(da)
    if not match:
        return DEFAULT_DA.replace("10", format_font_size(size), 1)

    parts: list[str] = []
    prefix = match.group("prefix").strip()
    suffix = match.group("suffix").strip()
    if prefix:
        parts.append(prefix)
    parts.append(match.group("font"))
    parts.append(format_font_size(size))
    parts.append("Tf")
    if suffix:
        parts.append(suffix)
    return " ".join(parts)


def image_rect_fit(container: pymupdf.Rect, image_width: float, image_height: float) -> pymupdf.Rect:
    if image_width <= 0 or image_height <= 0:
        return pymupdf.Rect(container)
    container_width = max(1.0, container.width)
    container_height = max(1.0, container.height)
    scale = min(container_width / image_width, container_height / image_height)
    draw_width = image_width * scale
    draw_height = image_height * scale
    x0 = container.x0 + (container_width - draw_width) / 2
    y0 = container.y0 + (container_height - draw_height) / 2
    return pymupdf.Rect(x0, y0, x0 + draw_width, y0 + draw_height)


def image_dimensions(image_bytes: bytes) -> tuple[float, float] | None:
    try:
        image_doc = pymupdf.open(stream=image_bytes)
    except Exception:
        return None
    try:
        if len(image_doc) < 1:
            return None
        rect = image_doc[0].rect
        if rect.width <= 0 or rect.height <= 0:
            return None
        return (rect.width, rect.height)
    finally:
        image_doc.close()


@dataclass
class WidgetRef:
    name: str
    widget: pymupdf.Widget
    xref: int
    field_type: str
    page_number: int
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class FieldInfo:
    name: str
    field_type: str
    value: str
    checked: bool
    font_size: float
    page_number: int
    x0: float
    y0: float
    x1: float
    y1: float
    readonly: bool = False
    choices: tuple[str, ...] = ()
    max_length: int = 0
    single_line: bool = False


def editable_field_types(fields: Iterable[tuple[str, str, bool]]) -> dict[str, str]:
    types: dict[str, str] = {}
    blocked: set[str] = set()
    for name, field_type, readonly in fields:
        previous_type = types.setdefault(name, field_type)
        if readonly or previous_type != field_type:
            blocked.add(name)
    return {
        name: field_type for name, field_type in types.items()
        if name and name not in blocked and field_type in EDITABLE_FIELD_TYPES
    }


class PdfFormEditor:
    def __init__(self, path: Path | str, profile: FormProfile | None = None, *, profile_root: Path = PROJECT_ROOT):
        self.path = Path(path).resolve()
        snapshot = read_snapshot(self.path)
        self.source_version = snapshot.version
        self.doc = pymupdf.open(stream=snapshot.data, filetype="pdf")
        self.pages = [self.doc.load_page(i) for i in range(len(self.doc))]
        self.widgets_by_name: dict[str, list[WidgetRef]] = defaultdict(list)
        self.field_xrefs_by_name: dict[str, list[int]] = defaultdict(list)
        self._index_fields()
        fields = {name: refs[0].field_type for name, refs in self.widgets_by_name.items()}
        try:
            self.profile = profile or detect_profile(fields, self.pages[0].get_text("text") if self.pages else "", load_profiles(profile_root))
            if self.profile:
                self.profile.validate_fields(fields)
            self.template_profile = self.profile.id if self.profile else None
            if self.profile and self.profile.repair_widget_kids:
                self._repair_widget_kids()
        except Exception:
            self.close()
            raise
        self._set_need_appearances()

    def close(self) -> None:
        self.pages.clear()
        self.doc.close()

    def save(self, output_path: Path | str | None = None) -> None:
        target_path = Path(output_path).resolve() if output_path is not None else self.path
        target_path.parent.mkdir(parents=True, exist_ok=True)
        expected = {self.path: self.source_version}
        if target_path != self.path:
            expected[target_path] = file_version(target_path)
        self.sync_structural_fields_from_widgets()
        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".tmp_edit_{target_path.stem}_", suffix=".pdf", dir=target_path.parent,
        )
        os.close(temp_fd)
        temp_path = Path(temp_name)
        try:
            self.doc.save(temp_path, garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
            with pymupdf.open(temp_path) as saved:
                for page in saved:
                    list(page.widgets() or ())
            # The in-memory document remains available to the caller after conflict.
            published_version = publish(temp_path, target_path, expected)
            if target_path == self.path:
                self.source_version = published_version
        finally:
            temp_path.unlink(missing_ok=True)

    def _index_fields(self) -> None:
        self.widgets_by_name.clear()
        self.field_xrefs_by_name.clear()

        for page in self.pages:
            widget = page.first_widget
            while widget:
                name = widget.field_name or ""
                if name:
                    self.widgets_by_name[name].append(
                        WidgetRef(
                            name=name,
                            widget=widget,
                            xref=widget.xref,
                            field_type=widget.field_type_string,
                            page_number=page.number,
                            x0=widget.rect.x0,
                            y0=widget.rect.y0,
                            x1=widget.rect.x1,
                            y1=widget.rect.y1,
                        )
                    )
                widget = widget.next

        acro_xref = self._acroform_xref()
        if acro_xref is None:
            return
        fields_type, fields_value = self.doc.xref_get_key(acro_xref, "Fields")
        if fields_type != "array":
            return

        for match in FIELD_REF_PATTERN.findall(fields_value):
            xref = int(match)
            name_type, name_value = self.doc.xref_get_key(xref, "T")
            if name_type != "string" or not name_value:
                continue
            self.field_xrefs_by_name[name_value].append(xref)

    def _acroform_xref(self) -> int | None:
        catalog_xref = self.doc.pdf_catalog()
        acro_type, acro_value = self.doc.xref_get_key(catalog_xref, "AcroForm")
        if acro_type != "xref":
            return None
        return int(acro_value.split()[0])

    def _widget_pdf_rect(self, xref: int) -> tuple[float, ...]:
        kind, value = self.doc.xref_get_key(xref, "Rect")
        if kind != "array":
            return ()
        try:
            coordinates = tuple(float(n) for n in value[1:-1].split())
        except ValueError:
            return ()
        return coordinates if len(coordinates) == 4 else ()

    def _repair_widget_kids(self) -> None:
        # Some imported forms list copies of page widgets in /Kids.
        # Replace only a complete, unambiguous set for an existing terminal field.
        children: dict[int, list[int]] = {}
        owners: dict[int, set[int]] = defaultdict(set)
        for parent in {xref for refs in self.field_xrefs_by_name.values() for xref in refs}:
            kind, value = self.doc.xref_get_key(parent, "Kids")
            if kind == "array" and WIDGET_KIDS_PATTERN.fullmatch(value):
                children[parent] = [int(xref) for xref in FIELD_REF_PATTERN.findall(value)]
                for child in children[parent]:
                    owners[child].add(parent)

        visible: dict[int, set[int]] = defaultdict(set)
        for refs in self.widgets_by_name.values():
            for ref in refs:
                kind, value = self.doc.xref_get_key(ref.xref, "Parent")
                if kind == "xref" and (match := FIELD_REF_PATTERN.fullmatch(value)):
                    visible[int(match[1])].add(ref.xref)
        page_annots = {xref for page in self.pages for xref, _, _ in page.annot_xrefs()}

        for parent, kids in children.items():
            named_parent = ("xref", f"{parent} 0 R")
            on_page = visible[parent]
            missing = on_page.difference(kids)
            if not missing:
                continue
            phantom = [child for child in kids if child not in on_page]
            if len(phantom) != len(missing) or any(owners[xref] for xref in missing):
                continue
            if any(child in page_annots or owners[child] != {parent}
                   or self.doc.xref_get_key(child, "Subtype") != ("name", "/Widget")
                   or self.doc.xref_get_key(child, "Parent") != named_parent for child in phantom):
                continue
            rectangles = {xref: self._widget_pdf_rect(xref) for xref in missing}
            replacements = {}
            for child in phantom:
                rect = self._widget_pdf_rect(child)
                candidates = [xref for xref, target in rectangles.items()
                              if rect and target and all(abs(a - b) <= WIDGET_RECT_TOLERANCE for a, b in zip(rect, target))]
                if len(candidates) != 1:
                    break
                replacements[child] = candidates[0]
            if len(replacements) == len(phantom) and set(replacements.values()) == missing:
                joined = " ".join(f"{replacements.get(child, child)} 0 R" for child in kids)
                self.doc.xref_set_key(parent, "Kids", f"[{joined}]")

    def _set_need_appearances(self) -> None:
        acro_xref = self._acroform_xref()
        if acro_xref is None:
            return
        self.doc.xref_set_key(acro_xref, "NeedAppearances", "true")

    def _raw_field_name(self, field_name: str) -> str:
        if field_name.startswith(RAW_FIELD_PREFIX):
            return field_name[len(RAW_FIELD_PREFIX):]
        return field_name

    def _normalize_skill_name(self, skill_name: str) -> str:
        return skill_name.rstrip()

    def _resolve_text_field_name(self, field_name: str) -> str:
        raw_field_name = self._raw_field_name(field_name)
        if field_name.startswith(RAW_FIELD_PREFIX):
            return raw_field_name
        skill_map = self.profile.text_fields if self.profile else {}
        if skill_map:
            mapped = skill_map.get(raw_field_name)
            if mapped:
                return mapped
        return raw_field_name

    def _resolve_checkbox_field_name(self, field_name: str) -> str:
        raw_field_name = self._raw_field_name(field_name)
        if field_name.startswith(RAW_FIELD_PREFIX):
            return raw_field_name
        checkbox_map = self.profile.checkbox_fields if self.profile else {}
        return checkbox_map.get(raw_field_name, checkbox_map.get(raw_field_name.rstrip(), raw_field_name))

    def _all_xrefs(self, field_name: str) -> list[int]:
        xrefs = {ref.xref for ref in self.widgets_by_name.get(field_name, [])}
        xrefs.update(self.field_xrefs_by_name.get(field_name, []))
        return sorted(xrefs)

    def _editable_xrefs_for_widget(self, ref: WidgetRef) -> list[int]:
        widget_xrefs = {widget_ref.xref for widget_ref in self.widgets_by_name.get(ref.name, [])}
        if len(widget_xrefs) > 1:
            return [ref.xref]
        return self._all_xrefs(ref.name)

    def _pdf_text_literal(self, value: str) -> str:
        if value == "":
            return "()"
        return pymupdf.get_pdf_str(value)

    def _set_text_xref(self, xref: int, value: str) -> None:
        literal = self._pdf_text_literal(value)
        self.doc.xref_set_key(xref, "V", literal)
        self.doc.xref_set_key(xref, "DV", literal)

    def _set_checkbox_xref(self, xref: int, state: str) -> None:
        target = "/Off" if state == "Off" else f"/{state.lstrip('/')}"
        self.doc.xref_set_key(xref, "V", target)
        self.doc.xref_set_key(xref, "AS", target)
        self.doc.xref_set_key(xref, "DV", target)

    def sync_structural_fields_from_widgets(self) -> int:
        self._set_need_appearances()
        updated = 0
        for field_name, refs in self.widgets_by_name.items():
            widget_ref = refs[0]
            if any(ref.widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY for ref in refs):
                continue
            if widget_ref.field_type in ("Text", "ComboBox"):
                value = str(widget_ref.widget.field_value or "")
                if widget_ref.field_type == "Text":
                    value = normalize_text(value)
                for xref in self.field_xrefs_by_name.get(field_name, []):
                    self._set_text_xref(xref, value)
                    updated += 1
            elif widget_ref.field_type == "CheckBox":
                value = str(widget_ref.widget.field_value or "")
                state = value if value not in ("", "Off") else "Off"
                for xref in self.field_xrefs_by_name.get(field_name, []):
                    self._set_checkbox_xref(xref, state)
                    updated += 1
        return updated

    def checkbox_on_state(self, field_name: str) -> str | None:
        for ref in self.widgets_by_name.get(field_name, []):
            if ref.field_type == "CheckBox":
                return ref.widget.on_state()

        for xref in self._all_xrefs(field_name):
            ap_type, ap_value = self.doc.xref_get_key(xref, "AP")
            if ap_type != "xref":
                continue
            ap_xref = int(ap_value.split()[0])
            ap_text = self.doc.xref_object(ap_xref, compressed=False)
            matches = re.findall(r"/([A-Za-z0-9_]+)\s+\d+\s+0\s+R", ap_text)
            for match in matches:
                if match != "Off":
                    return match
        return None

    def _should_use_conservative_multiline_layout(
        self,
        font: pymupdf.Font,
        text: str,
        width: float,
        height: float,
    ) -> bool:
        normalized = normalize_text(text)
        word_count = len([word for word in normalized.replace("\n", " ").split(" ") if word])
        if "\n" in normalized:
            return True
        if len(normalized) >= 48 or word_count >= 7:
            return True
        nominal_size = min(11.0, MULTILINE_MAX_FONT_SIZE)
        return not fits_multiline(normalized, font, nominal_size, width, height)

    def _writable_refs(self, field_name: str, field_type: str) -> list[WidgetRef]:
        refs = self.widgets_by_name.get(field_name, [])
        if not refs:
            raise KeyError(f"Поле не найдено: {field_name}")
        if any(ref.field_type != field_type for ref in refs):
            raise ValueError(f"Поле {field_name} должно иметь тип {field_type}")
        if any(ref.widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY for ref in refs):
            raise ValueError(f"Поле доступно только для чтения: {field_name}")
        return refs

    def set_text(self, field_name: str, value: str) -> None:
        field_name = self._resolve_text_field_name(field_name)
        refs = self._writable_refs(field_name, "Text")
        text = normalize_text(value)
        if any(ref.widget.text_maxlen and len(text) > ref.widget.text_maxlen for ref in refs):
            raise ValueError(f"Текст превышает длину поля: {field_name}")
        for ref in refs:
            ref.widget.field_value = text
            ref.widget.update()

        for xref in self._all_xrefs(field_name):
            self._set_text_xref(xref, text)

    def set_choice(self, field_name: str, value: str) -> None:
        field_name = self._raw_field_name(field_name)
        refs = self._writable_refs(field_name, "ComboBox")
        # PDF choices are exact values: do not normalize punctuation in them.
        if value and any(value not in (ref.widget.choice_values or ()) for ref in refs):
            raise ValueError(f"Недопустимый вариант поля {field_name}: {value}")
        for ref in refs:
            ref.widget.field_value = value
            ref.widget.update()
        for xref in self._all_xrefs(field_name):
            self._set_text_xref(xref, value)

    def set_checkbox(self, field_name: str, checked: bool) -> None:
        field_name = self._resolve_checkbox_field_name(field_name)
        refs = self._writable_refs(field_name, "CheckBox")
        on_state = self.checkbox_on_state(field_name)
        target = on_state if checked and on_state else "Off"

        for ref in refs:
            ref.widget.field_value = target
            ref.widget.update()

        for xref in self._all_xrefs(field_name):
            self._set_checkbox_xref(xref, target)

    def set_text_values(self, values: dict[str, str]) -> None:
        for field_name, value in values.items():
            self.set_text(field_name, value)

    def set_checkbox_values(self, values: dict[str, bool]) -> None:
        for field_name, checked in values.items():
            self.set_checkbox(field_name, checked)

    def set_skill_values(self, values: dict[str, str]) -> None:
        for skill_name, value in values.items():
            self.set_text(skill_name, value)

    def set_skill_proficiencies(self, values: dict[str, bool]) -> None:
        for skill_name, checked in values.items():
            self.set_checkbox(f"{SKILL_PROFICIENCY_PREFIX}{skill_name}", checked)

    def editable_field_types(self) -> dict[str, str]:
        return editable_field_types(
            (name, ref.field_type, bool(ref.widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY))
            for name, refs in self.widgets_by_name.items() for ref in refs
        )

    def button_field_names(self) -> list[str]:
        return sorted(name for name, field_type in self.editable_field_types().items() if field_type == "Button")

    def default_image_field_name(self) -> str | None:
        button_names = self.button_field_names()
        if not button_names:
            return None
        for candidate in self.profile.image_fields if self.profile else ():
            if candidate in button_names:
                return candidate
        return button_names[0]

    def set_portrait_image(
        self,
        image_bytes: bytes,
        field_name: str | None = None,
        inset: float = 2.0,
    ) -> None:
        target_field_name = field_name or self.default_image_field_name()
        if not target_field_name:
            raise KeyError("No image button field found in PDF form")

        refs = self._writable_refs(target_field_name, "Button")

        ref = refs[0]
        page = self.pages[ref.page_number]
        rect = pymupdf.Rect(ref.x0, ref.y0, ref.x1, ref.y1)
        target = pymupdf.Rect(
            rect.x0 + inset,
            rect.y0 + inset,
            rect.x1 - inset,
            rect.y1 - inset,
        )
        draw_rect = pymupdf.Rect(target)
        dims = image_dimensions(image_bytes)
        if dims is not None:
            draw_rect = image_rect_fit(target, dims[0], dims[1])
        page.draw_rect(target, color=(1, 1, 1), fill=(1, 1, 1), overlay=True)
        page.insert_image(draw_rect, stream=image_bytes, keep_proportion=False, overlay=True)
        for widget_ref in refs:
            widget = widget_ref.widget
            widget.border_color = None
            widget.fill_color = None
            try:
                widget.border_width = 0
            except Exception:
                pass
            try:
                widget.button_caption = ""
            except Exception:
                pass
            try:
                widget.update()
            except Exception:
                pass
            self.doc.xref_set_key(widget_ref.xref, "Border", "[0 0 0]")

        mk_type, mk_value = self.doc.xref_get_key(ref.xref, "MK")
        if mk_type == "xref":
            mk_xref = int(mk_value.split()[0])
            self.doc.xref_set_key(mk_xref, "BG", "[]")
            self.doc.xref_set_key(mk_xref, "BC", "[]")
        for widget_ref in refs:
            try:
                widget_ref.widget.update()
            except Exception:
                pass

    def compute_font_size(
        self,
        widget: pymupdf.Widget,
        text: str,
        field_name: str | None = None,
    ) -> float:
        rect = widget.rect
        if rect is None:
            raise ValueError(f"Не заданы границы поля {field_name or widget.field_name!r} для подбора шрифта")
        font = build_font(getattr(widget, "text_font", None))
        normalized = normalize_text(text)
        single_line = widget.text_maxlen == 1 or widget.field_flags & pymupdf.PDF_TX_FIELD_IS_COMB
        multiline = not single_line and (
            "\n" in normalized or rect.height >= MULTILINE_HEIGHT_THRESHOLD
        )
        if multiline:
            conservative = self._should_use_conservative_multiline_layout(
                font,
                normalized,
                max(1.0, rect.width - MULTILINE_WIDTH_PADDING),
                max(1.0, rect.height - MULTILINE_HEIGHT_PADDING),
            )
            width_padding = (
                CONSERVATIVE_MULTILINE_WIDTH_PADDING
                if conservative
                else MULTILINE_WIDTH_PADDING
            )
            height_padding = (
                CONSERVATIVE_MULTILINE_HEIGHT_PADDING
                if conservative
                else MULTILINE_HEIGHT_PADDING
            )
            width = max(1.0, rect.width - width_padding)
            height = max(1.0, rect.height - height_padding)
        else:
            conservative = False
            width = max(1.0, rect.width - singleline_width_padding(rect))
            height = max(1.0, rect.height - SINGLELINE_HEIGHT_PADDING)

        lower = MIN_FONT_SIZE
        upper = min(MAX_FONT_SIZE, max(lower, height))
        if multiline:
            upper = min(
                upper,
                CONSERVATIVE_MULTILINE_MAX_FONT_SIZE
                if conservative
                else MULTILINE_MAX_FONT_SIZE,
            )

        def fits(size: float) -> bool:
            if multiline:
                return fits_multiline(
                    text,
                    font,
                    size,
                    width,
                    height,
                    explicit_line_height=(
                        CONSERVATIVE_EXPLICIT_MULTILINE_LINE_HEIGHT
                        if conservative
                        else EXPLICIT_MULTILINE_LINE_HEIGHT
                    ),
                    wrapped_line_height=(
                        CONSERVATIVE_WRAPPED_MULTILINE_LINE_HEIGHT
                        if conservative
                        else WRAPPED_MULTILINE_LINE_HEIGHT
                    ),
                )
            return fits_single_line(text, font, size, width, height)

        if not fits(lower):
            return lower

        for _ in range(18):
            middle = (lower + upper) / 2
            if fits(middle):
                lower = middle
            else:
                upper = middle
        return round(lower, 1)

    def autosize_text_fields(self, mode: str = "filled") -> int:
        if mode == "none":
            return 0

        updated = 0
        for field_name, refs in self.widgets_by_name.items():
            for text_ref in (ref for ref in refs if ref.field_type == "Text"):
                text = normalize_text(text_ref.widget.field_value)
                has_value = bool(text.strip())
                if mode == "filled" and not has_value:
                    continue
                if not text:
                    continue

                target_size = self.compute_font_size(text_ref.widget, text, field_name)
                updated += self._apply_text_widget_font_size(text_ref, target_size)
        updated += self.normalize_compact_row_fonts()
        updated += self.normalize_equal_font_groups()
        return updated

    def _compact_row_sample_text(self, ref: WidgetRef) -> str:
        value = normalize_text(ref.widget.field_value).strip()
        if value:
            return value
        return "11"

    def normalize_compact_row_fonts(self) -> int:
        refs_by_page: dict[int, list[tuple[float, WidgetRef]]] = defaultdict(list)
        for field_name, refs in self.widgets_by_name.items():
            if not any(pattern.match(field_name) for pattern in (self.profile.compact_rows if self.profile else ())):
                continue
            for text_ref in (ref for ref in refs if ref.field_type == "Text"):
                page_number = text_ref.page_number
                center_y = (text_ref.y0 + text_ref.y1) / 2
                refs_by_page[page_number].append((center_y, text_ref))

        updated = 0
        for page_refs in refs_by_page.values():
            clusters: list[tuple[float, list[WidgetRef]]] = []
            for center_y, ref in sorted(page_refs, key=lambda item: item[0]):
                if not clusters or abs(center_y - clusters[-1][0]) > COMPACT_ROW_Y_TOLERANCE:
                    clusters.append((center_y, [ref]))
                    continue
                prev_center, cluster_refs = clusters[-1]
                cluster_refs.append(ref)
                new_center = (prev_center * (len(cluster_refs) - 1) + center_y) / len(cluster_refs)
                clusters[-1] = (new_center, cluster_refs)

            for _, refs in clusters:
                if len(refs) < 2:
                    continue
                target_size = min(
                    self.compute_font_size(ref.widget, self._compact_row_sample_text(ref))
                    for ref in refs
                )
                for ref in refs:
                    updated += self._apply_text_widget_font_size(ref, target_size)
        return updated

    def normalize_equal_font_groups(self) -> int:
        grouped_refs: dict[tuple[int, str], list[WidgetRef]] = defaultdict(list)
        for field_name, refs in self.widgets_by_name.items():
            text_ref = next((ref for ref in refs if ref.field_type == "Text"), None)
            if text_ref is None:
                continue
            for group_name, pattern in (self.profile.equal_font_groups.items() if self.profile else ()):
                if pattern.match(field_name):
                    grouped_refs[(text_ref.page_number, group_name)].append(text_ref)
                    break

        updated = 0
        for refs in grouped_refs.values():
            if len(refs) < 2:
                continue
            target_size = min(
                self.compute_font_size(ref.widget, self._compact_row_sample_text(ref))
                for ref in refs
            )
            for ref in refs:
                updated += self._apply_text_widget_font_size(ref, target_size)
        return updated

    def _text_widget_appearance(self, widget: pymupdf.Widget) -> str:
        xref = widget.xref
        visited: set[int] = set()
        while xref not in visited:
            visited.add(xref)
            kind, appearance = self.doc.xref_get_key(xref, "DA")
            if kind == "string":
                return appearance
            kind, parent = self.doc.xref_get_key(xref, "Parent")
            if kind != "xref":
                break
            xref = int(parent.split()[0])

        kind, appearance = self.doc.xref_get_key(self.doc.pdf_catalog(), "AcroForm/DA")
        if kind == "string":
            return appearance

        # Some forms keep the font and colour only in the appearance stream.
        font = (widget.text_font or "Helv").lstrip("/")
        components = widget.text_color or [0]
        operator = {1: "g", 3: "rg", 4: "k"}.get(len(components))
        color = " ".join(f"{value:g}" for value in components) + f" {operator}" if operator else "0 g"
        return f"{color} /{font} 0 Tf"

    def _apply_text_widget_font_size(self, ref: WidgetRef, size: float) -> int:
        widget = ref.widget
        if widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY:
            return 0
        current_size = float(getattr(widget, "text_fontsize", 0.0) or 0.0)
        if abs(current_size - size) < 0.05:
            return 0

        target_da = build_da(self._text_widget_appearance(widget), size)
        # MuPDF renders using the explicit DA when the widget has an existing AP.
        self.doc.xref_set_key(ref.xref, "DA", pymupdf.get_pdf_str(target_da))
        widget.text_fontsize = size
        widget.update()

        updated = 1
        for xref in self.field_xrefs_by_name.get(ref.name, []):
            if xref == ref.xref:
                continue
            da_type, da_value = self.doc.xref_get_key(xref, "DA")
            current_da = da_value if da_type == "string" else ""
            if current_da == target_da:
                continue
            self.doc.xref_set_key(xref, "DA", pymupdf.get_pdf_str(target_da))
            updated += 1
        return updated

    def field_value(self, field_name: str) -> str:
        field_name = self._resolve_text_field_name(field_name)
        for ref in self.widgets_by_name.get(field_name, []):
            if ref.field_type in ("Text", "ComboBox"):
                value = str(ref.widget.field_value or "")
                return normalize_text(value) if ref.field_type == "Text" else value
        return ""

    def checkbox_checked(self, field_name: str) -> bool:
        field_name = self._resolve_checkbox_field_name(field_name)
        for ref in self.widgets_by_name.get(field_name, []):
            if ref.field_type == "CheckBox":
                value = str(ref.widget.field_value or "")
                return value not in ("", "Off")
        return False

    def list_fields(self) -> list[FieldInfo]:
        fields: list[FieldInfo] = []
        for field_name, refs in self.widgets_by_name.items():
            for ref in refs:
                fields.append(
                    FieldInfo(
                        name=field_name,
                        field_type=ref.field_type,
                        value=self.field_value(RAW_FIELD_PREFIX + field_name),
                        checked=self.checkbox_checked(RAW_FIELD_PREFIX + field_name),
                        font_size=float(getattr(ref.widget, "text_fontsize", 12.0) or 12.0),
                        page_number=ref.page_number,
                        x0=ref.x0,
                        y0=ref.y0,
                        x1=ref.x1,
                        y1=ref.y1,
                        readonly=bool(ref.widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY),
                        choices=tuple(ref.widget.choice_values or ()) if ref.field_type == "ComboBox" else (),
                        max_length=int(ref.widget.text_maxlen or 0),
                        single_line=bool(ref.widget.text_maxlen == 1 or ref.widget.field_flags & pymupdf.PDF_TX_FIELD_IS_COMB),
                    )
                )
        return sorted(fields, key=lambda item: (item.page_number, item.y0, item.x0, item.name))
