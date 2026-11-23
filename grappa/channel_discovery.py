"""Discover public broadcast channels without joining them."""

from dataclasses import dataclass
from typing import Optional

from pyrogram import Client, enums, utils
from pyrogram.errors import RPCError
from pyrogram.raw import functions, types

DEFAULT_POST_SEARCH_PAGES = 5
POSTS_PER_PAGE = 50
# contacts.Search has no offset; over-fetch to offset filtered-out chats.
SEARCH_OVERFETCH_FACTOR = 2


@dataclass(frozen=True)
class ChannelResult:
    """Public broadcast channel the user has not joined."""

    id: int
    title: str
    username: str
    participants_count: Optional[int]
    post_id: Optional[int] = None

    @property
    def url(self) -> str:
        """Return the t.me link to the channel, or to the matched post."""
        base = f"https://t.me/{self.username}"
        return base if self.post_id is None else f"{base}/{self.post_id}"


@dataclass(frozen=True)
class PostSearchResult:
    """Channels found by post search, with a reason if results are partial."""

    channels: list[ChannelResult]
    partial_reason: Optional[str] = None


def _public_username(chat: types.Channel) -> Optional[str]:
    return chat.username or next(
        (alias.username for alias in chat.usernames or [] if alias.active), None
    )


def _to_result(chat: object, post_id: Optional[int] = None) -> Optional[ChannelResult]:
    if (
        not isinstance(chat, types.Channel)
        or not chat.broadcast
        or chat.left is not True
    ):
        return None
    username = _public_username(chat)
    if not username:
        return None
    return ChannelResult(
        utils.get_channel_id(chat.id),
        chat.title,
        username,
        chat.participants_count,
        post_id,
    )


class ChannelDiscovery:
    """Find public channels via Telegram search and recommendations."""

    def __init__(self, client: Client) -> None:
        """Store the Telegram client used for requests."""
        self._client = client

    async def search(self, query: str, limit: int = 20) -> list[ChannelResult]:
        """Search unjoined public channels by name or @username."""
        query = query.strip().removeprefix("@").strip()
        if not query:
            raise ValueError("Enter a channel name or @username.")
        found = await self._client.invoke(
            functions.contacts.Search(
                q=query, broadcasts=True, limit=limit * SEARCH_OVERFETCH_FACTOR
            )
        )
        channels = {
            chat.id: chat for chat in found.chats if isinstance(chat, types.Channel)
        }
        results: dict[int, ChannelResult] = {}
        for peer in (*found.my_results, *found.results):
            if isinstance(peer, types.PeerChannel) and peer.channel_id not in results:
                result = _to_result(channels.get(peer.channel_id))
                if result is not None:
                    results[peer.channel_id] = result
        return list(results.values())[:limit]

    async def similar(self, username: str, limit: int = 20) -> list[ChannelResult]:
        """Return unjoined public channels Telegram recommends for a channel."""
        username = username.strip().removeprefix("@").strip()
        if not username:
            raise ValueError("Enter a channel @username.")
        chat = await self._client.get_chat(username, force_full=False)
        if chat.type != enums.ChatType.CHANNEL or chat.id is None:
            raise ValueError("The reference is not a Telegram broadcast channel.")
        peer = await self._client.resolve_peer(chat.id)
        if not isinstance(peer, types.InputPeerChannel):
            raise ValueError("The reference is not a Telegram channel.")
        found = await self._client.invoke(
            functions.channels.GetChannelRecommendations(
                channel=types.InputChannel(
                    channel_id=peer.channel_id, access_hash=peer.access_hash
                )
            )
        )
        return [
            result
            for chat in found.chats
            if getattr(chat, "id", None) != peer.channel_id
            and (result := _to_result(chat)) is not None
        ][:limit]

    async def search_posts(
        self, query: str, limit: int = 20, *, max_pages: int = DEFAULT_POST_SEARCH_PAGES
    ) -> PostSearchResult:
        """Find unjoined public channels by post text using free searches only."""
        if limit < 1 or max_pages < 1:
            raise ValueError("Post search limits must be positive.")
        query = query.strip()
        if not query:
            raise ValueError("Enter text to search public posts.")
        quota = await self._client.invoke(
            functions.channels.CheckSearchPostsFlood(query=query)
        )
        if not quota.query_is_free and quota.remains <= 0:
            raise ValueError(
                "No free public post searches available. Stars were not spent."
            )

        results: dict[int, ChannelResult] = {}
        offset_rate = offset_id = 0
        offset_peer: types.InputPeerEmpty | types.InputPeerChannel = (
            types.InputPeerEmpty()
        )
        seen_offsets: set[tuple[int, int, int]] = set()
        for page_index in range(max_pages):
            try:
                page = await self._client.invoke(
                    functions.channels.SearchPosts(
                        query=query,
                        limit=POSTS_PER_PAGE,
                        offset_rate=offset_rate,
                        offset_peer=offset_peer,
                        offset_id=offset_id,
                    )
                )
            except (RPCError, OSError) as error:
                if page_index == 0:
                    raise
                return PostSearchResult(
                    list(results.values()), f"Telegram error: {error}"
                )
            if isinstance(page, types.messages.MessagesNotModified):
                return PostSearchResult(
                    list(results.values()), "Telegram returned no page data."
                )
            channels = {
                chat.id: chat for chat in page.chats if isinstance(chat, types.Channel)
            }
            last = None
            for message in page.messages:
                if not isinstance(message, types.Message) or not isinstance(
                    message.peer_id, types.PeerChannel
                ):
                    continue
                channel_id = message.peer_id.channel_id
                last = (channel_id, message.id, message.date)
                if channel_id not in results:
                    result = _to_result(channels.get(channel_id), message.id)
                    if result is not None:
                        results[channel_id] = result
                        if len(results) >= limit:
                            return PostSearchResult(list(results.values()))

            if not isinstance(page, types.messages.MessagesSlice) or not page.messages:
                return PostSearchResult(list(results.values()))
            if last is None:
                return PostSearchResult(
                    list(results.values()), "No usable pagination cursor."
                )
            channel_id, offset_id, date = last
            offset_rate = page.next_rate if page.next_rate is not None else date
            cursor = (offset_rate, channel_id, offset_id)
            if cursor in seen_offsets:
                return PostSearchResult(
                    list(results.values()), "Telegram repeated a page cursor."
                )
            if page_index + 1 == max_pages:
                break
            seen_offsets.add(cursor)
            cursor_chat = channels.get(channel_id)
            # Kurigram does not cache minimal peers from raw responses.
            username = (
                _public_username(cursor_chat)
                if cursor_chat and cursor_chat.min
                else None
            )
            try:
                peer = await self._client.resolve_peer(
                    username or utils.get_channel_id(channel_id)
                )
            except (RPCError, OSError, ValueError) as error:
                return PostSearchResult(
                    list(results.values()), f"Could not resolve the next page: {error}"
                )
            if (
                not isinstance(peer, types.InputPeerChannel)
                or peer.channel_id != channel_id
            ):
                return PostSearchResult(
                    list(results.values()), "Could not resolve the next page."
                )
            offset_peer = peer
        return PostSearchResult(
            list(results.values()), f"Stopped after {max_pages} pages."
        )
