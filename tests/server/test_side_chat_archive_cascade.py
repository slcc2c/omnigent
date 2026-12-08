"""Integration tests for cascading archive from parent session to child side-chats."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from omnigent.server.routes import sessions as _sessions_facade
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_archive_stop_grace() -> object:
    with patch.object(_sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
        yield


async def test_archiving_parent_cascades_to_side_chats_only_and_keeps_them_archived_on_unarchive(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)

    parent = await create_test_session(client, name="parent-session")
    parent_id = parent["id"]

    side_chat_1 = store.create_conversation(
        agent_id=parent["agent_id"],
        title="side-chat-1",
        side_chat_parent_id=parent_id,
    )
    side_chat_2 = store.create_conversation(
        agent_id=parent["agent_id"],
        title="side-chat-2",
        side_chat_parent_id=parent_id,
    )
    sub_agent = store.create_conversation(
        agent_id=parent["agent_id"],
        title="sub-agent-child",
        parent_conversation_id=parent_id,
    )

    resp = await client.patch(f"/v1/sessions/{parent_id}", json={"archived": True})
    assert resp.status_code == 200
    assert resp.json()["archived"] is True

    sc1 = store.get_conversation(side_chat_1.id)
    sc2 = store.get_conversation(side_chat_2.id)
    sub = store.get_conversation(sub_agent.id)
    assert sc1 is not None and sc1.archived is True
    assert sc2 is not None and sc2.archived is True
    # Sub-agents linked via parent_conversation_id are not auto-archived with side-chats.
    assert sub is not None and sub.archived is False

    # Unarchiving the parent leaves cascade-archived side-chats archived.
    unarchive = await client.patch(f"/v1/sessions/{parent_id}", json={"archived": False})
    assert unarchive.status_code == 200
    assert unarchive.json()["archived"] is False

    sc1_after = store.get_conversation(side_chat_1.id)
    sc2_after = store.get_conversation(side_chat_2.id)
    assert sc1_after is not None and sc1_after.archived is True
    assert sc2_after is not None and sc2_after.archived is True
