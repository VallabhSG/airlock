"""The approval page (ADR 0004): one server-rendered page where a person of the host application sees what agents
want to change in one tenant's CRM, approves or rejects it, and asks for a write to be undone.

It is a window onto the host routes, not a second way in. The list is approvals.pending, the code path of
GET /approvals/pending, so opening the page is what marks a diff shown (T3); every button calls approvals.decide or
actions.undo with the session's tenant and person, and a refusal is shown with its reason and status. Who the person
is stays the host application's job (DESIGN.md, Limits): the sign-in form takes the host key once, with the tenant,
user id and role the host would vouch for, and the page keeps them in a signed, HttpOnly session cookie. A demo
surface: no framework, no script, the standard library only, and every value is escaped by e(). Served only with
AIRLOCK_PAGE=1, and only with a host key of at least MIN_HOST_KEY characters.
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import UTC
from html import escape
from typing import Literal
from urllib.parse import parse_qsl, quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from airlock import approvals
from airlock.actions import Refused, undo
from airlock.db import connect

COOKIE = "airlock_session"
SESSION_SECONDS = 8 * 3600
MIN_HOST_KEY = 32  # characters: a copied cookie lets anyone test guesses at the key that signed it, offline
DECISIONS = {"approve": "approved", "reject": "rejected"}
HEADERS = {
    "Cache-Control": "no-store",  # a page of decisions is never shown from a cache
    # Behind the escaping: no script runs here, no other site can frame the buttons, forms post only to this origin,
    # and no <base> element can send the page's relative links elsewhere.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self';"
                               " base-uri 'none'; frame-ancestors 'none'",
}


def enabled() -> bool:
    """AIRLOCK_PAGE=1, read per request as the host key is: a deployment shows no form that takes the host key
    unless asked to."""
    return os.environ.get("AIRLOCK_PAGE") == "1"


def _served() -> None:
    """Runs first on every /page route. Off, the answer is 404 Not Found, as for a path that does not exist."""
    if not enabled():
        raise HTTPException(404)


router = APIRouter(prefix="/page", dependencies=[Depends(_served)])


# --- The session: a signed cookie, never the host key itself ---

def _host_key() -> bytes:
    """AIRLOCK_HOST_KEY, read per request as api.host_only does. One under MIN_HOST_KEY characters counts as none:
    no sign-in, no valid session."""
    key = os.environ.get("AIRLOCK_HOST_KEY", "")
    return key.encode() if len(key) >= MIN_HOST_KEY else b""


def require_host_key() -> None:
    """At the API's startup: with the page on, a host key under MIN_HOST_KEY characters (or none) stops the process,
    saying why, rather than serving a page that refuses every sign-in."""
    if enabled() and not _host_key():
        raise SystemExit(f"AIRLOCK_PAGE=1 needs an AIRLOCK_HOST_KEY of at least {MIN_HOST_KEY} characters")


def _mac(data: bytes) -> bytes:
    """Keyed by the host key: no second secret to keep, and changing the host key ends every session. The price is
    that a copied cookie is a test for guesses at the host key, hence MIN_HOST_KEY (ADR 0004)."""
    return hmac.new(_host_key(), b"airlock-page-session:" + data, hashlib.sha256).hexdigest().encode()


def _secure(request: Request) -> bool:
    """The cookie's Secure flag: over HTTPS as uvicorn sees the request, or always with AIRLOCK_PAGE_SECURE_COOKIE=1
    (behind a TLS proxy that uvicorn does not trust, it sees http; ADR 0004)."""
    return request.url.scheme == "https" or os.environ.get("AIRLOCK_PAGE_SECURE_COOKIE") == "1"


def _cookie(session: dict) -> str:
    data = base64.urlsafe_b64encode(json.dumps(session).encode())
    return (data + b"." + _mac(data)).decode()


def session_of(request: Request) -> dict | None:
    """The signed-in person, or None: no cookie, a signature that does not match (changed in the browser, or signed
    under another host key), expired, or no host key configured (then, like the host routes, closed to everyone)."""
    data, _, mac = request.cookies.get(COOKIE, "").encode().rpartition(b".")
    if not _host_key() or not hmac.compare_digest(mac, _mac(data)):
        return None
    session = json.loads(base64.urlsafe_b64decode(data))
    return session if session["exp"] > time.time() else None


async def form(request: Request) -> dict[str, str]:
    """The posted form's fields, parsed with the standard library: FastAPI's Form() needs python-multipart."""
    return dict(parse_qsl((await request.body()).decode(errors="replace")))


def signed_in(request: Request, fields: dict = Depends(form)) -> dict:
    """Every button: a valid session, and the form's CSRF token equal to the session's, else 403. Nothing else in the
    form is read: the tenant, user and role come from the session, so a forged form cannot change them."""
    session = session_of(request)
    if session is None:
        raise Refused(403, "host_key_required")
    if not hmac.compare_digest(fields.get("csrf", "").encode(), session["csrf"].encode()):
        raise Refused(403, "csrf_token_invalid")
    return session


# --- Routes ---

@router.get("/login")
def sign_in_form(tenant_id: str = "") -> HTMLResponse:
    return _html(_sign_in(tenant_id))


@router.post("/login")
def sign_in(request: Request, fields: dict = Depends(form)) -> Response:
    """The host key, once. The tenant, user id and role are taken as the host application would vouch for them."""
    tenant, user, role = (fields.get(name, "") for name in ("tenant_id", "user_id", "role"))
    if not _host_key() or not hmac.compare_digest(fields.get("host_key", "").encode(), _host_key()):
        return _html(_sign_in(tenant, refused="host_key_required"), 403)
    if not (0 < len(tenant) <= 100 and 0 < len(user) <= 200 and role in approvals.ROLES):  # the API's limits
        return _html(_sign_in(tenant, refused="invalid_sign_in"), 422)
    session = {"tenant_id": tenant, "user_id": user, "role": role, "csrf": secrets.token_urlsafe(32),
               "exp": time.time() + SESSION_SECONDS}
    response = RedirectResponse("/page", status_code=303)
    response.set_cookie(COOKIE, _cookie(session), max_age=SESSION_SECONDS, path="/page", httponly=True,
                        samesite="strict", secure=_secure(request))
    return response


@router.post("/logout", dependencies=[Depends(signed_in)])
def sign_out(request: Request) -> Response:
    """Deletes this browser's cookie. The session lives in the cookie alone, so a copy taken before stays valid
    until its exp or a new host key (ADR 0004)."""
    response = RedirectResponse("/page/login", status_code=303)
    response.delete_cookie(COOKIE, path="/page", httponly=True, samesite="strict", secure=_secure(request))
    return response


@router.get("")
def page(request: Request) -> Response:
    session = session_of(request)
    if session is None:  # nothing is listed, so nothing is marked shown
        return RedirectResponse("/page/login", status_code=303)
    return _html(_queue(session))


@router.post("/actions/{action_id}/{verb}")
def act(action_id: UUID, verb: Literal["approve", "reject", "undo"],
        session: dict = Depends(signed_in)) -> HTMLResponse:
    """A button: the host route's own logic, then the page again with what happened, or with the refusal's reason
    and status."""
    tenant, user = session["tenant_id"], session["user_id"]
    try:
        if verb == "undo":
            row, created = undo(action_id, tenant, user)
            notice = f"Undo {'requested' if created else 'already asked for'}: action {row['id']} is {row['state']}."
        else:
            row = approvals.decide(action_id, tenant, DECISIONS[verb], user, session["role"])
            notice = f"Action {row['id']} is now {row['state']}."
    except Refused as e:
        return _html(_queue(session, refused=f"{e.status} {e.detail['reason']}"), e.status)
    return _html(_queue(session, notice=notice))


# --- Rendering. Every value goes through e(). ---

STYLE = """
body { font: 15px/1.45 system-ui, sans-serif; max-width: 62rem; margin: 0 auto; padding: 1rem; color: #1a1a1a; }
table { border-collapse: collapse; margin: .4rem 0; } td, th { border: 1px solid #ccc; padding: .25rem .5rem; text-align: left; }
section { border: 1px solid #bbb; border-radius: 6px; padding: .5rem 1rem; margin: .8rem 0; }
form { display: inline; } button { margin-right: .4rem; } label { display: block; margin: .4rem 0; }
.refused { background: #fde2e2; padding: .5rem; } .notice { background: #e0f4e4; padding: .5rem; }
.warn { color: #8a4b00; } .muted { color: #666; font-size: 13px; }
"""

OUTCOMES = """
    SELECT a.id, a.kind, a.record_id, a.payload, a.state, a.overwrote_edit, a.settled_by, a.parent_action_id,
           (SELECT max(l.at) FROM audit_log l WHERE l.action_id = a.id) AS at
      FROM actions a
     WHERE a.tenant_id = %s AND a.state IN ('written', 'stale', 'undone', 'needs_human')
     ORDER BY at DESC
     LIMIT 20
"""


def e(value) -> str:
    return escape("" if value is None else str(value))


def _when(t) -> str:
    return f"{t.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _html(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Airlock approvals</title><style>{STYLE}</style></head><body>{body}</body></html>",
        status, headers=HEADERS)


def _banner(notice: str, refused: str) -> str:
    return (f'<p class="refused">Refused: {e(refused)}</p>' if refused else "") + (
        f'<p class="notice">{e(notice)}</p>' if notice else "")


def _sign_in(tenant_id: str, refused: str = "") -> str:
    return f"""<h1>Airlock approvals</h1>{_banner("", refused)}
<form method="post" action="/page/login">
<label>Host key <input type="password" name="host_key" required autocomplete="off"></label>
<label>Tenant <input name="tenant_id" value="{e(tenant_id)}" required maxlength="100"></label>
<label>User id <input name="user_id" required maxlength="200"></label>
<label>Role <select name="role"><option>rep</option><option selected>manager</option></select></label>
<button>Sign in</button></form>
<p class="muted">A demo surface. Identity is the host application's job: Airlock trusts the tenant, user and role
given here, as it trusts what the host sends to its API (DESIGN.md, Limits).</p>"""


def _queue(session: dict, notice: str = "", refused: str = "") -> str:
    tenant = session["tenant_id"]
    items = approvals.pending(tenant)  # GET /approvals/pending's code path: what it returns is now shown (T3)
    with connect() as conn:
        outcomes = conn.execute(OUTCOMES, (tenant,)).fetchall()

    def button(action_id, verb: str) -> str:
        return (f'<form method="post" action="/page/actions/{e(action_id)}/{verb}">'
                f'<input type="hidden" name="csrf" value="{e(session["csrf"])}">'
                f"<button>{verb.capitalize()}</button></form>")

    pending = "".join(_item(item, button) for item in items) or "<p>Nothing waits for a decision.</p>"
    done = "".join(
        f"<tr><td>{_when(o['at'])}</td><td>{e(o['kind'])} on {e(o['record_id'])}</td>"
        f"<td>{e('; '.join(f'{k}: {v}' for k, v in o['payload'].items()))}</td><td>{e(o['state'])}</td>"
        f"<td>{_flags(o)}</td>"
        f"<td>{button(o['id'], 'undo') if o['state'] == 'written' and o['kind'] != 'create_note' else ''}</td></tr>"
        for o in outcomes)
    return f"""<h1>Airlock approvals</h1>
<p>Tenant <b>{e(tenant)}</b>, signed in as <b>{e(session['user_id'])}</b> ({e(session['role'])}).
<a href="/page/login?tenant_id={e(quote(tenant))}">Sign in again</a></p>
<form method="post" action="/page/logout"><input type="hidden" name="csrf" value="{e(session['csrf'])}">
<button>Sign out</button></form>
{_banner(notice, refused)}
<h2>Waiting for a decision</h2>{pending}
<h2>Recent outcomes</h2>
<table><tr><th>When</th><th>Action</th><th>Change</th><th>State</th><th>Notes</th><th></th></tr>{done}</table>"""


def _item(item: dict, button) -> str:
    read = item["before_version"] is not None
    rows = "".join(f"<tr><td>{e(field)}</td><td>{(e(d['before']) or '<i>empty</i>') if read else '<i>not read yet</i>'}"
                   f"</td><td>{e(d['after'])}</td></tr>" for field, d in item["diff"].items())
    evidence = item["evidence"]
    why = (f"Evidence, {e(evidence['source'])}: <q>{e(evidence['quote'])}</q>" if evidence
           else f"Undo of action {e(item['parent_action_id'])}")
    if not read:
        warning = ("The before values have not been read from the CRM yet, so it cannot be approved"
                   " (diff_not_shown). Reload to try again.")
    elif item["before_version"] != item["read_version"]:
        warning = (f"The record changed since the agent read it (version {e(item['read_version'])}, now"
                   f" {e(item['before_version'])}): an approval is void, and the action will end stale.")
    else:
        warning = ""
    return f"""<section><h3>{e(item['kind'])} on {e(item['crm'])} record {e(item['record_id'])}</h3>
<table><tr><th>Field</th><th>Before</th><th>After</th></tr>{rows}</table>
<p>{why}</p>
<p>Needs a <b>{e(item['required_role'])}</b>. Decide by {_when(item['expires_at'])}.
<span class="muted">Action {e(item['action_id'])}</span></p>
{f'<p class="warn">{warning}</p>' if warning else ''}
<p>{button(item['action_id'], 'approve')}{button(item['action_id'], 'reject')}</p></section>"""


def _flags(outcome: dict) -> str:
    flags = [("overwrote a person's edit", outcome["overwrote_edit"]),
             ("settled by the reconciler", outcome["settled_by"] == "reconcile"),
             (f"undo of {outcome['parent_action_id']}", outcome["parent_action_id"])]
    return e("; ".join(text for text, on in flags if on))
