from asyncio import Lock
from contextlib import asynccontextmanager
from pathlib import Path
from shlex import split
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

import pymupdf
from PIL import Image
from src.modules.plugins.pdf import PDF, sumoocr_ocr
from src.utils.i18n import t
from src.utils.sumoocr import ocr_to_text
from telethon.events import NewMessage


class SumoOCRWorkerTest(TestCase):
    def setUp(self) -> None:
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.output = self.root / 'out.txt'

    def test_selected_pdf_pages_are_rendered_and_labeled(self) -> None:
        path = self.root / 'input.pdf'
        with pymupdf.open() as pdf:
            for size in (200, 300, 2400):
                pdf.new_page(width=size, height=size)
            pdf.save(path)
        with patch('src.utils.sumoocr.SumoOCR') as model:
            model.return_value.read_text.side_effect = lambda image: f'Raster width {image.width}'
            ocr_to_text(path, self.output, '3,1,3')
            model.assert_called_once_with(threads=1)
        assert self.output.read_text().splitlines() == [
            f'--- {t("sumoocr_page", number=1)} ---',
            'Raster width 400',
            '',
            f'--- {t("sumoocr_page", number=3)} ---',
            'Raster width 2400',
            '',
        ]

    def test_image_transparency_and_selection(self) -> None:
        path = self.root / 'input.png'
        Image.new('RGBA', (20, 10), (0, 0, 0, 0)).save(path)
        with patch('src.utils.sumoocr.SumoOCR') as model:
            with self.assertRaises(ValueError):  # noqa: PT027
                ocr_to_text(path, self.output, '2')
            model.assert_not_called()
            engine = model.return_value
            engine.read_text.return_value = 'Example text\n'
            ocr_to_text(path, self.output, '')
            assert engine.read_text.call_args.args[0].getpixel((0, 0)) == (255, 255, 255)
        assert self.output.read_text() == 'Example text'

    def test_password_protected_pdf_rejected(self) -> None:
        path = self.root / 'locked.pdf'
        with pymupdf.open() as pdf:
            pdf.new_page()
            pdf.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw='secret')  # ty: ignore[unresolved-attribute]
        with patch('src.utils.sumoocr.SumoOCR') as model:
            with self.assertRaises(ValueError) as error:  # noqa: PT027
                ocr_to_text(path, self.output, '')
            assert str(error.exception) == t('sumoocr_invalid_pdf')
            model.assert_not_called()


class SumoOCRCommandTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.message = SimpleNamespace(
            photo=None, file=SimpleNamespace(ext='.pdf', mime_type='application/pdf')
        )
        self.progress = SimpleNamespace(edit=AsyncMock())
        self.upload = AsyncMock()
        self.run_worker = AsyncMock(side_effect=self.write_output)

        @asynccontextmanager
        async def download(event, message, progress, *, temp_dir):
            source = temp_dir / f'input file{message.file.ext}'
            source.touch()
            yield source

        for name, value in (
            ('TMP_DIR', self.root),
            ('sumoocr_lock', Lock()),
            ('get_reply_message', AsyncMock(return_value=self.message)),
            ('send_progress_message', AsyncMock(return_value=self.progress)),
            ('get_download_name', Mock(return_value=Path("an invoice's file.pdf"))),
            ('download_to_temp_file', download),
            ('run_command', self.run_worker),
            ('upload_file_and_cleanup', self.upload),
        ):
            patcher = patch(f'src.modules.plugins.pdf.{name}', value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def write_output(self, command, **kwargs):
        Path(split(command)[4]).write_text('Recognized text')
        return '', 0

    def event(self, caption='/sumoocr', *, attached=False):
        return Mock(
            spec=NewMessage.Event,
            message=SimpleNamespace(
                photo=None,
                file=self.message.file if attached else None,
                raw_text=caption,
            ),
        )

    async def test_reply_to_pdf_uploads_text_and_cleans_workspace(self) -> None:
        event = self.event('/sumoocr 1, 3-5')
        command = PDF.commands['sumoocr']
        assert command.condition(event, self.message)
        assert command.pattern.fullmatch(event.message.raw_text)
        await sumoocr_ocr(event)
        assert self.run_worker.await_args
        args = split(self.run_worker.await_args.args[0])
        assert args[1:3] == ['-m', 'src.utils.sumoocr']
        assert Path(args[3]).name == 'input file.pdf'
        assert args[5] == '--selection=1, 3-5'
        self.upload.assert_awaited_once()
        assert self.upload.await_args
        assert self.upload.await_args.args[1].name == "an invoice's file.sumoocr.txt"
        assert self.upload.await_args.kwargs['force_document']
        assert not list(self.root.iterdir())

    async def test_attached_photo_is_accepted(self) -> None:
        self.message.file = SimpleNamespace(ext='.jpg', mime_type='image/jpeg')
        event = self.event(attached=True)
        event.message.photo = object()
        assert PDF.commands['sumoocr'].condition(event, None)
        await sumoocr_ocr(event)
        assert self.run_worker.await_args
        assert Path(split(self.run_worker.await_args.args[0])[3]).suffix == '.jpg'
        self.upload.assert_awaited_once()

    async def test_worker_failure_does_not_upload_partial_output(self) -> None:
        async def fail(command, **kwargs):
            await self.write_output(command, **kwargs)
            return 'Cannot read <file>', 1

        self.run_worker.side_effect = fail
        await sumoocr_ocr(self.event())
        self.upload.assert_not_awaited()
        assert 'Cannot read &lt;file&gt;' in self.progress.edit.await_args.args[0]
        assert not list(self.root.iterdir())
