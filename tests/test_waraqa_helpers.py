import asyncio
import json
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from signal import SIGKILL
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from PIL import Image
from src.utils.pdf import select_pages
from src.utils.waraqa import convert_with_waraqa, main

FAKE_WORKER = """
import json, subprocess, sys, time
from pathlib import Path
input_file, output = Path(sys.argv[1]), Path(sys.argv[2])
mode = input_file.stem
if mode == 'failed':
    print('OCR failed', flush=True)
    sys.exit(1)
if mode == 'empty':
    (output / 'outputs.json').write_text('[]')
    sys.exit(0)
paths = []
for name in ('book.txt', 'book.docx', 'book.epub', 'searchable.pdf'):
    path = output / name
    path.write_text('output')
    paths.append(str(path))
if mode == 'escaped':
    paths = [str(input_file)]
if mode == 'symlink':
    paths[0] = str(output / 'link.txt')
    Path(paths[0]).symlink_to(input_file)
if mode == 'unexpected':
    paths = [str(output / 'progress.txt')]
if mode == 'no_pdf':
    paths.pop()
(output / 'outputs.json').write_text(json.dumps(paths))
(output / 'progress.txt').write_text('1')
if mode in ('slow', 'orphan'):
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    (output / 'child.pid').write_text(str(child.pid))
    if mode == 'orphan':
        sys.exit(1)
    time.sleep(60)
"""


class WaraqaPageSelectionTest(TestCase):
    def test_selects_one_based_pages_without_duplicates(self) -> None:
        assert select_pages('', 3) == [1, 2, 3]
        assert select_pages('3,1-2 2', 5) == [1, 2, 3]
        assert select_pages('101-103', 200) == [101, 102, 103]

    def test_rejects_bad_ranges_and_empty_documents(self) -> None:
        for selection, total in (('0', 5), ('2-1', 5), ('6', 5), ('1--3', 5), ('text', 5), ('', 0)):
            with self.subTest(selection=selection, total=total), self.assertRaises(ValueError):  # noqa: PT027
                select_pages(selection, total)

    def test_books_and_selections_can_exceed_one_hundred_pages(self) -> None:
        assert select_pages('', 250) == list(range(1, 251))
        assert select_pages('1-100,102-200', 200) == [*range(1, 101), *range(102, 201)]

    def test_rejects_out_of_bounds_ranges_before_expansion(self) -> None:
        with self.assertRaises(ValueError):  # noqa: PT027
            select_pages('1-1000000000', 50)


class WaraqaImageWorkerTest(TestCase):
    def run_image(self, root, source, check):
        output = root / 'output'
        output.mkdir()

        def convert(input_file, output_dir, **kwargs):
            with Image.open(input_file) as normalized:
                assert normalized.mode == 'RGB'
                check(normalized)
            assert kwargs['pages'] == [1]
            return SimpleNamespace(
                text=output_dir / 'book.txt',
                docx=output_dir / 'book.docx',
                epub=output_dir / 'book.epub',
                searchable_pdf=None,
            )

        with (
            patch('sys.argv', ['waraqa', str(source), str(output), '--title=صورة', '--pages', '1']),
            patch('waraqa.book.convert', side_effect=convert) as converter,
        ):
            main()
            converter.assert_called_once()
        assert len(json.loads((output / 'outputs.json').read_text())) == 3

    def test_transparent_image_is_composited_on_white(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'transparent.png'
            image = Image.new('RGBA', (2, 1), (0, 0, 0, 0))
            image.putpixel((1, 0), (0, 0, 0, 255))
            image.save(source)

            def check(normalized):
                assert normalized.getpixel((0, 0)) == (255, 255, 255)
                assert normalized.getpixel((1, 0)) == (0, 0, 0)

            self.run_image(root, source, check)

    def test_photo_exif_orientation_is_applied(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'photo.jpg'
            exif = Image.Exif()
            exif[274] = 6
            Image.new('RGB', (20, 30), 'white').save(source, exif=exif)

            def check(normalized):
                assert normalized.size == (30, 20)

            self.run_image(root, source, check)

    def test_turath_replaces_only_the_reader(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'book.pdf'
            args = [
                'waraqa',
                str(source),
                str(root),
                '--title=كتاب',
                '--model=turath',
                '--pages',
                '1',
            ]
            with (
                patch('sys.argv', args),
                patch(
                    'huggingface_hub.hf_hub_download', return_value='/cache/turath.onnx'
                ) as download,
                patch('waraqa.book.resolve_model_paths') as resolve,
                patch(
                    'waraqa.book.convert',
                    return_value=SimpleNamespace(
                        text=root / 'book.txt',
                        docx=None,
                        epub=None,
                        searchable_pdf=None,
                    ),
                ) as convert,
            ):
                main()
            download.assert_called_once_with(
                'manny8777/waraqa-turath-h96',
                'waraqa-turath-h96.onnx',
                revision='cd407b46407c6b05a049a2756741f371dce5354b',
            )
            resolve.assert_called_once_with(reader_path='/cache/turath.onnx')
            assert convert.call_args.kwargs['model_paths'] is resolve.return_value

    def test_invalid_image_is_rejected_before_conversion(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'invalid.png'
            source.write_bytes(b'not an image')
            output = root / 'output'
            output.mkdir()
            with (
                patch(
                    'sys.argv',
                    ['waraqa', str(source), str(output), '--title=image', '--pages', '1'],
                ),
                patch('waraqa.book.convert') as converter,
                self.assertRaises(OSError),  # noqa: PT027
            ):
                main()
            converter.assert_not_called()


class WaraqaWorkerTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / 'output'
        self.progress = AsyncMock()
        spawn = asyncio.create_subprocess_exec

        async def start(*args, **kwargs):
            assert args[:3] == (sys.executable, '-m', 'src.utils.waraqa')
            return await spawn(sys.executable, '-c', FAKE_WORKER, *args[3:5], **kwargs)

        replacement = patch('src.utils.waraqa.asyncio.create_subprocess_exec', side_effect=start)
        replacement.start()
        self.addCleanup(replacement.stop)

    async def convert(self, mode, *, timeout=10):
        input_file = self.root / f'{mode}.pdf'
        input_file.write_text('input')
        return await convert_with_waraqa(
            input_file, self.output, [1], 'كتاب', self.progress, timeout=timeout
        )

    def assert_child_stopped(self, pid):
        status = subprocess.run(  # noqa: S603
            ['/bin/ps', '-p', str(pid), '-o', 'stat='],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        assert not status or status.startswith('Z')

    async def test_returns_selected_outputs_and_progress(self) -> None:
        files = await self.convert('success')
        assert [path.name for path in files] == [
            'book.txt',
            'book.docx',
            'book.epub',
            'searchable.pdf',
        ]
        self.progress.assert_awaited_once_with(1)
        assert (self.root / 'success.pdf').read_text() == 'input'

    async def test_searchable_pdf_is_optional(self) -> None:
        files = await self.convert('no_pdf')
        assert len(files) == 3

    async def test_nonzero_exit_reports_worker_error(self) -> None:
        with self.assertRaisesRegex(RuntimeError, 'OCR failed'):  # noqa: PT027
            await self.convert('failed')

    async def test_empty_results_are_not_success(self) -> None:
        with self.assertRaises(RuntimeError):  # noqa: PT027
            await self.convert('empty')

    async def test_rejects_escaped_symlink_and_unexpected_outputs(self) -> None:
        for mode in ('escaped', 'symlink', 'unexpected'):
            with self.subTest(mode=mode), self.assertRaises(ValueError):  # noqa: PT027
                await self.convert(mode)
            self.output.rename(self.root / mode)

    async def test_timeout_stops_worker_and_children(self) -> None:
        try:
            with self.assertRaises(TimeoutError):  # noqa: PT027
                await self.convert('slow', timeout=1)
            self.assert_child_stopped(int((self.output / 'child.pid').read_text()))
        finally:
            self.stop_child()

    async def test_cancellation_stops_worker_and_children(self) -> None:
        task = asyncio.create_task(self.convert('slow'))
        try:
            for _ in range(100):
                if (self.output / 'child.pid').exists():
                    break
                await asyncio.sleep(0.01)
            assert (self.output / 'child.pid').exists()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):  # noqa: PT027
                await task
            self.assert_child_stopped(int((self.output / 'child.pid').read_text()))
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            self.stop_child()

    async def test_exited_parent_does_not_leave_children_running(self) -> None:
        try:
            with self.assertRaises(RuntimeError):  # noqa: PT027
                await self.convert('orphan')
            self.assert_child_stopped(int((self.output / 'child.pid').read_text()))
        finally:
            self.stop_child()

    def stop_child(self):
        pid_file = self.output / 'child.pid'
        if pid_file.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), SIGKILL)
