"""The free self-serve check: what keeps it from costing money it should not,
from contacting anyone it should not, and from showing a contractor anything
the report would not."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.config import get_config
from app.public import selfserve
from app.tools import places
from tests.test_console import client  # noqa: F401 - the app with the console gate set up

NOW = datetime.now(timezone.utc)
RID = "A" * 24
HOST = "audit.relayforroofers.com"


def _record(pid="p1", name="Great Dane Roofing", primary="roofing_contractor", **over):
    base = dict(place_id=pid, business_name=name, website_url="https://greatdane.example/",
                gbp_phone="(719) 555-0101", address="12 Main St, Colorado Springs, CO", city="Colorado Springs",
                state="CO", rating=4.9, review_count=87, primary_type=primary, types=[primary])
    base.update(over)
    return places.PlaceRecord(**base)


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "1x00000000000000000000AA")
    monkeypatch.setenv("TURNSTILE_SECRET", "secret")
    monkeypatch.setenv("REPORT_IP_SALT", "salt")
    monkeypatch.setenv("SELF_SERVE_HOST", HOST)
    monkeypatch.setenv("SELF_SERVE_DAILY_CAP", "25")
    monkeypatch.setenv("SELF_SERVE_IP_CAP", "3")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    get_config.cache_clear()
    yield
    get_config.cache_clear()


@pytest.fixture()
def world(monkeypatch, env):
    """A fake store and outside world: what was searched, saved, queued, sent."""
    import app.public.routes as routes
    from app.tools import turnstile

    w = {"requests": {}, "prospects": {}, "slots": [], "full": None, "jobs": [], "published": [],
         "lists": [], "searches": [], "human": True, "found": [_record(), _record("p2", "Gutter Guys", "plumber")],
         "suppressed": False, "recent": None}
    s = routes.store
    monkeypatch.setattr(turnstile, "verify", lambda token, ip="", **k: w["human"] and token == "ok")

    async def find(query, **k):
        w["searches"].append(query)
        return list(w["found"])
    monkeypatch.setattr(places, "find_business", find)
    monkeypatch.setattr(s, "create_self_serve", lambda rid, f: w["requests"].__setitem__(
        rid, {**f, "request_id": rid, "created_at": NOW}))
    monkeypatch.setattr(s, "get_self_serve", lambda rid: w["requests"].get(rid))
    monkeypatch.setattr(s, "update_self_serve", lambda rid, f: w["requests"][rid].update(f))

    def claim(rid, place_id):
        r = w["requests"].get(rid)
        if not r or r["status"] != "picking":
            return False
        r.update(status="queued", place_id=place_id)
        return True
    monkeypatch.setattr(s, "claim_self_serve", claim)

    monkeypatch.setattr(s, "take_self_serve_slot", lambda day, ip, **kw: _slot(w, day, ip, **kw))
    monkeypatch.setattr(s, "get_prospect", lambda pid: w["prospects"].get(pid))
    monkeypatch.setattr(s, "upsert_prospect", lambda pid, f: w["prospects"].setdefault(pid, {}).update(f))
    monkeypatch.setattr(s, "mark_lead_list", lambda bid, name, ids: w["lists"].append((bid, name, list(ids))))
    monkeypatch.setattr(s, "load_suppressions", lambda: {})
    monkeypatch.setattr(s, "suppression_hit", lambda rules, **k: "place_id" if w["suppressed"] else None)
    monkeypatch.setattr(selfserve, "recent_audit", lambda pid, **k: w["recent"])
    monkeypatch.setattr(routes.jobs, "create",
                        lambda kind, params, **kw: w["jobs"].append((kind, params, kw)) or "job-9")
    monkeypatch.setattr(routes.jobs, "fail", lambda jid, err: None)
    import app.tools.pubsub as pubsub
    monkeypatch.setattr(pubsub, "publish_job", lambda jid, kind: w["published"].append((jid, kind)))
    return w


def _slot(w, day, ip_hash, *, kind, total_cap, per_ip_cap):
    w["slots"].append((kind, ip_hash, total_cap, per_ip_cap))
    return w["full"][1] if w["full"] and w["full"][0] == kind else None


def _search(client, **over):
    data = {"business": "Great Dane Roofing", "town": "Colorado Springs", "email": "owner@greatdane.example",
            "cf-turnstile-response": "ok", **over}
    return client.post("/check", data=data, headers={"x-forwarded-for": "203.0.113.9"}, follow_redirects=False)


def _picking(world, rid=RID, **over):
    world["requests"][rid] = {"request_id": rid, "status": "picking", "query": "Great Dane Roofing Colorado Springs",
                              "email": "owner@greatdane.example", "ip_hash": "h1", "created_at": NOW,
                              "matches": [selfserve.match_view(_record())], **over}


# ── Reaching it ───────────────────────────────────────────────────────────────


def test_the_form_is_public_and_is_the_home_page_of_its_own_hostname(client, env):
    page = client.get("/check")
    assert page.status_code == 200 and 'class="cf-turnstile" data-sitekey="1x00000000000000000000AA"' in page.text
    home = client.get("/", headers={"x-forwarded-host": HOST})
    assert home.status_code == 200 and 'action="/check"' in home.text
    assert page.headers["x-robots-tag"] == "noindex, nofollow"


def test_the_console_does_not_exist_on_the_check_hostname(client, env):
    assert client.get("/console", headers={"x-forwarded-host": HOST}).status_code == 404
    assert client.get("/console/leads", headers={"x-forwarded-host": HOST}).status_code == 404
    assert client.get("/", follow_redirects=False).status_code == 401, "elsewhere the root is still gated"
    assert client.get("/checkout").status_code == 401, "only /check itself is opened, not anything starting with it"


def test_without_turnstile_keys_the_form_runs_nothing(client, world, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "")
    get_config.cache_clear()
    assert "switched off" in client.get("/check").text


# ── Searching ─────────────────────────────────────────────────────────────────


def test_a_failed_person_check_costs_nothing(client, world):
    world["human"] = False
    r = _search(client)
    assert r.status_code == 400 and "you are a person" in r.text
    assert world["searches"] == [] and world["slots"] == [] and world["requests"] == {}


@pytest.mark.parametrize("over, says", [({"email": "nope"}, "email address"), ({"business": ""}, "business name")])
def test_bad_input_is_refused_before_anything_runs(client, world, over, says):
    r = _search(client, **over)
    assert r.status_code == 400 and says in r.text and world["searches"] == []


def test_a_search_lists_only_roofers_and_keeps_no_raw_address(client, world):
    r = _search(client)
    assert r.status_code == 303 and r.headers["location"].startswith("/check/")
    rid = r.headers["location"].rsplit("/", 1)[1]
    req = world["requests"][rid]
    assert len(rid) == 24 and req["status"] == "picking" and req["email"] == "owner@greatdane.example"
    assert [m["name"] for m in req["matches"]] == ["Great Dane Roofing"], "the plumber is not offered"
    assert "203.0.113.9" not in str(req) and req["ip_hash"], "rule 6: hashed, never raw"
    assert world["slots"][0][0] == "search"
    page = client.get(f"/check/{rid}").text
    assert 'action="/check/' + rid + '/run"' in page and "Gutter Guys" not in page


def test_a_search_over_the_daily_cap_is_refused(client, world):
    world["full"] = ("search", "total")
    r = _search(client)
    assert r.status_code == 429 and world["searches"] == []


def test_no_roofer_found_says_so(client, world):
    world["found"] = [_record(primary="plumber")]
    r = _search(client)
    assert r.status_code == 404 and "roofing company" in r.text and world["requests"] == {}


# ── Running ───────────────────────────────────────────────────────────────────


def test_picking_a_listing_saves_the_lead_and_queues_one_audit(client, world):
    _picking(world)
    r = client.post(f"/check/{RID}/run", data={"place_id": "p1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/check/{RID}"
    assert world["requests"][RID]["status"] == "queued" and world["requests"][RID]["job_id"] == "job-9"
    assert world["jobs"][0][:2] == ("selfserve", {"request_id": RID})
    assert world["published"] == [("job-9", "selfserve")]
    assert world["lists"] == [("selfserve", "Self-serve checks", ["p1"])]
    saved = world["prospects"]["p1"]
    assert saved["source"] == "self-serve" and saved["owner_email"] == "owner@greatdane.example"
    assert ("audit", "h1", 25, 3) in world["slots"]
    again = client.post(f"/check/{RID}/run", data={"place_id": "p1"}, follow_redirects=False)
    assert again.status_code == 303 and len(world["jobs"]) == 1, "single use"


def test_a_listing_not_offered_cannot_be_run(client, world):
    _picking(world)
    r = client.post(f"/check/{RID}/run", data={"place_id": "someone-else"})
    assert r.status_code == 400 and world["jobs"] == []


def test_the_audit_cap_stops_a_new_audit(client, world):
    _picking(world)
    world["full"] = ("audit", "visitor")
    r = client.post(f"/check/{RID}/run", data={"place_id": "p1"})
    assert r.status_code == 429 and world["jobs"] == [] and world["requests"][RID]["status"] == "picking"


def test_a_recent_audit_is_reused_without_spending_a_slot(client, world):
    _picking(world)
    world["recent"] = {"audit_id": "a1", "finished_at": NOW, "scores": {"total": 50}}
    client.post(f"/check/{RID}/run", data={"place_id": "p1"}, follow_redirects=False)
    assert not [s for s in world["slots"] if s[0] == "audit"] and len(world["jobs"]) == 1


def test_a_suppressed_business_gets_no_audit(client, world):
    _picking(world)
    world["suppressed"] = True
    r = client.post(f"/check/{RID}/run", data={"place_id": "p1"})
    assert "cannot run this check online" in r.text and world["jobs"] == [] and world["prospects"] == {}


def test_an_old_search_has_expired(client, world):
    _picking(world, created_at=NOW - timedelta(hours=2))
    assert client.get(f"/check/{RID}").status_code == 410
    assert client.post(f"/check/{RID}/run", data={"place_id": "p1"}).status_code == 410 and world["jobs"] == []


def test_a_link_that_is_not_ours_is_a_plain_404(client, world):
    assert client.get("/check/short").status_code == 404
    assert client.get(f"/check/{'B' * 24}").status_code == 404


# ── The pages a visitor watches and reads ─────────────────────────────────────


CHECKS = [
    {"code": "B1", "status": "fail", "note": "Nobody can book a time without waiting for a call back."},
    {"code": "B3", "status": "fail", "note": "There is no booking widget on the page."},          # a tool's name
    {"code": "C3", "status": "fail", "note": "Mobile speed score is 31 out of 100."},             # a score
    {"code": "C5", "status": "pass", "note": "The phone number (719) 555-0101 is visible without scrolling"},
    {"code": "F3", "status": "fail", "note": "Only 4 Google reviews — fewer than nearby roofers."},
    {"code": "M1", "status": "fail", "note": "No GA4."},
    {"code": "F8", "status": "skipped", "note": "The search could not be run."},
]
DEFS = {"B1": {"section": "booked", "points": 10}, "B3": {"section": "booked", "points": 6},
        "C3": {"section": "chosen", "points": 2}, "C5": {"section": "chosen", "points": 3},
        "F3": {"section": "found", "points": 3}, "M1": {"section": "measurement", "points": 0},
        "F8": {"section": "found", "points": 3}}


def test_the_checklist_keeps_only_what_a_contractor_may_read():
    c = selfserve.checklist(CHECKS, DEFS)
    lines = [i["line"] for sec in c["sections"] for i in sec["fixes"] + sec["wins"]]
    assert "Nobody can book a time without waiting for a call back." in lines
    assert "Only 4 Google reviews, fewer than nearby roofers." in lines, "the dash is replaced, not shipped"
    assert "The phone number (719) 555-0101 is visible without scrolling." in lines
    assert not any("widget" in x or "score" in x or "GA4" in x or "could not be run" in x for x in lines)
    booked = next(sec for sec in c["sections"] if sec["key"] == "booked")
    assert "cannot see how fast" in booked["limit"], "the honest limit on booked findings"
    assert (c["fixes"], c["wins"]) == (2, 1)


def test_the_biggest_fixes_come_first_with_a_headline_and_icon():
    c = selfserve.checklist(CHECKS, DEFS)
    assert [(i["code"], i["headline"], i["icon"]) for i in c["top"]] == [
        ("B1", "Cannot book online", "calendar"), ("F3", "Fewer reviews than rivals", "star")]
    assert c["booked_in_top"]
    win = next(i for sec in c["sections"] for i in sec["wins"])
    assert (win["headline"], win["failed"]) == ("Phone number up front", False)


def test_the_journey_counts_each_step():
    c = selfserve.checklist(CHECKS, DEFS)
    assert [(j["title"], j["fixes"], j["wins"], j["state"]) for j in c["journey"]] == [
        ("Found", 1, 0, "fix"), ("Your site", 0, 1, "ok"), ("Booking", 1, 0, "fix")]


def test_every_headline_obeys_the_copy_rules():
    from app.agents.diagnostician import _MECHANISM_WORDS, _SCORE_WORDS
    from app.copy_rules import contains_forbidden_dash
    from app.report.data import forbidden_terms_in

    for code, (icon, bad, good) in selfserve.HEADLINES.items():
        for words in (bad, good):
            assert not (_MECHANISM_WORDS.search(words) or _SCORE_WORDS.search(words)
                        or forbidden_terms_in(words) or contains_forbidden_dash(words)), (code, words)
            assert len(words.split()) <= 5, (code, words)


def test_the_load_time_bar_only_draws_a_measured_number():
    slow = [{"code": "C4", "status": "fail", "note": "x", "observed": {"lcp_seconds": 8.59}}]
    sp = selfserve.speed(slow)
    assert (sp["seconds"], sp["good"], sp["kind"]) == (8.6, 2.5, "poor") and sp["mark"] < sp["width"]
    fast = selfserve.speed([{"code": "C4", "status": "pass", "observed": {"lcp_seconds": 1.8}}])
    assert fast["kind"] == "good" and fast["width"] < fast["mark"]
    assert selfserve.speed([{"code": "C4", "status": "skipped", "observed": {}}]) is None
    assert selfserve.speed([]) is None


def test_where_you_show_up_names_the_roofers_on_the_map_page():
    checks = [{"code": "F8", "status": "pass", "observed": {
                  "map_pack_rank": 1, "map_query": "roofer Pueblo", "map_query_rank": 2,
                  "map_pack_top": ["Summit Roofing", "Great Dane Roofing", "Peak Exteriors"]}},
              {"code": "F9", "status": "fail", "observed": {"organic_rank": 14}}]
    se = selfserve.search(checks, "Pueblo")
    assert se["map"]["slots"] == [{"n": 1, "name": "Summit Roofing", "you": False},
                                  {"n": 2, "name": "Great Dane Roofing", "you": True},
                                  {"n": 3, "name": "Peak Exteriors", "you": False}]
    assert se["map"]["rank"] == 2, "the rank on the page drawn, not the best of both searches"
    assert se["web"] == {"query": "roof replacement Pueblo", "rank": 14, "page": 2}


def test_an_older_audit_with_no_names_draws_no_placeholder_rows():
    se = selfserve.search([{"code": "F8", "status": "fail", "observed": {"map_pack_rank": None}}], "Pueblo")
    assert se["map"]["slots"] == [] and se["map"]["rank"] is None and "web" not in se
    assert selfserve.search([{"code": "F8", "status": "skipped"}], "Pueblo") is None


def test_the_map_card_never_says_another_roofer(client, world, monkeypatch):
    import app.public.routes as routes

    _picking(world, status="done", place_id="p1", audit_id="a1")
    world["prospects"]["p1"] = {"business_name": "Great Dane Roofing", "city": "Pueblo",
                                "website_url": "https://greatdane.example/"}
    f8 = {"code": "F8", "status": "fail", "note": "They do not come up.",
          "observed": {"map_pack_rank": None, "map_query": "roofer Pueblo", "map_query_rank": None,
                       "map_pack_top": ["Summit Roofing", "Peak Exteriors", "Ridge Line Roofing"]}}
    monkeypatch.setattr(routes.store, "audit_checks", lambda aid: [c for c in CHECKS if c["code"] != "F8"] + [f8])
    monkeypatch.setattr(routes.store, "all_check_defs", lambda: [{"code": k, **v} for k, v in DEFS.items()])
    monkeypatch.setattr(routes, "_screenshot", lambda aid: "")
    page = client.get(f"/check/{RID}").text
    assert "Another roofer" not in page
    assert "Summit Roofing" in page and "Ridge Line Roofing" in page and "These three did" in page


def test_a_running_check_refreshes_itself(client, world):
    _picking(world, status="running", place_id="p1")
    page = client.get(f"/check/{RID}").text
    assert '<meta http-equiv="refresh" content="6">' in page and "Checking Great Dane Roofing" in page


def test_a_finished_check_shows_the_checklist_and_no_internal_words(client, world, monkeypatch):
    import app.public.routes as routes
    from app.copy_rules import contains_forbidden_dash
    from app.report.data import forbidden_terms_in

    _picking(world, status="done", place_id="p1", audit_id="a1", emailed_at=NOW)
    world["prospects"]["p1"] = {"business_name": "Great Dane Roofing", "city": "Colorado Springs", "state": "CO",
                                "website_url": "https://greatdane.example/"}
    monkeypatch.setattr(routes.store, "audit_checks", lambda aid: CHECKS)
    monkeypatch.setattr(routes.store, "all_check_defs", lambda: [{"code": k, **v} for k, v in DEFS.items()])
    page = client.get(f"/check/{RID}").text
    assert "Nobody can book a time" in page and "We emailed this link to owner@greatdane.example" in page
    assert '<ol class="journey"' in page and "<strong>Cannot book online</strong>" in page
    assert '<details class="all">' in page and 'href="#i-calendar"' in page
    assert "refresh" not in page
    assert not contains_forbidden_dash(page) and forbidden_terms_in(page) == []


def test_a_failed_check_offers_a_restart(client, world):
    _picking(world, status="failed", place_id="p1")
    assert "Start a new check" in client.get(f"/check/{RID}").text


# ── The job ───────────────────────────────────────────────────────────────────


@pytest.fixture()
def job(monkeypatch, env):
    from app.store import firestore as store

    w = {"req": {"request_id": RID, "status": "queued", "place_id": "p1", "email": "owner@greatdane.example"},
         "sent": [], "notes": [], "audited": 0}
    monkeypatch.setattr(store, "get_self_serve", lambda rid: dict(w["req"]))
    monkeypatch.setattr(store, "update_self_serve", lambda rid, f: w["req"].update(f))
    monkeypatch.setattr(store, "get_prospect", lambda pid: {"business_name": "Great Dane Roofing", "city": "Pueblo"})
    monkeypatch.setattr(store, "load_suppressions", lambda: {})
    monkeypatch.setattr(store, "suppression_hit", lambda rules, **k: None)
    monkeypatch.setattr(store, "add_deal_note", lambda pid, text, by="": w["notes"].append(text))
    monkeypatch.setattr(store, "all_check_defs", lambda: [{"code": k, **v} for k, v in DEFS.items()])
    monkeypatch.setattr(store, "audit_checks", lambda aid: CHECKS)
    monkeypatch.setattr(selfserve, "recent_audit", lambda pid, **k: None)

    class Outcome:
        audit_id = "a-new"

    async def audit(*a, **k):
        w["audited"] += 1
        return Outcome()
    import app.agents.audit_graph as graph
    monkeypatch.setattr(graph, "audit_via_graph", audit)
    from app.tools import mailer
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send_report_link", lambda **k: w["sent"].append(k) or "em_1")
    return w


def test_the_job_audits_then_emails_the_requester_their_link_once(job):
    out = asyncio.run(selfserve.run(RID))
    assert out["audit_id"] == "a-new" and job["req"]["status"] == "done" and job["audited"] == 1
    assert job["sent"] == [{"to": "owner@greatdane.example", "business": "Great Dane Roofing",
                            "url": f"https://{HOST}/check/{RID}", "fixes": 2,
                            "logo_url": f"https://{HOST}/static/relay-mark.png"}]
    assert job["req"]["emailed_at"] and job["notes"]
    assert selfserve.send_link(job["req"]) == "already emailed" and len(job["sent"]) == 1


def test_the_job_reuses_a_recent_audit(job, monkeypatch):
    monkeypatch.setattr(selfserve, "recent_audit", lambda pid, **k: {"audit_id": "a-old", "finished_at": NOW})
    out = asyncio.run(selfserve.run(RID))
    assert out == {"request_id": RID, "audit_id": "a-old", "reused": True, "email": "emailed"} and job["audited"] == 0


def test_no_email_reaches_a_suppressed_address(job, monkeypatch):
    from app.store import firestore as store

    monkeypatch.setattr(store, "suppression_hit", lambda rules, **k: "email")
    asyncio.run(selfserve.run(RID))
    assert job["sent"] == [] and job["req"]["email_skipped"] == "suppressed"


def test_a_failed_audit_marks_the_request_failed(job, monkeypatch):
    import app.agents.audit_graph as graph

    async def boom(*a, **k):
        raise RuntimeError("renderer down")
    monkeypatch.setattr(graph, "audit_via_graph", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(selfserve.run(RID))
    assert job["req"]["status"] == "failed" and job["sent"] == []


# ── Rule 4's one exception, held to its shape ─────────────────────────────────


def test_the_mailer_has_one_caller_and_one_recipient(monkeypatch, env):
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    callers = sorted(str(p.relative_to(root)) for p in root.rglob("*.py")
                     if "send_report_link(" in p.read_text())
    assert callers == ["public/selfserve.py", "tools/mailer.py"], callers
    from app.tools import mailer

    with pytest.raises(mailer.MailUnavailable):
        mailer.send_report_link(to="a@b.example", business="x", url="https://x")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    get_config.cache_clear()
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"id": "em_1"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        assert mailer.send_report_link(to="a@b.example", business="Great Dane", url="https://x/check/1", client=c) == "em_1"
    import json as _json
    body = _json.loads(sent[0].content)
    assert body["to"] == ["a@b.example"] and "https://x/check/1" in body["text"]
    assert sent[0].headers["authorization"] == "Bearer re_test"


def test_turnstile_fails_closed(monkeypatch, env):
    from app.tools import turnstile

    seen = []

    def handler(request):
        seen.append(request.content.decode())
        return httpx.Response(200, json={"success": True})
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        assert turnstile.verify("tok", "1.2.3.4", client=c) is True
        assert turnstile.verify("", client=c) is False
    assert "secret=secret" in seen[0] and "remoteip=1.2.3.4" in seen[0]
    monkeypatch.setenv("TURNSTILE_SECRET", "")
    get_config.cache_clear()
    assert turnstile.verify("tok") is False


def test_the_finished_page_shows_the_phone_screenshot_when_there_is_one(client, world, monkeypatch):
    import app.public.routes as routes

    _picking(world, status="done", place_id="p1", audit_id="a1")
    world["prospects"]["p1"] = {"business_name": "Great Dane Roofing", "website_url": "https://greatdane.example/"}
    monkeypatch.setattr(routes.store, "audit_checks", lambda aid: CHECKS)
    monkeypatch.setattr(routes.store, "all_check_defs", lambda: [{"code": k, **v} for k, v in DEFS.items()])
    monkeypatch.setattr(routes, "_screenshot", lambda aid: "https://storage.example/shot.jpg?sig=1")
    page = client.get(f"/check/{RID}").text
    assert 'src="https://storage.example/shot.jpg?sig=1"' in page and "What a homeowner sees first" in page
    monkeypatch.setattr(routes, "_screenshot", lambda aid: "")
    assert '<figure class="phone-shot">' not in client.get(f"/check/{RID}").text


def test_the_email_is_branded_and_says_what_was_found():
    from app.copy_rules import contains_forbidden_dash
    from app.tools import mailer

    text, html = mailer.render(business="Great Dane Roofing", url="https://x/check/1", fixes=3,
                               logo_url="https://x/static/relay-mark.png")
    assert "We found 3 things" in text and "https://x/check/1" in text
    assert "#16120E" in html and "#F25C1F" in html and "RELAY" in html, "brand colours and wordmark"
    assert 'src="https://x/static/relay-mark.png"' in html and ">See your results</a>" in html
    assert not contains_forbidden_dash(html + text)
    _, plain = mailer.render(business="<b>x</b>", url="https://x", fixes=None)
    assert "<b>x</b>" not in plain, "the business name is escaped"
