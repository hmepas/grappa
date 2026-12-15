"""JSON cache storage for chats and messages."""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from pydantic import BaseModel, Field, ValidationError

from grappa.config import get_settings
from grappa.data.models import ChatInfo, FolderInfo, MessageInfo

CACHE_VERSION = "1"


class CacheMetadata(BaseModel):
    """Metadata for local cache."""

    version: str = Field(default=CACHE_VERSION)
    last_chats_sync: Optional[datetime] = None
    total_chats: int = 0
    me_id: Optional[int] = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CacheStorage:
    """Simple JSON-file based cache storage.

    Keeps cache human-readable and portable. Corrupted files gracefully degrade to
    empty data instead of breaking the application.
    """

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        """Initialize storage under configured or provided data directory."""
        self.data_dir = data_dir or get_settings().app.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.messages_dir.mkdir(parents=True, exist_ok=True)

    @property
    def chats_file(self) -> Path:
        """Return path to chats cache file."""
        return self.data_dir / "chats_cache.json"

    @property
    def metadata_file(self) -> Path:
        """Return path to cache metadata file."""
        return self.data_dir / "cache_metadata.json"

    @property
    def folders_file(self) -> Path:
        """Return path to folders cache file."""
        return self.data_dir / "folders_cache.json"

    @property
    def messages_dir(self) -> Path:
        """Return directory containing per-chat message caches."""
        return self.data_dir / "messages"

    def messages_file(self, chat_id: int) -> Path:
        """Return path to one chat message cache file."""
        return self.messages_dir / f"{chat_id}.json"

    async def save_chats(
        self, chats: List[ChatInfo], me_id: Optional[int] = None
    ) -> None:
        """Persist chats cache; keep known me_id when not provided."""
        payload = [chat.model_dump(mode="json") for chat in chats]
        self._write_json(self.chats_file, payload)
        if me_id is None:
            me_id = (await self.load_metadata()).me_id
        await self.save_metadata(
            CacheMetadata(
                last_chats_sync=datetime.now(timezone.utc),
                total_chats=len(chats),
                me_id=me_id,
            )
        )

    async def load_chats(self) -> List[ChatInfo]:
        """Load cached chats."""
        raw = self._read_json(self.chats_file, default=[])
        chats: List[ChatInfo] = []
        if not isinstance(raw, list):
            return chats
        for item in raw:
            try:
                chats.append(ChatInfo.model_validate(item))
            except ValidationError:
                continue
        return chats

    async def save_folders(self, folders: List[FolderInfo]) -> None:
        """Persist folders cache."""
        payload = [folder.model_dump(mode="json") for folder in folders]
        self._write_json(self.folders_file, payload)

    async def load_folders(self) -> List[FolderInfo]:
        """Load cached folders."""
        raw = self._read_json(self.folders_file, default=[])
        folders: List[FolderInfo] = []
        if not isinstance(raw, list):
            return folders
        for item in raw:
            try:
                folders.append(FolderInfo.model_validate(item))
            except ValidationError:
                continue
        return folders

    async def save_messages(
        self, chat_id: int, messages: List[MessageInfo], keep_last: Optional[int] = None
    ) -> None:
        """Merge and persist messages for a chat, keeping the newest `keep_last`."""
        existing = {m.id: m for m in await self.load_messages(chat_id)}
        for message in messages:
            cached = existing.get(message.id)
            if (
                cached
                and cached.downloaded_media_path
                and not message.downloaded_media_path
            ):
                message = message.model_copy(
                    update={"downloaded_media_path": cached.downloaded_media_path}
                )
            existing[message.id] = message
        ordered = sorted(existing.values(), key=lambda m: (m.date, m.id))
        if keep_last is not None:
            ordered = ordered[-keep_last:] if keep_last > 0 else []
        payload = [message.model_dump(mode="json") for message in ordered]
        self._write_json(self.messages_file(chat_id), payload)

    async def delete_messages(self, chat_id: int, message_ids: List[int]) -> None:
        """Drop messages from a chat cache, if the chat is cached."""
        if not self.messages_file(chat_id).exists():
            return
        removed = set(message_ids)
        existing = await self.load_messages(chat_id)
        kept = [m for m in existing if m.id not in removed]
        if len(kept) == len(existing):
            return
        payload = [message.model_dump(mode="json") for message in kept]
        self._write_json(self.messages_file(chat_id), payload)

    async def load_messages(self, chat_id: int) -> List[MessageInfo]:
        """Load cached messages for a chat."""
        raw = self._read_json(self.messages_file(chat_id), default=[])
        messages: List[MessageInfo] = []
        if not isinstance(raw, list):
            return messages
        for item in raw:
            try:
                messages.append(MessageInfo.model_validate(item))
            except ValidationError:
                continue
        return messages

    async def save_metadata(self, metadata: CacheMetadata) -> None:
        """Persist cache metadata."""
        self._write_json(self.metadata_file, metadata.model_dump(mode="json"))

    async def load_metadata(self) -> CacheMetadata:
        """Load cache metadata."""
        raw = self._read_json(self.metadata_file, default={})
        if not isinstance(raw, dict):
            return CacheMetadata()
        try:
            return CacheMetadata.model_validate(raw)
        except ValidationError:
            return CacheMetadata()

    def _read_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return default

    def _write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp_path.replace(path)
