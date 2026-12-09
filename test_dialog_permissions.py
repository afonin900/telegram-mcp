import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import MemorySession

os.environ.setdefault("TELEGRAM_API_ID", "12345")
os.environ.setdefault("TELEGRAM_API_HASH", "dummy_hash")

import main


def channel(**flags):
    return types.Channel(42, "Test channel", types.ChatPhotoEmpty(), None, access_hash=7, **flags)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"broadcast": True}, "no"),
        ({"broadcast": True, "creator": True}, "admin_only"),
        ({"broadcast": True, "admin_rights": types.ChatAdminRights(delete_messages=True)}, "no"),
        (
            {"broadcast": True, "admin_rights": types.ChatAdminRights(post_messages=True)},
            "admin_only",
        ),
        ({"megagroup": True}, "yes"),
        ({"megagroup": True, "left": True, "has_link": True}, "yes"),
        ({"megagroup": True, "left": True, "has_link": True, "join_to_send": True}, "no"),
        ({"megagroup": True, "gigagroup": True}, "no"),
        ({"megagroup": True, "gigagroup": True, "creator": True}, "admin_only"),
        ({"default_banned_rights": types.ChatBannedRights(None, send_plain=True)}, "no"),
        (
            {
                "default_banned_rights": types.ChatBannedRights(None, send_messages=True),
                "admin_rights": types.ChatAdminRights(delete_messages=True),
            },
            "admin_only",
        ),
        (
            {
                "banned_rights": types.ChatBannedRights(
                    datetime.fromtimestamp(0, timezone.utc), send_plain=True
                )
            },
            "no",
        ),
        (
            {
                "banned_rights": types.ChatBannedRights(
                    datetime.fromtimestamp(50, timezone.utc), send_plain=True
                )
            },
            "yes",
        ),
    ],
)
def test_channel_posting_permissions(flags, expected):
    assert main._dialog_can_send(channel(**flags), now=100) == expected


@pytest.mark.asyncio
async def test_mcp_lists_all_chat_types_and_only_reads_enabled_slow_mode(monkeypatch):
    group = types.Chat(
        17,
        "Test group",
        types.ChatPhotoEmpty(),
        10,
        None,
        1,
        default_banned_rights=types.ChatBannedRights(None, send_messages=True),
    )
    supergroup = channel(megagroup=True, slowmode_enabled=True)
    broadcast = channel(broadcast=True, admin_rights=types.ChatAdminRights(post_messages=True))
    broadcast.id = 43
    forbidden = types.ChannelForbidden(44, 8, "Hidden channel", broadcast=True)
    entities = [group, supergroup, broadcast, forbidden, types.User(1, access_hash=9)]
    dialogs = [
        SimpleNamespace(
            entity=entity, id=utils.get_peer_id(entity), input_entity=utils.get_input_peer(entity)
        )
        for entity in entities
    ]

    class ReadOnlyClient:
        get_dialogs = AsyncMock(return_value=dialogs)
        read_channel = AsyncMock(
            return_value=SimpleNamespace(full_chat=SimpleNamespace(slowmode_seconds=30))
        )

        async def __call__(self, request):
            assert isinstance(request, functions.channels.GetFullChannelRequest)
            assert request.channel.channel_id == supergroup.id
            return await self.read_channel(request)

    client = ReadOnlyClient()
    monkeypatch.setattr(main, "client", client)
    tools = {tool.name: tool for tool in await main.mcp.list_tools()}
    assert tools["get_dialog_permissions"].annotations.readOnlyHint is True

    _, structured = await main.mcp.call_tool("get_dialog_permissions", {})
    assert [
        (row["id"], row["type"], row["can_send"], row["slowmode_seconds"])
        for row in structured["result"]
    ] == [
        (utils.get_peer_id(group), "Group (Basic)", "no", 0),
        (utils.get_peer_id(supergroup), "Supergroup", "yes", 30),
        (utils.get_peer_id(broadcast), "Channel", "admin_only", 0),
        (utils.get_peer_id(forbidden), "Channel", "no", None),
    ]
    assert structured["result"][0]["title"] == group.title
    assert structured["result"][0]["default_banned_rights"] == {"send_messages": True}
    assert structured["result"][2]["admin_rights"]["post_messages"] is True
    assert structured["result"][3]["default_banned_rights"] is None
    client.get_dialogs.assert_awaited_once_with()
    client.read_channel.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wait_error",
    [errors.FloodWaitError, TimeoutError, None],
    ids=["flood-wait", "rpc-timeout", "wait-for-timeout"],
)
async def test_mcp_keeps_all_rights_when_slow_mode_reads_stop(monkeypatch, wait_error):
    dialogs = []
    for index in range(151):
        entity = channel(megagroup=True, slowmode_enabled=index < 150)
        entity.id += index
        dialogs.append(
            SimpleNamespace(
                entity=entity,
                id=utils.get_peer_id(entity),
                input_entity=utils.get_input_peer(entity),
            )
        )

    class RateLimitedClient:
        get_dialogs = AsyncMock(return_value=dialogs)
        calls = 0

        async def __call__(self, request):
            assert isinstance(request, functions.channels.GetFullChannelRequest)
            self.calls += 1
            if self.calls == 149:
                if wait_error is errors.FloodWaitError:
                    raise wait_error(request=request, capture=120)
                if wait_error is not None:
                    raise wait_error()
                await asyncio.sleep(6)
            return SimpleNamespace(full_chat=SimpleNamespace(slowmode_seconds=30))

    client = RateLimitedClient()
    monkeypatch.setattr(main, "client", client)
    _, structured = await main.mcp.call_tool("get_dialog_permissions", {})
    rows = structured["result"]
    assert [row["id"] for row in rows] == [dialog.id for dialog in dialogs]
    assert all(row["can_send"] == "yes" for row in rows)
    assert [row["slowmode_seconds"] for row in rows] == [30] * 148 + [None, None, 0]
    assert client.calls == 149


@pytest.mark.asyncio
async def test_native_telethon_dialog_building_rejects_min_channels_before_tool_loop(monkeypatch):
    incomplete = channel(megagroup=True, min=True)
    bare_dialog = types.Dialog(
        peer=types.PeerChannel(incomplete.id),
        top_message=0,
        read_inbox_max_id=0,
        read_outbox_max_id=0,
        unread_count=0,
        unread_mentions_count=0,
        unread_reactions_count=0,
        notify_settings=types.PeerNotifySettings(),
    )
    requests = []

    class LocalClient(TelegramClient):
        async def __call__(self, request):
            requests.append(request)
            return types.messages.Dialogs(
                dialogs=[bare_dialog], messages=[], chats=[incomplete], users=[]
            )

    client = LocalClient(MemorySession(), 12345, "dummy_hash")
    monkeypatch.setattr(main, "client", client)
    with pytest.raises(TypeError, match="Channel without access_hash or min info"):
        await main.get_dialog_permissions()
    assert len(requests) == 1
    assert isinstance(requests[0], functions.messages.GetDialogsRequest)
