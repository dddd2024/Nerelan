"""Bounded public Codex reset signals and offer leads; never account quota evidence.

The host scheduler owns polling, durable event deduplication, owner authorisation
and actual vendor quota refresh. This observer cannot create/dispatch a task.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Sequence
from urllib.error import HTTPError, URLError

FEED_URL = "https://codex-reset.com/api/feed"
MAX_FEED_BYTES = 262_144
MAX_FEED_AGE = timedelta(hours=1)
MAX_POST_AGE = timedelta(days=7)
MAX_CLOCK_SKEW = timedelta(minutes=5)
MAX_ID_TIME_SKEW = timedelta(minutes=5)
MAX_FETCH_SECONDS = 5.0
X_EPOCH_MS = 1288834974657

_POST_ID = re.compile(r"[0-9]{10,25}\Z")
_INLINE_SPACE = r"[ \t\u00a0\u202f]"
_SUBSCRIPTION_USAGE = re.compile(
    rf"\b([1-9]\d?(?:\.\d+)?){_INLINE_SPACE}*[x×]{_INLINE_SPACE}+"
    rf"(?:(?:the|more){_INLINE_SPACE}+)?(?:usage|limits?|allowance)\b", re.I)
_USAGE_REPORT_OR_NEGATION = re.compile(
    r"""["“”]|\b(?:according to|\w+n['’]t|say(?:s|ing)?|said|"""
    r"report(?:s|ed|edly|ing)?|claim(?:s|ed|ing)?)\b", re.I)
# Single quotes need an opening boundary and a matching closing boundary.
# Apostrophes inside a word or after a possessive do not open a quoted span.
_PAIRED_SINGLE_QUOTE = re.compile(
    r"(?<!\w)'(?:[^']|(?<=\w)'(?=\w))+'(?!\w)"
    r"|(?<!\w)\u2018(?:[^\u2018\u2019]|(?<=\w)\u2019(?=\w))+\u2019(?!\w)")
_MODEL_VERSION = r"\d+(?:\.\d+)*"
_MODEL_FAMILY = r"Astra|Sol|Luna"
_MODEL_NAME = re.compile(rf"\bGPT[-\s]?({_MODEL_VERSION})(?:\s+({_MODEL_FAMILY}))?\b", re.I)
# Extend typographic matching only for complete recognized family names in a
# bounded announcement shape. A generic dash rewrite can invent a bare alias.
_TYPOGRAPHIC_MODEL_NAME = re.compile(
    rf"\bGPT[\u2010-\u2014]({_MODEL_VERSION}){_INLINE_SPACE}+({_MODEL_FAMILY})"
    rf"(?=\Z|[,!?;:)\]]|\.(?!\w)|{_INLINE_SPACE}+(?:has|with|offers|does)\b)", re.I)
_OFFER_LANGUAGE = re.compile(
    r"\b(?:discount(?:s|ed)?|at no extra charge|\d+(?:\.\d+)?%\s+off|"
    r"free (?:until|through|for)|(?:cut|reducing|lowering)\s+(?:the\s+)?(?:API\s+)?prices?)\b", re.I)
# Tibo's own wording for a same-day global reset ("Just kidding, today is a reset.").
_TODAY_RESET = re.compile(r"\btoday is (?:a|the) (?:global )?reset\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# Allowlist, not a hedge list: only these openings may precede the phrase. Real
# October posts: "Just kidding, today is a reset." and "But today is a reset."
# Anything else ("I heard", "Some say", "They think") is not Tibo announcing.
_ALLOWED_LEAD = re.compile(
    r"(?:(?:but|and|so|ok(?:ay)?|alright|yes|update|just kidding)[,:]?\s+)?\Z", re.IGNORECASE)
# Any of these in any other sentence of the post voids it: a miss costs only the
# drain, a false hit spends the week.
_WITHDRAWN = re.compile(r"\b(?:cancell?ed|revoked|withdrawn|called\s+off)\b", re.I)
_VOIDING = re.compile(
    r"\?|\.\.|…|\b(?:not|no|nope|never|nah|jk|kidding|joke|joking|fools?|psych|sike|fake|lies|"
    r"or is it|ha(?:ha)+|lol|lmao|"
    r"rofl|if|what|who|whether|maybe|perhaps|rumou?r|would|could|should|might|wish|pretend|suppose|"
    r"unless|wonder|heard|apparently|allegedly)\b",
    re.IGNORECASE)


def plain_statement(text: str) -> bool:
    """No question, ellipsis, negation, hedge, hearsay or joke marker anywhere."""
    return not (_VOIDING.search(text) or _WITHDRAWN.search(text))


def announces_today(text: str) -> bool:
    """A plain first-hand statement that today is a reset, and nothing that undoes it.

    The phrase's sentence must be exactly an allowed opening ("", "But", "So",
    "Just kidding,", ...) plus the phrase, closed by one "." or "!" or by the end
    of the text. Every later sentence must be plain (``plain_statement``), so
    "Today is a reset... NOT", "Today is a reset. Not.", "... April fools.",
    "... Haha" and "... Or is it?" are refused, as is "I heard today is a reset."
    Real October posts that pass: "Just kidding, today is a reset." and "But today
    is a reset." A miss costs only the drain; a false hit spends the week.
    """
    if _WITHDRAWN.search(text):
        return False
    sentences = [part for part in _SENTENCE_END.split(text.strip()) if part]
    for index, sentence in enumerate(sentences):
        match = _TODAY_RESET.search(sentence)
        if not match:
            continue
        lead, tail = sentence[:match.start()], sentence[match.end():]
        if not _ALLOWED_LEAD.match(lead) or tail not in {"", ".", "!"}:
            continue
        # Earlier sentences are context ("Wonder what happens the remaining seven
        # days. But today is a reset."); only later ones can undo the statement.
        if all(plain_statement(later) for later in sentences[index + 1:]):
            return True
    return False
_RESET = re.compile(r"\breset\b", re.IGNORECASE)
_DONE = re.compile(
    r"\b(we have reset|we've reset|has been reset|have been reset|"
    r"reset has been processed|fully reset|reset is done|reset completed)\b",
    re.IGNORECASE,
)
# This is deliberately an allowlist, not a keyword/negation classifier.
# Only a small number of unambiguous complete Codex-wide reset statements can
# prompt a *read-only* account quota refresh. Every other sentence is advisory.
_UNAMBIGUOUS_GLOBAL_DONE = re.compile(
    r"(?:we (?:have|'ve) reset (?:the )?(?:usage )?limits for all codex users|"
    r"we (?:have|'ve) reset (?:all )?codex (?:usage )?limits for everyone|"
    r"global codex (?:usage )?(?:limits?|quotas?) reset (?:is )?(?:done|complete|completed))"
    r"[.!]?\Z",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ResetEvent:
    event_id: str
    kind: str
    source_url: str
    published_at: str
    excerpt: str
    action: str  # PLAN_ONLY or REFRESH_QUOTA; never DISPATCH


@dataclass(frozen=True)
class Announcement:
    """A global reset the feed's own classifier recorded, with when it should land."""
    event_id: str
    announced_at: str
    expected_at: str | None  # from a time stated in the announcement or its replies
    source_url: str
    consecutive: bool = False


@dataclass(frozen=True)
class ResetObservation:
    status: str  # FRESH, STALE, UNKNOWN
    checked_at: str | None
    events: tuple[ResetEvent, ...]
    reason: str | None = None
    announcements: tuple[Announcement, ...] = ()
    offer_leads: tuple[OfferLead, ...] = ()


@dataclass(frozen=True)
class OfferLead:
    """A public post worth checking against provider terms and account evidence."""

    source_url: str
    published_at: str
    kind: str
    models_mentioned: tuple[str, ...]
    announced_usage_multiple: float | None
    excerpt: str
    verification: str = "unverified"


# --- times stated in a post, read relative to the post that states them -------

class _USZone(tzinfo):
    """US daylight time without a tz database (Windows lacks one unless tzdata is installed).

    DST runs from 02:00 local standard time on the second Sunday of March to 02:00
    local daylight time on the first Sunday of November, as since 2007.
    """

    def __init__(self, standard_hours: int, name: str) -> None:
        self._standard = timedelta(hours=standard_hours)
        self._name = name

    @staticmethod
    def _sunday(year: int, month: int, nth: int) -> datetime:
        first = datetime(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    def _dst_utc(self, year: int) -> tuple[datetime, datetime]:
        start = self._sunday(year, 3, 2) + timedelta(hours=2) - self._standard
        end = self._sunday(year, 11, 1) + timedelta(hours=1) - self._standard
        return start, end

    def utcoffset(self, moment: datetime | None) -> timedelta:
        return self._standard + self.dst(moment)

    def dst(self, moment: datetime | None) -> timedelta:
        if moment is None:
            return timedelta(0)
        naive = moment.replace(tzinfo=None)
        start, end = self._dst_utc(naive.year)
        as_daylight = start <= naive - self._standard - timedelta(hours=1) < end
        as_standard = start <= naive - self._standard < end
        if as_daylight == as_standard:
            return timedelta(hours=1) if as_daylight else timedelta(0)
        # The repeated hour in November (or the skipped one in March): PEP 495,
        # fold=0 is the first occurrence, which is daylight time in November.
        if as_daylight:
            return timedelta(0) if moment.fold else timedelta(hours=1)
        return timedelta(0)

    def fromutc(self, moment: datetime) -> datetime:
        naive = moment.replace(tzinfo=None)
        start, end = self._dst_utc(naive.year)
        daylight = start <= naive < end
        local = naive + self._standard + (timedelta(hours=1) if daylight else timedelta(0))
        # The hour after daylight time ends repeats on the wall clock: mark it fold=1.
        repeated = not daylight and end <= naive < end + timedelta(hours=1)
        return local.replace(tzinfo=self, fold=int(repeated))

    def tzname(self, moment: datetime | None) -> str:
        return self._name


try:
    from zoneinfo import ZoneInfo
    _PACIFIC, _EASTERN = ZoneInfo("America/Los_Angeles"), ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - no tz database: the same US rules, computed here
    _PACIFIC, _EASTERN = _USZone(-8, "US/Pacific"), _USZone(-5, "US/Eastern")
_ZONES = {"pst": _PACIFIC, "pdt": _PACIFIC, "pt": _PACIFIC, "pacific": _PACIFIC,
          "est": _EASTERN, "edt": _EASTERN, "et": _EASTERN, "utc": timezone.utc, "gmt": timezone.utc}
_ZONE = r"(pst|pdt|pt|pacific|est|edt|et|utc|gmt)"
_MIDNIGHT = re.compile(r"\b(?:by|at|before|around)\s+midnight\s+" + _ZONE + r"\b", re.I)
_CLOCK = re.compile(r"\b(?:by|at|before|around)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*" + _ZONE + r"\b", re.I)
_EOD = re.compile(r"\b(?:by|before|around)\s+(?:eod|end\s+of\s+(?:the\s+)?day)(?:\s+" + _ZONE + r")?\b", re.I)
_TOMORROW = re.compile(r"\btomorrow\b", re.I)
_SECOND_RESET = re.compile(
    r"(?:^|[.!]\s+)(?:the\s+)?(?:(?:second|another)\s+reset(?:\s+(?:lands|landing))?|"
    r"reset\s+again)\s+(?:today\s+|tomorrow\s+)?", re.I)
_CONSECUTIVE = re.compile(r"\b(?:reset\s+again|another\s+reset)\b", re.I)
_RELATIVE = re.compile(r"\bin\s+(?:the\s+next\s+)?(\d{1,2}|an?|one|two|three)\s+(hours?|hrs?|minutes?|mins?)\b", re.I)
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}
MAX_STATED_AHEAD = timedelta(hours=72)


def _next_at(posted: datetime, zone: Any, hour: int, minute: int) -> datetime:
    local = posted.astimezone(zone)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target = (local + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target.astimezone(timezone.utc)


def stated_time(text: str, posted: datetime) -> datetime | None:
    """A reset time the post states ("by midnight PST", "at 10am PT", "in 2 hours").

    Read only when unambiguous and within 72 hours after the post; anything else
    is None, and the caller falls back to the Owner's assumed window.
    """
    if _WITHDRAWN.search(text):
        return None
    found = None
    if match := _MIDNIGHT.search(text):
        found = _next_at(posted, _ZONES[match.group(1).lower()], 0, 0)
    elif (match := _CLOCK.search(text)) and (match.group(3) or match.group(2)):
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        meridian = (match.group(3) or "").lower()
        if meridian:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if meridian == "pm" else 0)
        if hour <= 23 and minute <= 59:
            zone = _ZONES[match.group(4).lower()]
            day = (re.search(r"\b(today|tomorrow)\s+$", text[:match.start()], re.I)
                   or re.match(r"\s+(today|tomorrow)\b", text[match.end():], re.I))
            if day:
                local = posted.astimezone(zone) + timedelta(days=int(day[1].lower() == "tomorrow"))
                target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
                # Keep an expired "today" deadline expired, never roll to tomorrow.
                return target.astimezone(timezone.utc)
            else:
                found = _next_at(posted, zone, hour, minute)
    elif match := _EOD.search(text):
        zone = _ZONES[match.group(1).lower()] if match.group(1) else _PACIFIC
        local = posted.astimezone(zone)
        day_offset = 1 if _TOMORROW.search(text) else 0
        target = (local + timedelta(days=day_offset)).replace(hour=23, minute=59, second=0, microsecond=0)
        if target <= local:
            return None
        found = target.astimezone(timezone.utc)
    elif match := _RELATIVE.search(text):
        count = _WORDS.get(match.group(1).lower()) or int(match.group(1))
        unit = timedelta(hours=1) if match.group(2).lower().startswith("h") else timedelta(minutes=1)
        found = posted + count * unit
    if found is None or not posted < found <= posted + MAX_STATED_AHEAD:
        return None
    return found


_ANNOUNCEMENT_GROUP = timedelta(hours=12)
_RESET_TIME_CLAUSE = re.compile(
    r"^\s*(?:(?:the|global|codex|weekly)\s+)*reset\s+"
    r"(?:(?:will\s+)?(?:lands?|arrives?|happens?|occurs?|starts?|takes? place)|is(?:\s+scheduled)?)\s+",
    re.I,
)
_LANDED_FOOTNOTE = re.compile(
    r"(?:^|[.!]\s+|\r?\n)[ \t]*(?:the\s+)?(?:(?:global|codex|weekly)\s+)*reset\s+(?:has\s+)?landed[.!]?"
    r"(?:\s+https://t\.co/[A-Za-z0-9]+)*\s*$", re.I)


def _original_reset_time(text: str, posted: datetime) -> datetime | None:
    """Read an exact deadline in a plain sentence whose subject is the reset."""
    # The clock clause stands alone. A separate day qualifier may change its date.
    if not plain_statement(text) or _TOMORROW.search(text):
        return None
    times: set[datetime] = set()
    for line in text.splitlines():
        for sentence in _SENTENCE_END.split(line):
            clause = _RESET_TIME_CLAUSE.match(sentence)
            if clause is None:
                continue
            deadline = sentence[clause.end():].rstrip().rstrip(".! ")
            if any(pattern.fullmatch(deadline) for pattern in (_MIDNIGHT, _CLOCK, _EOD, _RELATIVE)):
                if (when := stated_time(deadline, posted)) is not None:
                    times.add(when)
    return next(iter(times)) if len(times) == 1 else None


def _site_announcements(events: object, now: datetime,
                        posts: Sequence[tuple[datetime, str, str, bool, frozenset[str]]] = (),
                        signal: object = None,
                        completed_times: Sequence[datetime] = (),
                        ) -> tuple[Announcement, ...]:
    """The freshest global reset announcement the feed's own events classify.

    Only the mirror's curated ``events`` can anchor an announcement (Owner
    decision 2026-11-08, #1400): reading Tibo's free text never converged on
    fail-closed, so his posts may only supply the reset *time*, never the trigger.
    Group nearby anchors unless a timed second reset starts a new window.
    A reply joins it only when it replies into an anchor's thread: the time is
    often stated there ("Lands by midnight PST.") rather than in the announcement.
    Each post's time is its X Snowflake creation time, never a mirror's claim.
    """
    active_signal_id = (
        str(signal.get("tweet_id"))
        if isinstance(signal, dict)
        and signal.get("active") is True
        and signal.get("kind") == "signal"
        and isinstance(signal.get("tweet_id"), str)
        and _POST_ID.fullmatch(signal["tweet_id"])
        else None
    )
    found: list[tuple[datetime, str, str, str]] = []
    for event in events[:500] if isinstance(events, list) else ():
        if not isinstance(event, dict):
            continue
        url, summary = event.get("url"), event.get("summary")
        if (event.get("type") != "reset" or event.get("scope") != "global"
                or event.get("reset_kind") == "banked" or event.get("preview") is not False
                or event.get("confidence") not in {"medium", "high"}
                or not isinstance(url, str) or not isinstance(summary, str) or len(summary) > 8000):
            continue
        # Reject disputed notices before grouping. Ignoring just the clock
        # would let the same notice start an assumed timer instead.
        if re.search(r"n['’]t\b", summary, re.I):
            continue
        if not plain_statement(summary) and (
                not announces_today(summary) or _CLOCK.search(summary) or "?" in summary):
            continue
        landed = _LANDED_FOOTNOTE.search(summary)
        if landed and not _RESET.search(summary[:landed.start()]):
            # The mirror can put a completion-only post in its future-event
            # lane. It cannot start a new timer or refresh quota by itself.
            continue
        identity = url.rsplit("/", 1)[-1]
        if not _POST_ID.fullmatch(identity) or url != f"https://x.com/thsottiaux/status/{identity}":
            continue
        if event.get("announcement_state") == "none":
            # A live radar signal event may carry announcement_state="none" while pending
            # verification; accept it only when corroborated by an active live signal matching
            # this exact tweet id (#1246).
            if not (
                event.get("source") == "live"
                and event.get("reset_verification_status") == "pending"
                and active_signal_id == identity
            ):
                continue
        try:
            claimed = _parse_time(event.get("announced_at"))
            posted = datetime.fromtimestamp(((int(identity) >> 22) + X_EPOCH_MS) / 1000, timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        # A mirror may record when it noticed a post, never before the post existed.
        if claimed < posted - MAX_ID_TIME_SKEW:
            continue
        if posted > now + MAX_CLOCK_SKEW or now - posted > MAX_POST_AGE:
            continue
        found.append((posted, identity, summary, url))
    if not found:
        return ()
    newest = max(posted for posted, *_ in found)
    group = sorted(item for item in found if newest - item[0] <= _ANNOUNCEMENT_GROUP)
    # A repeat keeps the first ID. Split only on a distinct, timed next
    # round after a prior deadline or an explicit propagation update.
    second_reset = False
    prior_deadlines: set[datetime] = set()
    seen: set[str] = set()
    for index, (posted, identity, summary, _) in enumerate(group):
        duplicate = identity in seen
        seen.add(identity)
        deadline = stated_time(summary, posted)
        if deadline is None:
            continue
        clause = _SECOND_RESET.search(summary)
        clock = _CLOCK.search(summary)
        if (clause and clock and clock.start() == clause.end() and not _MIDNIGHT.search(summary)
                and deadline > posted and not duplicate and deadline not in prior_deadlines
                and ((prior_deadlines and max(prior_deadlines) <= posted)
                     or summary.lower().startswith("mostly propagated."))):
            group = group[index:]
            second_reset = True
            break
        prior_deadlines.add(deadline)
    start = group[0][0]
    anchors = {identity for _, identity, _, _ in group}
    texts = [(posted, text) for posted, _, text, _ in group]
    # Fill a missing deadline from the original only after the anchor gate.
    # An explicit curated time takes precedence over broader post text.
    originals = {identity: text for _, identity, text, _, _ in posts if identity in anchors}
    original_times = [
        _original_reset_time(originals[identity], posted)
        for posted, identity, text, _ in group
        if identity in originals and stated_time(text, posted) is None
    ]
    # A reply's time counts only when the reply is a plain statement ("Lands by
    # midnight PST."), never a guess ("maybe by 10am PT?").
    texts += [(posted, text) for posted, _, text, _, thread in posts
              if thread & anchors and start <= posted <= start + _ANNOUNCEMENT_GROUP
              and plain_statement(text)]
    statement_times = [stated_time(text, posted) for posted, text in texts]
    deadlines = [t for t in [*statement_times, *original_times] if t]
    stated = sorted(t for t in deadlines if t > newest)
    if not stated and deadlines:
        # An untimed update cannot restart the same round's expired timer.
        stated = [max(deadlines)]
    if not stated and any(announces_today(text) for _, text in texts):
        # "today is a reset" with no time: today in Pacific time, where Tibo posts from.
        stated = [_next_at(start, _PACIFIC, 0, 0)]
    expected = stated[0].isoformat().replace("+00:00", "Z") if stated else None
    anchor_texts = [text for _, _, text, _ in group]
    prior_propagating = any(
        start - timedelta(hours=3) <= done_at <= start
        for done_at in completed_times
    )
    is_consecutive = second_reset or prior_propagating or any(
        _CONSECUTIVE.search(text) for text in anchor_texts)
    first = group[0]
    return (Announcement(f"tibo-x:{first[1]}", first[0].isoformat().replace("+00:00", "Z"), expected, first[3],
                         consecutive=is_consecutive),)


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("timestamp must be UTC ISO-8601")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("non-UTC timestamp")
    return parsed


def _valid_post(entry: object, now: datetime) -> tuple[str, str, datetime] | None:
    """Check ID, immutable original permalink and X Snowflake creation time."""
    if not isinstance(entry, dict):
        return None
    identity, text, url = entry.get("id"), entry.get("text"), entry.get("url")
    if (not isinstance(identity, str) or not _POST_ID.fullmatch(identity)
            or not isinstance(text, str) or len(text) > 8000
            or not isinstance(url, str)
            or url != f"https://x.com/thsottiaux/status/{identity}"):
        return None
    try:
        when = _parse_time(entry.get("at"))
        snowflake_ms = (int(identity) >> 22) + X_EPOCH_MS
        created = datetime.fromtimestamp(snowflake_ms / 1000, timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    if (abs(when - created) > MAX_ID_TIME_SKEW
            or created > now + MAX_CLOCK_SKEW
            or now - created > MAX_POST_AGE):
        return None
    # The source may skew `at` inside tolerance; only the X Snowflake is
    # immutable enough to order replies and timestamp advisory events.
    return identity, text, created


def _global_codex_reset(text: str) -> bool:
    # Reject negations, exceptions, partial scope and trailing clauses by
    # requiring the entire message to match a narrow completion grammar.
    return bool(_UNAMBIGUOUS_GLOBAL_DONE.fullmatch(text.strip()))


def _offer_leads(payload: dict, posts: dict[str, tuple[dict, str, datetime]],
                 now: datetime) -> tuple[OfferLead, ...]:
    """Collect leads from the existing feed, regardless of its reset classifier."""
    found: dict[str, OfferLead] = {}
    candidates = {identity: post[1:] for identity, post in posts.items()}
    for lane in ("radar_context", "events"):
        rows = payload.get(lane)
        if not isinstance(rows, list) or len(rows) > 200:
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if lane == "events":
                if row.get("source") != "live":
                    continue
                row = {**row, "at": row.get("announced_at")}
            checked = _valid_post(row, now)
            if checked is not None:
                identity, text, when = checked
                candidates.setdefault(identity, (text, when))
    for identity, (text, when) in candidates.items():
        model_text = _TYPOGRAPHIC_MODEL_NAME.sub(r"GPT-\1 \2", text)
        models = tuple(dict.fromkeys(
            f"gpt-{version}{f'-{family.lower()}' if family else ''}"
            for version, family in _MODEL_NAME.findall(model_text)))
        # A reported/negated number is not an announced usage multiple. Keep
        # the independent price lead path available without attaching that number.
        usage = (_SUBSCRIPTION_USAGE.search(text)
                 if (plain_statement(text) and not _USAGE_REPORT_OR_NEGATION.search(text)
                     and not _PAIRED_SINGLE_QUOTE.search(text)) else None)
        if usage and models:
            kind = "usage_multiplier"
        elif _OFFER_LANGUAGE.search(text):
            kind = "price_or_credit_change"
            usage = None
        else:
            continue
        found[identity] = OfferLead(
            source_url=f"https://x.com/thsottiaux/status/{identity}",
            published_at=when.isoformat().replace("+00:00", "Z"),
            kind=kind, models_mentioned=models,
            announced_usage_multiple=float(usage[1]) if usage else None,
            excerpt=text[:240],
        )
    return tuple(sorted(found.values(), key=lambda item: item.published_at, reverse=True)[:20])


def parse_feed(payload: object, *, now: datetime | None = None) -> ResetObservation:
    """Return advisory classifications only; ignore invalid/replayed mirror data."""
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() != timedelta(0):
        raise ValueError("now must be UTC")
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return ResetObservation("UNKNOWN", None, (), "unsupported_feed_schema")
    if payload.get("source") != "x-api" or payload.get("stale") is not False:
        return ResetObservation("UNKNOWN", None, (), "source_unverified_or_stale")
    try:
        checked = _parse_time(payload.get("fetched_at"))
    except (TypeError, ValueError):
        return ResetObservation("UNKNOWN", None, (), "invalid_checked_at")
    checked_at = checked.isoformat().replace("+00:00", "Z")
    if checked > now + MAX_CLOCK_SKEW or now - checked > MAX_FEED_AGE:
        return ResetObservation("STALE", checked_at, (), "feed_age_out_of_bounds")
    tweets = payload.get("tweets")
    if not isinstance(tweets, list) or len(tweets) > 200:
        return ResetObservation("UNKNOWN", checked_at, (), "invalid_tweet_list")

    # Parent must pass all the same checks as the child. Validate before indexing,
    # so malformed mirror IDs (e.g. a list) can never raise an exception.
    valid: dict[str, tuple[dict, str, datetime]] = {}
    for entry in tweets:
        record = _valid_post(entry, now)
        if record is not None:
            identity, text, when = record
            valid.setdefault(identity, (entry, text, when))

    events: list[ResetEvent] = []
    for identity, (entry, text, when) in valid.items():
        kind = None
        if entry.get("kind") == "banked" and re.search(r"\bbanked\b", text, re.I):
            kind = "BANKED_ANNOUNCEMENT"
        elif entry.get("explicit_reset_claim") is True and _RESET.search(text):
            # The strict completion allowlist is the *only* completion gate.
            # Broader _DONE matches do not imply a global/account reset.
            if _global_codex_reset(text):
                kind = "RESET_REPORTED_COMPLETE"
            elif _DONE.search(text):
                kind = "RESET_SCOPE_UNVERIFIED"
            elif entry.get("is_reply") is not True and plain_statement(text):
                kind = "RESET_ANNOUNCEMENT"
            else:
                # The mirror's flag alone is not enough: "No reset today" carries it too.
                kind = "POSSIBLE_HINT"
        elif (announces_today(text) and entry.get("is_reply") is not True
              and not (isinstance(entry.get("tease_classification"), dict)
                       and entry["tease_classification"].get("teasing") is True)):
            # The mirror does not flag this wording as an explicit claim, which
            # made every real announcement in October invisible.
            kind = "RESET_ANNOUNCEMENT"
        elif entry.get("kind") == "signal" and entry.get("reset_verification_candidate") is True:
            parent_id = entry.get("in_reply_to_tweet_id")
            parent = valid.get(parent_id) if isinstance(parent_id, str) else None
            # Parent and reply must both be plain statements:
            # "Is today a reset? who knows" / "landing soon? lol" are not.
            if (parent is not None and parent[2] < when
                    and parent[0].get("is_reply") is not True
                    and _RESET.search(parent[1]) and plain_statement(parent[1])
                    and re.search(r"\blanding\b", text, re.I) and plain_statement(text)):
                kind = "RESET_ANNOUNCEMENT"
        elif isinstance(entry.get("tease_classification"), dict):
            if entry["tease_classification"].get("teasing") is True:
                kind = "POSSIBLE_HINT"
        if kind is None:
            continue
        events.append(ResetEvent(
            event_id=f"tibo-x:{identity}",  # stable even if the mirror reclassifies a post
            kind=kind,
            source_url=f"https://x.com/thsottiaux/status/{identity}",
            published_at=when.isoformat().replace("+00:00", "Z"),
            excerpt=text[:240],
            action="REFRESH_QUOTA" if kind == "RESET_REPORTED_COMPLETE" else "PLAN_ONLY",
        ))
    announcing = {event.event_id for event in events if event.kind == "RESET_ANNOUNCEMENT"}
    def thread(entry: dict) -> frozenset[str]:
        """Posts this one replies into; empty for an original post."""
        if entry.get("is_reply") is not True:
            return frozenset()
        return frozenset(str(entry.get(key)) for key in ("in_reply_to_tweet_id", "conversation_id")
                         if isinstance(entry.get(key), str) and _POST_ID.fullmatch(entry[key]))

    posts = [(when, identity, text, f"tibo-x:{identity}" in announcing, thread(entry))
             for identity, (entry, text, when) in valid.items()]
    completed_times = tuple(_parse_time(e.published_at) for e in events if e.action == "REFRESH_QUOTA")
    return ResetObservation("FRESH", checked_at, tuple(events),
                            announcements=_site_announcements(payload.get("events"), now, posts,
                                                              signal=payload.get("signal"),
                                                              completed_times=completed_times),
                            offer_leads=_offer_leads(payload, valid, now))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_feed_worker(*, opener: Callable[..., Any] | None = None,
                       now: datetime | None = None) -> ResetObservation:
    """Internal HTTP worker; caller applies a hard wall-clock deadline."""
    request = urllib.request.Request(
        FEED_URL,
        headers={"Accept": "application/json", "User-Agent": "Nerelan-readonly-reset-observer/1"},
        method="GET",
    )
    deadline = time.monotonic() + MAX_FETCH_SECONDS
    try:
        handler = opener or urllib.request.build_opener(_NoRedirect()).open
        stream = handler(request, timeout=MAX_FETCH_SECONDS)
        with stream as response:
            content_type = response.headers.get("Content-Type", "")
            if "application/json" not in content_type.lower():
                return ResetObservation("UNKNOWN", None, (), "wrong_content_type")
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_FEED_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ResetObservation("UNKNOWN", None, (), "fetch_deadline_exceeded")
                # Tighten the per-read timeout to the remaining total when the
                # socket is reachable. When it is not (CPython 3.13 no longer
                # exposes it here), fetch_feed's outer wall-clock wait still
                # bounds the caller, so the read proceeds instead of giving up.
                socket = getattr(
                    getattr(getattr(response, "fp", None), "raw", None), "_sock", None
                )
                if socket is not None:
                    socket.settimeout(remaining)
                chunk = response.read1(min(8192, MAX_FEED_BYTES - total + 1))
                if time.monotonic() > deadline:
                    return ResetObservation("UNKNOWN", None, (), "fetch_deadline_exceeded")
                if not chunk:
                    break
                total += len(chunk)
                chunks.append(chunk)
        if total > MAX_FEED_BYTES:
            return ResetObservation("UNKNOWN", None, (), "response_too_large")
        return parse_feed(json.loads(b"".join(chunks)), now=now)
    except (OSError, URLError, HTTPError, ValueError, TypeError):
        return ResetObservation("UNKNOWN", None, (), "feed_unavailable_or_invalid")


# A DNS resolver can ignore socket timeouts. Keep at most one daemon worker
# outstanding, so no host caller waits past the 5s deadline and repeated
# polling cannot accumulate blocked DNS threads.
_FETCH_LOCK = threading.Lock()
_FETCH_WORKER: threading.Thread | None = None


# Owner rule 2026-11-07: an announced Codex reset lands within a day, so treat an
# announcement as a reset expected this long after it was posted.
DEFAULT_ASSUMED_RESET_WITHIN = timedelta(hours=24)


def routing_signal(observation: ResetObservation, *, now: datetime,
                   within: timedelta = DEFAULT_ASSUMED_RESET_WITHIN) -> dict[str, Any]:
    """Translate an observation into the router's reset signal.

    The feed gives no reset time. A fresh, validated announcement is read as a
    reset expected ``within`` its post, which lets the router drain Codex to its
    reset buffer before then. A reported completion asks for a quota re-read.
    Anything else is UNKNOWN, which the router treats as no announcement.
    """
    if observation.status != "FRESH":
        return {"state": "STALE" if observation.status == "STALE" else "UNKNOWN",
                "reason": observation.reason}
    def posted(event: ResetEvent) -> datetime:
        return _parse_time(event.published_at)
    # (posted, expected, assumed, id, url) for each announcement the mirror's own
    # events classify. Our reading of Tibo's posts (`events` kinds such as
    # RESET_ANNOUNCEMENT) is advisory display only and never starts a drain.
    candidates = []
    for item in observation.announcements:
        announced_at = _parse_time(item.announced_at)
        stated = _parse_time(item.expected_at) if item.expected_at else None
        candidates.append((announced_at, stated or announced_at + within, stated is None,
                           item.event_id, item.source_url, item.consecutive))
    completed = [e for e in observation.events if e.action == "REFRESH_QUOTA"]
    latest_done = max(completed, key=posted, default=None)
    latest = max(candidates, key=lambda c: c[0], default=None)
    def _done_overrides_latest(done_at: datetime) -> bool:
        if latest is None:
            return True
        announced_at, expected_at, assumed, _, _, consecutive = latest
        if done_at == announced_at:
            return assumed or now >= expected_at
        if done_at < announced_at:
            return False
        # For a consecutive timed future announcement, a late completion post for the
        # prior reset arriving during the initial propagation tail must not cancel drain.
        if consecutive and not assumed and now < expected_at and expected_at > announced_at:
            tail = min(timedelta(hours=3), (expected_at - announced_at) * 0.25)
            return done_at >= announced_at + tail
        return True

    if latest_done is not None and _done_overrides_latest(posted(latest_done)):
        return {"state": "REFRESH_QUOTA", "validated": True, "scope": "global", "kind": "global_reset",
                "expected_reset_at": latest_done.published_at, "announcement_id": latest_done.event_id,
                "source_url": latest_done.source_url}
    if latest is not None and now < latest[1]:
        return {"state": "PLAN_ONLY", "validated": True, "scope": "global", "kind": "global_reset",
                "expected_reset_at": latest[1].isoformat().replace("+00:00", "Z"),
                "announcement_id": latest[3], "source_url": latest[4], "assumed": latest[2],
                "consecutive": latest[5],
                "announced_at": latest[0].isoformat().replace("+00:00", "Z")}
    return {"state": "UNKNOWN", "reason": "no_current_announcement"}


class CodexResetSignalReader:
    """Cached, non-blocking reader for the routing path.

    Routing never waits on the network: a call returns the last translation and,
    when it is older than ``poll_seconds``, starts one background refresh.
    """

    def __init__(self, *, poll_seconds: float = 900.0,
                 within: timedelta = DEFAULT_ASSUMED_RESET_WITHIN,
                 include_resets: bool = True,
                 fetch: Callable[[], ResetObservation] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._poll_seconds = poll_seconds
        self._within = within
        self._include_resets = include_resets
        self._fetch = fetch or fetch_feed
        self._clock = clock
        self._lock = threading.Lock()
        self._observation = ResetObservation("UNKNOWN", None, (), "not_yet_read")
        self._read_at: float | None = None
        self._refreshing = False

    def _refresh(self) -> None:
        try:
            observation = self._fetch()
        except Exception:  # noqa: BLE001 - an advisory source never breaks routing
            observation = ResetObservation("UNKNOWN", None, (), "feed_unavailable_or_invalid")
        with self._lock:
            self._observation, self._read_at, self._refreshing = observation, self._clock(), False

    def __call__(self) -> dict[str, Any]:
        with self._lock:
            due = self._read_at is None or self._clock() - self._read_at >= self._poll_seconds
            if due and not self._refreshing:
                self._refreshing = True
                threading.Thread(target=self._refresh, name="nerelan-codex-reset", daemon=True).start()
            observation = self._observation
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        signal = (routing_signal(observation, now=now, within=self._within)
                  if self._include_resets else {"state": "UNKNOWN", "reason": "reset_watch_disabled"})
        if observation.status in {"FRESH", "STALE"} and observation.checked_at:
            age = now - _parse_time(observation.checked_at)
            if age >= -MAX_CLOCK_SKEW:
                signal["offer_checked_at"] = observation.checked_at
                if observation.status == "STALE" or age > MAX_FEED_AGE:
                    signal["offer_status"] = "STALE"
                else:
                    signal["offer_status"] = "FRESH"
                    signal["offer_leads"] = [asdict(item) for item in observation.offer_leads]
        return signal


def fetch_feed(*, opener: Callable[..., Any] | None = None,
               now: datetime | None = None) -> ResetObservation:
    """Bound the full HTTP operation including DNS/connection establishment.

    A stuck DNS worker may finish later, but its result is discarded and a
    second worker will not start until it exits. No task or quota is mutated.
    """
    global _FETCH_WORKER
    completed = threading.Event()
    result = [ResetObservation("UNKNOWN", None, (), "worker_not_completed")]

    def work() -> None:
        try:
            result[0] = _fetch_feed_worker(opener=opener, now=now)
        except Exception:
            result[0] = ResetObservation("UNKNOWN", None, (), "feed_unavailable_or_invalid")
        finally:
            completed.set()

    with _FETCH_LOCK:
        if _FETCH_WORKER is not None and _FETCH_WORKER.is_alive():
            return ResetObservation("UNKNOWN", None, (), "previous_fetch_still_running")
        worker = threading.Thread(target=work, name="nerelan-reset-feed", daemon=True)
        _FETCH_WORKER = worker
        worker.start()
    if not completed.wait(MAX_FETCH_SECONDS):
        return ResetObservation("UNKNOWN", None, (), "fetch_deadline_exceeded")
    return result[0]
