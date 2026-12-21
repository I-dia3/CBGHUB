"""Phase 14 Stage 1B: Notebooks & Writing Clusters on /api/v1/ai/chat (Branch spec 4.14–4.16). The Lead's notebook
tools (list_pages, read_page, create_page, write_page, suggest_branches) come pinned from Branch's contract in
lead_tools: offered only to the Lead, only in the Desk, refused for Kanu and in a canvas. A Desk round offering one of
the two that write a page gets the canvas's output ceiling. Protection and Co-edit are Branch's: the platform only
forwards the calls. Notebook pages and desk/ bodies in a synced snapshot are never indexed, retrieved or logged."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.ai import contract
from tests.ai_helpers import S1, S1_PROSE, STORY, STORY_ID, ai, owner_rows, patch, story, synced_indexed
from tests.helpers import fixture_bytes
from tests.test_stage3_ai import _with
from tests.test_writers_room import PAGES, READS, desk_body, desk_cassette, tc, tools

SENTINEL = "PANGOLIN-SENTINEL-NOTEBOOK-7731"


def test_the_contract_pins_the_notebook_tools_for_the_lead_only():
    assert list(contract.lead_tools())[-len(PAGES):] == PAGES
    assert contract.page_draft_tools() == frozenset({"create_page", "write_page"})
    caps = contract.page_caps()
    assert caps["body_md"] == 30000 and caps["ops"] == 12 and caps["branches"] == 8 and caps["branch_text"] == 280
    for name in PAGES:
        assert name in contract.offered_tools("lead", "desk"), name
        assert name not in contract.offered_tools("lead", "canvas"), name
        for mode in ("ask", "canvas"):
            assert name not in contract.offered_tools("kanu", mode), (name, mode)
    # write_page takes the canvas's ops: the same shape Branch applies
    ops = contract.lead_tools()["write_page"]["function"]["parameters"]["properties"]["ops"]
    assert ops == contract.canvas_tools()[contract.canvas_tool()]["function"]["parameters"]["properties"]["ops"]


async def test_kanu_and_a_canvas_are_refused_the_notebook_tools(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)
    lead = contract.lead_tools()
    for name in PAGES:
        r = await call("POST", "/chat", json={"project_id": sc.project_id, "messages": [{"role": "user", "content": "Hi"}],
                                              "tools": [*tools("kanu", "ask"), lead[name]]})
        assert r.status_code == 400 and r.json()["code"] == "unsupported_request", name
    cv = {"draft_id": "draft_1", "title": "Mill", "text": "The wheel was still.", "brief": ""}
    r = await call("POST", "/chat", json={**desk_body(sc.project_id, "Hi", tools=[*tools("lead", "canvas"), lead["create_page"]]),
                                          "mode": "canvas", "canvas": cv})
    assert r.status_code == 400 and r.json()["code"] == "unsupported_request"


async def test_a_desk_round_offering_a_page_writer_gets_the_canvas_ceiling(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    call = ai(sc)
    for names, ceiling in (
        ([*READS, "list_pages", "read_page", "suggest_branches"], ctx.settings.cbg_ai_max_output_tokens),
        ([*READS, "create_page"], ctx.settings.cbg_ai_canvas_max_output_tokens),
        ([*READS, "write_page"], ctx.settings.cbg_ai_canvas_max_output_tokens),
    ):
        r = await call("POST", "/chat", json=desk_body(sc.project_id, "Hi", tools=tools("lead", "desk", names)))
        assert r.status_code == 200, r.text
        assert ctx.llm.calls[-1]["max_tokens"] == ceiling, names


async def test_the_leads_page_calls_come_back_as_tool_calls_at_the_drafting_size(client, desktop_http, ctx):
    _, _, sc = await synced_indexed(client, desktop_http, ctx, story())
    long_md = "## The mill\n\n" + ("The wheel turned once and stopped. " * 700)
    assert 20_000 < len(long_md) < contract.page_caps()["body_md"]
    calls = [tc("create_page", {"title": "The mill", "body_md": long_md}, "p1"),
             tc("suggest_branches", {"cluster_id": "page_1", "parent": "Drowning", "branches": [{"text": "Who opened the sluice?"}]}, "p2")]
    c = desk_cassette("nb0", {"message": "", "tool_calls": calls}, contains=["NOTEBOOK first"])
    r = await _with(ctx, c, lambda: ai(sc)("POST", "/chat", json=desk_body(sc.project_id, "NOTEBOOK first: a page on the mill")))
    assert r.status_code == 200, r.text
    assert r.json()["tool_calls"] == calls


async def test_notebook_pages_and_desk_bodies_are_never_indexed_retrieved_or_logged(client, desktop_http, ctx, owner_engine, caplog):
    caplog.set_level(logging.DEBUG)

    def with_notebooks(doc: dict[str, Any]) -> None:
        doc["tables"]["notebooks"] = {"nb_1": {"id": "nb_1", "story_id": STORY_ID, "name": f"{SENTINEL} notebook", "order": 0,
                                               "sections": []}}
        doc["tables"]["notebook_pages"] = {"page_1": {"id": "page_1", "story_id": STORY_ID, "notebook_id": "nb_1", "kind": "page",
                                                      "title": f"{SENTINEL} title", "order": 0, "author": "writer",
                                                      "protected": True, "co_edit": False, "word_count": 3}}

    page = json.dumps({"format": "branch.page/1", "blocks": [{"type": "paragraph", "text": [{"t": f"{SENTINEL} body"}]}]}).encode()
    data = patch(fixture_bytes(STORY), files={f"manuscript/{S1}.txt": S1_PROSE.encode(), "desk/page_1.json": page},
                 json_edits={"data/story.json": with_notebooks})
    _, _, sc = await synced_indexed(client, desktop_http, ctx, data)
    r = await ai(sc)("POST", "/chat", json=desk_body(sc.project_id, "What is in my notebook?"))
    assert r.status_code == 200, r.text
    system = ctx.llm.calls[-1]["messages"][0]["content"]
    assert SENTINEL not in system  # never canon, never retrieved: the Lead reads pages only through read_page
    assert SENTINEL not in caplog.text
    for table in ("rag_chunks", "rag_sources", "index_jobs", "ai_usage", "ai_buckets", "admin_audit_logs"):
        dump = await owner_rows(owner_engine, f"SELECT CAST(t AS text) FROM {table} t")
        assert all(SENTINEL not in row[0] for row in dump), table
    sources = await owner_rows(owner_engine, "SELECT source_key FROM rag_sources")
    assert sources, "the story itself is indexed"
    assert not any(re.search(r"notebook|desk/", s[0] or "") for s in sources)
