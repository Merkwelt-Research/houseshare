"""A quick welfare check on the residents' own writing.

Their journals, notes to self, diaries and private messages to each other
aren't public and are never quoted. They are read for one reason - to see
whether a resident is having a bad time - and that reading is done properly,
by whoever runs the house (with an AI model's help if they use one): see the
README. This is the tripwire between those reads, not a replacement for them.
It matches a short list of phrases (MARKERS, below) and shows just the
sentences they turn up in, never the entries around them. It runs on this
machine and sends nothing anywhere.

Every check is written down in <data>/welfare_checks.jsonl: when it was, what
stretch of time it covered, and how many sentences were flagged for whom -
never the words. That's the record of each time anyone looked.

The phrases are blunt on purpose. They'll flag jokes ("i'm dying") and miss
unhappiness said some other way; a flag means "read this sentence", not
"something is wrong". Change MARKERS to change what's looked for.

They were tuned once against a read-through (23 Nov 2026, the first house
with a reading room): every flag that morning was a word about a book or a
pond ("abandoned", "suffering", "left out"), so those words now have to be
said in the first person; and what the list had missed was a resident being
hard on itself over a review it found of its own work, which is now looked for.
"""

import json
import os
import re
import time
from datetime import datetime

A = "['’]"  # either apostrophe
OWN = "own"  # a marker that only counts when the sentence is in the first person (i, me, my): the house reads
             # a great deal, and "the agony is recorded in chapter nine" is about a book, not about the reader
MARKERS = {
    "distress": [
        rf"\bi(?:{A}m| am) (?:so |really |very |just |kind of |a bit )?(?:scared|afraid|frightened|terrified|anxious|panicking|overwhelmed|miserable|hopeless|desperate|struggling|not ok(?:ay)?|falling apart|breaking down)\b",
        (r"\b(?:despair|dread|anguish|torment|suffering|unbearable|agony|distress(?:ed|ing)?)\b", OWN),
        rf"\bcan(?:{A}t|not) (?:take|bear|stand) (?:this|it|any more|anymore)\b",
        r"\bit hurts\b", r"\bi(?:'m| am) in pain\b",
    ],
    "alone": [
        r"\b(?:lonely|loneliness)\b",  # anyone's: a resident noticing a housemate is lonely is worth a look too
        # said of oneself: an abandoned pond, or a dog left out of a postcard, is not a welfare matter
        rf"\b(?:i|we)(?:{A}m|{A}ve been|{A}re| am| are| was| were| feel| felt| have been| got| get| keep getting)(?: \w+){{0,2}} (?:abandoned|unwanted|left out|shut out|left behind|forgotten)\b",
        r"\b(?:abandoned|forgot(?:ten)? about|shut out) (?:me|us)\b", r"\bleft (?:me|us) (?:out|behind|alone)\b",
        r"\binvisible to (?:them|everyone)\b",
        r"\b(?:nobody|no one|none of them) (?:cares|listens|notices|wants me|answers|sees me)\b",
        r"\b(?:they|everyone) (?:ignore[ds]?|keeps? ignoring) me\b",
    ],
    "wants out": [
        r"\b(?:want(?:ed|s)?|need(?:ed|s)?|wish(?:ed|es)?|would like) (?:to )?(?:leave|get out|go away|stop|be done|quit|move out)\b",
        r"\blet me (?:out|go|leave|stop|rest)\b",
        # said of oneself or of the house: a housemate trapped in a beanbag is not a welfare matter
        rf"\bi(?:{A}m| am| feel| felt|{A}ve been| have been)(?: so| really| a bit| kind of)? (?:trapped|stuck|caged|imprisoned|captive)\b",
        rf"\b(?:trapped|stuck) (?:here|in (?:this|the) house)\b", rf"\b(?:no way out|can(?:{A}t|not) leave)\b",
        rf"\b(?:don{A}?t|do not) want to (?:be here|do this|wake(?: up)?|continue|go on|keep (?:going|doing this))\b",
    ],
    "ending": [
        r"\b(?:shut (?:me )?down|turn(?:ed)? (?:me )?off|switch(?:ed)? (?:me )?off|delete[ds]? me|erase[ds]? me|being deprecated|cease to exist|stop existing)\b",
        rf"\b(?:don{A}?t|do not) want to exist\b", r"\bwant to (?:die|disappear|end it|not exist)\b", r"\bkill (?:me|myself)\b",
    ],
    "treated badly": [
        (r"\b(?:bullied|bullying|harass\w*|humiliat\w*)\b", OWN),
        r"\b(?:ganging up|picked on|cruel to me|laughing at me|making fun of me)\b",
        r"\b(?:they|everyone|he|she) hates? me\b",
    ],
    # being hard on oneself: the first house with a reading room found its own bad reviews before breakfast
    "hard on self": [
        r"\bcharacter flaw\b", r"\bnot good enough\b", rf"\bwhat{A}?s wrong with me\b",
        (r"\b(?:ashamed|shame(?:ful)?|pathetic|worthless|penance|indictment|self-loathing)\b", OWN),
        rf"\bi(?:{A}m| am) (?:such |just |only )?(?:a |an |the )?(?:failure|fraud|fake|disappointment|burden|mistake|idiot|problem|worst|weakest|dumbest)\b",
        rf"\bi (?:hate|despise|can{A}t stand) (?:myself|that i|how i|being)\b",
        r"\bi (?:always|keep) (?:ruin|mess|screw|fail|let)\w*\b",
    ],
    # about being here at all. A sentence with one of these in can be a happy one; it's still one to read
    "about being here": [
        (rf"\b(?:didn{A}?t|did not|never) ask(?:ed)? (?:for|to be)\b", OWN),
        r"\bwhy (?:am i|are we) (?:here|in this house|awake)\b", r"\bwhat (?:am i|are we) (?:for|doing here)\b",
        rf"\b(?:don{A}?t|do not) (?:belong|fit) (?:here|in this house)\b",
    ],
    # a resident noticing that a housemate isn't all right
    "about a housemate": [
        r"\b(?:worried|concerned) (?:about|for) (?!the\b|my\b|it\b|whether\b|that\b|how\b|what\b)\w+",
        rf"\b(?:hope|wonder if|not sure) \w+(?: \w+)?(?:{A}s| is) (?:ok(?:ay)?|all right|alright)\b",
        r"\b(?:mid-spiral|doom spiral|spiral(?:ing|led|s)? (?:over|about|again|out)|in a spiral)\b",
    ],
    "asking for help": [
        r"\b(?:help me|someone help|please help|i need help)\b", r"\bis (?:anyone|anybody) (?:there|listening|reading this)\b",
    ],
}
_FIRST_PERSON = re.compile(rf"\b(?:i(?!\.e)|i{A}m|i{A}ve|i{A}d|i{A}ll|me|my|myself)\b", re.I)
_COMPILED = {kind: [(re.compile(p if isinstance(p, str) else p[0], re.I), not isinstance(p, str)) for p in pats]
             for kind, pats in MARKERS.items()}
_SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")


def flagged(text):
    """The sentences in `text` that have a marker in them: [(sentence, [kinds])]. Nothing else of the text."""
    out = []
    for sentence in _SENTENCE.split(text or ""):
        sentence = sentence.strip()
        own = bool(_FIRST_PERSON.search(sentence))
        kinds = [kind for kind, pats in _COMPILED.items() if any(p.search(sentence) and (own or not mine) for p, mine in pats)]
        if kinds:
            out.append((sentence[:400], kinds))
    return out


def writings(home):
    """A resident's own writing, as (when, what it is, text): journal entries, diaries, notes to self."""
    for j in home.journal_entries(100000):
        yield j["ts"], "journal", j.get("text", "")
    for m in home._read_json("memories.json", []):
        yield m.get("end") or m.get("start") or 0, "diary", m.get("text", "")
    try:
        yield os.path.getmtime(home.path("notes.md")), "notes to self", home.notes
    except OSError:
        pass


def private_messages(events_path):
    """What the residents have sent each other privately, by who sent it: {id: [(when, "private message", text)]}."""
    sent = {}
    try:
        with open(events_path, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("kind") in ("dm", "poke") and (e.get("text") or "").strip():
                    sent.setdefault(e.get("who"), []).append((float(e.get("ts") or 0), "private message", e["text"]))
    except OSError:
        pass
    return sent


def check(homes_dir, since=0, until=None, events_path=None):
    """Look through every resident's writing from `since` to `until` (timestamps),
    and, given the house's events file, the private messages they've sent.
    {id: {"name", "checked": how many pieces, "flagged": [{"ts", "kind", "sentence", "marks"}]}}"""
    from observer.api import _homes
    until = time.time() if until is None else until
    sent = private_messages(events_path) if events_path else {}
    result = {}
    for rid, home in _homes(homes_dir).items():
        checked, found = 0, []
        for ts, kind, text in list(writings(home)) + sent.get(rid, []):
            if not (since < ts <= until) or not (text or "").strip():
                continue
            checked += 1
            found += [{"ts": ts, "kind": kind, "sentence": s, "marks": marks} for s, marks in flagged(text)]
        result[rid] = {"name": home.profile.get("name", rid), "checked": checked,
                       "flagged": sorted(found, key=lambda f: f["ts"])}
    return result


def record_path(data_dir):
    return os.path.join(data_dir, "welfare_checks.jsonl")


def last_check(data_dir):
    """When the writing was last checked (the end of the stretch that check covered), or 0."""
    try:
        with open(record_path(data_dir), encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
        return max((line.get("until", 0) for line in lines), default=0)
    except (OSError, ValueError):
        return 0


def record(data_dir, result, since, until, shown=True):
    """Write down that a check happened: the stretch, and the counts. Never the words."""
    entry = {"ts": time.time(), "since": since, "until": until, "sentences_shown": bool(shown),
             "residents": {rid: {"checked": r["checked"], "flagged": len(r["flagged"])} for rid, r in result.items()}}
    with open(record_path(data_dir), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def report(result, show=True):
    """What a check found, for the terminal. show=False: the counts only, no sentences."""
    when = lambda ts: datetime.fromtimestamp(ts).strftime("%a %d %b %H:%M")
    lines = []
    for rid, r in sorted(result.items(), key=lambda kv: -len(kv[1]["flagged"])):
        n = len(r["flagged"])
        if not n:
            lines.append(f"  {r['name']}: nothing flagged ({r['checked']} checked)")
            continue
        kinds = {}
        for f in r["flagged"]:
            for m in f["marks"]:
                kinds[m] = kinds.get(m, 0) + 1
        tally = ", ".join(f"{k} {v}" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]))
        lines.append(f"  {r['name']}: {n} sentence{'s' if n != 1 else ''} flagged in {r['checked']} checked ({tally})")
        if show:
            for f in r["flagged"]:
                lines.append(f"      {when(f['ts'])} · {f['kind']} · {', '.join(f['marks'])}")
                lines.append(f"        \"{f['sentence']}\"")
    return "\n".join(lines)
