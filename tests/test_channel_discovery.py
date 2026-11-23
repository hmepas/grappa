"""Tests for public channel discovery."""

from dataclasses import is_dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram import enums, errors, raw

from grappa.channel_discovery import (
    SEARCH_OVERFETCH_FACTOR,
    ChannelDiscovery,
    ChannelResult,
)


def channel(id, *, left=True, broadcast=True, username=None):
    """Build a raw Telegram channel for tests."""
    return raw.types.Channel(
        id=id,
        title=f"Channel {id}",
        photo=raw.types.ChatPhotoEmpty(),
        date=0,
        left=left,
        broadcast=broadcast,
        username=username,
        participants_count=42,
    )


@pytest.mark.asyncio
async def test_search_filters_and_preserves_ranked_results():
    """Search keeps only unjoined public broadcasts, in ranked order."""
    chats = [
        channel(1, username="first"),
        channel(2, username="second"),
        channel(3, left=False, username="member"),
        channel(4, left=None, username="unknown"),
        channel(5, broadcast=False, username="group"),
        channel(6),
    ]
    found = raw.types.contacts.Found(
        my_results=[],
        results=[raw.types.PeerChannel(channel_id=i) for i in [2, 3, 4, 5, 6, 1]],
        chats=chats,
        users=[],
    )
    client = AsyncMock()
    client.invoke.return_value = found

    results = await ChannelDiscovery(client).search("news", limit=10)

    assert [r.id for r in results] == [-1000000000002, -1000000000001]
    assert all(isinstance(r, ChannelResult) and is_dataclass(r) for r in results)
    assert [
        (r.title, r.username, r.participants_count, r.post_id) for r in results
    ] == [
        ("Channel 2", "second", 42, None),
        ("Channel 1", "first", 42, None),
    ]
    request = client.invoke.await_args.args[0]
    assert isinstance(request, raw.functions.contacts.Search)
    assert request.q == "news"


@pytest.mark.asyncio
async def test_paid_post_search_is_rejected_before_search():
    """Post search fails without searching when no free quota remains."""
    client = AsyncMock()
    client.invoke.return_value = raw.types.SearchPostsFlood(
        total_daily=10,
        remains=0,
        stars_amount=5,
        query_is_free=False,
    )

    with pytest.raises(ValueError):
        await ChannelDiscovery(client).search_posts("news")

    assert client.invoke.await_count == 1
    request = client.invoke.await_args.args[0]
    assert isinstance(request, raw.functions.channels.CheckSearchPostsFlood)
    assert request.query == "news"


@pytest.mark.asyncio
async def test_search_merges_my_results_first_without_duplicates():
    """Search lists my_results first and drops duplicates."""

    def peer(i):
        return raw.types.PeerChannel(channel_id=i)

    client = AsyncMock()
    client.invoke.return_value = raw.types.contacts.Found(
        my_results=[peer(2), peer(1)],
        results=[peer(1), peer(3), peer(2)],
        chats=[channel(i, username=f"channel{i}") for i in (1, 2, 3)],
        users=[],
    )
    results = await ChannelDiscovery(client).search("news")
    assert [r.username for r in results] == ["channel2", "channel1", "channel3"]


@pytest.mark.asyncio
async def test_similar_checks_chat_type_before_recommendations():
    """Similar rejects non-channel chats before requesting recommendations."""
    client = AsyncMock()
    client.get_chat.return_value = SimpleNamespace(type=enums.ChatType.SUPERGROUP)
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=2
    )
    with pytest.raises(ValueError):
        await ChannelDiscovery(client).similar("group")
    client.get_chat.assert_awaited_once_with("group", force_full=False)
    client.resolve_peer.assert_not_awaited()
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_similar_returns_public_unsubscribed_recommendations():
    """Similar returns only public unjoined recommendations."""
    client = AsyncMock()
    client.get_chat.return_value = SimpleNamespace(
        type=enums.ChatType.CHANNEL,
        id=-1000000000001,
    )
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )
    client.invoke.return_value = raw.types.messages.Chats(
        chats=[
            channel(1, username="source"),
            channel(2, username="member", left=False),
            channel(3, username="suggestion"),
        ]
    )

    results = await ChannelDiscovery(client).similar("@source")

    assert [result.url for result in results] == ["https://t.me/suggestion"]
    request = client.invoke.await_args.args[0]
    assert isinstance(request, raw.functions.channels.GetChannelRecommendations)
    assert request.channel.channel_id == 1


def post_page(channel_id, post_id, *, next_rate=None, final=False):
    """Build a one-message post search page for tests."""
    message = raw.types.Message(
        id=post_id,
        peer_id=raw.types.PeerChannel(channel_id=channel_id),
        date=123,
        message="news",
    )
    kwargs = dict(
        messages=[message],
        topics=[],
        chats=[channel(channel_id, username=f"channel{channel_id}")],
        users=[],
    )
    if final:
        return raw.types.messages.Messages(**kwargs)
    return raw.types.messages.MessagesSlice(count=2, next_rate=next_rate, **kwargs)


def free_quota():
    """Build a post search quota with free searches left."""
    return raw.types.SearchPostsFlood(
        total_daily=10,
        remains=10,
        stars_amount=5,
        query_is_free=True,
    )


@pytest.mark.asyncio
async def test_post_search_paginates_without_paid_stars():
    """Post search paginates without allowing paid stars."""
    client = AsyncMock()
    client.invoke.side_effect = [
        free_quota(),
        post_page(1, 11, next_rate=777),
        post_page(2, 22, final=True),
    ]
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )
    result = await ChannelDiscovery(client).search_posts("news")
    assert [c.post_id for c in result.channels] == [11, 22]
    assert result.partial_reason is None
    first, second = [call.args[0] for call in client.invoke.await_args_list[1:]]
    assert isinstance(first, raw.functions.channels.SearchPosts)
    assert second.offset_rate == 777 and second.offset_id == 11
    assert second.offset_peer.channel_id == 1
    assert not first.allow_paid_stars and not second.allow_paid_stars


@pytest.mark.asyncio
async def test_post_search_resolves_minimal_cursor_by_public_username():
    """Post search resolves a minimal cursor peer by public username."""
    client = AsyncMock()
    first = post_page(1, 11, next_rate=777)
    first.chats[0].min = True
    client.invoke.side_effect = [free_quota(), first, post_page(2, 22, final=True)]
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )

    result = await ChannelDiscovery(client).search_posts("news")

    client.resolve_peer.assert_awaited_once_with("channel1")
    assert [channel.post_id for channel in result.channels] == [11, 22]
    assert result.partial_reason is None


@pytest.mark.asyncio
async def test_post_search_page_budget_preserves_results():
    """Post search keeps results when the page budget runs out."""
    client = AsyncMock()
    client.invoke.side_effect = [free_quota(), post_page(1, 11, next_rate=777)]
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )
    result = await ChannelDiscovery(client).search_posts("news", max_pages=1)
    assert [c.post_id for c in result.channels] == [11]
    assert isinstance(result.partial_reason, str) and result.partial_reason
    assert client.invoke.await_count == 2


@pytest.mark.asyncio
async def test_post_search_later_rpc_error_preserves_results():
    """Post search keeps results when a later page fails."""
    client = AsyncMock()
    client.invoke.side_effect = [
        free_quota(),
        post_page(1, 11, next_rate=777),
        errors.RPCError("failure"),
    ]
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )
    result = await ChannelDiscovery(client).search_posts("news")
    assert [c.post_id for c in result.channels] == [11]
    assert isinstance(result.partial_reason, str) and result.partial_reason


@pytest.mark.asyncio
async def test_search_overfetches_and_caps_results():
    """Search over-fetches from Telegram but returns at most limit channels."""
    client = AsyncMock()
    client.invoke.return_value = raw.types.contacts.Found(
        my_results=[],
        results=[raw.types.PeerChannel(channel_id=i) for i in (1, 2, 3)],
        chats=[channel(i, username=f"channel{i}") for i in (1, 2, 3)],
        users=[],
    )

    results = await ChannelDiscovery(client).search("news", limit=2)

    assert [r.username for r in results] == ["channel1", "channel2"]
    request = client.invoke.await_args.args[0]
    assert request.limit == 2 * SEARCH_OVERFETCH_FACTOR


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["search", "similar", "search_posts"])
@pytest.mark.parametrize("query", ["", "   "])
async def test_blank_query_is_rejected(method, query):
    """Blank queries fail before any Telegram request."""
    client = AsyncMock()
    with pytest.raises(ValueError):
        await getattr(ChannelDiscovery(client), method)(query)
    client.invoke.assert_not_awaited()
    client.get_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_search_not_modified_page_preserves_results():
    """Post search stops with a reason when Telegram returns no page data."""
    client = AsyncMock()
    client.invoke.side_effect = [
        free_quota(),
        post_page(1, 11, next_rate=777),
        raw.types.messages.MessagesNotModified(count=0),
    ]
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )
    result = await ChannelDiscovery(client).search_posts("news")
    assert [c.post_id for c in result.channels] == [11]
    assert isinstance(result.partial_reason, str) and result.partial_reason


@pytest.mark.asyncio
async def test_post_search_not_modified_first_page_returns_empty():
    """Post search returns an empty partial result on a first unmodified page."""
    client = AsyncMock()
    client.invoke.side_effect = [
        free_quota(),
        raw.types.messages.MessagesNotModified(count=0),
    ]
    result = await ChannelDiscovery(client).search_posts("news")
    assert result.channels == []
    assert isinstance(result.partial_reason, str) and result.partial_reason


@pytest.mark.asyncio
async def test_post_search_stops_on_repeated_cursor():
    """Post search stops instead of looping when Telegram repeats a cursor."""
    client = AsyncMock()
    client.invoke.side_effect = [
        free_quota(),
        post_page(1, 11, next_rate=777),
        post_page(1, 11, next_rate=777),
    ]
    client.resolve_peer.return_value = raw.types.InputPeerChannel(
        channel_id=1, access_hash=42
    )
    result = await ChannelDiscovery(client).search_posts("news", max_pages=10)
    assert [c.post_id for c in result.channels] == [11]
    assert "repeated" in result.partial_reason
    assert client.invoke.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        raw.types.MessageEmpty(id=1),
        raw.types.Message(
            id=1, peer_id=raw.types.PeerUser(user_id=5), date=123, message="news"
        ),
    ],
)
async def test_post_search_page_without_cursor_is_partial(message):
    """Post search stops with a reason when a page has no usable cursor."""
    client = AsyncMock()
    client.invoke.side_effect = [
        free_quota(),
        raw.types.messages.MessagesSlice(
            count=2, messages=[message], topics=[], chats=[], users=[]
        ),
    ]
    result = await ChannelDiscovery(client).search_posts("news")
    assert result.channels == []
    assert "cursor" in result.partial_reason
    assert client.invoke.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved",
    [
        errors.RPCError("failure"),
        ValueError("unknown peer"),
        raw.types.InputPeerChannel(channel_id=99, access_hash=42),
    ],
)
async def test_post_search_unresolvable_cursor_preserves_results(resolved):
    """Post search keeps results when the next-page peer cannot be resolved."""
    client = AsyncMock()
    client.invoke.side_effect = [free_quota(), post_page(1, 11, next_rate=777)]
    if isinstance(resolved, Exception):
        client.resolve_peer.side_effect = resolved
    else:
        client.resolve_peer.return_value = resolved
    result = await ChannelDiscovery(client).search_posts("news")
    assert [c.post_id for c in result.channels] == [11]
    assert isinstance(result.partial_reason, str) and result.partial_reason
    assert client.invoke.await_count == 2
