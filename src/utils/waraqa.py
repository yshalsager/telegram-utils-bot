import argparse
import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from os import killpg
from pathlib import Path
from signal import SIGKILL
from sys import executable

from src import PARENT_DIR
from src.utils.i18n import t

TIMEOUT_SECONDS = 3600
job_slot = asyncio.Semaphore(1)


async def convert_with_waraqa(
    input_file: Path,
    output_dir: Path,
    pages: list[int],
    title: str,
    progress: Callable[[int], Awaitable[None]],
    *,
    model: str = 'standard',
) -> list[Path]:
    output_dir.mkdir()
    progress_file = output_dir / 'progress.txt'
    with (output_dir / 'worker.log').open('w+b') as log:
        process = await asyncio.create_subprocess_exec(
            executable,
            '-m',
            'src.utils.waraqa',
            str(input_file),
            str(output_dir),
            f'--title={title}',
            f'--model={model}',
            '--pages',
            *map(str, pages),
            cwd=PARENT_DIR,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        waiter = asyncio.create_task(process.wait())
        completed = 0
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                while not waiter.done():
                    await asyncio.wait((waiter,), timeout=2)
                    if progress_file.exists():
                        text = progress_file.read_text()
                        if text.isdecimal() and int(text) > completed:
                            completed = int(text)
                            await progress(completed)
        finally:
            with suppress(ProcessLookupError):
                killpg(process.pid, SIGKILL)
            await waiter
        if process.returncode != 0:
            log.seek(max(0, log.tell() - 3000))
            raise RuntimeError(log.read().decode(errors='replace') or t('failed_to_ocr_pdf'))
    files = []
    for name in json.loads((output_dir / 'outputs.json').read_text()):
        source = output_dir / name
        path = source.resolve()
        if (
            source.is_symlink()
            or not path.is_relative_to(output_dir.resolve())
            or path.name not in ('book.txt', 'book.docx', 'book.epub', 'searchable.pdf')
        ):
            raise ValueError('Invalid Waraqa output path')
        if path.is_file() and path.stat().st_size:
            files.append(path)
    if not files:
        raise RuntimeError(t('failed_to_ocr_pdf'))
    return files


def main() -> None:
    from waraqa.book import convert, resolve_model_paths  # noqa: PLC0415

    parser = argparse.ArgumentParser()
    parser.add_argument('input_file', type=Path)
    parser.add_argument('output_dir', type=Path)
    parser.add_argument('--title', required=True)
    parser.add_argument('--pages', nargs='+', type=int, required=True)
    parser.add_argument('--model', choices=('standard', 'turath'), default='standard')
    args = parser.parse_args()
    if args.input_file.suffix.lower() != '.pdf':
        from PIL import Image, ImageOps  # noqa: PLC0415

        with Image.open(args.input_file) as image:
            pixels = ImageOps.exif_transpose(image).convert('RGBA')
            background = Image.new('RGBA', pixels.size, 'white')
            background.alpha_composite(pixels)
            args.input_file = args.output_dir / 'input.png'
            background.convert('RGB').save(args.input_file)
    model_paths = None
    if args.model == 'turath':
        from huggingface_hub import hf_hub_download  # noqa: PLC0415

        reader = hf_hub_download(
            'manny8777/waraqa-turath-h96',
            'waraqa-turath-h96.onnx',
            revision='cd407b46407c6b05a049a2756741f371dce5354b',
        )
        model_paths = resolve_model_paths(reader_path=reader)
    result = convert(
        args.input_file,
        args.output_dir,
        pages=args.pages,
        title=args.title,
        workers=2,
        model_paths=model_paths,
        page_breaks=True,
        progress=lambda done, _: (args.output_dir / 'progress.txt').write_text(str(done + 1)),
    )
    paths = [result.text, result.docx, result.epub, result.searchable_pdf]
    (args.output_dir / 'outputs.json').write_text(json.dumps([str(path) for path in paths if path]))


if __name__ == '__main__':
    main()
