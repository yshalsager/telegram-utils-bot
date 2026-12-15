from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch

import pymupdf
from src.modules.plugins.pdf import compress_pdf
from src.utils.pdf_jbig2 import JBIG2_DPI, compress_as_jbig2
from telethon.events import CallbackQuery


class PdfJbig2Test(TestCase):
    @skipUnless(which('gs') and which('jbig2'), 'requires Ghostscript and jbig2enc')
    def test_rasterizes_in_order_across_batches(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / 'source.pdf', root / 'output.pdf'
            with pymupdf.open() as pdf:
                for index in range(17):
                    page = pdf.new_page(width=144 + index, height=216)
                    page.draw_rect(pymupdf.Rect(12, 12, 40, 40), color=None, fill=(0.75,) * 3)
                pdf.save(source)
            for dpi in JBIG2_DPI:
                with self.subTest(dpi=dpi):
                    compress_as_jbig2(source, output, dpi)
                    with pymupdf.open(output) as pdf:
                        assert len(pdf) == 17
                        for index, page in enumerate(pdf):
                            assert (page.rect.width, page.rect.height) == (144 + index, 216)
                            xref, _, width, height, *_ = page.get_images()[0]
                            assert abs(width - (144 + index) * dpi / 72) < 1
                            assert height == 3 * dpi
                            assert pdf.xref_get_key(xref, 'Filter')[1] == '/JBIG2Decode'
                            if index in (0, 16):
                                pixels = page.get_pixmap(colorspace=pymupdf.csGRAY)
                                assert pixels.pixel(20, 20) == (0,)
                                assert pixels.pixel(45, 45) == (255,)
                    assert set(root.iterdir()) == {source, output}


class PdfJbig2MenuTest(IsolatedAsyncioTestCase):
    async def test_opens_resolution_picker_and_rejects_unknown_resolution(self) -> None:
        event = Mock(spec=CallbackQuery.Event, data=b'm|pdf_compress|jbig2', edit=AsyncMock())
        with patch('src.modules.plugins.pdf.get_reply_message') as reply:
            await compress_pdf(event)
            buttons = event.edit.await_args.kwargs['buttons']
            assert [row[0].data for row in buttons] == [
                b'm|pdf_compress|jbig2|300',
                b'm|pdf_compress|jbig2|200',
                b'm|pdf_compress|jbig2|150',
            ]
            event.data = b'm|pdf_compress|jbig2|600'
            await compress_pdf(event)
            reply.assert_not_called()
