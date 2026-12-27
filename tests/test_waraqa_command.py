import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import pymupdf
from PIL import Image
from src.modules.plugins.pdf import PDF, waraqa_ocr
from telethon.events import CallbackQuery, NewMessage


class WaraqaCommandTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.jobs = self.root / 'jobs'
        self.jobs.mkdir()
        self.input = self.root / 'input.pdf'
        with pymupdf.open() as doc:
            for _ in range(3):
                doc.new_page()
            doc.save(self.input)
        self.progress = SimpleNamespace(edit=AsyncMock())
        self.message = SimpleNamespace(
            photo=None, file=SimpleNamespace(ext='.pdf', mime_type='application/pdf')
        )
        self.download_options = []
        self.upload = AsyncMock()
        self.convert = AsyncMock(side_effect=self.make_outputs)
        self.permissions = Mock(has_permission=Mock(return_value=False))
        self.client = SimpleNamespace(permission_manager=self.permissions)

        @asynccontextmanager
        async def download(*args, **kwargs):
            self.download_options.append(kwargs)
            yield self.input

        for name, value in (
            ('TMP_DIR', self.jobs),
            ('waraqa_job_slot', asyncio.Semaphore(1)),
            ('get_reply_message', AsyncMock(return_value=self.message)),
            ('send_progress_message', AsyncMock(return_value=self.progress)),
            ('download_to_temp_file', download),
            ('get_download_name', Mock(return_value=Path('كتاب.pdf'))),
            ('convert_with_waraqa', self.convert),
            ('upload_file_and_cleanup', self.upload),
        ):
            replacement = patch(f'src.modules.plugins.pdf.{name}', value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def event(self, selection=''):
        return Mock(
            spec=NewMessage.Event,
            sender_id=123,
            client=self.client,
            message=SimpleNamespace(photo=None, file=None, raw_text=f'/waraqa {selection}'.strip()),
        )

    async def make_outputs(self, input_file, output_dir, pages, title, progress, *, model, timeout):
        output_dir.mkdir()
        names = ['book.txt', 'book.docx', 'book.epub']
        if input_file.suffix == '.pdf':
            names.append('searchable.pdf')
        paths = [output_dir / name for name in names]
        for path in paths:
            path.write_text('output')
        await progress(len(pages))
        return paths

    async def test_submenu_offers_both_models_before_starting_ocr(self) -> None:
        event = Mock(
            spec=CallbackQuery.Event,
            data=b'm|waraqa',
            edit=AsyncMock(),
            sender_id=123,
            client=self.client,
        )
        await PDF().handle(event, 'waraqa')
        self.convert.assert_not_awaited()
        assert [row[0].data for row in event.edit.await_args.kwargs['buttons']] == [
            b'm|waraqa|standard',
            b'm|waraqa|turath',
        ]

        for model, label in (('standard', 'waraqa'), ('turath', 'waraqa-turath')):
            with self.subTest(model=model):
                event.data = f'm|waraqa|{model}'.encode()
                await PDF().handle(event, f'waraqa|{model}')
                assert self.convert.await_args
                assert self.convert.await_args.kwargs['model'] == model
                assert self.upload.await_args_list[-4].args[1].name == f'كتاب.{label}.txt'

    async def test_timeout_matches_streamed_commands_for_each_permission_tier(self) -> None:
        for admin, bypass, seconds in (
            (False, False, 600),
            (False, True, 3600),
            (True, False, 21600),
        ):
            with self.subTest(admin=admin, bypass=bypass):
                self.permissions.has_permission.return_value = bypass
                with patch('src.modules.plugins.run.BOT_ADMINS', [123] if admin else []):
                    await waraqa_ocr(self.event())
                assert self.convert.await_args
                assert self.convert.await_args.kwargs['timeout'] == seconds

    async def test_reply_command_selects_pages_uploads_and_cleans(self) -> None:
        await waraqa_ocr(self.event('1,3'))
        assert self.convert.await_args
        assert self.convert.await_args.args[2:4] == ([1, 3], 'كتاب')
        assert self.upload.await_count == 4
        assert [call.args[1].name for call in self.upload.await_args_list] == [
            'كتاب.waraqa.txt',
            'كتاب.waraqa.docx',
            'كتاب.waraqa.epub',
            'كتاب.waraqa.pdf',
        ]
        assert all(call.kwargs['force_document'] for call in self.upload.await_args_list)
        assert not list(self.jobs.iterdir())
        assert self.input.exists()

    async def test_direct_document_and_all_pages(self) -> None:
        event = self.event()
        event.message.file = self.message.file
        await waraqa_ocr(event)
        assert self.convert.await_args
        assert self.convert.await_args.args[2] == [1, 2, 3]

    async def test_replied_image_file_is_processed_as_one_page(self) -> None:
        self.input = self.root / 'image.png'
        Image.new('RGB', (20, 30), 'white').save(self.input)
        self.message.file = SimpleNamespace(ext='.png', mime_type='image/png')
        event = self.event()
        assert PDF.commands['waraqa'].condition(event, self.message)
        await waraqa_ocr(event)
        assert self.convert.await_args
        assert self.convert.await_args.args[2] == [1]
        assert self.download_options[0]['suffix'] == '.png'
        assert self.upload.await_count == 3
        assert not list(self.jobs.iterdir())
        assert self.input.exists()

    async def test_direct_telegram_photo_is_supported(self) -> None:
        self.input = self.root / 'photo.jpg'
        Image.new('RGB', (20, 30), 'white').save(self.input)
        event = self.event()
        event.message.photo = object()
        event.message.file = SimpleNamespace(ext='.jpg', mime_type='image/jpeg')
        assert PDF.commands['waraqa'].condition(event, None)
        await waraqa_ocr(event)
        assert self.convert.await_args
        assert self.convert.await_args.args[0] == self.input
        assert self.upload.await_count == 3

    async def test_image_page_selection_is_validated(self) -> None:
        self.input = self.root / 'image.png'
        Image.new('RGB', (20, 30), 'white').save(self.input)
        self.message.file = SimpleNamespace(ext='.png', mime_type='image/png')
        await waraqa_ocr(self.event('2'))
        self.convert.assert_not_awaited()
        assert not list(self.jobs.iterdir())

    async def test_long_unicode_filenames_fit_filesystem_limits(self) -> None:
        with patch(
            'src.modules.plugins.pdf.get_download_name', return_value=Path('📚' * 100 + '.pdf')
        ):
            await waraqa_ocr(self.event())
        assert self.upload.await_count == 4
        assert all(len(call.args[1].name.encode()) < 255 for call in self.upload.await_args_list)

    async def test_invalid_page_selection_does_not_start_worker(self) -> None:
        await waraqa_ocr(self.event('4'))
        self.convert.assert_not_awaited()
        self.upload.assert_not_awaited()
        assert not list(self.jobs.iterdir())

    async def test_password_protected_pdf_does_not_start_worker(self) -> None:
        with pymupdf.open() as doc:
            doc.new_page()
            doc.save(
                self.input,
                encryption=pymupdf.PDF_ENCRYPT_AES_256,  # ty: ignore[unresolved-attribute]
                user_pw='secret',
                owner_pw='owner',
            )
        await waraqa_ocr(self.event())
        self.convert.assert_not_awaited()
        assert not list(self.jobs.iterdir())

    async def test_only_one_job_runs_including_uploads(self) -> None:
        uploading, release = asyncio.Event(), asyncio.Event()

        async def upload(*args, **kwargs):
            uploading.set()
            await release.wait()

        self.upload.side_effect = upload
        first = asyncio.create_task(waraqa_ocr(self.event()))
        await uploading.wait()
        second = asyncio.create_task(waraqa_ocr(self.event()))
        try:
            await asyncio.sleep(0.02)
            assert self.convert.await_count == 1
        finally:
            release.set()
            await asyncio.gather(first, second)
        assert self.convert.await_count == 2
        assert not list(self.jobs.iterdir())

    async def test_upload_error_cleans_workspace(self) -> None:
        self.upload.side_effect = RuntimeError('Telegram failure')
        await waraqa_ocr(self.event())
        assert 'Telegram failure' in self.progress.edit.call_args.args[0]
        assert not list(self.jobs.iterdir())

    async def test_cancellation_cleans_workspace(self) -> None:
        self.convert.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):  # noqa: PT027
            await waraqa_ocr(self.event())
        assert not list(self.jobs.iterdir())

    def test_command_supports_optional_page_selection(self) -> None:
        command = PDF.commands['waraqa']
        assert command.pattern.fullmatch('/waraqa')
        assert command.pattern.fullmatch('/waraqa 1-3,5')
        assert command.is_applicable_for_reply
