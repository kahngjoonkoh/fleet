"""fleet-web: the Fleet dashboard. This step serves sign-in and admin-managed accounts only;
there is no sign-up page, and only an admin can create accounts."""

import asyncio
import contextvars
import copy
import csv
import hashlib
import io
import posixpath
import json
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

import aiohttp
import jinja2
import markupsafe
from aiohttp import web

from . import md, shares, store

HERE = Path(__file__).parent
COOKIE = "__Host-fleet_session"  # __Host- makes browsers require Secure, Path=/ and no Domain
ORIGINS = {os.environ["FLEET_PUBLIC_ORIGIN"]} | {
    o for o in os.environ.get("FLEET_EXTRA_ORIGINS", "").split(",") if o}
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
OPEN_PATHS = {"/login", "/healthz", "/manifest.webmanifest", "/sw.js", "/speculation-rules.json"}
# fleetd on this host, mounted in by compose; it runs the Terminal tab's shells.
FLEETD_SOCK = os.environ.get("FLEETD_SOCK", "/run/fleet/fleetd.sock")
# Devices tab: CPU, memory, disk and GPUs only when installed with --show-hardware.
SHOW_HARDWARE = os.environ.get("FLEET_SHOW_HARDWARE") == "1"
VERSION = os.environ.get("FLEET_VERSION", "dev")
# Share links are downloaded from here: fleet-share, at an address with no Cloudflare login. Unset, no sharing.
SHARE_ORIGIN = os.environ.get("FLEET_SHARE_ORIGIN", "").rstrip("/")
INSTALL_URL = os.environ.get("FLEET_INSTALL_URL", "https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/install.sh")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "manifest-src 'self'; worker-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
# xterm.js styles its rows by inserting <style> elements, which need 'unsafe-inline' for styles only.
TERM_CSP = CSP.replace("style-src 'self'", "style-src 'self' 'unsafe-inline'")
# Files: previews play video and audio and show PDFs in a frame, all from /files/raw.
FILES_CSP = CSP.replace("img-src 'self'", "img-src 'self'; media-src 'self'; frame-src 'self'")

templates = jinja2.Environment(loader=jinja2.FileSystemLoader(HERE / "templates"), autoescape=True)
# Cloudflare's Email Obfuscation rewrites plain-text addresses into links that need its script, which the
# CSP blocks. Splitting the address around a tag keeps its scanner from matching while it reads the same.
# Static files are linked as /static/NAME?v=HASH, the hash of every static file, so browsers can keep
# them for a year and still fetch new ones after an update.
STATIC_V = hashlib.sha256(b"".join(f.read_bytes() for f in sorted((HERE / "static").rglob("*")) if f.is_file())).hexdigest()[:10]
templates.globals["static"] = lambda name: f"/static/{name}?v={STATIC_V}"
templates.filters["email"] = lambda e: markupsafe.Markup("<span>@</span>").join(e.split("@", 1))
def _size(n):
    # 1024-based, as free(1) and nvidia-smi count, so a 3090 reads 24 GB rather than 25.8.
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1024


def _duration(s):
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


templates.filters["size"] = _size
templates.filters["duration"] = _duration
templates.filters["minutes"] = lambda m: f"{m} min" if m < 60 else f"{m // 60} h" if m % 60 == 0 else f"{m // 60} h {m % 60} min"
templates.tests["match_tmux"] = lambda name: bool(TMUX_NAME.match(name))
templates.filters["when"] = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "never"


def client_ip(request):
    # Only cloudflared reaches this container, and it sets CF-Connecting-IP to the visitor's address.
    return request.headers.get("CF-Connecting-IP") or request.remote


class Throttle:
    """Failed sign-ins: at most 10 per IP and 5 per email in any 15 minutes."""

    WINDOW = 15 * 60

    def __init__(self):
        self.fails = defaultdict(deque)

    def blocked(self, *keys):
        now = time.time()
        for key, limit in keys:
            q = self.fails[key]
            while q and q[0] < now - self.WINDOW:
                q.popleft()
            if len(q) >= limit:
                return True
        return False

    def fail(self, *keys):
        for key, _ in keys:
            self.fails[key].append(time.time())


def render(request, name, status=200, **ctx):
    user = request.get("user")
    _last_view[0] = time.monotonic()  # keeps warm_cache going
    html = templates.get_template(name).render(user=user, csrf=user["csrf"] if user else "",
                                               updates=request.app.get("update_count", 0), **ctx)
    return web.Response(text=html, content_type="text/html", status=status)


async def fleet_hub(app):
    """This hub's machine name and the Linux user fleetd runs as (whose agents and brain an admin
    account is, unless it names another). Asked once."""
    if not app.get("hub"):
        try:
            h = await _fleetd_get("/health", {})
            app["hub"] = {"host": h["host"], "user": h.get("hub_user")}
        except (aiohttp.ClientError, OSError, TimeoutError, KeyError, ValueError):
            return {"host": None, "user": None}
    return app["hub"]


async def signed_in(app, row):
    """The session's account as a dict, plus whose it is: owner (a Linux user: their agents, projects
    and brain) and devices (the machines and seats that are theirs). An account with no Linux user
    owns nothing; an admin's defaults to the user fleetd runs as."""
    if row is None:
        return None
    user, hub = dict(row), await fleet_hub(app)
    user["owner"] = user["linux_user"] or (hub["user"] if user["is_admin"] else None)
    user["hub"] = hub["host"]
    try:
        devices = (await _fleetd_get("/owners", {}))["devices"]  # from fleetd's config: instant, so never cached
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError, ValueError):
        devices = []
    user["devices"] = [d["name"] for d in devices if user["owner"] and d.get("owner") == user["owner"]]
    return user


def mine(request, device):
    """Whether a device ("" is the hub) is the signed-in person's own."""
    user = request["user"]
    return (device or user["hub"]) in user["devices"]


def require_mine(request, device):
    if not mine(request, device):
        raise web.HTTPForbidden(text="That device isn't yours.")


def require_owner(request):
    if not request["user"]["owner"]:
        raise web.HTTPForbidden(text="Your account isn't linked to a Linux user yet. Ask the admin to set one in Settings → Users.")


def my_device_default(request, device):
    """The device a page opens on: the one asked for, else the hub for its owner, else the person's first seat."""
    if device or mine(request, ""):
        return device
    devices = request["user"]["devices"]
    if not devices:
        raise web.HTTPForbidden(text="You have no devices in Fleet yet. Ask the admin for a seat.")
    return devices[0]


def is_websocket(request):
    return request.headers.get("Upgrade", "").lower() == "websocket"


def redirect(path):
    raise web.HTTPSeeOther(path)


@web.middleware
async def security(request, handler):
    db = request.app["db"]
    FRESH.set("no-cache" in request.headers.get("Cache-Control", ""))  # a hard reload skips fleet-web's copies
    request["user"] = await signed_in(request.app, store.session_user(db, request.cookies.get(COOKIE)))
    if request.method == "POST" or is_websocket(request):
        origin = request.headers.get("Origin") or request.headers.get("Referer", "")
        if not any(origin == o or origin.startswith(o + "/") for o in ORIGINS):
            raise web.HTTPForbidden(text="Cross-site request refused.")
    path = request.path
    if not path.startswith("/static/") and path not in OPEN_PATHS:
        user = request["user"]
        if user is None:
            redirect("/login")
        if request.method == "POST" and path == "/files/write":  # the body is the file itself
            if request.headers.get("X-Fleet-CSRF") != user["csrf"]:
                raise web.HTTPForbidden(text="Form expired. Reload the page and try again.")
        elif request.method == "POST":
            form = await request.post()
            if form.get("csrf") != user["csrf"]:
                raise web.HTTPForbidden(text="Form expired. Reload the page and try again.")
        if user["must_change"] and path not in ("/settings/account", "/logout"):
            redirect("/settings/account")
    try:
        response = await handler(request)
    except web.HTTPException as e:  # redirects and errors are raised; they get the same headers
        response = e
    if response.prepared:  # a websocket that has already closed
        return response
    response.headers.update({
        "Content-Security-Policy": TERM_CSP if path == "/terminal" else FILES_CSP if path == "/files/view" else CSP,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Cache-Control": cache_control(request),
    })
    if response.content_type == "text/html":
        # Chrome fetches a page as soon as you hover over or touch a link to it (see /speculation-rules.json).
        response.headers["Speculation-Rules"] = '"/speculation-rules.json"'
    if isinstance(response, web.HTTPException):
        raise response
    return response


def cache_control(request):
    """Versioned static files: a year. Pages that show one-time passwords, and signing in: never kept.
    Other pages: kept but rechecked every time, which still lets back and forward be instant."""
    if request.path.startswith("/static/"):
        return "public, max-age=31536000, immutable" if request.query.get("v") == STATIC_V else "no-cache"
    if request.path in ("/settings/users", "/login", "/files/share", "/settings/shares") or request.path.startswith("/settings/users/"):
        return "no-store"
    return "private, no-cache"


def back(request, default="/"):
    """Where an action returns to: the page it was taken on (same site only), else `default`."""
    ref = urlparse(request.headers.get("Referer", ""))
    origin = f"{ref.scheme}://{ref.netloc}"
    if origin in ORIGINS and re.match(r"^/(projects(/[a-z0-9-]+)?)?$", ref.path or "/"):
        return ref.path or "/"
    return default


# Links are fetched ahead when the pointer rests on them; the tabs (Agents, Projects, Devices) right
# away, since they're where a tap goes next, so switching tabs shows a page that's already here.
SPECULATION_RULES = json.dumps({"prefetch": [
    {"where": {"and": [{"href_matches": "/*"}, {"not": {"href_matches": "/terminal*"}}, {"not": {"href_matches": "/logout"}},
                       {"not": {"href_matches": "/static/*"}}, {"not": {"href_matches": "/files/*"}}]}, "eagerness": "moderate"},
    {"where": {"and": [{"selector_matches": ".bar nav a"}, {"not": {"href_matches": "/terminal*"}},
                       {"not": {"href_matches": "/files*"}}]}, "eagerness": "eager"}]})


async def speculation_rules(request):
    return web.Response(text=SPECULATION_RULES, content_type="application/speculationrules+json")


async def login_page(request):
    if request["user"]:
        redirect("/")
    return render(request, "login.html")


async def login(request):
    form = await request.post()
    email = form.get("email", "").strip().lower()
    password = form.get("password", "")
    ip = client_ip(request)
    keys = (("ip:" + ip, 10), ("email:" + email, 5))
    throttle = request.app["throttle"]
    if throttle.blocked(*keys):
        return render(request, "login.html", status=429, email=email,
                      error="Too many failed attempts. Try again in 15 minutes.")
    db = request.app["db"]
    row = db.execute("SELECT id, pw_hash, disabled FROM users WHERE email = ?", (email,)).fetchone()
    ok = await asyncio.get_running_loop().run_in_executor(
        None, store.check_password, password, row["pw_hash"] if row else store.DUMMY_HASH)
    if not row or not ok or row["disabled"]:
        throttle.fail(*keys)
        store.audit(db, email, "login-failed", ip=ip)
        return render(request, "login.html", status=401, email=email, error="Wrong email or password.")
    token = store.start_session(db, row["id"], ip)
    store.audit(db, email, "login", ip=ip)
    response = web.HTTPSeeOther("/")
    response.set_cookie(COOKIE, token, max_age=store.SESSION_SECONDS, path="/", secure=True,
                        httponly=True, samesite="Lax")
    raise response


async def logout(request):
    store.end_session(request.app["db"], request.cookies.get(COOKIE))
    response = web.HTTPSeeOther("/login")
    response.del_cookie(COOKIE, path="/")
    raise response


# Settings > Agents: how long an agent may sit with no output and no keypress before it's put to sleep.
SLEEP_CHOICES = [0, 10, 30, 60, 120, 240, 480, 1440]  # minutes; 0 means never
SLEEP_DEFAULT = 30


def sleep_after(db):
    try:
        return int(store.get_setting(db, "sleep_after_minutes", SLEEP_DEFAULT))
    except ValueError:
        return SLEEP_DEFAULT


async def sleep_idle_agents(db, minutes):
    """Puts every agent that's been quiet for `minutes` to sleep, unless it's pinned or can't resume.
    Activity is the later of its last output and its last keypress, read on its own machine."""
    for d in (await fleetd_get("/agents"))["devices"]:
        for a in d.get("agents", []):
            quiet = d.get("now", time.time()) - ((a.get("pane") or {}).get("last_active") or time.time())
            if a["state"] == "running" and a["lazy"] and not a["pinned"] and quiet > minutes * 60:
                result = await fleetd_post("/agents/sleep", {"device": d["name"], "name": a["name"]})
                if "error" not in result:
                    store.audit(db, "fleet", "agent-sleep", f"{d['name']}/{a['name']} after {int(quiet // 60)}m quiet")


# --- project brains ---------------------------------------------------------------------
BRAIN_TYPES = ("claude", "pi")  # agents whose conversations Fleet can read
BUSY_DIGEST = 2 * 3600  # an agent that never goes quiet still gets a brain update this often
WRITER_MODES = ("subscription", "anthropic", "openai")


async def writer_config():
    """Who writes the brain; fleetd keeps it, so a /fleet-push from any machine uses the same."""
    return await fleetd_get("/brain/writer")


async def run_digest(app, device, agent, force=False):
    key = f"{device}/{agent}"
    if key in app["digesting"]:
        return {"error": "already updating"}
    app["digesting"].add(key)
    try:
        result = await fleetd_post("/brain/digest", {"device": device, "agent": agent, "force": force}, timeout=1800)
    except (aiohttp.ClientError, OSError, TimeoutError) as e:
        result = {"error": f"fleetd: {e or type(e).__name__}"}
    finally:
        app["digesting"].discard(key)
    if "error" in result:
        app["brain_error"] = (int(time.time()), f"{key}: {result['error']}")
    elif result.get("chunks"):
        app["brain_error"] = None
        store.audit(app["db"], "fleet", "brain-update", f"from {key}: {result['notes']} notes")
    return result


async def digest_quiet_agents(app, agents, quiet_for):
    """Starts a brain update for each Claude Code or Pi agent that has just gone quiet (the moment it
    would sleep, pinned or not), or that has been busy for BUSY_DIGEST without one. Each runs in the
    background; fleetd skips agents with nothing new to read. Agents outside any project count too:
    the writer files their notes under whatever projects they concern."""
    seen, last = app["digested"], app["last_digest"]
    for a in agents:
        key, active = f"{a['device']}/{a['name']}", (a.get("pane") or {}).get("last_active")
        if a["type"] not in BRAIN_TYPES or a["state"] != "running" or not active:
            continue
        now = a.get("now") or time.time()
        last.setdefault(key, now)
        quiet = now - active > quiet_for
        if (quiet and seen.get(key) != active) or (not quiet and now - last[key] > BUSY_DIGEST):
            seen[key], last[key] = active, now
            asyncio.create_task(run_digest(app, a["device"], a["name"]))


def with_brain(app, agents):
    """Adds what the card's Brain line shows: saving now, and when the next update falls due."""
    now, quiet_for = time.time(), (sleep_after(app["db"]) or SLEEP_DEFAULT) * 60
    for a in agents:
        key, active = f"{a['device']}/{a['name']}", last_active(a)
        a["brain_saving"] = key in app["digesting"]
        due = app["last_digest"].get(key)  # the 2-hour update only runs while the agent isn't quiet
        busy = a["state"] == "running" and active and now - active <= quiet_for
        a["brain_next"] = max(0, int(due + BUSY_DIGEST - now)) if due and busy else None
        a["removing"] = key in app["removing"]
        a["remove_error"] = app["remove_error"].get(key)
    return agents


async def save_then_remove(app, device, name, who, ip):
    """Remove, after the brain has read everything the agent said. It runs in the background because
    a save can take minutes; the card says so meanwhile. The agent's record has to outlive the save
    (the brain finds the conversation through it), so if saving fails the agent stays."""
    key = f"{device}/{name}"
    try:
        for _ in range(20):  # each update reads up to 6 slices; go again until it has read to the end
            while key in app["digesting"]:  # an update already under way: let it finish, then read the rest
                await asyncio.sleep(2)
            result = await run_digest(app, device, name, force=True)
            if "error" in result:
                app["remove_error"][key] = f"Couldn't save to the brain, so it wasn't removed: {result['error']}"
                return
            if result.get("done", True):
                break
        result = await fleetd_post("/agents/remove", {"device": device, "name": name})
        if "error" in result:
            app["remove_error"][key] = f"Saved to the brain, but removing failed: {result['error']}"
            return
        store.audit(app["db"], who, "agent-remove", f"{key} after saving to the brain", ip)
    except (aiohttp.ClientError, OSError, TimeoutError) as e:
        app["remove_error"][key] = f"fleetd: {e or type(e).__name__}"
    finally:
        app["removing"].discard(key)


async def watch_idle(app):
    """Every minute: brain updates for agents that went quiet, then sleep for idle agents."""
    while True:
        await asyncio.sleep(60)
        minutes = sleep_after(app["db"])
        try:
            devices = (await fleetd_get("/agents"))["devices"]
            agents = [a | {"device": d["name"], "now": d.get("now")} for d in devices for a in d.get("agents", [])]
            await digest_quiet_agents(app, agents, (minutes or SLEEP_DEFAULT) * 60)
            if minutes:
                await sleep_idle_agents(app["db"], minutes)
        except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
            pass


async def home(request, status=200, error=None):
    try:
        devices = (await fleetd_get("/agents"))["devices"]
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        devices, error = [], error or "fleetd isn't answering on this host."
    devices = [d for d in devices if d["name"] in request["user"]["devices"]]  # each person's tab shows their own
    agents = with_brain(request.app, by_last_active([a | {"device": d["name"]} for d in devices for a in d.get("agents", [])]))
    unreachable = [d for d in devices if "error" in d]
    return render(request, "home.html", status=status, tab="agents", agents=agents,
                  unreachable=unreachable, error=error, now=int(time.time()), sleep_after=sleep_after(request.app["db"]))


AGENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
TMUX_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


async def own_projects(request):
    """The signed-in person's own projects: the only ones their agents can join."""
    owner = request["user"]["owner"]
    return [p for p in (await fleetd_get("/projects", **people_view(request)))["projects"] if p.get("owner") == owner]


async def new_agent_page(request, status=200, error=None, form=None):
    require_owner(request)
    try:
        devices = [d for d in (await fleetd_get("/agents/options"))["devices"] if "error" not in d
                   and d["name"] in request["user"]["devices"]]
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        devices, error = [], "fleetd isn't answering on this host."
    # Every type any device offers; the page's script narrows the list to the chosen device's.
    types = {t["id"]: t["label"] for d in devices for t in d["types"]}
    try:
        projects = await own_projects(request)
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        projects = []
    return render(request, "agent_new.html", status=status, tab="agents", devices=devices, types=types, error=error,
                  projects=projects,
                  form=form or {"folder": request.query.get("folder", "~"), "device": request.query.get("device", ""),
                                "type": "claude" if "claude" in types else "shell", "project": request.query.get("project", "")},
                  sleep_after=sleep_after(request.app["db"]))


async def create_agent(request):
    require_owner(request)
    form = await request.post()
    values = {k: form.get(k, "").strip() for k in ("name", "device", "type", "folder", "command", "project", "new_project")}
    values["remote_control"] = "on" if form.get("remote_control") == "on" else "off"
    project = values["new_project"] if values["project"] == "+new" else values["project"]
    if values["project"] == "+new" and not PROJECT_NAME.match(project):
        return await new_agent_page(request, 400, "Project names are 1-48 lowercase letters, digits or dashes.", values)
    if not AGENT_NAME.match(values["name"]):
        return await new_agent_page(request, 400, "Names are 1-32 letters, digits, dashes or underscores, "
                                    "starting with a letter or digit.", values)
    if not DEVICE_NAME.match(values["device"]) or not mine(request, values["device"]):
        return await new_agent_page(request, 400, "Pick one of your devices.", values)
    if values["project"] not in ("", "+new") and project not in {p["name"] for p in await own_projects(request)}:
        return await new_agent_page(request, 400, "Pick one of your projects.", values)
    try:
        agent = {k: values[k] for k in ("name", "device", "type", "folder", "command")}
        result = await fleetd_post("/agents/create", {**agent, "remote_control": values["remote_control"] == "on"})
    except (aiohttp.ClientError, OSError, TimeoutError):
        result = {"error": "fleetd isn't answering on this host."}
    if "error" in result:
        return await new_agent_page(request, 400, f"{values['device']}: {result['error']}", values)
    if values["project"] == "+new":  # a project of that name already existing just means joining it
        if "error" not in await fleetd_post("/projects/create", {"name": project, "owner": request["user"]["owner"]}):
            store.audit(request.app["db"], request["user"]["email"], "project-create", project, client_ip(request))
    if PROJECT_NAME.match(project):
        await fleetd_post("/brain/home", {"device": values["device"], "agent": values["name"], "project": project})
    store.audit(request.app["db"], request["user"]["email"], "agent-create",
                f"{values['device']}/{values['name']} {values['type']}", client_ip(request))
    redirect("/")


async def agent_edit_page(request, status=200, error=None):
    device, name = request.match_info["device"], request.match_info["name"]
    require_mine(request, device)
    try:
        agent = next((a for a in await all_agents() if a["device"] == device and a["name"] == name), None)
        projects = await own_projects(request)
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        raise fleetd_down()
    if agent is None:
        raise web.HTTPNotFound(text="There's no such agent.")
    return render(request, "agent_edit.html", status=status, tab="agents", a=agent, projects=projects, error=error)


def agent_rc_changed(form):
    return "was_rc" in form and (form.get("remote_control") == "on") != (form.get("was_rc") == "1")


async def save_agent(request):
    device, name = request.match_info["device"], request.match_info["name"]
    if not DEVICE_NAME.match(device) or not AGENT_NAME.match(name):
        raise web.HTTPNotFound()
    require_mine(request, device)
    form = await request.post()
    choice = form.get("project", "")
    if choice and (not PROJECT_NAME.match(choice) or choice not in {p["name"] for p in await own_projects(request)}):
        raise web.HTTPBadRequest(text="Pick one of your projects.")
    new_name = form.get("name", name).strip()
    if new_name != name:
        if not AGENT_NAME.match(new_name):
            return await agent_edit_page(request, 400, "Names are 1-32 letters, digits, dashes or underscores, starting with a letter or digit.")
        result = await fleetd_post("/agents/rename", {"device": device, "name": name, "new": new_name})
        if "error" in result:
            return await agent_edit_page(request, 400, result["error"])
        store.audit(request.app["db"], request["user"]["email"], "agent-rename", f"{device}/{name} -> {new_name}", client_ip(request))
        name = new_name
    result = await fleetd_post("/brain/home", {"device": device, "agent": name, "project": choice})
    if "error" not in result and agent_rc_changed(form):
        result = await fleetd_post("/agents/settings", {"device": device, "name": name, "remote_control": form.get("remote_control") == "on"})
    if "error" in result:
        return await agent_edit_page(request, 400, result["error"])
    store.audit(request.app["db"], request["user"]["email"], "agent-edit", f"{device}/{name} project={choice or 'none'}",
                client_ip(request))
    redirect("/")


async def agent_action(request):
    device, name, action = (request.match_info[k] for k in ("device", "name", "action"))
    if not DEVICE_NAME.match(device) or not AGENT_NAME.match(name):
        raise web.HTTPNotFound()
    require_mine(request, device)
    body, key = {"device": device, "name": name}, f"{device}/{name}"
    if key in request.app["removing"]:
        return await home(request, 409, f"{key} is being saved to the brain, then removed.")
    request.app["remove_error"].pop(key, None)
    if action == "remove" and (await request.post()).get("save") == "1":  # the card asked; see save_then_remove
        agent = next((a for a in await all_agents() if a["device"] == device and a["name"] == name), None)
        if agent and agent["type"] in BRAIN_TYPES:
            request.app["removing"].add(key)
            asyncio.create_task(save_then_remove(request.app, device, name, request["user"]["email"], client_ip(request)))
            redirect(back(request))
    if action in ("pin", "unpin"):
        action, body["pinned"] = "pin", action == "pin"
    if action == "sleep":  # pressed by hand: pinned agents sleep too
        body["force"] = True
    try:
        result = await fleetd_post(f"/agents/{action}", body)
    except (aiohttp.ClientError, OSError, TimeoutError):
        result = {"error": "fleetd isn't answering on this host."}
    if "error" in result:
        return await home(request, 400, f"{device}/{name}: {result['error']}")
    verb = ("pin" if body["pinned"] else "unpin") if "pinned" in body else action
    store.audit(request.app["db"], request["user"]["email"], "agent-" + verb, f"{device}/{name}", client_ip(request))
    if action == "sleep":  # file what it said since the last brain update; its conversation outlives the process
        agent = next((a for a in await all_agents() if a["device"] == device and a["name"] == name), None)
        if agent and agent["type"] in BRAIN_TYPES:
            asyncio.create_task(run_digest(request.app, device, name, force=True))
    redirect(back(request))


PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
NOTE_ID = re.compile(r"^[a-z][a-z0-9-]{0,31}/[a-z0-9][a-z0-9-]{0,95}$")


def note_url(note_id):
    return f"/notes/{note_id}"


def last_active(a):
    """When the agent last did something; older fleetd only reports it on the pane of a running agent."""
    return a.get("last_active") or (a.get("pane") or {}).get("last_active")


def by_last_active(agents):
    """Pinned agents first, then the rest; each group most recently active first, and agents that
    never did anything last, by name."""
    return sorted(agents, key=lambda a: (not a.get("pinned"), -(last_active(a) or 0), a["name"]))


async def all_agents():
    devices = (await fleetd_get("/agents"))["devices"]
    return by_last_active([a | {"device": d["name"]} for d in devices for a in d.get("agents", [])])


def fleetd_down():
    return web.HTTPBadGateway(text="fleetd isn't answering on this host.")


def people_view(request):
    """Whose brain a page shows: the signed-in person's own projects and other people's Shared ones.
    fleetd shows Shared projects only to a request that names nobody."""
    owner = request["user"]["owner"]
    return {"owner": owner} if owner else {}


def my_agents(request, agents):
    return [a for a in agents if a["device"] in request["user"]["devices"]]


async def projects_page(request, status=200, error=None, notice=None):
    try:
        projects = (await fleetd_get("/projects", **people_view(request)))["projects"]
        agents, overview = my_agents(request, await all_agents()), await fleetd_get("/brain", **people_view(request))
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        projects, agents, overview, error = [], [], {"graph": {"nodes": []}, "rules": {}}, "fleetd isn't answering on this host."
    for p in projects:
        mine = [a for a in agents if a.get("project") == p["name"]]
        p["agents"], p["running"] = len(mine), sum(a["state"] == "running" for a in mine)
    for n in overview["graph"]["nodes"]:
        n["url"] = f"/projects/{n['title']}" if n["kind"] == "project" else note_url(n["id"])
    loose = [a for a in agents if not a.get("project")]
    return render(request, "projects.html", status=status, tab="projects", projects=projects, graph=overview["graph"],
                  rules=overview["rules"], loose=loose, error=error, notice=notice)


async def project_page(request, status=200, error=None, notice=None):
    name = request.match_info["name"]
    if not PROJECT_NAME.match(name):
        raise web.HTTPNotFound()
    try:
        data = await fleetd_get(f"/projects/{name}", **people_view(request))
        agents = [a for a in my_agents(request, await all_agents()) if a.get("project") == name]
    except (KeyError, aiohttp.ContentTypeError):  # fleetd's 404 is text, not JSON
        raise web.HTTPNotFound(text=f"There's no project called {name}.")
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise fleetd_down()
    by_kind = {}
    for note_id, n in data["notes"].items():
        if n["kind"] != "overview" and n["scope"] != "global":
            by_kind.setdefault(n["kind"], []).append((note_id, n))
    for items in by_kind.values():
        items.sort(key=lambda i: (i[1].get("status") in ("done", "fixed", "superseded"), i[1]["title"].lower()))
    sessions = sorted(by_kind.pop("session", []), key=lambda i: i[0], reverse=True)
    for node in data["graph"]["nodes"]:
        node["url"] = note_url(node["id"])
    brain_error = request.app.get("brain_error")
    if brain_error and brain_error[1].split("/")[0] not in request["user"]["devices"]:
        brain_error = None  # about someone else's agent
    return render(request, "project.html", status=status, tab="projects", p=data["project"],
                  overview=md.render(data["overview"], note_url), by_kind=by_kind, sessions=sessions[:12],
                  graph=data["graph"], agents=with_brain(request.app, agents), now=int(time.time()), sleep_after=sleep_after(request.app["db"]),
                  error=error, notice=notice, brain_error=brain_error[1] if brain_error else None,
                  writer=(await writer_config())["mode"])


async def note_page(request, status=200, error=None, notice=None):
    note_id = f"{request.match_info['kind']}/{request.match_info['slug']}"
    if not NOTE_ID.match(note_id):
        raise web.HTTPNotFound()
    try:
        data = await fleetd_get("/brain/note", id=note_id, **people_view(request))
    except (KeyError, aiohttp.ContentTypeError):
        raise web.HTTPNotFound(text="There's no such note.")
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise fleetd_down()
    titles, n = data["titles"], data["note"]
    links = [(rel.replace("_", " "), t, titles.get(t, t)) for rel, ts in n["links"].items() for t in ts]
    back = [(rel.replace("_", " "), src, titles.get(src, src)) for src, rel in data["backlinks"]]
    return render(request, "note.html", status=status, tab="projects", note_id=note_id, n=n, all_projects=data["projects"],
                  body=md.render(n["body"], note_url), links=links, back=back, error=error, notice=notice,
                  editing=request.query.get("edit") == "1" and n.get("owner") == request["user"]["owner"])


async def note_action(request):
    require_owner(request)
    note_id = f"{request.match_info['kind']}/{request.match_info['slug']}"
    if not NOTE_ID.match(note_id):
        raise web.HTTPNotFound()
    try:
        found = await fleetd_get("/brain/note", id=note_id, **people_view(request))
    except (KeyError, aiohttp.ContentTypeError):
        raise web.HTTPNotFound(text="There's no such note.")
    if found["note"].get("owner") != request["user"]["owner"]:
        raise web.HTTPForbidden(text="That note isn't yours.")
    form, action = await request.post(), request.match_info["action"]
    body = {"id": note_id, "owner": request["user"]["owner"]}
    if action == "edit":
        body |= {"title": form.get("title", ""), "body": form.get("body", ""), "status": form.get("status", ""),
                 "scope": form.get("scope", "project"), "projects": form.getall("projects", [])}
    try:
        result = await fleetd_post(f"/brain/{action}", body)
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise fleetd_down()
    if "error" in result:
        return await note_page(request, 400, error=result["error"])
    store.audit(request.app["db"], request["user"]["email"], "note-" + action, note_id, client_ip(request))
    redirect("/projects" if action == "delete" else note_url(note_id))


async def add_rule(request):
    require_owner(request)
    form = await request.post()
    title, body = form.get("title", "").strip(), form.get("body", "").strip()
    if not title:
        return await projects_page(request, 400, error="Write the rule.")
    result = await fleetd_post("/brain/rule", {"title": title, "body": body, "owner": request["user"]["owner"]})
    if "error" in result:
        return await projects_page(request, 400, error=result["error"])
    store.audit(request.app["db"], request["user"]["email"], "rule-add", result["id"], client_ip(request))
    redirect("/projects")


async def search_page(request):
    q, project = request.query.get("q", "").strip(), request.query.get("project", "")
    results, error = [], None
    if q:
        try:
            data = await fleetd_get("/brain/search", q=q, **people_view(request), **({"project": project} if PROJECT_NAME.match(project) else {}))
        except (aiohttp.ClientError, OSError, TimeoutError):
            raise fleetd_down()
        results, error = data.get("results", []), data.get("error")
    return render(request, "search.html", tab="projects", q=q, project=project, results=results, error=error)


async def new_project_page(request, status=200, error=None, form=None):
    require_owner(request)
    return render(request, "project_new.html", status=status, tab="projects", error=error, form=form or {})


async def create_project(request):
    require_owner(request)
    form = await request.post()
    name = form.get("name", "").strip()
    if not PROJECT_NAME.match(name):
        return await new_project_page(request, 400, "Project names are 1-48 lowercase letters, digits or dashes.", {"name": name})
    try:
        visibility = form.get("visibility") if form.get("visibility") in ("mine", "shared", "private") else "mine"
        result = await fleetd_post("/projects/create", {"name": name, "private": visibility == "private",
                                                         "shared": visibility == "shared", "owner": request["user"]["owner"]})
    except (aiohttp.ClientError, OSError, TimeoutError):
        result = {"error": "fleetd isn't answering on this host."}
    if "error" in result:
        return await new_project_page(request, 400, result["error"], {"name": name, "visibility": visibility})
    store.audit(request.app["db"], request["user"]["email"], "project-create", name, client_ip(request))
    redirect(f"/projects/{name}")


async def project_action(request):
    require_owner(request)
    name, action = request.match_info["name"], request.match_info["action"]
    if not PROJECT_NAME.match(name):
        raise web.HTTPNotFound()
    if name not in {p["name"] for p in await own_projects(request)}:
        raise web.HTTPForbidden(text="That project isn't yours.")
    db, notice, detail = request.app["db"], None, name
    try:
        if action == "delete":
            result = await fleetd_post("/projects/delete", {"name": name})
        elif action == "rename":
            new = (await request.post()).get("new", "").strip()
            result = await fleetd_post("/projects/rename", {"name": name, "new": new})
            detail = f"{name} -> {new}"
        elif action in ("private", "visibility"):
            form = await request.post()
            if action == "private":  # the older two-way switch
                choice = "private" if form.get("private") == "1" else "mine"
            else:
                choice = form.get("visibility", "")
            result = await fleetd_post("/projects/visibility", {"name": name, "visibility": choice})
            detail = f"{name}: {choice}"
            if "error" not in result:
                notice = {"mine": "Only you and your agents can read this project now.",
                          "shared": "This project is shared: other people can read it on their Projects page, and every agent can read it.",
                          "private": "This project is private: only its own agents can read it."}[choice]
                if choice == "private" and result.get("agents"):
                    notice += f" Restart its agents to give them access: {', '.join(result['agents'])}."
                if choice == "private" and result.get("in_others"):
                    notice += f" {result['in_others']} of its notes also belong to other projects, so those projects' agents can still read them."
                if choice == "shared" and result.get("in_others"):
                    notice += f" {result['in_others']} of its notes also belong to unshared projects; those stay hidden from other people."
        elif action == "instructions":
            result = await fleetd_post("/projects/instructions", {"name": name})
            if "error" not in result:
                notice = ("Updated " + "; ".join(result["changed"]) + ".") if result.get("changed") else \
                    "The agents' AGENTS.md and CLAUDE.md were already up to date."
        else:  # update the brain now from every agent in the project
            mine = [a for a in my_agents(request, await all_agents()) if a["type"] in BRAIN_TYPES and a.get("project") == name]
            results = [await run_digest(request.app, a["device"], a["name"], force=True) for a in mine]
            errors = [r["error"] for r in results if "error" in r]
            result = {"error": errors[0]} if errors else {"ok": True}
            notice = (f"Read {sum(r.get('chunks', 0) for r in results)} new slices from {len(mine)} agent"
                      f"{'' if len(mine) == 1 else 's'}; {sum(r.get('notes', 0) for r in results)} notes written or updated."
                      if mine else "This project has no Claude Code or Pi agents to read yet.")
    except (aiohttp.ClientError, OSError, TimeoutError):
        result = {"error": "fleetd isn't answering on this host."}
    if "error" in result:
        return await project_page(request, 400, error=result["error"])
    store.audit(db, request["user"]["email"], "project-" + action, detail, client_ip(request))
    if action == "delete":
        redirect("/projects")
    if action == "rename":
        redirect(f"/projects/{new}")
    return await project_page(request, notice=notice)


async def brain_settings_page(request, status=200, saved=False, error=None):
    require_admin(request)
    try:
        writer = await writer_config()
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise fleetd_down()
    return render(request, "settings_brain.html", status=status, section="brain", writer=writer,
                  key_hint=writer["key_hint"], saved=saved, error=error, last_error=request.app.get("brain_error"))


async def save_brain_settings(request):
    require_admin(request)
    form = await request.post()
    mode = form.get("mode", "")
    if mode not in WRITER_MODES:
        raise web.HTTPBadRequest(text="Pick how the brain is written.")
    model, base_url, key = form.get("model", "").strip(), form.get("base_url", "").strip(), form.get("key", "").strip()
    has_key = bool((await writer_config())["key_hint"])
    if mode == "openai" and not re.match(r"^https?://", base_url):
        return await brain_settings_page(request, 400, error="An OpenAI-compatible API needs its base URL, e.g. https://api.example.com/v1")
    if mode != "subscription" and not key and not has_key:
        return await brain_settings_page(request, 400, error="Enter the API key.")
    if mode == "openai" and not model:
        return await brain_settings_page(request, 400, error="Enter the model name.")
    values = {"mode": mode, "model": model, "base_url": base_url}
    if key:  # a blank field keeps the saved key
        values["key"] = key
    if form.get("forget_key"):
        values["key"] = ""
    await fleetd_post("/brain/writer", values)
    store.audit(request.app["db"], request["user"]["email"], "settings-brain", f"{mode} {model}", client_ip(request))
    return await brain_settings_page(request, saved=True)


def moved(path):
    async def handler(request):
        redirect(path)
    return handler


async def account_page(request):
    return render(request, "account.html", section="account")


async def change_password(request):
    db, user = request.app["db"], request["user"]
    form = await request.post()
    current, new, repeat = form.get("current", ""), form.get("new", ""), form.get("repeat", "")
    stored = db.execute("SELECT pw_hash FROM users WHERE id = ?", (user["id"],)).fetchone()["pw_hash"]
    loop = asyncio.get_running_loop()
    error = None
    if not await loop.run_in_executor(None, store.check_password, current, stored):
        error = "Your current password is wrong."
    elif new != repeat:
        error = "The new passwords don't match."
    elif new == current:
        error = "Choose a password different from the current one."
    else:
        error = store.password_problem(new)
    if error:
        return render(request, "account.html", status=400, error=error, section="account")
    new_hash = await loop.run_in_executor(None, store.hash_password, new)
    db.execute("UPDATE users SET pw_hash = ?, must_change = 0 WHERE id = ?", (new_hash, user["id"]))
    # Sign out every other session of this account.
    db.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user["id"], user["token_hash"]))
    store.audit(db, user["email"], "password-changed", ip=client_ip(request))
    redirect("/")


async def agent_settings_page(request, status=200, saved=False):
    require_admin(request)
    return render(request, "settings_agents.html", status=status, section="agents", choices=SLEEP_CHOICES,
                  current=sleep_after(request.app["db"]), saved=saved)


async def save_agent_settings(request):
    require_admin(request)
    form = await request.post()
    try:
        minutes = int(form.get("sleep_after", ""))
    except ValueError:
        minutes = -1
    if minutes not in SLEEP_CHOICES:
        raise web.HTTPBadRequest(text="Pick one of the listed times.")
    store.set_setting(request.app["db"], "sleep_after_minutes", minutes)
    store.audit(request.app["db"], request["user"]["email"], "settings-sleep-after", f"{minutes}m", client_ip(request))
    return await agent_settings_page(request, saved=True)


LINUX_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def require_admin(request):
    if not request["user"]["is_admin"]:
        raise web.HTTPForbidden(text="Admins only.")


def users_page(request, status=200, **ctx):
    users = request.app["db"].execute("SELECT * FROM users ORDER BY is_admin DESC, email").fetchall()
    return render(request, "users.html", status=status, users=users, section="users", **ctx)


async def list_users(request):
    require_admin(request)
    return users_page(request)


async def create_user(request):
    require_admin(request)
    db, form = request.app["db"], await request.post()
    email = form.get("email", "").strip().lower()
    if not EMAIL.match(email):
        return users_page(request, 400, error="Enter a valid email address.", email=email)
    try:
        linux_user = form.get("linux_user", "").strip()
        if linux_user and not LINUX_USER.match(linux_user):
            return users_page(request, 400, error="A Linux user name is lowercase letters, digits, dashes or underscores.", email=email)
        password = store.create_user(db, email, is_admin=form.get("admin") == "on", linux_user=linux_user)
    except sqlite3.IntegrityError:
        return users_page(request, 400, error=f"{email} already has an account.", email=email)
    store.audit(db, request["user"]["email"], "user-created", email, client_ip(request))
    return users_page(request, issued={"email": email, "password": password, "new": True})


async def user_action(request):
    require_admin(request)
    db, me = request.app["db"], request["user"]
    target = db.execute("SELECT * FROM users WHERE id = ?", (int(request.match_info["id"]),)).fetchone()
    if target is None:
        raise web.HTTPNotFound()
    action = request.match_info["action"]
    if target["id"] == me["id"] and action not in ("reset", "linux-user"):
        return users_page(request, 400, error="You can't disable or delete your own account.")
    issued = None
    if action == "reset":
        issued = {"email": target["email"], "password": store.reset_password(db, target["id"]), "new": False}
    elif action == "disable":
        db.execute("UPDATE users SET disabled = 1 WHERE id = ?", (target["id"],))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (target["id"],))
    elif action == "enable":
        db.execute("UPDATE users SET disabled = 0 WHERE id = ?", (target["id"],))
    elif action == "linux-user":
        linux_user = (await request.post()).get("linux_user", "").strip()
        if linux_user and not LINUX_USER.match(linux_user):
            return users_page(request, 400, error="A Linux user name is lowercase letters, digits, dashes or underscores.")
        db.execute("UPDATE users SET linux_user = ? WHERE id = ?", (linux_user, target["id"]))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (target["id"],))  # what they own changed: sign in again
    elif action == "delete":
        if not target["disabled"]:
            return users_page(request, 400, error="Disable the account before deleting it.")
        db.execute("DELETE FROM users WHERE id = ?", (target["id"],))
    else:
        raise web.HTTPNotFound()
    store.audit(db, me["email"], "user-" + action, target["email"], client_ip(request))
    if issued and target["id"] == me["id"]:
        redirect("/login")  # resetting your own password signed you out
    return users_page(request, issued=issued)


# Pages render from a recent copy of what fleetd says, kept warm in the background (warm_cache) while
# someone is using Fleet, so a page doesn't wait on every machine's agents (or devices, over ssh).
# Anything posted to fleetd drops the copies, so the page after an action is always fresh.
CACHE_TTL = {"/agents": 8, "/projects": 8, "/brain": 8, "/devices": 45, "/update": 600}  # seconds
_cache, _inflight = {}, {}
_last_view = [-1e9]  # when a page was last rendered
FRESH = contextvars.ContextVar("fresh", default=False)  # this request asked for no cached copies


async def fleetd_get(path, fresh=False, **params):
    ttl = CACHE_TTL.get(path)
    if not ttl:
        return await _fleetd_get(path, params)
    key = (path, tuple(sorted(params.items())))
    hit = _cache.get(key)
    if hit and not (fresh or FRESH.get()) and time.monotonic() - hit[0] < ttl:
        return copy.deepcopy(hit[1])  # pages add to what they're given
    if key not in _inflight:  # one fetch at a time per path; everyone waiting shares it
        _inflight[key] = asyncio.ensure_future(_refresh(key, path, params))
    return copy.deepcopy(await asyncio.shield(_inflight[key]))


async def _refresh(key, path, params):
    try:
        value = await _fleetd_get(path, params)
        _cache[key] = (time.monotonic(), value)
        return value
    finally:
        _inflight.pop(key, None)


async def _fleetd_get(path, params):
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK),
                                     timeout=aiohttp.ClientTimeout(total=25)) as session:
        async with session.get("http://fleetd" + path, params=params) as r:
            return await r.json()


async def warm_cache(app):
    """While someone has looked at a page in the last few minutes, refreshes the copies before they
    go stale, so pages and their live updates never wait on fleetd."""
    while True:
        await asyncio.sleep(3)
        if time.monotonic() - _last_view[0] > 300:
            continue
        for (path, params), (at, _) in list(_cache.items()):
            if time.monotonic() - at > CACHE_TTL[path] - 4:
                try:
                    await fleetd_get(path, fresh=True, **dict(params))
                except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
                    pass


async def fleetd_post(path, body, timeout=60):
    _cache.clear()
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK),
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.post("http://fleetd" + path, json=body) as r:
                return await r.json()
    finally:
        _cache.clear()  # and again: a page fetched while the action ran may have cached the old state


def update_command(source, hub):
    """What to run on a machine to update it: the curl line, or git pull in the checkout it came from."""
    if not source or source.endswith("/.local/share/fleet/src"):
        return f"curl -fsSL {INSTALL_URL} | sh" + (" -s -- --hub" if hub else "")
    return f"cd {source} && git pull && ./install.sh" + (" --hub" if hub else "")


async def check_devices(app):
    """Devices running Fleet, each with its update status; also refreshes the header's update dot."""
    devices = (await fleetd_get("/devices", hardware=int(SHOW_HARDWARE)))["devices"]
    # Only machines running Fleet; ones merely reachable over ssh stay off the list.
    devices = [d for d in devices if not d["online"] or d["info"]["fleetd"] != "not installed"]
    web_update = (await fleetd_get("/update", version=VERSION))["update"]
    for d in devices:
        if d["local"] and web_update and web_update["available"] and not (d["update"] or {}).get("available"):
            d["update"] = web_update
        d["update_cmd"] = update_command((d.get("info") or {}).get("fleet_source"), d["local"])
    app["update_count"] = sum(bool((d["update"] or {}).get("available")) for d in devices)
    return devices


async def watch_updates(app):
    while True:
        try:
            await check_devices(app)
        except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
            pass
        await asyncio.sleep(1800)


async def devices_page(request):
    error = None
    try:
        devices = await check_devices(request.app)
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        devices, error = [], "fleetd isn't answering on this host."
    devices = [d for d in devices if d["name"] in request["user"]["devices"]]
    return render(request, "devices.html", tab="devices", error=error, devices=devices, hardware=SHOW_HARDWARE,
                  web_version=VERSION, install_cmd=f"curl -fsSL {INSTALL_URL} | sh")


DEVICE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SESSION_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def terminal_target(request):
    """?device= (empty for the hub), plus ?agent= or ?tmux= to join a tmux session instead of a shell."""
    q = request.query
    device, agent, tmux = q.get("device", ""), q.get("agent", ""), q.get("tmux", "")
    if device and not DEVICE_NAME.match(device) or agent and not AGENT_NAME.match(agent) \
            or tmux and not TMUX_NAME.match(tmux):
        raise web.HTTPBadRequest(text="Bad device, agent or tmux session name.")
    device = my_device_default(request, device)
    require_mine(request, device)
    return device, agent, tmux


# --- Files tab: browse, preview, download, upload and edit files on any device ----------------

TEXT_SHOWN = 1 << 20  # the viewer and editor show the first 1 MB of a text file
CSV_ROWS = 500
# Shown in the page (an <img>, <video>, <audio> or frame); anything else only downloads.
INLINE = re.compile(r"^(image/(png|jpeg|gif|webp|avif|bmp|svg\+xml|x-icon|vnd\.microsoft\.icon)|video/(mp4|webm|ogg|quicktime)"
                    r"|audio/[\w.+-]+|application/pdf)$")
RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def files_target(request):
    """(device, path) from ?device=&path=; device "" is the hub."""
    device = request.query.get("device", "")
    if device and not DEVICE_NAME.match(device):
        raise web.HTTPNotFound()
    device = my_device_default(request, device)
    require_mine(request, device)
    return device, request.query.get("path") or "~"


def files_url(view, device, path, **extra):
    q = {"device": device, "path": path, **extra} if device else {"path": path, **extra}
    return f"/files{'/' + view if view else ''}?{urlencode(q)}"


templates.globals["files_url"] = files_url
templates.globals["sharing"] = bool(SHARE_ORIGIN)


async def fleetd_files(endpoint, device, **params):
    """A JSON files call to fleetd: GET for list/stat, else POST."""
    params = {"device": device, **params} if device else params
    try:
        if endpoint in ("/files/list", "/files/stat"):
            return await _fleetd_get(endpoint, params)
        return await fleetd_post(endpoint, params)
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
        return {"error": "fleetd isn't answering on this host."}


async def fleetd_read(device, path, limit):
    """The first `limit` bytes of a file."""
    params = {"path": path, "limit": str(limit)} | ({"device": device} if device else {})
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK),
                                     timeout=aiohttp.ClientTimeout(total=60)) as session:
        async with session.get("http://fleetd/files/read", params=params) as r:
            if r.status != 200:
                raise web.HTTPBadRequest(text=(await r.json()).get("error", "Can't read it."))
            return await r.read()


def crumbs(path):
    """[(label, path)] for each folder on the way to `path` ("~/dev/fleet" or "/etc/ssh")."""
    if path.startswith("~"):
        out, cur = [("~", "~")], "~"
        parts = path[2:].split("/") if len(path) > 1 else []
    else:
        out, cur = [("/", "/")], ""
        parts = path.strip("/").split("/") if path.strip("/") else []
    for part in parts:
        cur = f"{cur}/{part}"
        out.append((part, cur))
    return out


def parent_of(listing):
    if listing["path"] == "/":
        return None
    if listing["path"] == "~":
        return posixpath.dirname(listing["abs"])
    return posixpath.dirname(listing["path"]) or "/"


async def file_devices(request):
    try:
        return [d for d in await check_devices(request.app) if d["online"] and d["name"] in request["user"]["devices"]]
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        return []


async def files_page(request, status=200, error=None, device=None, path=None):
    require_owner(request)
    q_device, q_path = files_target(request)
    device, path = (device if device is not None else q_device), (path or q_path)
    hidden = request.query.get("hidden") == "1"
    devices = await file_devices(request)
    hub = next((d["name"] for d in devices if d["local"]), "")
    listing = await fleetd_files("/files/list", device, path=path)
    if "error" in listing:
        error, listing = error or listing["error"], None
        status = status if status != 200 else 404
    entries = []
    if listing:
        entries = [e for e in listing["entries"] if hidden or not e["name"].startswith(".")]
        for e in entries:
            e["path"] = posixpath.join(listing["path"], e["name"])
    return render(request, "files.html", status=status, tab="files", devices=devices, device=device,
                  current=device or hub, path=listing["path"] if listing else path, listing=listing,
                  entries=entries, hidden=hidden, hidden_count=sum(e["name"].startswith(".") for e in listing["entries"]) if listing else 0,
                  crumbs=crumbs(listing["path"]) if listing else [], parent=parent_of(listing) if listing else None,
                  error=error, now=int(time.time()))


def preview_kind(st):
    mime = st["mime"]
    if INLINE.match(mime):
        return mime.split("/")[0] if not mime.endswith("/pdf") else "pdf"
    if st["text"]:
        name = st["name"].lower()
        if name.endswith((".md", ".markdown")):
            return "markdown"
        if name.endswith((".csv", ".tsv")):
            return "csv"
        return "text"
    return None


async def file_view(request):
    require_owner(request)
    device, path = files_target(request)
    st = await fleetd_files("/files/stat", device, path=path)
    if "error" in st:
        return await files_page(request, 404, st["error"], device, posixpath.dirname(path) or "~")
    if st["dir"]:
        redirect(files_url("", device, st["path"]))
    kind, text, rows, html = preview_kind(st), None, None, None
    if kind in ("text", "markdown", "csv"):
        text = (await fleetd_read(device, st["path"], TEXT_SHOWN)).decode("utf-8", errors="replace")
        if kind == "markdown" and request.query.get("source") != "1":
            html = md.render(text, lambda note_id: "#")
        if kind == "csv":
            delimiter = "\t" if st["name"].lower().endswith(".tsv") else ","
            rows = list(row for _, row in zip(range(CSV_ROWS + 1), csv.reader(io.StringIO(text), delimiter=delimiter)))
    return render(request, "file_view.html", tab="files", device=device, st=st, kind=kind, text=text, html=html,
                  rows=rows, csv_rows=CSV_ROWS, truncated=st["size"] > TEXT_SHOWN, crumbs=crumbs(st["path"]),
                  folder=posixpath.dirname(st["path"]) or "/", source=request.query.get("source") == "1",
                  now=int(time.time()))


async def file_edit(request):
    require_owner(request)
    device, path = files_target(request)
    st = await fleetd_files("/files/stat", device, path=path)
    if "error" in st:
        return await files_page(request, 404, st["error"], device, posixpath.dirname(path) or "~")
    if st["dir"] or not st["text"] or st["size"] > TEXT_SHOWN:
        redirect(files_url("view", device, st["path"]))
    text = (await fleetd_read(device, st["path"], TEXT_SHOWN)).decode("utf-8", errors="replace")
    return render(request, "file_edit.html", tab="files", device=device, st=st, text=text, crumbs=crumbs(st["path"]))


async def file_raw(request):
    """The file's bytes. Shown in the page only for images, video, audio, PDFs and plain text; under a
    sandbox, so a file can never run script as Fleet. Everything else, and ?dl=1, downloads."""
    require_owner(request)
    device, path = files_target(request)
    st = await fleetd_files("/files/stat", device, path=path)
    if "error" in st:
        raise web.HTTPNotFound(text=st["error"])
    if st["dir"]:
        raise web.HTTPBadRequest(text="That's a folder; download it as a zip.")
    download = request.query.get("dl") == "1"
    inline = not download and (INLINE.match(st["mime"]) or st["text"])
    ctype = ("text/plain; charset=utf-8" if st["text"] and not INLINE.match(st["mime"]) else st["mime"]) if inline \
        else "application/octet-stream"
    size, start, end, status = st["size"], 0, st["size"] - 1, 200
    m = RANGE.match(request.headers.get("Range", ""))
    if m and size and (m.group(1) or m.group(2)):  # video seeking
        if m.group(1):
            start, end = int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)
        else:
            start, end = max(0, size - int(m.group(2))), size - 1
        if start > end:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
        status = 206
    headers = {
        "Content-Type": ctype, "Content-Length": str(max(0, end - start + 1)), "Accept-Ranges": "bytes",
        "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(st['name'])}",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "private, no-cache",
        # A PDF needs the browser's own viewer, which a sandbox blocks; it can't run script as the page anyway.
        "Content-Security-Policy": "frame-ancestors 'self'" if ctype == "application/pdf" else
            "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'self'",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if download and start == 0:
        store.audit(request.app["db"], request["user"]["email"], "file-download", f"{device or 'hub'}:{st['path']}", client_ip(request))
    params = {"path": st["path"], "offset": str(start), "limit": str(end - start + 1)} | ({"device": device} if device else {})
    return await relay_download(request, "/files/read", params, status, headers)


async def file_zip(request):
    require_owner(request)
    device, path = files_target(request)
    st = await fleetd_files("/files/stat", device, path=path)
    if "error" in st or not st["dir"]:
        raise web.HTTPNotFound(text=st.get("error", "That isn't a folder."))
    name = (st["name"] if st["path"] != "~" else "home") + ".zip"
    store.audit(request.app["db"], request["user"]["email"], "file-download", f"{device or 'hub'}:{st['path']}/ (zip)", client_ip(request))
    headers = {"Content-Type": "application/zip", "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
               "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"}
    return await relay_download(request, "/files/zip", {"path": st["path"]} | ({"device": device} if device else {}), 200, headers)


async def relay_download(request, path, params, status, headers):
    session = aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK), timeout=aiohttp.ClientTimeout(total=None))
    try:
        async with session.get("http://fleetd" + path, params=params) as r:
            if r.status != 200:
                raise web.HTTPBadRequest(text=(await r.json()).get("error", "Can't read it."))
            response = web.StreamResponse(status=status, headers=headers)
            await response.prepare(request)
            async for chunk in r.content.iter_chunked(1 << 16):
                await response.write(chunk)
            await response.write_eof()
            return response
    finally:
        await session.close()


async def body_chunks(request):
    """The request body as it arrives. aiohttp doesn't end the stream when the sender disappears
    (the read would wait forever), so look for that while it's quiet."""
    while True:
        try:
            chunk = await asyncio.wait_for(request.content.readany(), 2)
        except asyncio.TimeoutError:
            if request.transport is None or request.transport.is_closing():
                raise ConnectionResetError("the sender went away")
            continue
        if not chunk:
            return
        yield chunk


async def file_write(request):
    """POST /files/write?device=&path=[&overwrite=1]: the request body becomes the file (saving in the
    editor), or with upload=ID&step=&offset=&total=, one step of an upload sent in pieces (files.py's
    upload). The csrf token comes in X-Fleet-CSRF, checked by the security middleware. 502 means try
    again; 400 doesn't."""
    require_owner(request)
    device, path = files_target(request)
    params = {"path": path} | ({"device": device} if device else {})
    if request.query.get("overwrite") == "1":
        params["overwrite"] = "1"
    if request.query.get("mtime", "").isdigit():  # the editor: refuse if the file changed since it was opened
        params["mtime"] = request.query["mtime"]
    piece = "upload" in request.query
    if piece:
        params |= {k: request.query[k] for k in ("upload", "step", "offset", "total") if k in request.query}
    elif request.content_length is not None:
        params["size"] = str(request.content_length)
    status = 400
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK),
                                         timeout=aiohttp.ClientTimeout(total=None)) as session:
            async with session.post("http://fleetd/files/write", params=params, data=body_chunks(request)) as r:
                result = await r.json()
    except (aiohttp.ClientError, OSError) as e:
        result, status = {"error": f"fleetd: {e or type(e).__name__}"}, 502
    if "error" not in result and (not piece or result.get("done")):
        action = "file-edit" if params.get("overwrite") else "file-upload"
        store.audit(request.app["db"], request["user"]["email"], action, f"{device or 'hub'}:{result['path']}", client_ip(request))
    return web.json_response(result, status=status if "error" in result else 200)


async def file_action(request):
    """New folder, rename and delete, from forms on the Files pages."""
    require_owner(request)
    action, form = request.match_info["action"], await request.post()
    device, path, name = form.get("device", ""), form.get("path", ""), form.get("name", "")
    if device and not DEVICE_NAME.match(device):
        raise web.HTTPNotFound()
    require_mine(request, device)
    result = await fleetd_files(f"/files/{action}", device, path=path, name=name)
    if "error" in result:
        return await files_page(request, 400, result["error"], device, path if action == "mkdir" else (posixpath.dirname(path) or "/"))
    store.audit(request.app["db"], request["user"]["email"], f"file-{action}",
                f"{device or 'hub'}:{path}{' -> ' + name if name else ''}", client_ip(request))
    if action == "mkdir":
        redirect(files_url("", device, path))
    if action == "delete":
        redirect(files_url("", device, result["parent"]))
    redirect(files_url("view" if form.get("view") == "1" else "", device, result["path"]))


# Share links: a copy taken now, kept on the hub, downloaded from fleet-share at its own address
# (no Cloudflare login there) with a password. See shares.py and share.py.
SHARE_DAYS = (1, 7, 30)  # the first is the default
# A link without a password always ends: within OPEN_MAX_DAYS, and after at most OPEN_MAX_DOWNLOADS
# downloads (OPEN_DOWNLOADS when none is given).
OPEN_MAX_DAYS, OPEN_DOWNLOADS, OPEN_MAX_DOWNLOADS = shares.OPEN_MAX_SECONDS // 86400, 10, shares.OPEN_MAX_DOWNLOADS


def require_sharing(request):
    require_owner(request)
    if not SHARE_ORIGIN:
        raise web.HTTPNotFound(text="Share links aren't set up on this hub (fleet install --hub --share-origin https://...).")


async def share_page(request):
    require_sharing(request)
    device, path = files_target(request)
    st = await fleetd_files("/files/stat", device, path=path)
    if "error" in st:
        raise web.HTTPNotFound(text=st["error"])
    return render(request, "share_new.html", tab="files", device=device, st=st, days=SHARE_DAYS, open_limits=(OPEN_MAX_DAYS, OPEN_DOWNLOADS, OPEN_MAX_DOWNLOADS),
                  crumbs=crumbs(st["path"]))


async def create_share(request):
    require_sharing(request)
    form = await request.post()
    device, path = form.get("device", ""), form.get("path", "")
    if device and not DEVICE_NAME.match(device):
        raise web.HTTPNotFound()
    require_mine(request, device)
    st = await fleetd_files("/files/stat", device, path=path)
    if "error" in st:
        raise web.HTTPNotFound(text=st["error"])
    days = int(form["days"]) if form.get("days") in {str(d) for d in SHARE_DAYS} else SHARE_DAYS[0]
    limit = form.get("max", "").strip()
    max_downloads = int(limit) if limit.isdigit() and 0 < int(limit) <= 10000 else None
    open_link = form.get("open") == "1"
    if open_link:
        days = min(days, OPEN_MAX_DAYS)
        max_downloads = min(max_downloads or OPEN_DOWNLOADS, OPEN_MAX_DOWNLOADS)
    password = None if open_link else form.get("password", "").strip() or shares.new_password()
    if password is not None and len(password) < 6:
        return render(request, "share_new.html", status=400, tab="files", device=device, st=st, days=SHARE_DAYS, open_limits=(OPEN_MAX_DAYS, OPEN_DOWNLOADS, OPEN_MAX_DOWNLOADS),
                      crumbs=crumbs(st["path"]), error="Use at least 6 characters, or leave it empty for a generated one.")
    code, now = shares.new_code(open_link), int(time.time())
    name = (st["name"] if st["path"] != "~" else "home") + (".zip" if st["dir"] else "")
    shares.folder(code).mkdir(parents=True)
    hashed = None if open_link else await asyncio.get_running_loop().run_in_executor(None, shares.hash_password, password)
    meta = {"name": name, "size": 0 if st["dir"] else st["size"], "kind": "zip" if st["dir"] else "file",
            "source": f"{device or request['user']['hub']}:{st['path']}", "owner": request["user"]["email"],
            "password": hashed, "created": now, "expires": now + days * 86400, "max_downloads": max_downloads,
            "status": "copying"}
    shares.write_meta(code, meta)
    task = asyncio.create_task(copy_share(code, device, st))
    request.app["share_copies"].add(task)
    task.add_done_callback(request.app["share_copies"].discard)
    store.audit(request.app["db"], request["user"]["email"], "share-create",
                f"{meta['source']} as {code[:10]}…, {days}d{', no password' if open_link else ''}{f', {max_downloads} downloads' if max_downloads else ''}", client_ip(request))
    return render(request, "shares.html", section="shares", shares=visible_shares(request), now=now,
                  created={"code": code, "link": f"{SHARE_ORIGIN}/s/{code}", "password": password, "name": name})


async def copy_share(code, device, st):
    """Copy the file (or the folder, as a zip) into the share's folder. The link works once it's done."""
    folder = shares.folder(code)
    part = folder / "blob.part"
    endpoint, params = ("/files/zip", {"path": st["path"]}) if st["dir"] else \
        ("/files/read", {"path": st["path"], "offset": "0", "limit": str(st["size"])})
    if device:
        params["device"] = device
    error = None
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK),
                                         timeout=aiohttp.ClientTimeout(total=None, sock_read=300)) as session:
            async with session.get("http://fleetd" + endpoint, params=params) as r:
                if r.status != 200:
                    raise OSError((await r.json()).get("error", "Can't read it."))
                with open(part, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 20):
                        f.write(chunk)
        os.replace(part, folder / "blob")
    except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as e:
        error = str(e) or type(e).__name__
        part.unlink(missing_ok=True)
    meta = shares.read_meta(code)
    if meta is None:  # deleted while copying
        return
    meta["status"] = "failed" if error else "ready"
    meta["error"] = error
    if not error:
        meta["size"] = (folder / "blob").stat().st_size
    shares.write_meta(code, meta)


def visible_shares(request):
    """Your own share links; an admin sees everyone's."""
    user = request["user"]
    return [s for s in shares.all_shares() if user["is_admin"] or s.get("owner") == user["email"]]


async def shares_page(request):
    require_sharing(request)
    return render(request, "shares.html", section="shares", shares=visible_shares(request), now=int(time.time()))


async def share_action(request):
    require_sharing(request)
    code, action = request.match_info["code"], request.match_info["action"]
    meta = shares.read_meta(code) if shares.CODE.match(code) else None
    if meta is None or not (request["user"]["is_admin"] or meta.get("owner") == request["user"]["email"]):
        raise web.HTTPNotFound()
    if action == "revoke":
        meta["revoked"] = int(time.time())
        shares.write_meta(code, meta)
        remove_share_copy(code)
    else:
        remove_share(code)
    store.audit(request.app["db"], request["user"]["email"], "share-" + action, f"{code[:10]}{'…' if len(code) > 10 else ''} ({meta['source']})", client_ip(request))
    redirect("/settings/shares")


def remove_share_copy(code):
    for name in ("blob", "blob.part"):
        (shares.folder(code) / name).unlink(missing_ok=True)


def remove_share(code):
    folder = shares.folder(code)
    for f in folder.iterdir():
        f.unlink(missing_ok=True)
    folder.rmdir()


async def tidy_shares(app):
    """Free the space of links that can't be used any more; forget them a week later."""
    while True:
        try:
            now = time.time()
            for s in shares.all_shares():
                ended = s.get("revoked") or (s.get("expires") if s.get("expires", now) <= now else None) or \
                    (s["state"].get("last") if s.get("max_downloads") and s["state"].get("downloads", 0) >= s["max_downloads"] else None)
                if s.get("status") == "failed":
                    ended = s.get("created")
                if s.get("status") == "copying" and not app["share_copies"] and now - s.get("created", now) > 600:
                    meta = shares.read_meta(s["code"])  # fleet-web restarted mid-copy
                    shares.write_meta(s["code"], meta | {"status": "failed", "error": "Fleet restarted while copying it."})
                    ended = s.get("created")
                if ended:
                    remove_share_copy(s["code"])
                    if now - ended > 7 * 86400:
                        remove_share(s["code"])
        except OSError as e:
            print(f"tidy_shares: {e}", flush=True)
        await asyncio.sleep(600)


async def terminal_page(request):
    require_owner(request)
    device, agent, tmux = terminal_target(request)
    try:
        devices = [d for d in await check_devices(request.app) if d["online"] and d["info"]["fleetd"] == "active"
                   and d["name"] in request["user"]["devices"]]
    except (aiohttp.ClientError, OSError, TimeoutError, KeyError):
        devices = []
    hub = next((d["name"] for d in devices if d["local"]), "hub")
    return render(request, "terminal.html", tab="terminal", device=device, devices=devices, current=device or hub,
                  attached=agent or tmux, agent=agent, tmux=tmux)


async def terminal_socket(request):
    """Relays the browser's terminal websocket to fleetd, which runs the shell."""
    require_owner(request)
    device, agent, tmux = terminal_target(request)
    sid = request.query.get("session", "")
    if not SESSION_ID.match(sid):
        raise web.HTTPBadRequest(text="Bad session id.")
    params = {"session": sid} | {k: v for k, v in (("device", device), ("agent", agent), ("tmux", tmux)) if v}
    session = aiohttp.ClientSession(connector=aiohttp.UnixConnector(FLEETD_SOCK))
    try:
        upstream = await session.ws_connect("http://fleetd/terminal", params=params, max_msg_size=0)
    except (aiohttp.ClientError, OSError):
        await session.close()
        return web.Response(status=502, text="fleetd isn't running on this host.")
    store.audit(request.app["db"], request["user"]["email"], "terminal-open",
                f"{device or 'hub'}{'/' + (agent or tmux) if agent or tmux else ''} {sid[:8]}",
                client_ip(request))
    # Pings keep Cloudflare from closing a quiet terminal after 100 seconds.
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
    await ws.prepare(request)

    async def pump(src, dst):
        async for msg in src:
            if msg.type == aiohttp.WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
            elif msg.type == aiohttp.WSMsgType.TEXT:
                await dst.send_str(msg.data)
            else:
                break

    tasks = [asyncio.create_task(pump(ws, upstream)), asyncio.create_task(pump(upstream, ws))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await upstream.close()
        await session.close()
        # Pass on why fleetd ended it (shell exited, or opened in another tab); other drops reconnect.
        code = upstream.close_code if upstream.close_code in (4000, 4001) else aiohttp.WSCloseCode.GOING_AWAY
        await ws.close(code=code)
    return ws


async def manifest(request):
    return web.FileResponse(HERE / "static/manifest.webmanifest", headers={"Content-Type": "application/manifest+json"})


async def service_worker(request):
    # Served from the root so it may control every page; the browser rechecks it on each visit.
    return web.FileResponse(HERE / "static/sw.js", headers={"Content-Type": "text/javascript"})


async def healthz(request):
    return web.Response(text="ok")


def make_app():
    app = web.Application(middlewares=[security], client_max_size=64 * 1024)
    app["db"] = store.connect()
    app["throttle"] = Throttle()
    app["digesting"], app["digested"], app["last_digest"] = set(), {}, {}
    app["removing"], app["remove_error"] = set(), {}  # agents being saved, then removed; why one wasn't
    app["share_copies"] = set()

    async def background(app):
        tasks = [asyncio.create_task(watch_updates(app)), asyncio.create_task(watch_idle(app)),
                 asyncio.create_task(warm_cache(app))] + ([asyncio.create_task(tidy_shares(app))] if SHARE_ORIGIN else [])
        yield
        for task in tasks:
            task.cancel()

    app.cleanup_ctx.append(background)
    app.router.add_get("/login", login_page)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/", home)
    app.router.add_get("/agents/new", new_agent_page)
    app.router.add_post("/agents", create_agent)
    app.router.add_post(r"/agents/{device}/{name}/{action:start|stop|remove|pin|unpin|wake|sleep}", agent_action)
    app.router.add_get("/settings", moved("/settings/account"))
    app.router.add_get("/account/password", moved("/settings/account"))
    app.router.add_get("/admin/users", moved("/settings/users"))
    app.router.add_get("/settings/account", account_page)
    app.router.add_post("/settings/account", change_password)
    app.router.add_get("/settings/agents", agent_settings_page)
    app.router.add_post("/settings/agents", save_agent_settings)
    app.router.add_get("/settings/users", list_users)
    app.router.add_post("/settings/users", create_user)
    app.router.add_post(r"/settings/users/{id:\d+}/{action}", user_action)
    app.router.add_get("/projects", projects_page)
    app.router.add_get("/projects/new", new_project_page)
    app.router.add_post("/projects", create_project)
    app.router.add_get("/projects/{name}", project_page)
    app.router.add_post("/projects/{name}/{action:digest|instructions|delete|rename|private|visibility}", project_action)
    app.router.add_get(r"/notes/{kind}/{slug}", note_page)
    app.router.add_post(r"/notes/{kind}/{slug}/{action:edit|delete}", note_action)
    app.router.add_post("/rules", add_rule)
    app.router.add_get("/search", search_page)
    app.router.add_get("/agents/{device}/{name}/edit", agent_edit_page)
    app.router.add_post("/agents/{device}/{name}/edit", save_agent)
    app.router.add_get("/settings/brain", brain_settings_page)
    app.router.add_post("/settings/brain", save_brain_settings)
    app.router.add_get("/devices", devices_page)
    app.router.add_get("/files", files_page)
    app.router.add_get("/files/view", file_view)
    app.router.add_get("/files/edit", file_edit)
    app.router.add_get("/files/raw", file_raw)
    app.router.add_get("/files/zip", file_zip)
    app.router.add_post("/files/write", file_write)
    app.router.add_post("/files/{action:mkdir|rename|delete}", file_action)
    app.router.add_get("/files/share", share_page)
    app.router.add_post("/files/share", create_share)
    app.router.add_get("/settings/shares", shares_page)
    app.router.add_post(r"/settings/shares/{code}/{action:revoke|delete}", share_action)
    app.router.add_get("/terminal", terminal_page)
    app.router.add_get("/terminal/ws", terminal_socket)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/sw.js", service_worker)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/speculation-rules.json", speculation_rules)
    app.router.add_static("/static", HERE / "static")
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=8080, access_log=None)
