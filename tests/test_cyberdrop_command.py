from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from src.modules.plugins.download_upload import DownloadUpload, download_from_cyberdrop
from telethon.events import NewMessage


class CyberdropCommandTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.progress = SimpleNamespace(edit=AsyncMock())
        self.events = []

        @asynccontextmanager
        async def download(url):
            self.events.append(url)
            try:
                yield [Path('download.txt')], ''
            finally:
                self.events.append('cleaned')

        for name, value in (
            ('BOT_ADMINS', [123]),
            ('send_progress_message', AsyncMock(return_value=self.progress)),
            (
                'get_reply_message',
                AsyncMock(return_value=SimpleNamespace(raw_text='https://example.org/replied')),
            ),
            ('download_with_cyberdrop', download),
            ('upload_output_files', AsyncMock()),
        ):
            replacement = patch(f'src.modules.plugins.download_upload.{name}', value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def event(self, text: str):
        return Mock(
            spec=NewMessage.Event,
            sender_id=123,
            is_private=True,
            message=SimpleNamespace(raw_text=text),
            reply=AsyncMock(),
        )

    async def test_direct_command_and_reply_forms(self) -> None:
        await download_from_cyberdrop(self.event('/cyberdrop https://example.org/direct'))
        await download_from_cyberdrop(self.event('/cyberdrop'))
        assert self.events == [
            'https://example.org/direct',
            'cleaned',
            'https://example.org/replied',
            'cleaned',
        ]

    async def test_handler_enforces_admin_and_private_chat(self) -> None:
        for attribute, value in (('sender_id', 999), ('is_private', False)):
            event = self.event('/cyberdrop https://example.org/file')
            setattr(event, attribute, value)
            await download_from_cyberdrop(event)
        assert not self.events
        self.progress.edit.assert_not_called()

    async def test_multiple_urls_are_rejected(self) -> None:
        event = self.event('/cyberdrop https://example.org/a https://example.org/b')
        await download_from_cyberdrop(event)
        event.reply.assert_awaited_once()
        assert not self.events

    async def test_upload_failure_still_cleans_workspace(self) -> None:
        with patch(
            'src.modules.plugins.download_upload.upload_output_files',
            AsyncMock(side_effect=RuntimeError('Telegram failure')),
        ):
            await download_from_cyberdrop(self.event('/cyberdrop https://example.org/file'))
        assert self.events[-1] == 'cleaned'
        assert 'Telegram failure' in self.progress.edit.call_args.args[0]

    def test_direct_url_is_not_hidden_by_unrelated_reply(self) -> None:
        command = DownloadUpload.commands['cyberdrop']
        with patch('src.utils.filters.BOT_ADMINS', [123]):
            assert command.condition(
                self.event('/cyberdrop https://example.org/file'),
                SimpleNamespace(raw_text='unrelated'),
            )
            assert command.condition(
                self.event('/cyberdrop'), SimpleNamespace(raw_text='https://example.org/file')
            )

    def test_command_pattern_accepts_direct_and_reply_forms(self) -> None:
        pattern = DownloadUpload.commands['cyberdrop'].pattern
        assert pattern.match('/cyberdrop')
        assert pattern.match('/cyberdrop https://example.org/file')
