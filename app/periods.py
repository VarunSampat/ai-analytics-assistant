"""
Plain-English periods in a chat question -> a date range (IST days).

Used by answers that need no AI (the ID funnel). find() returns the period it
read and the question with that text blanked out, so the caller can check
that nothing else in the question is left unexplained. It returns no period
when the question names none, and raises PeriodError when a date is written
that cannot be a real one, so the caller hands the question to the AI rather
than guessing.

Understood: today, yesterday, this / last week, MTD / this month, last month,
last N days / months, a month name with or without a year, since <date>,
from <date> to <date> (also "1 to 19 oct"), one date, this / last quarter,
Q1-Q4 [FY27], YTD / this FY / last FY / FY27. Quarters and years follow the
Indian financial year (April to March), as in the knowledge card 'quarters
and years follow the financial year'. A period that runs past today stops
at today.
"""
import calendar
import datetime as dt
import re

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
           "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MON = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
        r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_ORD = r"(?:st|nd|rd|th)?"
_YEAR = r"(?:\s*,?\s*'?(\d{4}|\d{2}))?"
_TO = r"\s*(?:to|till|until|upto|up\s+to|and|-|–)\s*"

# One date, in the forms people type: 12 groups, each alternative fills 3.
_DATE = (r"(?:(\d{4})-(\d{1,2})-(\d{1,2})"                                   # 2026-10-01
         r"|(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?"                         # 01/10/2026, 1/10
         r"|(\d{1,2})" + _ORD + r"\s+(?:of\s+)?" + _MON + _YEAR +             # 1 oct, 1st October 2026
         r"|" + _MON + r"\s+(\d{1,2})" + _ORD + r"(?!\d)" + _YEAR + r")")      # oct 1, October 1st, 2026
_GROUPS = 12


class PeriodError(ValueError):
    """The question writes a date that cannot be read as a real date."""


class Period:
    def __init__(self, start: dt.date, end: dt.date, label: str, default: bool = False):
        self.start, self.end, self.label, self.default = start, end, label, default

    def __repr__(self):
        return f"Period({self.start}, {self.end}, {self.label!r})"


def today_ist() -> dt.date:
    return dt.datetime.now(IST).date()


def _fmt(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"


def span(a: dt.date, b: dt.date) -> str:
    return _fmt(a) if a == b else f"{_fmt(a)} to {_fmt(b)}"


def _month_no(word: str) -> int:
    return _MONTHS[word[:3]]


def _year(text, ref: dt.date, month: int, day: int = 1) -> int:
    """A written year (2 or 4 digits), else the latest year that is not in the future."""
    if text:
        y = int(text)
        return y + 2000 if y < 100 else y
    try:
        return ref.year if dt.date(ref.year, month, min(day, 28)) <= ref else ref.year - 1
    except ValueError:
        return ref.year


def _date(m: re.Match, base: int, ref: dt.date) -> dt.date:
    """The date captured by _DATE, whose groups start at index `base`."""
    g = [m.group(base + i) for i in range(_GROUPS)]
    try:
        if g[0]:
            return dt.date(int(g[0]), int(g[1]), int(g[2]))
        if g[3]:
            d, mo = int(g[3]), int(g[4])
        elif g[6]:
            d, mo, g[5] = int(g[6]), _month_no(g[7]), g[8]
        else:
            d, mo, g[5] = int(g[10]), _month_no(g[9]), g[11]
        return dt.date(_year(g[5], ref, mo, d), mo, d)
    except (ValueError, KeyError):
        raise PeriodError("That is not a real calendar date.")


def _fy_start(d: dt.date) -> int:
    return d.year if d.month >= 4 else d.year - 1


def _fy_name(fy: int) -> str:
    return f"FY{(fy + 1) % 100:02d}"


def _quarter(fy: int, q: int):
    """Q1 = April to June of the financial year that starts in April `fy`."""
    m, y = 4 + 3 * (q - 1), fy
    if m > 12:
        m, y = m - 12, y + 1
    return dt.date(y, m, 1), dt.date(y, m + 2, calendar.monthrange(y, m + 2)[1])


def _month(y: int, m: int):
    return dt.date(y, m, 1), dt.date(y, m, calendar.monthrange(y, m)[1])


def _rules(ref: dt.date):
    """[(compiled pattern, fn(match) -> (start, end, name) or None)], tried in order.
    name prefixes the dates in the label ("October 2026", "Q3 FY27"), or None."""
    rules = []

    def rule(pattern):
        def wrap(fn):
            rules.append((re.compile(pattern), fn))
            return fn
        return wrap

    @rule(r"(?:\bfrom\s+|\bbetween\s+)?" + _DATE + _TO + _DATE)
    def _range(m):
        return _date(m, 1, ref), _date(m, 1 + _GROUPS, ref), None

    @rule(r"(?:\bfrom\s+|\bbetween\s+)?\b(\d{1,2})" + _ORD + _TO + r"(\d{1,2})" + _ORD
          + r"\s+(?:of\s+)?" + _MON + _YEAR)
    def _range_in_month(m):                     # 1 to 19 oct
        mo = _month_no(m.group(3))
        y = _year(m.group(4), ref, mo, int(m.group(2)))
        try:
            return dt.date(y, mo, int(m.group(1))), dt.date(y, mo, int(m.group(2))), None
        except ValueError:
            raise PeriodError("That is not a real calendar date.")

    @rule(r"\bsince\s+" + _DATE)
    def _since(m):
        return _date(m, 1, ref), ref, None

    @rule(r"\b(?:last|past)\s+(\d{1,3})\s+days\b")
    def _last_days(m):
        n = max(int(m.group(1)), 1)
        return ref - dt.timedelta(days=n - 1), ref, f"the last {n} days"

    @rule(r"\b(?:last|past)\s+(\d{1,2})\s+months\b")
    def _last_months(m):
        n = max(int(m.group(1)), 1)
        y, mo = ref.year, ref.month - (n - 1)
        while mo < 1:
            mo, y = mo + 12, y - 1
        return dt.date(y, mo, 1), ref, f"the last {n} months"

    @rule(r"\btoday\b")
    def _today(m):
        return ref, ref, "today"

    @rule(r"\byesterday\b")
    def _yesterday(m):
        d = ref - dt.timedelta(days=1)
        return d, d, "yesterday"

    @rule(r"\b(?:this|current)\s+week\b|\bwtd\b|\bweek\s+to\s+date\b")
    def _this_week(m):
        return ref - dt.timedelta(days=ref.weekday()), ref, "this week"

    @rule(r"\b(?:last|previous|prev)\s+week\b")
    def _last_week(m):
        a = ref - dt.timedelta(days=ref.weekday() + 7)
        return a, a + dt.timedelta(days=6), "last week"

    @rule(r"\bmtd\b|\bmonth\s+to\s+date\b|\b(?:this|current)\s+month\b")
    def _mtd(m):
        return ref.replace(day=1), ref, "this month to date"

    @rule(r"\b(?:last|previous|prev)\s+month\b")
    def _last_month(m):
        last = ref.replace(day=1) - dt.timedelta(days=1)
        a, b = _month(last.year, last.month)
        return a, b, f"{a:%B %Y}"

    @rule(r"\b(?:this|current)\s+quarter\b|\bqtd\b")
    def _this_quarter(m):
        fy, q = _fy_start(ref), ((ref.month - 4) % 12) // 3 + 1
        return _quarter(fy, q)[0], ref, f"Q{q} {_fy_name(fy)}"

    @rule(r"\b(?:last|previous|prev)\s+quarter\b")
    def _last_quarter(m):
        fy, q = _fy_start(ref), ((ref.month - 4) % 12) // 3 + 1
        fy, q = (fy, q - 1) if q > 1 else (fy - 1, 4)
        return (*_quarter(fy, q), f"Q{q} {_fy_name(fy)}")

    @rule(r"\bq([1-4])(?:\s*(?:of\s+)?fy\s*'?(\d{4}|\d{2}))?\b")
    def _named_quarter(m):
        q = int(m.group(1))
        fy = int(m.group(2)) % 100 + 1999 if m.group(2) else _fy_start(ref)
        return (*_quarter(fy, q), f"Q{q} {_fy_name(fy)}")

    @rule(r"\bytd\b|\byear\s+to\s+date\b|\b(?:this|current)\s+(?:fy|financial\s+year|year)\b")
    def _ytd(m):
        fy = _fy_start(ref)
        return dt.date(fy, 4, 1), ref, _fy_name(fy)

    @rule(r"\b(?:last|previous|prev)\s+(?:fy|financial\s+year|year)\b")
    def _last_fy(m):
        fy = _fy_start(ref) - 1
        return dt.date(fy, 4, 1), dt.date(fy + 1, 3, 31), _fy_name(fy)

    @rule(r"\bfy\s*'?(\d{4}|\d{2})\b")
    def _named_fy(m):
        fy = int(m.group(1)) % 100 + 1999
        return dt.date(fy, 4, 1), dt.date(fy + 1, 3, 31), _fy_name(fy)

    # One date, before month names, so "1 oct" is a day, not October.
    @rule(r"(?:\bon\s+)?" + _DATE)
    def _one_day(m):
        d = _date(m, 1, ref)
        return d, d, None

    @rule(r"\b(?:(in|for|of|during)\s+)?" + _MON + r"\b" + _YEAR)
    def _month_name(m):
        word = m.group(2)
        if word == "may" and not (m.group(1) or m.group(3)):
            return None                         # "may I see ..." is not May
        mo = _month_no(word)
        a, b = _month(_year(m.group(3), ref, mo), mo)
        return a, b, f"{a:%B %Y}"

    return rules


def find(question: str, today: dt.date = None):
    """(Period or None, the question in lowercase with the period's words
    blanked out). Raises PeriodError for a date that cannot exist or a
    period that has not started yet."""
    ref = today or today_ist()
    text = " " + " ".join((question or "").lower().split()) + " "
    for pattern, fn in _rules(ref):
        for m in pattern.finditer(text):
            found = fn(m)
            if found is None:
                continue
            start, end, name = found
            if start > end:
                start, end = end, start
            if start > ref:
                raise PeriodError("That period has not started yet.")
            end = min(end, ref)
            label = f"{name} ({span(start, end)})" if name else span(start, end)
            rest = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]
            return Period(start, end, label), rest
    return None, text


def month_to_date(today: dt.date = None) -> Period:
    """The default when a question names no period."""
    ref = today or today_ist()
    a = ref.replace(day=1)
    return Period(a, ref, f"this month to date ({span(a, ref)})", default=True)
