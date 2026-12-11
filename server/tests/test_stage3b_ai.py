"""Phase 13 Stage 3b (Command Reliability Hotfix): the live failure on a Manuscript-first story, replayed against the
gateway. An Event's title given as "name" and its place given by name survive the guard (the "(empty)" title); a
conversational reply with quoted titles or scene beats is never mistaken for ghostwritten prose, while real
ghostwriting is still refused outside ``prose_edit``; passages say which chapter and scene they are, by position;
and the command rules are Branch's, word for word."""

from __future__ import annotations

import re
from typing import Any

from app.ai import contract, prompts
from app.ai.guard import REFUSAL, Dropped, guard_commands, looks_like_prose
from app.ai.upstream import Cassette
from tests.ai_helpers import S1, S1_PROSE, ai, story, synced_indexed
from tests.test_stage3_ai import PROSE_DUMP, _with, cmd, reply

# --- the prose guard: conversation is not prose (Stage 3b false positives) -------------------------------------

# Turn 2 of the live failure: a rename, with quoted titles and the scene's beats, addressed to the writer
RENAME_REPLY = (
    'Got it. I\'ll keep the black sedan inside the event rather than making it its own entry, and I\'ll call the '
    'event "Odd Things 1" instead of "The bird event". In your Chapter 1 scene, Sean noticed the bird while he '
    'mopped the floor, and he watched the sedan idle outside with its lights off, so both beats stay together '
    'under one title.\n\n'
    'The event\'s description still says "a small brown bird on the sill" and "a black sedan idles outside", '
    'which matches what you wrote. If you later want the sedan split out, I can add it as a second event on the '
    'Timeline and link both to the scene.\n\n'
    'For now "Odd Things 1" is a working label, and you can rename it from the Timeline whenever you like.'
)
# Turn 3: "Just a working label for now." The model summarizes the scene's beats, in paragraphs, without a question
LABEL_REPLY = (
    "Understood: Odd Things 1 is only a working label for now, and the event keeps it until you choose another.\n\n"
    "In the scene, Sean mopped the floor of the diner while the radio hummed. He noticed the bird first, then he "
    "turned and he looked past it to the street, where the sedan waited. Those are the beats the event records.\n\n"
    "Nothing in your chapter changes: the event lives on your Timeline, separate from the manuscript, and the "
    "title is just how you find it there later. When you settle on a better name, tell me and I will change the "
    "event's title for you, or rename it yourself from the Timeline, whichever is easier for you."
)
QUOTED_TITLES = (
    'Here are the names in play: "Odd Things 1", "The bird at the window", "The diner", "The black sedan", '
    '"Sean", "Ray". ' + "They all come from the scene as you wrote it, and none of them is a new record yet. " * 8
)
# Real ghostwriting: dialogue with speech tags, and narrative paragraphs with no talk about the story
DIALOGUE_DUMP = (
    "“You came back,” she said, not looking up from the counter.\n\n"
    "“I never left,” he answered. The rain ran down the glass behind him and the neon buzzed over the door, "
    "pink and tired, the way it had every night since the mill closed.\n\n"
    "“Then you were somewhere else,” she said. He did not answer. He pulled out the stool and sat, and for a long time "
    "the only sound was the coffee machine ticking as it cooled, and the radio, low, playing something old.\n\n"
    "“I was at the river,” he said at last. “Watching the water go under the bridge, the same as always.” She poured him a cup and slid it across the "
    "counter, and the steam rose between them like a curtain neither of them wanted to pull aside."
)
NARRATIVE_DUMP = "\n\n".join(
    f"Sean mopped the floor until the tiles shone. He turned off the radio and listened to the hum of the "
    f"freezer. She walked in at midnight, shaking rain from her coat {i}, and they stood there without a word "
    f"while the streetlight flickered over the empty lot outside."
    for i in range(4)
)


def test_conversation_with_quoted_titles_or_scene_beats_is_not_prose():
    for msg in (RENAME_REPLY, LABEL_REPLY, QUOTED_TITLES):
        assert len(msg) >= 600, len(msg)
        assert not looks_like_prose(msg), msg[:60]


def test_real_ghostwriting_is_still_prose():
    for msg in (PROSE_DUMP, DIALOGUE_DUMP, NARRATIVE_DUMP):
        assert len(msg) >= 600, len(msg)
        assert looks_like_prose(msg), msg[:60]


# --- commands: near-miss field names and places by name ----------------------------------------------------------


def test_event_title_given_as_name_and_its_place_by_name_survive_the_guard():
    d = Dropped()
    got = guard_commands([
        cmd("create_event", fields=[{"field": "name", "value": "The bird at the window", "values": None},
                                    {"field": "place", "value": "The diner", "values": None},
                                    {"field": "description", "value": "A black sedan idles outside.", "values": None}]),
        # Both given: the real field name wins, as in Branch
        cmd("create_event", fields=[{"field": "name", "value": "Alias", "values": None},
                                    {"field": "title", "value": "Real", "values": None},
                                    {"field": "location", "value": "Lot", "values": None}]),
        cmd("create_location", fields=[{"field": "title", "value": "The diner", "values": None},
                                       {"field": "world", "value": "Rust Belt", "values": None}]),
    ], None, d)
    assert got[0]["fields"] == [
        {"field": "title", "value": "The bird at the window", "values": None},
        {"field": "location", "value": "The diner", "values": None},
        {"field": "description", "value": "A black sedan idles outside.", "values": None},
    ]
    assert [f["field"] for f in got[1]["fields"]] == ["title", "location"] and got[1]["fields"][0]["value"] == "Real"
    assert got[2]["fields"] == [{"field": "name", "value": "The diner", "values": None},
                                {"field": "world", "value": "Rust Belt", "values": None}]
    assert d.total() == 0
    assert contract.contract()["command_extra_fields"] == {"event": ["location"], "location": ["world"]}


def test_command_rules_are_branchs_word_for_word():
    assert prompts.COMMAND_RULES_3B == contract.contract()["command_rules"]
    assert prompts.TASKS["ask"].endswith(prompts.COMMAND_RULES_3B)
    assert "Never ask the writer for an id, a bracketed id" in prompts.COMMAND_RULES_3B


# --- the gateway, end to end ---------------------------------------------------------------------------------------


async def test_manuscript_first_command_turns_pass_the_gateway(client, desktop_http, ctx):
    """Turn 1 keeps the title and the place; the passage says it is Chapter 1 · Scene 1; Turn 2's rename reply
    (quoted titles) is shown as written, and the writer's thread (with what Branch really did) reaches the model."""
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    turn1 = Cassette("t1", {"contains": ["CASSETTE turn one"]}, {"content": reply(
        message="I added the event, with its place.",
        commands=[cmd("create_event", fields=[{"field": "name", "value": "The bird at the window", "values": None},
                                              {"field": "location", "value": "The diner", "values": None}])])})
    r = await _with(ctx, turn1, lambda: ai(sc)("POST", "/assist", json={
        "feature": "ask", "intent": "ask", "project_id": sc.project_id, "anchor": {"scene_ids": [S1]},
        "writer_input": "CASSETTE turn one: look at chapter 1 and create an event"}))
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["commands"][0]["fields"] == [{"field": "title", "value": "The bird at the window", "values": None},
                                            {"field": "location", "value": "The diner", "values": None}]
    sent = ctx.llm.calls[-1]["messages"]
    assert re.search(rf"PASSAGE \[manuscript_scene:{S1}\] Chapter 1: “[^”]+” · Scene 1: “Crossing”", sent[1]["content"])
    assert prompts.COMMAND_RULES_3B in sent[1]["content"]

    turn2 = Cassette("t2", {"contains": ["CASSETTE turn two"]}, {"content": reply(message=RENAME_REPLY)})
    r = await _with(ctx, turn2, lambda: ai(sc)("POST", "/assist", json={
        "feature": "ask", "intent": "ask", "project_id": sc.project_id,
        "writer_input": "CASSETTE turn two: let's call it Odd Things 1",
        "thread_turns": [
            {"role": "writer", "text": "Look at chapter 1: create an event"},
            {"role": "assistant", "text": "I added the event.\n(What Branch actually did: Added Event · The bird at "
                                          "the window — Event “The bird at the window” [event:ev_1].)"},
        ]}))
    assert r.status_code == 200, r.text
    assert r.json()["result"]["message"] == RENAME_REPLY
    assert r.json()["dropped"]["prose"] == 0
    assert "(What Branch actually did: Added Event · The bird at the window" in ctx.llm.calls[-1]["messages"][1]["content"]


async def test_ghostwriting_is_still_refused_outside_prose_edit(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story({S1: S1_PROSE}))
    for i, dump in enumerate((DIALOGUE_DUMP, NARRATIVE_DUMP)):
        c = Cassette(f"g{i}", {"contains": [f"CASSETTE ghost {i}"]}, {"content": reply(message=dump)})
        r = await _with(ctx, c, lambda i=i: ai(sc)("POST", "/assist", json={
            "feature": "ask", "intent": "ask", "project_id": sc.project_id, "writer_input": f"CASSETTE ghost {i}"}))
        body: dict[str, Any] = r.json()
        assert body["result"]["message"] == REFUSAL and body["dropped"]["prose"] == 1
