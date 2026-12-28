"""Messages sent while the agent works: queued, read by the live turn, or withdrawn to edit.

Real app, real kernel, real ``history.db``; only the LLM follows a script.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.channels.gateway.delivery import ProactiveDelivery
from inaki.channels.gateway.files import File
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.service import SessionService
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.channel_port import OutboundIntermediateSink
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.message import Message, MessageDelivery, Role
from tests.channels.gateway.factory import Env, build
from tests.conftest import FakeIdentityGate


class Llm:
    """Answers ``reply <n>``. ``gate`` holds the first call open; ``during`` runs inside a call."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.gate.set()
        self.seen: list[list[tuple[str, str]]] = []
        self.during: dict[int, Callable[[], Awaitable[None]]] = {}

    async def complete(self, messages: list[Message], *_: Any, **__: Any) -> LLMResponse:
        self.seen.append([(m.role.value, m.content) for m in messages])
        call = len(self.seen)
        self.started.set()
        if call == 1:
            await self.gate.wait()
        if call in self.during:
            await self.during[call]()
        return LLMResponse.of_text(f"reply {call}")

    def users(self, call: int) -> list[str]:
        return [c for r, c in self.seen[call - 1] if r == "user"]


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate, delete_wait=0.3) as e:
        yield e


@pytest.fixture
def llm(
    env: Env,
    agent_config: Any,
    mock_llm: Any,
    mock_memory: Any,
    mock_embedder: Any,
    mock_skills: Any,
    mock_tools: Any,
) -> Llm:
    script = Llm()
    mock_llm.complete = AsyncMock(side_effect=script.complete)
    agent_config.id = "dev"
    env.app.state.turns._agents["dev"].run_agent = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=env.history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
        scope_registry=env.registry,
    )
    return script


async def _send(e: Env, sid: str, text: str, cmid: str | None = None) -> dict[str, Any]:
    r = await e.http.post(
        f"/v1/sessions/{sid}/messages",
        json={"texto": text, **({"client_message_id": cmid} if cmid else {})},
        headers=e.headers,
    )
    assert r.status_code == 202, r.text
    return dict(r.json())


async def _withdraw(e: Env, sid: str, *ids: str, headers: Any = None) -> httpx.Response:
    return await e.http.post(
        f"/v1/sessions/{sid}/messages/withdraw",
        json={"client_message_ids": list(ids)},
        headers=headers or e.headers,
    )


async def _page(e: Env, sid: str) -> list[dict[str, Any]]:
    r = await e.http.get(f"/v1/sessions/{sid}/messages", headers=e.headers)
    return list(reversed(r.json()["mensajes"]))


def _of(e: Env, kind: str) -> list[dict[str, Any]]:
    return [p for k, p in e.events if k == kind]


async def _busy(e: Env, llm: Llm) -> str:
    """A session whose agent is working on ``one``."""
    llm.gate = asyncio.Event()
    sid = await e.create_session()
    await _send(e, sid, "one", "c-one")
    await asyncio.wait_for(llm.started.wait(), 2)
    return sid


async def _settle() -> None:
    await asyncio.sleep(0.05)


# --- received, then read -------------------------------------------------------------


async def test_a_queued_message_says_so_until_the_agent_reads_it(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    sent = await _send(env, sid, "two", "c-two")
    await _settle()

    assert sent["estado"] == "encolado"
    assert [m.get("entrega") for m in await _page(env, sid)] == [None, "encolado"]
    assert _of(env, "message.created")[-1]["message"]["entrega"] == "encolado"
    assert _of(env, "messages.taken") == []

    llm.gate.set()
    await env.wait_for()

    assert _of(env, "messages.taken") == [
        {"session_id": sid, "ids": [sent["mensaje_id"]], "client_message_ids": ["c-two"]}
    ]
    assert all("entrega" not in m for m in await _page(env, sid))
    assert llm.users(2) == ["one", "two"]
    stored = [e.kind for e in await env.app.state.sessions.events_since("marta", 0)]
    assert "messages.taken" in stored


async def test_the_read_notice_never_goes_out_before_the_message_is_announced(
    env: Env, llm: Llm
) -> None:
    sid = await _busy(env, llm)
    turns = env.app.state.turns
    announce = turns._user_message

    async def slow(*args: Any, **kw: Any) -> None:
        llm.gate.set()  # the live turn drains while the message is still being announced
        await asyncio.sleep(0.05)
        await announce(*args, **kw)

    turns._user_message = slow
    await _send(env, sid, "two", "c-two")
    await env.wait_for()

    kinds = env.kinds()
    created = max(
        i
        for i, (k, p) in enumerate(env.events)
        if k == "message.created" and p["message"]["content"] == "two"
    )
    assert created < kinds.index("messages.taken")


async def test_a_deposited_file_is_read_by_the_next_turn(env: Env, llm: Llm) -> None:
    sid = await env.create_session()
    r = await env.http.post(
        f"/v1/sessions/{sid}/messages",
        files=[("files", ("notes.txt", b"hello", "text/plain"))],
        headers=env.headers,
    )
    assert r.json()["estado"] == "depositado"
    assert [m.get("entrega") for m in await _page(env, sid)] == ["depositado"]
    (row,) = [m["id"] for m in await _page(env, sid)]

    await _send(env, sid, "look")
    await env.wait_for()

    assert _of(env, "messages.taken") == [
        {"session_id": sid, "ids": [row], "client_message_ids": []}
    ]
    assert all("entrega" not in m for m in await _page(env, sid))


async def test_a_resend_says_whether_the_message_still_waits(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    await _send(env, sid, "two", "c-two")
    again = await _send(env, sid, "two", "c-two")
    assert (again["estado"], again["entrega"]) == ("duplicado", "encolado")
    llm.gate.set()
    await env.wait_for()
    later = await _send(env, sid, "two", "c-two")
    assert later["estado"] == "duplicado" and "entrega" not in later


async def test_a_background_turn_that_reads_the_queue_says_so_too(
    env: Env, fake_identity_gate: FakeIdentityGate
) -> None:
    sid = await env.create_session()
    state = env.app.state
    delivery = ProactiveDelivery(
        sessions=state.sessions,
        service=SessionService(state.sessions, state.hub),
        hub=state.hub,
        store=state.store,
        identity_gate=fake_identity_gate,
        agents=state.turns._agents,
    )
    outbound = GatewayChannelOutbound(lambda: delivery, env.history, "dev")
    await OutboundIntermediateSink(outbound, f"marta/{sid}").messages_taken(
        [
            Message(
                role=Role.USER,
                content="q",
                row_id=7,
                client_message_id="c",
                delivery=MessageDelivery.QUEUED,
            )
        ]
    )
    assert _of(env, "messages.taken") == [
        {"session_id": sid, "ids": [7], "client_message_ids": ["c"]}
    ]


# --- withdraw ------------------------------------------------------------------------


async def test_withdrawn_messages_never_reach_the_agent(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    two = await _send(env, sid, "two", "c-two")
    three = await _send(env, sid, "three", "c-three")

    r = await _withdraw(env, sid, "c-two", "c-three")

    assert (r.status_code, r.json()) == (200, {"retirados": ["c-two", "c-three"]})
    assert _of(env, "messages.withdrawn") == [
        {
            "session_id": sid,
            "ids": [two["mensaje_id"], three["mensaje_id"]],
            "client_message_ids": ["c-two", "c-three"],
        }
    ]
    assert [m["content"] for m in await _page(env, sid)] == ["one"]
    llm.gate.set()
    await env.wait_for()
    assert len(llm.seen) == 1 and llm.users(1) == ["one"]


async def test_the_edited_message_is_read_in_the_new_order(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    await _send(env, sid, "two", "c-two")
    await _send(env, sid, "three", "c-three")
    await _withdraw(env, sid, "c-two", "c-three")
    await _send(env, sid, "two, corrected", "c-two")
    await _send(env, sid, "three", "c-three")
    llm.gate.set()
    await env.wait_for()
    assert llm.users(2) == ["one", "two, corrected", "three"]


async def test_withdrawing_twice_is_safe_and_quiet(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    await _send(env, sid, "two", "c-two")
    await _withdraw(env, sid, "c-two")
    r = await _withdraw(env, sid, "c-two", "never-sent")
    assert (r.status_code, r.json()) == (200, {"retirados": ["c-two", "never-sent"]})
    assert len(_of(env, "messages.withdrawn")) == 1


async def test_a_message_the_agent_read_cannot_be_withdrawn(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    await _send(env, sid, "two", "c-two")
    r = await _withdraw(env, sid, "c-one", "c-two")
    assert (r.status_code, r.json()["error"]) == (409, "mensaje_entregado")
    assert [m["content"] for m in await _page(env, sid)] == ["one", "two"]
    assert _of(env, "messages.withdrawn") == []


async def test_withdraw_takes_the_files_and_the_stored_events_with_it(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    two = await _send(env, sid, "two", "c-two")
    await _settle()
    directory = env.workspace / "gateway"
    directory.mkdir(parents=True, exist_ok=True)
    path = (directory / "a.txt").resolve()
    path.write_text("a")
    await env.app.state.files.register(
        File(
            file_id="f1",
            user_id="marta",
            session_id=sid,
            agent_id="dev",
            path=str(path),
            name="a.txt",
            mime="text/plain",
            sha256="f1",
            size=1,
            created=datetime.now(timezone.utc),
            message_id=two["mensaje_id"],
        )
    )

    await _withdraw(env, sid, "c-two")

    assert not path.exists()
    assert await env.app.state.files.get("f1") is None
    created = [
        e.payload["message"]["content"]
        for e in await env.app.state.sessions.events_since("marta", 0)
        if e.kind == "message.created"
    ]
    assert created == ["one"]


async def test_withdraw_checks_the_owner_and_the_body(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    assert (await _withdraw(env, sid, "c-two", headers=env.headers_luis)).status_code == 404
    assert (await _withdraw(env, sid)).status_code == 422
    assert (await _withdraw(env, sid, "not valid!")).status_code == 422
    assert (await _withdraw(env, sid, *[f"c{i}" for i in range(101)])).status_code == 422


async def test_me_says_the_server_has_a_message_queue(env: Env) -> None:
    r = await env.http.get("/v1/me", headers=env.headers)
    assert "message_queue" in r.json()["capacidades"]


# --- a message that arrives as the turn ends --------------------------------------------


def _send_as_the_turn_ends(env: Env, sid: str) -> None:
    """Sends ``late`` after the last drain, right before the slot is released."""
    release = env.registry.mark_idle
    sent = False

    async def late(scope: tuple[str, str, str]) -> None:
        nonlocal sent
        if not sent:
            sent = True
            await _send(env, sid, "late", "c-late")
            await _settle()
        await release(scope)

    env.registry.mark_idle = late  # type: ignore[method-assign]


async def test_a_message_that_arrives_as_the_turn_ends_gets_its_own_answer(
    env: Env, llm: Llm
) -> None:
    sid = await env.create_session()
    _send_as_the_turn_ends(env, sid)
    await _send(env, sid, "one")
    await env.wait_for()

    assert len(llm.seen) == 2
    # It reads the previous answer before the late message.
    assert llm.seen[1][-2:] == [("assistant", "reply 1"), ("user", "late")]
    assert _of(env, "messages.taken")[0]["client_message_ids"] == ["c-late"]
    assert [p["message"]["content"] for p in _of(env, "message.created")][-1] == "reply 2"
    assert len(_of(env, "turn.started")) == len(_of(env, "turn.finished")) == 2
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))


async def test_it_is_also_answered_when_the_turn_failed(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    await _send(env, sid, "two", "c-two")

    async def fail() -> None:
        raise RuntimeError("provider down")

    llm.during[1] = fail
    llm.gate.set()
    await env.wait_for()

    assert len(_of(env, "turn.failed")) == 1
    assert "two" in llm.users(2)[-1]
    assert _of(env, "messages.taken")[0]["client_message_ids"] == ["c-two"]


async def test_it_is_also_answered_when_the_turn_was_stopped(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)
    _send_as_the_turn_ends(env, sid)
    await env.http.post(f"/v1/sessions/{sid}/cancel", headers=env.headers)
    llm.gate.set()
    await env.wait_for()
    assert "late" in llm.users(len(llm.seen))[-1]
    assert all("entrega" not in m for m in await _page(env, sid))


async def test_nothing_new_starts_while_the_server_shuts_down(env: Env, llm: Llm) -> None:
    sid = await _busy(env, llm)

    async def fail() -> None:
        raise RuntimeError("provider down")

    llm.during[1] = fail
    await _send(env, sid, "two", "c-two")
    asyncio.get_running_loop().call_later(0.05, llm.gate.set)
    await env.app.state.turns.drain(2.0)
    await _settle()
    assert len(llm.seen) == 1
    assert (await _page(env, sid))[-1]["entrega"] == "encolado"


async def test_a_turn_that_cannot_read_the_queue_is_not_repeated_for_ever(env: Env) -> None:
    # The fake ``run_agent`` never drains: what is queued stays queued.
    env.run_agent.wait = asyncio.Event()
    sid = await env.create_session()
    await env.send(sid, "one")
    await env.run_agent.has_started.wait()
    await env.send(sid, "two")
    env.run_agent.wait.set()
    await asyncio.wait_for(env.wait_for(), 2)
    assert len(_of(env, "turn.started")) == 2


async def test_a_message_left_by_a_restart_is_read_before_the_new_one(env: Env, llm: Llm) -> None:
    sid = await env.create_session()
    await _send(env, sid, "one")
    await env.wait_for()
    await env.app.state.turns._agents["dev"].history_store.append(
        "dev",
        Message(role=Role.USER, content="OLD", delivery=MessageDelivery.QUEUED),
        channel="gateway",
        chat_id=sid,
    )

    await _send(env, sid, "NEW")
    await env.wait_for()

    assert llm.seen[1] == [
        ("user", "one"),
        ("assistant", "reply 1"),
        ("user", "OLD"),
        ("user", "NEW"),
    ]
    assert "entrega" not in (await _page(env, sid))[-3]


async def test_a_follow_up_turn_that_fails_early_still_says_what_it_took(env: Env, llm: Llm) -> None:
    sid = await env.create_session()
    run_agent = env.app.state.turns._agents["dev"].run_agent
    original, calls = run_agent._read_digest, []

    def digest(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return original(*args, **kwargs)

    run_agent._read_digest = digest
    _send_as_the_turn_ends(env, sid)
    await _send(env, sid, "one")
    await env.wait_for()

    assert "entrega" not in (await _page(env, sid))[-1]
    assert len(_of(env, "messages.taken")) == 1
