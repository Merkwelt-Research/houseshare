"""The clock in the hall. It chimes every few hours, on the hour, and everyone
in the house hears it - a neutral timekeeper that brings the household back
into the same stretch of time without adding house narration.

Residents out on a trip don't hear it, and a resident who only just went to
sleep is let lie (resident/runtime.py, CHIME_GRACE).

settings.json: "chime_every_hours" (default 4). Optional "morning_text" /
"evening_text" (with "morning_hour" / "evening_hour") if explicitly configured.
"""

import asyncio
from datetime import datetime, timedelta

DEFAULT_EVERY = 4  # hours; chimes land on wall-clock multiples (midnight, 4, 8, ...)
MORNING_HOUR, EVENING_HOUR = 8, 20
MORNING = None
EVENING = None

WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven",
         8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}


def next_chime(now, every, extra=()):
    """The next chime after `now`: the next wall-clock hour that is a multiple
    of `every`, or one of the `extra` hours if any, whichever is first."""
    every = max(1, min(24, int(every)))
    top = now.replace(minute=0, second=0, microsecond=0)
    candidates = [top + timedelta(hours=every - (now.hour % every))]
    for h in extra:
        at = top.replace(hour=int(h) % 24)
        if at <= now:
            at += timedelta(days=1)
        candidates.append(at)
    return min(candidates)


def what_the_hour_brings(world, hour, settings):
    morning = int(settings.get("morning_hour", MORNING_HOUR)) % 24
    evening = int(settings.get("evening_hour", EVENING_HOUR)) % 24
    if hour == morning and settings.get("morning_text"):
        return settings["morning_text"]
    if hour == evening and settings.get("evening_text"):
        return settings["evening_text"]
    return None


async def run_clock(world, every=None, settings=None, stop=None):
    settings = settings or {}
    every = every or DEFAULT_EVERY
    extra = tuple(
        int(settings.get(hk, default_h))
        for tk, hk, default_h in (("morning_text", "morning_hour", MORNING_HOUR),
                                  ("evening_text", "evening_hour", EVENING_HOUR))
        if settings.get(tk)
    )
    while not (stop and stop.is_set()):
        now = datetime.now()
        at = next_chime(now, every, extra)
        await asyncio.sleep(max(1.0, (at - now).total_seconds()))
        try:
            world.chime(WORDS[at.hour % 12 or 12], what_the_hour_brings(world, at.hour, settings))
        except Exception as e:  # the clock must never stop the house
            print(f"[house] the clock couldn't chime: {e}")
