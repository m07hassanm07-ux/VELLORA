from io import BytesIO
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from pypdf import PdfReader
import pikepdf
from reportlab.pdfgen import canvas
from PySide6.QtCore import QRectF
from PySide6.QtWidgets import QApplication
from waraq.app import MainWindow
from waraq.core import Overlay
from waraq.core import Document
from waraq.editing import edit_text_object_direct, inspect_page
from waraq.editor_dialog import PageEditorDialog
from waraq.rendering import text_overlay
from waraq.textlayout import character_map, extract_text, text_object_at
from waraq.projects import snapshot,restore
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject


class DirectPdfiumEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def test_variable_length_text_preserves_other_page_and_annotations(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer)
        pdf.line(20,600,550,600)
        pdf.drawString(40,700,'Original');pdf.showPage()
        pdf.drawString(40,700,'Untouched');pdf.save()
        source=buffer.getvalue()
        index=next(item.index for item in inspect_page(source)[2] if item.text=='Original')
        changed=edit_text_object_direct(source,0,index,'Longer replacement text')
        original=PdfReader(BytesIO(source));result=PdfReader(BytesIO(changed))
        self.assertEqual(len(result.pages),2)
        self.assertEqual(result.pages[1].extract_text(),original.pages[1].extract_text())
        self.assertIn('Longer replacement text',extract_text(changed))
        self.assertNotIn('Original',extract_text(changed))

    def test_exact_stream_edit_preserves_vector_artwork(self):
        pdf=pikepdf.Pdf.new();page=pdf.add_blank_page(page_size=(612,792))
        cmap=(b'/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n'
              b'1 begincodespacerange\n<00> <FF>\nendcodespacerange\n'
              +b'95 beginbfchar\n'
              +b''.join(f'<{code:02X}> <{code:04X}>\n'.encode() for code in range(32,127))
              +b'endbfchar\nendcmap\nend\nend\n')
        font=pikepdf.Dictionary(Type=pikepdf.Name.Font,Subtype=pikepdf.Name.Type1,
                                BaseFont=pikepdf.Name.Helvetica,Encoding=pikepdf.Name.WinAnsiEncoding,
                                ToUnicode=pdf.make_stream(cmap))
        page.Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pdf.make_indirect(font)))
        page.Contents=pdf.make_stream(b'0 0 0 RG 20 600 m 550 600 l S\n'
            b'BT /F1 14 Tf 40 700 Td <4F726967696E616C> Tj ET\n')
        buffer=BytesIO();pdf.save(buffer);pdf.close();source=buffer.getvalue()
        index=next(item.index for item in inspect_page(source)[2] if item.text=='Original')
        changed=edit_text_object_direct(source,0,index,'Longer text')
        self.assertIn('Longer text',extract_text(changed))
        self.assertNotIn('Original',extract_text(changed))
        with pikepdf.Pdf.open(BytesIO(changed)) as saved:
            self.assertIn(b'20 600 m 550 600 l S',saved.pages[0].Contents.read_bytes())

    def test_rejects_invalid_object_without_output(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer);pdf.drawString(40,700,'Original');pdf.save()
        with self.assertRaises(ValueError):edit_text_object_direct(buffer.getvalue(),0,999,'Replacement')

    def test_editor_handles_indirect_descendant_font_array(self):
        from waraq.editing import edit_page
        buffer=BytesIO();pdf=canvas.Canvas(buffer);pdf.drawString(40,700,'Original');pdf.save()
        writer=PdfWriter(clone_from=PdfReader(BytesIO(buffer.getvalue())))
        page=writer.pages[0]
        resources=page['/Resources'].get_object()
        fonts=resources['/Font'].get_object()
        descendant=writer._add_object(DictionaryObject())
        descendants=writer._add_object(ArrayObject([descendant]))
        fonts[NameObject('/UnusedComposite')]=writer._add_object(DictionaryObject({
            NameObject('/Type'):NameObject('/Font'),
            NameObject('/Subtype'):NameObject('/Type0'),
            NameObject('/BaseFont'):NameObject('/SampleSubset'),
            NameObject('/DescendantFonts'):descendants,
        }))
        original=BytesIO();writer.write(original);writer.close()
        index=next(item.index for item in inspect_page(original.getvalue())[2] if item.text=='Original')
        changed=edit_page(original.getvalue(),[index],text='Replacement',rect=(40,120,200,30))
        self.assertIn('Replacement',extract_text(changed))
        self.assertNotIn('Original',extract_text(changed))

    def test_refuses_font_with_broken_arabic_unicode_map(self):
        data=text_overlay(595,842,Overlay('مرحبا بالعالم'))
        entries=[obj for obj in inspect_page(data)[2] if obj.kind=='text']
        self.assertEqual(''.join(item.text for item in entries[:5]).strip(),'مرحبا')
        self.assertFalse(any('\ufffd' in item.text for item in entries))
        with self.assertRaisesRegex(ValueError,'تشكيل الحروف'):
            edit_text_object_direct(data,0,entries[0].index,'نص جديد')

    def test_arabic_paragraph_edits_on_page_and_survives_reopen(self):
        source=text_overlay(595,842,Overlay('مرحبا بالعالم'))
        editor=PageEditorDialog(source,embedded=True)
        try:
            matches=[i for i,entry in enumerate(editor.entries)
                     if entry.kind=='text' and 'مرحبا بالعالم' in entry.text]
            self.assertEqual(len(matches),1)
            editor.objects.setCurrentRow(matches[0])
            editor.text.setPlainText('نص عربي جديد وأطول')
            editor.apply_change()
            self.assertEqual(' '.join(extract_text(editor.data).split()),'نص عربي جديد وأطول')
            with tempfile.TemporaryDirectory() as folder:
                target=Path(folder)/'edited.pdf';target.write_bytes(editor.data)
                self.assertEqual(' '.join(extract_text(target.read_bytes()).split()),'نص عربي جديد وأطول')
        finally:
            editor.close()

    def test_save_preserves_exact_source_after_full_edit(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer);pdf.drawString(40,700,'Original');pdf.save()
        writer=PdfWriter();writer.append(PdfReader(BytesIO(buffer.getvalue())))
        writer.encrypt('',algorithm='AES-128');protected=BytesIO();writer.write(protected);writer.close()
        data=protected.getvalue();document=Document();document.import_bytes('drawing.pdf',data)
        document.replace_full_source(data,'drawing.pdf')
        self.assertIs(document.raw_source_bytes(),data)
        loaded=restore(snapshot(document,history=False))
        self.assertEqual(loaded.raw_source_bytes(),data)
        # Generic PDF assembly still produces a readable copy when requested.
        assembled=PdfReader(BytesIO(loaded.build_bytes()))
        self.assertFalse(assembled.is_encrypted)
        self.assertIn('Original',assembled.pages[0].extract_text())

    def test_export_keeps_protected_source_bytes(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer);pdf.drawString(40,700,'Original');pdf.save()
        writer=PdfWriter();writer.append(PdfReader(BytesIO(buffer.getvalue())))
        writer.encrypt('',algorithm='AES-128');protected=BytesIO();writer.write(protected);writer.close()
        source=protected.getvalue()
        window=MainWindow()
        try:
            window.document.import_bytes('protected.pdf',source);window.refresh()
            with tempfile.TemporaryDirectory() as folder:
                target=Path(folder)/'saved.pdf'
                with (patch('waraq.app.QFileDialog.getSaveFileName',return_value=(str(target),'PDF (*.pdf)')),
                      patch('waraq.app.run_task',side_effect=lambda parent,label,operation:operation(lambda *args:True,lambda:False))):
                    self.assertTrue(window.export())
                self.assertEqual(target.read_bytes(),source)
        finally:
            window.document.mark_saved();window.close()

    def test_pick_text_by_position_without_full_glyph_map(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer);pdf.drawString(40,700,'Original');pdf.save()
        data=buffer.getvalue();glyphs=character_map(data)[2]
        first=next(g for g in glyphs if g.text.strip())
        picked=text_object_at(data,0,first.rect[0]+first.rect[2]/2,first.rect[1]+first.rect[3]/2)
        self.assertIsNotNone(picked)
        self.assertEqual(picked[1],'Original')

    def test_page_selection_recovers_text_outside_cached_glyphs(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer);pdf.drawString(40,700,'Original');pdf.save()
        data=buffer.getvalue();glyph=next(g for g in character_map(data)[2] if g.text.strip())
        window=MainWindow()
        try:
            window.document.import_bytes('sample.pdf',data);window.refresh()
            window.current_glyphs=[]
            with patch('waraq.app.run_task',side_effect=lambda parent,label,operation:operation(lambda *args:True,lambda:False)):
                window.select_page_text(QRectF(glyph.rect[0],glyph.rect[1],glyph.rect[2],glyph.rect[3]))
            self.assertEqual(window.selected_text,'Original')
            self.assertIsNotNone(window.inline_selection)
            window.edit_selected_text_inline()
            self.assertIsNotNone(window.inline_text_input)
        finally:
            window.document.mark_saved();window.close()

    def test_inline_selection_updates_same_page_and_can_undo(self):
        buffer=BytesIO();pdf=canvas.Canvas(buffer)
        pdf.drawString(40,700,'Original');pdf.save()
        window=MainWindow()
        try:
            window.document.import_bytes('sample.pdf',buffer.getvalue())
            window.refresh();window.current_glyphs=character_map(buffer.getvalue())[2]
            selected=[g for g in window.current_glyphs if g.text.strip()]
            top=min(g.rect[1] for g in selected);bottom=max(g.rect[1]+g.rect[3] for g in selected)
            window.select_page_text(QRectF(30,top-2,120,bottom-top+4))
            self.assertEqual(window.selected_text,'Original')
            window.edit_selected_text_inline()
            self.assertIsNotNone(window.inline_text_input)
            window.inline_text_input.setText('Longer replacement')
            with patch('waraq.app.run_task',side_effect=lambda parent,label,operation:operation(lambda *args:True,lambda:False)):
                window.apply_inline_text_edit(0,window.current_glyphs[0].object_index,buffer.getvalue(),'Original')
            self.assertIn('Longer replacement',extract_text(window.document.build_bytes()))
            window.document.undo()
            self.assertIn('Original',extract_text(window.document.build_bytes()))
        finally:
            window.document.mark_saved();window.close()
