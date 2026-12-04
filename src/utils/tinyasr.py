from asyncio import CancelledError, Semaphore, create_task, to_thread, wait
from fractions import Fraction
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

import av
import orjson
from tinyasr import Model, Piece, Result

from src.utils.i18n import t

MAX_AUDIO_SECONDS = 2 * 60 * 60
transcription_slot = Semaphore(1)
language_models: dict[str, str] = {}
for model_name in orjson.loads(files('tinyasr').joinpath('models.json').read_bytes()):
    if model_name != 'silero_vad':
        for language in model_name.split('-'):
            language_models.setdefault(language, model_name)


@lru_cache(maxsize=1)
def get_tinyasr_model(model_name: str) -> Model:
    return Model(model_name, threads=2)


def srt_timestamp(seconds: float) -> str:
    minutes, milliseconds = divmod(round(seconds * 1000), 60_000)
    hours, minutes = divmod(minutes, 60)
    seconds, milliseconds = divmod(milliseconds, 1000)
    return f'{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}'


def tinyasr_subtitles(pieces: tuple[Piece, ...]) -> str:
    cues = []
    for piece in pieces:
        words = []
        for word in piece.words:
            words.append(word)
            if (
                len(words) >= 12
                or word.end - words[0].start >= 6
                or word.text.endswith(('.', '!', '?', '؟'))
            ):
                cues.append(words)
                words = []
        if words:
            cues.append(words)
    return '\n\n'.join(
        f'{index}\n{srt_timestamp(words[0].start)} --> {srt_timestamp(words[-1].end)}\n'
        + ''.join(
            (' ' if idx and not word.join else '') + word.text for idx, word in enumerate(words)
        )
        for index, words in enumerate(cues, 1)
    )


def check_audio_duration(input_file: Path) -> None:
    duration = Fraction()
    with (
        input_file.open('rb') as audio,
        av.open(audio, mode='r', options={'protocol_whitelist': 'pipe'}) as container,
    ):
        if not container.streams.audio:
            raise ValueError('No audio stream found')
        for frame in container.decode(container.streams.audio[0]):
            duration += Fraction(frame.samples, frame.sample_rate)
            if duration > MAX_AUDIO_SECONDS:
                raise ValueError(t('tinyasr_audio_too_long'))


def transcribe_file(input_file: Path, language: str) -> Result:
    base_language = language.partition('-')[0]
    model_name = language_models.get(base_language)
    if model_name is None:
        raise ValueError(t('tinyasr_unsupported_language', language=language))
    check_audio_duration(input_file)
    model = get_tinyasr_model(model_name)
    languages = {code.lower(): code for code in model.languages}
    selected_language = languages.get(language)
    if selected_language is None and language == base_language:
        selected_language = next(
            (code for code in model.languages if code.lower().startswith(f'{language}-')), None
        )
    if selected_language is None:
        raise ValueError(t('tinyasr_unsupported_language', language=language))
    return model.transcribe(input_file, language=selected_language)


async def transcribe_with_tinyasr(input_file: Path, output_dir: Path, language: str) -> None:
    async with transcription_slot:
        worker = create_task(to_thread(transcribe_file, input_file, language.lower()))
        cancelled = False
        # Repeated cancellation must not release the slot while native work is running.
        while not worker.done():
            try:
                await wait((worker,))
            except CancelledError:
                cancelled = True
        if cancelled:
            worker.exception()
            raise CancelledError
        result = worker.result()
    if not result.text.strip():
        return
    (output_dir / f'{input_file.stem}.txt').write_text(result.text)
    if subtitles := tinyasr_subtitles(result.pieces):
        (output_dir / f'{input_file.stem}.srt').write_text(subtitles + '\n')
