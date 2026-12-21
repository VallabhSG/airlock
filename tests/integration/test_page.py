"""The approval page (ADR 0004): a person signed in for one tenant sees that tenant's queue and decides through the
host routes' own code, and the page shows every refusal's reason. The browser is a TestClient with no host key
header: its only credential is the session cookie from the sign-in form. The page is on (AIRLOCK_PAGE=1) unless a test
turns it off, and the host key is the client fixture's, made up per run."""

import asyncio
import base64
import json
import os
import re
import secrets

import pytest
from fastapi.testclient import TestClient

from airlock import worker
from airlock.api import app, lifespan
from airlock.crm import ADAPTERS, FakeCrm
from airlock.page import COOKIE

NEW = "2027-02-15"


@pytest.fixture(autouse=True)
def page_on(monkeypatch):
    monkeypatch.setenv("AIRLOCK_PAGE", "1")


def key() -> str:
    return os.environ["AIRLOCK_HOST_KEY"]  # set by the client fixture


def sign_in(tenant="tenant-a", role="manager", host_key=None) -> tuple[TestClient, str]:
    """A browser signed in through the form, and the CSRF token on its page."""
    browser = TestClient(app)
    page = browser.post("/page/login", data={"host_key": host_key or key(), "tenant_id": tenant, "user_id": "pat",
                                             "role": role})
    token = re.search(r'name="csrf" value="([^"]+)"', page.text)
    return browser, token and token.group(1)


def press(browser, token, action_id, verb):
    return browser.post(f"/page/actions/{action_id}/{verb}", data={"csrf": token})


def propose(client, make_proposal, kind="update_close_date", payload=None, **overrides) -> str:
    body = make_proposal(kind=kind, payload=payload or {"close_date": NEW}, read_version=1, **overrides)
    return client.post("/actions", json=body).json()["id"]


def row(db, action_id) -> dict:
    return db.execute("SELECT a.state, p.shown_at FROM actions a LEFT JOIN approvals p ON p.action_id = a.id"
                      " WHERE a.id = %s", (action_id,)).fetchone()


def test_the_page_lists_only_its_tenant_and_cannot_decide_another_tenants_action(db, client, crm, make_proposal):
    ours = propose(client, make_proposal)
    theirs = propose(client, make_proposal, tenant_id="tenant-b")

    browser, token = sign_in("tenant-a")
    html = browser.get("/page").text

    assert ours in html and theirs not in html
    resp = press(browser, token, theirs, "approve")
    assert resp.status_code == 404 and "Refused: 404 not_found" in resp.text
    assert (row(db, theirs)["state"], row(db, theirs)["shown_at"]) == ("pending_approval", None)


def test_approve_and_reject_are_the_host_routes_decisions(db, client, crm, make_proposal):
    approve, reject = propose(client, make_proposal), propose(client, make_proposal, record_id="deal-2")
    browser, token = sign_in(role="rep")  # opening the page shows both diffs (T3)

    assert press(browser, token, approve, "approve").status_code == 200
    assert press(browser, token, reject, "reject").status_code == 200

    assert (row(db, approve)["state"], row(db, reject)["state"]) == ("approved", "rejected")
    audit = db.execute("SELECT actor, detail FROM audit_log WHERE action_id = %s AND event = 'approved'",
                       (approve,)).fetchone()
    assert (audit["actor"], audit["detail"]) == ("user:pat", {"role": "rep"})  # who the session says (T6)


def test_an_approval_before_the_diff_was_shown_is_refused(db, client, make_proposal):
    """No adapter in this process, so the page cannot read the before values: shown as not read, and refused."""
    action = propose(client, make_proposal)
    browser, token = sign_in()

    assert "not read yet" in browser.get("/page").text
    resp = press(browser, token, action, "approve")
    assert resp.status_code == 409 and "Refused: 409 diff_not_shown" in resp.text
    assert row(db, action)["state"] == "pending_approval"


def test_an_approval_after_the_deadline_is_refused(db, client, crm, make_proposal):
    action = propose(client, make_proposal)
    browser, token = sign_in()
    db.execute("UPDATE actions SET deadline_at = clock_timestamp() - interval '1 second' WHERE id = %s", (action,))

    resp = press(browser, token, action, "approve")
    assert resp.status_code == 409 and "Refused: 409 approval_expired" in resp.text


def test_a_rep_cannot_approve_what_needs_a_manager(db, client, crm, make_proposal):
    action = propose(client, make_proposal, kind="update_amount", payload={"amount": "60000.00"})
    browser, token = sign_in(role="rep")

    resp = press(browser, token, action, "approve")
    assert resp.status_code == 403 and "Refused: 403 role_not_allowed" in resp.text
    assert row(db, action)["state"] == "pending_approval"


def test_a_moved_record_is_flagged_and_its_approval_ends_stale(db, client, crm, make_proposal):
    action = propose(client, make_proposal)  # the agent read deal-1 at version 1
    crm.person_edits("deal-1", {"close_date": "2027-03-01"})  # a rep edits it: version 2
    browser, token = sign_in()

    assert "changed since the agent read it" in browser.get("/page").text
    assert press(browser, token, action, "approve").status_code == 200  # accepted, and void at step 5 (case 15)
    worker.run_once(crm=crm)

    assert row(db, action)["state"] == "stale"
    assert "<td>stale</td>" in browser.get("/page").text  # in the recent outcomes


def test_undo_from_the_page_makes_an_undo_that_waits_for_approval(db, client, crm, make_proposal):
    parent = propose(client, make_proposal)
    browser, token = sign_in()
    press(browser, token, parent, "approve")
    worker.run_once(crm=crm)

    assert f'action="/page/actions/{parent}/undo"' in browser.get("/page").text
    resp = press(browser, token, parent, "undo")

    assert resp.status_code == 200 and "Undo requested" in resp.text
    undo = db.execute("SELECT id, state FROM actions WHERE parent_action_id = %s", (parent,)).fetchone()
    assert undo["state"] == "pending_approval" and f"Undo of action {parent}" in resp.text


def test_undo_refusals_are_shown(db, client, crm, make_proposal):
    """An undo of a write that overwrote a person's edit is refused (S2): a person picks the value."""
    parent = propose(client, make_proposal)
    browser, token = sign_in()
    press(browser, token, parent, "approve")
    crm.person_edits_on_next_write = {"close_date": "2027-04-01"}
    worker.run_once(crm=crm)

    resp = press(browser, token, parent, "undo")
    assert resp.status_code == 409 and "Refused: 409 overwrote_edit" in resp.text
    assert "overwrote a person&#x27;s edit" in resp.text


def test_recent_outcomes_are_the_tenants_written_stale_undone_and_needs_human(db, client, make_proposal):
    ids = {state: client.post("/actions", json=make_proposal(record_id=state)).json()["id"]
           for state in ("written", "stale", "undone", "needs_human", "rejected")}
    other = client.post("/actions", json=make_proposal(tenant_id="tenant-b", record_id="elsewhere")).json()["id"]
    for state, action_id in [*ids.items(), ("written", other)]:
        db.execute("UPDATE actions SET state = %s WHERE id = %s", (state, action_id))
    browser, _ = sign_in()

    html = browser.get("/page").text
    for state in ("written", "stale", "undone", "needs_human"):
        assert f"create_note on {state}</td>" in html
    assert "create_note on rejected" not in html and "elsewhere" not in html


def test_without_a_session_or_with_a_bad_csrf_token_nothing_is_decided(db, client, crm, make_proposal):
    action = propose(client, make_proposal)

    # No session: the host key header alone is not the page's credential, and the queue is not opened.
    anonymous = TestClient(app, headers={"X-Airlock-Host-Key": key()})
    resp = anonymous.get("/page", follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, "/page/login")
    assert row(db, action)["shown_at"] is None
    resp = anonymous.post(f"/page/actions/{action}/reject", data={"csrf": "x"})
    assert (resp.status_code, resp.json()["detail"]) == (403, {"reason": "host_key_required"})

    # A wrong host key gets no session.
    browser = TestClient(app)
    resp = browser.post("/page/login", data={"host_key": "guess", "tenant_id": "tenant-a", "user_id": "pat",
                                             "role": "manager"})
    assert resp.status_code == 403 and COOKIE not in browser.cookies

    # Signed in, but the form's token is missing or not the session's (a cross-site form).
    browser, token = sign_in()
    for data in ({}, {"csrf": token[:-1] + ("A" if token[-1] != "A" else "B")}):
        resp = browser.post(f"/page/actions/{action}/reject", data=data)
        assert (resp.status_code, resp.json()["detail"]) == (403, {"reason": "csrf_token_invalid"})
    assert row(db, action)["state"] == "pending_approval"


def test_the_session_cookie_is_httponly_strict_signed_and_holds_no_host_key(db, client, crm, make_proposal, monkeypatch):
    propose(client, make_proposal)
    resp = TestClient(app).post("/page/login", follow_redirects=False,
                                data={"host_key": key(), "tenant_id": "tenant-a", "user_id": "pat", "role": "rep"})
    cookie = resp.headers["set-cookie"]
    assert all(flag in cookie for flag in ("HttpOnly", "SameSite=strict", "Path=/page"))
    value = cookie.split(";")[0].removeprefix(f"{COOKIE}=")
    data, mac = value.split(".")
    assert key() not in base64.urlsafe_b64decode(data).decode()

    browser, _ = sign_in()
    assert key() not in browser.get("/page").text
    # Changed in the browser (another tenant, the same signature): refused.
    session = json.loads(base64.urlsafe_b64decode(data)) | {"tenant_id": "tenant-b"}
    forged = TestClient(app, cookies={COOKIE: base64.urlsafe_b64encode(json.dumps(session).encode()).decode()
                                      + "." + mac})
    assert forged.get("/page", follow_redirects=False).status_code == 303
    # A new host key ends every session.
    monkeypatch.setenv("AIRLOCK_HOST_KEY", secrets.token_urlsafe(32))
    assert browser.get("/page", follow_redirects=False).status_code == 303


def test_the_cookie_is_secure_over_https_or_when_forced_for_a_tls_proxy(db, client, monkeypatch):
    def cookie(base_url="http://testserver") -> str:
        return TestClient(app, base_url=base_url).post("/page/login", follow_redirects=False, data={
            "host_key": key(), "tenant_id": "tenant-a", "user_id": "pat", "role": "rep"}).headers["set-cookie"]

    assert "Secure" not in cookie() and "Secure" in cookie("https://testserver")
    monkeypatch.setenv("AIRLOCK_PAGE_SECURE_COOKIE", "1")  # behind a TLS proxy uvicorn does not trust, it sees http
    assert "Secure" in cookie()


def test_sign_out_needs_the_session_and_its_csrf_token_and_deletes_the_cookie(db, client):
    browser, token = sign_in()
    assert 'action="/page/logout"' in browser.get("/page").text

    for data in ({}, {"csrf": token[:-1] + ("A" if token[-1] != "A" else "B")}):  # a cross-site form
        resp = browser.post("/page/logout", data=data)
        assert (resp.status_code, resp.json()["detail"]) == (403, {"reason": "csrf_token_invalid"})
    assert browser.get("/page", follow_redirects=False).status_code == 200  # still signed in
    resp = TestClient(app).post("/page/logout", data={"csrf": token})  # no session
    assert (resp.status_code, resp.json()["detail"]) == (403, {"reason": "host_key_required"})

    resp = browser.post("/page/logout", data={"csrf": token}, follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, "/page/login")
    assert all(part in resp.headers["set-cookie"] for part in (f"{COOKIE}=", "Max-Age=0", "Path=/page"))
    assert COOKIE not in browser.cookies
    assert browser.get("/page", follow_redirects=False).status_code == 303


def test_every_page_allows_no_script_no_framing_no_base_and_posts_to_itself_only(db, client):
    browser, _ = sign_in()
    for resp in (browser.get("/page/login"), browser.get("/page")):
        csp = resp.headers["content-security-policy"]
        assert all(rule in csp for rule in ("default-src 'none'", "form-action 'self'", "base-uri 'none'",
                                            "frame-ancestors 'none'"))
        assert resp.headers["cache-control"] == "no-store"


def test_without_airlock_page_every_page_route_is_not_found(db, client, crm, make_proposal, monkeypatch):
    browser, token = sign_in()  # while the page was on
    action = propose(client, make_proposal)
    monkeypatch.delenv("AIRLOCK_PAGE")

    for resp in (browser.get("/page/login"), browser.get("/page", follow_redirects=False),
                 browser.post("/page/login", data={"host_key": key(), "tenant_id": "tenant-a", "user_id": "pat",
                                                    "role": "manager"}),
                 press(browser, token, action, "approve"), browser.post("/page/logout", data={"csrf": token})):
        assert (resp.status_code, resp.json()) == (404, {"detail": "Not Found"})  # as for a path that does not exist
    assert (row(db, action)["state"], row(db, action)["shown_at"]) == ("pending_approval", None)
    assert client.get("/approvals/pending", params={"tenant_id": "tenant-a"}).status_code == 200  # host routes are on


def test_a_host_key_under_32_characters_signs_nobody_in_and_stops_the_api_with_the_page_on(db, client, monkeypatch):
    long_enough = secrets.token_urlsafe(32)[:32]
    monkeypatch.setenv("AIRLOCK_HOST_KEY", long_enough)
    assert sign_in(host_key=long_enough)[1] is not None

    short = long_enough[:31]
    monkeypatch.setenv("AIRLOCK_HOST_KEY", short)
    browser, token = sign_in(host_key=short)  # the right key, but too short to sign a cookie with
    assert token is None and COOKIE not in browser.cookies
    with pytest.raises(SystemExit, match="at least 32 characters"):
        start_api()
    monkeypatch.delenv("AIRLOCK_PAGE")
    start_api()  # the page off: the API starts as before, whatever the key


def start_api() -> None:
    """The API's startup and shutdown, as uvicorn runs them (TestClient turns a SystemExit there into a
    CancelledError)."""
    async def run():
        async with lifespan(app):
            pass
    asyncio.run(run())


def test_every_value_is_escaped(db, client, make_proposal, monkeypatch):
    crm = FakeCrm(records={"deal-1": {"close_date": "<script>alert('before')</script>"}})
    monkeypatch.setitem(ADAPTERS, ("tenant-a", "fake"), crm)
    propose(client, make_proposal, evidence={"source": "email:<b>x</b>", "quote": "<script>alert('quote')</script>"})
    browser, _ = sign_in()

    html = browser.get("/page").text
    assert "<script" not in html and "<b>x" not in html
    assert "&lt;script&gt;alert(&#x27;before&#x27;)" in html and "&lt;script&gt;alert(&#x27;quote&#x27;)" in html
    login = browser.get("/page/login", params={"tenant_id": '"><script>alert(1)</script>'}).text
    assert "<script" not in login and "&quot;&gt;&lt;script&gt;" in login
