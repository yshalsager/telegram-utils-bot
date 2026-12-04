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
from unittest.mock import patch

from src.utils.cyberdrop import (
    collect_cyberdrop_files,
    download_with_cyberdrop,
    extract_cyberdrop_url,
)

FAKE_CLI = """
import json, os, subprocess, sys, time
from pathlib import Path
from urllib.parse import urlsplit
appdata = Path(os.environ['CDL_APPDATA_FOLDER'])
config = json.loads((appdata / 'config.yaml').read_text())
assert config['auth'] == {} and config['cookies'] is None
assert config['ui']['mode'] == 'disabled' and config['preallocate'] is False
assert 'CDL_UNRELATED' not in os.environ
assert sys.stdin.read() == ''
output = Path(config['download_folder'])
manifest = appdata / 'downloader.results.jsonl'
mode = urlsplit(sys.argv[2]).path.strip('/')
if mode == 'empty':
    sys.exit(0)
if mode == 'large':
    (output / 'incomplete.part').write_bytes(b'x' * 10000)
    time.sleep(60)
for index in range(3 if mode == 'multiple' else 1):
    path = output / f'result-{index}.txt'
    path.write_text('ok')
    with manifest.open('a') as records:
        records.write(json.dumps({'downloaded': True, 'path': str(path)}) + '\\n')
if mode == 'partial':
    with manifest.open('a') as records:
        records.write(json.dumps({'downloaded': False}) + '\\n')
if mode == 'errors':
    (appdata / 'scrape_errors.csv').write_text('url,error\\nexample,error\\n')
if mode == 'failed':
    sys.exit(1)
if mode in ('slow', 'orphan'):
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    (appdata.parent / 'child.pid').write_text(str(child.pid))
    if mode == 'orphan':
        sys.exit(1)
    time.sleep(60)
"""


class CyberdropHelpersTest(TestCase):
    def test_extracts_one_public_url_only(self) -> None:
        assert (
            extract_cyberdrop_url('Download https://example.org/album')
            == 'https://example.org/album'
        )
        for text in (
            '/etc/passwd',
            'file:///etc/passwd',
            'https://localhost/a',
            'http://127.0.0.1/a',
            'http://[::1]/a',
            'http://192.168.1.1/a',
            'http://169.254.169.254/a',
            'https://user:password@example.org/a',
            'https://example.org:invalid/a',
            'https://example.org/a https://example.org/b',
            'https://[bad/a',
        ):
            assert extract_cyberdrop_url(text) is None, text

    def test_collects_completed_files_only_and_deduplicates(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            complete, partial, empty = root / 'file.txt', root / 'file.part', root / 'empty.txt'
            complete.write_text('complete')
            partial.write_text('partial')
            empty.touch()
            fragments = root / 'stream.cdl_hls'
            fragments.mkdir()
            segment = fragments / 'segment.ts'
            segment.write_text('segment')
            manifest = root / 'results.jsonl'
            records = [
                {'downloaded': True, 'path': str(p)}
                for p in (complete, complete, partial, empty, segment)
            ]
            manifest.write_text(
                ''.join(json.dumps(record) + '\n' for record in records) + '{"unfinished":'
            )
            paths, skipped = collect_cyberdrop_files(manifest, root)
            assert paths == [complete.resolve()]
            assert skipped

    def test_truncated_unicode_record_preserves_completed_files(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            complete = root / 'file.txt'
            complete.write_text('complete')
            manifest = root / 'results.jsonl'
            record = json.dumps({'downloaded': True, 'path': str(complete)}) + '\n'
            manifest.write_bytes(record.encode() + b'{"filename":"\xd8')
            paths, skipped = collect_cyberdrop_files(manifest, root)
            assert paths == [complete.resolve()]
            assert not skipped

    def test_completed_files_in_part_named_folders_are_kept(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'backup.part'
            folder.mkdir()
            complete = folder / 'image.jpg'
            complete.write_bytes(b'complete')
            manifest = root / 'results.jsonl'
            manifest.write_text(json.dumps({'downloaded': True, 'path': str(complete)}) + '\n')
            paths, skipped = collect_cyberdrop_files(manifest, root)
            assert paths == [complete.resolve()]
            assert not skipped

    def test_rejects_paths_outside_output_and_symlinks(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'files'
            output.mkdir()
            outside = root / 'secret.txt'
            outside.write_text('not a download')
            link = output / 'link.txt'
            link.symlink_to(outside)
            manifest = root / 'results.jsonl'
            for path in (outside, link):
                manifest.write_text(json.dumps({'downloaded': True, 'path': str(path)}) + '\n')
                with self.assertRaises(ValueError):  # noqa: PT027
                    collect_cyberdrop_files(manifest, output)


class CyberdropDownloadTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.jobs = self.root / 'jobs'
        self.jobs.mkdir()
        self.cli = self.root / 'cyberdrop-dl'
        self.cli.write_text(f'#!{sys.executable}\n' + FAKE_CLI)
        self.cli.chmod(0o700)
        for name, value in (
            ('TMP_DIR', self.jobs),
            ('MIN_FREE_BYTES', 0),
            ('job_slot', asyncio.Semaphore(1)),
        ):
            replacement = patch(f'src.utils.cyberdrop.{name}', value)
            replacement.start()
            self.addCleanup(replacement.stop)
        executable = patch('src.utils.cyberdrop.which', return_value=str(self.cli))
        executable.start()
        self.addCleanup(executable.stop)

    async def test_success_and_cleanup_keep_state_private(self) -> None:
        with patch.dict(os.environ, {'CDL_UNRELATED': 'must not reach child'}):
            async with download_with_cyberdrop('https://example.org/success') as (files, warning):
                assert len(files) == 1
                assert files[0].read_text() == 'ok'
                assert not warning
                assert files[0].parents[1].stat().st_mode & 0o777 == 0o700
                output = files[0]
        assert not output.exists()
        assert not list(self.jobs.iterdir())

    async def test_exit_zero_with_no_files_is_failure(self) -> None:
        with self.assertRaises(RuntimeError):  # noqa: PT027
            async with download_with_cyberdrop('https://example.org/empty'):
                self.fail('empty run was accepted')
        assert not list(self.jobs.iterdir())

    async def test_partial_failures_preserve_completed_files(self) -> None:
        for mode in ('partial', 'errors', 'failed'):
            async with download_with_cyberdrop(f'https://example.org/{mode}') as (files, warning):
                assert len(files) == 1
                assert warning

    async def test_final_file_count_and_total_size_limits(self) -> None:
        for limit in ('MAX_FILES', 'MAX_JOB_BYTES'):
            with patch(f'src.utils.cyberdrop.{limit}', 1 if limit == 'MAX_FILES' else 3):
                async with download_with_cyberdrop('https://example.org/multiple') as (
                    files,
                    warning,
                ):
                    assert len(files) == 1
                    assert warning

    async def test_timeout_keeps_completed_files(self) -> None:
        with patch('src.utils.cyberdrop.MAX_SECONDS', 0.01):
            async with download_with_cyberdrop('https://example.org/slow') as (files, warning):
                assert len(files) == 1
                assert warning

    async def test_unknown_size_partial_download_hits_limit(self) -> None:
        with (
            patch('src.utils.cyberdrop.MAX_FILE_BYTES', 4000),
            self.assertRaises(RuntimeError),  # noqa: PT027
        ):
            async with download_with_cyberdrop('https://example.org/large'):
                self.fail('oversized partial download was accepted')
        assert not list(self.jobs.iterdir())

    async def test_missing_tool_does_not_create_workspace(self) -> None:
        with (
            patch('src.utils.cyberdrop.which', return_value=None),
            self.assertRaises(RuntimeError),  # noqa: PT027
        ):
            async with download_with_cyberdrop('https://example.org/success'):
                self.fail('missing executable was accepted')
        assert not list(self.jobs.iterdir())

    async def test_disappearing_partial_files_do_not_abort_monitor(self) -> None:
        original = Path.lstat
        disappeared = []

        def lstat(path, **kwargs):
            if path.name == 'incomplete.part' and not disappeared:
                disappeared.append(path)
                raise FileNotFoundError
            return original(path, **kwargs)

        with (
            patch.object(Path, 'lstat', lstat),
            patch('src.utils.cyberdrop.MAX_FILE_BYTES', 4000),
            self.assertRaises(RuntimeError),  # noqa: PT027
        ):
            async with download_with_cyberdrop('https://example.org/large'):
                self.fail('oversized download was accepted')
        assert disappeared
        assert not list(self.jobs.iterdir())

    async def test_low_disk_space_does_not_start_downloader(self) -> None:
        with (
            patch('src.utils.cyberdrop.MIN_FREE_BYTES', 1),
            patch('src.utils.cyberdrop.disk_usage', return_value=SimpleNamespace(free=0)),
            patch('src.utils.cyberdrop.create_subprocess_exec') as start,
            self.assertRaises(RuntimeError),  # noqa: PT027
        ):
            async with download_with_cyberdrop('https://example.org/success'):
                self.fail('download started without disk space')
        start.assert_not_called()

    async def test_cancellation_kills_children_before_workspace_cleanup(self) -> None:
        async def download():
            async with download_with_cyberdrop('https://example.org/slow'):
                self.fail('slow download unexpectedly completed')

        task = asyncio.create_task(download())
        try:
            for _ in range(100):
                pid_files = list(self.jobs.glob('*/child.pid'))
                if pid_files:
                    break
                await asyncio.sleep(0.01)
            assert pid_files
            child_pid = int(pid_files[0].read_text())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):  # noqa: PT027
                await task
        status = subprocess.run(  # noqa: S603
            ['/bin/ps', '-p', str(child_pid), '-o', 'stat='],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        assert not status or status.startswith('Z')
        assert not list(self.jobs.iterdir())

    async def test_exited_downloader_does_not_leave_children_running(self) -> None:
        async with download_with_cyberdrop('https://example.org/orphan') as (files, warning):
            child_pid = int((files[0].parents[1] / 'child.pid').read_text())
            try:
                assert warning
                status = subprocess.run(  # noqa: S603
                    ['/bin/ps', '-p', str(child_pid), '-o', 'stat='],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
                assert not status or status.startswith('Z')
            finally:
                with suppress(ProcessLookupError):
                    os.kill(child_pid, SIGKILL)
        assert not list(self.jobs.iterdir())

    async def test_only_one_job_including_upload_phase_runs_at_a_time(self) -> None:
        async with download_with_cyberdrop('https://example.org/success') as (files, _):
            first = files[0].parents[1]
            other = asyncio.create_task(self.complete_download())
            await asyncio.sleep(0.05)
            assert [path.resolve() for path in self.jobs.iterdir()] == [first]
        await other
        assert not list(self.jobs.iterdir())

    async def complete_download(self) -> None:
        async with download_with_cyberdrop('https://example.org/success') as (files, _):
            assert files
