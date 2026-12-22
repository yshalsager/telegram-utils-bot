from asyncio import Semaphore, create_subprocess_exec, create_task, wait
from asyncio.subprocess import DEVNULL
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from ipaddress import ip_address
from os import environ, killpg
from pathlib import Path
from shutil import disk_usage, which
from signal import SIGKILL
from stat import S_ISREG
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

import meteorjson

from src import TMP_DIR
from src.utils.i18n import t
from src.utils.patterns import extract_urls

MAX_FILES = 20
MAX_FILE_BYTES = 2_000_000_000
MAX_JOB_BYTES = 8 * 1024**3
MIN_FREE_BYTES = 10 * 1024**3
MAX_SECONDS = 30 * 60
job_slot = Semaphore(1)


def extract_cyberdrop_url(text: str) -> str | None:
    urls = extract_urls(text)
    if len(urls) != 1:
        return None
    url = urls[0]
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not host or parsed.username or parsed.password:
        return None
    if host == 'localhost' or host.endswith(('.localhost', '.local')):
        return None
    try:
        if not ip_address(host).is_global:
            return None
    except ValueError:
        pass
    return url


def collect_cyberdrop_files(manifest: Path, output_dir: Path) -> tuple[list[Path], bool]:
    paths = []
    skipped = False
    if not manifest.exists():
        return paths, skipped
    with manifest.open('rb') as records:
        for line in records:
            try:
                record = meteorjson.loads(line)
            except meteorjson.JSONDecodeError:
                if not line.endswith(b'\n'):
                    break
                raise
            if record.get('downloaded') is not True:
                skipped = True
                continue
            source = Path(record['path'])
            path = source.resolve()
            if source.is_symlink() or not path.is_relative_to(output_dir.resolve()):
                raise ValueError('Invalid Cyberdrop download path')
            if path in paths:
                continue
            if (
                path.is_file()
                and not path.name.endswith('.part')
                and not any(
                    part.endswith('.cdl_hls')
                    for part in path.relative_to(output_dir.resolve()).parts
                )
                and 0 < path.stat().st_size <= MAX_FILE_BYTES
            ):
                paths.append(path)
            else:
                skipped = True
    return paths, skipped


async def run_cyberdrop(executable: str, url: str, job: Path) -> tuple[int, str]:
    env = {key: value for key, value in environ.items() if not key.startswith('CDL_')}
    env['CDL_APPDATA_FOLDER'] = str(job / 'appdata')
    with (job / 'process.log').open('wb') as log:
        process = await create_subprocess_exec(
            executable,
            'download',
            url,
            cwd=job,
            env=env,
            stdin=DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        waiter = create_task(process.wait())
        warning = ''
        deadline = monotonic() + MAX_SECONDS
        try:
            while not waiter.done():
                done, _ = await wait((waiter,), timeout=0.5)
                if done:
                    break
                paths, _ = collect_cyberdrop_files(
                    job / 'appdata/downloader.results.jsonl', job / 'files'
                )
                sizes = []
                for path in job.rglob('*'):
                    with suppress(FileNotFoundError):
                        info = path.lstat()
                        if S_ISREG(info.st_mode):
                            sizes.append(info.st_size)
                if (
                    len(paths) >= MAX_FILES
                    or sum(sizes) >= MAX_JOB_BYTES
                    or max(sizes, default=0) > MAX_FILE_BYTES
                    or disk_usage(job).free < MIN_FREE_BYTES
                    or monotonic() >= deadline
                ):
                    warning = t('cyberdrop_limit_reached')
                    break
        finally:
            with suppress(ProcessLookupError):
                killpg(process.pid, SIGKILL)
            await waiter
    return waiter.result(), warning


@asynccontextmanager
async def download_with_cyberdrop(url: str) -> AsyncIterator[tuple[list[Path], str]]:
    if extract_cyberdrop_url(url) != url:
        raise ValueError(t('no_valid_url_found'))
    executable = which('cyberdrop-dl')
    if not executable:
        raise RuntimeError(t('cyberdrop_not_installed'))
    async with job_slot:
        with TemporaryDirectory(dir=TMP_DIR, prefix='cyberdrop-') as directory:
            job = Path(directory)
            output_dir, appdata = job / 'files', job / 'appdata'
            output_dir.mkdir()
            appdata.mkdir()
            manifest = appdata / 'downloader.results.jsonl'
            config = {
                'download_folder': str(output_dir),
                'dump_json': True,
                'preallocate': False,
                'update_check': False,
                'ui': {'mode': 'disabled'},
                'logs': {
                    'level': 'WARNING',
                    'http_traffic': False,
                    'folder': str(appdata),
                    'files': {'main': str(appdata / 'downloader.log')},
                },
                'cookies': None,
                'auth': {},
                'downloads': {
                    'concurrency': 2,
                    'concurrency_per_domain': 1,
                    'concurrent_segments': 2,
                },
                'network': {'rate_limit': 2},
                'hashing': {'mode': 'off', 'dedupe': {'enabled': False}},
                'sort': {'enabled': False},
                'min_free_space': MIN_FREE_BYTES,
                'max_children': {
                    'album': MAX_FILES,
                    'profile': MAX_FILES,
                    'forum': MAX_FILES,
                    'forum_post': MAX_FILES,
                },
                'filters': {
                    'sizes': {
                        kind: {'max': MAX_FILE_BYTES}
                        for kind in ('image', 'video', 'audio', 'non_media')
                    }
                },
            }
            (appdata / 'config.yaml').write_bytes(meteorjson.dumps(config))
            if disk_usage(job).free < MIN_FREE_BYTES:
                raise RuntimeError(t('cyberdrop_low_space'))
            code, warning = await run_cyberdrop(executable, url, job)
            paths, skipped = collect_cyberdrop_files(manifest, output_dir)
            errors = any(
                (appdata / name).exists()
                for name in ('download_errors.csv', 'scrape_errors.csv', 'unsupported.csv')
            )
            selected = []
            total = 0
            for path in paths:
                if len(selected) >= MAX_FILES or total + path.stat().st_size > MAX_JOB_BYTES:
                    warning = t('cyberdrop_limit_reached')
                    break
                selected.append(path)
                total += path.stat().st_size
            if not selected:
                raise RuntimeError(warning or t('cyberdrop_no_files'))
            if not warning and (code != 0 or skipped or errors):
                warning = t('cyberdrop_partial')
            yield selected, warning
