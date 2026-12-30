"""Phase 16 Stage B: a chat whose reply will be read aloud (Speak Replies, Live Co-Writer) sends ``spoken``; the model
is then asked to write for the ear, last in its system prompt. Optional, so an installed Branch that knows nothing of it
gets the same prompt as before."""

from __future__ import annotations

from app.ai import contract
from app.ai.upstream import Cassette
from tests.ai_helpers import S1, S1_PROSE, ai, story, synced_indexed
from tests.test_stage3_ai import _with
from tests.test_writers_room import desk_body, desk_cassette


async def test_a_spoken_ask_ends_with_the_spoken_note_and_a_silent_one_never_has_it(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    c = Cassette("spoken-ask", {"specialist": "chat"}, {"message": "Hello."})
    body = {"project_id": sc.project_id, "messages": [{"role": "user", "content": "Hello"}]}
    systems = []
    for extra in ({}, {"spoken": False}, {"spoken": True}):
        r = await _with(ctx, c, lambda extra=extra: ai(sc)("POST", "/chat", json={**body, **extra}))
        assert r.status_code == 200, r.text
        systems.append(ctx.llm.calls[-1]["messages"][0]["content"])
    plain, silent, aloud = systems
    assert plain == silent and contract.spoken_system() not in plain
    assert aloud == plain + "\n\n" + contract.spoken_system()
    assert plain.startswith(contract.persona())


async def test_the_lead_speaks_too(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    c = desk_cassette("spoken-desk", {"message": "Two ways in."})
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json=desk_body(sc.project_id, "Options?", spoken=True)))
    assert r.status_code == 200, r.text
    system = ctx.llm.calls[-1]["messages"][0]["content"]
    assert system.startswith(contract.lead_persona()) and system.endswith(contract.spoken_system())
