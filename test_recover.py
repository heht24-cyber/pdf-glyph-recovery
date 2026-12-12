"""Reproduce the Chinese and mathematical missing-map controls."""

import argparse
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf
from fontTools import subset
from fontTools.ttLib import TTFont

from recover import audit_and_recover, pairs_for_font, pixel_hashes


def make_pdf(font_data, lines):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_font(fontname="Control", fontbuffer=font_data)
    for row, line in enumerate(lines):
        page.insert_text((50, 50 + 18 * row), line, fontname="Control")
    font_xref = page.get_fonts()[0][0]
    return doc, font_xref


def update_stream(doc, data):
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, data)
    return xref


def remove_embedded_cmap(doc, font_xref, reference_path, characters):
    """Discard the font cmap and translate original PDF CIDs to compact glyph IDs."""
    with TTFont(reference_path) as font:
        cmap = font.getBestCmap()
        codes = {ord(char) for char in characters}
        original_cids = {font.getGlyphID(cmap[code]): cmap[code] for code in codes}
        options = subset.Options()
        options.retain_gids = False
        options.drop_tables += ["FFTM"]
        builder = subset.Subsetter(options=options)
        builder.populate(unicodes=codes)
        builder.subset(font)

        cid_map = bytearray(2 * (max(original_cids) + 1))
        for cid, glyph in original_cids.items():
            gid = font.getGlyphID(glyph)
            cid_map[2 * cid:2 * cid + 2] = gid.to_bytes(2, "big")
        if all(int.from_bytes(cid_map[2 * cid:2 * cid + 2], "big") == cid
               for cid in original_cids):
            raise ValueError("the test requires at least one renumbered glyph")
        del font["cmap"]
        buffer = io.BytesIO()
        font.save(buffer)

    child = int(doc.xref_get_key(font_xref, "DescendantFonts")[1].strip("[]").split()[0])
    descriptor = int(doc.xref_get_key(child, "FontDescriptor")[1].split()[0])
    embedded_font = int(doc.xref_get_key(descriptor, "FontFile2")[1].split()[0])
    font_data = buffer.getvalue()
    doc.update_stream(embedded_font, font_data)
    doc.xref_set_key(embedded_font, "Length1", str(len(font_data)))
    map_xref = update_stream(doc, bytes(cid_map))
    doc.xref_set_key(child, "CIDToGIDMap", f"{map_xref} 0 R")


class RecoveryControls(unittest.TestCase):
    reference_path: Path | None = None

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.input_path = Path(folder.name) / "missing-map.pdf"

    def assert_repair(self, lines, original_pixels, report_xref, field, references=()):
        source = self.input_path.read_bytes()
        data, report = audit_and_recover(self.input_path, references)
        self.assertIsNotNone(data)
        self.assertEqual(report["pixel_checks"], 1)
        counts = report["fonts"][report_xref]
        self.assertEqual(counts["status"], "recovered")
        self.assertEqual(counts[field], sum(map(len, lines)))
        self.assertEqual(counts["occurrences"], counts[field])
        self.assertEqual(counts["unresolved"], [])
        with pymupdf.open(stream=data, filetype="pdf") as repaired:
            self.assertEqual(repaired[0].get_text().splitlines(), lines)
            self.assertEqual(tuple(pixel_hashes(repaired)), original_pixels)
        self.assertEqual(self.input_path.read_bytes(), source)

    def test_chinese_from_embedded_cmap(self):
        lines = ["有限元分析网格的边界条件"] * 23
        doc, xref = make_pdf(pymupdf.Font("china-s").buffer, lines)
        with doc:
            pixels = tuple(pixel_hashes(doc))
            doc.xref_set_key(xref, "ToUnicode", "null")
            doc.save(self.input_path)
        self.assert_repair(lines, pixels, xref, "from_embedded_cmap")

    def test_indirect_descendant_font_array(self):
        lines = ["间接引用的中文字体"]
        doc, xref = make_pdf(pymupdf.Font("china-s").buffer, lines)
        with doc:
            pixels = tuple(pixel_hashes(doc))
            _, array = doc.xref_get_key(xref, "DescendantFonts")
            indirect = doc.get_new_xref()
            doc.update_object(indirect, array)
            doc.xref_set_key(xref, "DescendantFonts", f"{indirect} 0 R")
            doc.xref_set_key(xref, "ToUnicode", "null")
            doc.save(self.input_path)
        self.assert_repair(lines, pixels, xref, "from_embedded_cmap")

    def test_malformed_descendants_do_not_supply_a_font(self):
        doc, xref = make_pdf(pymupdf.Font("china-s").buffer, ["字"])
        with doc:
            _, array = doc.xref_get_key(xref, "DescendantFonts")
            ref = array.strip("[] ")
            doc.xref_set_key(xref, "ToUnicode", "null")
            for value in (f"[{ref} null]", f"[{ref} {ref}]", f"[<< /Other {ref} >>]"):
                with self.subTest(value=value):
                    doc.xref_set_key(xref, "DescendantFonts", value)
                    status, pairs, *_ = pairs_for_font(doc, xref, [], False)
                    self.assertEqual(status, "unsupported-descendant")
                    self.assertEqual(pairs, {})

    def test_math_from_reference_with_renumbered_gids(self):
        if self.reference_path is None:
            self.skipTest("pass the reference font to test_recover.py to enable this control")
        lines = ["𝑥𝛼∂∇∞∑=ℝ𝔸𝜋"] * 18
        doc, xref = make_pdf(self.reference_path.read_bytes(), lines)
        with doc:
            pixels = tuple(pixel_hashes(doc))
            doc.xref_set_key(xref, "ToUnicode", "null")
            remove_embedded_cmap(doc, xref, self.reference_path, "".join(lines))
            doc.save(self.input_path)

        data, report = audit_and_recover(self.input_path, [])
        self.assertIsNone(data)
        self.assertEqual(report["fonts"][xref]["status"], "insufficient-evidence")
        self.assertEqual(report["pixel_checks"], 0)
        with TTFont(self.reference_path) as reference:
            self.assert_repair(lines, pixels, xref, "from_exact_outlines", [reference])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference_font", type=Path, help="path to DejaVuMathTeXGyre.ttf")
    args = parser.parse_args()
    RecoveryControls.reference_path = args.reference_font
    unittest.main(argv=[__file__], verbosity=2)
