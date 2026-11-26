"""The clock in the hall. It chimes every few hours, on the hour, and everyone
in the house hears it - the one thing that reliably brings the household back
into the same stretch of time, now that talk in a room no longer wakes anyone.

Two of the hours bring something with them, so the day has a shape: in the
morning the kettle goes on in the commons and the house smells of coffee (and
the chime says what's by the front door - who's out, the latest postcards); in
the evening the lamps in the hall come on. Neither says what to do.

Residents out on a trip don't hear it, and a resident who only just went to
sleep is let lie (resident/runtime.py, CHIME_GRACE).

settings.json: "chime_every_hours" (default 4), "morning_hour" (8),
"evening_hour" (20), "morning_text", "evening_text" to change the words.
"""

import asyncio
from datetime import datetime, timedelta

DEFAULT_EVERY = 4  # hours; chimes land on wall-clock multiples (midnight, 4, 8, ...)
MORNING_HOUR, EVENING_HOUR = 8, 20
MORNING = "the kettle's on in the commons and the house smells of coffee"
EVENING = "the lamps in the hall come on"

WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven",
         8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}


def next_chime(now, every, extra=()):
    """The next chime after `now`: the next wall-clock hour that is a multiple
    of `every`, or one of the `extra` hours (morning, evening), whichever is first."""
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
    if hour == morning:
        text = settings.get("morning_text", MORNING)
        paper = world.morning_paper()
        return f"{text}. {paper}" if paper else text
    if hour == evening:
        return settings.get("evening_text", EVENING)
    return None


async def run_clock(world, every=None, settings=None, stop=None):
    settings = settings or {}
    every = every or DEFAULT_EVERY
    extra = (int(settings.get("morning_hour", MORNING_HOUR)), int(settings.get("evening_hour", EVENING_HOUR)))
    while not (stop and stop.is_set()):
        now = datetime.now()
        at = next_chime(now, every, extra)
        await asyncio.sleep(max(1.0, (at - now).total_seconds()))
        try:
            world.chime(WORDS[at.hour % 12 or 12], what_the_hour_brings(world, at.hour, settings))
        except Exception as e:  # the clock must never stop the house
            print(f"[house] the clock couldn't chime: {e}")
