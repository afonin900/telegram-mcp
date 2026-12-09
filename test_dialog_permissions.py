import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types, utils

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
