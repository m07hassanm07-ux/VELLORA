import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from pypdf import PdfReader, PdfWriter
import pypdfium2 as pdfium

from waraq.core import Document, Overlay
from waraq.rendering import render_image, render_page_image, text_overlay
from waraq.app import MainWindow, PreviewArea, SaveDialog
from qt_helpers import wait_for


class RenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_shared_page_render_and_selection_preserve_page_lifetime(self):
        from waraq.textlayout import character_map
        data = text_overlay(595, 842, Overlay('Selection sample', 'center', 26))
        with pdfium.PdfDocument(data) as pdf:
            expected = character_map(pdf, 0)
            page = pdf[0]
            try:
                for rotation in (0, 90):
                    self.assertEqual(render_page_image(page, .5, rotation),
                                     render_image(pdf, 0, .5, rotation))
                self.assertEqual(character_map(pdf, 0, page=page), expected)
                self.assertEqual(len(character_map(pdf, 0, max_chars=3, page=page)[2]), 3)
                self.assertEqual(page.get_size(), (595, 842))
                self.assertFalse(render_page_image(page, .5).isNull())
            finally:
                page.close()

    def test_control_wheel_zooms_without_changing_page(self):
        preview = PreviewArea()
        self.addCleanup(preview.close)
        factors, pages = [], []
        preview.zoom_requested.connect(factors.append)
        preview.page_requested.connect(pages.append)
        preview.wheelEvent(_wheel_event(120, Qt.KeyboardModifier.ControlModifier))
        preview.wheelEvent(_wheel_event(-120, Qt.KeyboardModifier.ControlModifier))
        self.assertEqual(factors, [1.25, .8])
        self.assertEqual(pages, [])
        preview.wheelEvent(_wheel_event(-120, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(pages, [1])

    def test_render_delivers_image_before_selection_metadata(self):
        from waraq.render_service import ProcessRenderer
        model = Document()
        model.import_bytes('sample.pdf', text_overlay(595, 842, Overlay('Selectable text', 'center', 26)))
        renderer = ProcessRenderer()
        self.addCleanup(renderer.close)
        results = []
        ref = model.pages[0]
        renderer.submit(model.sources[ref.source], ref, .5,
                        lambda meta, png: results.append((meta, png)), reading=True)
        wait_for(lambda: any(not m.get('intermediate') for m, _ in results))
        final = next(m for m, _ in results if not m.get('intermediate'))
        self.assertNotIn('error', final)
        self.assertTrue(final['glyphs'])
        self.assertTrue(all(png for _, png in results))
        self.assertFalse(renderer.pending)

    def test_navigation_discards_obsolete_zoom_tile(self):
        from waraq.render_service import ProcessRenderer
        model=Document()
        model.import_bytes('first.pdf',text_overlay(595,842,Overlay('First page','center',24)))
        model.import_bytes('second.pdf',text_overlay(595,842,Overlay('Second page','center',24)))
        renderer=ProcessRenderer();self.addCleanup(renderer.close)
        old=[];new=[]
        first,second=model.pages
        renderer.submit(model.sources[first.source],first,1.2,
                        lambda meta,png:old.append((meta,png)),crop=(100,100,100,100))
        renderer.cancel_tiles()
        renderer.submit(model.sources[second.source],second,.5,
                        lambda meta,png:new.append((meta,png)),reading=True)
        wait_for(lambda:any(not meta.get('intermediate') for meta,_ in new))
        self.assertFalse(old)
        self.assertTrue(new[-1][1],new[-1][0])
        self.assertNotIn('error',new[-1][0])

    def test_large_sheet_keeps_requested_zoom_under_pixel_budget(self):
        writer=PdfWriter();writer.add_blank_page(5000,3000)
        output=BytesIO();writer.write(output)
        window=MainWindow()
        self.addCleanup(lambda:(window.document.mark_saved(),window.close()))
        window.document.import_bytes('sheet.pdf',output.getvalue())
        window.refresh();window.fit_mode=False;window.zoom=1.0
        window.render_current()
        wait_for(lambda:window.reading_key==(window.document.pages[0],1))
        self.assertAlmostEqual(window.image_label.ratio,4600/5000,delta=.01)
        self.assertAlmostEqual(window.image_label.width(),4600,delta=3)
        self.assertFalse(window.image_label.pixmap().isNull())

    def test_hidden_page_strip_defers_thumbnail_work(self):
        writer=PdfWriter()
        for _ in range(30):writer.add_blank_page(595,842)
        output=BytesIO();writer.write(output)
        window=MainWindow();self.addCleanup(lambda:(window.document.mark_saved(),window.close()))
        window.document.import_bytes('many.pdf',output.getvalue());window.refresh()
        self.assertTrue(window.sidebar.isHidden())
        self.assertEqual(len(window.thumb_queue),30)
        with patch.object(window.renderer,'submit') as submit:
            window.next_thumbnail()
            self.assertFalse(submit.called)
            window.toggle_sidebar();window.thumb_timer.stop();window.next_thumbnail()
            self.assertTrue(submit.called)
            self.assertEqual(len(window.thumb_queue),29)

    def test_arabic_overlay_is_vector_pdf_with_visible_glyphs(self):
        data = text_overlay(595, 842, Overlay("مرحبًا بك في ورّاق PDF", "center", 26))
        reader = PdfReader(BytesIO(data))
        self.assertEqual(len(reader.pages), 1)
        self.assertAlmostEqual(float(reader.pages[0].mediabox.width), 595, delta=1)
        self.assertTrue(reader.pages[0].get("/Resources").get("/Font"))
        with pdfium.PdfDocument(data) as pdf:
            image = render_image(pdf, 0, 0.7)
            self.assertFalse(image.isNull())
            pixels = image.convertToFormat(image.Format.Format_RGB32)
            count = sum(1 for y in range(260, 330) for x in range(35, 380) if pixels.pixelColor(x, y).lightness() < 200)
            self.assertGreater(count, 300)

    def test_rotated_page_overlay_has_correct_dimensions_and_number_context(self):
        writer = PdfWriter()
        writer.add_blank_page(200, 500)
        writer.add_blank_page(300, 500)
        data = BytesIO()
        writer.write(data)
        doc = Document()
        doc.import_bytes("input.pdf", data.getvalue())
        doc.rotate([0], 90)
        doc.add_overlay([0, 1], Overlay("", numbering=True))
        output = PdfReader(BytesIO(doc.build_bytes(overlay_renderer=text_overlay)))
        self.assertAlmostEqual(float(output.pages[0].mediabox.width), 500)
        self.assertAlmostEqual(float(output.pages[0].mediabox.height), 200)
        self.assertIn("1 / 2", " ".join(output.pages[0].extract_text().split()))
        self.assertIn("2 / 2", " ".join(output.pages[1].extract_text().split()))
        preview = PdfReader(BytesIO(doc.build_bytes([1], overlay_renderer=text_overlay, preview_context=(2, 2))))
        self.assertIn("2 / 2", " ".join(preview.pages[0].extract_text().split()))

    def test_desktop_preview_and_history_smoke(self):
        window = MainWindow()
        window.add_blank()
        window.render_current()
        wait_for(lambda:window.reading_key==(window.document.pages[0],1))
        self.assertEqual(window.pages.count(), 1)
        self.assertFalse(window.image_label.pixmap().isNull())
        window.document.add_overlay([0], Overlay("اختبار", "center"))
        window.refresh()
        window.render_current()
        wait_for(lambda:window.reading_key==(window.document.pages[0],1))
        self.assertFalse(window.image_label.pixmap().isNull())
        window.rotate(90)
        self.assertEqual(window.document.pages[0].rotation, 90)
        window.undo()
        self.assertEqual(window.document.pages[0].rotation, 0)
        options = SaveDialog(window, protected_input=True)
        self.assertTrue(options.protect.isChecked())
        self.assertTrue(options.password.isEnabled())
        window.document.mark_saved()
        window.close()


if __name__ == "__main__":
    unittest.main()
def _wheel_event(delta, modifiers):
    return QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(), QPoint(0, delta),
                       Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False)
