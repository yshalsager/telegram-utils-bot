from asyncio import Lock, to_thread
from contextlib import suppress
from functools import cache
from io import BytesIO
from os import getenv
from pathlib import Path
from shlex import join, quote
from shutil import rmtree
from sys import executable
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, ClassVar
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf
import regex as re
from humanize import naturalsize
from locro import ScreenAI
from telethon.events import CallbackQuery, NewMessage, StopPropagation
from telethon.tl.custom import Message

from src import PARENT_DIR, TMP_DIR
from src.modules.base import ModuleBase
from src.modules.plugins.run import get_stream_timeout, stream_shell_output
from src.utils.command import Command
from src.utils.downloads import (
    download_to_temp_file,
    get_download_name,
    safe_file_name,
    unique_file_name,
    upload_file_and_cleanup,
)
from src.utils.filters import has_pdf_file, has_photo_or_photo_file
from src.utils.i18n import t
from src.utils.pdf import select_pages
from src.utils.pdf_jbig2 import JBIG2_DPI
from src.utils.run import format_pre_block, run_command
from src.utils.telegram import (
    delete_callback_after,
    edit_or_send_as_file,
    get_reply_message,
    inline_choice_grid,
    send_progress_message,
)
from src.utils.waraqa import convert_with_waraqa
from src.utils.waraqa import job_slot as waraqa_job_slot

PDF_SAVE_KWARGS = {
    'garbage': 4,
    'deflate': True,
    'deflate_images': True,
    'deflate_fonts': True,
    'use_objstms': True,
}
PDF_PAGE_SIZES = {
    'a3': 'A3',
    'a4': 'A4',
    'a5': 'A5',
    'b5': 'ISO B5',
    'letter': 'Letter',
    'legal': 'Legal',
}
PDF_FONT_ZIP_THRESHOLD = 5
SCREENAI_OCR_PATTERN = re.compile(r'^/(screenai)\s+(ocr)(?:\s+([\d,\-\s]+))?$')
screenai_lock = Lock()
sumoocr_lock = Lock()

PDF_PERMISSION_FLAGS = [
    ('pdf_permission_print', 4),
    ('pdf_permission_copy', 16),
    ('pdf_permission_modify', 8),
    ('pdf_permission_annotate', 32),
    ('pdf_permission_forms', 256),
    ('pdf_permission_accessibility', 512),
    ('pdf_permission_assemble', 1024),
    ('pdf_permission_print_hq', 2048),
]


def clean_pdf_value(value: Any) -> str:
    return str(value or '').strip()


def format_pdf_permissions(permissions: int) -> str:
    allowed = [t(name) for name, flag in PDF_PERMISSION_FLAGS if permissions & flag]
    return ', '.join(allowed) if allowed else t('pdf_info_none')


def collect_pdf_fonts(doc: pymupdf.Document) -> list[dict[str, Any]]:
    fonts: dict[int, dict[str, Any]] = {}
    for page_number in range(doc.page_count):
        for font in doc.get_page_fonts(page_number, full=True):
            xref, ext, font_type, basefont, name, encoding, referencer = font
            item = fonts.setdefault(
                xref,
                {
                    'xref': xref,
                    'ext': ext,
                    'type': font_type,
                    'basefont': basefont,
                    'name': name,
                    'encoding': encoding,
                    'referencer': referencer,
                    'pages': set(),
                },
            )
            item['pages'].add(page_number + 1)
    return sorted(fonts.values(), key=lambda item: (str(item['basefont']).lower(), item['xref']))


def collect_pdf_image_summary(doc: pymupdf.Document) -> dict[str, Any]:
    total = 0
    total_size = 0
    digests: set[bytes] = set()
    dimensions: set[tuple[int, int]] = set()
    colorspaces: set[str] = set()
    largest = (0, 0, '')
    for page in doc:
        for image in page.get_image_info(hashes=True):
            total += 1
            total_size += int(image.get('size') or 0)
            if digest := image.get('digest'):
                digests.add(digest)
            width = int(image.get('width') or 0)
            height = int(image.get('height') or 0)
            dimensions.add((width, height))
            colorspace = clean_pdf_value(image.get('cs-name'))
            if colorspace:
                colorspaces.add(colorspace)
            if width * height > largest[0] * largest[1]:
                largest = (width, height, colorspace)
    return {
        'total': total,
        'unique': len(digests) if digests else len(dimensions),
        'dimensions': len(dimensions),
        'colorspaces': sorted(colorspaces),
        'largest': largest,
        'total_size': total_size,
    }


def summarize_page_sizes(doc: pymupdf.Document) -> list[str]:
    sizes: dict[tuple[float, float, int], int] = {}
    for page in doc:
        key = (round(page.rect.width, 2), round(page.rect.height, 2), page.rotation)
        sizes[key] = sizes.get(key, 0) + 1
    return [
        t(
            'pdf_info_page_size_item',
            width=f'{width:g}',
            height=f'{height:g}',
            rotation=rotation,
            value=count,
        )
        for (width, height, rotation), count in sorted(sizes.items())
    ]


def pdf_info_bool(value: bool) -> str:
    return t('yes') if value else t('no')


def format_pdf_info(doc: pymupdf.Document, file_name: str, file_size: int) -> str:
    lines = [
        t('pdf_info_title', file_name=file_name),
        t('pdf_info_size', size=naturalsize(file_size, binary=True)),
        t('pdf_info_pages', pages=doc.page_count),
        t('pdf_info_encrypted', value=pdf_info_bool(doc.is_encrypted)),
        t('pdf_info_password_required', value=pdf_info_bool(doc.needs_pass)),
    ]
    if doc.needs_pass:
        return '\n'.join(lines)

    metadata = doc.metadata or {}
    fonts = collect_pdf_fonts(doc)
    images = collect_pdf_image_summary(doc)
    toc_count = len(doc.get_toc())
    embedded_files = doc.embfile_count()
    lines.extend(
        [
            t('pdf_info_format', value=metadata.get('format') or t('pdf_info_unknown')),
            t('pdf_info_permissions', value=format_pdf_permissions(doc.permissions)),
            t('pdf_info_linearized', value=pdf_info_bool(doc.is_fast_webaccess)),
            t('pdf_info_repaired', value=pdf_info_bool(doc.is_repaired)),
            t('pdf_info_form_pdf', value=pdf_info_bool(doc.is_form_pdf)),
            t('pdf_info_layout', value=doc.pagelayout or t('pdf_info_unknown')),
            t('pdf_info_mode', value=doc.pagemode or t('pdf_info_unknown')),
            t('pdf_info_versions', value=doc.version_count),
            t('pdf_info_toc_entries', value=toc_count),
            t('pdf_info_embedded_files', value=embedded_files),
            '',
            t('pdf_info_metadata'),
        ]
    )
    for key in (
        'title',
        'author',
        'subject',
        'keywords',
        'creator',
        'producer',
        'creationDate',
        'modDate',
    ):
        if value := clean_pdf_value(metadata.get(key)):
            lines.append(t('pdf_info_item', label=t(f'pdf_metadata_{key}'), value=value))
    if lines[-1] == t('pdf_info_metadata'):
        lines.append(t('pdf_info_empty_item'))

    lines.extend(
        ['', t('pdf_info_page_sizes'), *[f'- {line}' for line in summarize_page_sizes(doc)]]
    )
    lines.extend(['', t('pdf_info_fonts', value=len(fonts))])
    for font in fonts[:20]:
        pages = ','.join(map(str, sorted(font['pages'])))
        lines.append(
            t(
                'pdf_info_font_item',
                basefont=font['basefont'],
                type=font['type'],
                encoding=font['encoding'] or t('pdf_info_unknown'),
                pages=pages,
            )
        )
    if len(fonts) > 20:
        lines.append(t('pdf_info_more_items', value=len(fonts) - 20))

    largest_width, largest_height, largest_colorspace = images['largest']
    lines.extend(
        [
            '',
            t('pdf_info_images'),
            t('pdf_info_images_displayed', value=images['total']),
            t('pdf_info_images_unique', value=images['unique']),
            t('pdf_info_images_unique_dimensions', value=images['dimensions']),
            t(
                'pdf_info_images_colorspaces',
                value=', '.join(images['colorspaces'])
                if images['colorspaces']
                else t('pdf_info_none'),
            ),
            t(
                'pdf_info_images_largest',
                width=largest_width,
                height=largest_height,
                colorspace=largest_colorspace or t('pdf_info_unknown'),
            ),
            t('pdf_info_images_storage', size=naturalsize(images['total_size'], binary=True)),
        ]
    )
    return '\n'.join(lines)


def collect_pdf_attachments(doc: pymupdf.Document) -> list[tuple[str, bytes]]:
    used_names: set[str] = set()
    entries = []
    for idx, name in enumerate(doc.embfile_names(), start=1):
        info = doc.embfile_info(name)
        filename = info.get('ufilename') or info.get('filename') or name
        archive_name = unique_file_name(
            safe_file_name(str(filename), f'attachment_{idx}'), used_names
        )
        entries.append((archive_name, doc.embfile_get(name)))
    return entries


def collect_pdf_font_files(doc: pymupdf.Document) -> list[tuple[str, bytes]]:
    used_xrefs = set()
    used_names: set[str] = set()
    entries = []
    for font in collect_pdf_fonts(doc):
        xref = int(font['xref'])
        if xref in used_xrefs:
            continue
        used_xrefs.add(xref)
        with suppress(RuntimeError, ValueError):
            name, ext, _font_type, content = doc.extract_font(xref)
            if not content:
                continue
            suffix = f'.{ext}' if ext and ext != 'n/a' else ''
            archive_name = unique_file_name(
                safe_file_name(
                    f'{name or font["basefont"]}_{xref}{suffix}', f'font_{xref}{suffix}'
                ),
                used_names,
            )
            entries.append((archive_name, content))
    return entries


def write_zip_entries(output_file: Path, entries: list[tuple[str, bytes]]) -> None:
    with ZipFile(output_file, 'w', ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)


def remaining_pdf_pages(total_pages: int, pages_to_delete: list[int]) -> list[int]:
    delete_set = set(pages_to_delete)
    return [page for page in range(total_pages) if page not in delete_set]


def save_selected_pdf_pages(input_file: Path, output_file: Path, selected_pages: list[int]) -> None:
    with pymupdf.open(input_file) as doc:
        doc.select(selected_pages)
        doc.save(output_file, **PDF_SAVE_KWARGS)


def save_reversed_pdf(input_file: Path, output_file: Path) -> None:
    with pymupdf.open(input_file) as doc:
        doc.select(list(reversed(range(doc.page_count))))
        doc.save(output_file, **PDF_SAVE_KWARGS)


def save_sanitized_pdf(input_file: Path, output_file: Path) -> None:
    with pymupdf.open(input_file) as doc:
        doc.scrub()
        doc.set_metadata({})
        doc.save(output_file, **PDF_SAVE_KWARGS)


def save_repaired_pdf(input_file: Path, output_file: Path) -> None:
    with pymupdf.open(input_file) as doc:
        doc.save(output_file, **PDF_SAVE_KWARGS)


def normalize_pdf_page_size(input_file: Path, output_file: Path, paper_size: str) -> None:
    target = pymupdf.paper_rect(paper_size)
    with pymupdf.open(input_file) as source, pymupdf.open() as output:
        for source_page in source:
            width, height = target.width, target.height
            if source_page.rect.width > source_page.rect.height:
                width, height = height, width
            page = output.new_page(width=width, height=height)
            page.show_pdf_page(page.rect, source, source_page.number, keep_proportion=True)

        output.set_metadata(source.metadata)
        if toc := source.get_toc():
            output.set_toc(toc)
        output.save(output_file, **PDF_SAVE_KWARGS)


async def extract_pdf_text(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('extracting_text_from_pdf'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        output_file = temp_file_path.with_suffix('.txt')
        with pymupdf.open(temp_file_path) as doc, output_file.open('wb') as out:
            for page in doc:
                text = page.get_text().encode('utf8')
                out.write(text)
                # write page delimiter (form feed 0x0C)
                out.write(bytes((12,)))
        output_file = output_file.rename(
            output_file.with_stem(get_download_name(reply_message).stem)
        )
        await upload_file_and_cleanup(event, output_file, progress_message)
        await progress_message.delete()


async def pdf_info(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('fetching_pdf_info'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as doc:
            report = format_pdf_info(
                doc,
                get_download_name(reply_message).name,
                reply_message.file.size or temp_file_path.stat().st_size,
            )
        await edit_or_send_as_file(
            event,
            progress_message,
            report,
            file_name=f'{get_download_name(reply_message).stem}_pdf_info.txt',
            parse_mode=None,
        )


async def extract_pdf_attachments(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('extracting_pdf_attachments'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as doc:
            entries = collect_pdf_attachments(doc)
        if not entries:
            await progress_message.edit(t('pdf_no_attachments'))
            return

        if len(entries) == 1:
            output_file = temp_file_path.with_name(entries[0][0])
            output_file.write_bytes(entries[0][1])
        else:
            output_file = temp_file_path.with_name(
                f'{get_download_name(reply_message).stem}_attachments.zip'
            )
            write_zip_entries(output_file, entries)
        await upload_file_and_cleanup(event, output_file, progress_message, force_document=True)
        await progress_message.edit(t('pdf_attachments_extracted'))


async def extract_pdf_fonts(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('extracting_pdf_fonts'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as doc:
            entries = collect_pdf_font_files(doc)
        if not entries:
            await progress_message.edit(t('pdf_no_extractable_fonts'))
            return

        if len(entries) > PDF_FONT_ZIP_THRESHOLD:
            output_file = temp_file_path.with_name(
                f'{get_download_name(reply_message).stem}_fonts.zip'
            )
            write_zip_entries(output_file, entries)
            await upload_file_and_cleanup(event, output_file, progress_message, force_document=True)
            await progress_message.edit(t('pdf_fonts_extracted'))
            return

        for idx, (name, content) in enumerate(entries, start=1):
            if len(entries) > 1:
                await progress_message.edit(f'{t("uploading")} {idx}/{len(entries)}')
            output_file = temp_file_path.with_name(name)
            output_file.write_bytes(content)
            await upload_file_and_cleanup(event, output_file, progress_message, force_document=True)
        await progress_message.edit(t('pdf_fonts_extracted'))


async def merge_pdf_initial(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    await event.client.file_collectors.start(
        event,
        t('send_more_pdf_files_to_merge'),
        first_message_id=reply_message.id,
        accept=lambda e: has_pdf_file(e, None),
        on_finish=_merge_pdf_process,
        min_files=2,
        not_enough_files_text=t('not_enough_files'),
        added_reply_text=t('file_added'),
        finish_button_text=t('finish'),
        allow_non_reply=True,
        reply_to=reply_message.id,
    )
    raise StopPropagation


async def _merge_pdf_process(event: CallbackQuery.Event, files: list[int]) -> None:
    await event.answer(t('merging'))
    status_message = await event.respond(t('starting_merge'))
    progress_message = await event.respond(t('merging'))

    with pymupdf.open() as merged_pdf:
        for file_id in files:
            message = await event.client.get_messages(event.chat_id, ids=file_id)
            async with download_to_temp_file(
                event,
                message,
                progress_message,
                suffix='.pdf',
            ) as temp_file_path:
                with pymupdf.open(temp_file_path) as pdf_doc:
                    merged_pdf.insert_pdf(pdf_doc)
        with NamedTemporaryFile(dir=TMP_DIR, suffix='.pdf') as out_file:
            merged_pdf.save(out_file.name, **PDF_SAVE_KWARGS)
            output_file_path = Path(out_file.name)
            if output_file_path.exists() and output_file_path.stat().st_size:
                output_file_path = output_file_path.rename(
                    output_file_path.with_stem(f'merged_{Path(message.file.name).stem}')
                )
                await upload_file_and_cleanup(event, output_file_path, progress_message)
                await status_message.edit(t('merge_completed'))
            else:
                await status_message.edit(t('merge_failed'))

    await progress_message.delete()


async def _split_pdf_process(
    event: NewMessage.Event,
    reply_message: Message | None,
    match: Any,
) -> None:
    assert reply_message is not None
    pages_count = int(match.group(1))
    progress_message = await send_progress_message(event, t('splitting_pdf'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as doc:
            total_pages = len(doc)
            split_size = total_pages // pages_count
            remainder = total_pages % pages_count

            for i in range(pages_count):
                start = i * split_size
                end = start + split_size + (1 if i < remainder else 0)

                with pymupdf.open() as new_doc:
                    new_doc.insert_pdf(doc, from_page=start, to_page=end - 1)
                    output_file = temp_file_path.with_name(
                        f'{Path(reply_message.file.name).stem}_{i + 1}.pdf'
                    )
                    new_doc.save(output_file, **PDF_SAVE_KWARGS)
                    await upload_file_and_cleanup(event, output_file, progress_message)

        await progress_message.edit(t('pdf_split_completed'))

    raise StopPropagation


async def split_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    if isinstance(event, CallbackQuery.Event):
        await event.client.reply_prompts.ask(
            event,
            f'{t("pdf_split_pages_number")}:',
            pattern=re.compile(r'^(\d+)$'),
            handler=_split_pdf_process,
            invalid_reply_text=t('invalid_pdf_split_pages_number'),
        )
        return

    reply_message = await get_reply_message(event, previous=True)
    if match := re.search(r'(\d+)', event.message.text):
        await _split_pdf_process(event, reply_message, match)
        return

    await event.reply(t('invalid_pdf_split_pages_number'))
    raise StopPropagation


def parse_page_numbers(input_string: str) -> list[int]:
    pages: set[int] = set()
    for part in re.split(r'[,\s]+', input_string):
        if '-' in part:
            with suppress(ValueError):
                start, end = map(int, part.split('-'))
                if start > 0 and end >= start:
                    pages.update(range(start - 1, end))
        else:
            with suppress(ValueError):
                page = int(part)
                if page > 0:
                    pages.add(page - 1)
    return sorted(pages)


@cache
def get_screenai_engine() -> Any:
    model_dir = getenv('SCREENAI_MODEL_DIR')
    return ScreenAI(Path(model_dir) if model_dir else None)


async def _extract_pdf_pages_process(
    event: NewMessage.Event,
    reply_message: Message | None,
    match: Any,
) -> None:
    assert reply_message is not None
    pages_input = match.group(1)
    pages_to_extract = parse_page_numbers(pages_input)
    if not pages_to_extract:
        await event.reply(t('invalid_pdf_extract_pages'))
        return

    progress_message = await send_progress_message(event, t('extracting_pdf_pages'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as doc:
            doc.select(pages_to_extract)
            output_file = temp_file_path.with_name(
                f'{Path(reply_message.file.name).stem}_extracted.pdf'
            )
            doc.save(output_file, **PDF_SAVE_KWARGS)
            await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_extraction_completed'))
    raise StopPropagation


async def extract_pdf_pages(event: NewMessage.Event | CallbackQuery.Event) -> None:
    if isinstance(event, CallbackQuery.Event):
        await event.client.reply_prompts.ask(
            event,
            f'{t("pdf_extract_pages")}:',
            pattern=re.compile(r'^(?=.*\d)([\d,\-\s]+)$'),
            handler=_extract_pdf_pages_process,
            invalid_reply_text=t('invalid_pdf_extract_pages'),
        )
        return

    reply_message = await get_reply_message(event, previous=True)
    pages_input = event.message.text.split(' ', 2)[-1]
    match = re.match(r'^(?=.*\d)([\d,\-\s]+)$', pages_input)
    if not match:
        await event.reply(t('invalid_pdf_extract_pages'))
        raise StopPropagation

    await _extract_pdf_pages_process(event, reply_message, match)
    return


async def _delete_pdf_pages_process(
    event: NewMessage.Event,
    reply_message: Message | None,
    match: Any,
) -> None:
    assert reply_message is not None
    pages_to_delete = parse_page_numbers(match.group(1))
    if not pages_to_delete:
        await event.reply(t('invalid_pdf_delete_pages'))
        return

    progress_message = await send_progress_message(event, t('deleting_pdf_pages'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as doc:
            selected_pages = remaining_pdf_pages(doc.page_count, pages_to_delete)
        if not selected_pages:
            await progress_message.edit(t('pdf_delete_pages_would_empty'))
            return

        output_file = temp_file_path.with_name(f'{Path(reply_message.file.name).stem}_deleted.pdf')
        save_selected_pdf_pages(temp_file_path, output_file, selected_pages)
        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_pages_deleted'))
    raise StopPropagation


async def delete_pdf_pages(event: NewMessage.Event | CallbackQuery.Event) -> None:
    if isinstance(event, CallbackQuery.Event):
        await event.client.reply_prompts.ask(
            event,
            f'{t("pdf_delete_pages")}:',
            pattern=re.compile(r'^(?=.*\d)([\d,\-\s]+)$'),
            handler=_delete_pdf_pages_process,
            invalid_reply_text=t('invalid_pdf_delete_pages'),
        )
        return

    reply_message = await get_reply_message(event, previous=True)
    pages_input = event.message.text.split(' ', 2)[-1]
    match = re.match(r'^(?=.*\d)([\d,\-\s]+)$', pages_input)
    if not match:
        await event.reply(t('invalid_pdf_delete_pages'))
        raise StopPropagation

    await _delete_pdf_pages_process(event, reply_message, match)


async def reverse_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('reversing_pdf_pages'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        output_file = temp_file_path.with_name(f'{Path(reply_message.file.name).stem}_reversed.pdf')
        save_reversed_pdf(temp_file_path, output_file)
        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_pages_reversed'))


async def sanitize_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('sanitizing_pdf'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        output_file = temp_file_path.with_name(
            f'{Path(reply_message.file.name).stem}_sanitized.pdf'
        )
        save_sanitized_pdf(temp_file_path, output_file)
        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_sanitized'))


async def repair_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('repairing_pdf'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        output_file = temp_file_path.with_name(f'{Path(reply_message.file.name).stem}_repaired.pdf')
        with suppress(Exception):
            save_repaired_pdf(temp_file_path, output_file)
        if not output_file.exists() or not output_file.stat().st_size:
            command = f'gs -sDEVICE=pdfwrite -dNOPAUSE -dQUIET -dBATCH -sOutputFile={quote(str(output_file))} {quote(str(temp_file_path))}'
            await stream_shell_output(event, command, status_message, progress_message)
        if not output_file.exists() or not output_file.stat().st_size:
            await status_message.edit(t('pdf_repair_failed'))
            return

        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_repaired'))


async def linearize_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('linearizing_pdf'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        output_file = temp_file_path.with_name(
            f'{Path(reply_message.file.name).stem}_linearized.pdf'
        )
        command = (
            f'gs -sDEVICE=pdfwrite -dCompatibilityLevel=1.7 -dFastWebView=true -dNOPAUSE '
            f'-dQUIET -dBATCH -sOutputFile={quote(str(output_file))} {quote(str(temp_file_path))}'
        )
        await stream_shell_output(event, command, status_message, progress_message)
        if not output_file.exists() or not output_file.stat().st_size:
            await status_message.edit(
                t('process_failed_for_file', file_name=reply_message.file.name)
            )
            return

        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_linearized'))


async def resize_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    if isinstance(event, CallbackQuery.Event):
        paper_size = await inline_choice_grid(
            event,
            prefix='m|pdf_resize|',
            prompt_text=t('choose_pdf_page_size'),
            pairs=[(label, f'm|pdf_resize|{name}') for name, label in PDF_PAGE_SIZES.items()],
        )
        if paper_size is None:
            return
    else:
        paper_size = event.message.text.rsplit(maxsplit=1)[-1].lower()

    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('normalizing_pdf_page_size'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        output_file = temp_file_path.with_name(
            f'{get_download_name(reply_message).stem}_{paper_size}.pdf'
        )
        await to_thread(normalize_pdf_page_size, temp_file_path, output_file, paper_size)
        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_page_size_normalized'))
    delete_callback_after(event)


async def convert_to_images(event: NewMessage.Event | CallbackQuery.Event) -> None:
    delete_message_after_process = False
    if isinstance(event, CallbackQuery.Event):
        output_format = await inline_choice_grid(
            event,
            prefix='m|pdf_images|',
            prompt_text=f'{t("choose_output_format")}:',
            pairs=[('ZIP', 'm|pdf_images|ZIP'), ('PDF', 'm|pdf_images|PDF')],
            cols=2,
            cast=str,
        )
        if output_format is None:
            return
        delete_message_after_process = True
    else:
        args = event.message.text.split('images')
        output_format = 'ZIP' if len(args) == 1 else args[-1]

    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('converting_pdf_to_images'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        if output_format == 'ZIP':
            zip_buffer = BytesIO()
            with (
                ZipFile(zip_buffer, 'w', ZIP_DEFLATED) as zip_file,
                pymupdf.open(temp_file_path) as doc,
            ):
                for page in doc:
                    zip_file.writestr(
                        f'page-{page.number + 1}.jpg',
                        page.get_pixmap().tobytes('jpg', jpg_quality=75),
                    )
            zip_buffer.seek(0)
            output_file = temp_file_path.with_name(
                f'{Path(reply_message.file.name).stem}_images.zip'
            )
            output_file.write_bytes(zip_buffer.getvalue())
        else:
            with pymupdf.open() as new_doc, pymupdf.open(temp_file_path) as doc:
                for page in doc:
                    pix = page.get_pixmap()
                    img_page = new_doc.new_page(width=pix.width, height=pix.height)
                    img_page.insert_image(
                        pymupdf.Rect(0, 0, pix.width, pix.height), stream=pix.tobytes('jpg')
                    )
                output_file = temp_file_path.with_name(
                    f'{Path(reply_message.file.name).stem}_images.pdf'
                )
                new_doc.save(output_file)

        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_to_images_conversion_completed'))
    if delete_message_after_process:
        delete_callback_after(event)


async def image_to_pdf(event: NewMessage.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('converting_image_to_pdf'))

    async with download_to_temp_file(event, reply_message, progress_message) as temp_file_path:
        with pymupdf.open(temp_file_path) as img:
            rect = img[0].rect  # Get image dimensions
            pdf_bytes = img.convert_to_pdf()  # Convert image to PDF bytes

        with pymupdf.open() as pdf_doc:
            page = pdf_doc.new_page(width=rect.width, height=rect.height)
            img_pdf = pymupdf.open('pdf', pdf_bytes)
            page.show_pdf_page(rect, img_pdf, 0)
            output_file = temp_file_path.with_name(
                f'{Path(reply_message.file.name or "image").stem}.pdf'
            )
            pdf_doc.save(output_file)

        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('image_to_pdf_conversion_completed'))


async def ocrmypdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('performing_ocr'))
    lang = 'ara'
    if isinstance(event, NewMessage.Event) and (
        match := re.search(r'^/pdf\s+ocr\s+([\w+]{3,})$', event.message.raw_text)
    ):
        lang = match.group(1)

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix=reply_message.file.ext,
    ) as temp_file_path:
        output_file = temp_file_path.with_name(
            f'{Path(reply_message.file.name or "file").stem}_ocr.pdf'
        )
        text_file = output_file.with_suffix('.txt')
        command = f'ocrmypdf -l {lang} --force-ocr --sidecar "{text_file.name}" "{temp_file_path.name}" "{output_file.name}"'
        await stream_shell_output(event, command, status_message, progress_message)
        if output_file.exists() and output_file.stat().st_size:
            await upload_file_and_cleanup(event, output_file, progress_message)
            await upload_file_and_cleanup(event, text_file, progress_message)
        else:
            await status_message.edit(t('failed_to_ocr_pdf'))
            return

    await progress_message.edit(t('pdf_ocr_process_completed'))


async def waraqa_ocr(event: NewMessage.Event | CallbackQuery.Event) -> None:
    model = 'standard'
    if isinstance(event, CallbackQuery.Event):
        choice = await inline_choice_grid(
            event,
            prefix='m|waraqa|',
            prompt_text=t('waraqa_choose_model'),
            pairs=[
                (t('waraqa_model_standard'), 'm|waraqa|standard'),
                (t('waraqa_model_turath'), 'm|waraqa|turath'),
            ],
            cols=1,
            cast=str,
        )
        if choice not in ('standard', 'turath'):
            return
        model = choice
    message = (
        event.message
        if isinstance(event, NewMessage.Event) and event.message.file
        else await get_reply_message(event, previous=True)
    )
    selection = ''
    if isinstance(event, NewMessage.Event):
        parts = (event.message.raw_text or '').split(maxsplit=1)
        selection = parts[1] if len(parts) == 2 else ''
    progress = await send_progress_message(event, t('starting_process'))
    try:
        async with waraqa_job_slot:
            with TemporaryDirectory(dir=TMP_DIR, prefix='waraqa-') as directory:
                async with download_to_temp_file(
                    event,
                    message,
                    progress,
                    suffix=message.file.ext or '.jpg',
                    temp_dir=Path(directory),
                ) as input_file:
                    if input_file.suffix.lower() == '.pdf':
                        with pymupdf.open(input_file) as doc:
                            if not doc.is_pdf or doc.needs_pass or not doc.page_count:
                                raise ValueError(t('waraqa_invalid_pdf'))
                            pages = select_pages(selection, doc.page_count)
                    else:
                        pages = select_pages(selection, 1)
                    await progress.edit(t('waraqa_starting'))

                    async def report(done: int) -> None:
                        await progress.edit(t('waraqa_progress', done=done, total=len(pages)))

                    title = safe_file_name(get_download_name(message).stem, 'book')
                    filename = title.encode()[:200].decode(errors='ignore')
                    files = await convert_with_waraqa(
                        input_file,
                        Path(directory) / 'output',
                        pages,
                        title,
                        report,
                        timeout=get_stream_timeout(event),
                        model=model,
                    )
                    label = 'waraqa-turath' if model == 'turath' else 'waraqa'
                    for path in files:
                        renamed = path.rename(path.with_name(f'{filename}.{label}{path.suffix}'))
                        await upload_file_and_cleanup(event, renamed, progress, force_document=True)
        await progress.edit(t('waraqa_completed'))
    except TimeoutError:
        await progress.edit(t('process_timed_out'))
    except (OSError, ValueError, RuntimeError) as error:
        await progress.edit(t('an_error_occurred', error=f'\n{format_pre_block(str(error))}'))


async def sumoocr_ocr(event: NewMessage.Event | CallbackQuery.Event) -> None:
    message = (
        event.message
        if isinstance(event, NewMessage.Event) and event.message.file
        else await get_reply_message(event, previous=True)
    )
    if not message or not message.file:
        await event.reply(t('sumoocr_input_required'))
        return
    selection = ''
    if isinstance(event, NewMessage.Event):
        parts = (event.message.raw_text or '').split(maxsplit=1)
        selection = parts[1] if len(parts) == 2 else ''
    progress = await send_progress_message(event, t('starting_process'))
    try:
        async with sumoocr_lock:
            with TemporaryDirectory(dir=TMP_DIR, prefix='sumoocr-') as directory:
                root = Path(directory)
                title = safe_file_name(get_download_name(message).stem, 'document')
                output = root / f'{title.encode()[:200].decode(errors="ignore")}.sumoocr.txt'
                async with download_to_temp_file(event, message, progress, temp_dir=root) as source:
                    await progress.edit(t('sumoocr_processing'))
                    result, code = await run_command(
                        join(
                            [
                                executable,
                                '-m',
                                'src.utils.sumoocr',
                                str(source),
                                str(output),
                                f'--selection={selection}',
                            ]
                        ),
                        timeout=3600,
                        cwd=PARENT_DIR,
                    )
                if code:
                    raise RuntimeError(result or t('sumoocr_failed'))
                if not output.stat().st_size:
                    await progress.edit(t('sumoocr_no_text'))
                    return
                await upload_file_and_cleanup(event, output, progress, force_document=True)
        await progress.edit(t('process_completed'))
    except (OSError, ValueError, RuntimeError) as error:
        await progress.edit(
            t('an_error_occurred', error=f'\n{format_pre_block(str(error), tail=True)}')
        )


async def screenai_ocr(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = (
        event.message
        if isinstance(event, NewMessage.Event) and event.message.file
        else await get_reply_message(event, previous=True)
    )
    page_selection = ''
    if isinstance(event, NewMessage.Event) and event.message.text:
        match = SCREENAI_OCR_PATTERN.match(event.message.text)
        page_selection = (match.group(3) if match else '') or ''

    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('performing_ocr'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix=reply_message.file.ext,
    ) as input_file_path:
        pages = None
        if input_file_path.suffix.lower() == '.pdf' and page_selection.strip():
            with pymupdf.open(input_file_path) as doc:
                pages = [
                    page + 1 for page in parse_page_numbers(page_selection) if page < doc.page_count
                ]
            if not pages:
                await progress_message.edit(t('invalid_pdf_extract_pages'))
                return

        try:
            async with screenai_lock:
                text = await to_thread(
                    lambda: get_screenai_engine().ocr(input_file_path, pages=pages).to_text()
                )
        except Exception as e:  # noqa: BLE001
            await status_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
            return

        output_file = input_file_path.with_name(
            f'{get_download_name(reply_message).stem}.screenai.txt'
        )
        output_file.write_text(text or ' ')
        await upload_file_and_cleanup(event, output_file, progress_message, force_document=True)

    await status_message.edit(t('pdf_ocr_process_completed'))


async def ocr_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:
    """OCR PDF using tahweel."""
    service_account = getenv('SERVICE_ACCOUNT_FILE')
    if not service_account:
        await event.reply(t('please_set_service_account_file'))
        return

    reply_message = await get_reply_message(event, previous=True)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('performing_ocr_tahweel'))
    output_dir = Path(TMP_DIR / str(uuid4()))
    output_dir.mkdir(parents=True, exist_ok=True)

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix=reply_message.file.ext,
        temp_dir=output_dir,
    ) as temp_file_path:
        command = (
            f'tahweel --service-account-credentials {Path(service_account)} --txt-page-separator ___ '
            f'--output-dir "{output_dir.absolute()}" "{temp_file_path}"'
        )
        await stream_shell_output(event, command, status_message, progress_message)

        for file in filter(
            lambda f: f.is_file() and f.suffix in ('.txt', '.docx'), output_dir.iterdir()
        ):
            renamed_file = file.rename(file.with_stem(Path(reply_message.file.name).stem))
            await upload_file_and_cleanup(event, renamed_file, progress_message)
    await status_message.edit(t('pdf_ocr_process_completed'))
    rmtree(output_dir, ignore_errors=True)


async def compress_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:  # noqa: C901, PLR0912, PLR0915
    delete_message_after_process = False
    method: str
    option: str
    if isinstance(event, CallbackQuery.Event):
        data = event.data.decode('utf-8')
        if data.startswith(('m|pdf_compress|gs|', 'm|pdf_compress|jbig2|')):
            _, _, method, option = data.split('|', 3)
            delete_message_after_process = True
        elif data in ('m|pdf_compress|pymupdf', 'm|pdf_compress|ocrmypdf', 'm|pdf_compress|g4'):
            method = data.split('|')[-1]
            option = ''
            delete_message_after_process = True
        else:
            _method = await inline_choice_grid(
                event,
                prefix='m|pdf_compress|',
                prompt_text=f'{t("choose_compression_method")}:',
                pairs=[
                    ('Ghostscript', 'm|pdf_compress|gs'),
                    (f'PyMuPDF ({t("pdf_compression_original")})', 'm|pdf_compress|pymupdf'),
                    ('OCRmyPDF', 'm|pdf_compress|ocrmypdf'),
                    (t('pdf_compression_g4'), 'm|pdf_compress|g4'),
                    (t('pdf_compression_jbig2'), 'm|pdf_compress|jbig2'),
                ],
                cols=2,
                cast=str,
            )
            if _method is None:
                return
            method = _method
            if method == 'gs':
                _option = await inline_choice_grid(
                    event,
                    prefix='m|pdf_compress|gs|',
                    prompt_text=f'{t("choose_ghostscript_compression")}:',
                    pairs=[
                        (t('pdf_compression_original'), 'm|pdf_compress|gs|default'),
                        (t('pdf_compression_high'), 'm|pdf_compress|gs|printer'),
                        (t('pdf_compression_balanced'), 'm|pdf_compress|gs|ebook'),
                        (t('pdf_compression_smallest'), 'm|pdf_compress|gs|screen'),
                    ],
                    cols=2,
                    cast=str,
                )
                if _option is None:
                    return
                option = _option
            elif method == 'jbig2':
                _option = await inline_choice_grid(
                    event,
                    prefix='m|pdf_compress|jbig2|',
                    prompt_text=t('choose_jbig2_compression'),
                    pairs=[
                        (t(f'pdf_compression_jbig2_{dpi}'), f'm|pdf_compress|jbig2|{dpi}')
                        for dpi in JBIG2_DPI
                    ],
                    cols=1,
                    cast=str,
                )
                if _option is None:
                    return
                option = _option
            else:
                option = ''
            delete_message_after_process = True
    else:
        method = 'pymupdf'
        option = ''

    if method == 'jbig2' and option not in tuple(map(str, JBIG2_DPI)):
        return

    reply_message = await get_reply_message(event, previous=True)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('compressing_pdf'))

    with TemporaryDirectory(dir=TMP_DIR) as directory:
        work_dir = Path(directory).absolute()
        async with download_to_temp_file(
            event,
            reply_message,
            progress_message,
            suffix='.pdf',
            temp_dir=work_dir,
        ) as temp_file_path:
            output_file = (
                work_dir / f'{Path(reply_message.file.name or "document").stem}_compressed.pdf'
            )

            partial = work_dir / 'result.partial.pdf'
            source = quote(str(temp_file_path))
            destination = quote(str(partial))
            if method == 'pymupdf':
                with pymupdf.open(temp_file_path) as doc:
                    doc.save(output_file, **PDF_SAVE_KWARGS)
            else:
                if method == 'gs':
                    command = (
                        f'gs -sDEVICE=pdfwrite -dCompatibilityLevel=1.7 {quote(f"-dPDFSETTINGS=/{option}")} '
                        f'-dNOPAUSE -dQUIET -dBATCH -sOutputFile={destination} {source}'
                    )
                elif method == 'g4':
                    tiff = quote(str(work_dir / 'pages.tif'))
                    command = (
                        f'gs -sDEVICE=tiffg4 -r200 -dMaxStripSize=0 -dNOPAUSE -dQUIET -dBATCH '
                        f'-sOutputFile={tiff} {source} && img2pdf {tiff} -o {destination}'
                    )
                elif method == 'jbig2':
                    args = [
                        executable,
                        '-m',
                        'src.utils.pdf_jbig2',
                        str(temp_file_path),
                        str(partial),
                        option,
                    ]
                    command = f'cd {quote(str(PARENT_DIR))} && {join(args)}'
                else:  # ocrmypdf
                    command = (
                        f'ocrmypdf --skip-text --output-type pdf --clean --tesseract-timeout 0 --optimize 3 '
                        f'{source} {destination}'
                    )
                command += f' && mv {destination} {quote(str(output_file))}'
                await stream_shell_output(event, command, status_message, progress_message)

            if not output_file.exists() or not output_file.stat().st_size:
                await status_message.edit(
                    t('process_failed_for_file', file_name=reply_message.file.name)
                )
                return

            input_size = temp_file_path.stat().st_size
            output_size = output_file.stat().st_size
            if output_size >= input_size:
                await progress_message.edit(t('pdf_not_reduced'))
            else:
                compression_ratio = (1 - output_size / input_size) * 100
                await upload_file_and_cleanup(event, output_file, progress_message)
                await progress_message.edit(f'{t("compression")}: {compression_ratio:.2f}%\n')

    if delete_message_after_process:
        await status_message.delete()
        delete_callback_after(event)


async def pdf_bw(event: NewMessage.Event | CallbackQuery.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('converting_pdf_to_bw'))
    with TemporaryDirectory(dir=TMP_DIR) as temp_dir:
        output_dir = Path(temp_dir)
        work_dir = output_dir.absolute()

        async with download_to_temp_file(
            event,
            reply_message,
            progress_message,
            suffix='.pdf',
            temp_dir=output_dir,
        ) as temp_file_path:
            input_file = temp_file_path.absolute()
            output_file = output_dir / f'{Path(reply_message.file.name).stem}_bw.pdf'
            partial = quote(str(work_dir / 'result.partial.pdf'))
            command = (
                f'pdftoppm -r 300 -gray "{input_file}" "{work_dir / "page"}" '
                f'&& for f in "{work_dir}"/page-*.pgm; do '
                'n=${f##*/}; n=${n%.pgm}; n=${n#page-}; '
                f'unpaper --dpi 300 --type pbm --black-threshold 0.33 --white-threshold 0.9 "$f" "{work_dir}/cleaned-$n.pbm" >/dev/null || exit; '
                f'done && img2pdf --imgsize 300dpi -o {partial} "{work_dir}"/cleaned-*.pbm '
                f'&& mv {partial} {quote(str(output_file))}'
            )
            await stream_shell_output(event, command, status_message, progress_message)

            if not output_file.exists() or not output_file.stat().st_size:
                await status_message.edit(
                    t('process_failed_for_file', file_name=reply_message.file.name)
                )
                return

            await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_bw_completed'))


async def crop_pdf_whitespace(event: NewMessage.Event) -> None:
    reply_message = await get_reply_message(event, previous=True)
    progress_message = await send_progress_message(event, t('_pdf_crop_description'))

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix='.pdf',
    ) as temp_file_path:
        with pymupdf.open(temp_file_path) as pdf_doc:
            for page in pdf_doc:
                rect = pymupdf.Rect()
                for item in page.get_bboxlog():
                    rect |= item[1]  # Join this bbox into the result

                margin = 20  # Add margin of 20 to all sides
                rect.x0 = max(0, rect.x0 - margin)
                rect.y0 = max(0, rect.y0 - margin)
                rect.x1 = min(page.rect.width, rect.x1 + margin)
                rect.y1 = min(page.rect.height, rect.y1 + margin)
                page.set_cropbox(rect)

            output_file = temp_file_path.with_name(
                f'{Path(reply_message.file.name or "document").stem}_cropped.pdf'
            )
            pdf_doc.save(output_file, **PDF_SAVE_KWARGS)

        await upload_file_and_cleanup(event, output_file, progress_message)

    await progress_message.edit(t('pdf_whitespace_cropping_completed'))


class PDF(ModuleBase):
    name = 'PDF'
    description = t('_pdf_module_description')
    commands: ClassVar[ModuleBase.CommandsT] = {
        'pdf': Command(
            handler=image_to_pdf,
            description=t('_pdf_description'),
            pattern=re.compile(r'^/(pdf)$'),
            condition=has_photo_or_photo_file,
            is_applicable_for_reply=True,
        ),
        'pdf compress': Command(
            handler=compress_pdf,
            description=t('_pdf_compress_description'),
            pattern=re.compile(r'^/(pdf)\s+(compress)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf bw': Command(
            handler=pdf_bw,
            description=t('_pdf_bw_description'),
            pattern=re.compile(r'^/(pdf)\s+(bw)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf crop': Command(
            handler=crop_pdf_whitespace,
            description=t('_pdf_crop_description'),
            pattern=re.compile(r'^/pdf\s+crop$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf extract': Command(
            handler=extract_pdf_pages,
            description=t('_pdf_extract_description'),
            pattern=re.compile(r'^/(pdf)\s+(extract)\s+([\d,\-\s]+)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf delete': Command(
            handler=delete_pdf_pages,
            description=t('_pdf_delete_description'),
            pattern=re.compile(r'^/(pdf)\s+(delete)\s+([\d,\-\s]+)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf attachments': Command(
            handler=extract_pdf_attachments,
            description=t('_pdf_attachments_description'),
            pattern=re.compile(r'^/(pdf)\s+(attachments)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf fonts': Command(
            handler=extract_pdf_fonts,
            description=t('_pdf_fonts_description'),
            pattern=re.compile(r'^/(pdf)\s+(fonts)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf images': Command(
            handler=convert_to_images,
            description=t('_pdf_images_description'),
            pattern=re.compile(r'^/(pdf)\s+(images)\s+?(ZIP|PDF)?$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf info': Command(
            handler=pdf_info,
            description=t('_pdf_info_description'),
            pattern=re.compile(r'^/(pdf)\s+(info)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf reverse': Command(
            handler=reverse_pdf,
            description=t('_pdf_reverse_description'),
            pattern=re.compile(r'^/(pdf)\s+(reverse)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf sanitize': Command(
            handler=sanitize_pdf,
            description=t('_pdf_sanitize_description'),
            pattern=re.compile(r'^/(pdf)\s+(sanitize)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf repair': Command(
            handler=repair_pdf,
            description=t('_pdf_repair_description'),
            pattern=re.compile(r'^/(pdf)\s+(repair)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf linearize': Command(
            handler=linearize_pdf,
            description=t('_pdf_linearize_description'),
            pattern=re.compile(r'^/(pdf)\s+(linearize)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf resize': Command(
            handler=resize_pdf,
            description=t('_pdf_resize_description'),
            pattern=re.compile(r'^/(pdf)\s+(resize)\s+(a3|a4|a5|b5|letter|legal)$', re.IGNORECASE),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf merge': Command(
            handler=merge_pdf_initial,
            description=t('_pdf_merge_description'),
            pattern=re.compile(r'^/(pdf)\s+(merge)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf ocr': Command(
            handler=ocrmypdf,
            description=t('_pdf_ocr_description'),
            pattern=re.compile(r'^/(pdf)\s+(ocr)\s+?([\w+]{3,})?$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'waraqa': Command(
            handler=waraqa_ocr,
            description=t('_waraqa_description'),
            pattern=re.compile(r'^/waraqa(?:\s+([\d,\-\s]+))?$'),
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
        'sumoocr': Command(
            handler=sumoocr_ocr,
            description=t('_sumoocr_description'),
            pattern=re.compile(r'^/sumoocr(?:\s+([\d,\-\s]+))?$'),
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
        'screenai ocr': Command(
            handler=screenai_ocr,
            description=t('_screenai_ocr_description'),
            pattern=SCREENAI_OCR_PATTERN,
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
        'pdf split': Command(
            handler=split_pdf,
            description=t('_pdf_split_description'),
            pattern=re.compile(r'^/(pdf)\s+(split)\s+(\d+)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'pdf text': Command(
            handler=extract_pdf_text,
            description=t('_pdf_text_description'),
            pattern=re.compile(r'^/(pdf)\s+(text)$'),
            condition=has_pdf_file,
            is_applicable_for_reply=True,
        ),
        'ocr': Command(
            handler=ocr_pdf,
            description=t('_ocr_description'),
            pattern=re.compile(r'^/(ocr)\s+?([\w+]{3,})?$'),
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
    }
