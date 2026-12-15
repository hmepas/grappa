"""Main Telegram client implementation."""

import asyncio
import logging
import os
import struct
from datetime import datetime
from pathlib import Path
from typing import Any, List, Optional, Union, cast

from pyrogram import Client
from pyrogram import utils as pyrogram_utils
from pyrogram.enums import ParseMode
from pyrogram.errors import AuthKeyUnregistered, SessionExpired, SessionRevoked
from pyrogram.file_id import FileId, FileType, ThumbnailSource
from pyrogram.raw import functions
from pyrogram.raw import types as raw_types
from pyrogram.types import Chat

from grappa.channel_discovery import ChannelDiscovery
from grappa.config import get_settings
from grappa.config.settings import Settings
from grappa.data.models import (
    ChatInfo,
    FolderInfo,
    ForumTopicInfo,
    MessageInfo,
    PollInfo,
    PollOptionInfo,
    PollVoterInfo,
    UserInfo,
)

logger = logging.getLogger(__name__)


HISTORY_PAGE = 100
PAGES_WITHOUT_DELAY = 3


def _opt_str(obj: object, attr: str) -> Optional[str]:
    value = getattr(obj, attr, None)
    return value if isinstance(value, str) and value else None


def _opt_int(obj: object, attr: str) -> Optional[int]:
    value = getattr(obj, attr, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class TelegramClient:
    """Telegram client wrapper around Pyrogram."""

    def __init__(
        self, settings: Optional[Settings] = None, client: Optional[Client] = None
    ) -> None:
        """Initialize the client, optionally over an injected started client.

        With an injected client, connect() never starts it or runs interactive
        auth, and leaving an ``async with`` block does not stop it; an explicit
        disconnect() does stop it.
        """
        self.settings = settings or get_settings()
        self._client: Optional[Client] = client
        self._owns_client = client is None
        self._is_connected = False
        self._me_id: Optional[int] = None
        self._me: Optional[UserInfo] = None

    async def connect(self) -> None:
        """Connect to Telegram and authenticate."""
        if not self._owns_client:
            self._is_connected = True
            if self._me is None:
                await self.get_me()
            return

        if self._client is None:
            session_path = (
                self.settings.app.session_dir
                / f"{self.settings.telegram.session_name}.session"
            )

            self._client = Client(
                name=str(session_path.with_suffix("")),
                api_id=self.settings.telegram.api_id,
                api_hash=self.settings.telegram.api_hash,
                phone_number=self.settings.telegram.phone_number or "",
                workdir=str(self.settings.app.session_dir),
            )

        try:
            await self._client.start()
            self._is_connected = True
            me = await self.get_me()
            print(f"✅ Connected as: {me}")

        except (AuthKeyUnregistered, SessionExpired, SessionRevoked) as e:
            print(f"❌ Session error: {e}")
            await self._handle_session_error()

    async def disconnect(self) -> None:
        """Disconnect from Telegram, stopping an injected client too."""
        if self._client and self._is_connected:
            await self._client.stop()
            self._is_connected = False
            print("✅ Disconnected from Telegram")

    async def get_me(self) -> UserInfo:
        """Get information about the current user."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        me = await client.get_me()
        info = UserInfo(
            id=me.id,
            username=me.username,
            first_name=me.first_name,
            last_name=me.last_name,
            phone=me.phone_number,
            is_self=True,
        )
        self._me = info.model_copy()
        self._me_id = info.id
        return info

    async def get_dialogs(self, limit: int = 100) -> List[ChatInfo]:
        """Get list of user's dialogs (chats)."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        dialogs = []
        async for dialog in client.get_dialogs(limit=limit):
            chat_info = self._convert_chat_to_info(dialog.chat)
            chat_info = await self._enrich_chat_status_if_needed(chat_info)
            dialogs.append(self._with_dialog_state(chat_info, dialog))

        return dialogs

    async def set_chats_archived(
        self, chat_ids: List[Union[int, str]], archived: bool
    ) -> None:
        """Move chats to archive or back to main dialog list."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        folder_id = 1 if archived else 0
        folder_peers = []
        for chat_id in chat_ids:
            input_peer = await client.resolve_peer(chat_id)
            folder_peers.append(
                raw_types.InputFolderPeer(peer=input_peer, folder_id=folder_id)
            )
        if folder_peers:
            await client.invoke(
                functions.folders.EditPeerFolders(folder_peers=folder_peers)
            )

    async def get_archived_chat_ids(self, limit: int = 0) -> List[int]:
        """Get chat ids from Telegram archive folder.

        The server caps GetDialogs at ~100 dialogs per request regardless of
        the requested limit, so pages are fetched until a short page arrives.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        page_size = 100
        offset_date = 0
        offset_id = 0
        offset_peer: Any = raw_types.InputPeerEmpty()
        archived_ids: List[int] = []
        while True:
            result = await client.invoke(
                functions.messages.GetDialogs(
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_peer=offset_peer,
                    limit=page_size,
                    hash=0,
                    folder_id=1,
                )
            )
            dialogs = list(getattr(result, "dialogs", []) or [])
            for dialog in dialogs:
                chat_id = self._peer_to_chat_id(getattr(dialog, "peer", None))
                if chat_id is not None:
                    archived_ids.append(chat_id)

            if len(dialogs) < page_size:
                break
            if limit and len(archived_ids) >= limit:
                break

            last_dialog = dialogs[-1]
            last_chat_id = self._peer_to_chat_id(getattr(last_dialog, "peer", None))
            last_message = self._find_dialog_top_message(result, last_dialog)
            if last_chat_id is None or last_message is None:
                break
            offset_date = getattr(last_message, "date", 0) or 0
            offset_id = getattr(last_message, "id", 0) or 0
            offset_peer = await client.resolve_peer(last_chat_id)

        unique_ids = list(dict.fromkeys(archived_ids))
        return unique_ids[:limit] if limit else unique_ids

    async def get_folders(self) -> List[FolderInfo]:
        """Get Telegram dialog folders/filters."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        raw_result = await client.invoke(functions.messages.GetDialogFilters())
        # Newer layers wrap filters in messages.DialogFilters
        raw_filters = getattr(raw_result, "filters", raw_result)
        folders: List[FolderInfo] = []
        for raw_filter in raw_filters:
            folder_id = getattr(raw_filter, "id", None)
            title = getattr(raw_filter, "title", None)
            # Newer layers use TextWithEntities for folder titles
            title = getattr(title, "text", title)
            if folder_id is None or title is None:
                continue

            pinned_ids = [
                chat_id
                for chat_id in (
                    self._input_peer_to_chat_id(peer)
                    for peer in getattr(raw_filter, "pinned_peers", []) or []
                )
                if chat_id is not None
            ]
            included_ids = [
                chat_id
                for chat_id in (
                    self._input_peer_to_chat_id(peer)
                    for peer in getattr(raw_filter, "include_peers", []) or []
                )
                if chat_id is not None
            ]
            excluded_ids = [
                chat_id
                for chat_id in (
                    self._input_peer_to_chat_id(peer)
                    for peer in getattr(raw_filter, "exclude_peers", []) or []
                )
                if chat_id is not None
            ]

            folders.append(
                FolderInfo(
                    id=folder_id,
                    title=title,
                    explicit_chat_ids=list(dict.fromkeys(pinned_ids + included_ids)),
                    excluded_chat_ids=list(dict.fromkeys(excluded_ids)),
                    include_contacts=bool(getattr(raw_filter, "contacts", False)),
                    include_non_contacts=bool(
                        getattr(raw_filter, "non_contacts", False)
                    ),
                    include_groups=bool(getattr(raw_filter, "groups", False)),
                    include_channels=bool(getattr(raw_filter, "broadcasts", False)),
                    include_bots=bool(getattr(raw_filter, "bots", False)),
                    exclude_muted=bool(getattr(raw_filter, "exclude_muted", False)),
                    exclude_read=bool(getattr(raw_filter, "exclude_read", False)),
                    exclude_archived=bool(
                        getattr(raw_filter, "exclude_archived", False)
                    ),
                )
            )
        return folders

    async def get_chat_info(self, chat_id: Union[int, str]) -> ChatInfo:
        """Get information about a specific chat."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        chat = await client.get_chat(chat_id)
        chat_info = self._convert_chat_to_info(chat)
        return await self._enrich_chat_status_if_needed(chat_info)

    async def mute_chat(
        self, chat_id: Union[int, str], until: Optional[datetime] = None
    ) -> None:
        """Mute chat notifications until a date, or forever when no date is given."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        await client.update_chat_notifications(chat_id, mute=True, mute_until=until)

    async def unmute_chat(self, chat_id: Union[int, str]) -> None:
        """Unmute chat notifications."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        await client.update_chat_notifications(chat_id, mute=False)

    async def mark_chat_read(self, chat_id: Union[int, str]) -> None:
        """Mark every message of a chat as read."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        await client.read_chat_history(chat_id)

    async def add_chats_to_folder(
        self, folder_id: int, chat_ids: List[Union[int, str]]
    ) -> None:
        """Include chats in a folder with a single UpdateDialogFilter request."""
        await self._edit_folder_peers(folder_id, chat_ids, include=True)

    async def remove_chats_from_folder(
        self, folder_id: int, chat_ids: List[Union[int, str]]
    ) -> None:
        """Drop chats from a folder with a single UpdateDialogFilter request.

        Folders that also match chats by type get the chats excluded explicitly,
        otherwise they would stay in the folder.
        """
        await self._edit_folder_peers(folder_id, chat_ids, include=False)

    async def get_contacts(self) -> List[UserInfo]:
        """Get the address book."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        result = await client.invoke(functions.contacts.GetContacts(hash=0))
        return [
            self._convert_raw_user_to_info(user)
            for user in getattr(result, "users", []) or []
        ]

    async def get_blocked_users(self) -> List[UserInfo]:
        """Get blocked users; blocked chats and channels are skipped."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        page_size = 100
        offset = 0
        users: List[UserInfo] = []
        while True:
            result = await client.invoke(
                functions.contacts.GetBlocked(offset=offset, limit=page_size)
            )
            blocked = list(getattr(result, "blocked", []) or [])
            raw_users = {user.id: user for user in getattr(result, "users", []) or []}
            for entry in blocked:
                user_id = getattr(getattr(entry, "peer_id", None), "user_id", None)
                if user_id in raw_users:
                    users.append(self._convert_raw_user_to_info(raw_users[user_id]))
            if len(blocked) < page_size:
                break
            offset += len(blocked)
        return users

    async def search_users(self, query: str, limit: int = 20) -> List[UserInfo]:
        """Search users by name or username via contacts.Search.

        Matches from the address book come first, then global results.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        result = await client.invoke(functions.contacts.Search(q=query, limit=limit))
        raw_users = {user.id: user for user in getattr(result, "users", []) or []}
        peers = list(getattr(result, "my_results", []) or []) + list(
            getattr(result, "results", []) or []
        )
        user_ids = [getattr(peer, "user_id", None) for peer in peers]
        found = [
            self._convert_raw_user_to_info(raw_users[user_id])
            for user_id in dict.fromkeys(user_ids)
            if user_id in raw_users
        ]
        return found[:limit]

    async def block_user(self, user_id: Union[int, str]) -> None:
        """Block a user."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        await client.block_user(user_id)

    async def unblock_user(self, user_id: Union[int, str]) -> None:
        """Unblock a user."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        await client.unblock_user(user_id)

    async def delete_contacts(self, user_ids: List[Union[int, str]]) -> None:
        """Delete users from the address book with a single request."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        await client.delete_contacts(list(user_ids))

    async def _edit_folder_peers(
        self, folder_id: int, chat_ids: List[Union[int, str]], include: bool
    ) -> None:
        """Rewrite peer lists of one folder, keeping its other settings."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        raw_result = await client.invoke(functions.messages.GetDialogFilters())
        raw_filters = getattr(raw_result, "filters", raw_result)
        raw_filter = next(
            (item for item in raw_filters if getattr(item, "id", None) == folder_id),
            None,
        )
        if raw_filter is None:
            raise ValueError(f"Folder {folder_id} not found")

        def key(peer: Any) -> Optional[int]:
            if isinstance(peer, raw_types.InputPeerSelf):
                return self._me_id
            return self._input_peer_to_chat_id(peer)

        unique: dict[Optional[int], Any] = {}
        for chat_id in chat_ids:
            peer = await client.resolve_peer(chat_id)
            unique.setdefault(key(peer), peer)
        peers = list(unique.values())
        ids = set(unique)

        def without(existing: List[Any]) -> List[Any]:
            return [p for p in existing if key(p) not in ids]

        exclude_peers = getattr(raw_filter, "exclude_peers", None)
        if include:
            present = raw_filter.pinned_peers + raw_filter.include_peers
            present_ids = {key(peer) for peer in present}
            raw_filter.include_peers += [p for p in peers if key(p) not in present_ids]
            if exclude_peers is not None:
                raw_filter.exclude_peers = without(exclude_peers)
        else:
            raw_filter.pinned_peers = without(raw_filter.pinned_peers)
            raw_filter.include_peers = without(raw_filter.include_peers)
            matches_by_type = any(
                getattr(raw_filter, flag, False)
                for flag in ("contacts", "non_contacts", "groups", "broadcasts", "bots")
            )
            if exclude_peers is not None and matches_by_type:
                raw_filter.exclude_peers = without(exclude_peers) + peers

        await client.invoke(
            functions.messages.UpdateDialogFilter(id=folder_id, filter=raw_filter)
        )

    def _with_dialog_state(self, chat: ChatInfo, dialog: Any) -> ChatInfo:
        """Copy mute, unread and last message date of a dialog into ChatInfo."""
        notify_settings = getattr(getattr(dialog, "raw", None), "notify_settings", None)
        mute_until = getattr(notify_settings, "mute_until", None) or 0
        return chat.model_copy(
            update={
                "is_muted": mute_until > datetime.now().timestamp(),
                "unread_count": getattr(dialog, "unread_messages_count", None),
                "last_message_date": getattr(
                    getattr(dialog, "top_message", None), "date", None
                ),
            }
        )

    def _convert_raw_user_to_info(self, user: Any) -> UserInfo:
        """Convert a raw Telegram User to UserInfo with contact flags."""
        return UserInfo(
            id=user.id,
            username=getattr(user, "username", None),
            first_name=getattr(user, "first_name", None),
            last_name=getattr(user, "last_name", None),
            phone=getattr(user, "phone", None),
            is_self=bool(getattr(user, "is_self", False)),
            is_contact=bool(getattr(user, "contact", False)),
            is_mutual_contact=bool(getattr(user, "mutual_contact", False)),
            is_bot=bool(getattr(user, "bot", False)),
        )

    async def get_chat_messages(
        self,
        chat_id: Union[int, str],
        limit: int = 100,
        offset_date: Optional[datetime] = None,
        stop_before_id: Optional[int] = None,
        max_id: Optional[int] = None,
        page_delay: float = 0.0,
    ) -> List[MessageInfo]:
        """Get recent chat messages.

        History is iterated from newest to oldest; when `stop_before_id` is set,
        iteration stops at the first message with id <= stop_before_id, so only
        the delta above already-known messages is fetched from Telegram.
        `max_id` starts the iteration at that id (inclusive) for paging.
        `page_delay` pauses before every history page after the first
        PAGES_WITHOUT_DELAY pages.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        kwargs: dict[str, Any] = {"chat_id": chat_id, "limit": limit}
        if offset_date is not None:
            kwargs["offset_date"] = offset_date
        if max_id is not None:
            kwargs["max_id"] = max_id

        messages: List[MessageInfo] = []
        async for message in client.get_chat_history(**kwargs):
            if stop_before_id is not None and getattr(message, "id") <= stop_before_id:
                break
            info = self._convert_message_to_info(message)
            if info.poll is not None and info.poll.is_anonymous is False:
                await self._attach_poll_voters(chat_id, info)
            messages.append(info)
            if (
                page_delay > 0
                and len(messages) % HISTORY_PAGE == 0
                and len(messages) >= PAGES_WITHOUT_DELAY * HISTORY_PAGE
                and len(messages) != limit
            ):
                await asyncio.sleep(page_delay)
        return messages

    async def _attach_poll_voters(
        self, chat_id: Union[int, str], message: MessageInfo
    ) -> None:
        """Fill per-option voter lists of a public poll via messages.GetPollVotes."""
        client = cast(Any, self._client)
        poll = cast(PollInfo, message.poll)
        options_by_id = {option.persistent_id: option for option in poll.options}
        try:
            peer = await client.resolve_peer(chat_id)
            offset: Optional[str] = None
            while True:
                result = await client.invoke(
                    functions.messages.GetPollVotes(
                        peer=peer, id=message.id, limit=100, offset=offset
                    )
                )
                users = {user.id: user for user in getattr(result, "users", [])}
                for vote in getattr(result, "votes", []):
                    user_id = getattr(vote.peer, "user_id", None)
                    if user_id is None:
                        continue
                    user = users.get(user_id)
                    name = " ".join(
                        part
                        for part in (
                            getattr(user, "first_name", None),
                            getattr(user, "last_name", None),
                        )
                        if part
                    )
                    voter = PollVoterInfo(
                        user_id=user_id,
                        name=name or None,
                        username=getattr(user, "username", None),
                        date=datetime.fromtimestamp(vote.date),
                    )
                    raw_options = getattr(vote, "options", None) or [vote.option]
                    for raw_option in raw_options:
                        option = options_by_id.get(raw_option.decode())
                        if option is not None:
                            option.voters.append(voter)
                offset = getattr(result, "next_offset", None)
                if not offset or not getattr(result, "votes", None):
                    break
        except Exception as exc:
            logger.warning(
                "Could not fetch voters of poll in message %s: %s", message.id, exc
            )

    @property
    def channel_discovery(self) -> ChannelDiscovery:
        """Build a channel discovery service for this connected session."""
        if self._client is None or not self._is_connected:
            raise RuntimeError("Client not connected")
        return ChannelDiscovery(self._client)

    async def search_messages(
        self,
        query: str,
        chat_id: Optional[Union[int, str]] = None,
        limit: int = 100,
        offset_id: int = 0,
        min_date: Optional[datetime] = None,
        max_date: Optional[datetime] = None,
        from_user_id: Optional[int] = None,
        topic_id: Optional[int] = None,
    ) -> List[MessageInfo]:
        """Search messages globally or inside a selected chat.

        `offset_id`, the date bounds, `from_user_id` and `topic_id` apply to the
        in-chat search only; `offset_id` returns messages older than that id.
        An empty query with `topic_id` lists the topic's history.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        messages: List[MessageInfo] = []
        if chat_id is None and hasattr(client, "search_global"):
            async for message in client.search_global(query=query, limit=limit):
                messages.append(self._convert_message_to_info(message))
            return messages

        if chat_id is None:
            raise ValueError(
                "Global Telegram search is not supported by this Pyrogram version"
            )

        kwargs: dict[str, Any] = {}
        if topic_id is not None:
            kwargs["message_thread_id"] = topic_id
        async for message in client.search_messages(
            chat_id=chat_id,
            query=query,
            limit=limit,
            offset_id=offset_id,
            min_date=min_date,
            max_date=max_date,
            from_user=from_user_id,
            **kwargs,
        ):
            messages.append(self._convert_message_to_info(message))
        return messages

    async def get_forum_topics(self, chat_id: Union[int, str]) -> List[ForumTopicInfo]:
        """List the topics of a forum supergroup."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        return [
            ForumTopicInfo(id=topic.id, title=_opt_str(topic, "title"))
            async for topic in client.get_forum_topics(chat_id)
        ]

    async def search_global_messages(
        self,
        query: str,
        limit: int = 100,
        min_date: Optional[datetime] = None,
        max_date: Optional[datetime] = None,
        offset_date: Optional[datetime] = None,
        offset_chat_id: Optional[int] = None,
        offset_id: int = 0,
    ) -> List[MessageInfo]:
        """One page (up to 100) of server-side search across all chats, newest first.

        The next page starts after the date, chat and id of the last message
        of the previous page, passed as the offsets.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        offset_peer: Any = raw_types.InputPeerEmpty()
        if offset_chat_id is not None:
            offset_peer = await client.resolve_peer(offset_chat_id)
        result = await client.invoke(
            functions.messages.SearchGlobal(
                q=query,
                filter=raw_types.InputMessagesFilterEmpty(),
                min_date=int(min_date.timestamp()) if min_date else 0,
                max_date=int(max_date.timestamp()) if max_date else 0,
                offset_rate=int(offset_date.timestamp()) if offset_date else 0,
                offset_peer=offset_peer,
                offset_id=offset_id,
                limit=min(limit, 100),
            ),
            sleep_threshold=60,
        )
        messages = await pyrogram_utils.parse_messages(client, result, replies=0)
        return [self._convert_message_to_info(message) for message in messages]

    async def delete_messages(
        self,
        chat_id: Union[int, str],
        message_ids: List[int],
        revoke: bool = True,
    ) -> int:
        """Delete messages of one chat; revoke deletes them for everyone where allowed."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        return await client.delete_messages(
            chat_id=chat_id, message_ids=message_ids, revoke=revoke
        )

    async def delete_and_leave_chat(self, chat_id: Union[int, str]) -> None:
        """Leave a chat and delete it from dialogs/history where possible.

        For groups/supergroups/channels Pyrogram's leave_chat(..., delete=True)
        removes the dialog after leaving. Private chats cannot be "left", so we
        fall back to deleting local chat history.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        chat = await client.get_chat(chat_id)
        chat_type = getattr(getattr(chat, "type", None), "value", None)

        if chat_type == "private":
            await client.delete_chat_history(chat_id=chat_id, revoke=False)
            return

        await client.leave_chat(chat_id=chat_id, delete=True)

    async def send_message(
        self,
        chat_id: Union[int, str],
        text: str,
        reply_to_message_id: Optional[int] = None,
        disable_markup: bool = False,
    ) -> MessageInfo:
        """Send a text message; text may contain Pyrogram Markdown/HTML markup."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        message = await client.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.DISABLED if disable_markup else ParseMode.DEFAULT,
            reply_to_message_id=reply_to_message_id,
        )
        return self._convert_message_to_info(message)

    async def send_file(
        self,
        chat_id: Union[int, str],
        file_path: Path,
        caption: str = "",
        reply_to_message_id: Optional[int] = None,
        disable_markup: bool = False,
    ) -> MessageInfo:
        """Send a file as document with an optional markup caption."""
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")

        client = cast(Any, self._client)
        message = await client.send_document(
            chat_id=chat_id,
            document=str(file_path),
            caption=caption,
            parse_mode=ParseMode.DISABLED if disable_markup else ParseMode.DEFAULT,
            reply_to_message_id=reply_to_message_id,
        )
        return self._convert_message_to_info(message)

    async def download_chat_avatar(self, small_file_id: str) -> Optional[bytes]:
        """Download a dialog's small chat photo entirely in memory, on demand.

        Pass ChatInfo.small_file_id, never a ChatPhoto or its big_file_id.
        The identifier is only valid while that photo remains current; no chat
        lookup or full-size fallback is attempted. Kurigram download/session
        errors propagate (its downloader may automatically sleep on FloodWait).
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")
        if not isinstance(small_file_id, str) or not small_file_id:
            return None
        # A big photo ID is also a valid string. Check its encoded size before any I/O.
        try:
            photo = FileId.decode(small_file_id)
        except (ValueError, IndexError, struct.error):
            return None
        if (
            photo is None
            or photo.file_type != FileType.CHAT_PHOTO
            or photo.thumbnail_source != ThumbnailSource.CHAT_PHOTO_SMALL
        ):
            return None

        client = cast(Any, self._client)
        result = await client.download_media(small_file_id, in_memory=True)
        if result is None:
            return None
        try:
            # Kurigram leaves the in-memory stream positioned at EOF.
            result.seek(0)
            return result.read()
        finally:
            result.close()

    async def download_message_media(
        self, message: MessageInfo, output_dir: Path
    ) -> Optional[Path]:
        """Download media for a message, if it has media.

        Files are stored as `<message_id>_<original_name>`; when Telegram gives
        no original name, Pyrogram generates one with a proper extension and it
        is renamed to carry the message id prefix.
        """
        if not self._client or not self._is_connected:
            raise RuntimeError("Client not connected")
        if not message.media_type or not message.media_file_id:
            return None

        output_dir.mkdir(parents=True, exist_ok=True)
        client = cast(Any, self._client)
        if message.media_file_name:
            target = output_dir / f"{message.id}_{message.media_file_name}"
            result = await client.download_media(
                message=message.media_file_id, file_name=str(target)
            )
            return Path(str(result)) if result else None

        # Directory mode: Pyrogram picks a file name with a guessed extension.
        result = await client.download_media(
            message=message.media_file_id, file_name=f"{output_dir}{os.sep}"
        )
        if not result:
            return None
        downloaded = Path(str(result))
        named = downloaded.with_name(f"{message.id}_{downloaded.name}")
        downloaded.rename(named)
        return named

    def _convert_chat_to_info(self, chat: Chat) -> ChatInfo:
        """Convert Pyrogram Chat to our ChatInfo model.

        Private chats carry first/last name instead of a title, so a title is
        built from them; the user's own chat is titled "Saved Messages".
        """
        chat_obj = cast(Any, chat)
        chat_type = getattr(chat_obj, "type", None)
        title = getattr(chat_obj, "title", None)
        if title is None:
            name_parts = [
                getattr(chat_obj, "first_name", None),
                getattr(chat_obj, "last_name", None),
            ]
            title = " ".join(part for part in name_parts if part) or None
        if self._me_id is not None and chat_obj.id == self._me_id:
            title = "Saved Messages"
        # Kurigram keeps the compact preview on the raw peer, not ChatPhoto.
        raw_photo = getattr(getattr(chat_obj, "raw", None), "photo", None)
        stripped_thumb = getattr(raw_photo, "stripped_thumb", None)
        # Read only the high-level dialog photo; no lookup/download during sync.
        photo = getattr(chat_obj, "photo", None)
        return ChatInfo(
            id=chat_obj.id,
            title=title,
            username=getattr(chat_obj, "username", None),
            type=chat_type.value
            if chat_type is not None and hasattr(chat_type, "value")
            else "unknown",
            members_count=getattr(chat_obj, "members_count", None),
            small_file_id=_opt_str(photo, "small_file_id"),
            small_photo_unique_id=_opt_str(photo, "small_photo_unique_id"),
            stripped_thumb=stripped_thumb
            if isinstance(stripped_thumb, bytes) and stripped_thumb
            else None,
        )

    async def _enrich_chat_status_if_needed(self, chat: ChatInfo) -> ChatInfo:
        """Enrich suspected dead/migrated basic groups via raw Telegram API."""
        if chat.type == "private" or chat.members_count not in (0, None):
            return chat
        if not self._client or not self._is_connected:
            return chat

        updates: dict[str, object] = {}
        if chat.members_count == 0 and chat.type != "private":
            updates["is_inaccessible"] = True

        if chat.type != "group":
            return chat.model_copy(update=updates) if updates else chat

        client = cast(Any, self._client)
        raw_chat_id = abs(chat.id)
        try:
            full_chat = await client.invoke(
                functions.messages.GetFullChat(chat_id=raw_chat_id)
            )
        except Exception:
            return chat.model_copy(update=updates) if updates else chat

        raw_chats = getattr(full_chat, "chats", []) or []
        raw_chat = raw_chats[0] if raw_chats else None
        if raw_chat is None:
            return chat.model_copy(update=updates) if updates else chat

        if getattr(raw_chat, "deactivated", False):
            updates["is_deactivated"] = True
            updates["is_inaccessible"] = True

        migrated_to = getattr(raw_chat, "migrated_to", None)
        channel_id = getattr(migrated_to, "channel_id", None)
        if channel_id is not None:
            updates["migrated_to_chat_id"] = int(f"-100{channel_id}")
            updates["is_inaccessible"] = True

        return chat.model_copy(update=updates) if updates else chat

    def _convert_message_to_info(self, message: object) -> MessageInfo:
        """Convert Pyrogram Message to our MessageInfo model."""
        chat = getattr(message, "chat", None)
        from_user = getattr(message, "from_user", None)
        from_user_id = _opt_int(from_user, "id")
        from_user_name: Optional[str] = None
        from_user_username: Optional[str] = None
        if from_user is not None:
            name_parts = [
                part
                for part in (
                    _opt_str(from_user, "first_name"),
                    _opt_str(from_user, "last_name"),
                )
                if part
            ]
            from_user_name = " ".join(name_parts) or (
                "Deleted Account"
                if getattr(from_user, "is_deleted", False) is True
                else None
            )
            from_user_username = _opt_str(from_user, "username")

        sender_chat_id: Optional[int] = None
        sender_chat_title: Optional[str] = None
        sender_chat_username: Optional[str] = None
        if from_user is None:
            sender_chat = getattr(message, "sender_chat", None)
            if sender_chat is not None:
                sender_chat_id = _opt_int(sender_chat, "id")
                sender_chat_title = _opt_str(sender_chat, "title")
                sender_chat_username = _opt_str(sender_chat, "username")
                if sender_chat_title is None:
                    chat_name_parts = [
                        part
                        for part in (
                            _opt_str(sender_chat, "first_name"),
                            _opt_str(sender_chat, "last_name"),
                        )
                        if part
                    ]
                    sender_chat_title = " ".join(chat_name_parts) or None

        if (
            from_user is None
            and sender_chat_id is None
            and sender_chat_title is None
            and sender_chat_username is None
            and getattr(message, "outgoing", False) is True
            and self._me is not None
        ):
            from_user_id = self._me.id
            me_parts = [
                part for part in (self._me.first_name, self._me.last_name) if part
            ]
            from_user_name = " ".join(me_parts) or None
            from_user_username = self._me.username

        author_signature = _opt_str(message, "author_signature")

        media = getattr(message, "media", None)
        media_type = (
            media.value if media is not None and hasattr(media, "value") else None
        )
        text = getattr(message, "text", None) or getattr(message, "caption", None)
        reply_to = getattr(message, "reply_to_message", None)
        media_obj = getattr(message, media_type, None) if media_type else None
        poll = getattr(message, "poll", None)
        topic = getattr(message, "topic", None)

        return MessageInfo(
            id=getattr(message, "id"),
            chat_id=getattr(chat, "id", 0),
            from_user_id=from_user_id,
            from_user_name=from_user_name,
            from_user_username=from_user_username,
            sender_chat_id=sender_chat_id,
            sender_chat_title=sender_chat_title,
            sender_chat_username=sender_chat_username,
            author_signature=author_signature,
            text=text,
            date=getattr(message, "date"),
            reply_to_message_id=getattr(reply_to, "id", None),
            media_type=media_type,
            media_file_id=getattr(media_obj, "file_id", None),
            media_file_name=getattr(media_obj, "file_name", None),
            media_file_size=_opt_int(media_obj, "file_size"),
            poll=self._convert_poll_to_info(poll) if poll is not None else None,
            topic_id=_opt_int(topic, "id"),
            topic_title=_opt_str(topic, "title"),
        )

    def _convert_poll_to_info(self, poll: Any) -> PollInfo:
        """Keep poll data separately from the message text/caption."""
        return PollInfo(
            id=poll.id,
            question=poll.question.text if poll.question else None,
            description=poll.description.text if poll.description else None,
            options=[
                PollOptionInfo(
                    persistent_id=option.persistent_id,
                    text=option.text.text if option.text else None,
                    voter_count=option.voter_count,
                    vote_percentage=option.vote_percentage,
                )
                for option in poll.options
            ],
            total_voter_count=poll.total_voter_count,
            is_closed=poll.is_closed,
            is_anonymous=poll.is_anonymous,
            type=poll.type.value if poll.type else None,
            allows_multiple_answers=poll.allows_multiple_answers,
            allows_revoting=poll.allows_revoting,
            chosen_option_ids=poll.chosen_option_ids or [],
            correct_option_ids=poll.correct_option_ids or [],
            explanation=poll.explanation.text if poll.explanation else None,
            open_period=poll.open_period,
            close_date=poll.close_date,
        )

    def _find_dialog_top_message(
        self, result: object, dialog: object
    ) -> Optional[object]:
        """Find the message referenced by dialog.top_message in a GetDialogs result."""
        top_message_id = getattr(dialog, "top_message", None)
        dialog_chat_id = self._peer_to_chat_id(getattr(dialog, "peer", None))
        for message in getattr(result, "messages", []) or []:
            if (
                getattr(message, "id", None) == top_message_id
                and self._peer_to_chat_id(getattr(message, "peer_id", None))
                == dialog_chat_id
            ):
                return message
        return None

    def _input_peer_to_chat_id(self, peer: object) -> Optional[int]:
        """Convert raw InputPeer to Pyrogram-style chat id."""
        return self._peer_to_chat_id(peer)

    def _peer_to_chat_id(self, peer: object) -> Optional[int]:
        """Convert raw Peer/InputPeer to Pyrogram-style chat id."""
        user_id = getattr(peer, "user_id", None)
        if user_id is not None:
            return int(user_id)
        chat_id = getattr(peer, "chat_id", None)
        if chat_id is not None:
            return -int(chat_id)
        channel_id = getattr(peer, "channel_id", None)
        if channel_id is not None:
            return int(f"-100{channel_id}")
        return None

    async def _handle_session_error(self) -> None:
        """Handle session-related errors."""
        print("⚠️ Session is invalid or expired")
        print("Please delete the session file and restart the application")

        session_files = list(self.settings.app.session_dir.glob("*.session*"))
        if session_files:
            print(f"Session files to delete: {[str(f) for f in session_files]}")

        raise RuntimeError("Session authentication failed")

    async def __aenter__(self) -> "TelegramClient":
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(
        self, exc_type: object, exc_val: object, exc_tb: object
    ) -> None:
        """Async context manager exit."""
        if self._owns_client:
            await self.disconnect()
