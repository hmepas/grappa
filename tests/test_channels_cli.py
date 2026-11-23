"""Tests for the channels CLI commands."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner
from pyrogram import errors

from grappa import main
from grappa.channel_discovery import ChannelResult, PostSearchResult


@pytest.fixture
def discovery(monkeypatch):
    """Patch the Telegram client and return its mocked channel discovery."""
    discovery = AsyncMock()

    class FakeTelegramClient:
        async def __aenter__(self):
            return SimpleNamespace(channel_discovery=discovery)

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(main, "TelegramClient", FakeTelegramClient)
    monkeypatch.setattr(main, "_ensure_configured", lambda: None)
    for command in main.channels.commands.values():
        callback = command.callback
        monkeypatch.setattr(
            command,
            "callback",
            lambda *a, _cb=callback, **kw: asyncio.run(_cb(*a, **kw)),
        )
    return discovery


def run(*args):
    """Invoke the CLI with a wide terminal so tables do not wrap."""
    return CliRunner().invoke(main.cli, list(args), env={"COLUMNS": "200"})


def test_search_prints_table(discovery):
    """Name search prints title, username and link."""
    discovery.search.return_value = [ChannelResult(-1001, "Daily News", "news", 42)]

    result = run("channels", "search", "news")

    assert result.exit_code == 0, result.output
    assert "Daily News" in result.stdout
    assert "@news" in result.stdout
    assert "https://t.me/news" in result.stdout
    discovery.search.assert_awaited_once_with("news", 20)


def test_search_posts_prints_partial_reason(discovery):
    """Post search prints results and the partial reason on stderr."""
    discovery.search_posts.return_value = PostSearchResult(
        [ChannelResult(-1001, "Daily News", "news", None, post_id=11)],
        "Stopped after 5 pages.",
    )

    result = run("channels", "search", "news", "--posts", "--limit", "3")

    assert result.exit_code == 0, result.output
    assert "https://t.me/news/11" in result.stdout
    assert "Partial results: Stopped after 5 pages." in result.stderr
    discovery.search_posts.assert_awaited_once_with("news", 3)


def test_search_empty_results(discovery):
    """Empty results print a friendly message."""
    discovery.search.return_value = []

    result = run("channels", "search", "news")

    assert result.exit_code == 0, result.output
    assert "No matching channels outside your subscriptions" in result.stdout


@pytest.mark.parametrize(
    "error", [ValueError("Enter a channel name."), errors.RPCError("boom")]
)
def test_search_error_becomes_click_exception(discovery, error):
    """Discovery errors exit non-zero with a message, not a traceback."""
    discovery.search.side_effect = error

    result = run("channels", "search", "news")

    assert result.exit_code == 1
    assert str(error) in result.stderr
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)


def test_similar_passes_username_and_limit(discovery):
    """Similar forwards the username and limit to discovery."""
    discovery.similar.return_value = [ChannelResult(-1002, "Other", "other", 7)]

    result = run("channels", "similar", "@source", "--limit", "5")

    assert result.exit_code == 0, result.output
    assert "https://t.me/other" in result.stdout
    discovery.similar.assert_awaited_once_with("@source", 5)


@pytest.mark.parametrize("command", ["search", "similar"])
def test_zero_limit_is_rejected(discovery, command):
    """A zero limit is rejected by click before any discovery call."""
    result = run("channels", command, "news", "--limit", "0")

    assert result.exit_code == 2
    assert discovery.method_calls == []


def test_title_markup_is_printed_literally(discovery):
    """Rich markup in channel titles is not interpreted."""
    discovery.search.return_value = [ChannelResult(-1001, "[bold]x[/bold]", "x", 1)]

    result = run("channels", "search", "x")

    assert result.exit_code == 0, result.output
    assert "[bold]x[/bold]" in result.stdout
