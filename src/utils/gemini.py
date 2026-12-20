import logging
from asyncio import sleep
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from math import isfinite
from pathlib import Path
from typing import Any

import aiohttp

from src.utils.subtitles import srt_timestamp

GEMINI_FILES_API_BASE = 'https://generativelanguage.googleapis.com'
GEMINI_TRANSCRIBE_MODEL = 'gemini-transcribe-1'
logger = logging.getLogger(__name__)


@asynccontextmanager
async def gemini_audio_file(
    chunk_path: Path, api_key: str
) -> AsyncIterator[tuple[aiohttp.ClientSession, str]]:
    num_bytes = chunk_path.stat().st_size
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as session:
        async with session.post(
            f'{GEMINI_FILES_API_BASE}/upload/v1beta/files',
            headers={
                'x-goog-api-key': api_key,
                'X-Goog-Upload-Protocol': 'resumable',
                'X-Goog-Upload-Command': 'start',
                'X-Goog-Upload-Header-Content-Length': str(num_bytes),
                'X-Goog-Upload-Header-Content-Type': 'audio/ogg',
                'Content-Type': 'application/json',
            },
            json={'file': {'display_name': chunk_path.name}},
        ) as response:
            response.raise_for_status()
            upload_url = response.headers.get('x-goog-upload-url')
            if not upload_url:
                raise RuntimeError('Gemini Files API upload URL was not returned')

        with chunk_path.open('rb') as source:
            async with session.post(
                upload_url,
                headers={
                    'Content-Length': str(num_bytes),
                    'X-Goog-Upload-Offset': '0',
                    'X-Goog-Upload-Command': 'upload, finalize',
                },
                data=source,
            ) as response:
                response.raise_for_status()
                file_info = (await response.json()).get('file') or {}
        file_uri = file_info.get('uri')
        file_name = file_info.get('name')
        if not file_uri or not file_name:
            raise RuntimeError('Gemini Files API response missing file uri/name')

        try:
            for _ in range(60):
                async with session.get(
                    f'{GEMINI_FILES_API_BASE}/v1beta/{file_name}',
                    headers={'x-goog-api-key': api_key},
                ) as response:
                    response.raise_for_status()
                    payload = await response.json()
                state = str((payload.get('file') or payload).get('state') or '').upper()
                if state == 'ACTIVE':
                    break
                if state in ('FAILED', 'ERROR'):
                    raise RuntimeError(f'Gemini file processing failed: {state}')
                await sleep(2)
            else:
                raise RuntimeError('Timed out waiting for Gemini uploaded file to become active')

            yield session, file_uri
        finally:
            try:
                async with session.delete(
                    f'{GEMINI_FILES_API_BASE}/v1beta/{file_name}',
                    headers={'x-goog-api-key': api_key},
                ) as response:
                    if response.status >= 400:
                        logger.warning('Failed to delete Gemini file: HTTP %s', response.status)
            except aiohttp.ClientError, TimeoutError:
                logger.warning('Failed to delete Gemini file')


async def transcribe_gemini_audio(
    session: aiohttp.ClientSession, file_uri: str, api_key: str, language: str
) -> dict[str, Any]:
    async with session.post(
        f'{GEMINI_FILES_API_BASE}/v1beta/interactions',
        headers={'x-goog-api-key': api_key},
        json={
            'model': GEMINI_TRANSCRIBE_MODEL,
            'store': False,
            'input': [{'type': 'audio', 'uri': file_uri, 'mime_type': 'audio/ogg'}],
            'generation_config': {
                'transcription_config': {
                    'language_codes': [language],
                    'mode': {'type': 'verbatim', 'timestamp_granularities': ['word']},
                }
            },
        },
    ) as response:
        response.raise_for_status()
        result = await response.json()
    if result.get('status') != 'completed':
        raise RuntimeError('Gemini transcription did not complete')
    return result


def format_gemini_transcript(result: dict[str, Any]) -> tuple[str, str]:
    texts: list[str] = []
    cues: list[str] = []
    for step in result.get('steps') or []:
        if step.get('type') != 'model_output':
            continue
        for content in step.get('content') or []:
            if content.get('type') != 'text' or not (text := content.get('text')):
                continue
            texts.append(text)
            raw = text.encode()
            for word in content.get('annotations') or []:
                if word.get('type') != 'word_info':
                    continue
                try:
                    start = float(word['start_offset'].removesuffix('s'))
                    end = float(word['end_offset'].removesuffix('s'))
                except KeyError, AttributeError, ValueError:
                    continue
                if not 0 <= start < end or not isfinite(end):
                    continue
                label = word.get('text') or raw[
                    word.get('start_index', 0) : word.get('end_index', 0)
                ].decode(errors='replace')
                if label.strip():
                    cues.append(
                        f'{len(cues) + 1}\n{srt_timestamp(start)} --> {srt_timestamp(end)}\n{label.strip()}\n'
                    )
    return '\n\n'.join(texts).strip(), '\n'.join(cues)
