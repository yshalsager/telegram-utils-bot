import logging
from asyncio import sleep
from collections.abc import Awaitable, Callable
from functools import partial
from mimetypes import guess_type
from os import getenv
from pathlib import Path
from shlex import join
from shutil import rmtree
from tempfile import TemporaryDirectory
from time import time
from typing import Any, ClassVar, cast
from uuid import uuid4

import aiohttp
import llm
import llm_gemini
import meteorjson
import pymupdf
import regex as re
from chrome_lens_py import LensAPI
from telethon.events import CallbackQuery, NewMessage
from telethon.tl.custom import Message

from src import TMP_DIR
from src.modules.base import ModuleBase
from src.modules.plugins.media import (
    get_format_info,
    get_stream_info,
    split_audio_for_transcription,
)
from src.utils.command import Command
from src.utils.downloads import (
    download_to_temp_file,
    get_download_name,
    safe_file_name,
    upload_file_and_cleanup,
)
from src.utils.filters import has_file, has_media, has_pdf_file, has_photo_or_photo_file
from src.utils.gemini import (
    GEMINI_TRANSCRIBE_MODEL,
    format_gemini_transcript,
    gemini_audio_file,
    transcribe_gemini_audio,
)
from src.utils.i18n import t
from src.utils.json_processing import json_options
from src.utils.run import run_command
from src.utils.telegram import (
    delete_message_after,
    edit_or_send_as_file,
    get_reply_message,
    inline_choice_grid,
    send_progress_message,
)

OCR_MODEL = 'gemini-helium'
OCR_MODEL_RPM = 10
OCR_IMAGE_DPI = 300
OCR_IMAGE_MAX_WIDTH = 3000
OCR_MAX_OUTPUT_TOKENS = 64_000
GEMINI_MODELS: list[str] = [
    OCR_MODEL,
    'gemini-flash-latest',
    'gemini-flash-lite-latest',
    'gemini-4-hydrogen',
    'gemini-3.8-flash',
    'gemini-3.6-flash',
    'gemini-3.5-flash-lite',
]
OCR_PROMPT = """Extract text from this page, it is mostly in arabic
Remove the page Number (may be at the top or bottom of the page)
If you find single line of text on the top (may be with page number on the middle, or on the side), (and may be separated by a horizontal line from the rest of the page), that is a page header, remove it
Give me plain text. No formatting, No Html tags or formatting tags for footnotes or for anything
Arabic poetry verse is formatted in two equal halves separated by a moderate space. Keep the verse in a separate line, and add "..." between the 2 halves
Arabic diacritics (ie tashkeel), should be exactly as the document, No more (do not expect or add diacritics), no less (Do not remove diacritics)
Correct punctuations and brackets
pay special care to islamic honorifics, they are not always the same, try to get them correct by magnifying the glyph and identifying the pattern, considering also the context
Quran verses should be surrounded by these curly brackets {}.
Do Not remove footnotes numbers from the text
Keep all numbers present in the text
Never return Empty string. If the page has no text return " " (A single space character, not an empty string)
Reformat the text to be a replica of original image, each line separated by a line separator from the other
No text modifications
Do not add any text entries from yourself
If there is a complete horizontal line across the whole page width (not a footnote separator), (may be with a copule of words within the same line), represent it as "===", exactly at the same site of the horizontal line
Do Not remove footnotes
Add only one separator of _________ before all footnotes mass
Each new footnote should start in a new line, even if if in the same line in the original page, and should be separated from the previous footnote by a line separator
Do Not rely or compare with on any memorized texts. Only OCR the text present in the image.
"""
GEMINI_TRANSCRIBE_CHUNK_SECONDS = 30 * 60
MISTRAL_API_BASE = 'https://api.mistral.ai/v1'
MISTRAL_OCR_MODEL = 'mistral-ocr-latest'

GEMINI_OCR_PATTERN = re.compile(r'^/(gemini)\s+(ocr)(?:\s+(.+))?$')
GEMINI_TRANSCRIBE_PATTERN = re.compile(r'^/(gemini)\s+(transcribe)(?:\s+([a-zA-Z-]+))?$')
GEMINI_PROMPT_PATTERN = re.compile(r'^/(gemini)\s+(prompt)$')
MISTRAL_OCR_PATTERN = re.compile(r'^/(mistral)\s+(ocr)(?:\s+(.+))?$')
LENS_OCR_PATTERN = re.compile(r'^/(lens)\s+(ocr)$')
PROMPT_TEXT_PATTERN = re.compile(r'(?s)^(.+)$')


logger = logging.getLogger(__name__)


class GeminiQuotaExceededError(RuntimeError):
    pass


def patch_llm_gemini_file_uris() -> None:
    if getattr(llm_gemini._SharedGemini, '_files_api_uri_patch', False):
        return

    original_build_attachment_part = llm_gemini._SharedGemini._build_attachment_part

    def _build_attachment_part(self: Any, attachment: Any, mime_type: str) -> dict[str, Any]:
        if attachment.url and '/v1beta/files/' in attachment.url:
            return {'fileData': {'mimeType': mime_type, 'fileUri': attachment.url}}
        return original_build_attachment_part(self, attachment, mime_type)

    type.__setattr__(llm_gemini._SharedGemini, '_build_attachment_part', _build_attachment_part)
    type.__setattr__(llm_gemini._SharedGemini, '_files_api_uri_patch', True)


patch_llm_gemini_file_uris()


class RateLimiter:
    """Simple rate limiter to control API request rates."""

    def __init__(self, max_requests_per_minute: int) -> None:
        self.max_requests_per_minute = max_requests_per_minute
        self.request_timestamps: list[float] = []

    async def wait_if_needed(self) -> None:
        """Wait if the current request would exceed the rate limit."""
        current_time = time()
        # Remove timestamps older than 1 minute
        self.request_timestamps = [ts for ts in self.request_timestamps if current_time - ts < 60]

        # If we've reached the limit, wait until we can make another request
        if len(self.request_timestamps) >= self.max_requests_per_minute:
            oldest_timestamp = self.request_timestamps[0]
            wait_time = 60 - (current_time - oldest_timestamp)
            if wait_time > 0:
                logger.info(f'Rate limit reached. Waiting for {wait_time:.2f} seconds...')
                await sleep(wait_time)

        # Add the current request timestamp
        self.request_timestamps.append(time())


rate_limiter = RateLimiter(max_requests_per_minute=OCR_MODEL_RPM)
max_retries = 3


async def get_message_for_processing(event: NewMessage.Event | CallbackQuery.Event) -> Message:
    if isinstance(event, CallbackQuery.Event):
        return await get_reply_message(event, previous=True)
    return (
        await get_reply_message(event, previous=True) if event.message.is_reply else event.message
    )


async def prompt_with_gemini_file_attachment(
    model: llm.AsyncModel, prompt: str, chunk_path: Path, api_key: str
) -> str:
    async with gemini_audio_file(chunk_path, api_key) as (_, file_uri):
        response = await call_gemini_with_retries(
            operation=f'transcription chunk file {chunk_path.name}',
            action=lambda: model.prompt(
                prompt, attachments=[llm.Attachment(type='audio/ogg', url=file_uri)]
            ),
        )
        return (await response.text()).strip()


async def get_gemini_model(
    event: NewMessage.Event | CallbackQuery.Event, model_name: str
) -> llm.AsyncModel | None:
    if not getenv('LLM_GEMINI_KEY'):
        await event.reply(f'{t("missing_api_key")}: <code>LLM_GEMINI_KEY</code>')
        return None
    try:
        return llm.get_async_model(model_name)
    except llm.UnknownModelError:
        if model_name in GEMINI_MODELS:
            return cast(llm.AsyncModel, llm_gemini.AsyncGeminiPro(model_name))
    await event.reply(f'{t("invalid_model")}: <code>{model_name}</code>')
    return None


async def choose_gemini_model(
    event: NewMessage.Event | CallbackQuery.Event, *, prefix: str, transcription: bool = False
) -> str | None:
    if not isinstance(event, CallbackQuery.Event):
        return OCR_MODEL
    models = [GEMINI_TRANSCRIBE_MODEL, *GEMINI_MODELS] if transcription else GEMINI_MODELS
    model_name = await inline_choice_grid(
        event,
        prefix=prefix,
        prompt_text=f'{t("choose_model")}:',
        pairs=[
            (
                name.replace('gemini-', '').replace('-', ' ').title(),
                f'{prefix}{name}',
            )
            for name in models
        ],
        cols=2,
        cast=str,
    )
    if model_name and model_name not in models:
        await event.reply(f'{t("invalid_model")}: <code>{model_name}</code>')
        return None
    return model_name


def get_message_mime_type(message: Message) -> str | None:
    if message.file and message.file.mime_type:
        return message.file.mime_type or ''
    if message.file and message.file.name:
        return guess_type(message.file.name)[0]
    if message.file and message.file.ext:
        return guess_type(f'x{message.file.ext}')[0]
    return None


def has_corrupt_media_error(output: str) -> bool:
    text = output.lower()
    return any(
        marker in text
        for marker in (
            'invalid data found when processing input',
            'error reading header',
            'stsz atom truncated',
            'contradictionary stsc and stco',
            'moov atom not found',
        )
    )


def is_retryable_gemini_error(error: Exception) -> bool:
    text = str(error).lower()
    return any(
        marker in text
        for marker in (
            'the model is overloaded',
            'high demand',
            'rate limit',
            '429',
            'quota',
            'exceeded your current quota',
            'free_tier_requests',
            'resource exhausted',
            'temporarily unavailable',
            'service unavailable',
            'internal',
            'timeout',
            'deadline exceeded',
        )
    )


def get_gemini_retry_after_seconds(error: Exception) -> float | None:
    text = str(error)
    if match := re.search(r'Please retry in\s+(\d+(?:\.\d+)?)s', text, re.IGNORECASE):
        return float(match.group(1))
    if match := re.search(r'retry in\s+(\d+(?:\.\d+)?)\s*seconds?', text, re.IGNORECASE):
        return float(match.group(1))
    return None


def is_quota_exceeded_gemini_error(error: Exception) -> bool:
    text = str(error).lower()
    return any(
        marker in text
        for marker in (
            'exceeded your current quota',
            'quota exceeded',
            'free_tier_requests',
            'resource exhausted',
        )
    )


def ocr_page_zoom(page_width: float) -> float:
    zoom = OCR_IMAGE_DPI / 72
    return min(zoom, OCR_IMAGE_MAX_WIDTH / page_width)


def parse_ocr_page_selection(text: str, total_pages: int) -> list[int]:
    tokens = re.findall(r'!?\d+(?:-\d+)?', text)
    if not tokens:
        return [] if text.strip() else list(range(1, total_pages + 1))

    includes: set[int] = set()
    excludes: set[int] = set()
    for token in tokens:
        target = excludes if token.startswith('!') else includes
        raw = token.removeprefix('!')
        start, end = map(int, raw.split('-', 1)) if '-' in raw else (int(raw), int(raw))
        target.update(range(max(1, min(start, end)), min(total_pages, max(start, end)) + 1))

    pages = includes if includes else set(range(1, total_pages + 1))
    return sorted(pages - excludes)


def build_ocr_prompt(page_number: int) -> str:
    return (
        f'This image is PDF page number {page_number}. OCR this page only. '
        'The caller will store your response under this page number; do not invent page numbers.\n\n'
        f'{OCR_PROMPT}'
    )


def format_mistral_ocr_pages(pages: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    content = {str(int(page['index']) + 1): str(page.get('markdown') or '') for page in pages}
    return (
        '\n\n'.join(f'=== Page {page_number} ===\n{text}' for page_number, text in content.items()),
        content,
    )


async def call_mistral_ocr(
    input_file: Path,
    api_key: str,
    pages: list[int] | None,
    mime_type: str | None,
) -> dict[str, Any]:
    headers = {'Authorization': f'Bearer {api_key}'}
    async with aiohttp.ClientSession(
        headers=headers, timeout=aiohttp.ClientTimeout(total=30 * 60)
    ) as session:
        form = aiohttp.FormData()
        form.add_field('purpose', 'ocr')
        with input_file.open('rb') as source:
            form.add_field(
                'file',
                source,
                filename=input_file.name,
                content_type=mime_type or 'application/octet-stream',
            )
            async with session.post(f'{MISTRAL_API_BASE}/files', data=form) as response:
                body = await response.read()
                if response.status >= 400:
                    raise RuntimeError(body.decode(errors='replace'))
                file_id = meteorjson.loads(body)['id']

        try:
            request: dict[str, Any] = {
                'model': MISTRAL_OCR_MODEL,
                'document': {'type': 'file', 'file_id': file_id},
            }
            if pages is not None:
                request['pages'] = pages
            async with session.post(f'{MISTRAL_API_BASE}/ocr', json=request) as response:
                body = await response.read()
                if response.status >= 400:
                    raise RuntimeError(body.decode(errors='replace'))
                return cast(dict[str, Any], meteorjson.loads(body))
        finally:
            async with session.delete(f'{MISTRAL_API_BASE}/files/{file_id}') as response:
                if response.status >= 400:
                    logger.warning(
                        f'Failed to delete Mistral file {file_id}: HTTP {response.status}'
                    )


async def prompt_gemini_ocr_page(
    model: llm.AsyncModel, image_path: Path, operation: str, page_number: int
) -> str:
    response = await call_gemini_with_retries(
        operation=operation,
        action=lambda: model.prompt(
            build_ocr_prompt(page_number),
            attachments=[llm.Attachment(path=str(image_path))],
            max_output_tokens=OCR_MAX_OUTPUT_TOKENS,
        ),
    )
    return await response.text()


async def call_gemini_with_retries[T](*, operation: str, action: Callable[[], Awaitable[T]]) -> T:
    retry_count = 0
    backoff_time = 10.0
    while True:
        try:
            await rate_limiter.wait_if_needed()
            return await action()
        except Exception as e:
            retry_count += 1
            if retry_count <= max_retries and is_retryable_gemini_error(e):
                retry_after = get_gemini_retry_after_seconds(e)
                wait_seconds = max(backoff_time, retry_after or 0)
                logger.warning(
                    f'Retrying {operation} in {wait_seconds:.1f}s '
                    f'({retry_count}/{max_retries}) after: {e}'
                )
                await sleep(wait_seconds)
                backoff_time *= 2
                continue
            if is_quota_exceeded_gemini_error(e):
                raise GeminiQuotaExceededError(str(e)) from e
            raise


async def media_preflight_ok(input_file_path: Path) -> bool:
    try:
        video_info = await get_stream_info('v:0', input_file_path)
        audio_info = await get_stream_info('a:0', input_file_path)
        format_info = await get_format_info(input_file_path)
        return bool(video_info or audio_info or format_info)
    except Exception as e:  # noqa: BLE001
        logger.warning(f'ffprobe preflight failed for {input_file_path}: {e}')
        return False


async def gemini_ocr_pdf(event: NewMessage.Event | CallbackQuery.Event) -> None:  # noqa: C901, PLR0915
    model_name = await choose_gemini_model(event, prefix='m|gemini_ocr|model|')
    if model_name is None:
        return

    model = await get_gemini_model(event, model_name)
    if not model:
        return

    reply_message = await get_message_for_processing(event)
    page_selection = ''
    if isinstance(event, NewMessage.Event) and event.message.text:
        match = GEMINI_OCR_PATTERN.match(event.message.text)
        page_selection = (match.group(3) if match else '') or ''
    mime_type = reply_message.file.mime_type if reply_message.file else None
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('performing_ocr'))
    output_dir = Path(TMP_DIR / str(uuid4()))
    output_dir.mkdir(parents=True, exist_ok=True)

    async with download_to_temp_file(
        event,
        reply_message,
        progress_message,
        suffix=reply_message.file.ext,
        temp_dir=output_dir,
    ) as temp_file_path:
        if not mime_type:
            mime_type = guess_type(temp_file_path)[0]
        with pymupdf.open(temp_file_path) as doc:
            total_pages = doc.page_count
            selected_pages = parse_ocr_page_selection(page_selection, total_pages)
            if not selected_pages:
                await progress_message.edit(t('invalid_pdf_extract_pages'))
                return
            await progress_message.edit(t('converting_pdf_to_images'))
            for page_number in selected_pages:
                page = doc[page_number - 1]
                zoom = ocr_page_zoom(page.rect.width)
                (output_dir / f'{str(page_number).zfill(5)}.png').write_bytes(
                    page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes('png')
                )
        output_name, output_file, output_json_file = (
            get_download_name(reply_message),
            temp_file_path.with_suffix('.txt'),
            temp_file_path.with_suffix('.json'),
        )
        ocr_content: dict[str, str] = {}
        quota_exceeded = False
        with output_file.open('w') as out:
            for done, page_number in enumerate(selected_pages, start=1):
                operation = f'OCR page {page_number}/{total_pages}'
                try:
                    text = await prompt_gemini_ocr_page(
                        model,
                        output_dir / f'{str(page_number).zfill(5)}.png',
                        operation,
                        page_number,
                    )
                except GeminiQuotaExceededError as e:
                    quota_exceeded = True
                    logger.error(f'Gemini quota exhausted during OCR page {page_number}: {e}')
                    text = f'[Stopped at page {page_number} due to Gemini quota limits]'
                    ocr_content[str(page_number)] = text
                    out.write(f'=== Page {page_number} ===\n{text}\n\n')
                    break
                except Exception as e:  # noqa: BLE001
                    logger.error(f'Failed to process page {page_number}: {e}')
                    text = f'[Error processing page {page_number}]'

                ocr_content[str(page_number)] = text
                out.write(f'=== Page {page_number} ===\n{text}\n\n')
                out.flush()
                await progress_message.edit(f'<pre>{done} / {len(selected_pages)}</pre>')

        output_json_file.write_text(
            meteorjson.dumps(
                {'source_file': output_name.name, 'content': ocr_content},
                option=json_options,
            ).decode()
        )
        output_file = output_file.rename(output_file.with_stem(output_name.stem))
        output_json_file = output_json_file.rename(
            output_json_file.with_name(f'{output_name.stem}.raw.json')
        )
        await upload_file_and_cleanup(event, output_file, progress_message, force_document=True)
        await upload_file_and_cleanup(
            event, output_json_file, progress_message, force_document=True
        )

    if quota_exceeded:
        await status_message.edit(t('gemini_quota_exceeded_partial'))
    else:
        await status_message.edit(t('pdf_ocr_process_completed'))
    rmtree(output_dir, ignore_errors=True)


async def lens_ocr(event: NewMessage.Event | CallbackQuery.Event) -> None:
    input_message = await get_message_for_processing(event)
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('performing_ocr'))
    output_dir = Path(TMP_DIR / str(uuid4()))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        async with download_to_temp_file(
            event,
            input_message,
            progress_message,
            suffix=input_message.file.ext,
            temp_dir=output_dir,
        ) as input_file:
            pages = [input_file]
            if input_file.suffix.lower() == '.pdf':
                pages = []
                with pymupdf.open(input_file) as document:
                    for page_number, page in enumerate(document, start=1):
                        zoom = ocr_page_zoom(page.rect.width)
                        page_file = output_dir / f'{page_number:05}.png'
                        page_file.write_bytes(
                            page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes(
                                'png'
                            )
                        )
                        pages.append(page_file)

            results = []
            async with LensAPI() as api:
                for page_number, page_file in enumerate(pages, start=1):
                    await progress_message.edit(
                        f'<pre>{page_number} / {len(pages)}</pre>'
                        if len(pages) > 1
                        else t('performing_ocr')
                    )
                    result = await api.process_image(page_file)
                    text = (result.get('ocr_text') or '').strip()
                    if len(pages) > 1:
                        text = f'=== Page {page_number} ===\n{text}'
                    if text:
                        results.append(text)

            transcription = '\n\n'.join(results)
            await edit_or_send_as_file(
                event,
                status_message,
                transcription,
                file_name=f'{get_download_name(input_message).stem}.lens.txt',
            )
    except Exception as e:  # noqa: BLE001
        await status_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
    finally:
        delete_message_after(progress_message)
        rmtree(output_dir, ignore_errors=True)


async def mistral_ocr_document(event: NewMessage.Event | CallbackQuery.Event) -> None:
    api_key = getenv('MISTRAL_API_KEY')
    if not api_key:
        await event.reply(f'{t("missing_api_key")}: <code>MISTRAL_API_KEY</code>')
        return

    input_message = await get_message_for_processing(event)
    page_selection = ''
    if isinstance(event, NewMessage.Event) and event.message.text:
        match = MISTRAL_OCR_PATTERN.match(event.message.text)
        page_selection = (match.group(3) if match else '') or ''

    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('performing_ocr'))
    output_dir = TMP_DIR / str(uuid4())
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        async with download_to_temp_file(
            event,
            input_message,
            progress_message,
            suffix=input_message.file.ext,
            temp_dir=output_dir,
        ) as input_file:
            output_name = get_download_name(input_message)
            mime_type = get_message_mime_type(input_message) or guess_type(input_file)[0]
            pages = None
            if mime_type == 'application/pdf' or input_file.suffix.lower() == '.pdf':
                with pymupdf.open(input_file) as doc:
                    selected_pages = parse_ocr_page_selection(page_selection, doc.page_count)
                if not selected_pages:
                    await progress_message.edit(t('invalid_pdf_extract_pages'))
                    return
                pages = [page - 1 for page in selected_pages]

            response = await call_mistral_ocr(input_file, api_key, pages, mime_type)
            markdown, content = format_mistral_ocr_pages(response.get('pages') or [])
            if not content:
                raise RuntimeError('Mistral OCR returned no pages')

            output_file = input_file.with_name(f'{output_name.stem}.md')
            output_json_file = input_file.with_name(f'{output_name.stem}.mistral.raw.json')
            output_file.write_text(markdown)
            output_json_file.write_bytes(
                meteorjson.dumps(
                    {'source_file': output_name.name, 'content': content, 'mistral': response},
                    option=json_options,
                )
            )
            await upload_file_and_cleanup(event, output_file, progress_message, force_document=True)
            await upload_file_and_cleanup(
                event, output_json_file, progress_message, force_document=True
            )

        await status_message.edit(t('pdf_ocr_process_completed'))
    finally:
        delete_message_after(progress_message)
        rmtree(output_dir, ignore_errors=True)


async def gemini_transcribe_with_timestamps(event: NewMessage.Event | CallbackQuery.Event) -> None:
    if not (api_key := getenv('LLM_GEMINI_KEY')):
        await event.reply(f'{t("missing_api_key")}: <code>LLM_GEMINI_KEY</code>')
        return
    message = await get_message_for_processing(event)
    progress = await send_progress_message(event, t('starting_transcription'))
    try:
        with TemporaryDirectory(dir=TMP_DIR, prefix='gemini-transcribe-') as name:
            directory = Path(name)
            audio = directory / 'audio.ogg'
            async with download_to_temp_file(
                event, message, progress, temp_dir=directory
            ) as source:
                await progress.edit(t('converting_media'))
                _, code = await run_command(
                    join(
                        [
                            'ffmpeg',
                            '-v',
                            'error',
                            '-nostdin',
                            '-i',
                            str(source),
                            '-map',
                            '0:a:0',
                            '-ac',
                            '1',
                            '-ar',
                            '16000',
                            '-c:a',
                            'libopus',
                            '-b:a',
                            '32k',
                            str(audio),
                        ]
                    )
                )
                if code:
                    await progress.edit(t('corrupt_media_file'))
                    return
            await progress.edit(t('starting_transcription'))
            async with gemini_audio_file(audio, api_key) as (session, uri):
                result = await call_gemini_with_retries(
                    operation='timestamped transcription',
                    action=lambda: transcribe_gemini_audio(session, uri, api_key, 'ar-EG'),
                )
            text, subtitles = format_gemini_transcript(result)
            if not text:
                await progress.edit(t('no_speech_detected'))
                return
            stem = (
                safe_file_name(get_download_name(message).stem, 'transcription')
                .encode()[:200]
                .decode(errors='ignore')
            )
            for ext, content in (('txt', text), ('srt', subtitles)):
                if content:
                    output = directory / f'{stem}.gemini.{ext}'
                    output.write_text(content)
                    await upload_file_and_cleanup(event, output, progress, force_document=True)
            await progress.edit(
                t('transcription_completed' if subtitles else 'gemini_missing_timestamps')
            )
    except GeminiQuotaExceededError:
        await progress.edit(t('gemini_quota_exceeded'))
    except aiohttp.ClientResponseError as error:
        await progress.edit(
            t('gemini_quota_exceeded' if error.status == 429 else 'failed_to_transcribe')
        )
    except OSError, RuntimeError, aiohttp.ClientError, TimeoutError, ValueError:
        await progress.edit(t('failed_to_transcribe'))


async def gemini_transcribe_media(  # noqa: C901, PLR0911, PLR0912, PLR0915
    event: NewMessage.Event | CallbackQuery.Event,
) -> None:
    model_name = await choose_gemini_model(
        event, prefix='m|gemini_transcribe|model|', transcription=True
    )
    if model_name is None:
        return
    if model_name == GEMINI_TRANSCRIBE_MODEL:
        await gemini_transcribe_with_timestamps(event)
        return

    model = await get_gemini_model(event, model_name)
    if not model:
        return

    input_message = await get_message_for_processing(event)
    language = 'ar'
    if isinstance(event, NewMessage.Event) and event.message.text:
        match = GEMINI_TRANSCRIBE_PATTERN.match(event.message.text)
        language = (match.group(3) if match else 'ar') or 'ar'

    status_message = await send_progress_message(event, t('starting_transcription'))
    progress_message = await send_progress_message(event, f'<pre>{t("process_output")}:</pre>')
    output_dir = Path(TMP_DIR / str(uuid4()))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        async with download_to_temp_file(
            event, input_message, progress_message, temp_dir=output_dir
        ) as input_file_path:
            if not await media_preflight_ok(input_file_path):
                await status_message.edit(t('corrupt_media_file'))
                return
            await progress_message.edit(t('converting_media'))
            try:
                audio_parts = await split_audio_for_transcription(
                    input_file_path,
                    output_dir,
                    'gemini-part',
                    GEMINI_TRANSCRIBE_CHUNK_SECONDS,
                )
            except RuntimeError as e:
                if has_corrupt_media_error(str(e)):
                    await status_message.edit(t('corrupt_media_file'))
                    return
                await status_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
                return
            if not audio_parts:
                await status_message.edit(t('unsupported_file_type'))
                return

            await progress_message.edit(t('starting_transcription'))
            transcription_parts = []
            chunk_count = len(audio_parts)
            total_chars = 0
            empty_chunks = 0
            quota_exceeded_partial = False
            api_key = model.get_key() or getenv('LLM_GEMINI_KEY') or ''
            if not api_key:
                await status_message.edit(f'{t("missing_api_key")}: <code>LLM_GEMINI_KEY</code>')
                return
            for idx, chunk_path in enumerate(audio_parts, start=1):
                if chunk_count > 1:
                    await progress_message.edit(f'<pre>{idx} / {chunk_count}</pre>')
                prompt = f'Transcribe this audio into {language}. Output only the transcription.'
                if chunk_count > 1:
                    prompt = (
                        f'Transcribe this audio chunk {idx} of {chunk_count} into {language}. '
                        'Output only the transcription for this chunk.'
                    )
                try:
                    part = await prompt_with_gemini_file_attachment(
                        model, prompt, chunk_path, api_key
                    )
                except GeminiQuotaExceededError:
                    if not transcription_parts:
                        await status_message.edit(t('gemini_quota_exceeded'))
                        return
                    quota_exceeded_partial = True
                    await status_message.edit(t('gemini_quota_exceeded_partial'))
                    break
                except Exception as e:  # noqa: BLE001
                    await status_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
                    return
                if part:
                    transcription_parts.append(part)
                    part_chars = len(part)
                    total_chars += part_chars
                else:
                    part_chars = 0
                    empty_chunks += 1
                await progress_message.edit(
                    f'<pre>{idx} / {chunk_count} | chars:{part_chars} | total:{total_chars} | empty:{empty_chunks}</pre>'
                )
            transcription = '\n\n'.join(transcription_parts)
            edited = await edit_or_send_as_file(
                event,
                status_message,
                transcription,
                file_name=f'{get_download_name(input_message).stem}.txt',
            )
            if not edited:
                await status_message.edit(
                    t('gemini_quota_exceeded_partial')
                    if quota_exceeded_partial
                    else t('transcription_completed')
                )
    finally:
        delete_message_after(progress_message)
        rmtree(output_dir, ignore_errors=True)


async def run_gemini_custom_prompt(
    event: NewMessage.Event,
    input_message: Message | None,
    match: Any,
    *,
    model_name: str,
) -> None:
    if not input_message:
        await event.reply(t('unsupported_file_type'))
        return

    prompt = match.group(1).strip()
    if not prompt:
        await event.reply(t('invalid_prompt'))
        return

    model = await get_gemini_model(event, model_name)
    if not model:
        return

    mime_type = get_message_mime_type(input_message)
    if not mime_type or mime_type not in model.attachment_types:
        await event.reply(t('unsupported_file_type'))
        return
    status_message = await send_progress_message(event, t('starting_process'))
    progress_message = await send_progress_message(event, t('downloading'))
    output_dir = Path(TMP_DIR / str(uuid4()))
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        async with download_to_temp_file(
            event,
            input_message,
            progress_message,
            suffix=input_message.file.ext,
            temp_dir=output_dir,
        ) as input_file_path:
            await progress_message.edit(t('starting_process'))
            try:
                response = await call_gemini_with_retries(
                    operation='gemini prompt',
                    action=lambda: model.prompt(
                        prompt,
                        attachments=[llm.Attachment(type=mime_type, path=str(input_file_path))],
                    ),
                )
            except GeminiQuotaExceededError:
                await status_message.edit(t('gemini_quota_exceeded'))
                return
            except Exception as e:  # noqa: BLE001
                await status_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
                return
            text = await response.text()
            await edit_or_send_as_file(
                event,
                status_message,
                text,
                file_name=f'{get_download_name(input_message).stem}.txt',
            )
    finally:
        delete_message_after(progress_message)
        rmtree(output_dir, ignore_errors=True)


async def gemini_prompt_with_file(event: NewMessage.Event | CallbackQuery.Event) -> None:
    input_message = await get_message_for_processing(event)
    if isinstance(event, CallbackQuery.Event):
        model_name = await choose_gemini_model(event, prefix='m|gemini_prompt|model|')
        if model_name is None:
            return
        model = await get_gemini_model(event, model_name)
        if not model:
            return

        mime_type = get_message_mime_type(input_message)
        if not mime_type or mime_type not in model.attachment_types:
            await event.reply(t('unsupported_file_type'))
            return
        await event.client.reply_prompts.ask(
            event,
            t('send_prompt'),
            pattern=PROMPT_TEXT_PATTERN,
            handler=partial(run_gemini_custom_prompt, model_name=model_name),
            invalid_reply_text=t('invalid_prompt'),
            media_message_id=input_message.id,
        )
        return

    await event.reply(t('use_inline_prompt'))


class AI(ModuleBase):
    name = 'AI'
    description = t('_ai_module_description')
    commands: ClassVar[ModuleBase.CommandsT] = {
        'gemini ocr': Command(
            handler=gemini_ocr_pdf,
            description=t('_gemini_ocr_description'),
            pattern=GEMINI_OCR_PATTERN,
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
        'lens ocr': Command(
            handler=lens_ocr,
            description=t('_lens_ocr_description'),
            pattern=LENS_OCR_PATTERN,
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
        'mistral ocr': Command(
            handler=mistral_ocr_document,
            description=t('_mistral_ocr_description'),
            pattern=MISTRAL_OCR_PATTERN,
            condition=lambda e, m: has_pdf_file(e, m) or has_photo_or_photo_file(e, m),
            is_applicable_for_reply=True,
        ),
        'gemini transcribe': Command(
            handler=gemini_transcribe_media,
            description=t('_gemini_transcribe_description'),
            pattern=GEMINI_TRANSCRIBE_PATTERN,
            condition=lambda e, m: has_media(e, m, any=True),
            is_applicable_for_reply=True,
        ),
        'gemini prompt': Command(
            handler=gemini_prompt_with_file,
            description=t('_gemini_prompt_description'),
            pattern=GEMINI_PROMPT_PATTERN,
            condition=has_file,
            is_applicable_for_reply=True,
        ),
    }
