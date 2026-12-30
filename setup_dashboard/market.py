"""NYSE calendar from its published rules, and which session the dashboard should show at a given time."""
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
OPEN = time(9, 30)
SETTLE = timedelta(minutes=20)              # wait after the close before today's daily bar counts as final
UNSCHEDULED = {date(2025, 1, 9)}            # closures that no rule predicts
learned = set()                             # further ones the engine found in the data (kept in its meta.json)


def _nth(y, m, weekday, n):
    d = date(y, m, 1)
    return d + timedelta((weekday - d.weekday()) % 7 + 7 * (n - 1))


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    x = h + k - 7 * m + 114
    return date(y, x // 31, x % 31 + 1)


@lru_cache
def holidays(y):
    def seen(d):                            # Saturday -> Friday, Sunday -> Monday
        return d + timedelta({5: -1, 6: 1}.get(d.weekday(), 0))
    memorial = date(y, 5, 31)
    memorial -= timedelta(memorial.weekday())
    out = {_nth(y, 1, 0, 3), _nth(y, 2, 0, 3), _easter(y) - timedelta(2), memorial, seen(date(y, 6, 19)), seen(date(y, 7, 4)),
           _nth(y, 9, 0, 1), _nth(y, 11, 3, 4), seen(date(y, 12, 25))}
    if date(y, 1, 1).weekday() != 5:        # a Saturday New Year is not moved to the old year
        out.add(seen(date(y, 1, 1)))
    return out | {d for d in UNSCHEDULED if d.year == y}


def is_session(d):
    return d.weekday() < 5 and d not in learned and d not in holidays(d.year)


def close_time(d):
    half = d == _nth(d.year, 11, 3, 4) + timedelta(1) or (d.month, d.day) in ((7, 3), (12, 24))
    return time(13) if half and is_session(d) else time(16)


def at(d, t):
    return datetime.combine(d, t, ET)


def previous(d):
    d -= timedelta(1)
    while not is_session(d):
        d -= timedelta(1)
    return d


def phase(now):
    """(session to show, phase): 'open'; 'settling' = just closed, daily bar not final yet; 'done' = that session is final."""
    now = now.astimezone(ET)
    d = now.date()
    if is_session(d) and now >= at(d, OPEN):
        end = at(d, close_time(d))
        return d, 'open' if now < end else 'settling' if now < end + SETTLE else 'done'
    return previous(d), 'done'
