"""The master list: every prospect a sweep found, its status, owner and pain,
the call lists saved over it, and the email ledger beside each."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import outreach
from app.console import leads, views
from tests.test_console import client, sign_in  # noqa: F401 - the fixture and helper

NOW = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def pub(pid="p1", audit_id="a1", **kw):
    return {"audit_id": audit_id, "prospect_id": pid, "report_slug": "slug" + pid,
            "published_at": NOW - 5 * DAY, "finished_at": NOW - 6 * DAY, "segment": "Leaky Bucket",
            "scores": {"total": 40, "found": 24, "booked": 12}, "pain_point": "phone", **kw}


def scored(pid="p1", audit_id="a1", **kw):
    row = pub(pid, audit_id, **kw)
    row.pop("report_slug"), row.pop("published_at")
    return row


def seq_after(sent=1, *, sent_at=NOW - DAY, status=None, **kw):
    s = outreach.open_sequence("p1", audit_id="a1")
    for _ in range(sent):
        s = outreach.advance(s, sent_at=sent_at)
    row = s.to_dict()
    if status:
        row["status"] = status
    row.update(kw)
    return row


def email(n=1, when=NOW - DAY):
    return ("p1", {"channel": "email", "ordinal": n, "sent_at": when})


def reply(intent, when=NOW):
    return ("p1", {"intent": intent, "received_at": when, "excerpt": "Sure, call me Thursday."})


PATRIOT = {"business_name": "Patriot Roofing", "city": "Pueblo", "market_id": "pueblo",
           "gate_result": "pass", "gbp_phone": "+17195550100", "lead_lists": ["run1"]}


def build(*, audits=(pub(),), sequences=(), touches=(), replies=(), deals=None, prospect=None,
          more=None):
    prospects = {"p1": {**PATRIOT, **(prospect or {})}, **(more or {})}
    return leads.build(audits=list(audits), sequences=list(sequences), prospects=prospects,
                       touches=list(touches), replies=list(replies), deals=deals or {}, now=NOW)


def one(**kw):
    rows = build(**kw)
    assert len(rows) == 1
    return rows[0]


# ── Email stage, from the ledger ──────────────────────────────────────────────


def test_a_published_report_with_nothing_sent_is_new_and_needs_a_call_or_email():
    r = one()
    assert (r["status"], r["email"], r["next"], r["attention"]) == (
        "new", "not_contacted", "Call, or send email 1", True)
    assert r["last"] is None and r["audit_id"] == "a1"


def test_a_sent_email_puts_the_lead_in_sequence_with_the_next_due_date():
    r = one(sequences=[seq_after(1)], touches=[email(1)])
    assert r["email"] == "in_sequence" and r["status"] == "new"
    assert r["next"] == "Email 2 of 4 due Oct 11" and not r["attention"]
    assert r["last"]["text"] == "Email 1 · Oct 08"


def test_an_email_that_has_come_due_needs_action():
    r = one(sequences=[seq_after(1, sent_at=NOW - 10 * DAY)], touches=[email(1, NOW - 10 * DAY)])
    assert r["next"] == "Email 2 of 4 due now" and r["attention"]


def test_a_reply_asks_for_a_status():
    r = one(sequences=[seq_after(1)], touches=[email(1)], replies=[reply(outreach.INTERESTED)])
    assert (r["email"], r["email_detail"]) == ("replied", "")
    assert r["attention"] and r["reply"]["kind"] == "ok" and "Thursday" in r["reply"]["excerpt"]
    assert r["next"] == "Reply came in: set the status once you talk"


def test_a_not_interested_reply_closes_the_email_side_only():
    r = one(touches=[email(1)], replies=[reply(outreach.NOT_INTERESTED)])
    assert (r["email"], r["email_detail"]) == ("closed", "Not interested")
    assert r["status"] == "new", "the status is a person's call"


def test_a_finished_sequence_with_no_reply_is_closed_with_its_reason():
    r = one(sequences=[seq_after(4)], touches=[email(n) for n in range(1, 5)])
    assert r["email"] == "closed" and r["email_detail"] == "sequence complete, no reply"


def test_a_waiting_sequence_says_what_it_needs():
    r = one(sequences=[seq_after(1, status=outreach.WAITING, last_intent=outreach.OTHER)],
            touches=[email(1)])
    assert r["next"] == "Needs you: a reply to read" and r["attention"]


def test_an_unanswered_call_says_so():
    r = one(touches=[("p1", {"channel": "call", "sent_at": NOW, "answered": False})])
    assert r["last"]["text"] == "Call, no answer · Oct 09"


def test_an_incoming_call_is_not_counted_as_contacting_them():
    rows = build(touches=[("p1", {"channel": "call", "direction": "incoming", "sent_at": NOW})])
    assert rows[0]["email"] == "not_contacted"


# ── Status, owner, pain ───────────────────────────────────────────────────────


def test_a_set_status_and_owner_show_on_the_row():
    r = one(deals={"p1": {"status": "callback", "owner": "Dillon"}})
    assert (r["status"], r["status_label"], r["owner"]) == ("callback", "Callback", "Dillon")
    assert (r["next"], r["attention"]) == ("Call them back", True)


@pytest.mark.parametrize("stage, status", [("call_booked", "call_booked"), ("proposal_sent", "proposal_sent"),
                                           ("won", "won"), ("lost", "not_interested")])
def test_an_old_hand_set_stage_reads_as_its_status(stage, status):
    assert one(deals={"p1": {"stage": stage}})["status"] == status


def test_a_suppressed_prospect_is_do_not_contact_whatever_else_happened():
    r = one(touches=[email(1)], deals={"p1": {"status": "callback"}}, prospect={"suppressed": True})
    assert r["status"] == "do_not_contact" and r["next"] == "" and not r["attention"]


def test_finished_statuses_have_no_next_step():
    for status in ("won", "not_interested"):
        r = one(deals={"p1": {"status": status}})
        assert r["next"] == "" and not r["attention"]


def test_a_callback_with_a_day_waits_until_that_day():
    later = one(deals={"p1": {"status": "callback", "callback_on": "2026-10-14"}})
    assert (later["next"], later["attention"], later["callback_label"]) == ("Call back Oct 14", False, "Oct 14")
    due = one(deals={"p1": {"status": "callback", "callback_on": "2026-10-09"}})
    assert (due["next"], due["attention"], due["callback_due"]) == ("Call back today", True, True)
    assert one(deals={"p1": {"status": "new", "callback_on": "2026-10-01"}})["callback_on"] == "", "only a callback has a day"


def test_an_answered_call_after_the_status_moved_asks_for_its_outcome():
    call = ("p1", {"channel": "call", "sent_at": NOW - DAY, "answered": True, "duration": 240})
    r = one(touches=[call], deals={"p1": {"status": "no_answer", "status_at": NOW - 2 * DAY}})
    assert (r["next"], r["attention"], r["needs_outcome"]) == ("Log the call outcome", True, True)
    settled = one(touches=[call], deals={"p1": {"status": "callback", "status_at": NOW, "callback_on": "2026-10-20"}})
    assert not settled["needs_outcome"], "the outcome was recorded after the call"
    assert not one(touches=[call], deals={"p1": {"status": "won"}})["needs_outcome"]


def test_callbacks_due_sort_above_unrecorded_calls_above_everything_else():
    call = ("p2", {"channel": "call", "sent_at": NOW, "answered": True})
    rows = build(audits=[pub(), pub("p2", "b2"), pub("p3", "c3")], touches=[call],
                 deals={"p3": {"status": "callback"}},
                 more={"p2": {"business_name": "B", "gate_result": "pass", "lead_lists": ["r"]},
                       "p3": {"business_name": "C", "gate_result": "pass", "lead_lists": ["r"]}})
    assert [r["name"] for r in rows] == ["C", "B", "Patriot Roofing"]
    c = leads.counts(rows)
    assert (c["callbacks_due"], c["needs_outcome"], c["ready"]) == (1, 1, 1)


def test_the_latest_note_and_the_dialable_number_ride_on_the_row():
    r = one(deals={"p1": {"notes": [{"text": "old", "at": NOW - DAY}, {"text": "Wants a quote in January", "at": NOW}]}},
            prospect={"phone_e164": "+17195550100"})
    assert r["note"] == "Wants a quote in January" and r["tel"] == "+17195550100"


def test_pain_comes_from_the_audit_and_a_person_can_override_it():
    r = one()
    assert (r["pain"], r["pain_label"], r["pain_overridden"], r["pain_choice"]) == ("phone", "Phone", False, "auto")
    r = one(deals={"p1": {"pain_override": "website"}})
    assert (r["pain"], r["pain_overridden"], r["pain_choice"]) == ("website", True, "website")


def test_an_audit_with_no_pain_reads_as_unknown():
    assert one(audits=[pub(pain_point=None)])["pain"] == ""


# ── Who is on the master list ────────────────────────────────────────────────


def test_every_swept_prospect_is_a_lead_even_unaudited():
    r = one(audits=[])
    assert (r["audited"], r["next"], r["market"]) == (False, "Not audited yet", "Pueblo")


def test_a_scored_unpublished_audit_is_ready_to_call():
    r = one(audits=[scored()])
    assert r["audited"] and not r["published"] and r["next"] == "Ready to call"


def test_the_home_audit_is_the_outreach_one_then_published_then_latest_scored():
    older, newer = pub(audit_id="a1"), pub(audit_id="a2", published_at=NOW)
    latest_unpublished = scored(audit_id="a3", finished_at=NOW)
    assert leads.home_audit("p1", {"audit_id": "a1"}, [older, newer])["audit_id"] == "a1"
    assert leads.home_audit("p1", None, [older, newer, latest_unpublished])["audit_id"] == "a2"
    assert leads.home_audit("p1", None, [scored(audit_id="a4"), latest_unpublished])["audit_id"] == "a3"


def test_gate_excluded_prospects_are_hidden_unless_asked_for():
    rows = build(audits=[], prospect={"gate_result": "fail"})
    assert leads.apply(rows, leads.Filters()) == []
    assert len(leads.apply(rows, leads.Filters(include_excluded=True))) == 1
    overridden = build(audits=[], prospect={"gate_result": "fail", "gate_override": "pass"})
    assert len(leads.apply(overridden, leads.Filters())) == 1


# ── Filters and call lists ────────────────────────────────────────────────────


def _mixed():
    return build(
        audits=[pub(), pub("p2", "b2", pain_point="website", segment="Invisible Pro"), scored("p3", "c3", pain_point=None, segment=None)],
        deals={"p2": {"owner": "Sam", "status": "no_answer"}},
        more={"p2": {"business_name": "Summit Roofing", "city": "Denver", "market_id": "denver", "gate_result": "pass",
                     "lead_lists": ["run2"]},
              "p3": {"business_name": "Apex", "city": "Pueblo", "market_id": "pueblo", "gate_result": "review",
                     "lead_lists": ["run1"]},
              "p4": {"business_name": "Gone", "city": "Pueblo", "market_id": "pueblo", "suppressed": True,
                     "gate_result": "pass", "lead_lists": ["run1"]},
              "p5": {"business_name": "Old Sweep Co", "city": "Pueblo", "market_id": "pueblo", "gate_result": "pass"}})


def names(rows):
    return sorted(r["name"] for r in rows)


def test_filters_by_city_pain_status_owner_and_segment():
    rows = _mixed()
    F = leads.Filters
    assert names(leads.apply(rows, F(markets=("pueblo",)))) == ["Apex", "Patriot Roofing"]
    assert names(leads.apply(rows, F(pains=("website",)))) == ["Summit Roofing"]
    assert names(leads.apply(rows, F(pains=("unknown",)))) == ["Apex"]
    assert names(leads.apply(rows, F(statuses=("no_answer",)))) == ["Summit Roofing"]
    assert names(leads.apply(rows, F(owner="Sam"))) == ["Summit Roofing"]
    assert names(leads.apply(rows, F(owner=leads.UNOWNED))) == ["Apex", "Patriot Roofing"]
    assert names(leads.apply(rows, F(segments=("Leaky Bucket",)))) == ["Patriot Roofing"]
    assert names(leads.apply(rows, F(markets=("pueblo",), pains=("phone",)))) == ["Patriot Roofing"]


def test_only_city_run_leads_show_unless_earlier_sweeps_are_asked_for():
    rows = _mixed()
    assert "Old Sweep Co" not in names(leads.apply(rows, leads.Filters()))
    assert "Old Sweep Co" in names(leads.apply(rows, leads.Filters(include_earlier=True)))


def test_a_lead_list_is_one_city_run():
    rows = _mixed()
    assert names(leads.apply(rows, leads.Filters(runs=("run2",)))) == ["Summit Roofing"]
    assert names(leads.apply(rows, leads.Filters(runs=("run1",)))) == ["Apex", "Patriot Roofing"]
    assert leads.Filters(runs=("run2",)).describe({"run2": "Denver, CO · Dec 02"}) == "Denver, CO · Dec 02"


def test_do_not_contact_only_shows_when_asked_for():
    rows = _mixed()
    assert "Gone" not in names(leads.apply(rows, leads.Filters()))
    assert names(leads.apply(rows, leads.Filters(statuses=("do_not_contact",)))) == ["Gone"]


def test_filters_round_trip_through_a_query_string_and_a_saved_list():
    from starlette.datastructures import QueryParams

    f = leads.Filters.from_query(QueryParams(
        "market=pueblo,denver&pain=phone&status=new&status=bogus&owner=Sam&excluded=1&run=r1&earlier=1"))
    assert f.runs == ("r1",) and f.include_earlier
    assert (f.markets, f.pains, f.statuses, f.owner, f.include_excluded) == (
        ("pueblo", "denver"), ("phone",), ("new",), "Sam", True)
    assert leads.Filters.from_query(f.to_saved()) == f
    assert f.describe() == "one city run · Pueblo, Denver · Phone / AI voicemail · New · Owner: Sam · with earlier sweeps"


def test_the_best_call_comes_first_within_a_status():
    rows = build(audits=[scored(), scored("p2", "b2", segment="Dialed"), scored("p3", "c3", segment="Leaky Bucket",
                                                                              scores={"booked": 5, "found": 20})],
                 more={"p2": {"business_name": "B", "market_id": "pueblo", "gate_result": "pass", "lead_lists": ["r"]},
                       "p3": {"business_name": "C", "market_id": "pueblo", "gate_result": "pass", "lead_lists": ["r"]}})
    assert [r["name"] for r in rows] == ["C", "Patriot Roofing", "B"], "Leaky Bucket, leakiest Booked first"


def test_counts_tabs_and_board_columns_agree():
    rows = leads.apply(_mixed(), leads.Filters())
    c = leads.counts(rows)
    assert c["all"] == 3 and c["new"] == 2 and c["no_answer"] == 1
    assert names(leads.filter_rows(rows, tab="no_answer")) == ["Summit Roofing"]
    assert [col["key"] for col in leads.columns(rows)] == [s.key for s in leads.STATUSES]


def test_the_csv_carries_status_owner_and_pain():
    rows = leads.apply(_mixed(), leads.Filters(owner="Sam"))
    [row] = leads.csv_rows(rows, console_base="https://x")
    assert (row["status"], row["owner"], row["pain"], row["market"]) == ("No answer", "Sam", "Website", "Denver")
    assert set(row) == set(leads.CSV_COLUMNS)


# ── The page ──────────────────────────────────────────────────────────────────


def test_the_master_list_lands_on_needs_action_and_offers_board_and_csv():
    page = views.render_leads(_mixed(), csrf="t", operators=["Dillon", "Sam"])
    assert 'aria-selected="true">Needs action <b>2</b>' in page
    assert 'href="?view=board&amp;tab=action"' in page and "/console/leads/export.csv" in page
    assert 'action="/console/calllists"' in page, "save as call list"
    assert 'href="/console/leads"' in page and 'href="/console/calllists"' in page, "both in the nav"


def test_rows_are_for_reading_and_dialling_and_open_in_the_panel():
    """No form per row: a list of hundreds stays light, and a lead's status,
    owner and pain are set in the panel it opens."""
    page = views.render_leads(_mixed(), tab="all", csrf="t", operators=["Dillon", "Sam"])
    assert 'action="/console/leads/p1/' not in page, "no per-row forms"
    assert 'href="/console/audits/a1" data-work="p1"' in page, "the name opens the panel, and is still a link"
    assert 'href="tel:+17195550100"' in page and 'aria-label="Call Patriot Roofing"' in page
    assert '<dialog class="modal" id="work"' in page and "/panel'" in page
    assert page.count('class="checkbox checkbox-primary checkbox-sm pick-row"') == 3
    assert 'id="bulkbar" method="post" action="/console/leads/assign"' in page


def test_a_do_not_contact_lead_has_no_number_to_dial():
    """Rule 3: nothing on the list invites contact with a suppressed lead."""
    page = views.render_leads(_mixed(), filters=leads.Filters(statuses=("do_not_contact",)),
                              tab="do_not_contact", csrf="t")
    assert "Gone" in page and "tel:" not in page


def test_the_owner_is_a_quick_pick_and_active_filters_are_removable():
    f = leads.Filters(markets=("pueblo",), pains=("phone",), owner="Sam")
    page = views.render_leads(_mixed(), filters=f, tab="all", csrf="t", operators=["Dillon", "Sam"])
    assert 'class="on" aria-current="true">Sam</a>' in page and ">Everyone</a>" in page
    assert 'aria-label="Remove filter: Pueblo"' in page and 'aria-label="Remove filter: Phone / AI voicemail"' in page
    assert "Clear filters" in page
    listed = views.render_leads(_mixed(), filters=f, tab="all", csrf="t", operators=["Dillon", "Sam"],
                                call_list={"id": "cl1", "name": "Pueblo phone"})
    assert "Remove filter" not in listed, "a saved list's filters are fixed"


def test_the_board_shows_every_status_as_a_column():
    page = views.render_leads(_mixed(), view="board", tab="all", csrf="t")
    assert page.count('<section class="board-col"') == len(leads.STATUSES)
    assert page.count('<article class="lead-card') == 3
    assert 'data-work="p1"' in page and "<select" not in page.split('class="board"', 1)[1].split("</dialog>")[0]


def test_without_operators_there_is_no_owner_to_assign():
    page = views.render_leads(_mixed(), csrf="t", operators=[])
    assert 'aria-label="Set owner on ticked leads"' not in page


# ── Today ─────────────────────────────────────────────────────────────────────


def _today(**kw):
    call = ("p2", {"channel": "call", "sent_at": NOW, "answered": True})
    rows = build(audits=[pub(), pub("p2", "b2"), scored("p3", "c3")], touches=[call],
                 deals={"p3": {"status": "callback", "owner": "Sam"}, "p2": {"owner": "Dillon"}},
                 more={"p2": {"business_name": "Summit", "gate_result": "pass", "lead_lists": ["r"]},
                       "p3": {"business_name": "Apex", "gate_result": "pass", "lead_lists": ["r"]},
                       "p9": {"business_name": "Old Sweep Co", "gate_result": "pass"}})
    return views.render_today(**{"csrf": "t", "rows": rows, "operators": ["Dillon", "Sam"], **kw})


def test_today_counts_what_needs_a_call_and_links_each_count_to_its_list():
    page = _today()
    for label, n in (("Callbacks due", 1), ("Calls to log", 1), ("Ready to call", 1)):
        assert f'<div class="l">{label}</div><div class="n">{n}</div>' in page, label
    assert 'class="kpi" href="/console/leads?status=callback"' in page
    assert "Old Sweep Co" not in page, "earlier sweeps stay off Today"


def test_today_lists_who_to_call_in_order_with_a_number_to_tap():
    page = _today()
    queue = page.split("<h2>Call next</h2>")[1].split("</table>")[0]
    assert queue.index("Apex") < queue.index("Summit") < queue.index("Patriot Roofing"), "callback, unlogged call, ready"
    assert 'href="tel:+17195550100"' in queue and 'data-work="p1"' in queue
    assert '<dialog class="modal" id="work"' in page


def test_today_narrows_to_one_owner():
    page = _today(owner="Sam")
    queue = page.split("<h2>Call next</h2>")[1].split("</table>")[0]
    assert "Apex" in queue and "Summit" not in queue
    assert 'href="/console/leads?status=callback&amp;owner=Sam"' in page
    assert 'class="on" aria-current="true">Sam</a>' in page
    assert 'aria-current="true">Everyone</a>' in _today(owner="Mallory"), "an unknown owner is everyone"


def test_today_says_what_to_do_when_there_is_nothing_to_call():
    assert "Run a city and the roofers worth calling land here" in views.render_today(csrf="t")
    assert "Nothing waiting on Sam" in _today(owner="Sam", rows=build(audits=[]))


def test_today_shows_each_call_list_with_its_counts():
    page = _today(call_lists=[{"id": "cl1", "name": "Pueblo phone", "describe": "Pueblo", "total": 12,
                               "counts": {"action": 3, "callbacks_due": 2, "new": 7}}])
    assert 'href="/console/calllists/cl1">Pueblo phone</a>' in page
    assert "No call lists yet" in _today()


def test_the_home_route_serves_today_from_the_master_rows(client, deal_store):
    sign_in(client)
    page = client.get("/console").text
    assert "<h1>Today</h1>" in page and "Patriot Roofing" in page and "Pueblo phone" in page


def test_a_city_runs_sweep_page_points_to_where_the_calling_happens():
    page = views.render_batch("b1", [], {}, [], csrf="t", is_lead_list=True)
    assert 'href="/console/leads?run=b1"' in page
    assert "/console/leads?run=" not in views.render_batch("b1", [], {}, [], csrf="t")


# ── The call panel ────────────────────────────────────────────────────────────


def _panel(row=None, *, deal=None, touches=(), next_id="p2", prospect=None, reasons=("No way to book a time online.",)):
    from app.console import callnotes

    p = {**PATRIOT, "phone_e164": "+17195550100", "website_url": "https://patriot.example", **(prospect or {})}
    r = row or leads.one("p1", prospect=p, audits=[pub()], sequence=None, touches=list(touches), replies=[],
                         deal=deal or {}, now=NOW)
    notes = callnotes.build(prospect=p, audit=pub(), checks=[], definitions={}, findings_doc=None)
    return views.render_panel(row=r, notes=notes, reasons=list(reasons),
                              history=leads.history(list(touches), [], deal or {}),
                              operators=["Dillon", "Sam"], next_id=next_id, csrf="t")


def test_the_panel_leads_with_the_number_and_why_to_call():
    page = _panel()
    assert 'class="btn btn-primary btn-lg call" href="tel:+17195550100"' in page
    assert "Phone / AI voicemail" in page and "No way to book a time online." in page
    assert 'action="/console/leads/p1/outcome"' in page and 'name="next" value="p2"' in page
    assert 'name="status" value="no_answer"' in page and 'value="new"' not in page.split("outcomes")[1].split("</div>")[0]
    assert ">Save and next</button>" in page and 'name="callback_on"' in page
    assert "<html" not in page, "a fragment, not a page"


def test_the_last_lead_on_a_list_only_offers_save():
    assert "Save and next" not in _panel(next_id="")


def test_a_suppressed_lead_opens_with_nothing_to_dial_or_record():
    page = _panel(prospect={"suppressed": True})
    assert "tel:" not in page and "outcome-form" not in page and "Do not contact." in page


def test_the_history_shows_what_quo_reported_and_what_was_noted():
    touches = [{"channel": "call", "sent_at": NOW - DAY, "answered": True, "duration": 185,
                "summary": ["Owner wants pricing."], "next_steps": ["Send the report."],
                "link": "https://my.quo.com/c/2"},
               {"channel": "call", "sent_at": NOW - 2 * DAY, "answered": False, "duration": 0},
               {"channel": "call", "direction": "incoming", "sent_at": NOW, "answered": True, "duration": 40}]
    deal = {"notes": [{"text": "Call after 3pm", "at": NOW - DAY}],
            "history": [{"field": "status", "value": "no_answer", "at": NOW - 2 * DAY, "by": "quo"},
                        {"field": "owner", "value": "Sam", "at": NOW}]}
    events = leads.history(touches, [], deal)
    assert [e["title"] for e in events] == ["They called, 40 sec", "Call, 3 min", "Note",
                                           "Call, no answer", "Status: No answer (set from the unanswered call)"]
    assert events[1]["lines"] == ["Owner wants pricing.", "Next: Send the report."]
    page = _panel(touches=touches, deal=deal)
    assert "Owner wants pricing." in page and "Next: Send the report." in page and "Call after 3pm" in page
    assert 'href="https://my.quo.com/c/2"' in page


def test_the_panel_says_when_a_picked_up_call_has_no_outcome():
    touches = [{"channel": "call", "sent_at": NOW, "answered": True, "duration": 200}]
    assert "no outcome recorded since" in _panel(touches=touches, deal={"status": "no_answer", "status_at": NOW - DAY})
    assert "no outcome recorded since" not in _panel()


def test_pain_reasons_are_the_failed_checks_behind_the_label():
    from app.console import callnotes

    checks = [{"code": "B1", "status": "fail", "note": "Nobody can book a time without a call back."},
              {"code": "B7", "status": "pass", "note": "Open late."},
              {"code": "C3", "status": "fail", "note": "The site is slow on a phone."},
              {"code": "B3", "status": "fail", "note": "There is no way to text them."}]
    assert callnotes.pain_reasons("phone", checks) == ["Nobody can book a time without a call back.",
                                                        "There is no way to text them."]
    assert callnotes.pain_reasons("website", checks) == ["The site is slow on a phone."]
    assert callnotes.pain_reasons("website", [], has_website=False) == ["There is no website on their Google profile."]
    assert callnotes.pain_reasons("", checks) == []


# ── Routes ────────────────────────────────────────────────────────────────────


@pytest.fixture()
def deal_store(monkeypatch):
    import app.console.routes as routes
    from app.config import get_config

    written = {"deals": [], "sequences": [], "suppressions": [], "marked": [], "lists": []}
    open_seq = seq_after(1, sent_at=datetime.now(timezone.utc))
    monkeypatch.setattr(routes.store, "set_deal", lambda pid, **kw: written["deals"].append((pid, kw)))
    monkeypatch.setattr(routes.store, "get_sequence", lambda pid: open_seq)
    monkeypatch.setattr(routes.store, "save_sequence", lambda seq: written["sequences"].append(seq))
    monkeypatch.setattr(routes.store, "add_suppression", lambda *a: written["suppressions"].append(a))
    monkeypatch.setattr(routes.store, "mark_suppressed", lambda *a: written["marked"].append(a))
    monkeypatch.setattr(routes.store, "create_call_list",
                        lambda name, filters: written["lists"].append((name, filters)) or "cl1")
    saved = {"id": "cl1", "name": "Pueblo phone", "filters": {"market": ["pueblo"], "pain": ["phone"]}}
    monkeypatch.setattr(routes.store, "get_call_list", lambda i: saved if i == "cl1" else None)
    monkeypatch.setattr(routes.store, "all_call_lists", lambda: [saved])
    monkeypatch.setattr(routes.store, "lead_list_batches",
                        lambda: [{"batch_id": "run1", "market": "Pueblo, CO", "created_at": NOW}])
    for name, value in (("finished_audits", [pub()]), ("all_sequences", [open_seq]), ("all_touches", [email(1)]),
                        ("all_replies", []), ("all_deals", {}),
                        ("all_prospects", [{"place_id": "p1", **PATRIOT}])):
        monkeypatch.setattr(routes.store, name, lambda *a, _v=value, **k: _v)
    written["notes"], written["prospect"] = [], {"place_id": "p1", **PATRIOT}
    monkeypatch.setattr(routes.store, "add_deal_note", lambda pid, text, by="": written["notes"].append((pid, text, by)))
    monkeypatch.setattr(routes.store, "get_prospect", lambda pid: written["prospect"] if pid == "p1" else None)
    monkeypatch.setattr(routes.store, "get_deal", lambda pid: {"owner": "Sam"})
    monkeypatch.setattr(routes.store, "touches_for", lambda pid: [])
    monkeypatch.setattr(routes.store, "replies_for", lambda pid: [])
    monkeypatch.setattr(routes.store, "audits_for_prospect", lambda pid: [pub()])
    monkeypatch.setattr(routes.store, "audit_checks",
                        lambda aid: [{"code": "B1", "status": "fail", "note": "Nobody can book a time online."}])
    monkeypatch.setattr(routes.store, "all_check_defs", lambda: [{"code": "B1", "section": "booked", "title": "Booking"}])
    monkeypatch.setattr(routes.store, "get_draft_findings", lambda aid: None)
    monkeypatch.setenv("OPERATORS", "Dillon, Sam")
    get_config.cache_clear()
    yield written
    get_config.cache_clear()


def test_the_master_list_is_gated_and_renders(client, deal_store):
    assert client.get("/console/leads").status_code == 401
    sign_in(client)
    page = client.get("/console/leads?view=board").text
    assert "Patriot Roofing" in page and '<section class="board-col"' in page
    assert "Patriot Roofing" not in client.get("/console/leads?market=denver").text
    assert "Pueblo, CO · Oct 09" in page, "the run is a filter choice"


def test_the_lead_lists_page_splits_each_run(client, deal_store):
    sign_in(client)
    page = client.get("/console/leadlists").text
    assert 'href="/console/leads?run=run1"' in page and "Pueblo, CO · Oct 09" in page
    assert 'href="/console/leads?run=run1&amp;pain=phone">1</a>' in page


def test_a_status_that_ends_talks_is_recorded_and_stops_the_follow_ups(client, deal_store):
    csrf = sign_in(client)
    r = client.post("/console/leads/p1/status", data={"csrf": csrf, "status": "call_booked"},
                    follow_redirects=False, headers={"referer": "http://testserver/console/leads"})
    assert r.status_code == 303 and "notice=lead_set" in r.headers["location"]
    assert deal_store["deals"] == [("p1", {"status": "call_booked"})]
    closed = deal_store["sequences"][0]
    assert closed.status == outreach.CLOSED and closed.next_due_at is None
    assert closed.closed_reason == "status: call booked"
    assert deal_store["suppressions"] == []


def test_a_calling_status_leaves_the_sequence_alone(client, deal_store):
    csrf = sign_in(client)
    client.post("/console/leads/p1/status", data={"csrf": csrf, "status": "left_voicemail"}, follow_redirects=False)
    assert deal_store["deals"] == [("p1", {"status": "left_voicemail"})] and deal_store["sequences"] == []


def test_do_not_contact_suppresses_for_good(client, deal_store):
    csrf = sign_in(client)
    client.post("/console/leads/p1/status", data={"csrf": csrf, "status": "do_not_contact"}, follow_redirects=False)
    assert deal_store["suppressions"] == [("place_id", "p1", "do not contact (master list)")]
    assert deal_store["marked"] == [("p1", "do not contact (master list)")]
    assert deal_store["sequences"][0].status == outreach.CLOSED


def test_an_unknown_status_or_a_stale_form_changes_nothing(client, deal_store):
    csrf = sign_in(client)
    r = client.post("/console/leads/p1/status", data={"csrf": csrf, "status": "maybe"}, follow_redirects=False)
    assert "notice=lead_rejected" in r.headers["location"]
    assert client.post("/console/leads/p1/status", data={"csrf": "wrong", "status": "won"}).status_code == 403
    assert deal_store["deals"] == []


def test_owner_must_be_a_configured_operator(client, deal_store):
    csrf = sign_in(client)
    client.post("/console/leads/p1/owner", data={"csrf": csrf, "owner": "Sam"}, follow_redirects=False)
    client.post("/console/leads/p1/owner", data={"csrf": csrf, "owner": ""}, follow_redirects=False)
    r = client.post("/console/leads/p1/owner", data={"csrf": csrf, "owner": "Mallory"}, follow_redirects=False)
    assert "notice=lead_rejected" in r.headers["location"]
    assert deal_store["deals"] == [("p1", {"owner": "Sam"}), ("p1", {"owner": None})]


def test_pain_can_be_overridden_and_handed_back(client, deal_store):
    csrf = sign_in(client)
    client.post("/console/leads/p1/pain", data={"csrf": csrf, "pain": "website"}, follow_redirects=False)
    client.post("/console/leads/p1/pain", data={"csrf": csrf, "pain": "auto"}, follow_redirects=False)
    r = client.post("/console/leads/p1/pain", data={"csrf": csrf, "pain": "roof"}, follow_redirects=False)
    assert "notice=lead_rejected" in r.headers["location"]
    assert deal_store["deals"] == [("p1", {"pain_override": "website"}), ("p1", {"pain_override": None})]


def test_assign_sets_owner_and_status_on_every_ticked_lead(client, deal_store):
    csrf = sign_in(client)
    r = client.post("/console/leads/assign", data={"csrf": csrf, "ids": ["p1", "p2"], "owner": "Dillon",
                                                   "status": "no_answer"}, follow_redirects=False)
    assert "notice=lead_set" in r.headers["location"]
    assert deal_store["deals"] == [("p1", {"status": "no_answer"}), ("p1", {"owner": "Dillon"}),
                                   ("p2", {"status": "no_answer"}), ("p2", {"owner": "Dillon"})]


def test_assign_with_nothing_ticked_or_nothing_chosen_changes_nothing(client, deal_store):
    csrf = sign_in(client)
    for data in ({"csrf": csrf, "owner": "Sam"}, {"csrf": csrf, "ids": ["p1"]},
                 {"csrf": csrf, "ids": ["p1"], "owner": "Mallory"}):
        r = client.post("/console/leads/assign", data=data, follow_redirects=False)
        assert "notice=lead_rejected" in r.headers["location"]
    assert client.post("/console/leads/assign", data={"csrf": "x", "ids": ["p1"], "owner": "Sam"}).status_code == 403
    assert deal_store["deals"] == []


def test_saving_a_call_list_keeps_the_filters(client, deal_store):
    csrf = sign_in(client)
    r = client.post("/console/calllists", data={"csrf": csrf, "name": " Pueblo   phone ", "market": "pueblo",
                                                "pain": "phone", "status": "", "owner": ""}, follow_redirects=False)
    assert r.headers["location"].startswith("/console/calllists/cl1")
    [(name, filters)] = deal_store["lists"]
    assert name == "Pueblo phone" and filters["market"] == ["pueblo"] and filters["pain"] == ["phone"]
    r = client.post("/console/calllists", data={"csrf": csrf, "name": ""}, follow_redirects=False)
    assert "notice=lead_rejected" in r.headers["location"]


def test_a_call_list_renders_its_leads_and_exports_them(client, deal_store):
    sign_in(client)
    page = client.get("/console/calllists/cl1").text
    assert "Pueblo phone" in page and "Patriot Roofing" in page and "Pueblo · Phone / AI voicemail" in page
    index = client.get("/console/calllists").text
    assert 'href="/console/calllists/cl1"' in index
    csv = client.get("/console/calllists/cl1/export.csv")
    assert csv.status_code == 200 and "Patriot Roofing" in csv.text
    assert 'filename="pueblo-phone-' in csv.headers["content-disposition"]
    assert client.get("/console/calllists/nope").status_code == 404


def test_the_panel_route_is_gated_and_returns_the_fragment(client, deal_store):
    assert client.get("/console/leads/p1/panel").status_code == 401
    sign_in(client)
    page = client.get("/console/leads/p1/panel?next=p2").text
    assert "Patriot Roofing" in page and "Nobody can book a time online." in page
    assert 'name="next" value="p2"' in page and "<html" not in page
    assert 'value="p2"' not in client.get("/console/leads/p1/panel?next=../x").text, "next must look like an id"
    assert client.get("/console/leads/nope/panel").status_code == 404


def test_an_outcome_records_status_callback_note_and_moves_to_the_next_lead(client, deal_store):
    csrf = sign_in(client)
    r = client.post("/console/leads/p1/outcome", follow_redirects=False,
                    headers={"referer": "http://testserver/console/calllists/cl1?tab=all&open=p1"},
                    data={"csrf": csrf, "status": "callback", "callback_on": "2026-12-09", "owner": "Dillon",
                          "pain": "website", "note": "  Ask for  Mike ", "go": "next", "next": "p2"})
    where = r.headers["location"]
    assert where.startswith("/console/calllists/cl1?tab=all&open=p2&notice=lead_set"), where
    assert deal_store["deals"] == [("p1", {"status": "callback"}), ("p1", {"callback_on": "2026-12-09"}),
                                   ("p1", {"owner": "Dillon"}), ("p1", {"pain_override": "website"})]
    assert deal_store["notes"] == [("p1", "Ask for Mike", "Dillon")]
    assert deal_store["sequences"] == [], "a callback does not stop the emails"


def test_an_outcome_that_is_not_a_callback_drops_a_leftover_callback_day(client, deal_store):
    csrf = sign_in(client)
    r = client.post("/console/leads/p1/outcome", follow_redirects=False,
                    data={"csrf": csrf, "status": "no_answer", "callback_on": "2026-12-09", "owner": "Sam", "go": "stay",
                          "next": "p2"})
    assert "open=" not in r.headers["location"], "Save stays put"
    assert deal_store["deals"] == [("p1", {"status": "no_answer"}), ("p1", {"callback_on": None})]


def test_a_note_alone_is_an_outcome_too(client, deal_store):
    csrf = sign_in(client)
    client.post("/console/leads/p1/outcome", data={"csrf": csrf, "note": "Gatekeeper is Dana", "owner": "Sam",
                                                   "pain": "auto"}, follow_redirects=False)
    assert deal_store["deals"] == [] and deal_store["notes"] == [("p1", "Gatekeeper is Dana", "Sam")]


def test_an_outcome_on_a_suppressed_lead_changes_nothing(client, deal_store):
    csrf = sign_in(client)
    deal_store["prospect"]["suppressed"] = True
    r = client.post("/console/leads/p1/outcome", data={"csrf": csrf, "status": "callback", "note": "x"},
                    follow_redirects=False)
    assert "notice=lead_rejected" in r.headers["location"]
    assert deal_store["deals"] == [] and deal_store["notes"] == []


def test_a_bad_outcome_or_a_stale_form_changes_nothing(client, deal_store):
    csrf = sign_in(client)
    for data in ({"status": "maybe"}, {"status": "callback", "callback_on": "next tuesday"},
                 {"owner": "Mallory"}, {"pain": "roof"}):
        r = client.post("/console/leads/p1/outcome", data={"csrf": csrf, **data}, follow_redirects=False)
        assert "notice=lead_rejected" in r.headers["location"], data
    assert client.post("/console/leads/p1/outcome", data={"csrf": "x", "status": "won"}).status_code == 403
    assert client.post("/console/leads/nope/outcome", data={"csrf": csrf, "status": "won"}).status_code == 404
    assert deal_store["deals"] == [] and deal_store["notes"] == []


# ── On the prospect page ──────────────────────────────────────────────────────


def _prospect(deal=None, prospect=None, operators=()):
    return views.render_audit(audit={"audit_id": "a1", "prospect_id": "p1", "scores": {}, "report_slug": "x",
                                     "pain_point": "phone"},
                              prospect={"business_name": "Patriot Roofing", **(prospect or {})}, checks=[],
                              definitions={},
                              findings={"status": "approved", "selected": [1, 2, 3],
                                        "findings": [{"ordinal": i, "what_we_saw": f"s{i}"} for i in range(1, 7)]},
                              evidence=[], csrf="t", deal=deal, operators=operators)


def test_the_prospect_page_shows_where_the_lead_stands_and_opens_the_panel():
    page = _prospect(operators=("Dillon",), prospect={"gbp_phone": "(719) 555-0100"})
    assert 'action="/console/leads/p1/' not in page, "status, owner and pain are set in the panel"
    assert page.count('data-work="p1"') == 2, "Log outcome in the header, Update on the lead line"
    assert 'href="tel:+17195550100"' in page and 'aria-label="Call Patriot Roofing"' in page
    assert '<dialog class="modal" id="work"' in page
    assert ">New</span>" in page and "No owner" in page and ">Phone</span>" in page
    assert 'href="/console/leads">Master list</a>' in page, "the way back is the list you call from"


def test_the_prospect_page_has_a_way_down_its_own_length():
    page = _prospect()
    for anchor in ("lead", "findings", "on-report", "technical", "reach", "checks"):
        assert f'href="#{anchor}"' in page and f'id="{anchor}"' in page, anchor
    assert page.index('id="checks"') < page.index('id="callnotes"'), "checks are a section, not an afterthought"


def test_a_status_that_ends_talks_replaces_the_next_email_prompt():
    page = _prospect(deal={"status": "call_booked", "owner": "Dillon"}, operators=("Dillon",))
    assert "Status: Call booked" in page and "Write email" not in page
    assert ">Call booked</span>" in page and ">Dillon</span>" in page


def test_a_suppressed_prospect_page_offers_no_call_and_no_outcome():
    page = _prospect(prospect={"gbp_phone": "(719) 555-0100", "suppressed": True})
    assert "tel:" not in page and 'data-work="p1"' not in page
