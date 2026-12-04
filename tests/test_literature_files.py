import hashlib
import io
from pathlib import Path
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lci-factor-skill" / "scripts"))
import literature_files as files


TITLE = "Life cycle inventory of fabricated steel"
DOI = "10.1234/example.1"


def sample_pdf(*lines):
    text = "BT /F1 14 Tf 30 740 Td (" + ") Tj 0 -20 Td (".join(lines) + ") Tj ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
    ]
    result = b"%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(result))
        result += f"{index} 0 obj\n{obj}\nendobj\n".encode("ascii")
    xref = len(result)
    result += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii")
    result += b"".join(f"{offset:010} 00000 n \n".encode("ascii") for offset in offsets[1:])
    result += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    return result


class FakeResponse(io.BytesIO):
    def __init__(self, data, content_type, url="https://example.org/source?token=secret"):
        super().__init__(data)
        self.headers = {"Content-Type": content_type}
        self.url = url

    def geturl(self):
        return self.url


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.destination = self.directory / "output" / "document.source"

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler not installed")
    def test_validated_pdf_records_original_hash_and_mention(self):
        data = sample_pdf(TITLE, f"https://doi.org/{DOI}", "See the supplementary material.")
        source = self.directory / "original.pdf"
        source.write_bytes(data)
        result = files.register_file(source, self.destination, title=TITLE, doi=DOI)
        self.assertEqual(result["identity_status"], "verified")
        self.assertEqual(result["format"], "pdf")
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertTrue(result["mentions_supplement"])
        self.assertEqual(Path(result["path"]).name, "document.source.pdf")
        self.assertEqual(Path(result["path"]).read_bytes(), data)

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler not installed")
    def test_pdf_referencing_target_in_body_does_not_pass(self):
        source = self.directory / "other.pdf"
        source.write_bytes(sample_pdf("Unrelated title", "Abstract", f"See {DOI} for more details."))
        with self.assertRaises(files.AcquisitionError) as result:
            files.register_file(source, self.destination, doi=DOI)
        self.assertEqual(result.exception.status, "identity_unverified")
        self.assertFalse(Path(str(self.destination) + ".pdf").exists())

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler not installed")
    def test_wrong_pdf_doi_is_reported(self):
        source = self.directory / "other.pdf"
        source.write_bytes(sample_pdf("Unrelated title", "DOI: 10.1234/other"))
        with self.assertRaises(files.AcquisitionError) as result:
            files.register_file(source, self.destination, doi=DOI)
        self.assertEqual(result.exception.status, "identity_mismatch")

    @unittest.skipUnless(shutil.which("pdftotext"), "Poppler not installed")
    def test_corrupt_pdf_is_not_published(self):
        source = self.directory / "broken.pdf"
        source.write_bytes(b"%PDF-1.5\nno valid pages\n")
        with self.assertRaises(files.AcquisitionError) as result:
            files.register_file(source, self.destination)
        self.assertEqual(result.exception.status, "invalid_file")

    def test_register_explicit_spreadsheet(self):
        source = self.directory / "supplement.csv"
        source.write_text("flow,amount\nsteel,5\n", encoding="utf-8")
        result = files.register_file(source, self.destination)
        self.assertEqual(result["format"], "csv")
        self.assertEqual(result["identity_status"], "user_provided")

    def test_reject_html_in_place_of_open_pdf(self):
        response = FakeResponse(b"<!doctype html><html>Log in</html>", "text/html")
        with patch.object(files, "_check_public_url"), patch.object(files, "build_opener") as opener:
            opener.return_value.open.return_value = response
            with self.assertRaises(files.AcquisitionError) as result:
                files.fetch_file("https://example.org/paper", self.destination, expected_format="pdf")
        self.assertEqual(result.exception.status, "invalid_file")
        self.assertFalse(Path(str(self.destination) + ".html").exists())

    def test_elsevier_xml_with_article_body_returns_actual_format(self):
        xml = (
            f"<full-text-retrieval-response><coredata><doi>{DOI}</doi>"
            f"<title>{TITLE}</title></coredata><originalText><article>"
            "<body><p>Inventory methods.</p></body></article></originalText></full-text-retrieval-response>"
        ).encode("utf-8")
        response = FakeResponse(xml, "text/xml")
        with patch.object(files, "_check_public_url", side_effect=urlsplit), patch.object(files, "build_opener") as opener:
            opener.return_value.open.return_value = response
            result = files.fetch_file(files.elsevier_url(DOI), self.destination, doi=DOI, elsevier_key="local-key")
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_header("X-els-apikey"), "local-key")
        self.assertNotIn("local-key", request.full_url)
        self.assertEqual(result["format"], "xml")
        self.assertEqual(result["identity_status"], "verified")
        self.assertEqual(result["final_url"], "https://example.org/source")

    def test_elsevier_xml_coredata_is_not_a_body(self):
        xml = f"<full-text-retrieval-response><coredata><doi>{DOI}</doi></coredata></full-text-retrieval-response>"
        source = self.directory / "metadata.xml"
        source.write_text(xml, encoding="utf-8")
        with self.assertRaises(files.AcquisitionError) as result:
            files.register_file(source, self.destination, doi=DOI)
        self.assertEqual(result.exception.status, "metadata_only")

    def test_http_permission_and_rate_limit_are_distinct(self):
        for code, status in ((403, "unauthorized"), (429, "rate_limited")):
            with self.subTest(code=code), patch.object(files, "_check_public_url"), patch.object(files, "build_opener") as opener:
                opener.return_value.open.side_effect = HTTPError("https://example.org/?secret=key", code, "oops", {}, None)
                with self.assertRaises(files.AcquisitionError) as result:
                    files.fetch_file("https://example.org/paper", self.destination)
                self.assertEqual(result.exception.status, status)
                self.assertNotIn("secret", result.exception.reason)

    def test_public_guard_rejects_private_dns_and_redirect_drops_key(self):
        private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch.object(files, "getproxies", return_value={}), patch.object(files.socket, "getaddrinfo", return_value=private):
            with self.assertRaises(files.AcquisitionError):
                files._check_public_url("https://example.org/paper")
        request = Request(files.elsevier_url(DOI))
        request.add_unredirected_header("X-ELS-APIKey", "secret")
        with patch.object(files, "_check_public_url"):
            redirect = files._PublicRedirectHandler().redirect_request(
                request, None, 302, "Found", {}, "https://example.org/file.pdf"
            )
        self.assertIsNone(redirect.get_header("X-els-apikey"))

    def test_trusted_proxy_resolves_public_domain_but_never_local_literals(self):
        with patch.object(files, "getproxies", return_value={"https": "http://127.0.0.1:8080"}), \
                patch.object(files, "proxy_bypass", return_value=False), \
                patch.object(files.socket, "getaddrinfo", side_effect=socket.gaierror) as resolve:
            self.assertEqual(files._check_public_url("https://example.org/paper").hostname, "example.org")
            for host in ("127.0.0.1", "[::1]", "127.1", "foo.local", "foo.internal"):
                with self.subTest(host=host), self.assertRaises(files.AcquisitionError):
                    files._check_public_url(f"https://{host}/paper")
            resolve.assert_not_called()


if __name__ == "__main__":
    unittest.main()
