"""Blocking, provider-free safety tests for Tibo X reset observer (#1246)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest

from reverse_agent.model_access.codex_reset_signals import (
    FEED_URL, MAX_FEED_BYTES, fetch_feed, parse_feed,
)

NOW = datetime(2026, 10, 19, 9, 0, tzinfo=timezone.utc)
X_EPOCH_MS = 1288834974657
POST_TIME = NOW - timedelta(minutes=20)


def post_id(n=1, when=POST_TIME):
    return str(((int(when.timestamp() * 1000) - X_EPOCH_MS) << 22) | n)


def item(n, text, *, kind="candidate", explicit=False, when=POST_TIME, **extra):
    identity = post_id(n, when)
    return {
        "id": identity, "url": f"https://x.com/thsottiaux/status/{identity}",
        "at": when.isoformat().replace("+00:00", "Z"),
        "text": text, "kind": kind, "explicit_reset_claim": explicit, **extra,
    }


def feed(*items, at=NOW-timedelta(minutes=10), stale=False):
    return {"version": 1, "source": "x-api", "stale": stale,
            "fetched_at": at.isoformat().replace("+00:00", "Z"), "tweets": list(items)}


def test_announcement_is_advisory():
    event = parse_feed(feed(item(1, "Global Codex reset landing within 2 hours",
                                 explicit=True)), now=NOW).events[0]
    assert event.kind == "RESET_ANNOUNCEMENT"
    assert event.action == "PLAN_ONLY"
    assert event.source_url.endswith(post_id(1))


def test_full_original_supplies_reset_time_after_curated_anchor_verification():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    posted = datetime(2026, 12, 11, 21, 0, 18, tzinfo=timezone.utc)
    expected = datetime(2026, 12, 12, 4, tzinfo=timezone.utc)
    first = expected - timedelta(minutes=3)
    source = item(1, "Fun fact, 3X usage for GPT-6.3 Astra. Reset lands by 8pm PST.", when=posted)
    payload = feed(source, item(2, "Reset lands by 5pm PST", when=posted), at=first)
    payload["events"] = [{
        "type": "reset", "scope": "global", "preview": False, "confidence": "medium",
        "url": source["url"], "summary": "Fun fact, 3X usage for GPT-6.3 Astra.",
        "announced_at": source["at"], "announcement_state": "none",
        "source": "live", "reset_verification_status": "pending",
    }]
    assert routing_signal(parse_feed(payload, now=first), now=first)["state"] == "UNKNOWN"
    payload["signal"] = {"active": True, "kind": "signal", "tweet_id": source["id"]}
    signal = routing_signal(parse_feed(payload, now=first), now=first)
    assert signal["expected_reset_at"] == "2026-12-12T04:00:00Z"
    assert signal["assumed"] is False
    assert routing_signal(parse_feed(payload, now=expected), now=expected)["state"] == "UNKNOWN"


@pytest.mark.parametrize(("summary", "text", "deadline", "assumed"), [
    ("Global Codex reset arrives at 8pm PST.",
     "The release stream starts at 9pm PST. Global Codex reset arrives at 8pm PST.",
     "2026-12-12T04:00:00Z", False),
    ("Global Codex reset arrives at 8pm PST.", "We announced a global Codex reset.",
     "2026-12-12T04:00:00Z", False),
    ("Global Codex reset.", "The release stream starts at 9pm PST. Global Codex reset arrives at 8pm PST.",
     "2026-12-12T04:00:00Z", False),
    ("Global Codex reset.", "The launch starts at 9pm PST. Global Codex reset is next.",
     "2026-12-12T21:00:18Z", True),
    ("Global Codex reset.", "Reset lands by 8pm PST and the release starts at 9pm PST.",
     "2026-12-12T21:00:18Z", True),
    ("Global Codex reset.", "Global Codex reset is next and the launch stream starts at 9pm PST.",
     "2026-12-12T21:00:18Z", True),
    ("Global Codex reset.", "Reset details will be shared at 9pm PST.",
     "2026-12-12T21:00:18Z", True),
    ("Global Codex reset.", "The Codex reset is scheduled at 8pm PST.",
     "2026-12-12T04:00:00Z", False),
    ("Global Codex reset.", "Reset lands by EOD.",
     "2026-12-12T07:59:00Z", False),
    ("Global Codex reset.", "Tomorrow, we reset again. Reset lands by EOD.",
     "2026-12-12T21:00:18Z", True),
])
def test_original_uses_only_an_unambiguous_reset_deadline(summary, text, deadline, assumed):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    posted = datetime(2026, 12, 11, 21, 0, 18, tzinfo=timezone.utc)
    now = datetime(2026, 12, 12, 3, 57, tzinfo=timezone.utc)
    source = item(1, text, when=posted)
    payload = feed(source, at=now)
    payload['events'] = [{
        'type': 'reset', 'scope': 'global', 'preview': False, 'confidence': 'medium',
        'url': source['url'], 'summary': summary, 'announced_at': source['at'],
        'announcement_state': 'announced',
    }]
    signal = routing_signal(parse_feed(payload, now=now), now=now)
    assert signal["expected_reset_at"] == deadline
    assert signal["assumed"] is assumed


@pytest.mark.parametrize("greeting", ["Happy GPT-6.3 Astra day. ", "Happy GPT-6.3 Astra day\n"])
def test_mirror_label_does_not_turn_completion_only_post_into_new_reset_timer(greeting):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    announced = datetime(2026, 12, 11, 21, 0, 18, tzinfo=timezone.utc)
    deadline = "2026-12-12T04:00:00Z"
    now = datetime(2026, 12, 12, 4, 12, tzinfo=timezone.utc)
    first = item(1, "Announcing 3x usage. Reset lands by 8pm PST.", when=announced)
    done = item(2, greeting + "Reset landed. https://t.co/Example", when=now)
    common = {"type": "reset", "scope": "global", "preview": False, "confidence": "medium",
              "announcement_state": "announced"}
    payload = {**feed(first, done, at=now), "events": [
        {**common, "url": first["url"], "summary": "Announcing 3x usage.", "announced_at": first["at"]},
        {**common, "url": done["url"], "summary": done["text"], "announced_at": done["at"]},
    ]}
    report = parse_feed(payload, now=now)
    assert report.announcements[0].expected_at == deadline
    assert routing_signal(report, now=now)["state"] == "UNKNOWN"


def test_market_offers_are_discovered_without_affecting_reset_signals():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    usage = item(1, "We are launching GPT-6.3 Astra with 3X the usage on paid plans.")
    paid = item(2, "Fast mode at no extra charge through Dec 31 for Business.")
    forged = {**item(3, "70% off API prices"), "url": "https://x.com/other/status/" + post_id(3)}
    legacy = item(4, "15% off API prices through Friday")
    archived = {**legacy, "source": "live", "announced_at": legacy["at"]}
    hidden = item(5, "GPT-6.4 Astra has 2.5x more usage.")
    report = parse_feed({**feed(usage, forged), "events": [archived],
                         "radar_context": [usage, paid, hidden]}, now=NOW)
    assert len(report.offer_leads) == 4
    by_post = {row.source_url: row for row in report.offer_leads}
    assert by_post[usage["url"]].models_mentioned == ("gpt-6.3-astra",)
    assert by_post[usage["url"]].announced_usage_multiple == 3
    assert by_post[hidden["url"]].announced_usage_multiple == 2.5
    assert by_post[paid["url"]].kind == by_post[legacy["url"]].kind == "price_or_credit_change"
    assert all(row.verification == "unverified" for row in by_post.values())
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


@pytest.mark.parametrize("name", [
    "GPT-6.3 Astra",
    "GPT\u20116.3\u202fAstra",
    "GPT\u20106.3\u00a0Astra",
    "GPT\u20136.3 Astra",
])
def test_offer_known_model_accepts_typographic_separators_without_changing_evidence(name):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    post = item(1, f"{name} has 3x the usage on paid plans.")
    report = parse_feed(feed(post), now=NOW)
    offer, = report.offer_leads
    assert offer.models_mentioned == ("gpt-6.3-astra",)
    assert offer.excerpt == post["text"]
    assert offer.source_url == post["url"]
    assert offer.announced_usage_multiple == 3
    assert offer.verification == "unverified"
    assert report.announcements == ()
    assert routing_signal(report, now=NOW) == {
        "state": "UNKNOWN", "reason": "no_current_announcement"
    }


@pytest.mark.parametrize("name", [
    "GPT\u20116.3 Terra",
    "GPT\u20116.3 Astra-Future",
    "GPT\u20116.3",
])
def test_offer_typographic_unknown_does_not_create_a_model_alias(name):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    # Retain the public price lead and its text without inventing a model ID.
    post = item(1, f"{name} has 15% off API prices through Friday.")
    report = parse_feed(feed(post), now=NOW)
    offer, = report.offer_leads
    assert offer.models_mentioned == ()
    assert offer.excerpt == post["text"]
    assert offer.verification == "unverified"
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


@pytest.mark.parametrize("trailing_text", [
    "GPT\u20116.3 Astra+ has 3x the usage.",
    "GPT\u20116.3 Astra\u2212Mini has 3x the usage.",
    "GPT\u20116.3 Astra Future has 3x the usage.",
    "GPT\u20116.3\u2028Astra has 3x the usage.",
    "GPT\u20116.3 Astra has 3x\u2028the usage.",
    '\u201cGPT\u20116.3 Astra has 3x the usage.\u201d',
    "GPT\u20116.3 Astra does not have 3x the usage.",
    "GPT\u20116.3 Astra doesn't have 3x the usage.",
    "Some reports claim GPT\u20116.3 Astra has 3x the usage.",
])
def test_ambiguous_typographic_offer_does_not_publish_a_usage_multiple(trailing_text):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    report = parse_feed(feed(item(1, trailing_text)), now=NOW)
    assert report.offer_leads == ()
    assert report.announcements == ()
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


def test_ambiguous_usage_does_not_remove_a_separate_price_lead():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    post = item(1, "GPT\u20116.3 Astra does not have 3x the usage. "
                   "Separately, 15% off API prices through Friday.")
    report = parse_feed(feed(post), now=NOW)
    offer, = report.offer_leads
    assert offer.kind == "price_or_credit_change"
    assert offer.announced_usage_multiple is None
    assert offer.excerpt == post["text"]
    assert offer.verification == "unverified"
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


@pytest.mark.parametrize(("left", "right", "contraction"), [
    ("'", "'", "We're"),
    ("\u2018", "\u2019", "We\u2019re"),
])
@pytest.mark.parametrize("has_contraction", [False, True])
@pytest.mark.parametrize("separate_price", [False, True])
def test_single_quoted_usage_does_not_publish_a_multiplier(left, right, contraction, has_contraction, separate_price):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    body = (f"{contraction} launching GPT\u20116.3 Astra with 3x the usage."
            if has_contraction else "GPT\u20116.3 Astra has 3x the usage.")
    post = item(1, left + body + right + (
        " Separately, 15% off API prices through Friday." if separate_price else ""))
    report = parse_feed(feed(post), now=NOW)
    if separate_price:
        offer, = report.offer_leads
        assert offer.kind == "price_or_credit_change"
        assert offer.announced_usage_multiple is None
        assert offer.models_mentioned == ("gpt-6.3-astra",)
        assert offer.excerpt == post["text"]
        assert offer.source_url == post["url"]
        assert offer.verification == "unverified"
    else:
        assert report.offer_leads == ()
    assert report.events == report.announcements == ()
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


@pytest.mark.parametrize("text", [
    "We're launching GPT\u20116.3 Astra with 3x the usage.",
    "We\u2019re launching GPT\u20116.3 Astra with 3x the usage.",
    "We're increasing developers' access: GPT\u20116.3 Astra has 3x the usage.",
    "We\u2019re increasing developers\u2019 access: GPT\u20116.3 Astra has 3x the usage.",
])
def test_ordinary_apostrophes_do_not_hide_a_positive_offer(text):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    post = item(1, text)
    report = parse_feed(feed(post), now=NOW)
    offer, = report.offer_leads
    assert offer.kind == "usage_multiplier"
    assert offer.models_mentioned == ("gpt-6.3-astra",)
    assert offer.announced_usage_multiple == 3
    assert offer.excerpt == post["text"]
    assert offer.source_url == post["url"]
    assert offer.verification == "unverified"
    assert report.events == report.announcements == ()
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


def test_typographic_usage_for_known_model_with_official_announcement_word_order():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    post = item(1, "Fun fact, 3X usage for GPT\u20116.3\u202fAstra.")
    report = parse_feed(feed(post), now=NOW)
    offer, = report.offer_leads
    assert offer.models_mentioned == ("gpt-6.3-astra",)
    assert offer.announced_usage_multiple == 3
    assert offer.excerpt == post["text"]
    assert offer.verification == "unverified"
    assert report.events == report.announcements == ()
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


def test_existing_ascii_model_without_family_still_emits_advisory():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    report = parse_feed(feed(item(1, "GPT-6.3 has 3x the usage on paid plans.")), now=NOW)
    offer, = report.offer_leads
    assert offer.models_mentioned == ("gpt-6.3",)
    assert offer.verification == "unverified"
    assert routing_signal(report, now=NOW)["state"] == "UNKNOWN"


def test_offer_only_poll_ages_out_without_enabling_quota_reset():
    from reverse_agent.model_access.codex_reset_signals import CodexResetSignalReader

    report = parse_feed(feed(
        item(1, "We have reset limits for all Codex users", explicit=True),
        item(2, "GPT-6.3 Astra has 3x the usage on paid plans"),
    ), now=NOW)
    assert report.events[0].action == "REFRESH_QUOTA"
    now = [NOW.timestamp()]
    reader = CodexResetSignalReader(include_resets=False, fetch=lambda: report, clock=lambda: now[0],
                                    poll_seconds=7200)
    reader._refresh()
    signal = reader()
    assert signal["state"] == "UNKNOWN"
    assert signal["offer_leads"][0]["announced_usage_multiple"] == 3
    assert signal["offer_status"] == "FRESH"
    assert signal["offer_checked_at"] == report.checked_at
    now[0] += 3600
    signal = reader()
    assert signal["state"] == "UNKNOWN"
    assert signal["offer_status"] == "STALE"
    assert signal["offer_checked_at"] == report.checked_at
    assert "offer_leads" not in signal


def test_completed_global_codex_reset_only_requests_real_quota_refresh():
    result = parse_feed(feed(item(2, "We have reset limits for all Codex users",
                                  explicit=True)), now=NOW)
    assert result.status == "FRESH"
    assert result.events[0].kind == "RESET_REPORTED_COMPLETE"
    assert result.events[0].action == "REFRESH_QUOTA"
    assert all(x.action != "DISPATCH" for x in result.events)


def test_allowlisted_global_reset_completion_forms_really_refresh():
    posts = (
        item(31, "Global Codex limits reset complete", explicit=True),
        item(32, "Global Codex quotas reset is completed", explicit=True),
    )
    result = parse_feed(feed(*posts), now=NOW)
    assert [x.kind for x in result.events] == [
        "RESET_REPORTED_COMPLETE", "RESET_REPORTED_COMPLETE"
    ]
    assert all(x.action == "REFRESH_QUOTA" for x in result.events)


def test_personal_banked_and_missing_codex_scope_are_not_global():
    posts = (
        item(3, "My personal Codex quota has been reset", explicit=True),
        item(4, "We have reset banked Codex credits for everyone", explicit=True),
        item(5, "We have reset usage limits for all users", explicit=True),
    )
    result = parse_feed(feed(*posts), now=NOW)
    assert len(result.events) == 3
    assert {x.kind for x in result.events} == {"RESET_SCOPE_UNVERIFIED"}
    assert all(x.action == "PLAN_ONLY" for x in result.events)


def test_negated_or_pending_reset_is_never_completed():
    posts = (
        item(33, "Not all Codex users have been reset yet", explicit=True),
        item(34, "We have not reset every Codex user", explicit=True),
        item(35, "Global Codex reset is still pending: it has been reset soon", explicit=True),
    )
    result = parse_feed(feed(*posts), now=NOW)
    assert len(result.events) == 3
    assert all(e.kind != "RESET_REPORTED_COMPLETE" for e in result.events)
    assert all(e.action == "PLAN_ONLY" for e in result.events)


def test_codex_exclusion_and_partial_scope_never_refresh():
    posts = (
        item(36, "We have reset all products except Codex", explicit=True),
        item(37, "Almost all Codex users have been reset", explicit=True),
        item(38, "We have reset limits for all Codex users except Pro", explicit=True),
        item(39, "We have reset limits for all Codex users, but it is incomplete", explicit=True),
    )
    result = parse_feed(feed(*posts), now=NOW)
    assert len(result.events) == 4
    assert all(x.kind != "RESET_REPORTED_COMPLETE" for x in result.events)
    assert all(x.action == "PLAN_ONLY" for x in result.events)


def test_banked_grant_remains_distinct_from_personal_limits():
    events = parse_feed(feed(item(6, "Loading a banked reset in paid accounts",
                                  kind="banked")), now=NOW).events
    assert len(events) == 1
    assert events[0].kind == "BANKED_ANNOUNCEMENT"
    assert events[0].action == "PLAN_ONLY"


def test_reply_requires_valid_original_parent():
    parent = item(7, "Day 13: Codex global reset")
    child = item(8, "Landing sometime today", kind="signal",
                 when=POST_TIME + timedelta(minutes=1),
                 reset_verification_candidate=True, in_reply_to_tweet_id=parent["id"])
    malformed_parent = {**parent, "url": "https://malicious.example/status/" + parent["id"]}
    assert len(parse_feed(feed(parent, child), now=NOW).events) == 2-1 # child only
    assert not parse_feed(feed(malformed_parent, child), now=NOW).events
    stale_parent = {**parent, "at": "2026-10-01T10:00:00Z"}
    assert not parse_feed(feed(stale_parent, child), now=NOW).events


def test_reply_parent_must_be_older_than_reply():
    younger_parent = item(40, "Codex global reset", when=POST_TIME + timedelta(minutes=2))
    older_reply = item(41, "Landing today", kind="signal",
                       reset_verification_candidate=True,
                       in_reply_to_tweet_id=younger_parent["id"])
    assert parse_feed(feed(younger_parent, older_reply), now=NOW).events == ()
    same_time_parent = item(42, "Codex global reset")
    same_time_reply = item(43, "Landing today", kind="signal",
                           reset_verification_candidate=True,
                           in_reply_to_tweet_id=same_time_parent["id"])
    assert parse_feed(feed(same_time_parent, same_time_reply), now=NOW).events == ()


def test_timestamp_skew_cannot_reverse_x_snowflake_reply_order():
    parent = item(50, "Global Codex reset", when=POST_TIME + timedelta(minutes=2))
    child = item(51, "Landing now", kind="signal",
                 reset_verification_candidate=True, in_reply_to_tweet_id=parent["id"])
    # Both claimed timestamps are within 5m of their Snowflakes, but the
    # mirror can make the truly newer parent *appear* earlier than the reply.
    parent["at"] = (POST_TIME - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    child["at"] = (POST_TIME + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    assert not parse_feed(feed(parent, child), now=NOW).events


def test_spoofed_original_url_and_unhashable_id_do_not_throw():
    a = item(9, "Global Codex reset landing", explicit=True)
    assert parse_feed(feed({**a, "url": "https://evil.example/status/x"}), now=NOW).events == ()
    out = parse_feed(feed({"id": [], "text": "global Codex reset", "url": "x"}), now=NOW)
    assert out.status == "FRESH" and out.events == ()
    assert parse_feed(feed({"id": {"bad": "key"}}), now=NOW).events == ()


def test_replayed_snowflake_cannot_receive_forged_new_timestamp():
    old = item(10, "We have reset Codex for all users", explicit=True,
               when=NOW - timedelta(days=30))
    old["at"] = POST_TIME.isoformat().replace("+00:00", "Z")
    assert parse_feed(feed(old), now=NOW).events == ()


def test_stale_future_and_bad_feed_fail_closed():
    assert parse_feed(feed(at=NOW-timedelta(hours=2)), now=NOW).status == "STALE"
    assert parse_feed(feed(stale=True), now=NOW).status == "UNKNOWN"
    assert parse_feed({"version": 2}, now=NOW).events == ()
    assert parse_feed(feed(at=NOW+timedelta(hours=1)), now=NOW).status == "STALE"


def test_event_id_deduped_by_original_post_even_on_reclassification():
    a = item(11, "We have reset for all Codex users", explicit=True)
    reclassified = {**a, "kind": "codex", "explicit_reset_claim": False,
                    "tease_classification": {"teasing": True}}
    result = parse_feed(feed(a, reclassified), now=NOW)
    assert len(result.events) == 1
    assert result.events[0].event_id == "tibo-x:" + post_id(11)
    second = parse_feed(feed(reclassified), now=NOW).events[0]
    assert second.event_id == result.events[0].event_id


def test_only_contextual_verified_reply_promoted():
    parent = item(12, "Day 13 / Codex reset")
    child = item(13, "Landing today", kind="signal",
                 when=POST_TIME + timedelta(minutes=1), reset_verification_candidate=True,
                 in_reply_to_tweet_id=parent["id"])
    stranger = item(14, "Landing today", kind="signal", reset_verification_candidate=True,
                    in_reply_to_tweet_id=post_id(666))
    events = parse_feed(feed(parent, child, stranger), now=NOW).events
    assert [x.event_id for x in events] == [
        "tibo-x:" + post_id(13, POST_TIME + timedelta(minutes=1))
    ]


class FakeResponse(BytesIO):
    def __init__(self, blob: bytes, content_type="application/json"):
        super().__init__(blob)
        self.headers = {"Content-Type": content_type}


def test_bounded_fetch_without_secrets_or_provider_calls():
    def opener(request, *, timeout):
        assert request.full_url == FEED_URL and request.get_method() == "GET"
        assert timeout == 5
        assert "Authorization" not in request.headers and "Cookie" not in request.headers
        return FakeResponse(json.dumps(feed()).encode())
    assert fetch_feed(opener=opener, now=NOW).status == "FRESH"
    assert fetch_feed(opener=lambda *a, **k: FakeResponse(b"x"*(MAX_FEED_BYTES+1)),
                      now=NOW).reason == "response_too_large"
    assert fetch_feed(opener=lambda *a, **k: FakeResponse(b"{}","text/html"),
                      now=NOW).reason == "wrong_content_type"
    assert fetch_feed(opener=lambda *a, **k: (_ for _ in ()).throw(OSError("down")),
                      now=NOW).status == "UNKNOWN"


def test_dns_like_open_stall_does_not_block_host_or_spawn_more_workers(monkeypatch):
    import threading
    import time
    from reverse_agent.model_access import codex_reset_signals as mod

    opened = threading.Event()
    release = threading.Event()

    def slow_open(request, *, timeout):
        opened.set()
        release.wait(1.0)
        return FakeResponse(json.dumps(feed()).encode())

    monkeypatch.setattr(mod, "MAX_FETCH_SECONDS", 0.025)
    started = time.perf_counter()
    first = fetch_feed(opener=slow_open, now=NOW)
    assert first.reason == "fetch_deadline_exceeded"
    assert time.perf_counter() - started < 0.25
    assert opened.is_set()
    second = fetch_feed(opener=slow_open, now=NOW)
    assert second.reason == "previous_fetch_still_running"
    release.set()
    # Clean up this finite fake worker to avoid making later tests observe a
    # deliberately in-flight fetch. Production DNS can remain blocked safely.
    mod._FETCH_WORKER.join(timeout=1.0)


def test_fetch_respects_deadline_even_when_chunks_are_dribbled(monkeypatch):
    t = [100.0]
    from reverse_agent.model_access import codex_reset_signals as mod

    def ticking():
        t[0] += 0.6
        return t[0]

    monkeypatch.setattr(mod.time, "monotonic", ticking)
    class InfiniteResponse(FakeResponse):
        def __init__(self):
            super().__init__(b"")
        def read1(self, n=-1):
            return b"a"

    result = fetch_feed(opener=lambda *a, **k: InfiniteResponse(), now=NOW)
    assert result.status == "UNKNOWN"
    assert result.reason == "fetch_deadline_exceeded"


# --- routing translation (Owner rule 2026-11-07: an announced reset lands within a day)

from datetime import datetime as _dt, timedelta as _td, timezone as _tz
import threading as _threading


from reverse_agent.model_access.codex_reset_signals import (
    CodexResetSignalReader,
    ResetEvent,
    Announcement,
    ResetObservation,
    routing_signal,
)
from reverse_agent.platform_v1.routing_inputs import reset_decision

_POSTED = _dt(2026, 11, 7, 12, tzinfo=_tz.utc)


def _event(kind, at=_POSTED, action="PLAN_ONLY", ident="1"):
    return ResetEvent(f"tibo-x:{ident}", kind, f"https://x.com/thsottiaux/status/{ident}",
                      at.isoformat().replace("+00:00", "Z"), "text", action)


def _fresh(*events):
    """A feed whose mirror events classified each RESET_ANNOUNCEMENT as a global reset."""
    announcements = tuple(Announcement(e.event_id, e.published_at, None, e.source_url)
                          for e in events if e.kind == "RESET_ANNOUNCEMENT")
    return ResetObservation("FRESH", "2026-11-07T12:00:00Z", tuple(events), announcements=announcements)


def test_our_reading_of_a_post_alone_never_drains():
    # Owner decision 2026-11-08 (#1400): only the mirror's own events can trigger.
    text_only = ResetObservation("FRESH", "2026-11-07T12:00:00Z", (_event("RESET_ANNOUNCEMENT"),))
    assert routing_signal(text_only, now=_POSTED + _td(hours=1))["state"] == "UNKNOWN"


def test_an_announcement_is_read_as_a_reset_within_a_day():
    signal = routing_signal(_fresh(_event("RESET_ANNOUNCEMENT")), now=_POSTED + _td(hours=2))
    assert signal["state"] == "PLAN_ONLY" and signal["validated"] is True and signal["assumed"] is True
    assert signal["expected_reset_at"] == "2026-11-08T12:00:00Z"
    decision = reset_decision(signal, now=(_POSTED + _td(hours=2)).timestamp(), weekly_remaining=.26)
    assert decision["drain"] is True


def test_an_announcement_older_than_the_window_stops_draining():
    signal = routing_signal(_fresh(_event("RESET_ANNOUNCEMENT")), now=_POSTED + _td(hours=25))
    assert signal["state"] == "UNKNOWN"
    assert reset_decision(signal, now=(_POSTED + _td(hours=25)).timestamp(), weekly_remaining=.26)["drain"] is False


def test_the_window_is_an_owner_knob():
    signal = routing_signal(_fresh(_event("RESET_ANNOUNCEMENT")), now=_POSTED + _td(hours=30), within=_td(hours=48))
    assert signal["state"] == "PLAN_ONLY"


def test_a_reported_completion_asks_for_a_quota_reread():
    signal = routing_signal(_fresh(_event("RESET_ANNOUNCEMENT"),
                                   _event("RESET_REPORTED_COMPLETE", _POSTED + _td(hours=3), "REFRESH_QUOTA", "2")),
                            now=_POSTED + _td(hours=4))
    assert signal["state"] == "REFRESH_QUOTA"


def test_a_newer_announcement_after_a_completion_drains_again():
    signal = routing_signal(_fresh(_event("RESET_REPORTED_COMPLETE", _POSTED, "REFRESH_QUOTA", "2"),
                                   _event("RESET_ANNOUNCEMENT", _POSTED + _td(hours=2), ident="3")),
                            now=_POSTED + _td(hours=3))
    assert signal["state"] == "PLAN_ONLY"


@pytest.mark.parametrize("kind", ["POSSIBLE_HINT", "BANKED_ANNOUNCEMENT", "RESET_SCOPE_UNVERIFIED"])
def test_hints_banked_and_unverified_scope_never_drain(kind):
    assert routing_signal(_fresh(_event(kind)), now=_POSTED)["state"] == "UNKNOWN"


@pytest.mark.parametrize("status", ["STALE", "UNKNOWN"])
def test_an_unusable_feed_is_no_announcement(status):
    signal = routing_signal(ResetObservation(status, None, (_event("RESET_ANNOUNCEMENT"),), "x"), now=_POSTED)
    assert signal["state"] in {"STALE", "UNKNOWN"}
    assert reset_decision(signal, now=_POSTED.timestamp(), weekly_remaining=.26)["drain"] is False


def test_the_reader_never_blocks_routing_on_the_network():
    release = _threading.Event()

    def slow_fetch():
        release.wait(5)
        return _fresh(_event("RESET_ANNOUNCEMENT"))

    clock = {"now": _POSTED.timestamp() + 60}
    reader = CodexResetSignalReader(fetch=slow_fetch, clock=lambda: clock["now"])
    assert reader()["state"] == "UNKNOWN"  # returned at once while the fetch is pending
    release.set()
    for _ in range(100):
        if reader()["state"] == "PLAN_ONLY":
            break
        _threading.Event().wait(.02)
    assert reader()["state"] == "PLAN_ONLY"


def test_the_reader_polls_at_most_once_per_interval_and_survives_errors():
    calls = []

    def fetch():
        calls.append(1)
        raise OSError("down")

    clock = {"now": 1_000.0}
    reader = CodexResetSignalReader(fetch=fetch, clock=lambda: clock["now"], poll_seconds=900)
    reader()
    for _ in range(100):
        if calls:
            break
        _threading.Event().wait(.01)
    _threading.Event().wait(.05)
    reader()
    assert len(calls) == 1
    clock["now"] += 901
    reader()
    for _ in range(100):
        if len(calls) == 2:
            break
        _threading.Event().wait(.01)
    assert len(calls) == 2 and reader()["state"] == "UNKNOWN"


def test_a_real_response_without_a_reachable_socket_is_read(monkeypatch):
    """The Python 3.13 failure: the observer gave up whenever it could not reach the socket."""
    import io
    from reverse_agent.model_access import codex_reset_signals as module

    body = json.dumps({"version": 1, "source": "x-api", "stale": False,
                       "fetched_at": _POSTED.isoformat().replace("+00:00", "Z"), "tweets": []}).encode()

    class Response(io.BytesIO):
        headers = {"Content-Type": "application/json"}

        def read1(self, size=-1):
            return self.read(size)

    monkeypatch.setattr(module.urllib.request, "build_opener",
                        lambda *a: type("O", (), {"open": staticmethod(lambda req, timeout: Response(body))})())
    observation = module._fetch_feed_worker(now=_POSTED)
    assert observation.status == "FRESH"


# --- stated times and Tibo's real announcement shape (October 2026) -----------

from reverse_agent.model_access.codex_reset_signals import parse_feed, stated_time


def _snowflake(at):
    """A post id whose X Snowflake time is `at`, as the validator requires."""
    return str((int(at.timestamp() * 1000) - 1288834974657) << 22)


def _post(at, text, *, reply=False, **extra):
    ident = _snowflake(at)
    return {"id": ident, "url": f"https://x.com/thsottiaux/status/{ident}", "text": text,
            "at": at.isoformat().replace("+00:00", "Z"), "is_reply": reply, "kind": "other",
            "explicit_reset_claim": False, **extra}


def _feed(now, tweets, events=()):
    return {"version": 1, "source": "x-api", "stale": False,
            "fetched_at": now.isoformat().replace("+00:00", "Z"), "tweets": list(tweets), "events": list(events)}


_ANNOUNCED = _dt(2026, 10, 28, 2, 42, 53, tzinfo=_tz.utc)


@pytest.mark.parametrize("text,expected", [
    ("Lands by midnight PST.", _dt(2026, 10, 28, 7, tzinfo=_tz.utc)),   # PDT in October
    ("at 10am PT", _dt(2026, 10, 28, 17, tzinfo=_tz.utc)),
    ("by 18:00 UTC", _dt(2026, 10, 28, 18, tzinfo=_tz.utc)),
    ("in 2 hours", _ANNOUNCED + _td(hours=2)),
    ("in an hour", _ANNOUNCED + _td(hours=1)),
])
def test_stated_times_are_read_relative_to_the_post(text, expected):
    assert stated_time(text, _ANNOUNCED) == expected


@pytest.mark.parametrize("text", ["midnight", "reset at noon", "by 25:00 UTC", "at 13pm PT", "in 99 hours"])
def test_vague_or_impossible_times_are_not_guessed(text):
    assert stated_time(text, _ANNOUNCED) is None


def test_the_october_28_thread_drains_until_the_stated_midnight():
    tweets = [_post(_ANNOUNCED, "Day 23/ Much requested plugins. Just kidding, today is a reset."),
              _post(_ANNOUNCED + _td(seconds=45), "Lands by midnight PST.", reply=True)]
    # The real feed classified the reply at 06:35 UTC; that event is the trigger.
    events = [_mirror_event(_ANNOUNCED + _td(seconds=45), _dt(2026, 10, 28, 6, 35, 38, tzinfo=_tz.utc),
                            summary="Lands by midnight PST.")]
    now = _dt(2026, 10, 28, 6, 36, tzinfo=_tz.utc)
    assert routing_signal(parse_feed(_feed(now, tweets), now=now), now=now)["state"] == "UNKNOWN"
    signal = routing_signal(parse_feed(_feed(now, tweets, events), now=now), now=now)
    assert signal["state"] == "PLAN_ONLY" and signal["assumed"] is False
    assert signal["expected_reset_at"] == "2026-10-28T07:00:00Z"
    later = _dt(2026, 10, 28, 7, 5, tzinfo=_tz.utc)
    assert routing_signal(parse_feed(_feed(later, tweets, events), now=later), now=later)["state"] == "UNKNOWN"


def test_today_without_a_time_ends_at_pacific_midnight_not_a_day_later():
    posted = _dt(2026, 10, 26, 5, 21, tzinfo=_tz.utc)
    text = "Day 21/ Wonder what happens the remaining seven days. But today is a reset."
    tweets = [_post(posted, text)]
    events = [_mirror_event(posted, _dt(2026, 10, 26, 6, 8, 46, tzinfo=_tz.utc), summary=text)]
    now = _dt(2026, 10, 26, 6, 10, tzinfo=_tz.utc)
    signal = routing_signal(parse_feed(_feed(now, tweets, events), now=now), now=now)
    assert signal["expected_reset_at"] == "2026-10-26T07:00:00Z"


@pytest.mark.parametrize("text", ["Is today a reset?", "today is not a reset", "Tomorrow is a reset day maybe"])
def test_questions_and_negations_are_not_announcements(text):
    now = _ANNOUNCED + _td(minutes=1)
    assert routing_signal(parse_feed(_feed(now, [_post(_ANNOUNCED, text)]), now=now), now=now)["state"] == "UNKNOWN"


# #1400 review at 95fa66a6: a hedge list let teases, retractions and hearsay through.
@pytest.mark.parametrize("text", [
    "Today is a reset... NOT", "Today is a reset. Not.", "Today is a reset. April fools.",
    "Today is a reset. Haha", "Today is a reset. Or is it", "Today is a reset. Kidding.",
    "Today is a reset… not", "today is a reset (not)", "Today is a reset.\nNot really",
    "I heard today is a reset.", "Some say today is a reset.", "They think today is a reset.",
    "Nobody believes today is a reset.", "Plot twist: today is a reset.", "Today is a reset for Pro users.",
])
def test_teases_retractions_and_hearsay_are_not_announcements(text):
    now = _ANNOUNCED + _td(minutes=1)
    assert routing_signal(parse_feed(_feed(now, [_post(_ANNOUNCED, text)]), now=now), now=now)["state"] == "UNKNOWN"


@pytest.mark.parametrize("text", ["But today is a reset.", "So today is a reset!", "Just kidding, today is a reset.",
                                  "Day 21/ Wonder what happens next. But today is a reset."])
def test_plain_first_hand_posts_still_need_the_mirrors_event(text):
    assert announces_today(text) is True  # still read, for the reset time only
    now = _ANNOUNCED + _td(minutes=1)
    post = _post(_ANNOUNCED, text)
    assert routing_signal(parse_feed(_feed(now, [post]), now=now), now=now)["state"] == "UNKNOWN"
    events = [_mirror_event(_ANNOUNCED, _ANNOUNCED, summary=text)]
    assert routing_signal(parse_feed(_feed(now, [post], events), now=now), now=now)["state"] == "PLAN_ONLY"


@pytest.mark.parametrize("text", ["No reset today", "We will not reset limits", "Is a Codex reset coming? maybe"])
def test_the_mirrors_explicit_flag_alone_does_not_announce(text):
    now = _ANNOUNCED + _td(minutes=1)
    tweets = [_post(_ANNOUNCED, text, explicit_reset_claim=True)]
    assert routing_signal(parse_feed(_feed(now, tweets), now=now), now=now)["state"] == "UNKNOWN"


def test_a_landing_reply_under_a_hedged_parent_does_not_announce():
    parent = _post(_ANNOUNCED, "Is today a reset? who knows")
    reply = _post(_ANNOUNCED + _td(minutes=1), "landing soon? lol", reply=True, kind="signal",
                  reset_verification_candidate=True, in_reply_to_tweet_id=parent["id"])
    now = _ANNOUNCED + _td(minutes=2)
    assert routing_signal(parse_feed(_feed(now, [parent, reply]), now=now), now=now)["state"] == "UNKNOWN"


def test_a_hedged_reply_time_does_not_set_the_reset_time():
    announcement = _post(_ANNOUNCED, "Just kidding, today is a reset.")
    guess = _post(_ANNOUNCED + _td(minutes=1), "maybe in 48 hours?", reply=True,
                  in_reply_to_tweet_id=announcement["id"])
    now = _ANNOUNCED + _td(minutes=2)
    events = [_mirror_event(_ANNOUNCED, _ANNOUNCED, summary=announcement["text"])]
    signal = routing_signal(parse_feed(_feed(now, [announcement, guess], events), now=now), now=now)
    assert signal["expected_reset_at"] == "2026-10-28T07:00:00Z"  # Pacific midnight, not +48h


def test_the_feeds_own_reset_events_count_and_banked_ones_do_not():
    ident = _snowflake(_ANNOUNCED)
    event = {"type": "reset", "scope": "global", "reset_kind": None, "preview": False, "confidence": "medium",
             "announcement_state": "announced", "url": f"https://x.com/thsottiaux/status/{ident}",
             "announced_at": _ANNOUNCED.isoformat().replace("+00:00", "Z"), "summary": "By midnight PST"}
    now = _ANNOUNCED + _td(minutes=1)
    assert routing_signal(parse_feed(_feed(now, [], [event]), now=now), now=now)["state"] == "PLAN_ONLY"
    for change in ({"reset_kind": "banked"}, {"scope": "account"}, {"confidence": "low"},
                   {"announcement_state": "none"}, {"url": "https://example.com/x"}, {"preview": True}):
        observation = parse_feed(_feed(now, [], [{**event, **change}]), now=now)
        assert routing_signal(observation, now=now)["state"] == "UNKNOWN", change


# --- review of 5666878: hedged posts, unrelated replies, mirror times, DST -----

from reverse_agent.model_access.codex_reset_signals import _USZone, announces_today


@pytest.mark.parametrize("text", [
    "What if today is a reset?", "Who said today is a reset?", "If today is a reset, nobody told me.",
    "today is a reset?", "Rumor: today is the reset. Not true.", "Today is a reset. Just kidding.",
    "Maybe today is a reset", "Today is not a reset", "I would love it if today is a reset.",
])
def test_hedged_questioned_or_retracted_posts_never_announce(text):
    assert announces_today(text) is False
    now = _ANNOUNCED + _td(minutes=1)
    assert routing_signal(parse_feed(_feed(now, [_post(_ANNOUNCED, text)]), now=now), now=now)["state"] == "UNKNOWN"


@pytest.mark.parametrize("text", [
    "Just kidding, today is a reset.", "But today is a reset.", "Today is a reset!",
    "Day 23/ Much requested plugins. Just kidding, today is a reset. Still much requested though!",
])
def test_plain_statements_still_announce(text):
    assert announces_today(text) is True


def test_a_post_the_mirror_marks_as_teasing_never_announces():
    now = _ANNOUNCED + _td(minutes=1)
    teasing = _post(_ANNOUNCED, "But today is a reset.", tease_classification={"teasing": True})
    assert routing_signal(parse_feed(_feed(now, [teasing]), now=now), now=now)["state"] == "UNKNOWN"


def test_a_reply_outside_the_announcement_thread_cannot_set_the_time():
    announcement = _post(_ANNOUNCED, "Just kidding, today is a reset.")
    unrelated = _post(_ANNOUNCED + _td(minutes=2), "New model lands in 48 hours", reply=True,
                      in_reply_to_tweet_id="1999999999999999999", conversation_id="1999999999999999999")
    now = _ANNOUNCED + _td(minutes=5)
    events = [_mirror_event(_ANNOUNCED, _ANNOUNCED, summary=announcement["text"])]
    signal = routing_signal(parse_feed(_feed(now, [announcement, unrelated], events), now=now), now=now)
    assert signal["expected_reset_at"] == "2026-10-28T07:00:00Z"  # Pacific midnight, not +48h


def test_a_reply_in_the_thread_sets_the_time():
    announcement = _post(_ANNOUNCED, "Just kidding, today is a reset.")
    reply = _post(_ANNOUNCED + _td(minutes=1), "Lands in 2 hours", reply=True,
                  in_reply_to_tweet_id=announcement["id"], conversation_id=announcement["id"])
    now = _ANNOUNCED + _td(minutes=5)
    events = [_mirror_event(_ANNOUNCED, _ANNOUNCED, summary=announcement["text"])]
    signal = routing_signal(parse_feed(_feed(now, [announcement, reply], events), now=now), now=now)
    assert signal["expected_reset_at"] == (_ANNOUNCED + _td(minutes=1, hours=2)).isoformat().replace("+00:00", "Z")


def _mirror_event(posted, claimed, summary="By midnight PST"):
    ident = _snowflake(posted)
    return {"type": "reset", "scope": "global", "reset_kind": None, "preview": False, "confidence": "medium",
            "announcement_state": "announced", "url": f"https://x.com/thsottiaux/status/{ident}",
            "announced_at": claimed.isoformat().replace("+00:00", "Z"), "summary": summary}


def test_a_mirror_event_uses_the_post_time_not_the_claimed_time():
    observed_later = _mirror_event(_ANNOUNCED, _ANNOUNCED + _td(hours=4))
    now = _ANNOUNCED + _td(hours=4, minutes=1)
    announcement = parse_feed(_feed(now, [], [observed_later]), now=now).announcements[0]
    assert announcement.announced_at.startswith("2026-10-28T02:42")


def test_a_mirror_event_claiming_a_time_before_its_post_is_dropped():
    impossible = _mirror_event(_ANNOUNCED, _ANNOUNCED - _td(hours=3))
    now = _ANNOUNCED + _td(minutes=1)
    assert parse_feed(_feed(now, [], [impossible]), now=now).announcements == ()


def test_a_mirror_event_that_is_a_question_is_dropped():
    question = _mirror_event(_ANNOUNCED, _ANNOUNCED, summary="Reset tonight?")
    now = _ANNOUNCED + _td(minutes=1)
    assert parse_feed(_feed(now, [], [question]), now=now).announcements == ()


def test_the_fallback_zone_follows_us_daylight_time():
    pacific = _USZone(-8, "US/Pacific")
    for when, offset in ((_dt(2026, 10, 28, 7, tzinfo=_tz.utc), -7), (_dt(2026, 12, 1, 8, tzinfo=_tz.utc), -8),
                         (_dt(2026, 3, 8, 9, 59, tzinfo=_tz.utc), -8), (_dt(2026, 3, 8, 10, tzinfo=_tz.utc), -7),
                         (_dt(2026, 11, 1, 8, 59, tzinfo=_tz.utc), -7), (_dt(2026, 11, 1, 9, tzinfo=_tz.utc), -8)):
        assert when.astimezone(pacific).utcoffset() == _td(hours=offset), when


def test_midnight_pst_is_right_without_a_tz_database(monkeypatch):
    from reverse_agent.model_access import codex_reset_signals as module
    fallback = _USZone(-8, "US/Pacific")
    monkeypatch.setattr(module, "_PACIFIC", fallback)
    monkeypatch.setitem(module._ZONES, "pst", fallback)
    assert stated_time("Lands by midnight PST.", _ANNOUNCED) == _dt(2026, 10, 28, 7, tzinfo=_tz.utc)


def test_eod_and_tomorrow_eod_stated_time():
    # Real 2026-12-02 consecutive reset announcement (posted 20:44 PST on Dec 1 -> Dec 2 23:59 PST = Dec 3 07:59Z)
    posted = _dt(2026, 12, 2, 4, 44, 12, tzinfo=_tz.utc)
    text = "Took a while longer to propagate, but all done. Tomorrow, we reset again. Will just say that it will by by EOD."
    assert stated_time(text, posted) == _dt(2026, 12, 3, 7, 59, tzinfo=_tz.utc)
    # Same-day EOD defaults to Pacific
    morning_pt = _dt(2026, 12, 2, 18, 0, tzinfo=_tz.utc)  # 10:00 PST
    assert stated_time("Reset will land by EOD.", morning_pt) == _dt(2026, 12, 3, 7, 59, tzinfo=_tz.utc)
    # Explicit timezone EOD
    assert stated_time("Reset before end of day EST.", morning_pt) == _dt(2026, 12, 3, 4, 59, tzinfo=_tz.utc)


def test_same_timestamp_done_does_not_override_next_announcement():
    posted = _dt(2026, 12, 2, 4, 44, 12, tzinfo=_tz.utc)
    now = posted + _td(minutes=10)
    obs = ResetObservation(
        status="FRESH",
        checked_at=now.isoformat().replace("+00:00", "Z"),
        events=(ResetEvent(
            event_id="tibo-x:2127987172976529572",
            kind="RESET_REPORTED_COMPLETE",
            source_url="https://x.com/thsottiaux/status/2127987172976529572",
            published_at=posted.isoformat().replace("+00:00", "Z"),
            excerpt="all done",
            action="REFRESH_QUOTA",
        ),),
        announcements=(Announcement(
            event_id="tibo-x:2127987172976529572",
            announced_at=posted.isoformat().replace("+00:00", "Z"),
            expected_at="2026-12-03T07:59:00Z",
            source_url="https://x.com/thsottiaux/status/2127987172976529572",
        ),),
    )
    signal = routing_signal(obs, now=now)
    assert signal["state"] == "PLAN_ONLY"
    assert signal["assumed"] is False
    assert signal["expected_reset_at"] == "2026-12-03T07:59:00Z"
    # Once the stated expected time passes on a tie, REFRESH_QUOTA must still fire (not UNKNOWN).
    after_expected = _dt(2026, 12, 3, 8, 5, 0, tzinfo=_tz.utc)
    signal_after = routing_signal(obs, now=after_expected)
    assert signal_after["state"] == "REFRESH_QUOTA"

    # Conversely, when the tied announcement has NO stated time (assumed=True),
    # completion (REFRESH_QUOTA) must win immediately instead of draining for +24h.
    obs_assumed = ResetObservation(
        status="FRESH",
        checked_at=now.isoformat().replace("+00:00", "Z"),
        events=obs.events,
        announcements=(Announcement(
            event_id="tibo-x:2127987172976529572",
            announced_at=posted.isoformat().replace("+00:00", "Z"),
            expected_at=None,
            source_url="https://x.com/thsottiaux/status/2127987172976529572",
        ),),
    )
    assert routing_signal(obs_assumed, now=now)["state"] == "REFRESH_QUOTA"


def test_single_reset_after_stale_prior_announcement_is_not_consecutive_and_stops_draining():
    from reverse_agent.platform_v1.model_router import _window_renewed_since

    prior = _ANNOUNCED - _td(hours=24)
    current = _ANNOUNCED
    expected = current + _td(hours=10)
    now = current + _td(hours=1, minutes=5)
    events = [
        _mirror_event(prior, prior, summary="Reset by midnight PST"),
        _mirror_event(current, current, summary="Reset lands in 10 hours"),
    ]
    obs = parse_feed(_feed(now, [], events), now=now)
    sig = routing_signal(obs, now=now)
    assert sig["state"] == "PLAN_ONLY"
    assert sig["consecutive"] is False
    # Account's reset lands 1h after announcement -> must count as renewed immediately (no 2.5h tail)
    week_start_1h = (current + _td(hours=1)).timestamp()
    cand = {"weekly_resets_at": week_start_1h + 7 * 86400}
    assert _window_renewed_since(
        cand, sig["announced_at"], sig["expected_reset_at"],
        assumed=sig["assumed"], consecutive=sig["consecutive"],
    ) is True


def test_late_completion_post_during_consecutive_propagation_tail_does_not_cancel_drain():
    posted = _dt(2026, 12, 2, 4, 44, 12, tzinfo=_tz.utc)
    late_done = posted + _td(minutes=20)
    now = posted + _td(minutes=30)
    obs = ResetObservation(
        status="FRESH",
        checked_at=now.isoformat().replace("+00:00", "Z"),
        events=(ResetEvent(
            event_id="tibo-x:2127987172976529573",
            kind="RESET_REPORTED_COMPLETE",
            source_url="https://x.com/thsottiaux/status/2127987172976529573",
            published_at=late_done.isoformat().replace("+00:00", "Z"),
            excerpt="all done",
            action="REFRESH_QUOTA",
        ),),
        announcements=(Announcement(
            event_id="tibo-x:2127987172976529572",
            announced_at=posted.isoformat().replace("+00:00", "Z"),
            expected_at="2026-12-03T07:59:00Z",
            source_url="https://x.com/thsottiaux/status/2127987172976529572",
            consecutive=True,
        ),),
    )
    assert routing_signal(obs, now=now)["state"] == "PLAN_ONLY"

    # Completion post arriving AFTER the 3h propagation tail DOES cancel drain (REFRESH_QUOTA)
    real_done = posted + _td(hours=4)
    obs_after = ResetObservation(
        status="FRESH",
        checked_at=(real_done + _td(minutes=5)).isoformat().replace("+00:00", "Z"),
        events=(ResetEvent(
            event_id="tibo-x:2127987172976529574",
            kind="RESET_REPORTED_COMPLETE",
            source_url="https://x.com/thsottiaux/status/2127987172976529574",
            published_at=real_done.isoformat().replace("+00:00", "Z"),
            excerpt="all done",
            action="REFRESH_QUOTA",
        ),),
        announcements=obs.announcements,
    )
    assert routing_signal(obs_after, now=real_done + _td(minutes=5))["state"] == "REFRESH_QUOTA"


def test_parse_reset_ts_rejects_naive_iso_timestamps():
    from reverse_agent.platform_v1.model_router import _parse_reset_ts

    assert _parse_reset_ts("2026-12-02T04:44:12") is None
    assert _parse_reset_ts("2026-12-02T04:44:12Z") is not None


def test_single_reset_own_completion_does_not_mark_consecutive():
    announced = _ANNOUNCED
    done_at = announced + _td(hours=1)
    now = done_at + _td(minutes=5)
    ann_post = _post(announced, "Reset lands in 10 hours")
    done_post = _post(done_at, "We have reset limits for all Codex users", explicit_reset_claim=True)
    events = [_mirror_event(announced, announced, summary=ann_post["text"])]
    obs = parse_feed(_feed(now, [ann_post, done_post], events), now=now)
    assert obs.announcements and obs.announcements[0].consecutive is False
    sig = routing_signal(obs, now=now)
    assert sig["state"] == "REFRESH_QUOTA"


@pytest.mark.parametrize("hour", [14, 18])
def test_tomorrow_clock_uses_next_local_date_even_before_deadline(hour):
    posted = datetime(2026, 12, 25, hour, tzinfo=timezone(timedelta(hours=-8)))
    expected = datetime(2026, 12, 27, tzinfo=timezone.utc)
    assert stated_time("Tomorrow by 4pm PST", posted) == expected
    assert stated_time("By 4pm PST tomorrow", posted) == expected
    assert stated_time("By 4pm PST. More tomorrow.", posted) == (
        expected - timedelta(days=1) if hour == 14 else expected)


def test_december_second_reset_keeps_its_own_anchor_and_deadline():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    now = datetime(2026, 12, 26, 2, 43, 12, tzinfo=timezone.utc)
    first = now.replace(day=25, hour=19, minute=39, second=35)
    second = first.replace(hour=22, minute=49, second=48)
    previous = _mirror_event(first, second, "Reset lands before 1pm PST today.")
    summary = "Mostly propagated. Second reset landing tomorrow by 4pm PST."
    live = dict(_mirror_event(second, second, summary), announcement_state="none",
                source="live", reset_verification_status="pending")
    payload = _feed(now, [], [live, previous])
    payload["signal"] = {"active": True, "kind": "signal", "tweet_id": _snowflake(second)}
    observation = parse_feed(payload, now=now)
    signal = routing_signal(observation, now=now)
    assert signal["state"] == "PLAN_ONLY"
    assert signal["announcement_id"] == "tibo-x:" + _snowflake(second)
    assert signal["consecutive"] and not signal["assumed"]
    assert signal["expected_reset_at"] == "2026-12-27T00:00:00Z"
    assert routing_signal(observation, now=now.replace(day=27, hour=0, minute=0, second=0))["state"] == "UNKNOWN"
    for invalid in (dict(payload, stale=True), dict(payload, signal={}), dict(payload, events=[])):
        assert routing_signal(parse_feed(invalid, now=now), now=now)["state"] == "UNKNOWN"
    live["summary"] = "Reset landing tomorrow by 4pm PST."
    grouped = parse_feed(payload, now=now).announcements
    assert grouped[0].event_id == "tibo-x:" + _snowflake(first)
    assert not grouped[0].consecutive


def test_late_night_tomorrow_clock_does_not_skip_a_day():
    posted = datetime(2026, 12, 1, 6, 13, tzinfo=timezone.utc)  # Nov 30 22:13 PST, #1849
    assert stated_time("Global reset tomorrow around 4pm PST", posted) == datetime(
        2026, 12, 2, tzinfo=timezone.utc)


@pytest.mark.parametrize("phrase", ["Second reset landing", "Another reset", "Reset again"])
def test_only_a_distinct_timed_round_splits_the_group(phrase):
    first = datetime(2026, 12, 25, 19, tzinfo=timezone.utc)
    second = first + timedelta(hours=3)
    now = second + timedelta(minutes=5)
    prior = _mirror_event(first, first, "Reset by 1pm PST today")
    fresh = _mirror_event(second, second, phrase + " tomorrow by 4pm PST")
    repeat = _mirror_event(now, now, "Mostly propagated. Second reset landing tomorrow by 4pm PST.")
    signal = parse_feed(_feed(now, [], [repeat, fresh, prior]), now=now).announcements[0]
    assert signal.event_id == "tibo-x:" + _snowflake(second)
    prior["summary"] = "Reset tomorrow by 4pm PST"
    signal = parse_feed(_feed(now, [], [repeat, fresh, prior]), now=now).announcements[0]
    assert signal.event_id == "tibo-x:" + _snowflake(first)


def test_expired_today_clock_never_rolls_forward_or_restarts_an_assumed_timer():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    posted = datetime(2026, 12, 25, 22, tzinfo=timezone.utc)
    event = _mirror_event(posted, posted, "Reset by 1pm PST today")
    obs = parse_feed(_feed(posted, [], [event]), now=posted)
    assert routing_signal(obs, now=posted)["state"] == "UNKNOWN"


def test_untimed_update_cannot_revive_an_expired_round():
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    start = datetime(2026, 12, 25, 19, tzinfo=timezone.utc)
    now = start + timedelta(hours=3)
    expired = _mirror_event(start, start, "Reset by 1pm PST today")
    update = _mirror_event(now, now, "Reset update.")
    obs = parse_feed(_feed(now, [], [update, expired]), now=now)
    assert routing_signal(obs, now=now)["state"] == "UNKNOWN"
    untimed = parse_feed(_feed(now, [], [update]), now=now)
    assert routing_signal(untimed, now=now)["assumed"] is True


@pytest.mark.parametrize("summary", [
    "Mostly propagated. Second reset landing tomorrow by 4pm PST? No.",
    "Mostly propagated. Second reset landing tomorrow by 4pm PST? Stay tuned.",
    "Mostly propagated. Second reset landing tomorrow by 4pm PST. No.",
    "Maybe a second reset landing tomorrow by 4pm PST.",
    "Second reset is not landing tomorrow by 4pm PST.",
    "Second reset won't land tomorrow by 4pm PST.",
])
def test_disputed_deadline_neither_splits_nor_starts_a_timer(summary):
    from reverse_agent.model_access.codex_reset_signals import routing_signal

    start = datetime(2026, 12, 25, 19, tzinfo=timezone.utc)
    now = start + timedelta(hours=3)
    disputed = _mirror_event(now, now, summary)
    expired = _mirror_event(start, start, "Reset by 1pm PST today")
    for events in ([disputed], [disputed, expired]):
        obs = parse_feed(_feed(now, [], events), now=now)
        assert routing_signal(obs, now=now)["state"] == "UNKNOWN"
        assert all(a.event_id != "tibo-x:" + _snowflake(now) for a in obs.announcements)


@pytest.mark.parametrize("with_expired", [False, True], ids=["alone", "after-expiry"])
@pytest.mark.parametrize("withdrawal", ["cancelled", "canceled", "revoked", "withdrawn", "called off"])
def test_withdrawn_second_reset_never_opens_a_window(with_expired, withdrawal):
    posted = datetime(2026, 12, 25, 22, 49, 48, tzinfo=timezone.utc)
    first = posted.replace(hour=19)
    summary = f"Mostly propagated. Second reset landing tomorrow by 4pm PST has been {withdrawal}."
    events = [_mirror_event(posted, posted, summary)]
    if with_expired:
        events.append(_mirror_event(first, first, "Reset by 1pm PST today"))
    post = _post(posted, summary, explicit_reset_claim=True)
    obs = parse_feed(_feed(posted, [post], events), now=posted)
    assert routing_signal(obs, now=posted)["state"] == "UNKNOWN"
    assert not any(a.event_id == "tibo-x:" + post["id"] for a in obs.announcements)
    assert not any(e.kind == "RESET_ANNOUNCEMENT" or e.action == "REFRESH_QUOTA" for e in obs.events)
    assert stated_time(summary, posted) is None


def test_cancelled_reply_cannot_supply_a_clock_or_override_today():
    parent = _post(_ANNOUNCED, "Just kidding, today is a reset.")
    now = _ANNOUNCED + timedelta(minutes=2)
    reply = _post(now, "By 4pm PST. CANCELED.", reply=True, in_reply_to_tweet_id=parent["id"])
    anchor = _mirror_event(_ANNOUNCED, _ANNOUNCED, parent["text"])
    obs = parse_feed(_feed(now, [parent, reply], [anchor]), now=now)
    assert routing_signal(obs, now=now)["expected_reset_at"] == "2026-10-28T07:00:00Z"
    assert not announces_today("Today is a reset. Cancelled.")
