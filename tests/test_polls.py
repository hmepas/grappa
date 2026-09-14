"""Poll conversion, cache compatibility and message output."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pyrogram.enums import MessageMediaType, PollType
from pyrogram.types import FormattedText, Poll, PollOption

from grappa.client.telegram_client import TelegramClient
from grappa.data.models import PollVoterInfo
from grappa.main import _print_messages, _print_messages_text
from grappa.message_parser import MessageManager
from grappa.storage.cache_storage import CacheStorage


@pytest.fixture
def poll_message(mock_settings):
    """Convert an actual library Poll, including a user-added option ID."""
    poll = Poll(
        id="123",
        question=FormattedText(text="Which tool?"),
        description=FormattedText(text="Choose your tools"),
        options=[
            PollOption(
                persistent_id="7",
                text=FormattedText(text="Codex"),
                voter_count=2,
                vote_percentage=100,
            ),
            PollOption(
                persistent_id="12",
                text=FormattedText(text="Other"),
                voter_count=0,
                vote_percentage=0,
            ),
        ],
        total_voter_count=2,
        is_closed=False,
        is_anonymous=False,
        type=PollType.REGULAR,
        allows_multiple_answers=True,
        allows_revoting=True,
        chosen_option_ids=[0],
    )
    raw = SimpleNamespace(
        id=402,
        chat=SimpleNamespace(id=-100123),
        date=datetime(2026, 9, 8, tzinfo=timezone.utc),
        media=MessageMediaType.POLL,
        text=None,
        poll=poll,
    )
    with patch(
        "grappa.client.telegram_client.get_settings", return_value=mock_settings
    ):
        return TelegramClient()._convert_message_to_info(raw)


def test_poll_conversion(poll_message):
    """Preserve poll data without replacing the original message text."""
    assert poll_message.text is None
    assert poll_message.media_type == "poll"
    poll = poll_message.poll
    assert poll.id == "123"
    assert poll.question == "Which tool?"
    assert poll.description == "Choose your tools"
    assert poll.total_voter_count == 2
    assert poll.type == "regular"
    assert poll.is_anonymous is False
    assert poll.allows_multiple_answers is True
    assert poll.allows_revoting is True
    assert poll.chosen_option_ids == [0]
    assert poll.options[0].persistent_id == "7"
    assert poll.options[0].voter_count == 2
    assert poll.options[1].voter_count == 0


@pytest.mark.asyncio
async def test_public_poll_voters_fetched(poll_message, mock_settings):
    """Attach voters of a public poll to its options, following pagination."""
    vote = SimpleNamespace(
        peer=SimpleNamespace(user_id=1), options=[b"7", b"12"], date=1789000000
    )
    single = SimpleNamespace(
        peer=SimpleNamespace(user_id=2), option=b"7", date=1789000060
    )
    chat_vote = SimpleNamespace(peer=SimpleNamespace(channel_id=5), option=b"7", date=0)
    pages = [
        SimpleNamespace(
            votes=[vote, chat_vote],
            users=[
                SimpleNamespace(id=1, first_name="Ann", last_name="Lee", username="ann")
            ],
            next_offset="p2",
        ),
        SimpleNamespace(votes=[single], users=[], next_offset=None),
    ]
    with patch(
        "grappa.client.telegram_client.get_settings", return_value=mock_settings
    ):
        tg = TelegramClient()
    tg._client = Mock()
    tg._client.resolve_peer = AsyncMock(return_value="peer")
    tg._client.invoke = AsyncMock(side_effect=pages)
    await tg._attach_poll_voters(-100123, poll_message)
    poll = poll_message.poll
    assert tg._client.invoke.call_count == 2
    assert tg._client.invoke.call_args_list[1].args[0].offset == "p2"
    assert [v.user_id for v in poll.options[0].voters] == [1, 2]
    assert [v.user_id for v in poll.options[1].voters] == [1]
    assert poll.options[0].voters[0].name == "Ann Lee"
    assert poll.options[0].voters[0].username == "ann"
    assert poll.options[0].voters[1].name is None
    assert poll.options[0].voters[0].date == datetime.fromtimestamp(1789000000)


@pytest.mark.asyncio
async def test_poll_cache_upgrade_and_refresh(poll_message, tmp_path, mock_settings):
    """Load legacy messages, then persist and replace poll results by ID."""
    with patch("grappa.storage.cache_storage.get_settings", return_value=mock_settings):
        storage = CacheStorage(data_dir=tmp_path)
    legacy = poll_message.model_dump(mode="json", exclude={"poll"})
    storage.messages_file(poll_message.chat_id).write_text(json.dumps([legacy]))
    assert (await storage.load_messages(poll_message.chat_id))[0].poll is None
    await storage.save_messages(poll_message.chat_id, [poll_message])
    assert await storage.load_messages(poll_message.chat_id) == [poll_message]
    poll_message.poll.total_voter_count = 3
    poll_message.poll.options[0].voter_count = 3
    await storage.save_messages(poll_message.chat_id, [poll_message])
    loaded = await storage.load_messages(poll_message.chat_id)
    assert len(loaded) == 1
    assert loaded[0].poll.total_voter_count == 3
    assert loaded[0].poll.options[0].voter_count == 3


def test_poll_output(poll_message, capsys):
    """Show all answers, including zero votes and the user's chosen answer."""
    poll_message.text = poll_message.poll.description
    poll_message.poll.options[0].voters = [
        PollVoterInfo(
            user_id=1, name="Ann Lee", username="ann", date=datetime(2026, 9, 8, 16, 29)
        ),
        PollVoterInfo(user_id=2, date=datetime(2026, 9, 8, 16, 30)),
    ]
    _print_messages_text([poll_message])
    output = capsys.readouterr().out
    assert "poll: Which tool?" in output
    assert output.count("Choose your tools") == 1
    assert "voters: 2" in output
    assert "public, multiple answers, revoting allowed" in output
    assert "1. Codex: 2 votes (100%) [chosen]" in output
    assert "     - Ann Lee (@ann) 2026-09-08 16:29" in output
    assert "     - 2 2026-09-08 16:30" in output
    assert "2. Other: 0 votes (0%)" in output
    assert "not downloaded" not in output
    _print_messages([poll_message], title="Messages")
    assert "Which tool?" in capsys.readouterr().out


def test_unavailable_results_and_legacy_output(poll_message, capsys):
    """Do not turn absent counts into zero or drop old poll placeholders."""
    poll_message.poll.total_voter_count = None
    poll_message.poll.options[0].voter_count = None
    poll_message.poll.options[0].vote_percentage = None
    _print_messages_text([poll_message])
    output = capsys.readouterr().out
    assert "voters: ?" in output
    assert "Codex: ? votes" in output
    poll_message.poll = None
    _print_messages_text([poll_message])
    assert "media: <poll: not downloaded>" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_poll_search_and_no_media_download(poll_message, mock_settings):
    """Find poll questions and answers in cache without downloading a file."""
    storage = Mock()
    storage.load_messages = AsyncMock(return_value=[poll_message])
    chat_manager = Mock()
    chat_manager.resolve_chat = AsyncMock(return_value=poll_message.chat_id)
    with patch(
        "grappa.message_parser.message_manager.get_settings", return_value=mock_settings
    ):
        manager = MessageManager(storage=storage, chat_manager=chat_manager)
    for query in ("WHICH", "codex", "choose your"):
        assert await manager.search_cached_messages(query, chat_ref=-100123) == [
            poll_message
        ]
    assert await manager.search_cached_messages("missing", chat_ref=-100123) == []
    client = AsyncMock()
    assert await manager._download_media(client, [poll_message]) == [poll_message]
    client.download_message_media.assert_not_called()
