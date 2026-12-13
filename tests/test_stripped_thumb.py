"""Inline previews survive dialog sync, but never enter the JSON cache."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pyrogram.enums import ChatType
from pyrogram.raw import types as raw
from pyrogram.types import Chat

from grappa.chat_manager import ChatManager
from grappa.client import TelegramClient
from grappa.data.models import FolderInfo
from grappa.storage.cache_storage import CacheStorage


async def test_inline_preview_is_transient(mock_settings, tmp_path):
    thumb = b"\x01\x1a\x1a\xffpreview"
    photo = raw.UserProfilePhoto(photo_id=1, dc_id=2, stripped_thumb=thumb)
    user = raw.User(id=1, photo=photo)

    async def get_dialogs(limit):
        yield SimpleNamespace(chat=Chat(id=1, type=ChatType.PRIVATE, raw=user))
        yield SimpleNamespace(chat=Chat(id=2, type=ChatType.PRIVATE))

    transport = MagicMock()
    transport.get_dialogs = get_dialogs
    client = TelegramClient(settings=mock_settings, client=transport)
    client._is_connected = True
    client.get_me = AsyncMock(return_value=SimpleNamespace(id=99))
    client.get_folders = AsyncMock(
        return_value=[FolderInfo(id=5, title="Selected", explicit_chat_ids=[1])]
    )
    client.get_archived_chat_ids = AsyncMock(return_value=[1])
    storage = CacheStorage(data_dir=tmp_path)
    chats = await ChatManager(storage=storage, client=client).sync_chats()

    assert chats[0].is_archived and chats[0].folder_ids == [5]
    assert [chat.stripped_thumb for chat in chats] == [thumb, None]
    assert "stripped_thumb" not in repr(chats[0])
    assert "stripped_thumb" not in storage.chats_file.read_text()
    assert (await storage.load_chats())[0].stripped_thumb is None
    transport.download_media.assert_not_called()
    transport.get_chat.assert_not_called()
