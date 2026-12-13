from io import BytesIO
from pathlib import Path
import tempfile
import unittest
import os

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PySide6.QtWidgets import QApplication

from pypdf import PdfReader, PdfWriter

from waraq.batch_workflows import (execute_workflow, load_workflows,
                                   save_workflows, validate_workflow)

APP=QApplication.instance() or QApplication([])


def pdf_file(path, pages=1):
    writer=PdfWriter()
    for _ in range(pages):writer.add_blank_page(300,400)
    with open(path,'wb') as stream:writer.write(stream)
    writer.close()


class BatchWorkflowTests(unittest.TestCase):
    def test_rotation_can_run_before_ocr_without_rotating_twice(self):
        from io import BytesIO
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'scan.pdf'
            pdf_file(source)

            def ocr(data, **kwargs):
                self.assertEqual(PdfReader(BytesIO(data)).pages[0].rotation, 90)
                return data, {}

            with patch('waraq.batch_workflows.run_ocr', side_effect=ocr):
                saved, = execute_workflow([source], root / 'out', {
                    'name': 'Rotate scan', 'rotation': 90, 'ocr_language': 'ara', 'rotate_before_ocr': True,
                })
            self.assertEqual(PdfReader(saved).pages[0].rotation, 90)
            self.assertEqual(PdfReader(source).pages[0].rotation, 0)

    def test_office_export_receives_processed_pdf_and_preserves_previous_output(self):
        from io import BytesIO
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'scan.pdf'
            pdf_file(source, 1)
            out = root / 'out'
            out.mkdir()
            existing = out / 'scan-processed.xlsx'
            existing.write_bytes(b'previous')

            def export(data, target, kind, progress):
                self.assertEqual(PdfReader(BytesIO(data)).pages[0].rotation, 90)
                self.assertEqual(kind, 'xlsx')
                self.assertTrue(progress())
                target.write_bytes(b'converted')

            with patch('waraq.batch_workflows.export_pdf_office', side_effect=export):
                saved, = execute_workflow([source], out, {'name': 'Excel', 'rotation': 90, 'office_format': 'xlsx'})
            self.assertEqual(saved.name, 'scan-processed-2.xlsx')
            self.assertEqual(saved.read_bytes(), b'converted')
            self.assertEqual(existing.read_bytes(), b'previous')

    def test_ocr_output_is_used_by_following_batch_steps(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'scan.pdf'
            recognized = root / 'recognized.pdf'
            pdf_file(source, 1)
            pdf_file(recognized, 2)
            with patch('waraq.batch_workflows.run_ocr', return_value=(recognized.read_bytes(), {})) as ocr:
                output, = execute_workflow([source], root / 'out', {
                    'name': 'Archive', 'ocr_language': 'ara+eng', 'rotation': 90, 'numbering': True,
                })
            self.assertEqual(ocr.call_args.kwargs['language'], 'ara+eng')
            pages = PdfReader(output).pages
            self.assertEqual(len(pages), 2)
            self.assertEqual(pages[0].rotation, 90)
            self.assertIn('2', pages[1].extract_text())
            self.assertEqual(len(PdfReader(source).pages), 1)

    def test_merge_never_replaces_source_or_previous_result(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'Report.pdf'
            pdf_file(source)
            original = source.read_bytes()
            workflow = {'name': 'Report', 'merge': True}
            first = execute_workflow([source], root, workflow)
            second = execute_workflow([source], root, workflow)
            self.assertEqual(first, [root / 'Report-2.pdf'])
            self.assertEqual(second, [root / 'Report-3.pdf'])
            self.assertEqual(source.read_bytes(), original)

    def test_workflows_roundtrip_validation_and_duplicate_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            target=Path(folder)/'workflows.json'
            item={'name':'أرشفة','merge':True,'rotation':90,'watermark':'داخلي','numbering':True}
            save_workflows([item],target);self.assertEqual(load_workflows(target),[validate_workflow(item)])
            with self.assertRaises(ValueError):save_workflows([item,item],target)
            with self.assertRaises(ValueError):validate_workflow({'name':'bad','rotation':45})

    def test_execute_merged_and_individual_workflows(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);first=root/'a.pdf';second=root/'b.pdf';pdf_file(first,2);pdf_file(second,1)
            out=root/'out';events=[]
            merged=execute_workflow([first,second],out,{'name':'Combined','merge':True,'rotation':90,
                'watermark':'Internal','numbering':True},lambda *args:events.append(args))
            self.assertEqual(len(merged),1);reader=PdfReader(merged[0]);self.assertEqual(len(reader.pages),3)
            self.assertEqual(reader.pages[0].rotation,90);self.assertEqual(len(events),2)
            separate=execute_workflow([first,second],out,{'name':'Copies','merge':False,'rotation':0,
                'watermark':'','numbering':False})
            self.assertEqual(len(separate),2);self.assertTrue(all(path.is_file() for path in separate))


if __name__=='__main__':unittest.main()
