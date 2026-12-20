"""fleet-share: the public side of share links, at its own address with no Cloudflare login.

It can only show a password page, check the password and send the copy that was shared. It runs in
its own container with the shared copies mounted read-only and nothing else of Fleet's: no fleetd
socket, no Fleet database, no sign-in cookies. A bug here reaches what was already shared, no more.

    GET  /s/CODE           password page (the same for a code that doesn't exist)
    POST /s/CODE           check the password; right, and a cookie for this one share for 12 hours
    GET  /s/CODE/download  the file, if the cookie is good and the share still is
"""

import asyncio
import hashlib
import hmac
import html
import os
import secrets
import time
from collections import defaultdict, deque
from urllib.parse import quote

from aiohttp import web

from . import shares

UNLOCK_FOR = 12 * 3600
CSP = "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
ORIGIN = os.environ.get("FLEET_SHARE_ORIGIN", "").rstrip("/")


class Throttle:
    """Wrong passwords: 20 per visitor in 15 minutes, and 10 per link in an hour, after which the link
    refuses every password for the rest of that hour."""

    LIMITS = {"ip": (20, 15 * 60), "code": (10, 3600)}

    def __init__(self):
        self.fails = defaultdict(deque)

    def _q(self, kind, key):
        limit, window = self.LIMITS[kind]
        q, now = self.fails[(kind, key)], time.time()
        while q and q[0] < now - window:
            q.popleft()
        return q, limit

    def blocked(self, ip, code):
        return any(len(q) >= limit for q, limit in (self._q("ip", ip), self._q("code", code)))

    def fail(self, ip, code):
        self._q("ip", ip)[0].append(time.time())
        self._q("code", code)[0].append(time.time())


def secret():
    path = shares.STATE / ".secret"
    try:
        return path.read_bytes()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        tmp = path.with_name(".secret.tmp")
        tmp.write_bytes(key)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return key


def ticket(app, code, until):
    return f"{until}.{hmac.new(app['secret'], f'{code}|{until}'.encode(), hashlib.sha256).hexdigest()}"


def unlocked(request, code):
    value = request.cookies.get(cookie_name(code), "")
    until, _, _ = value.partition(".")
    return until.isdigit() and int(until) > time.time() and hmac.compare_digest(value, ticket(request.app, code, int(until)))


def cookie_name(code):
    return f"__Host-s{code}"


def client_ip(request):
    # Only cloudflared reaches this container, and it sets CF-Connecting-IP to the visitor's address.
    return request.headers.get("CF-Connecting-IP") or request.remote


def size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1024


# The visitor's language, from their browser; English unless a translation here fits better.
TEXT = {
    "en": {
        "title": "Shared file", "shared": "Someone shared a file with you",
        "enter": "Enter the password you were given.", "password": "Password", "continue": "Continue",
        "wrong": "That password isn't right.", "throttled": "Too many wrong passwords. Wait a while and try again.",
        "gone_h": "This link isn't available",
        "gone": "It may have expired or been turned off. Ask the person who sent it for a new one.",
        "copying_h": "Almost ready", "copying": "The file is still being prepared. Try again in a minute.",
        "download": "Download", "nothing_h": "Nothing here", "nothing": "Open the full link you were sent.",
        "days": "available for {n} more days", "day": "available for 1 more day",
        "hours": "available for {n} more hours", "hour": "available for 1 more hour",
        "minutes": "available for less than an hour",
    },
    "ko": {
        "title": "공유된 파일", "shared": "공유된 파일이 있습니다",
        "enter": "받은 비밀번호를 입력하세요.", "password": "비밀번호", "continue": "계속",
        "wrong": "비밀번호가 틀렸습니다.", "throttled": "비밀번호를 너무 많이 틀렸습니다. 잠시 후 다시 시도하세요.",
        "gone_h": "사용할 수 없는 링크입니다",
        "gone": "만료되었거나 공유가 중지되었습니다. 보낸 사람에게 새 링크를 요청하세요.",
        "copying_h": "준비 중", "copying": "파일을 준비하고 있습니다. 잠시 후 다시 시도하세요.",
        "download": "다운로드", "nothing_h": "아무것도 없습니다", "nothing": "받은 링크 전체를 열어 주세요.",
        "days": "{n}일 더 받을 수 있음", "day": "1일 더 받을 수 있음",
        "hours": "{n}시간 더 받을 수 있음", "hour": "1시간 더 받을 수 있음",
        "minutes": "1시간 안에 만료",
    },
}


def lang(request):
    """The first language in Accept-Language that TEXT has, else English."""
    for part in request.headers.get("Accept-Language", "").split(","):
        code = part.split(";")[0].strip().lower().split("-")[0]
        if code in TEXT:
            return code
    return "en"


def left(t, seconds):
    """How long the link still works, without a clock (the container's runs on UTC)."""
    days, hours = int(seconds // 86400), int(seconds // 3600)
    if days:
        return t["day"] if days == 1 else t["days"].format(n=days)
    if hours:
        return t["hour"] if hours == 1 else t["hours"].format(n=hours)
    return t["minutes"]


def page(request, body, status=200):
    code = lang(request)
    doc = f"""<!DOCTYPE html>
<html lang="{code}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow"><title>{TEXT[code]['title']}</title><link rel="stylesheet" href="/s.css">
</head><body><main>{body}</main></body></html>"""
    return web.Response(text=doc, content_type="text/html", status=status, headers={"Vary": "Accept-Language"})


def gone(request):
    t = TEXT[lang(request)]
    return page(request, f"<h1>{t['gone_h']}</h1><p>{t['gone']}</p>", 404)


def password_form(request, code, error=None, status=200):
    t = TEXT[lang(request)]
    err = f'<p class="error" role="alert">{html.escape(t[error])}</p>' if error else ""
    return page(request, f"""<h1>{t['shared']}</h1><p class=muted>{t['enter']}</p>{err}
<form method="post" action="/s/{code}">
<label>{t['password']}<input type="password" name="password" autocomplete="off" autofocus required></label>
<button>{t['continue']}</button></form>""", status)


async def show(request):
    code, t = request.match_info["code"], TEXT[lang(request)]
    if not shares.CODE.match(code):
        return gone(request)
    meta = shares.read_meta(code)
    if not shares.is_open(code, meta) and not unlocked(request, code):
        return password_form(request, code)
    why = shares.usable(meta, shares.read_state(code))
    if why == "copying":
        return page(request, f"<h1>{t['copying_h']}</h1><p>{t['copying']}</p>")
    if why:
        return gone(request)
    facts = " · ".join(x for x in (size(meta["size"]), left(t, meta["expires"] - time.time()) if meta.get("expires") else None) if x)
    return page(request, f"""<h1>{html.escape(meta['name'])}</h1><p class=muted>{facts}</p>
<p><a class=button href="/s/{code}/download">{t['download']}</a></p>""")


async def unlock(request):
    code = request.match_info["code"]
    # Under "Referrer-Policy: no-referrer" browsers send "Origin: null" even from this site's own form,
    # so this page uses same-origin, and Sec-Fetch-Site (set by the browser) is checked first.
    site, origin = request.headers.get("Sec-Fetch-Site"), request.headers.get("Origin", "")
    if site not in (None, "same-origin") or (site is None and ORIGIN and origin != ORIGIN):
        raise web.HTTPForbidden(text="Cross-site request refused.")
    if not shares.CODE.match(code):
        return gone(request)
    ip, throttle = client_ip(request), request.app["throttle"]
    if throttle.blocked(ip, code):
        return password_form(request, code, "throttled", 429)
    form = await request.post()
    meta = shares.read_meta(code)
    stored = meta["password"] if meta and meta.get("password") and not meta.get("revoked") else shares.DUMMY_HASH
    ok = await asyncio.get_running_loop().run_in_executor(None, shares.check_password, form.get("password", "")[:200], stored)
    if not ok or meta is None or not meta.get("password") or meta.get("revoked"):
        throttle.fail(ip, code)
        return password_form(request, code, "wrong", 403)
    until = int(time.time()) + UNLOCK_FOR
    response = web.HTTPSeeOther(f"/s/{code}")
    response.set_cookie(cookie_name(code), ticket(request.app, code, until), max_age=UNLOCK_FOR,
                        path="/", secure=True, httponly=True, samesite="Lax")
    raise response


async def download(request):
    code = request.match_info["code"]
    if not shares.CODE.match(code):
        raise web.HTTPSeeOther("/")
    meta, state = shares.read_meta(code), shares.read_state(code)
    if not shares.is_open(code, meta) and not unlocked(request, code):
        raise web.HTTPSeeOther(f"/s/{code}")
    if shares.usable(meta, state):
        return gone(request)
    blob = shares.folder(code) / "blob"
    rng = request.headers.get("Range", "")
    if not rng or rng.startswith("bytes=0-"):  # a new download, not a resumed one
        async with request.app["count_lock"]:
            state = shares.read_state(code)
            state["downloads"] = state.get("downloads", 0) + 1
            state["last"] = int(time.time())
            shares.write_json(shares.STATE / f"{code}.json", state)
    name = meta["name"]
    return web.FileResponse(blob, headers={
        "Content-Type": "application/octet-stream",  # never shown in the page: a shared .html can't run here
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "private, no-store"})


CSS = """body{font:16px/1.5 system-ui,-apple-system,"Apple SD Gothic Neo","Noto Sans KR",sans-serif;margin:0;
background:#f6f6f4;color:#1d1d1b}main{max-width:28rem;margin:12vh auto;padding:2rem;background:#fff;border-radius:12px;
box-shadow:0 1px 3px #0002}h1{font-size:1.3rem;margin:0 0 .5rem;overflow-wrap:anywhere}.muted{color:#666;font-size:.9rem}
label{display:block;margin:1rem 0;font-weight:600}input{display:block;width:100%;box-sizing:border-box;margin-top:.4rem;
padding:.6rem;font:inherit;border:1px solid #ccc;border-radius:8px}button,.button{display:inline-block;padding:.6rem 1.2rem;
font:inherit;font-weight:600;color:#fff;background:#2f6f4f;border:0;border-radius:8px;text-decoration:none;cursor:pointer}
.error{color:#b3261e}@media(prefers-color-scheme:dark){body{background:#151514;color:#eee}main{background:#222;box-shadow:none}
.muted{color:#aaa}input{background:#111;color:#eee;border-color:#444}}"""


async def css(request):
    return web.Response(text=CSS, content_type="text/css", headers={"Cache-Control": "public, max-age=3600"})


async def root(request):
    t = TEXT[lang(request)]
    return page(request, f"<h1>{t['nothing_h']}</h1><p>{t['nothing']}</p>", 404)


async def healthz(request):
    return web.Response(text="ok")


@web.middleware
async def headers(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as e:
        response = e
    response.headers.update({"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
                             "Referrer-Policy": "same-origin", "X-Robots-Tag": "noindex, nofollow",
                             "X-Frame-Options": "DENY"})
    response.headers.setdefault("Cache-Control", "no-store")
    if isinstance(response, web.HTTPException):
        raise response
    return response


async def tidy(app):
    """Forget download counts of shares fleet-web has deleted."""
    async def loop():
        while True:
            await asyncio.sleep(3600)
            for f in shares.STATE.glob("*.json"):
                if not (shares.SHARES / f.stem).exists() and time.time() - f.stat().st_mtime > 3600:
                    f.unlink(missing_ok=True)
    task = asyncio.create_task(loop())
    yield
    task.cancel()


def make_app():
    app = web.Application(middlewares=[headers], client_max_size=4096)
    app["secret"], app["throttle"], app["count_lock"] = secret(), Throttle(), asyncio.Lock()
    app.cleanup_ctx.append(tidy)
    app.router.add_get("/", root)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/s.css", css)
    app.router.add_get("/s/{code}", show)
    app.router.add_post("/s/{code}", unlock)
    app.router.add_get("/s/{code}/download", download)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=8080, access_log=None)
