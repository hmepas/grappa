"""Tests for TelegramClient."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.enums import MessageMediaType
from pyrogram.raw import functions
from pyrogram.raw import types as raw_types

from grappa.client.telegram_client import TelegramClient
from grappa.data.models import MessageInfo, UserInfo
from grappa.main import _print_messages, _print_messages_text


def make_dialogs_page(user_ids: list[int]) -> SimpleNamespace:
    """Build a GetDialogs-like result page for private-chat dialogs."""
    dialogs = [
        SimpleNamespace(peer=SimpleNamespace(user_id=user_id), top_message=user_id * 10)
        for user_id in user_ids
    ]
    messages = [
        SimpleNamespace(
            id=user_id * 10,
            date=1_700_000_000 + user_id,
            peer_id=SimpleNamespace(user_id=user_id),
        )
        for user_id in user_ids
    ]
    return SimpleNamespace(dialogs=dialogs, messages=messages)


def make_raw_message(message_id: int) -> SimpleNamespace:
    """Build a minimal Pyrogram-like message object."""
    return SimpleNamespace(
        id=message_id,
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        media=None,
        text=f"message {message_id}",
        caption=None,
        reply_to_message=None,
        date=datetime(2026, 7, 1, tzinfo=timezone.utc),
    )


class TestTelegramClient:
    """Test cases for TelegramClient."""

    @pytest.fixture
    async def client(self, mock_settings):
        """Create a client instance for testing."""
        with patch(
            "grappa.client.telegram_client.get_settings", return_value=mock_settings
        ):
            return TelegramClient()

    @pytest.mark.asyncio
    async def test_initialization(self, client):
        """Test client initialization."""
        assert client._client is None
        assert client._is_connected is False
        assert client.settings is not None

    @pytest.mark.asyncio
    async def test_connect_success(self, client, mock_pyrogram_client):
        """Test successful connection."""
        # Mock user object with proper attributes
        mock_user = MagicMock()
        mock_user.id = 123456789
        mock_user.username = "testuser"
        mock_user.first_name = "Test"
        mock_user.last_name = "User"
        mock_user.phone_number = "+1234567890"

        mock_pyrogram_client.get_me.return_value = mock_user

        with patch(
            "grappa.client.telegram_client.Client", return_value=mock_pyrogram_client
        ):
            await client.connect()

            assert client._is_connected is True
            mock_pyrogram_client.start.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_me(self, client, mock_pyrogram_client):
        """Test getting current user info."""
        mock_user = MagicMock()
        mock_user.id = 123456789
        mock_user.username = "testuser"
        mock_user.first_name = "Test"
        mock_user.last_name = "User"
        mock_user.phone_number = "+1234567890"

        mock_pyrogram_client.get_me.return_value = mock_user

        with patch(
            "grappa.client.telegram_client.Client", return_value=mock_pyrogram_client
        ):
            await client.connect()
            me = await client.get_me()

            assert isinstance(me, UserInfo)
            assert me.id == 123456789
            assert me.username == "testuser"
            assert me.first_name == "Test"
            assert me.is_self is True

    @pytest.mark.asyncio
    async def test_disconnect(self, client, mock_pyrogram_client):
        """Test disconnection."""
        # Mock user for connect
        mock_user = MagicMock()
        mock_user.id = 123456789
        mock_user.username = "testuser"
        mock_user.first_name = "Test"
        mock_user.last_name = "User"
        mock_user.phone_number = "+1234567890"
        mock_pyrogram_client.get_me.return_value = mock_user

        with patch(
            "grappa.client.telegram_client.Client", return_value=mock_pyrogram_client
        ):
            await client.connect()
            await client.disconnect()

            assert client._is_connected is False
            mock_pyrogram_client.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_context_manager(self, client, mock_pyrogram_client):
        """Test using client as async context manager."""
        mock_user = MagicMock()
        mock_user.id = 123456789
        mock_user.username = "testuser"
        mock_user.first_name = "Test"
        mock_user.last_name = "User"
        mock_user.phone_number = "+1234567890"
        mock_pyrogram_client.get_me.return_value = mock_user

        with patch(
            "grappa.client.telegram_client.Client", return_value=mock_pyrogram_client
        ):
            async with client as c:
                assert c is client
                assert c._is_connected is True

            # Should be disconnected after exiting context
            mock_pyrogram_client.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_chat_messages_stops_at_known_id(self, client):
        """Iteration stops at the first message with id <= stop_before_id."""
        consumed = []

        def get_chat_history(**kwargs):
            async def generator():
                for message_id in (5, 4, 3, 2, 1):
                    consumed.append(message_id)
                    yield make_raw_message(message_id)

            return generator()

        client._client = MagicMock()
        client._client.get_chat_history = get_chat_history
        client._is_connected = True

        messages = await client.get_chat_messages(
            chat_id=-100123, limit=0, stop_before_id=3
        )

        assert [m.id for m in messages] == [5, 4]
        assert consumed == [5, 4, 3]

    @pytest.mark.asyncio
    async def test_get_chat_messages_pauses_after_three_pages(self, client):
        """page_delay sleeps before the 4th and later pages, never after the last."""
        consumed = []

        def get_chat_history(**kwargs):
            async def generator():
                for message_id in range(550, 550 - kwargs["limit"], -1):
                    consumed.append(message_id)
                    yield make_raw_message(message_id)

            return generator()

        client._client = MagicMock()
        client._client.get_chat_history = get_chat_history
        client._is_connected = True

        sleeps = []

        async def sleep(seconds):
            sleeps.append(len(consumed))

        with patch("grappa.client.telegram_client.asyncio.sleep", sleep):
            messages = await client.get_chat_messages(
                chat_id=-100123, limit=500, page_delay=0.35
            )

        assert len(messages) == 500
        assert sleeps == [300, 400]

    @pytest.mark.asyncio
    async def test_get_chat_messages_passes_max_id(self, client):
        """max_id is forwarded to get_chat_history for paging."""
        seen: dict = {}

        def get_chat_history(**kwargs):
            seen.update(kwargs)

            async def generator():
                yield make_raw_message(9)

            return generator()

        client._client = MagicMock()
        client._client.get_chat_history = get_chat_history
        client._is_connected = True

        messages = await client.get_chat_messages(chat_id=-100123, limit=10, max_id=9)

        assert [m.id for m in messages] == [9]
        assert seen == {"chat_id": -100123, "limit": 10, "max_id": 9}

    @pytest.mark.asyncio
    async def test_search_in_chat_passes_offset_dates_and_sender(self, client):
        """In-chat search forwards paging offset, date bounds and sender."""
        seen: dict = {}

        def search_messages(**kwargs):
            seen.update(kwargs)

            async def generator():
                yield make_raw_message(4)

            return generator()

        client._client = MagicMock()
        client._client.search_messages = search_messages
        client._is_connected = True
        since = datetime(2015, 1, 1, tzinfo=timezone.utc)
        until = datetime(2016, 1, 1, tzinfo=timezone.utc)

        messages = await client.search_messages(
            "coffee",
            chat_id=-100123,
            limit=50,
            offset_id=5,
            min_date=since,
            max_date=until,
            from_user_id=77,
        )

        assert [m.id for m in messages] == [4]
        assert seen == {
            "chat_id": -100123,
            "query": "coffee",
            "limit": 50,
            "offset_id": 5,
            "min_date": since,
            "max_date": until,
            "from_user": 77,
        }

    @pytest.mark.asyncio
    async def test_search_in_topic_and_list_topics(self, client):
        """A topic id scopes in-chat search; topics are listed with their titles."""
        seen: dict = {}

        def search_messages(**kwargs):
            seen.update(kwargs)

            async def generator():
                yield make_raw_message(4)

            return generator()

        def get_forum_topics(chat_id):
            async def generator():
                yield SimpleNamespace(id=1, title="General")
                yield SimpleNamespace(id=55, title="Releases")

            return generator()

        client._client = MagicMock()
        client._client.search_messages = search_messages
        client._client.get_forum_topics = get_forum_topics
        client._is_connected = True

        await client.search_messages("", chat_id=-100123, limit=5, topic_id=55)
        topics = await client.get_forum_topics(-100123)

        assert seen["message_thread_id"] == 55 and seen["query"] == ""
        assert [(t.id, t.title) for t in topics] == [(1, "General"), (55, "Releases")]

    @pytest.mark.asyncio
    async def test_search_global_messages_builds_offsets(self, client):
        """Global search sends one SearchGlobal page with the given offsets."""
        offset_peer = SimpleNamespace(channel_id=123)
        client._client = MagicMock()
        client._client.invoke = AsyncMock(return_value="raw-result")
        client._client.resolve_peer = AsyncMock(return_value=offset_peer)
        client._is_connected = True
        since = datetime(2015, 1, 1, tzinfo=timezone.utc)
        offset_date = datetime(2020, 1, 1, tzinfo=timezone.utc)

        with patch(
            "grappa.client.telegram_client.pyrogram_utils.parse_messages",
            AsyncMock(return_value=[make_raw_message(3)]),
        ) as parse:
            messages = await client.search_global_messages(
                "coffee",
                limit=500,
                min_date=since,
                offset_date=offset_date,
                offset_chat_id=-100123,
                offset_id=4,
            )

        assert [m.id for m in messages] == [3]
        request = client._client.invoke.await_args.args[0]
        assert request.q == "coffee"
        assert request.limit == 100
        assert request.min_date == int(since.timestamp())
        assert request.max_date == 0
        assert request.offset_rate == int(offset_date.timestamp())
        assert request.offset_peer is offset_peer
        assert request.offset_id == 4
        client._client.resolve_peer.assert_awaited_once_with(-100123)
        parse.assert_awaited_once_with(client._client, "raw-result", replies=0)

    @pytest.mark.asyncio
    async def test_search_global_first_page_uses_empty_peer(self, client):
        """Without offsets the first page starts from an empty peer."""
        client._client = MagicMock()
        client._client.invoke = AsyncMock(return_value="raw-result")
        client._client.resolve_peer = AsyncMock()
        client._is_connected = True

        with patch(
            "grappa.client.telegram_client.pyrogram_utils.parse_messages",
            AsyncMock(return_value=[]),
        ):
            assert await client.search_global_messages("coffee") == []

        request = client._client.invoke.await_args.args[0]
        assert type(request.offset_peer).__name__ == "InputPeerEmpty"
        assert request.offset_rate == 0 and request.offset_id == 0
        client._client.resolve_peer.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_messages(self, client):
        """Deletion is delegated to Pyrogram with the revoke flag."""
        client._client = MagicMock()
        client._client.delete_messages = AsyncMock(return_value=2)
        client._is_connected = True

        assert await client.delete_messages(-100123, [1, 2], revoke=False) == 2
        client._client.delete_messages.assert_awaited_once_with(
            chat_id=-100123, message_ids=[1, 2], revoke=False
        )

    @pytest.mark.asyncio
    async def test_get_archived_chat_ids_paginates(self, client):
        """Archive listing keeps requesting pages until a short page arrives."""
        page1 = make_dialogs_page(list(range(1, 101)))
        page2 = make_dialogs_page(list(range(101, 106)))
        offset_peer = SimpleNamespace(user_id=100)

        client._client = MagicMock()
        client._client.invoke = AsyncMock(side_effect=[page1, page2])
        client._client.resolve_peer = AsyncMock(return_value=offset_peer)
        client._is_connected = True

        archived_ids = await client.get_archived_chat_ids()

        assert archived_ids == list(range(1, 106))
        assert client._client.invoke.await_count == 2
        second_request = client._client.invoke.await_args_list[1].args[0]
        assert second_request.offset_id == 100 * 10
        assert second_request.offset_date == 1_700_000_000 + 100
        assert second_request.offset_peer is offset_peer
        client._client.resolve_peer.assert_awaited_once_with(100)

    @pytest.mark.asyncio
    async def test_get_archived_chat_ids_single_short_page(self, client):
        """A page shorter than the page size stops pagination immediately."""
        client._client = MagicMock()
        client._client.invoke = AsyncMock(return_value=make_dialogs_page([7, 8, 9]))
        client._is_connected = True

        archived_ids = await client.get_archived_chat_ids()

        assert archived_ids == [7, 8, 9]
        assert client._client.invoke.await_count == 1

    @pytest.mark.asyncio
    async def test_download_media_uses_original_file_name(self, client, tmp_path):
        """Downloaded file is named <message_id>_<original_name>."""
        message = MessageInfo(
            id=77,
            chat_id=-100123,
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            media_type="document",
            media_file_id="file-id",
            media_file_name="report.pdf",
        )
        expected = tmp_path / "77_report.pdf"
        client._client = MagicMock()
        client._client.download_media = AsyncMock(return_value=str(expected))
        client._is_connected = True

        result = await client.download_message_media(message, tmp_path)

        assert result == expected
        client._client.download_media.assert_awaited_once_with(
            message="file-id", file_name=str(expected)
        )

    @pytest.mark.asyncio
    async def test_download_media_without_name_gets_id_prefix(self, client, tmp_path):
        """Pyrogram-generated file name is prefixed with the message id."""
        message = MessageInfo(
            id=88,
            chat_id=-100123,
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            media_type="photo",
            media_file_id="file-id",
        )
        generated = tmp_path / "photo_2026-07-01_00-00-00.jpg"
        generated.write_bytes(b"jpeg")
        client._client = MagicMock()
        client._client.download_media = AsyncMock(return_value=str(generated))
        client._is_connected = True

        result = await client.download_message_media(message, tmp_path)

        assert result == tmp_path / "88_photo_2026-07-01_00-00-00.jpg"
        assert result.exists()
        assert not generated.exists()

    def test_private_chat_title_built_from_name(self, client):
        """Private chat title is assembled from first and last name."""
        chat = SimpleNamespace(
            id=555,
            title=None,
            username="vasya",
            type=SimpleNamespace(value="private"),
            first_name="Vasya",
            last_name="Pupkin",
        )

        info = client._convert_chat_to_info(chat)

        assert info.title == "Vasya Pupkin"
        assert info.username == "vasya"

    def test_own_chat_titled_saved_messages(self, client):
        """The user's own chat gets the Saved Messages title."""
        client._me_id = 555
        chat = SimpleNamespace(
            id=555,
            title=None,
            username="hmepas",
            type=SimpleNamespace(value="private"),
            first_name="Pavel",
            last_name=None,
        )

        info = client._convert_chat_to_info(chat)

        assert info.title == "Saved Messages"
        assert info.username == "hmepas"

    @pytest.mark.asyncio
    async def test_operations_without_connection(self, client):
        """Test that operations fail when not connected."""
        with pytest.raises(RuntimeError, match="Client not connected"):
            await client.get_me()

        with pytest.raises(RuntimeError, match="Client not connected"):
            await client.get_dialogs()

        with pytest.raises(RuntimeError, match="Client not connected"):
            await client.get_chat_info(123)

    @pytest.mark.asyncio
    async def test_injected_client_is_not_started_or_stopped(
        self, mock_settings, mock_pyrogram_client
    ):
        """An injected client is used as is; the caller owns its lifecycle."""
        mock_pyrogram_client.get_me.return_value = SimpleNamespace(
            id=42, username=None, first_name=None, last_name=None, phone_number=None
        )
        client = TelegramClient(settings=mock_settings, client=mock_pyrogram_client)

        async with client as c:
            assert (await c.get_me()).id == 42

        mock_pyrogram_client.start.assert_not_called()
        mock_pyrogram_client.stop.assert_not_called()
        assert client._me_id == 42

    @pytest.mark.asyncio
    async def test_explicit_disconnect_stops_injected_client(
        self, mock_settings, mock_pyrogram_client
    ):
        """An explicit disconnect() stops an injected client."""
        mock_pyrogram_client.get_me.return_value = SimpleNamespace(
            id=42, username=None, first_name=None, last_name=None, phone_number=None
        )
        client = TelegramClient(settings=mock_settings, client=mock_pyrogram_client)

        await client.connect()
        await client.disconnect()

        mock_pyrogram_client.start.assert_not_called()
        mock_pyrogram_client.stop.assert_awaited_once()

    def test_convert_message_with_full_from_user(self, client):
        """Extract full name and username from message.from_user."""
        raw = SimpleNamespace(
            id=10,
            chat=SimpleNamespace(id=-100123),
            from_user=SimpleNamespace(
                id=777,
                first_name="Anna",
                last_name="Petrova",
                username="anna_p",
                is_deleted=False,
            ),
            sender_chat=None,
            media=None,
            text="hello",
            caption=None,
            reply_to_message=None,
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )

        info = client._convert_message_to_info(raw)

        assert info.from_user_id == 777
        assert info.from_user_name == "Anna Petrova"
        assert info.from_user_username == "anna_p"
        assert info.sender_chat_id is None
        assert info.author_display_name == "Anna Petrova"

    def test_convert_message_from_user_variants_and_deleted(self, client):
        """Handle first_name-only, username-only, and deleted accounts."""
        first_only = client._convert_message_to_info(
            SimpleNamespace(
                id=11,
                chat=SimpleNamespace(id=-100123),
                from_user=SimpleNamespace(
                    id=1, first_name="Vasya", last_name=None, username=None
                ),
                date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            )
        )
        assert first_only.from_user_name == "Vasya"
        assert first_only.from_user_username is None
        assert first_only.author_display_name == "Vasya"

        username_only = client._convert_message_to_info(
            SimpleNamespace(
                id=12,
                chat=SimpleNamespace(id=-100123),
                from_user=SimpleNamespace(
                    id=2, first_name=None, last_name=None, username="ghost"
                ),
                date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            )
        )
        assert username_only.from_user_name is None
        assert username_only.from_user_username == "ghost"
        assert username_only.author_display_name == "@ghost"

        deleted = client._convert_message_to_info(
            SimpleNamespace(
                id=13,
                chat=SimpleNamespace(id=-100123),
                from_user=SimpleNamespace(
                    id=3,
                    first_name=None,
                    last_name=None,
                    username=None,
                    is_deleted=True,
                ),
                date=datetime(2026, 7, 1, tzinfo=timezone.utc),
            )
        )
        assert deleted.from_user_id == 3
        assert deleted.from_user_name == "Deleted Account"
        assert deleted.author_display_name == "Deleted Account"

    def test_convert_message_topic(self, client):
        """Forum messages carry their topic; others have none."""
        base = dict(chat=SimpleNamespace(id=-100123), date=datetime(2026, 7, 1, tzinfo=timezone.utc))
        in_topic = client._convert_message_to_info(
            SimpleNamespace(id=15, topic=SimpleNamespace(id=55, title="Releases"), **base)
        )
        plain = client._convert_message_to_info(SimpleNamespace(id=16, **base))

        assert (in_topic.topic_id, in_topic.topic_title) == (55, "Releases")
        assert (plain.topic_id, plain.topic_title) == (None, None)

    def test_convert_message_media_file_size(self, client):
        """Media file size is taken from the media object when Telegram reports it."""
        base = dict(chat=SimpleNamespace(id=-100123), date=datetime(2026, 7, 1, tzinfo=timezone.utc))
        video = client._convert_message_to_info(
            SimpleNamespace(
                id=17,
                media=MessageMediaType.VIDEO,
                video=SimpleNamespace(file_id="v", file_name="clip.mp4", file_size=104_857_600),
                **base,
            )
        )
        photo = client._convert_message_to_info(
            SimpleNamespace(id=18, media=MessageMediaType.PHOTO, photo=SimpleNamespace(file_id="p"), **base)
        )

        assert (video.media_type, video.media_file_size) == ("video", 104_857_600)
        assert (photo.media_type, photo.media_file_size) == ("photo", None)

    def test_convert_message_with_sender_chat_and_signature(self, client):
        """Channel posts and anonymous admins populate sender_chat fields."""
        raw = SimpleNamespace(
            id=14,
            chat=SimpleNamespace(id=-100999),
            from_user=None,
            sender_chat=SimpleNamespace(
                id=-100999, title="Tech News", username="technews"
            ),
            author_signature="Editor",
            outgoing=True,
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        client._me = UserInfo(id=42, first_name="Me", username="me", is_self=True)

        info = client._convert_message_to_info(raw)

        assert info.from_user_id is None
        assert info.from_user_name is None
        assert info.sender_chat_id == -100999
        assert info.sender_chat_title == "Tech News"
        assert info.sender_chat_username == "technews"
        assert info.author_signature == "Editor"
        assert info.author_display_name == "Tech News"

    def test_convert_outgoing_short_sent_message_uses_cached_me(self, client):
        """Outgoing message without from_user/sender_chat falls back to cached _me."""
        client._me = UserInfo(
            id=42, first_name="Pavel", last_name="K", username="hmepas", is_self=True
        )
        raw = SimpleNamespace(
            id=15,
            chat=SimpleNamespace(id=555),
            from_user=None,
            sender_chat=None,
            outgoing=True,
            text="sent",
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )

        info = client._convert_message_to_info(raw)

        assert info.from_user_id == 42
        assert info.from_user_name == "Pavel K"
        assert info.from_user_username == "hmepas"

    @pytest.mark.asyncio
    async def test_get_me_mutation_does_not_affect_cached_sender(
        self, mock_settings, mock_pyrogram_client
    ):
        """Mutating the UserInfo returned by get_me() must not alter cached _me."""
        mock_pyrogram_client.get_me.return_value = SimpleNamespace(
            id=42, username="hmepas", first_name="Pavel", last_name="K", phone_number=None
        )
        client = TelegramClient(settings=mock_settings, client=mock_pyrogram_client)
        await client.connect()

        me = await client.get_me()
        me.id = 999
        me.first_name = "Tampered"
        me.username = "evil"

        raw = SimpleNamespace(
            id=16,
            chat=SimpleNamespace(id=555),
            from_user=None,
            sender_chat=None,
            outgoing=True,
            text="sent",
            date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        info = client._convert_message_to_info(raw)
        assert info.from_user_id == 42
        assert info.from_user_name == "Pavel K"
        assert info.from_user_username == "hmepas"

    def test_print_messages_text_shows_author_names(self, capsys):
        """CLI plain-text and table output show author name, handle, signature, or ID."""
        date = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
        messages = [
            MessageInfo(
                id=1,
                chat_id=-100123,
                from_user_id=7,
                from_user_name="Anna Petrova",
                from_user_username="anna_p",
                text="hello",
                date=date,
            ),
            MessageInfo(
                id=2,
                chat_id=-100123,
                sender_chat_id=-100999,
                sender_chat_title="Tech News",
                text="post",
                date=date,
            ),
            MessageInfo(
                id=3,
                chat_id=-100123,
                from_user_id=99,
                text="legacy",
                date=date,
            ),
            MessageInfo(
                id=4,
                chat_id=-100123,
                author_signature="[/broken] Editor",
                text="[/also] signed",
                date=date,
            ),
        ]

        _print_messages_text(messages)
        text_out = capsys.readouterr().out
        assert "from=Anna Petrova (@anna_p)" in text_out
        assert "from=Tech News" in text_out
        assert "from=99" in text_out
        assert "from=[/broken] Editor" in text_out

        _print_messages(messages, title="Test")
        table_out = capsys.readouterr().out
        assert "Anna Petrova" in table_out
        assert "Tech News" in table_out
        assert "[/broken] Editor" in table_out
        assert "[/also] signed" in table_out


def make_folder_filter(**flags) -> raw_types.DialogFilter:
    """Build a raw folder with one pinned, one included and one excluded peer."""
    return raw_types.DialogFilter(
        id=5,
        title=raw_types.TextWithEntities(text="Work", entities=[]),
        pinned_peers=[raw_types.InputPeerUser(user_id=1, access_hash=11)],
        include_peers=[raw_types.InputPeerUser(user_id=2, access_hash=22)],
        exclude_peers=[raw_types.InputPeerUser(user_id=3, access_hash=33)],
        emoticon="💼",
        **flags,
    )


def make_raw_user(user_id: int, **flags) -> raw_types.User:
    """Build a raw Telegram user."""
    return raw_types.User(
        id=user_id, first_name=f"User{user_id}", username=f"user{user_id}", **flags
    )


class TestChatAndContactActions:
    """Tests for chat organizing and contact methods."""

    @pytest.fixture
    def client(self, mock_settings):
        """Create a connected client over a mocked Pyrogram client."""
        client = TelegramClient(settings=mock_settings, client=MagicMock())
        client._is_connected = True
        client._client.invoke = AsyncMock()
        client._client.resolve_peer = AsyncMock(
            side_effect=lambda chat_id: raw_types.InputPeerUser(
                user_id=chat_id, access_hash=chat_id * 11
            )
        )
        return client

    @pytest.mark.asyncio
    async def test_dialog_state_is_copied(self, client):
        """Mute, unread count and last message date come from the dialog."""
        date = datetime(2026, 7, 1, tzinfo=timezone.utc)

        def make_dialog(chat_id, mute_until, unread, top_message):
            return SimpleNamespace(
                chat=SimpleNamespace(
                    id=chat_id, type=SimpleNamespace(value="private"), title="Chat"
                ),
                raw=SimpleNamespace(
                    notify_settings=raw_types.PeerNotifySettings(mute_until=mute_until)
                ),
                unread_messages_count=unread,
                top_message=top_message,
            )

        dialogs = [
            make_dialog(1, 2**31 - 1, 3, SimpleNamespace(date=date)),
            make_dialog(2, 1_000, 0, None),
            make_dialog(3, None, 7, SimpleNamespace(date=date)),
        ]

        async def get_dialogs(limit):
            for dialog in dialogs:
                yield dialog

        client._client.get_dialogs = get_dialogs

        chats = await client.get_dialogs(limit=0)

        assert [chat.is_muted for chat in chats] == [True, False, False]
        assert [chat.unread_count for chat in chats] == [3, 0, 7]
        assert [chat.last_message_date for chat in chats] == [date, None, date]

    @pytest.mark.asyncio
    async def test_mute_unmute_and_mark_read(self, client):
        """Notification and read state go through Pyrogram helpers."""
        until = datetime(2027, 1, 1, tzinfo=timezone.utc)
        client._client.update_chat_notifications = AsyncMock()
        client._client.read_chat_history = AsyncMock()

        await client.mute_chat(-100123, until)
        await client.mute_chat(-100123)
        await client.unmute_chat(-100123)
        await client.mark_chat_read(-100123)

        assert client._client.update_chat_notifications.await_args_list == [
            ((-100123,), {"mute": True, "mute_until": until}),
            ((-100123,), {"mute": True, "mute_until": None}),
            ((-100123,), {"mute": False}),
        ]
        client._client.read_chat_history.assert_awaited_once_with(-100123)

    @pytest.mark.asyncio
    async def test_add_chats_to_folder_keeps_other_settings(self, client):
        """New chats are included once; excluded ones stop being excluded."""
        folder = make_folder_filter()
        client._client.invoke.side_effect = [
            raw_types.messages.DialogFilters(filters=[folder]),
            True,
        ]

        await client.add_chats_to_folder(5, [1, 3, 4])

        request = client._client.invoke.await_args_list[1].args[0]
        assert isinstance(request, functions.messages.UpdateDialogFilter)
        assert request.id == 5
        sent = request.filter
        assert [p.user_id for p in sent.pinned_peers] == [1]
        assert [p.user_id for p in sent.include_peers] == [2, 3, 4]
        assert sent.exclude_peers == []
        assert sent.emoticon == "💼" and sent.title.text == "Work"

    @pytest.mark.asyncio
    async def test_remove_chats_from_explicit_folder(self, client):
        """Removal drops pinned and included peers without excluding them."""
        client._client.invoke.side_effect = [
            raw_types.messages.DialogFilters(filters=[make_folder_filter()]),
            True,
        ]

        await client.remove_chats_from_folder(5, [1, 2])

        sent = client._client.invoke.await_args_list[1].args[0].filter
        assert sent.pinned_peers == [] and sent.include_peers == []
        assert [p.user_id for p in sent.exclude_peers] == [3]

    @pytest.mark.asyncio
    async def test_remove_chats_from_type_folder_excludes_them(self, client):
        """A folder matching by chat type gets removed chats excluded."""
        client._client.invoke.side_effect = [
            raw_types.messages.DialogFilters(filters=[make_folder_filter(groups=True)]),
            True,
        ]

        await client.remove_chats_from_folder(5, [2, 4])

        sent = client._client.invoke.await_args_list[1].args[0].filter
        assert [p.user_id for p in sent.include_peers] == []
        assert [p.user_id for p in sent.exclude_peers] == [3, 2, 4]

    @pytest.mark.asyncio
    async def test_folder_edit_dedupes_and_matches_saved_messages(self, client):
        """Repeated chats are sent once; "me" and the own id are the same chat."""
        client._me_id = 7
        client._client.resolve_peer.side_effect = lambda chat_id: (
            raw_types.InputPeerSelf()
            if chat_id == "me"
            else raw_types.InputPeerUser(user_id=chat_id, access_hash=chat_id * 11)
        )
        folder = make_folder_filter()
        client._client.invoke.side_effect = [
            raw_types.messages.DialogFilters(filters=[folder]),
            True,
            raw_types.messages.DialogFilters(filters=[folder]),
            True,
        ]

        await client.add_chats_to_folder(5, ["me", 4, 4, 7])

        sent = client._client.invoke.await_args_list[1].args[0].filter
        assert sent.include_peers == [
            raw_types.InputPeerUser(user_id=2, access_hash=22),
            raw_types.InputPeerSelf(),
            raw_types.InputPeerUser(user_id=4, access_hash=44),
        ]

        await client.remove_chats_from_folder(5, [7])

        sent = client._client.invoke.await_args_list[3].args[0].filter
        assert sent.include_peers == [
            raw_types.InputPeerUser(user_id=2, access_hash=22),
            raw_types.InputPeerUser(user_id=4, access_hash=44),
        ]

    @pytest.mark.asyncio
    async def test_unknown_folder_is_rejected(self, client):
        """Editing a folder that does not exist fails before any update."""
        client._client.invoke.return_value = raw_types.messages.DialogFilters(
            filters=[make_folder_filter()]
        )

        with pytest.raises(ValueError, match="Folder 9 not found"):
            await client.add_chats_to_folder(9, [1])
        assert client._client.invoke.await_count == 1

    @pytest.mark.asyncio
    async def test_get_contacts_reads_flags(self, client):
        """Contacts carry contact, mutual and bot flags."""
        client._client.invoke.return_value = raw_types.contacts.Contacts(
            contacts=[],
            saved_count=0,
            users=[
                make_raw_user(1, contact=True, mutual_contact=True, phone="7900"),
                make_raw_user(2, contact=True, bot=True),
            ],
        )

        contacts = await client.get_contacts()

        request = client._client.invoke.await_args.args[0]
        assert isinstance(request, functions.contacts.GetContacts)
        flags = [(u.id, u.is_contact, u.is_mutual_contact, u.is_bot) for u in contacts]
        assert flags == [(1, True, True, False), (2, True, False, True)]
        assert contacts[0].phone == "7900" and contacts[0].username == "user1"

    @pytest.mark.asyncio
    async def test_get_blocked_users_paginates_and_skips_chats(self, client):
        """Blocked list pages until a short page; blocked channels are skipped."""

        def blocked(peer):
            return raw_types.PeerBlocked(peer_id=peer, date=0)

        first = raw_types.contacts.BlockedSlice(
            count=101,
            blocked=[blocked(raw_types.PeerUser(user_id=i)) for i in range(1, 100)]
            + [blocked(raw_types.PeerChannel(channel_id=5))],
            chats=[],
            users=[make_raw_user(i) for i in range(1, 100)],
        )
        second = raw_types.contacts.BlockedSlice(
            count=101,
            blocked=[blocked(raw_types.PeerUser(user_id=100))],
            chats=[],
            users=[make_raw_user(100)],
        )
        client._client.invoke.side_effect = [first, second]

        blocked = await client.get_blocked_users()

        assert [user.id for user in blocked] == list(range(1, 101))
        calls = client._client.invoke.await_args_list
        assert [call.args[0].offset for call in calls] == [0, 100]

    @pytest.mark.asyncio
    async def test_search_users_puts_contacts_first(self, client):
        """Users from my_results come first; channels and duplicates are dropped."""
        client._client.invoke.return_value = raw_types.contacts.Found(
            my_results=[raw_types.PeerUser(user_id=2)],
            results=[
                raw_types.PeerChannel(channel_id=9),
                raw_types.PeerUser(user_id=1),
                raw_types.PeerUser(user_id=2),
            ],
            chats=[],
            users=[make_raw_user(1), make_raw_user(2, contact=True)],
        )

        found = await client.search_users("user", limit=5)

        request = client._client.invoke.await_args.args[0]
        assert (request.q, request.limit) == ("user", 5)
        assert [(user.id, user.is_contact) for user in found] == [(2, True), (1, False)]

    @pytest.mark.asyncio
    async def test_block_unblock_and_delete_contacts(self, client):
        """Blocking is per user; contacts are deleted in one request."""
        client._client.block_user = AsyncMock()
        client._client.unblock_user = AsyncMock()
        client._client.delete_contacts = AsyncMock()

        await client.block_user(1)
        await client.unblock_user(2)
        await client.delete_contacts([3, 4])

        client._client.block_user.assert_awaited_once_with(1)
        client._client.unblock_user.assert_awaited_once_with(2)
        client._client.delete_contacts.assert_awaited_once_with([3, 4])
