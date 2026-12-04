import asyncio
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import sleep
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from src.utils.tinyasr import (
    check_audio_duration,
    get_tinyasr_model,
    language_models,
    srt_timestamp,
    tinyasr_subtitles,
    transcribe_file,
    transcribe_with_tinyasr,
)
from tinyasr import Piece, Result, Word


class TinyasrHelpersTest(TestCase):
    def test_timestamps_round_across_minutes_and_hours(self) -> None:
        assert srt_timestamp(59.9996) == '00:01:00,000'
        assert srt_timestamp(3600.001) == '01:00:00,001'

    def test_subtitles_preserve_joined_punctuation_and_split_sentences(self) -> None:
        pieces = (
            Piece(
                'ar',
                (
                    Word('السلام', 0.1, 0.5, False),
                    Word('عليكم', 0.5, 1, False),
                    Word('!', 1, 1.1, True),
                    Word('مرحبا', 2, 2.5, False),
                ),
            ),
        )
        assert tinyasr_subtitles(pieces) == (
            '1\n00:00:00,100 --> 00:00:01,100\nالسلام عليكم!\n\n'
            '2\n00:00:02,000 --> 00:00:02,500\nمرحبا'
        )
        assert tinyasr_subtitles(()) == ''

    def test_subtitles_limit_words_and_duration(self) -> None:
        words = tuple(Word('كلمة', i / 10, (i + 1) / 10, False) for i in range(13))
        assert len(tinyasr_subtitles((Piece('ar', words),)).split('\n\n')) == 2
        words = tuple(Word('كلمة', i * 3, (i + 1) * 3, False) for i in range(3))
        assert len(tinyasr_subtitles((Piece('ar', words),)).split('\n\n')) == 2

    def test_language_selection_covers_upstream_models(self) -> None:
        with (
            patch('src.utils.tinyasr.check_audio_duration'),
            patch('src.utils.tinyasr.get_tinyasr_model') as load,
        ):
            for language, model_name in language_models.items():
                selected = {'zh': 'zh-Hans', 'uz': 'uz-Latn'}.get(language, language)
                load.return_value.languages = (selected,)
                transcribe_file(Path('audio.ogg'), language)
                load.assert_called_with(model_name)
                load.return_value.transcribe.assert_called_with(
                    Path('audio.ogg'), language=selected
                )
        assert language_models['ar'] == 'ar'
        assert language_models['en'] == 'en-es-it-pt'
        assert language_models['ur'] == 'hi-mr-ur'

    def test_chinese_and_uzbek_aliases_and_full_codes(self) -> None:
        models = {
            'zh': ('zh-Hans', 'zh-Hant'),
            'uz': ('en', 'uz-Latn', 'uz-Latin-Russian', 'uz-Cyrl'),
        }
        with (
            patch('src.utils.tinyasr.check_audio_duration'),
            patch('src.utils.tinyasr.get_tinyasr_model') as load,
        ):
            for model_name, languages in models.items():
                load.return_value.languages = languages
                expected_alias = next(
                    code for code in languages if code.lower().startswith(f'{model_name}-')
                )
                for requested, selected in [
                    (model_name, expected_alias),
                    *((code.lower(), code) for code in languages if code != 'en'),
                ]:
                    transcribe_file(Path('audio.ogg'), requested)
                    load.assert_called_with(model_name)
                    load.return_value.transcribe.assert_called_with(
                        Path('audio.ogg'), language=selected
                    )
            with self.assertRaises(ValueError):  # noqa: PT027
                transcribe_file(Path('audio.ogg'), 'uz-invalid')

    def test_duration_limit_counts_actual_decoded_samples(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'audio.wav'
            with wave.open(str(source), 'wb') as audio:
                audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                audio.writeframes(bytes(32000))
            with patch('src.utils.tinyasr.MAX_AUDIO_SECONDS', 1):
                check_audio_duration(source)
            with (
                patch('src.utils.tinyasr.MAX_AUDIO_SECONDS', 0.5),
                patch('src.utils.tinyasr.get_tinyasr_model') as load,
                self.assertRaises(ValueError),  # noqa: PT027
            ):
                transcribe_file(source, 'ar')
            load.assert_not_called()

    def test_duration_check_ignores_misleading_metadata_and_stops_early(self) -> None:
        frames_read = []

        def decode(stream):
            for index in range(10):
                frames_read.append(index)
                yield SimpleNamespace(samples=16000, sample_rate=16000)

        container = SimpleNamespace(
            duration=0, streams=SimpleNamespace(audio=[object()]), decode=decode
        )
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'audio.ogg'
            source.touch()
            with (
                patch('src.utils.tinyasr.av.open') as open_audio,
                patch('src.utils.tinyasr.MAX_AUDIO_SECONDS', 1),
                self.assertRaises(ValueError),  # noqa: PT027
            ):
                open_audio.return_value.__enter__.return_value = container
                check_audio_duration(source)
            assert frames_read == [0, 1]
            open_audio.assert_called_once()
            assert open_audio.call_args.kwargs['options'] == {'protocol_whitelist': 'pipe'}

    def test_duration_check_rejects_files_without_audio(self) -> None:
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'video.mkv'
            source.touch()
            with patch('src.utils.tinyasr.av.open') as open_audio:
                container = open_audio.return_value.__enter__.return_value
                container.streams.audio = []
                with self.assertRaisesRegex(ValueError, 'No audio stream'):  # noqa: PT027
                    check_audio_duration(source)
                container.decode.assert_not_called()

    def test_reuses_loaded_model(self) -> None:
        get_tinyasr_model.cache_clear()
        self.addCleanup(get_tinyasr_model.cache_clear)
        with patch('src.utils.tinyasr.Model') as model:
            assert get_tinyasr_model('ar') is get_tinyasr_model('ar')
            model.assert_called_once_with('ar', threads=2)

    def test_unsupported_language_does_not_load_model(self) -> None:
        with (
            patch('src.utils.tinyasr.get_tinyasr_model') as load,
            self.assertRaises(ValueError),  # noqa: PT027
        ):
            transcribe_file(Path('input.ogg'), 'xx')
        load.assert_not_called()


class TinyasrTranscriptionTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        slot = patch('src.utils.tinyasr.transcription_slot', asyncio.Semaphore(1))
        slot.start()
        self.addCleanup(slot.stop)

    async def test_writes_txt_and_srt(self) -> None:
        result = Result((Piece('ar', (Word('مرحبا', 0, 1, False),)),))
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            input_file = output_dir / 'audio file.ogg'
            with patch('src.utils.tinyasr.transcribe_file', return_value=result) as transcribe:
                await transcribe_with_tinyasr(input_file, output_dir, 'AR')
            transcribe.assert_called_once_with(input_file, 'ar')
            assert (output_dir / 'audio file.txt').read_text() == 'مرحبا'
            assert (
                output_dir / 'audio file.srt'
            ).read_text() == '1\n00:00:00,000 --> 00:00:01,000\nمرحبا\n'

    async def test_silence_creates_no_files(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch('src.utils.tinyasr.transcribe_file', return_value=Result(())):
                await transcribe_with_tinyasr(output_dir / 'silent.ogg', output_dir, 'ar')
            assert not list(output_dir.iterdir())

    async def test_failure_creates_no_transcript(self) -> None:
        with TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch('src.utils.tinyasr.transcribe_file', side_effect=ValueError('corrupt audio')),
                self.assertRaisesRegex(ValueError, 'corrupt audio'),  # noqa: PT027
            ):
                await transcribe_with_tinyasr(output_dir / 'bad.ogg', output_dir, 'ar')
            assert not list(output_dir.iterdir())

    async def test_repeated_cancellation_keeps_next_job_queued(self) -> None:
        started, release, next_started = Event(), Event(), Event()

        def transcribe(input_file, language):
            if input_file.name == 'first.ogg':
                started.set()
                release.wait(timeout=5)
            else:
                next_started.set()
            return Result(())

        with patch('src.utils.tinyasr.transcribe_file', side_effect=transcribe):
            first = asyncio.create_task(
                transcribe_with_tinyasr(Path('first.ogg'), Path('out'), 'ar')
            )
            second = None
            try:
                assert await asyncio.to_thread(started.wait, 2)
                first.cancel()
                await asyncio.sleep(0)
                first.cancel()
                await asyncio.sleep(0)
                second = asyncio.create_task(
                    transcribe_with_tinyasr(Path('second.ogg'), Path('out'), 'ar')
                )
                await asyncio.sleep(0.02)
                assert not first.done()
                assert not next_started.is_set()
            finally:
                release.set()
                results = await asyncio.gather(
                    first, *([second] if second else []), return_exceptions=True
                )
            assert isinstance(results[0], asyncio.CancelledError)
            assert next_started.is_set()

    async def test_worker_failure_after_cancellation_still_reports_cancellation(self) -> None:
        started, release = Event(), Event()

        def transcribe(*args):
            started.set()
            release.wait(timeout=5)
            raise ValueError('bad audio')

        with patch('src.utils.tinyasr.transcribe_file', side_effect=transcribe):
            task = asyncio.create_task(
                transcribe_with_tinyasr(Path('input.ogg'), Path('out'), 'ar')
            )
            try:
                assert await asyncio.to_thread(started.wait, 2)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):  # noqa: PT027
                await task

    async def test_only_one_transcription_runs_at_a_time(self) -> None:
        active = 0

        def transcribe(*args):
            nonlocal active
            assert active == 0
            active += 1
            sleep(0.01)
            active -= 1
            return Result(())

        with patch('src.utils.tinyasr.transcribe_file', side_effect=transcribe):
            await asyncio.gather(
                *(transcribe_with_tinyasr(Path('in.ogg'), Path('out'), 'ar') for _ in range(2))
            )

    async def test_cancellation_waits_for_worker_without_writing_files(self) -> None:
        started, release = Event(), Event()

        def transcribe(*args):
            started.set()
            release.wait(timeout=5)
            return Result((Piece('ar', (Word('مرحبا', 0, 1, False),)),))

        with (
            TemporaryDirectory() as directory,
            patch('src.utils.tinyasr.transcribe_file', side_effect=transcribe),
        ):
            output_dir = Path(directory)
            task = asyncio.create_task(
                transcribe_with_tinyasr(output_dir / 'input.ogg', output_dir, 'ar')
            )
            try:
                assert await asyncio.to_thread(started.wait, 2)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):  # noqa: PT027
                await task
            assert not list(output_dir.iterdir())
