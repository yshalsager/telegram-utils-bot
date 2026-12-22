from asyncio import (
    CancelledError,
    create_task,
    get_running_loop,
    run_coroutine_threadsafe,
    shield,
    sleep,
)
from contextlib import suppress
from functools import partial
from math import isfinite
from os import getenv
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any, ClassVar
from urllib.parse import urlsplit

import meteorjson
import regex as re
from humanize import i18n, naturalsize, precisedelta
from telethon import Button
from telethon.events import CallbackQuery, NewMessage
from telethon.tl.custom import Message
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeVideo
from yt_dlp import YoutubeDL
from yt_dlp.utils import PlaylistEntries

from src import STATE_DIR, TMP_DIR
from src.modules.base import ModuleBase
from src.modules.plugins.download_upload import download_from_url
from src.modules.plugins.run import stream_shell_output
from src.utils.command import Command
from src.utils.downloads import upload_file
from src.utils.filters import has_valid_url
from src.utils.i18n import t
from src.utils.json_processing import json_options, process_dict
from src.utils.patterns import HTTP_URL_PATTERN, YOUTUBE_URL_PATTERN
from src.utils.progress import progress_callback
from src.utils.run import format_pre_block
from src.utils.subtitles import convert_subtitles
from src.utils.telegram import (
    delete_callback_after,
    edit_or_send_as_file,
    get_reply_message,
    inline_choice_grid,
    safe_event_edit,
    send_progress_message,
)


def get_cookie_options(state_dir: Path) -> dict[str, Any]:
    profile = state_dir / 'youtube-cookies'
    if (profile / 'cookies.sqlite').is_file():
        return {'cookiesfrombrowser': ('firefox', str(profile.absolute()))}
    cookies_file = state_dir / 'cookies.txt'
    return {'cookiefile': str(cookies_file.absolute())} if cookies_file.exists() else {}


netrc_file = STATE_DIR / '.netrc'
ytdlp_proxy = (
    getenv('YTDLP_PROXY')
    or getenv('ALL_PROXY')
    or getenv('HTTPS_PROXY')
    or getenv('HTTP_PROXY')
    or ''
)
use_aria2 = not ytdlp_proxy.lower().startswith(
    ('socks4://', 'socks4a://', 'socks5://', 'socks5h://')
)

params = {
    **get_cookie_options(STATE_DIR),
    'quiet': True,
    'no_color': True,
    'nocheckcertificate': True,
    'source_address': getenv('YTDLP_SOURCE_ADDRESS'),
    'live_from_start': True,
    'remote_components': ['ejs:github'],
    'format_sort': ['res:480', '+size', 'ext'],
    'restrictfilenames': True,
    'windowsfilenames': True,
    'sleep_interval_requests': 1,
    'extractor_retries': 6,
}

if ytdlp_proxy:
    params['proxy'] = ytdlp_proxy

if use_aria2:
    params['external_downloader'] = 'aria2c'
    params['external_downloader_args'] = {
        'aria2c': [
            '--min-split-size=1M',
            '--max-connection-per-server=16',
            '--max-concurrent-downloads=16',
            '--split=16',
        ],
    }

if netrc_file.exists():
    params['usenetrc'] = True
    params['netrc_location'] = str(netrc_file.absolute())

# https://github.com/Brainicism/bgutil-ytdlp-pot-provider
params['extractor_args'] = {
    'youtube': {'player_client': ['default'], 'skip': ['hls']},
    'youtubepot-bgutilhttp': {'base_url': ['http://bgutil-provider:4416']},
}

FFMPEG_METADATA_PP = {
    'key': 'FFmpegMetadata',
    'add_metadata': True,
    'add_chapters': True,
}
THUMB_PP = {
    'key': 'FFmpegThumbnailsConvertor',
    'format': 'jpg',
    'when': 'before_dl',
}
FFMPEG_VIDEO_CONVERT_PP = {
    'key': 'FFmpegVideoConvertor',
    'preferedformat': 'mp4',
}
AUDIO_EXTRACT_PP = {
    'key': 'FFmpegExtractAudio',
    'preferredcodec': 'opus',
    'preferredquality': '64',
}


def sanitize_filename(text: str) -> str:
    return str(re.sub(r'[/\\:*?\"<>|]', '_', text))


async def convert_webm_to_ogg(
    event: NewMessage.Event | CallbackQuery.Event,
    input_path: Path,
    status_message: Message,
    progress_message: Message,
) -> Path:
    output_path = input_path.with_suffix('.ogg')
    command = f'ffmpeg -hide_banner -y -i "{input_path}" -vn -c:a copy "{output_path}"'
    await stream_shell_output(event, command, status_message, progress_message)
    if output_path.exists():
        input_path.unlink(missing_ok=True)
        return output_path
    return input_path


async def get_target_message(event: NewMessage.Event | CallbackQuery.Event) -> Message:
    return (
        await get_reply_message(event, previous=True)
        if isinstance(event, CallbackQuery.Event)
        else event.message
    )


def extract_link(text: str) -> str | None:
    if match := re.search(HTTP_URL_PATTERN, text):
        return str(match.group(0))
    return None


def youtube_thumbnail_urls(text: str) -> list[str]:
    if not (match := re.search(YOUTUBE_URL_PATTERN, text)):
        return []
    video_id = match.group(1).split('?', 1)[0].strip('/')
    return [
        f'https://img.youtube.com/vi/{video_id}/{name}.jpg'
        for name in ('maxresdefault', 'sddefault', 'hqdefault', 'mqdefault', 'default')
    ]


def pick_storyboard_format(info_dict: dict[str, Any]) -> dict[str, Any] | None:
    storyboards = [
        f
        for f in info_dict.get('formats', [])
        if f.get('format_note') == 'storyboard' and f.get('fragments')
    ]
    return next((f for f in storyboards if f.get('format_id') == 'sb1'), None) or (
        max(storyboards, key=lambda f: len(f.get('fragments') or [])) if storyboards else None
    )


def parse_playlist_items_arg(text: str) -> str | None:
    command_parts = text.split(maxsplit=2)
    if not command_parts or command_parts[0] != '/ytdown':
        return None
    playlist_items = command_parts[2].strip() if len(command_parts) > 2 else None
    if playlist_items:
        tuple(PlaylistEntries.parse_playlist_items(playlist_items))
    return playlist_items


PLAYLIST_LINK = re.compile(
    r'https?://(?:(?:www\.|m\.)?youtube\.com|youtu\.be)/[^\s]*[?&]list=[\w-]+[^\s]*', re.I
)
PLAYLIST_SELECTION = re.compile(
    r'^\s*\d{1,6}(?:\s*[-–]\s*\d{1,6})?(?:\s*[,،]\s*\d{1,6}(?:\s*[-–]\s*\d{1,6})?)*\s*$'
)
MAX_PLAYLIST_SELECTION = 30


def selected_playlist_positions(text: str) -> list[int]:
    if not PLAYLIST_SELECTION.fullmatch(text):
        raise ValueError('Invalid playlist selection')
    positions: set[int] = set()
    for item in re.split(r'[,،]', text):
        first, *last = map(int, re.split(r'[-–]', item))
        end = last[0] if last else first
        if not 1 <= first <= end or end - first >= MAX_PLAYLIST_SELECTION:
            raise ValueError('Invalid playlist range')
        positions.update(range(first, end + 1))
        if len(positions) > MAX_PLAYLIST_SELECTION:
            raise ValueError('Too many playlist items')
    return sorted(positions)


def should_ignore_playlist_entry_errors(link: str, playlist_items: str | None = None) -> bool:
    return bool(playlist_items or re.search(r'(?:[?&]list=|/playlist\?)', link))


def valid_entries(info_dict: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(info_dict, dict):
        return []
    entries = info_dict.get('entries')
    if entries is None:
        return [info_dict]
    return [entry for entry in entries if isinstance(entry, dict)]


def silence_background_error(future: Any) -> None:
    with suppress(Exception):
        future.exception()


def playlist_progress_match_filter(progress_message: Message, base_text: str) -> Any:
    loop = get_running_loop()
    state = {'last_idx': 0, 'last_update': 0.0}

    def match_filter(info_dict: dict[str, Any], *, incomplete: bool = False) -> None:
        idx = info_dict.get('playlist_autonumber')
        total = info_dict.get('n_entries')
        if not isinstance(idx, int) or not isinstance(total, int) or idx <= 0 or total <= 1:
            return

        now = monotonic()
        should_update = idx != state['last_idx'] and (
            now - state['last_update'] >= 1.2 or idx == total
        )
        if not should_update:
            return

        state['last_idx'] = idx
        state['last_update'] = now
        future = run_coroutine_threadsafe(
            progress_message.edit(f'{base_text}\n{idx}/{total}'), loop
        )
        future.add_done_callback(silence_background_error)
        return

    return match_filter


async def get_link_from_event(event: NewMessage.Event | CallbackQuery.Event) -> str | None:
    message = await get_target_message(event)
    return extract_link(message.raw_text)


def ydl_progress_hooks(message: Message) -> list[Any]:
    return [partial(download_hook, message=message, loop=get_running_loop())]


async def ydl_extract(link: str, ydl_opts: dict[str, Any], *, download: bool) -> dict[str, Any]:
    def extract_info(options: dict[str, Any]) -> dict[str, Any]:
        with YoutubeDL(options) as ydl:
            return ydl.extract_info(link, download=download)

    retry_count = 0
    backoff_seconds = 10
    used_native_downloader_fallback = False
    current_ydl_opts = ydl_opts
    while True:
        try:
            return await get_running_loop().run_in_executor(
                None,
                extract_info,
                current_ydl_opts,
            )
        except Exception as e:
            error_text = str(e)
            if (
                download
                and not used_native_downloader_fallback
                and current_ydl_opts.get('external_downloader') == 'aria2c'
                and (
                    'ERROR: Postprocessing:' in error_text
                    or 'ERROR: ffmpeg exited with code 1' in error_text
                    or 'Invalid data found when processing input' in error_text
                    or 'aria2c exited with code 22' in error_text
                )
            ):
                used_native_downloader_fallback = True
                current_ydl_opts = {
                    **current_ydl_opts,
                    'overwrites': True,
                }
                current_ydl_opts.pop('external_downloader', None)
                current_ydl_opts.pop('external_downloader_args', None)
                continue
            if (
                not any(code in error_text for code in ('HTTP Error 403', 'HTTP Error 429'))
                or retry_count >= 3
            ):
                raise
            retry_count += 1
            await sleep(backoff_seconds)
            backoff_seconds *= 2


def build_caption(
    title: str,
    url: str,
    lines: list[str],
    *,
    title_suffix: str = '',
    blank_line_before_url: bool = True,
) -> str:
    caption = f'<b>{title}</b>{title_suffix}'
    if lines:
        caption += f'\n\n{"\n".join(lines)}'
    caption += ('\n\n' if blank_line_before_url else '\n') + url
    return caption


def mime_type_for_path(file_path: Path) -> str | None:
    suffix = file_path.suffix.lower()
    if suffix == '.mp4':
        return 'video/mp4'
    if suffix == '.ogg':
        return 'audio/ogg'
    if suffix == '.m4a':
        return 'audio/mp4'
    return None


def cleanup_paths(paths: set[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def media_attributes(
    entry: dict[str, Any],
    *,
    is_audio: bool,
    duration: int | None = None,
    title: str | None = None,
) -> list[Any]:
    if is_audio:
        return [
            DocumentAttributeAudio(
                duration=int(duration if duration is not None else entry.get('duration') or 0),
                title=title or entry.get('title'),
                performer=entry.get('uploader'),
                voice=False,
            )
        ]

    return [
        DocumentAttributeVideo(
            duration=int(duration if duration is not None else entry.get('duration') or 0),
            w=entry.get('width') or 0,
            h=entry.get('height') or 0,
            supports_streaming=True,
        )
    ]


def download_hook(d: dict[str, Any], message: Message, loop: Any) -> None:
    # This won't work with external downloader
    if d['status'] == 'downloading':
        total = d.get('total_bytes') or d.get('total_bytes_estimate', 0)
        current = d.get('downloaded_bytes', 0)
        run_coroutine_threadsafe(
            progress_callback(current, total, message, t('downloading')),
            loop,
        )


def calculate_common_formats_and_sizes(
    info_dict: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, int], int, int]:
    entries = valid_entries(info_dict)
    common_formats: dict[str, Any] = {}
    total_sizes: dict[str, int] = {}
    worst_audio_size = 0

    for entry in entries:
        formats = entry.get('formats', [])
        entry_formats = {
            f['format_id']: {
                'format_id': f['format_id'],
                'acodec': f.get('acodec'),
                'vcodec': f.get('vcodec'),
                'format': f.get('format'),
                'ext': f.get('ext'),
            }
            for f in formats
        }

        if not common_formats:
            common_formats = entry_formats
        else:
            common_formats = {k: v for k, v in common_formats.items() if k in entry_formats}

        for f in formats:
            format_id = f['format_id']
            size = f.get('filesize_approx', 0) or 0
            total_sizes[format_id] = total_sizes.get(format_id, 0) + size

            if f.get('acodec') != 'none' and f.get('vcodec') == 'none':
                worst_audio_size = max(worst_audio_size, size)

    return common_formats, total_sizes, worst_audio_size, len(entries)


def hms_to_seconds(time_str: str) -> int:
    h, m, s = time_str.split(':')
    return int(h) * 3600 + int(m) * 60 + int(s)


def pick_thumb(dir_path: Path, pattern: str) -> tuple[Path | None, set[Path]]:
    candidates = [p for p in dir_path.glob(pattern) if p.suffix.lower() in {'.jpg', '.jpeg'}]
    candidates.sort(key=lambda p: p.name)
    thumb_path = candidates[0] if candidates else None
    return thumb_path, {thumb_path} if thumb_path else set()


CLIP_RANGE = re.compile(r'^\s*(\d{1,3}(?::\d{2}){1,2})\s*[-–]\s*(\d{1,3}(?::\d{2}){1,2})\s*$')


def normalize_clip_timestamp(text: str) -> str:
    parts = [int(part) for part in text.split(':')]
    hours, minutes, seconds = [0, *parts] if len(parts) == 2 else parts
    if seconds >= 60 or (len(parts) == 3 and minutes >= 60):
        raise ValueError('Invalid timestamp')
    return f'{hours + minutes // 60:02d}:{minutes % 60:02d}:{seconds:02d}'


async def request_segment(event: NewMessage.Event | CallbackQuery.Event, *, audio: bool) -> None:
    command = 'ytaudio' if audio else 'ytclip'
    download = download_audio_segment if audio else download_video_segment
    if isinstance(event, CallbackQuery.Event):

        async def on_range(reply: NewMessage.Event, source: Message | None, match: Any) -> None:
            link = extract_link(source.raw_text or '') if source else None
            if not link:
                await reply.reply(t('no_valid_url_found'))
                return
            if PLAYLIST_LINK.fullmatch(link) and urlsplit(link).path.rstrip('/') == '/playlist':
                await reply.reply(t('ytclip_video_required'))
                return
            try:
                start, end = map(normalize_clip_timestamp, match.groups())
                if hms_to_seconds(start) >= hms_to_seconds(end):
                    raise ValueError('End must be after start')
            except ValueError:
                await reply.reply(t('invalid_ytclip_range', example='12:30-14:05'))
                return
            await download(reply, link, start, end)

        await event.client.reply_prompts.ask(
            event,
            t('ytclip_range_prompt', example='12:30-14:05', hour_example='01:12:30-01:14:05'),
            pattern=CLIP_RANGE,
            handler=on_range,
            invalid_reply_text=t('invalid_ytclip_range', example='12:30-14:05'),
        )
        return

    match = re.fullmatch(
        rf'/{command}\s+({HTTP_URL_PATTERN})\s+(\d{{2}}:[0-5]\d:[0-5]\d)\s+(\d{{2}}:[0-5]\d:[0-5]\d)',
        event.message.raw_text or '',
    )
    if not match or hms_to_seconds(match[2]) >= hms_to_seconds(match[3]):
        await event.reply(t(f'invalid_{command}_command'))
        return
    await download(event, *match.groups())


async def extract_clip(link: str, options: dict[str, Any]) -> dict[str, Any]:
    task = create_task(ydl_extract(link, options, download=True))
    try:
        return await shield(task)
    except CancelledError:
        # The downloader thread can still write to the job directory after cancellation.
        with suppress(Exception):
            await task
        raise


async def download_video_segment(
    event: NewMessage.Event, link: str, start_time: str, end_time: str
) -> None:
    progress_message = await send_progress_message(event, t('starting_download'))
    start_seconds = hms_to_seconds(start_time)
    end_seconds = hms_to_seconds(end_time)

    def download_ranges(*_: Any) -> list[dict[str, float]]:
        return [{'start_time': float(start_seconds), 'end_time': float(end_seconds)}]

    with TemporaryDirectory(dir=TMP_DIR, prefix='ytclip-') as name:
        directory = Path(name)
        ydl_opts = {
            **params,
            'noplaylist': True,
            'format': 'bv*[height<=480]+ba/b[height<=480]',
            'outtmpl': str(directory / f'%(id)s-{start_seconds}-{end_seconds}.%(ext)s'),
            'progress_hooks': ydl_progress_hooks(progress_message),
            'postprocessors': [FFMPEG_VIDEO_CONVERT_PP, FFMPEG_METADATA_PP, THUMB_PP],
            'writethumbnail': True,
            'download_ranges': download_ranges,
            'force_keyframes_at_cuts': True,
        }

        try:
            info_dict = await extract_clip(link, ydl_opts)
            file_candidates = [
                p
                for p in directory.glob(f'{info_dict["id"]}-{start_seconds}-{end_seconds}.*')
                if p.suffix.lower() == '.mp4'
            ]
            file_candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
            if not file_candidates:
                await progress_message.edit(t('an_error_occurred', error=t('no_file_found')))
                return
            file_path = file_candidates[0]

            thumb_path, _ = pick_thumb(
                directory, f'{info_dict["id"]}-{start_seconds}-{end_seconds}.*'
            )
            await progress_message.edit(t('uploading_file'))

            safe_title = sanitize_filename(info_dict['title'])
            start_slug = start_time.replace(':', '-')
            end_slug = end_time.replace(':', '-')
            file_path = file_path.rename(
                file_path.with_name(f'{safe_title}-{start_slug}-{end_slug}{file_path.suffix}')
            )

            attributes = media_attributes(
                info_dict,
                is_audio=False,
                duration=end_seconds - start_seconds,
            )
            await upload_file(
                event,
                file_path,
                progress_message,
                caption=build_caption(
                    info_dict['title'],
                    info_dict['webpage_url'],
                    [
                        f'👤 {info_dict.get("uploader", "")}',
                        f'⏱ {start_time} - {end_time}',
                        f'💾 {naturalsize(file_path.stat().st_size, binary=True)}',
                    ],
                ),
                attributes=attributes,
                supports_streaming=True,
                mime_type='video/mp4' if file_path.suffix.lower() == '.mp4' else None,
                thumb=str(thumb_path) if thumb_path else None,
            )
            await progress_message.edit(t('download_and_upload_completed'))
        except Exception as e:  # noqa: BLE001
            await progress_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))


async def get_info(event: NewMessage.Event | CallbackQuery.Event) -> None:
    progress_message = await send_progress_message(event, t('fetching_information'))
    link = await get_link_from_event(event)
    if not link:
        await progress_message.edit(t('no_valid_url_found'))
        return
    ydl_opts = {
        **params,
        'progress_hooks': ydl_progress_hooks(progress_message),
    }
    try:
        info_dict = await ydl_extract(link, ydl_opts, download=False)
        processed_info = process_dict(info_dict)
        json_str = meteorjson.dumps(processed_info, option=json_options).decode()
        edited = await edit_or_send_as_file(
            event,
            progress_message,
            text=f'<pre>{json_str}</pre>',
            file_name=f'{info_dict["id"]}.json',
            caption=f'<b>{info_dict["title"]}</b>\n\n'
            f"👤 <a href='{info_dict.get('uploader_url', '')}'>{info_dict.get('uploader', '')}</a>\n"
            f'📽️ {len(info_dict.get("entries", [1]))}\n'
            f'{info_dict["webpage_url"]}',
        )
        if not edited:
            await progress_message.delete()
    except Exception as e:  # noqa: BLE001
        await progress_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))


async def get_youtube_thumbnail(event: NewMessage.Event | CallbackQuery.Event) -> None:
    progress_message = await send_progress_message(event, t('starting_download'))
    thumbnail_urls = youtube_thumbnail_urls(await get_link_from_event(event) or '')
    if not thumbnail_urls:
        await progress_message.edit(t('no_valid_url_found'))
        return

    for thumbnail_url in thumbnail_urls:
        output_file = await download_from_url(
            event,
            thumbnail_url,
            TMP_DIR,
            progress_message,
            filename=thumbnail_url.split('/vi/', 1)[1].replace('/', '_'),
        )
        if output_file.exists() and output_file.stat().st_size:
            await upload_file(event, output_file, progress_message, caption=thumbnail_url)
            output_file.unlink(missing_ok=True)
            await progress_message.edit(t('download_and_upload_completed'))
            return
    await progress_message.edit(t('no_file_found'))


async def get_youtube_storyboard(event: NewMessage.Event | CallbackQuery.Event) -> None:
    progress_message = await send_progress_message(event, t('starting_download'))
    link = await get_link_from_event(event)
    if not link:
        await progress_message.edit(t('no_valid_url_found'))
        return

    info_dict = await ydl_extract(link, params, download=False)
    storyboard = pick_storyboard_format(info_dict)
    if not storyboard:
        await progress_message.edit(t('no_file_found'))
        return

    files = []
    for idx, fragment in enumerate(storyboard['fragments'], start=1):
        output_file = await download_from_url(
            event,
            fragment['url'],
            TMP_DIR,
            progress_message,
            filename=f'{info_dict["id"]}_{storyboard["format_id"]}_{idx:03}.jpg',
        )
        if output_file.exists() and output_file.stat().st_size:
            files.append(output_file)

    if not files:
        await progress_message.edit(t('no_file_found'))
        return

    await progress_message.edit(t('uploading_file'))
    for idx in range(0, len(files), 10):
        await event.client.send_file(event.chat_id, files[idx : idx + 10])
    cleanup_paths(set(files))
    await progress_message.edit(t('download_and_upload_completed'))


async def get_subtitles(event: NewMessage.Event) -> None:
    progress_message = await send_progress_message(event, t('downloading_subtitles'))
    message = await get_target_message(event)
    link = extract_link(message.raw_text)
    if not link:
        await progress_message.edit(t('no_valid_url_found'))
        return
    if match := re.search(r'\s+([a-z]{2})\s+', message.raw_text):
        language = match.group(1)
    else:
        language = 'ar'
    ydl_opts = {
        **params,
        'skip_download': True,
        'writeautomaticsub': True,
        'writesubtitles': True,
        'subtitleslangs': [language, f'{language}-orig'],
        'outtmpl': str(TMP_DIR / '%(title)s.%(ext)s'),
        'progress_hooks': ydl_progress_hooks(progress_message),
        **({'ignoreerrors': True} if should_ignore_playlist_entry_errors(link) else {}),
    }
    try:
        info_dict = await ydl_extract(link, ydl_opts, download=True)
    except Exception as e:  # noqa: BLE001
        await progress_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
        return

    entries = valid_entries(info_dict)
    for entry in entries:
        subs = entry.get('requested_subtitles', {})
        if not subs:
            await progress_message.edit(t('no_subtitles_found', item=entry.get('id')))
            continue
        for lang, sub_info in subs.items():
            vtt_path = Path(sub_info.get('filepath', ''))
            if not vtt_path.exists():
                continue
            srt_path = vtt_path.with_suffix('.srt')
            txt_path = vtt_path.with_suffix('.txt')
            await convert_subtitles(vtt_path, srt_path, txt_path)
            for file in [srt_path, txt_path]:
                file_path = file.rename(
                    file.with_stem(f'{sanitize_filename(entry["title"])}-{lang}')
                )
                await upload_file(
                    event,
                    file_path,
                    progress_message,
                    caption=entry.get('webpage_url', ''),
                )
                file_path.unlink(missing_ok=True)
            vtt_path.unlink(missing_ok=True)
    await progress_message.delete()


async def get_formats(event: NewMessage.Event | CallbackQuery.Event) -> None:
    fetching_formats_text = t('fetching_available_formats')
    progress_message = await send_progress_message(event, fetching_formats_text)
    link = await get_link_from_event(event)
    if not link:
        await progress_message.edit(t('no_valid_url_found'))
        return
    try:
        ydl_opts = {
            **params,
            'listformats': True,
            'match_filter': playlist_progress_match_filter(progress_message, fetching_formats_text),
            **({'ignoreerrors': True} if should_ignore_playlist_entry_errors(link) else {}),
        }
        info_dict = await ydl_extract(link, ydl_opts, download=False)
        common_formats, total_sizes, worst_audio_size, entry_count = (
            calculate_common_formats_and_sizes(info_dict)
        )
        if not common_formats:
            await progress_message.edit(t('no_formats_found'))
            return

        format_list = []
        for format_id, f in common_formats.items():
            if format_id not in total_sizes or total_sizes[format_id] == 0:
                continue
            total_size = total_sizes[format_id]
            if f['vcodec'] != 'none':
                total_size += worst_audio_size * entry_count
            format_name = (
                f'🖥 {f["format"]} | 📁 {f["ext"]} | 💾 {naturalsize(total_size, binary=True)}'
            )
            format_list.append(format_name)

        await edit_or_send_as_file(
            event,
            progress_message,
            text=f'<b>{t("available_formats")} ({entry_count} items):</b>\n\n{"\n".join(format_list)}',
            file_name=f'{info_dict["id"]}_formats.txt',
            caption=info_dict['webpage_url'],
        )
    except Exception as e:  # noqa: BLE001
        await progress_message.edit(f'An error occurred:\n<pre>{e!s}</pre>')


def playlist_selection_condition(event: NewMessage.Event, reply: Message | None) -> bool:
    return bool(
        PLAYLIST_LINK.fullmatch(extract_link((reply or event.message).raw_text or '') or '')
    )


def format_playlist_length(info: dict[str, Any]) -> str:
    entries = info['entries']
    count = max(len(entries), info.get('playlist_count') or 0)
    unavailable = count - len(entries)
    durations = []
    for entry in entries:
        if not entry or entry.get('availability') == 'private':
            unavailable += 1
            continue
        duration = entry.get('duration')
        if isinstance(duration, (int, float)) and isfinite(duration) and duration > 0:
            durations.append(duration)
        elif entry.get('title') in ('[Private video]', '[Deleted video]'):
            unavailable += 1

    positions = f'1–{count}, ' if count > 1 else ''
    lines = [
        t('ytplaylistlength_count', videos=count, positions=positions, unavailable=unavailable)
    ]
    unknown = count - unavailable - len(durations)
    if unknown:
        lines.append(t('ytplaylistlength_unknown', videos=unknown))
    if not durations:
        return '\n'.join([*lines, '', t('ytplaylistlength_no_durations')])

    total = sum(durations)
    duration_text = partial(precisedelta, format='%0.0f', suppress=['months', 'years'])
    arabic = getenv('BOT_LANGUAGE', '').split('_', 1)[0] == 'ar'
    if arabic:
        i18n.activate('ar')
    try:
        lines.extend(
            [
                '',
                t(
                    'ytplaylistlength_average',
                    duration=duration_text(round(total / len(durations))),
                ),
                t('ytplaylistlength_total', duration=duration_text(round(total))),
                '',
            ]
        )
        lines.extend(
            t(
                'ytplaylistlength_speed',
                speed=f'{speed:.2f}',
                duration=duration_text(round(total / speed)),
            )
            for speed in (1.25, 1.5, 1.75, 2.0)
        )
    finally:
        if arabic:
            i18n.deactivate()
    return '\n'.join(lines)


async def get_playlist_length(event: NewMessage.Event | CallbackQuery.Event) -> None:
    message = await get_target_message(event)
    link = extract_link(message.raw_text or '') if message else None
    if not link or not PLAYLIST_LINK.fullmatch(link):
        await event.reply(t('no_valid_url_found'))
        return
    progress = await send_progress_message(event, t('fetching_information'))
    try:
        info = await ydl_extract(
            link, {**params, 'extract_flat': 'in_playlist', 'noplaylist': False}, download=False
        )
    except Exception as error:  # noqa: BLE001
        await progress.edit(t('an_error_occurred', error=f'\n{format_pre_block(str(error))}'))
        return
    if not info or info.get('entries') is None:
        await progress.edit(t('ytplaylistlength_not_playlist'))
        return
    await progress.edit(format_playlist_length(info), parse_mode=None)


async def request_playlist_selection(event: NewMessage.Event | CallbackQuery.Event) -> None:
    if not isinstance(event, CallbackQuery.Event):
        await event.reply(t('ytselect_prompt'))
        return

    async def preview(reply: NewMessage.Event, source: Message | None, match: Any) -> None:
        link = extract_link(source.raw_text or '') if source else None
        if not source or not link or not PLAYLIST_LINK.fullmatch(link):
            await reply.reply(t('no_valid_url_found'))
            return
        try:
            positions = selected_playlist_positions(match[0])
        except ValueError:
            await reply.reply(t('ytselect_invalid'))
            return
        selection = ','.join(map(str, positions))
        progress = await send_progress_message(reply, t('fetching_available_formats'))
        try:
            info = await ydl_extract(
                link,
                {**params, 'extract_flat': 'in_playlist', 'playlist_items': selection},
                download=False,
            )
        except Exception as error:  # noqa: BLE001
            await progress.edit(t('an_error_occurred', error=f'\n{format_pre_block(str(error))}'))
            return
        entries = info.get('entries') or []
        indices = info.get('requested_entries') or range(1, len(entries) + 1)
        titles = {
            index: entry.get('title')
            for index, entry in zip(indices, entries, strict=False)
            if entry
        }
        if not all(titles.get(index) for index in positions):
            await progress.edit(t('ytselect_missing_entries'))
            return
        lines = [f'{index}. {" ".join(str(titles[index]).split())[:55]}' for index in positions]
        # Use the confirmed URL even if the original message is edited.
        confirmation = await reply.client.send_message(
            reply.chat_id,
            '\n'.join([selection, link, t('ytselect_preview'), *lines]),
            reply_to=source.id,
            parse_mode=None,
            link_preview=False,
        )
        await reply.client.send_message(
            reply.chat_id,
            t('choose_format_type'),
            reply_to=confirmation.id,
            buttons=[
                [
                    Button.inline(t(kind), f'ytdown|type|{kind}|selection')
                    for kind in ('audio', 'video')
                ]
            ],
        )
        await progress.delete()

    await event.client.reply_prompts.ask(
        event,
        t('ytselect_prompt'),
        pattern=PLAYLIST_SELECTION,
        handler=preview,
        invalid_reply_text=t('ytselect_invalid'),
    )


async def download_media(event: NewMessage.Event | CallbackQuery.Event) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915
    is_url_event = (
        isinstance(event, CallbackQuery.Event)
        and event.data
        and event.data.decode().endswith('ytdown')
    )
    if isinstance(event, NewMessage.Event):
        try:
            parse_playlist_items_arg(event.message.raw_text)
        except ValueError:
            await event.reply(t('invalid_ytdown_command'))
            return
        text = t('choose_format_type')
        buttons = [
            [
                Button.inline(t('audio'), 'ytdown|type|audio'),
                Button.inline(t('video'), 'ytdown|type|video'),
            ]
        ]
        await event.reply(text, buttons=buttons)
        return

    data = event.data.decode() if event.data else ''
    selected = data.endswith('|selection')
    suffix = '|selection' if selected else ''
    if selected and data.startswith('ytdown|type|'):
        _type = data.split('|')[2]
        _format = ''
    elif data.startswith('ytdown|type|') or is_url_event:
        _type = await inline_choice_grid(
            event,
            prefix='ytdown|type|',
            prompt_text=t('choose_format_type'),
            pairs=[
                (t('audio'), 'ytdown|type|audio'),
                (t('video'), 'ytdown|type|video'),
            ],
            cols=2,
            cast=str,
        )
        if _type is None:
            return
        _format = ''
    else:
        parts = data.split('|')
        _type = parts[1] if len(parts) > 1 else ''
        _format = parts[2] if len(parts) > 2 else ''

    if _type not in ('audio', 'video'):
        await event.answer(t('invalid_ytdown_command'), alert=True)
        return

    reply_message = await get_reply_message(event, previous=True)
    try:
        text = (reply_message.raw_text or '') if reply_message else ''
        if selected:
            selection, link, *_ = text.splitlines()
            playlist_items = ','.join(map(str, selected_playlist_positions(selection)))
        else:
            link = extract_link(text)
            playlist_items = parse_playlist_items_arg(text)
    except ValueError:
        await safe_event_edit(
            event, t('ytselect_invalid' if selected else 'invalid_ytdown_command')
        )
        return
    if not link or (selected and not PLAYLIST_LINK.fullmatch(link)):
        await safe_event_edit(event, t('no_valid_url_found'))
        return
    progress_message = await send_progress_message(event, t('starting_process'))
    ignore_playlist_errors = should_ignore_playlist_entry_errors(link, playlist_items)

    if _type in ('audio', 'video') and not _format:
        fetching_formats_text = t('fetching_available_formats')
        await progress_message.edit(fetching_formats_text)
        ydl_opts = {
            **params,
            'listformats': True,
            'match_filter': playlist_progress_match_filter(progress_message, fetching_formats_text),
            **({'ignoreerrors': True} if ignore_playlist_errors else {}),
            **({'playlist_items': playlist_items} if playlist_items else {}),
        }
        try:
            info_dict = await ydl_extract(link, ydl_opts, download=False)
        except Exception as e:  # noqa: BLE001
            await progress_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))
            return
        common_formats, total_sizes, worst_audio_size, entry_count = (
            calculate_common_formats_and_sizes(info_dict)
        )
        if not common_formats:
            await progress_message.edit(t('no_formats_found'))
            return

        buttons = []
        for format_id, f in common_formats.items():
            if format_id not in total_sizes or total_sizes[format_id] == 0:
                continue
            total_size = total_sizes[format_id]
            if f['vcodec'] != 'none':
                total_size += worst_audio_size * entry_count
            if (_type == 'audio' and f['acodec'] != 'none' and f['vcodec'] == 'none') or (
                _type == 'video' and f['vcodec'] != 'none'
            ):
                format_name = f'{f["format"]} | {f["ext"]} | {naturalsize(total_size, binary=True)}'
                buttons.append([Button.inline(format_name, f'ytdown|{_type}|{format_id}{suffix}')])
        if not buttons:
            names = ('ba', 'wa') if _type == 'audio' else ('bv', 'wv')
            buttons.append(
                [Button.inline(name, f'ytdown|{_type}|{name}{suffix}') for name in names]
            )
        await safe_event_edit(
            event,
            t('choose_format_for', type=t(_type), entry_count=entry_count),
            buttons=buttons,
        )
        return

    # User selected a specific format
    await progress_message.edit(t('starting_download'))
    format_id = _format if _type == 'audio' else f'{_format}+worstaudio/best'
    delete_callback_after(event)
    post_processors = [FFMPEG_METADATA_PP, THUMB_PP]
    if _type == 'video':
        post_processors.insert(0, FFMPEG_VIDEO_CONVERT_PP)
    ydl_opts = {
        **params,
        'format': format_id,
        'outtmpl': str(TMP_DIR / '%(id)s.%(ext)s'),
        'progress_hooks': ydl_progress_hooks(progress_message),
        'match_filter': playlist_progress_match_filter(progress_message, t('starting_download')),
        'writethumbnail': True,
        'postprocessors': post_processors,
        **({'ignoreerrors': True} if ignore_playlist_errors else {}),
        **({'playlist_items': playlist_items} if playlist_items else {}),
    }

    try:
        info_dict = await ydl_extract(link, ydl_opts, download=True)
        entries = valid_entries(info_dict)
        if not entries:
            await progress_message.edit(t('an_error_occurred', error=t('no_file_found')))
            return
        entry_count = len(entries)
        for idx, entry in enumerate(entries, start=1):
            entry_path = (
                entry.get('filepath')
                or entry.get('_filename')
                or (entry.get('requested_downloads') or [{}])[0].get('filepath')
            )
            file_path = (
                Path(entry_path)
                if entry_path
                else Path(TMP_DIR / f'{entry["id"]}.{entry["ext"] if _type == "video" else "opus"}')
            )
            thumb_path, thumb_cleanup_paths = pick_thumb(TMP_DIR, f'{entry["id"]}.*')
            await progress_message.edit(f'{t("uploading_file")} {idx}/{entry_count}')
            is_audio = entry.get('vcodec') == 'none'
            attributes = media_attributes(entry, is_audio=is_audio)
            file_path = file_path.rename(file_path.with_stem(sanitize_filename(entry['title'])))

            if is_audio and file_path.suffix.lower() == '.webm':
                file_path = await convert_webm_to_ogg(
                    event, file_path, progress_message, progress_message
                )

            await upload_file(
                event,
                file_path,
                progress_message,
                caption=build_caption(
                    entry['title'],
                    entry['webpage_url'],
                    [
                        f'👤 {entry.get("uploader", "")}',
                        f'⏱ {entry.get("duration_string", "")}',
                        f'💾 {naturalsize(file_path.stat().st_size, binary=True)}',
                        f'📅 {entry.get("upload_date", "")}',
                    ],
                ),
                attributes=attributes,
                supports_streaming=entry.get('vcodec') != 'none',
                mime_type=mime_type_for_path(file_path),
                thumb=str(thumb_path) if thumb_path else None,
            )
            file_path.unlink(missing_ok=True)
            cleanup_paths(thumb_cleanup_paths)

        await progress_message.edit(t('download_and_upload_completed'))
    except Exception as e:  # noqa: BLE001
        await progress_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))


async def download_audio_segment(
    event: NewMessage.Event, link: str, start_time: str, end_time: str
) -> None:
    progress_message = await send_progress_message(event, t('starting_audio_download'))
    start_seconds = hms_to_seconds(start_time)
    end_seconds = hms_to_seconds(end_time)
    with TemporaryDirectory(dir=TMP_DIR, prefix='ytclip-') as name:
        directory = Path(name)
        ydl_opts = {
            **params,
            'noplaylist': True,
            'format': 'wa',
            'outtmpl': str(directory / f'%(id)s-{start_seconds}-{end_seconds}.%(ext)s'),
            'progress_hooks': ydl_progress_hooks(progress_message),
            'postprocessors': [THUMB_PP, AUDIO_EXTRACT_PP],
            'writethumbnail': True,
            'external_downloader': 'ffmpeg_i',
            'external_downloader_args': ['-ss', str(start_seconds), '-to', str(end_seconds)],
        }

        try:
            info_dict = await extract_clip(link, ydl_opts)
            file_path = Path(directory / f'{info_dict["id"]}-{start_seconds}-{end_seconds}.opus')
            file_path = file_path.rename(file_path.with_suffix('.ogg'))
            thumb_path, _ = pick_thumb(
                directory, f'{info_dict["id"]}-{start_seconds}-{end_seconds}.*'
            )
            await progress_message.edit(t('uploading_audio_segment'))
            attributes = media_attributes(
                info_dict,
                is_audio=True,
                duration=end_seconds - start_seconds,
                title=f'{info_dict["title"]} ({start_time} - {end_time})',
            )
            await upload_file(
                event,
                file_path,
                progress_message,
                caption=build_caption(
                    info_dict['title'],
                    info_dict['webpage_url'],
                    [
                        f'👤 {info_dict.get("uploader", "")}',
                        f'⏱ {end_seconds - start_seconds} seconds',
                    ],
                    title_suffix=f' ({start_time} - {end_time})',
                    blank_line_before_url=False,
                ),
                attributes=attributes,
                mime_type='audio/ogg',
                thumb=str(thumb_path) if thumb_path else None,
            )
            await progress_message.edit(t('audio_segment_download_and_upload_completed'))
        except Exception as e:  # noqa: BLE001
            await progress_message.edit(t('an_error_occurred', error=f'\n<pre>{e!s}</pre>'))


class YTDLP(ModuleBase):
    name = 'YTDLP'
    description = t('_ytdlp_module_description')
    commands: ClassVar[ModuleBase.CommandsT] = {
        'ytclip': Command(
            handler=partial(request_segment, audio=False),
            description=t('_ytclip_description'),
            pattern=re.compile(
                rf'^/ytclip\s+{HTTP_URL_PATTERN}\s+\d{2}:\d{2}:\d{2}\s+\d{2}:\d{2}:\d{2}$'
            ),
            condition=has_valid_url,
            is_applicable_for_reply=True,
        ),
        'ytaudio': Command(
            handler=partial(request_segment, audio=True),
            description=t('_ytaudio_description'),
            pattern=re.compile(
                rf'^/ytaudio\s+{HTTP_URL_PATTERN}\s+\d{2}:\d{2}:\d{2}\s+\d{2}:\d{2}:\d{2}$'
            ),
            condition=has_valid_url,
            is_applicable_for_reply=True,
        ),
        'ytdown': Command(
            handler=download_media,
            description=t('_ytdown_description'),
            pattern=re.compile(rf'^/ytdown\s+{HTTP_URL_PATTERN}(?:\s+\S+)?$'),
            condition=has_valid_url,
            is_applicable_for_reply=True,
        ),
        'ytplaylistlength': Command(
            handler=get_playlist_length,
            description=t('_ytplaylistlength_description'),
            pattern=re.compile(rf'^/ytplaylistlength\s+{PLAYLIST_LINK.pattern}$', re.I),
            condition=playlist_selection_condition,
            is_applicable_for_reply=True,
        ),
        'ytselect': Command(
            handler=request_playlist_selection,
            description=t('_ytselect_description'),
            pattern=PLAYLIST_LINK,
            condition=playlist_selection_condition,
            is_applicable_for_reply=True,
        ),
        'ytformats': Command(
            handler=get_formats,
            description=t('_ytformats_description'),
            pattern=re.compile(rf'^/ytformats\s+{HTTP_URL_PATTERN}$'),
            condition=has_valid_url,
            is_applicable_for_reply=True,
        ),
        'ytinfo': Command(
            handler=get_info,
            description=t('_ytinfo_description'),
            pattern=re.compile(rf'^/ytinfo\s+{HTTP_URL_PATTERN}$'),
            condition=has_valid_url,
            is_applicable_for_reply=True,
        ),
        'ytthumb': Command(
            handler=get_youtube_thumbnail,
            description=t('_ytthumb_description'),
            pattern=re.compile(rf'^/ytthumb\s+{YOUTUBE_URL_PATTERN}$'),
            condition=lambda event, reply_message: has_valid_url(
                event, reply_message, YOUTUBE_URL_PATTERN
            ),
            is_applicable_for_reply=True,
        ),
        'ytstoryboard': Command(
            handler=get_youtube_storyboard,
            description=t('_ytstoryboard_description'),
            pattern=re.compile(rf'^/ytstoryboard\s+{YOUTUBE_URL_PATTERN}$'),
            condition=lambda event, reply_message: has_valid_url(
                event, reply_message, YOUTUBE_URL_PATTERN
            ),
            is_applicable_for_reply=True,
        ),
        'ytsub': Command(
            handler=get_subtitles,
            description=t('_ytsub_description'),
            pattern=re.compile(rf'^/ytsub\s+([a-z]{{2}})\s+{YOUTUBE_URL_PATTERN}$'),
            condition=has_valid_url,
            is_applicable_for_reply=True,
        ),
    }
