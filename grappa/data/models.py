"""Data models for the Telegram client application."""

from datetime import datetime
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field


class UserInfo(BaseModel):
    """Information about a Telegram user."""

    id: int = Field(description="Unique user ID")
    username: Optional[str] = Field(default=None, description="Username without @")
    first_name: Optional[str] = Field(default=None, description="User's first name")
    last_name: Optional[str] = Field(default=None, description="User's last name")
    phone: Optional[str] = Field(default=None, description="Phone number")
    is_self: bool = Field(default=False, description="Is this the current user")
    is_contact: bool = Field(default=False, description="In the address book")
    is_mutual_contact: bool = Field(
        default=False, description="Both users have each other in contacts"
    )
    is_bot: bool = Field(default=False, description="Is a bot")

    @property
    def display_name(self) -> str:
        """Get display name for the user."""
        if self.username:
            return f"@{self.username}"
        parts = []
        if self.first_name:
            parts.append(self.first_name)
        if self.last_name:
            parts.append(self.last_name)
        return " ".join(parts) if parts else f"User {self.id}"


class ChatInfo(BaseModel):
    """Information about a Telegram chat."""

    id: int = Field(description="Unique chat ID")
    title: Optional[str] = Field(default=None, description="Chat title")
    username: Optional[str] = Field(default=None, description="Chat username")
    type: str = Field(description="Chat type (private, group, supergroup, channel)")
    members_count: Optional[int] = Field(default=None, description="Number of members")
    last_seen: Optional[datetime] = Field(
        default=None, description="Last seen in dialogs"
    )
    message_count: Optional[int] = Field(
        default=None, description="Known message count"
    )
    activity_score: float = Field(default=0.0, description="Calculated activity score")
    access_count: int = Field(default=0, description="How often chat was accessed")
    is_deactivated: bool = Field(
        default=False, description="Telegram marks chat as deactivated"
    )
    migrated_to_chat_id: Optional[int] = Field(
        default=None, description="New chat id if this chat was migrated"
    )
    is_inaccessible: bool = Field(
        default=False, description="Chat looks inaccessible/dead for this account"
    )
    folder_ids: list[int] = Field(
        default_factory=list, description="Telegram folder/filter ids containing chat"
    )
    folder_names: list[str] = Field(
        default_factory=list, description="Telegram folder/filter names containing chat"
    )
    is_archived: bool = Field(default=False, description="Chat is in Telegram archive")
    is_muted: Optional[bool] = Field(
        default=None, description="Notifications are muted for the chat"
    )
    unread_count: Optional[int] = Field(
        default=None, description="Unread messages in the dialog"
    )
    last_message_date: Optional[datetime] = Field(
        default=None, description="Date of the last message in the dialog"
    )

    stripped_thumb: Optional[bytes] = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Transient compact Telegram photo preview; not an expanded image",
    )

    small_file_id: Optional[str] = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Transient download identifier for the small (160x160) chat photo",
    )
    small_photo_unique_id: Optional[str] = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Transient small chat photo identity; not usable for downloading",
    )

    @property
    def display_name(self) -> str:
        """Get display name for the chat."""
        if self.title:
            return self.title
        if self.username:
            return f"@{self.username}"
        return f"Chat {self.id}"


class FolderInfo(BaseModel):
    """Information about a Telegram dialog folder/filter."""

    id: int = Field(description="Telegram dialog filter id")
    title: str = Field(description="Folder title")
    explicit_chat_ids: list[int] = Field(
        default_factory=list, description="Pinned or explicitly included chat ids"
    )
    excluded_chat_ids: list[int] = Field(
        default_factory=list, description="Explicitly excluded chat ids"
    )
    include_contacts: bool = Field(default=False, description="Includes contacts")
    include_non_contacts: bool = Field(
        default=False, description="Includes non-contacts"
    )
    include_groups: bool = Field(default=False, description="Includes groups")
    include_channels: bool = Field(default=False, description="Includes channels")
    include_bots: bool = Field(default=False, description="Includes bots")
    exclude_muted: bool = Field(default=False, description="Excludes muted chats")
    exclude_read: bool = Field(default=False, description="Excludes read chats")
    exclude_archived: bool = Field(default=False, description="Excludes archived chats")

    @property
    def explicit_count(self) -> int:
        """Return number of explicit chats in this folder."""
        return len(set(self.explicit_chat_ids))


class PollVoterInfo(BaseModel):
    """One voter of a public (non-anonymous) poll option."""

    user_id: int
    name: Optional[str] = None
    username: Optional[str] = None
    date: Optional[datetime] = None


class PollOptionInfo(BaseModel):
    """One poll answer and its results at download time."""

    persistent_id: str
    text: Optional[str] = None
    voter_count: Optional[int] = None
    vote_percentage: Optional[int] = None
    voters: list[PollVoterInfo] = Field(
        default_factory=list, description="Voters of public polls, empty if anonymous"
    )


class PollInfo(BaseModel):
    """Poll contents and results returned by Telegram."""

    id: str
    question: Optional[str] = None
    description: Optional[str] = None
    options: list[PollOptionInfo] = Field(default_factory=list)
    total_voter_count: Optional[int] = None
    is_closed: bool = False
    is_anonymous: Optional[bool] = None
    type: Optional[str] = None
    allows_multiple_answers: Optional[bool] = None
    allows_revoting: Optional[bool] = None
    chosen_option_ids: list[int] = Field(default_factory=list)
    correct_option_ids: list[int] = Field(default_factory=list)
    explanation: Optional[str] = None
    open_period: Optional[int] = None
    close_date: Optional[datetime] = None


class ForumTopicInfo(BaseModel):
    """A topic of a forum supergroup."""

    id: int = Field(description="Topic ID; 1 is the General topic")
    title: Optional[str] = Field(default=None, description="Topic title")


class MessageInfo(BaseModel):
    """Information about a Telegram message."""

    id: int = Field(description="Message ID")
    chat_id: int = Field(description="Chat ID where message was sent")
    from_user_id: Optional[int] = Field(default=None, description="Sender user ID")
    from_user_name: Optional[str] = Field(
        default=None, description="Sender full display name"
    )
    from_user_username: Optional[str] = Field(
        default=None, description="Sender username without @"
    )
    sender_chat_id: Optional[int] = Field(
        default=None,
        description="Sender chat/channel ID when sent on behalf of a chat",
    )
    sender_chat_title: Optional[str] = Field(
        default=None, description="Sender chat/channel title"
    )
    sender_chat_username: Optional[str] = Field(
        default=None, description="Sender chat/channel username without @"
    )
    author_signature: Optional[str] = Field(
        default=None, description="Post author signature or custom admin title"
    )
    text: Optional[str] = Field(default=None, description="Message text")
    date: datetime = Field(description="Message timestamp")
    reply_to_message_id: Optional[int] = Field(
        default=None, description="ID of replied message"
    )
    media_type: Optional[str] = Field(
        default=None, description="Type of media (photo, video, document, etc.)"
    )
    media_file_id: Optional[str] = Field(
        default=None, description="Telegram media file id"
    )
    media_file_name: Optional[str] = Field(
        default=None, description="Original media file name from Telegram"
    )
    media_file_size: Optional[int] = Field(
        default=None, description="Media file size in bytes when reported by Telegram"
    )
    downloaded_media_path: Optional[Path] = Field(
        default=None, description="Local downloaded media path"
    )
    poll: Optional[PollInfo] = Field(
        default=None, description="Poll contents and results"
    )
    topic_id: Optional[int] = Field(
        default=None, description="Forum topic ID; 1 is the General topic"
    )
    topic_title: Optional[str] = Field(default=None, description="Forum topic title")

    @property
    def author_display_name(self) -> Optional[str]:
        """Return the best human-readable author label, if known."""
        if self.from_user_name:
            return self.from_user_name
        if self.from_user_username:
            return f"@{self.from_user_username}"
        if self.sender_chat_title:
            return self.sender_chat_title
        if self.sender_chat_username:
            return f"@{self.sender_chat_username}"
        return self.author_signature

    def get_message_link(self, chat_username: Optional[str] = None) -> Optional[str]:
        """Generate link to the message."""
        if chat_username:
            return f"https://t.me/{chat_username}/{self.id}"
        # For private chats or chats without username, we can't generate public links
        return None


class MentionInfo(BaseModel):
    """Information about a user mention in a chat."""

    message: MessageInfo = Field(description="Message containing the mention")
    chat: ChatInfo = Field(description="Chat where mention occurred")
    mentioned_user: UserInfo = Field(description="User who was mentioned")
    mention_text: str = Field(description="Exact mention text from message")
    context_before: str = Field(
        default="", description="Text before mention for context"
    )
    context_after: str = Field(default="", description="Text after mention for context")

    @property
    def message_link(self) -> Optional[str]:
        """Get link to the message with mention."""
        return self.message.get_message_link(self.chat.username)

    @property
    def context_summary(self) -> str:
        """Get summary of mention context."""
        max_context_len = 50
        before = (
            f"...{self.context_before[-max_context_len:]}"
            if len(self.context_before) > max_context_len
            else self.context_before
        )
        after = (
            f"{self.context_after[:max_context_len]}..."
            if len(self.context_after) > max_context_len
            else self.context_after
        )
        return f"{before}[{self.mention_text}]{after}".strip()
