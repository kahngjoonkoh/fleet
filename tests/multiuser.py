# Multi-user Fleet: a member whose account is linked to another Linux user drives only their own seat,
# and their tabs and brain show only theirs (plus Shared projects). Needs a seat in config.toml:
# FLEET_TEST_SEAT owned by FLEET_TEST_SEAT_USER; by default the first seat in config.toml.
FRESH = {"Cache-Control": "no-cache"}
import os, asyncio, json, re, uuid, aiohttp
from fleet_web import store
O = os.environ["FLEET_PUBLIC_ORIGIN"]; B = "http://127.0.0.1:8080"
REMOTE, HUB = os.environ.get("FLEET_TEST_REMOTE", "e4"), os.environ.get("FLEET_TEST_HUB", "toby")
SEAT, SEAT_USER = os.environ.get("FLEET_TEST_SEAT"), os.environ.get("FLEET_TEST_SEAT_USER")
if not SEAT:  # the first device someone other than the hub user owns
    import urllib.request, socket as _socket
    class _U(urllib.request.HTTPHandler):
        def http_open(self, req):
            class C(urllib.request.http.client.HTTPConnection):
                def connect(self):
                    self.sock = _socket.socket(_socket.AF_UNIX); self.sock.connect("/run/fleet/fleetd.sock")
            return self.do_open(C, req)
    _o = urllib.request.build_opener(_U())
    hub_user = json.loads(_o.open("http://fleetd/health").read())["hub_user"]
    seat = next((d for d in json.loads(_o.open("http://fleetd/owners").read())["devices"] if d["owner"] != hub_user), None)
    if seat is None:
        print("FAIL no seat to test in: add one with `fleet seat add USER`"); raise SystemExit
    SEAT, SEAT_USER = seat["name"], seat["owner"]
ADMIN, MEMBER = "fleet-mu-test@example.com", "fleet-mu-member-test@example.com"
AGENT, PROJ = "fleet-test-mu", "fleet-test-mu-proj"
db = store.connect()
pws = {}
for email, admin, linux in ((ADMIN, True, ""), (MEMBER, False, SEAT_USER)):
    db.execute("DELETE FROM users WHERE email = ?", (email,))
    pws[email] = store.create_user(db, email, is_admin=admin, linux_user=linux)
    db.execute("UPDATE users SET must_change = 0 WHERE email = ?", (email,))
def ok(name, cond, extra=""): print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""), flush=True)

async def fleetd(path, body=None):
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector("/run/fleet/fleetd.sock")) as s:
        async with (s.post("http://fleetd" + path, json=body) if body is not None else s.get("http://fleetd" + path)) as r:
            return await r.json()

async def login(s, email):
    r = await s.post(B + "/login", data={"email": email, "password": pws[email]}, headers={"Origin": O}, allow_redirects=False)
    H = {"Cookie": "__Host-fleet_session=" + re.search(r"__Host-fleet_session=([^;]+)", r.headers["Set-Cookie"]).group(1)}
    r = await s.get(B + "/settings/account", headers=H)
    return H, re.search(r'name="csrf" value="([^"]+)"', await r.text()).group(1)

async def shell_says(s, H, device, command, want, timeout=15):
    """Opens a terminal on the device, runs a command, and waits for `want` in what comes back."""
    try:
        ws = await s.ws_connect(B + f"/terminal/ws?device={device}&session={uuid.uuid4()}", headers={**H, "Origin": O})
    except aiohttp.WSServerHandshakeError as e:
        return False, f"handshake {e.status}"
    await ws.send_str(json.dumps({"resize": [120, 30]}))
    await asyncio.sleep(1.5)
    await ws.send_bytes((command + "\n").encode())
    buf = b""
    try:
        async with asyncio.timeout(timeout):
            while want.encode() not in buf:
                m = await ws.receive()
                if m.type != aiohttp.WSMsgType.BINARY:
                    break
                buf += m.data
    except TimeoutError:
        pass
    await ws.close()
    return want.encode() in buf, buf[-300:]

async def main():
    devices = {d["name"]: d for d in (await fleetd("/agents"))["devices"]}
    ok(f"the seat {SEAT} is in Fleet, owned by {SEAT_USER}", devices.get(SEAT, {}).get("owner") == SEAT_USER, list(devices))
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(), headers=FRESH) as s:
        H, csrf = await login(s, MEMBER)
        AH, acsrf = await login(s, ADMIN)
        post = lambda path, data, h=H, c=csrf: s.post(B + path, data={"csrf": c, **data}, headers={**h, "Origin": O}, allow_redirects=False)
        get = lambda path, h=H: s.get(B + path, headers=h)

        # What the member's tabs show
        body = await (await get("/agents/new")).text()
        ok("member: New agent offers only their seat", f'value="{SEAT}"' in body and f'value="{HUB}"' not in body and f'value="{REMOTE}"' not in body)
        home = await (await get("/")).text()
        ok("member: Agents tab shows none of the hub user's agents", f"/agents/{HUB}/" not in home and f"/agents/{REMOTE}/" not in home)
        body = await (await get("/devices")).text()
        ok("member: Devices tab shows only their seat", SEAT in body and f">{REMOTE}<" not in body)
        body = await (await get("/projects")).text()
        ok("member: Projects tab shows none of the hub user's projects", 'href="/projects/devops"' not in body and 'href="/projects/trade-bot"' not in body)
        body = await (await get("/search?q=devops")).text()
        ok("member: search finds nothing of the hub user's", "overview/devops" not in body)
        body = await (await get("/settings/users")).text()
        ok("member: Users settings stay admin-only", "Admins only" in body or "fleet-mu-test@" not in body)

        # Their own agent, on their seat, as them
        r = await post("/agents", {"name": AGENT, "device": SEAT, "type": "shell", "folder": "~/.cache/fleet-test-mu",
                                   "project": "+new", "new_project": PROJ})
        ok("member: creates an agent on their seat, in a new project", r.status == 303, (r.status, (await r.text())[:300]))
        a = next((a for d in (await fleetd("/agents"))["devices"] if d["name"] == SEAT for a in d.get("agents", []) if a["name"] == AGENT), None)
        ok("... it runs", a is not None and a["state"] == "running", a)
        projects = {p["name"]: p for p in (await fleetd(f"/projects?view=all"))["projects"]}
        ok("... and the project is theirs", projects.get(PROJ, {}).get("owner") == SEAT_USER, projects.get(PROJ))
        said, tail = await shell_says(s, H, SEAT, "id -un; echo HOME=$HOME", f"HOME=/home/{SEAT_USER}")
        ok(f"member: their terminal is a shell as {SEAT_USER}", said and SEAT_USER.encode() in tail, tail)
        r = await get(f"/files?device={SEAT}&hidden=1")
        body = await r.text()
        ok("member: Files opens their home on their seat", r.status == 200 and f"~ · {SEAT} · Files" in body and ".pi" in body, body[:300])
        # The marker is split in the typed command so the echo of what was typed doesn't count as the answer.
        said, tail = await shell_says(s, H, SEAT, "curl -s --unix-socket ~/.local/state/fleet/brain.sock http://fleet/projects; echo END-OF-''LIST", "END-OF-LIST")
        ok("their brain socket lists their project and none of the hub user's", said and PROJ.encode() in tail and b"devops" not in tail, tail)

        # Everything that isn't theirs
        for what, r in (("hub terminal", await get(f"/terminal?device={HUB}")), ("other device's terminal", await get(f"/terminal?device={REMOTE}")),
                        ("hub files", await get(f"/files?device={HUB}")), ("other device's files", await get(f"/files?device={REMOTE}")),
                        ("editing a hub agent", await get(f"/agents/{HUB}/devops/edit")),
                        ("stopping a hub agent", await post(f"/agents/{HUB}/devops/stop", {})),
                        ("stopping an agent elsewhere", await post(f"/agents/{REMOTE}/anything/stop", {})),
                        ("an agent on the hub", await post("/agents", {"name": "fleet-test-mu2", "device": HUB, "type": "shell", "folder": "~"})),
                        ("changing a hub project", await post("/projects/devops/visibility", {"visibility": "shared"}))):
            ok(f"member: refused {what}", r.status in (400, 403), r.status)
        said, tail = await shell_says(s, H, HUB, "id -un", "kkj", timeout=5)
        ok("member: no terminal websocket on the hub", not said, tail)
        ok("the hub project wasn't changed", not (await fleetd("/projects?view=all"))["projects"] or
           next(p for p in (await fleetd("/projects?view=all"))["projects"] if p["name"] == "devops")["shared"] == 0)

        # The admin's tabs show theirs, not the member's, until it's shared
        body = await (await get("/projects", AH)).text()
        ok("admin: the member's project stays hidden", f'href="/projects/{PROJ}"' not in body)
        home = await (await get("/", AH)).text()
        ok("admin: the member's agent isn't on their Agents tab", f"/agents/{SEAT}/" not in home)
        r = await post(f"/projects/{PROJ}/visibility", {"visibility": "shared"})
        ok("member: shares their project", "This project is shared" in await r.text())
        body = await (await get("/projects", AH)).text()
        ok("admin: now sees it, marked as theirs", f'href="/projects/{PROJ}"' in body and f"by {SEAT_USER}" in body)
        r = await post(f"/projects/{PROJ}/visibility", {"visibility": "private"}, AH, acsrf)
        ok("admin: can't change the member's project", r.status == 403, r.status)

        # Tidy up through the member's own buttons
        r = await post(f"/agents/{SEAT}/{AGENT}/remove", {})
        ok("member: removes their agent", r.status == 303, r.status)
        r = await post(f"/projects/{PROJ}/delete", {})
        ok("member: deletes their project", r.status == 303, r.status)

try:
    asyncio.run(main())
finally:
    for email in (ADMIN, MEMBER):
        db.execute("DELETE FROM users WHERE email = ?", (email,))
        db.execute("DELETE FROM audit WHERE actor = ? OR detail = ?", (email, email))
