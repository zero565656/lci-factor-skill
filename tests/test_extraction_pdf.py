import importlib.util
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lci-factor-skill' / 'scripts'))
import extraction_pdf as pdf


def page(number, text, status='ok', reason=None):
    return {'page': number, 'page_label': None, 'text': text, 'status': status, 'reason': reason}


class ParserTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'article.pdf'
        self.path.write_bytes(b'%PDF-1.7\n')

    def test_auto_preserves_host_pages_and_repairs_only_missing_or_weak_pages(self):
        host_pages = [page(1, 'native paper contents'), page(2, 'legible title only',
                       'needs_review', 'cross_page_header_missing')]
        replacement = [page(2, 'resolved header, table and units'), page(3, 'recovered third page')]
        with patch.object(pdf, '_page_count', return_value=3), \
                patch.object(pdf, '_pymupdf_pages', return_value=replacement) as fallback:
            result = pdf.parse_pdf(self.path, host_pages=host_pages)
        self.assertEqual(result['backend'], 'host+pymupdf4llm')
        self.assertEqual(result['fallback_pages'], [2, 3])
        self.assertEqual(result['pages'][0]['text'], 'native paper contents')
        self.assertEqual(result['pages'][1]['text'], 'resolved header, table and units')
        self.assertEqual(result['issues'], [])
        fallback.assert_called_once_with(self.path, pages=[2, 3])

    def test_ambiguous_and_outside_page_numbers_do_not_become_evidence(self):
        host_pages = [page(1, 'first version'), page(1, 'competing version'),
                      page(2, 'valid data'), page(3, 'outside PDF')]
        with patch.object(pdf, '_page_count', return_value=2):
            result = pdf.parse_pdf(self.path, backend='host', host_pages=host_pages)
        self.assertEqual([(item['page'], item['status']) for item in result['pages']],
                         [(1, 'needs_review'), (2, 'ok')])
        self.assertEqual(result['pages'][0]['text'], '')
        self.assertIn({'page': 3, 'reason': 'host_page_outside_pdf'}, result['issues'])

    def test_unavailable_fallback_preserves_host_review_text_and_reason(self):
        host_pages = [page(1, 'caption only', 'needs_review', 'table_body_missing')]
        with patch.object(pdf, '_page_count', return_value=1), \
                patch.object(pdf, '_pymupdf_pages', side_effect=pdf.ParseError('pymupdf4llm_unavailable')):
            result = pdf.parse_pdf(self.path, host_pages=host_pages)
        self.assertEqual(result['pages'][0]['text'], 'caption only')
        self.assertIn({'page': 1, 'reason': 'table_body_missing'}, result['issues'])
        self.assertIn({'page': None, 'reason': 'pymupdf4llm_unavailable'}, result['issues'])

    def test_explicit_pymupdf_parser_returns_error_for_invalid_pdf_signature(self):
        self.path.write_text('not a PDF', encoding='utf-8')
        result = pdf.parse_pdf(self.path, backend='pymupdf4llm')
        self.assertFalse(result['pages'])
        self.assertEqual(result['issues'], [{'page': None, 'reason': 'invalid_pdf_signature'}])

    def test_image_table_with_running_headers_needs_visual_review(self):
        raw = ('Journal Title\nMethods with a usable page body\nAccepted Manuscript\nPage 1 of 3\f'
               'Journal Title\nAccepted Manuscript\nPage 2 of 3\f'
               'Journal Title\nOther usable text on third page\nAccepted Manuscript\nPage 3 of 3\f')
        with patch.object(pdf, '_page_count', return_value=3), \
                patch.object(pdf, '_image_pages', return_value={2}), \
                patch.object(pdf, '_tool', return_value=raw):
            parsed = pdf.parse_pdf(self.path, backend='host')
        self.assertEqual(parsed['pages'][1]['status'], 'needs_review')
        self.assertEqual(parsed['pages'][1]['reason'], 'image_content_with_only_running_text')
        self.assertEqual(parsed['pages'][1]['page_label'], '2')

    @unittest.skipUnless(shutil.which('pdftotext') and shutil.which('pdfimages')
                         and importlib.util.find_spec('pymupdf4llm'), 'PDF runtimes unavailable')
    def test_real_parsers_preserve_physical_pages_and_flag_scan_or_blank(self):
        import pymupdf

        self.path.unlink()
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), 'Steel input: 0.35 kg', fontsize=12)
            scanned = document.new_page()
            scanned.insert_image(pymupdf.Rect(60, 60, 500, 750),
                                 stream=b'P6\n2 2\n255\n' + bytes([80, 40, 20]) * 4)
            document.new_page()
            document.save(self.path)
        for backend in ('host', 'pymupdf4llm'):
            with self.subTest(backend=backend):
                parsed = pdf.parse_pdf(self.path, backend=backend)
                self.assertEqual([item['page'] for item in parsed['pages']], [1, 2, 3])
                self.assertEqual([item['status'] for item in parsed['pages']],
                                 ['ok', 'image_only', 'empty'])
                self.assertIn('0.35 kg', parsed['pages'][0]['text'])
                self.assertEqual({item['page'] for item in parsed['issues']}, {2, 3})


if __name__ == '__main__':
    unittest.main()
