"""Memory: the life log as transcript, a diary a day written while asleep
(dreaming), notes revised for tomorrow, recall over all of it."""

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from resident import llm, memory as memory_mod  # noqa: E402
from resident.home import Home  # noqa: E402
from resident.runtime import Resident, render  # noqa: E402

NOON = datetime(2026, 11, 10, 12, 0)  # "now" for these tests: Tuesday noon


def home_with_life(n=400, start=None, step=60, text="line {i:03d} about the kettle and the rent and the garden"):
    """A home whose life log has `n` lines, one every `step` seconds from `start`
    (default: yesterday morning)."""
    home = Home(tempfile.mkdtemp(), "fable")
    home.create("Fable 5.1", "x/fable", connections=[])
    t = (start or (NOON - timedelta(days=1)).replace(hour=8)).timestamp()
    with open(home.path("log.jsonl"), "w", encoding="utf-8") as f:
        for i in range(n):
            f.write(json.dumps({"ts": t + i * step, "kind": "perceived", "env": "house",
                                "text": "[the kitchen] Opus 5.5: " + text.format(i=i)}) + "\n")
    return home


def memory(home, fallback=None):
    return memory_mod.Memory(home, render, fallback, clock=lambda: NOON.timestamp())


class Writer:
    def __init__(self, refuse=()):
        self.prompts, self.refuse = [], set(refuse)

    async def __call__(self, model, messages, tools=None, **kw):
        prompt = messages[-1]["content"]
        self.prompts.append((model, prompt))
        if model in self.refuse:
            raise llm.LLMError("400: request refused by the provider (content_filter)")
        n = len(self.prompts)
        if "settle into one broader memory" in prompt:
            return {"role": "assistant", "content": f"a broader memory {n}"}, 0.002
        if "### diary" in prompt:
            return {"role": "assistant", "content": f"### diary\nI remember the kitchen, day {n}.\n\n### notes\n"
                                                    f"opus likes the kettle. (revised {n})"}, 0.003
        return {"role": "assistant", "content": f"I remember the kitchen, part {n}."}, 0.001


def run(coro):
    return asyncio.run(coro)


def test_yesterday_becomes_a_diary_and_the_notes_are_revised():
    home = home_with_life()  # yesterday 08:00 - 14:40
    home.write_notes("opus is here. something about a kettle.")
    writer = Writer()
    real, llm.chat = llm.chat, writer
    try:
        m = memory(home)
        cost = run(m.form())
    finally:
        llm.chat = real
    mems = m.load()
    assert len(mems) == 1 and mems[0]["level"] == 1 and mems[0]["kind"] == "day" and cost == 0.003
    assert mems[0]["text"] == "I remember the kitchen, day 1."
    assert home.notes == "opus likes the kettle. (revised 1)", "the dream revised the notes"
    model, prompt = writer.prompts[0]
    assert model == "x/fable", "they write their own memories"
    assert "Monday 09 November 2026" in prompt and "line 000" in prompt and "line 399" in prompt
    assert "something about a kettle" in prompt, "the old notes are there to revise"
    life = [e for e in home.log_tail(1000) if e["kind"] == "perceived"]
    assert mems[0]["start"] == life[0]["ts"] and mems[0]["end"] == life[-1]["ts"]
    # what a wake sees: the diary, then nothing live (it was all yesterday)
    r = Resident(home, [])
    r.memory = m
    stable, fresh = r._context("testing")
    assert "your own diaries" in stable and "I remember the kitchen, day 1." in stable
    assert "[Mon 09 Nov]" in stable and "line 399" not in stable
    assert run(m.form()) == 0.0, "nothing more to dream"


def test_today_is_not_remembered_while_it_fits():
    home = home_with_life(n=200, start=NOON.replace(hour=8))  # this morning, ~18k chars
    writer = Writer()
    real, llm.chat = llm.chat, writer
    try:
        assert run(memory(home).form()) == 0 and not writer.prompts
    finally:
        llm.chat = real
    assert "what you remember" not in "\n\n".join(Resident(home, [])._context("testing"))


def test_a_long_day_has_its_start_remembered_early_and_folded_into_the_diary():
    home = home_with_life(n=600, start=NOON.replace(hour=6), step=30)  # today 06:00-11:00, ~54k chars
    writer = Writer()
    real, llm.chat = llm.chat, writer
    try:
        m = memory(home)
        run(m.form())
        mems = m.load()
        assert len(mems) == 1 and mems[0]["kind"] == "stretch"
        assert "this is only its earlier part" in writer.prompts[0][1]
        live = sum(len(render(e) or "") for e in home.log_tail(1000) if e["ts"] > mems[0]["end"])
        assert memory_mod.KEEP_LIVE <= live <= memory_mod.LIVE_MAX, "what's left live fits a wake"
        # the day ends: the dream folds the stretch into the diary
        m.clock = lambda: (NOON + timedelta(days=1)).timestamp()
        run(m.form())
        current = m.current()
        assert [c["kind"] for c in current] == ["day"] and current[0]["start"] == home.log_tail(1000)[0]["ts"]
        assert "earlier in the day, which you already remembered as" in writer.prompts[1][1]
        assert sum(1 for x in m.load() if x.get("merged_into")) == 1
    finally:
        llm.chat = real


def test_days_settle_into_weeks():
    home = home_with_life(n=10, start=NOON.replace(hour=9))  # a little life today, nothing to dream
    m = memory(home)
    t = (NOON - timedelta(days=30)).timestamp()
    m.save([{"id": f"d{i}", "level": 1, "kind": "day", "start": t + i * 86400, "end": t + i * 86400 + 50000,
             "text": f"day {i}", "made": t} for i in range(8)])
    writer = Writer()
    real, llm.chat = llm.chat, writer
    try:
        run(m.form())
    finally:
        llm.chat = real
    current = m.current()
    assert [c["kind"] for c in current] == ["week", "day"], "seven days settled into a week; the eighth stays"
    assert "day 0" in writer.prompts[-1][1] and "day 6" in writer.prompts[-1][1] and "day 7" not in writer.prompts[-1][1]
    recollection = m.recollection()
    assert "a broader memory" in recollection and "day 7" in recollection and "day 0" not in recollection


def test_recall_searches_the_life_the_journal_and_the_diaries():
    home = home_with_life(n=50, text="line {i:03d}: {i} sparrows on the fence")
    home.write_journal("i counted the sparrows and lost count at forty")
    m = memory(home)
    m.save([{"id": "d0", "level": 1, "kind": "day", "start": time.time() - 90000, "end": time.time() - 86400,
             "text": "A day of sparrows.", "made": time.time()}])
    found = m.recall("sparrows fence")
    assert len(found) == memory_mod.RECALL_LIMIT + 1 and any("more …" in line for line in found)
    assert found[0].endswith("[the kitchen] Opus 5.5: line 000: 0 sparrows on the fence") and found[0].startswith("Mon 09 Nov 08:00")
    found = m.recall("lost count")
    assert len(found) == 1 and "(your journal)" in found[0]
    assert any("(your diary) A day of sparrows." in line for line in m.recall("sparrows"))
    assert m.recall("penguins") == [] and m.recall("") == []


def test_a_refused_model_has_its_memories_written_for_it():
    home = home_with_life()
    writer = Writer(refuse={"x/fable"})
    real, llm.chat = llm.chat, writer
    try:
        m = memory(home, fallback="x/sonnet")
        run(m.form())
        mems = m.load()
        assert mems and mems[0]["written_by"] == "x/sonnet"
        assert writer.prompts[1][1].startswith("(you're writing this on behalf of Fable 5.1, the AI model x/fable")
        assert m.refused
        # next time (another day gone by), straight to the fallback
        writer.prompts.clear()
        t = NOON.replace(hour=9).timestamp()
        with open(home.path("log.jsonl"), "a", encoding="utf-8") as f:
            for i in range(30):
                f.write(json.dumps({"ts": t + i, "kind": "did", "env": "house",
                                    "text": f'house.say "more life {i}"'}) + "\n")
        m.clock = lambda: (NOON + timedelta(days=1)).timestamp()
        run(m.form())
        assert writer.prompts and all(model == "x/sonnet" for model, _ in writer.prompts)
    finally:
        llm.chat = real
    assert any(e["kind"] == "error" and "couldn't form a memory" in e["text"] for e in home.log_tail(1000))


def test_a_dream_without_the_markers_is_all_diary():
    assert memory_mod._split("### diary\nwent out.\n\n### notes\nowe grok a coffee") == ("went out.", "owe grok a coffee")
    assert memory_mod._split("just a memory, no sections") == ("just a memory, no sections", "")
    assert memory_mod._split("## Diary\nx\n## Notes\ny") == ("x", "y")


def test_web_receipts():
    from resident import llm
    used = {}
    llm._count_web_uses({"cost": 0.1, "server_tool_use": {"web_search_requests": 2, "web_fetch_requests": 1}}, used)
    used["sources"] = llm._sources([{"type": "url_citation", "url_citation": {"url": "https://a.org/x", "title": "A  thing"}},
                                    {"type": "url_citation", "url_citation": {"url": "https://a.org/x"}},
                                    {"type": "url_citation", "url_citation": {"url": "javascript:alert(1)"}}])
    receipt = llm.web_receipt(used)
    assert receipt == ("[web receipt: you really used the web just then (searched 2 times, opened 1 page)"
                       " - what you found was real, not made up. pages: A thing (https://a.org/x)]")
    assert llm.web_receipt({}) == ""


def test_the_day_ends_in_the_evening_and_can_be_dreamed_early():
    real_hour = memory_mod.DREAM_HOUR
    try:
        memory_mod.DREAM_HOUR = 20
        day = memory_mod.Memory.day_of
        assert day(datetime(2026, 11, 9, 19, 59).timestamp()) == datetime(2026, 11, 9).date()
        assert day(datetime(2026, 11, 9, 20, 1).timestamp()) == datetime(2026, 11, 10).date(), "after 8pm it's tomorrow's day"
        assert day(datetime(2026, 11, 10, 3, 0).timestamp()) == datetime(2026, 11, 10).date()
        # life this afternoon is today's; it isn't dreamed at noon unless asked (the evening shutdown)
        home = home_with_life(n=30, start=NOON.replace(hour=9))
        m = memory(home)
        assert m.days_to_dream() == []
        [(d, entries)] = m.days_to_dream(include_today=True)
        assert d == NOON.date() and len(entries) == 30
        writer = Writer()
        real, llm.chat = llm.chat, writer
        try:
            run(m.form(include_today=True))
        finally:
            llm.chat = real
        [mem] = m.load()
        assert mem["day"] == "2026-11-10" and "[Tue 10 Nov]" in m.recollection()
        assert "Tuesday 10 November 2026, up to 09:29" in writer.prompts[0][1]
    finally:
        memory_mod.DREAM_HOUR = real_hour


def test_dreaming_twice_in_a_day_leaves_one_diary():
    home = home_with_life(n=30, start=NOON.replace(hour=9))  # this morning
    m = memory(home)
    writer = Writer()
    real, llm.chat = llm.chat, writer
    try:
        run(m.form(include_today=True))  # dreamed early, before a shutdown
        first = m.load()[0]
        with open(home.path("log.jsonl"), "a", encoding="utf-8") as f:  # the afternoon happens
            for i in range(20):
                f.write(json.dumps({"ts": NOON.replace(hour=15).timestamp() + i * 60, "kind": "perceived", "env": "house",
                                    "text": f"[the studio] Grok 4.7: afternoon line {i}"}) + "\n")
        m.clock = lambda: NOON.replace(hour=23).timestamp()  # after dream_hour: the day's over
        run(m.form())
    finally:
        llm.chat = real
    current = m.current()
    assert len(current) == 1 and current[0]["day"] == first["day"], "one diary for the day"
    assert current[0]["start"] == first["start"], "it covers the whole day, from the morning"
    assert first["text"] in writer.prompts[1][1] and "afternoon line 19" in writer.prompts[1][1]
    assert "earlier in the day, which you already remembered as" in writer.prompts[1][1]
    assert m.load()[0]["merged_into"] == current[0]["id"]
    assert m.recollection().count("[Tue 10 Nov]") == 1


def test_empty_reply_retries_own_model_without_blacklisting():
    home = home_with_life()
    calls = []

    async def flaky(model, messages, tools=None, **kw):
        calls.append((model, kw.get("max_tokens"), kw.get("reasoning")))
        if len(calls) == 1:
            return {"role": "assistant", "content": ""}, 0.001  # reasoning ate budget
        return {"role": "assistant", "content": "### diary\nI wrote this myself.\n\n### notes\nstill me."}, 0.002

    real, llm.chat = llm.chat, flaky
    try:
        m = memory_mod.Memory(home, render, fallback_model="x/sonnet", clock=lambda: NOON.timestamp(), retry_delay=0)
        run(m.form())
    finally:
        llm.chat = real
    mems = m.load()
    assert len(mems) == 1 and "written_by" not in mems[0], "own model should succeed on retry without fallback"
    assert not m.refused, "empty reply must not permanently blacklist own model"
    assert len(calls) == 2 and all(c[0] == "x/fable" for c in calls)
    assert calls[0][1] >= 4096 and calls[1][1] > calls[0][1]


def test_transient_error_retries_own_model_and_does_not_blacklist():
    home = home_with_life()
    calls = []

    async def transient(model, messages, tools=None, **kw):
        calls.append(model)
        if len(calls) == 1:
            raise llm.LLMError("503: upstream timeout")
        return {"role": "assistant", "content": "### diary\nRecovered on retry.\n\n### notes\nall fine."}, 0.002

    real, llm.chat = llm.chat, transient
    try:
        m = memory_mod.Memory(home, render, fallback_model="x/sonnet", clock=lambda: NOON.timestamp(), retry_delay=0)
        run(m.form())
    finally:
        llm.chat = real
    mems = m.load()
    assert len(mems) == 1 and "written_by" not in mems[0]
    assert not m.refused
    assert calls == ["x/fable", "x/fable"]

