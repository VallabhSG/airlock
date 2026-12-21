# ADR 0004: The approval page

Date: 21 Dec 2026. Status: proposed (slice 8).

## Context

The plan always had one approval page (DESIGN.md, schedule, weeks 7–8): a person sees what an agent wants to change and approves or rejects it. Airlock is backend work, so the page is a window onto guarantees the backend already enforces, not a frontend. It must not become a second, weaker way into the host routes: those need the host key (`X-Airlock-Host-Key`) and a tenant, and a browser cannot be trusted to hold the key in a header, a URL or a script-readable store.

## Decision

One server-rendered page in `airlock/page.py`, served by the same FastAPI app under `/page`. No JavaScript, no framework, no build step, no new dependency: HTML is built with f-strings and every value goes through `html.escape`; form bodies are parsed with `urllib.parse.parse_qsl` (FastAPI's `Form()` would need `python-multipart`); the cookie is signed with `hmac`.

- **Off unless asked for.** Every `/page` route answers `404 Not Found`, as a path that does not exist, unless `AIRLOCK_PAGE=1`, so a deployment does not show a browser form that takes the host key by default. A router dependency checks it before any of the page's code runs (form parsing, the cookie). Like `AIRLOCK_HOST_KEY` it is read per request, which lets tests and the demo turn it on in-process; the router is always included, so a wrong method on a page path still answers 405, not 404.

- **Same code as the host routes.** The list is `approvals.pending(tenant)`, the code of `GET /approvals/pending`, so opening the page is what marks each diff shown (T3). Approve and reject call `approvals.decide`, undo calls `actions.undo`. Their refusals (`approval_expired`, `diff_not_shown`, `role_not_allowed`, `not_found`, `overwrote_edit`, ...) are shown on the page with their reason and HTTP status. A moved record is not a refusal in the backend (the approval is void at step 5), so the page flags it from `before_version ≠ read_version`, and the action shows up as `stale` under recent outcomes.
- **Recent outcomes.** The tenant's last 20 actions in `written`, `stale`, `undone` or `needs_human`, with an Undo button on each written update (whether undo is allowed is still `actions.undo`'s answer, shown like any refusal).

## The session and CSRF model

1. `GET /page/login` is a form: host key (a password field), tenant, user id, role. `POST /page/login` compares the key with `AIRLOCK_HOST_KEY` in constant time. Wrong key: 403 and no session.
2. On success the page sets one cookie, `airlock_session`: base64 JSON `{tenant_id, user_id, role, csrf, exp}` plus an HMAC-SHA256 of it. It is `HttpOnly`, `SameSite=Strict`, `Path=/page`, `Max-Age` 8 h (and `exp` is checked on the server), and `Secure` when the request's scheme is `https` or `AIRLOCK_PAGE_SECURE_COOKIE=1` is set. The host key is **not** in it, nor in any URL or page.
3. **The MAC is keyed by the host key itself** (with a purpose prefix), not by a second secret. Keyed this way, there is no extra variable to set, changing `AIRLOCK_HOST_KEY` ends every session, and with no key configured no session is valid, so the page is closed exactly when the host routes are. **The cost:** a copied cookie (from a shared machine, a log, a backup of the browser profile) is a data and MAC pair against which anyone can test guesses at the host key offline, as fast as they can compute HMAC-SHA256, with no rate limit and nothing in any log. A separate random secret (`AIRLOCK_PAGE_SECRET`) would close that: the cookie would then say nothing about the host key. **Chosen instead: the page requires a host key of at least 32 characters.** With `AIRLOCK_PAGE=1` and a shorter key (or none) the API refuses to start (`SystemExit` from its startup, as for a pool too small); and since the key is read per request, a shorter one also counts as none on every request: no sign-in, no valid session. Why this over a second secret: it is one check rather than a second variable to provision, rotate and keep beside the first, and the host key must be strong anyway, because the host routes answer guesses at it online, also without a rate limit, to anyone who can reach them, cookie or not. A random key of 32 characters or more (`python -c "import secrets; print(secrets.token_urlsafe(32))"` gives 43, 256 bits) puts both kinds of guessing out of reach. What a length check cannot see is a long key that is not random (a sentence); the docs say to generate it.
4. **The tenant and the person come from the session, never from a form.** A button posts only the action id (in the path) and the CSRF token, so a forged or edited form cannot switch the tenant; another tenant's action answers `not_found` (T2). Editing the cookie breaks its signature.
5. **CSRF.** The session holds a random token (`secrets.token_urlsafe(32)`); every form carries it as a hidden field, and each post compares it with the session's in constant time (403 `csrf_token_invalid`). Because the token lives inside the signed cookie, there is no server-side session store. `SameSite=Strict` already keeps a cross-site post from carrying the cookie; the token covers browsers or set-ups where it does not.
6. Every page is sent with `Cache-Control: no-store` and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'`: even if escaping were missed, no script would run, no injected `<base>` could send the page's relative form targets and links elsewhere, and no other site can frame the buttons.
7. **Sign-out.** `POST /page/logout`, behind the same session and CSRF checks as every button (a cross-site form cannot sign a person out), deletes the cookie and redirects to the sign-in form. The session lives only in the cookie, so there is nothing on the server to revoke: a copy taken before the sign-out stays valid until its `exp` (8 h) or until the host key changes.
8. **`Secure` behind a proxy.** The flag follows the scheme uvicorn reports. Behind a proxy that terminates TLS, uvicorn reports `https` only if it trusts the proxy's `X-Forwarded-Proto`: `--proxy-headers` (on by default) and `--forwarded-allow-ips` listing the proxy's address (by default only `127.0.0.1` and `::1` are trusted). A proxy elsewhere is not trusted, the scheme stays `http` and the flag is left off, so the browser would also send the cookie over plain HTTP. Start uvicorn with `--forwarded-allow-ips=<proxy address>`, or set `AIRLOCK_PAGE_SECURE_COOKIE=1`, which sets the flag whatever the scheme (and then the page works only over HTTPS).

**What this is not.** Identity remains the host application's job (DESIGN.md, Limits). The sign-in trusts the tenant, user id and role typed into it, just as the API trusts what the host sends; anyone with the host key can act as anyone in any tenant, which is what the key already allows. This page is a demo surface: a real host renders its own screens, signs in its own people and calls the host routes with the key from its server. There is no server-side session to revoke (above) and no login CSRF token (a forged sign-in needs the host key).

## Rejected

- **Jinja2, or Starlette's `SessionMiddleware`.** Neither is installed (`SessionMiddleware` needs `itsdangerous`), and one page does not need them.
- **The host key in the cookie, a URL or the page.** Anything holding the cookie store, the history or the HTML would hold the key.
- **A second secret for the MAC (`AIRLOCK_PAGE_SECRET`).** It would stop a copied cookie from testing guesses at the host key, but the 32-character minimum does that with one check instead of a second variable, and the host key has to be strong anyway (item 3).
- **HTTP Basic auth.** The browser resends the key on every request, keeps it until it quits, and gives no defence against cross-site posts.
- **A JavaScript front end calling the JSON routes.** The key would have to live where scripts can read it, and it is a frontend project.

## How to open it locally

With Postgres from `docker-compose.yml` (from the repo root):

```sh
docker compose up -d --wait
uv sync
uv run python -m airlock.migrate
uv run python -m scripts.feed_actions --serve
```

`--serve` sets `AIRLOCK_PAGE=1` for its own API and, unless `AIRLOCK_HOST_KEY` is set (it refuses one under 32 characters), makes up a random 43-character host key for the run, which it prints with the sign-in links; nothing is written down. It runs the usual `--pipeline` demo (two new tenants with fake CRMs, faults, reconcile, an undo), then, as the agents, proposes three updates per tenant and leaves them pending: a close date a rep may approve, an amount that needs a manager, and a close date on a record a rep edits afterwards (approving it ends `stale`), whose evidence holds markup that shows as text. It keeps the API and a worker running until Ctrl-C, and prints one sign-in link per tenant, `http://127.0.0.1:<port>/page/login?tenant_id=<tenant>` (a free port, picked at start). Open it, paste the printed host key, and enter any user id and a role (manager decides everything; rep shows `role_not_allowed` on the amount). Approve the first item: within a second the worker writes it and it appears under recent outcomes with Undo; undo it, approve the undo, and the parent shows `undone`. Sign out ends the session in that browser.

No variable is needed (`DATABASE_URL` defaults to the compose database). The page also works under a plain `AIRLOCK_PAGE=1 AIRLOCK_HOST_KEY=<32 characters or more> AIRLOCK_ADAPTERS=<module:function> uv run uvicorn airlock.api:app` at `/page`, for the tenants that adapter serves; the demo uses `--serve` because its fake CRMs live in that process (INTERFACES.md, Running). It makes no network call beyond localhost.
