"""Small dialog avatars: transient metadata and strictly in-memory downloads."""

import asyncio
import inspect
from io import BytesIO
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram import Client
from pyrogram.enums import ChatType
from pyrogram.errors import (
    AuthKeyUnregistered,
    FloodWait,
    SessionExpired,
    SessionRevoked,
)
from pyrogram.file_id import FileId, FileType, ThumbnailSource
from pyrogram.raw import types as raw
from pyrogram.types import Chat, ChatPhoto

from grappa.client import TelegramClient
from grappa.data.models import ChatInfo


async def make_photo(peer_id=1):
    # _parse is synchronous in 2.2.24, asynchronous in 2.2.28.
    raw_photo = (
        raw.UserProfilePhoto(photo_id=123, dc_id=2)
        if peer_id > 0
        else raw.ChatPhoto(photo_id=123, dc_id=2)
    )
    access_hash = 0 if -1000000000000 < peer_id < 0 else 456
    photo = ChatPhoto._parse(None, raw_photo, peer_id, access_hash)
    return await photo if inspect.isawaitable(photo) else photo


async def test_dialog_avatar_metadata_is_transient(mock_settings):
    photo = await make_photo()
    transport = MagicMock()

    async def dialogs(limit):
        yield SimpleNamespace(chat=Chat(id=1, type=ChatType.PRIVATE, photo=photo))
        yield SimpleNamespace(chat=Chat(id=2, type=ChatType.PRIVATE))

    transport.get_dialogs = dialogs
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    chats = await client.get_dialogs()
    chat = chats[0]
    assert chat.small_file_id == photo.small_file_id
    assert chat.small_photo_unique_id == photo.small_photo_unique_id
    assert chats[1].small_file_id is None
    assert chats[1].small_photo_unique_id is None
    for value in (chat, chat.model_copy(update={"is_archived": True})):
        for field in ("small_file_id", "small_photo_unique_id"):
            assert field not in repr(value)
            assert field not in value.model_dump()
            assert field not in value.model_dump(mode="json")
            assert field not in value.model_dump_json()
            assert field not in value.model_dump(include={field})
    restored = ChatInfo.model_validate_json(chat.model_dump_json())
    assert restored.small_file_id is None
    assert restored.small_photo_unique_id is None
    transport.download_media.assert_not_called()
    transport.get_chat.assert_not_called()
    transport.invoke.assert_not_called()


@pytest.mark.parametrize(
    "photo",
    [
        None,
        object(),
        SimpleNamespace(),
        SimpleNamespace(small_file_id=123, small_photo_unique_id=b"invalid"),
        SimpleNamespace(small_file_id="", small_photo_unique_id=""),
    ],
)
def test_missing_or_invalid_photo_metadata(mock_settings, photo):
    client = TelegramClient(settings=mock_settings)
    chat = client._convert_chat_to_info(
        SimpleNamespace(id=1, type=ChatType.PRIVATE, photo=photo)
    )
    assert chat.small_file_id is None
    assert chat.small_photo_unique_id is None


async def test_download_uses_only_small_id_and_closes_buffer(mock_settings):
    photo = await make_photo()
    buffer = BytesIO()
    buffer.write(b"avatar")  # Like Kurigram: positioned at EOF.
    transport = MagicMock(download_media=AsyncMock(return_value=buffer))
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    assert await client.download_chat_avatar(photo.small_file_id) == b"avatar"
    transport.download_media.assert_awaited_once_with(
        photo.small_file_id, in_memory=True
    )
    assert buffer.closed
    transport.get_chat.assert_not_called()
    transport.start.assert_not_called()


@pytest.mark.parametrize("connected", [False, True])
async def test_download_requires_connected_client(mock_settings, connected):
    client = TelegramClient(settings=mock_settings)
    client._is_connected = connected
    with pytest.raises(RuntimeError, match="Client not connected"):
        await client.download_chat_avatar("small-id")


async def test_download_disconnected_injected_client(mock_settings):
    transport = MagicMock()
    client = TelegramClient(settings=mock_settings, client=transport)
    with pytest.raises(RuntimeError, match="Client not connected"):
        await client.download_chat_avatar("small-id")
    transport.download_media.assert_not_called()


@pytest.mark.parametrize("file_id", [None, "", 42, object(), "!", "bad-id", "A"])
async def test_download_invalid_input_makes_no_request(mock_settings, file_id):
    transport = MagicMock()
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    assert await client.download_chat_avatar(file_id) is None
    transport.download_media.assert_not_called()


async def test_big_photo_is_rejected_before_download(mock_settings):
    photo = await make_photo()
    transport = MagicMock()
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    assert await client.download_chat_avatar(photo.big_file_id) is None
    transport.download_media.assert_not_called()


async def test_download_none_result(mock_settings):
    photo = await make_photo()
    transport = MagicMock(download_media=AsyncMock(return_value=None))
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    assert await client.download_chat_avatar(photo.small_file_id) is None
    transport.download_media.assert_awaited_once()


def library_transport(tmp_path):
    """Use Kurigram's real decoding/downloader, mocking only the network session."""
    transport = SimpleNamespace(
        PARENT_DIR=tmp_path,
        workdir=tmp_path,
        rnd_id=lambda: 1,
        guess_extension=lambda mime: None,
        get_file_semaphore=asyncio.Semaphore(1),
        get_session=AsyncMock(),
    )
    for name in ("download_media", "handle_download", "get_file"):
        setattr(transport, name, MethodType(getattr(Client, name), transport))
    return transport


@pytest.mark.parametrize("peer_id", [1, -2, -1000000000003])
async def test_real_library_decodes_small_id_without_files(
    mock_settings, tmp_path, monkeypatch, peer_id
):
    monkeypatch.chdir(tmp_path)
    photo = await make_photo(peer_id)
    decoded = FileId.decode(photo.small_file_id)
    assert decoded.file_type == FileType.CHAT_PHOTO
    assert decoded.thumbnail_source == ThumbnailSource.CHAT_PHOTO_SMALL
    transport = library_transport(tmp_path)
    invoke = AsyncMock(
        return_value=raw.upload.File(
            type=raw.storage.FileJpeg(), mtime=0, bytes=b"small-avatar"
        )
    )
    transport.get_session.return_value = SimpleNamespace(invoke=invoke)
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    assert await client.download_chat_avatar(photo.small_file_id) == b"small-avatar"
    invoke.assert_awaited_once()
    request = invoke.call_args.args[0]
    assert isinstance(request.location, raw.InputPeerPhotoFileLocation)
    assert request.location.big is False
    assert request.location.photo_id == 123
    expected_peer = (
        raw.InputPeerUser
        if peer_id > 0
        else raw.InputPeerChat
        if peer_id > -1000000000000
        else raw.InputPeerChannel
    )
    assert isinstance(request.location.peer, expected_peer)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "error_type", [FloodWait, AuthKeyUnregistered, SessionExpired, SessionRevoked]
)
async def test_real_library_propagates_errors(
    mock_settings, tmp_path, error_type, caplog
):
    photo = await make_photo()
    transport = library_transport(tmp_path)
    error = error_type(60) if error_type is FloodWait else error_type()
    transport.get_session.return_value = SimpleNamespace(
        invoke=AsyncMock(side_effect=error)
    )
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    with pytest.raises(error_type) as caught:
        await client.download_chat_avatar(photo.small_file_id)
    assert caught.value is error
    assert photo.small_file_id not in caplog.text
    assert list(tmp_path.iterdir()) == []
