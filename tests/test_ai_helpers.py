from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock

from src.modules.plugins.ai import LENS_OCR_PATTERN, format_mistral_ocr_pages
from src.utils.gemini import format_gemini_transcript, transcribe_gemini_audio


class LensOcrCommandTest(TestCase):
    def test_lens_ocr_pattern_matches(self) -> None:
        assert LENS_OCR_PATTERN.match('/lens ocr')
        assert not LENS_OCR_PATTERN.match('/lens ocr 1')


class MistralOcrHelpersTest(TestCase):
    def test_format_mistral_ocr_pages_preserves_source_page_numbers(self) -> None:
        markdown, content = format_mistral_ocr_pages(
            [{'index': 2, 'markdown': 'Third page'}, {'index': 4, 'markdown': 'Fifth page'}]
        )

        assert content == {'3': 'Third page', '5': 'Fifth page'}
        assert markdown == '=== Page 3 ===\nThird page\n\n=== Page 5 ===\nFifth page'


class GeminiTranscriptionTest(IsolatedAsyncioTestCase):
    async def test_requests_word_timestamps_and_formats_arabic(self) -> None:
        result = {
            'status': 'completed',
            'steps': [
                {
                    'type': 'model_output',
                    'content': [
                        {
                            'type': 'text',
                            'text': 'مرحبا بكم',
                            'annotations': [
                                {
                                    'type': 'word_info',
                                    'text': 'مرحبا',
                                    'start_offset': '0s',
                                    'end_offset': '0.500s',
                                },
                                {
                                    'type': 'word_info',
                                    'start_index': 11,
                                    'end_index': 17,
                                    'start_offset': '0.600s',
                                    'end_offset': '1.120s',
                                },
                                {
                                    'type': 'word_info',
                                    'text': 'ignored',
                                    'start_offset': '2s',
                                    'end_offset': '1s',
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        session = MagicMock()
        session.post.return_value.__aenter__.return_value = MagicMock(
            json=AsyncMock(return_value=result)
        )
        response = await transcribe_gemini_audio(
            session, 'https://example.test/audio', 'key', 'ar-EG'
        )
        assert session.post.call_args.kwargs['json']['generation_config'][
            'transcription_config'
        ] == {
            'language_codes': ['ar-EG'],
            'mode': {'type': 'verbatim', 'timestamp_granularities': ['word']},
        }
        assert format_gemini_transcript(response) == (
            'مرحبا بكم',
            '1\n00:00:00,000 --> 00:00:00,500\nمرحبا\n\n2\n00:00:00,600 --> 00:00:01,120\nبكم\n',
        )
