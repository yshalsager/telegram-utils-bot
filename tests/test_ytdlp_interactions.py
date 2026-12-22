from asyncio import Event, create_task, gather, sleep
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from src.modules.plugins import ytdlp
from src.utils.i18n import get_translator, t
from src.utils.reply import ReplyPromptManager
from telethon.events import CallbackQuery, NewMessage

VIDEO = 'https://www.youtube.com/watch?v=abcdefghijk'
PLAYLIST = 'https://www.youtube.com/playlist?list=PLabc'


class PlaylistLengthTest(IsolatedAsyncioTestCase):
    async def test_playlist_button_fetches_only_metadata_and_reports_times(self) -> None:
        event = Mock(spec=CallbackQuery.Event)
        info = {
            'playlist_count': 6,
            'entries': [
                {'duration': 60},
                {'duration': 90, 'title': '[Deleted video]', 'availability': 'public'},
                {'title': '[Deleted video]'},
                None,
                {'id': 'live'},
            ],
        }
        progress = AsyncMock()
        with (
            patch.object(
                ytdlp,
                'get_target_message',
                AsyncMock(return_value=SimpleNamespace(raw_text=PLAYLIST)),
            ),
            patch.object(ytdlp, 'send_progress_message', AsyncMock(return_value=progress)),
            patch.object(ytdlp, 'ydl_extract', AsyncMock(return_value=info)) as extract,
            patch.dict('os.environ', {'BOT_LANGUAGE': 'en_US'}),
        ):
            await ytdlp.YTDLP().handle(event, 'ytplaylistlength')
        assert extract.await_args
        assert extract.await_args.args[0] == PLAYLIST
        assert extract.await_args.args[1]['extract_flat'] == 'in_playlist'
        assert extract.await_args.args[1]['noplaylist'] is False
        assert extract.await_args.kwargs == {'download': False}
        progress.edit.assert_awaited_once_with(
            '\n'.join(
                [
                    t('ytplaylistlength_count', videos=6, positions='1–6, ', unavailable=3),
                    t('ytplaylistlength_unknown', videos=1),
                    '',
                    t('ytplaylistlength_average', duration='1 minute and 15 seconds'),
                    t('ytplaylistlength_total', duration='2 minutes and 30 seconds'),
                    '',
                    t('ytplaylistlength_speed', speed='1.25', duration='2 minutes'),
                    t('ytplaylistlength_speed', speed='1.50', duration='1 minute and 40 seconds'),
                    t('ytplaylistlength_speed', speed='1.75', duration='1 minute and 26 seconds'),
                    t('ytplaylistlength_speed', speed='2.00', duration='1 minute and 15 seconds'),
                ]
            ),
            parse_mode=None,
        )

    def test_arabic_durations_use_exact_days_without_changing_later_reports(self) -> None:
        info = {'entries': [{'duration': 31 * 86400}]}
        with (
            patch.dict('os.environ', {'BOT_LANGUAGE': 'ar'}),
            patch.object(ytdlp, 't', get_translator('ar')),
        ):
            assert 'المدة الإجمالية: 31 يومًا' in ytdlp.format_playlist_length(info)
        with patch.dict('os.environ', {'BOT_LANGUAGE': 'en_US'}):
            assert t('ytplaylistlength_total', duration='31 days') in ytdlp.format_playlist_length(
                info
            )

    def test_command_is_exposed_only_for_playlist_links(self) -> None:
        command = ytdlp.YTDLP.commands['ytplaylistlength']
        assert command.is_applicable_for_reply
        assert command.pattern.fullmatch(f'/ytplaylistlength {PLAYLIST}')
        event = Mock(spec=NewMessage.Event, message=SimpleNamespace(raw_text=PLAYLIST))
        assert command.condition(event, None)
        event.message.raw_text = VIDEO
        assert not command.condition(event, None)

    def test_empty_playlist_does_not_report_zero_as_a_duration(self) -> None:
        assert ytdlp.format_playlist_length({'entries': []}) == '\n\n'.join(
            [
                t('ytplaylistlength_count', videos=0, positions='', unavailable=0),
                t('ytplaylistlength_no_durations'),
            ]
        )


class SegmentInteractionsTest(IsolatedAsyncioTestCase):
    async def test_buttons_share_downloaders_with_slash_commands(self):
        for command, worker in [
            ('ytclip', 'download_video_segment'),
            ('ytaudio', 'download_audio_segment'),
        ]:
            with (
                self.subTest(command=command),
                patch.object(ytdlp, worker, new_callable=AsyncMock) as download,
            ):
                ask = AsyncMock()
                button = Mock(
                    spec=CallbackQuery.Event,
                    client=SimpleNamespace(reply_prompts=SimpleNamespace(ask=ask)),
                )
                await ytdlp.YTDLP().handle(button, command)
                assert ask.await_args
                prompt = ask.await_args.kwargs
                reply = Mock(spec=NewMessage.Event, reply=AsyncMock())
                await prompt['handler'](
                    reply,
                    SimpleNamespace(raw_text=VIDEO),
                    prompt['pattern'].fullmatch('١٢:٣٠–14:05'),
                )
                download.assert_awaited_once_with(reply, VIDEO, '00:12:30', '00:14:05')
                await prompt['handler'](
                    reply,
                    SimpleNamespace(raw_text=VIDEO),
                    prompt['pattern'].fullmatch('12:60-14:05'),
                )
                await prompt['handler'](
                    reply,
                    SimpleNamespace(raw_text=VIDEO),
                    prompt['pattern'].fullmatch('14:05-12:30'),
                )
                assert download.await_count == 1
                reply.reply.assert_awaited_with(t('invalid_ytclip_range', example='12:30-14:05'))
                reply.message = SimpleNamespace(raw_text=f'/{command} {VIDEO} 00:01:00 00:02:00')
                await ytdlp.YTDLP().handle(reply, command)
                download.assert_awaited_with(reply, VIDEO, '00:01:00', '00:02:00')


class ClipIsolationTest(IsolatedAsyncioTestCase):
    async def test_same_range_audio_and_video_use_different_workspaces(self):
        both_started = Event()
        paths = []
        clip_info = {'id': 'video', 'title': 'Clip', 'webpage_url': VIDEO, 'duration': 850}

        async def extract(link, options, *, download):
            path = Path(options['outtmpl'].replace('%(id)s', 'video'))
            paths.append(path.parent)
            if len(paths) == 2:
                both_started.set()
            await both_started.wait()
            video = options['format'] != 'wa'
            if video:
                assert options['force_keyframes_at_cuts'] is True
                assert options['download_ranges']() == [{'start_time': 5.0, 'end_time': 15.0}]
                assert set(options.get('external_downloader_args', {})) <= {'aria2c'}
            Path(str(path).replace('%(ext)s', 'mp4' if video else 'opus')).write_bytes(b'clip')
            return clip_info

        with (
            TemporaryDirectory() as root,
            patch.object(ytdlp, 'TMP_DIR', Path(root)),
            patch.object(ytdlp, 'ydl_extract', side_effect=extract),
            patch.object(ytdlp, 'send_progress_message', AsyncMock(return_value=AsyncMock())),
            patch.object(ytdlp, 'upload_file', new_callable=AsyncMock) as upload,
        ):
            event = Mock(spec=NewMessage.Event)
            await gather(
                *(
                    worker(event, VIDEO, '00:00:05', '00:00:15')
                    for worker in (ytdlp.download_audio_segment, ytdlp.download_video_segment)
                )
            )
            assert len(set(paths)) == 2
            assert not list(Path(root).iterdir())
            assert {call.args[1].suffix for call in upload.await_args_list} == {'.ogg', '.mp4'}
            assert all(
                call.kwargs['attributes'][0].duration == 10 for call in upload.await_args_list
            )


class ReplyPromptInteractionsTest(IsolatedAsyncioTestCase):
    async def test_prompt_is_claimed_before_loading_the_source(self):
        manager = ReplyPromptManager()
        loading, release = Event(), Event()
        source = SimpleNamespace(raw_text=VIDEO)

        async def get_messages(*args, **kwargs):
            loading.set()
            await release.wait()
            return source

        handler = AsyncMock()
        callback = Mock(
            spec=CallbackQuery.Event,
            sender_id=3,
            chat_id=1,
            message_id=10,
            answer=AsyncMock(),
            reply=AsyncMock(return_value=SimpleNamespace(id=2)),
            get_message=AsyncMock(),
        )
        await manager.ask(
            callback,
            'range',
            pattern=ytdlp.CLIP_RANGE,
            handler=handler,
            invalid_reply_text='bad range',
            media_message_id=4,
        )
        reply = Mock(
            spec=NewMessage.Event,
            chat_id=1,
            sender_id=3,
            is_reply=True,
            message=SimpleNamespace(reply_to_msg_id=2, raw_text='0:05-0:15'),
            client=SimpleNamespace(get_messages=get_messages),
        )
        first = create_task(manager.handle(reply))
        await loading.wait()
        second = create_task(manager.handle(reply))
        # Let the second reply try to claim while the first is still loading.
        await sleep(0)
        release.set()
        assert await gather(first, second) == [True, False]
        handler.assert_awaited_once()


class PlaylistInteractionsTest(IsolatedAsyncioTestCase):
    async def test_preview_binds_selection_to_quality_and_download(self):
        ask = AsyncMock()
        picker = Mock(
            spec=CallbackQuery.Event, client=SimpleNamespace(reply_prompts=SimpleNamespace(ask=ask))
        )
        source = SimpleNamespace(raw_text=PLAYLIST, id=1)
        preview = SimpleNamespace(id=2)
        send = AsyncMock(side_effect=[preview, None])
        reply = Mock(spec=NewMessage.Event, chat_id=10, client=SimpleNamespace(send_message=send))
        progress = AsyncMock()
        types = Mock(spec=CallbackQuery.Event, data=b'ytdown|type|audio|selection')
        final = Mock(spec=CallbackQuery.Event, data=b'ytdown|audio|ba|selection')
        with (
            patch.object(ytdlp, 'ydl_extract', new_callable=AsyncMock) as extract,
            patch.object(ytdlp, 'send_progress_message', AsyncMock(return_value=progress)),
            patch.object(ytdlp, 'get_reply_message', AsyncMock(return_value=preview)),
            patch.object(ytdlp, 'safe_event_edit', new_callable=AsyncMock) as edit,
            patch.object(
                ytdlp, 'calculate_common_formats_and_sizes', return_value=({}, {}, 0, 0)
            ) as formats,
            patch.object(ytdlp, 'delete_callback_after'),
        ):
            extract.side_effect = [
                {'requested_entries': [1, 3], 'entries': [{'title': 'First'}, {'title': 'Third'}]},
                {},
                {'entries': []},
            ]
            await ytdlp.YTDLP().handle(picker, 'ytselect')
            assert ask.await_args
            prompt = ask.await_args.kwargs
            await prompt['handler'](reply, source, prompt['pattern'].fullmatch('٣،1'))
            first, second = send.await_args_list
            assert first.args[0] == second.args[0] == reply.chat_id
            preview.raw_text = first.args[1]
            assert preview.raw_text.splitlines()[:2] == ['1,3', PLAYLIST]
            source.raw_text = 'https://www.youtube.com/playlist?list=PLedited'
            assert '3. Third' in preview.raw_text
            assert first.kwargs['reply_to'] == source.id
            assert second.kwargs['reply_to'] == preview.id
            assert second.kwargs['buttons'][0][0].data == types.data
            formats.return_value = (
                {'1': {'format': 'low', 'ext': 'opus', 'acodec': 'opus', 'vcodec': 'none'}},
                {'1': 1024},
                0,
                2,
            )
            await ytdlp.YTDLP().handle(types, 'ytdown|type|audio|selection')
            assert edit.await_args
            assert edit.await_args.kwargs['buttons'][0][0].data == b'ytdown|audio|1|selection'
            await ytdlp.YTDLP().handle(final, 'ytdown|audio|ba|selection')
            assert [call.args[0] for call in extract.await_args_list] == [PLAYLIST] * 3
            assert [call.args[1]['playlist_items'] for call in extract.await_args_list] == [
                '1,3'
            ] * 3
            assert [call.kwargs['download'] for call in extract.await_args_list] == [
                False,
                False,
                True,
            ]

    async def test_rejects_invalid_or_unavailable_items_without_offer(self):
        ask = AsyncMock()
        callback = Mock(
            spec=CallbackQuery.Event, client=SimpleNamespace(reply_prompts=SimpleNamespace(ask=ask))
        )
        reply = Mock(spec=NewMessage.Event, reply=AsyncMock())
        source = SimpleNamespace(raw_text=PLAYLIST)
        progress = AsyncMock()
        with (
            patch.object(
                ytdlp,
                'ydl_extract',
                AsyncMock(return_value={'requested_entries': [3], 'entries': [None]}),
            ) as extract,
            patch.object(ytdlp, 'send_progress_message', AsyncMock(return_value=progress)),
        ):
            await ytdlp.YTDLP().handle(callback, 'ytselect')
            assert ask.await_args
            prompt = ask.await_args.kwargs
            await prompt['handler'](reply, source, prompt['pattern'].fullmatch('1-31'))
            extract.assert_not_awaited()
            reply.reply.assert_awaited_once_with(t('ytselect_invalid'))
            reply.reply.reset_mock()
            await prompt['handler'](reply, source, prompt['pattern'].fullmatch('3'))
            reply.reply.assert_not_called()
            progress.edit.assert_awaited_once_with(t('ytselect_missing_entries'))
