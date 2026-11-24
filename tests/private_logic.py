"""The private-project rule itself, on a throwaway database: who can read what through each way of reading,
and what the writer may do. Run by run.sh with FLEET_DATA_DIR pointing somewhere empty."""
import os, sys
assert os.environ.get("FLEET_DATA_DIR"), "needs an empty FLEET_DATA_DIR"
from fleet import brain as b

def ok(name, cond, extra=""): print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""), flush=True)

b.create("pub"); b.create("sec", private=True); b.create("other", private=True)
b.set_home("h/p", "pub"); b.set_home("h/s", "sec"); b.set_home("h/o", "other")
b.upsert("decision/open", "decision", "Open zebra plan", body="public zebra", projects=["pub"])
b.upsert("decision/secret", "decision", "Secret zebra plan", body="classified zebra", projects=["sec"],
         links=[("relates_to", "decision/open")])
b.upsert("tech/both", "tech", "Both zebra tool", body="shared zebra", projects=["pub", "sec"])
b.upsert("tech/hidden", "tech", "Hidden zebra tool", body="hidden zebra", projects=["sec"])
b.upsert("requirement/rule", "requirement", "Global zebra rule", body="rule zebra", scope="global", projects=["sec"])
b.upsert("decision/open", "decision", "Open zebra plan", links=[("relates_to", "decision/secret")])
out, member, third = b.Viewer(), b.Viewer("sec"), b.Viewer("other")

for who, v in (("no token", out), ("public agent", b.Viewer("pub")), ("other private project's agent", third)):
    t = f"{who}: "
    s = b.read_search("zebra", viewer=v)
    ok(t + "search hides private notes", "decision/secret" not in s and "tech/hidden" not in s and "classified" not in s, s)
    ok(t + "search still finds public notes", "decision/open" in s and "tech/both" in s, s)
    ok(t + "a note in both doesn't name the private project", "sec" not in s.split("tech/both")[1].split("\n")[0], s)
    ok(t + "rules still show", "requirement/rule" in s and "Global zebra rule" in b.read_rules(), s)
    ok(t + "projects list hides it", "sec" not in b.read_projects(v) and "pub" in b.read_projects(v))
    for name, fn in (("note", lambda: b.read_note("decision/secret", viewer=v)), ("project", lambda: b.read_project("sec", viewer=v)),
                     ("kind", lambda: b.read_kind("sec", "decision", viewer=v)), ("overview", lambda: b.read_note("overview/sec", viewer=v))):
        try:
            fn(); ok(t + f"reading the {name} refused", False)
        except b.Problem as e:
            ok(t + f"reading the {name} refused like one that doesn't exist", "No note" in str(e) or "no project" in str(e), e)
    n = b.read_note("decision/open", 2, viewer=v)
    ok(t + "links and titles to private notes are left out", "decision/secret" not in n and "Secret" not in n, n)
    ok(t + "no path through or to a private note", "No chain" in b.read_path("decision/open", "decision/secret", viewer=v))
    me = b.read_me("h/s", "sec", v)
    ok(t + "/me of a private agent shows rules, not its project", "Secret" not in me and "# Project sec" not in me and "no token" in me, me)
    ok(t + "public project stays readable", "Open zebra plan" in b.read_project("pub", viewer=v))

ok("member: search finds its private notes", "decision/secret" in b.read_search("zebra", viewer=member))
ok("member: reads its project", "Secret zebra plan" in b.read_me("h/s", "sec", member))
ok("member: reads its notes and links", "classified" in b.read_note("decision/secret", viewer=member))
ok("member: reads public projects freely", "public zebra" in b.read_note("decision/open", viewer=member)
   and "Open zebra plan" in b.read_project("pub", viewer=member))
ok("member: another private project stays hidden", "other" not in b.read_projects(member))

# Tokens
tok = b.token("h/s")
ok("a token names its agent", b.agent_of_token(tok) == "h/s")
ok("a forged token is refused", b.agent_of_token("h/s:" + "0" * 40) is None and b.agent_of_token("") is None and b.agent_of_token(None) is None
   and b.agent_of_token("h/p:" + tok.split(":")[1]) is None)

# The writer
prompt, shown = b.writer_input("h/p", "pub", "slice")
ok("a public session's writer never sees private notes", "Secret" not in prompt and "Hidden" not in prompt and "decision/secret" not in shown)
prompt, shown = b.writer_input("h/s", "sec", "slice")
ok("a private session's writer sees its notes and public ones", "Secret" in prompt and "Open zebra" in prompt)
prompt, _ = b.writer_input("h/o", "other", "slice")
ok("... but not another private project's", "Secret" not in prompt)
got = b.apply({"notes": [
    {"id": "tech/both", "title": "Both zebra tool", "body": "LEAK-A"},
    {"id": "decision/open", "title": "Open zebra plan", "body": "LEAK-B"},
    {"id": "decision/fresh", "title": "Fresh", "body": "LEAK-C", "projects": ["pub"]},
    {"id": "requirement/newrule", "title": "New rule", "body": "LEAK-D", "scope": "global"}],
    "session": {"title": "s", "summary": "LEAK-E"}}, "src", "sec", shown)
v = b.Viewer("pub")
s = b.read_search("LEAK", viewer=v) if False else ""
for word in "ABCDE":
    ok(f"a private session can't put text where others read it ({word})", b.read_search(f"LEAK-{word}", viewer=v) == "No matches.\n", b.read_search(f"LEAK-{word}", viewer=v))
ok("the shared note it tried to change is untouched", b.note("tech/both")["body"] == "shared zebra" and b.note("decision/open")["body"] == "public zebra")
ok("what it wrote is in its own project", any("LEAK-A" in (b.note(i) or {}).get("body", "") for i in got) and all(b.note(i)["projects"] == ["sec"] for i in got), got)
ok("no new rule came from it", "New rule" not in b.read_rules())
_, shown = b.writer_input("h/p", "pub", "slice")
b.apply({"notes": [{"id": "tech/hidden", "title": "Hidden zebra tool", "body": "public text"},
                   {"id": "decision/x", "title": "X", "projects": ["sec", "pub"]}]}, "src", "pub", shown)
ok("a public session can't reach a private note by guessing its id", b.note("tech/hidden")["projects"] == ["sec"] and b.note("tech/hidden")["body"] == "hidden zebra")
ok("... or file into a private project", b.note("decision/x")["projects"] == ["pub"])

# Switching
ok("making it private reports notes shared with others", b.set_private("sec", True) >= 1)
b.set_private("sec", False)
ok("public again: everyone reads it", "classified" in b.read_note("decision/secret", viewer=b.Viewer()))
b.set_private("sec", True)
b.rename("sec", "sec2")
ok("rename keeps it private", b.project("sec2")["private"] == 1 and "sec2" not in b.read_projects(b.Viewer()))
b.set_home("h/s", "pub")
ok("an agent moved out loses access at once", "decision/secret" not in b.read_search("zebra", viewer=b.Viewer(b.home_of("h/s"))))

# Other people (web users who aren't admins): only shared projects, and only notes wholly inside them
none = b.Viewer(people=True, owner="otherperson")
ok("people, nothing shared yet: search finds nothing", "zebra plan" not in b.read_search("zebra", viewer=none).lower(), b.read_search("zebra", viewer=none))
ok("people, nothing shared yet: no projects", all(x not in b.read_projects(none) for x in ("pub", "sec2", "other")))
b.create("open2", shared=True); b.create("mine2")
ok("a new project is the owner's by default", b.project("mine2")["shared"] == 0 and b.project("mine2")["private"] == 0)
b.upsert("decision/sharedonly", "decision", "Shared yak plan", body="yak open", projects=["open2"])
b.upsert("decision/mixed", "decision", "Mixed yak plan", body="yak mixed", projects=["open2", "mine2"])
b.upsert("decision/mineonly", "decision", "Mine yak plan", body="yak mine", projects=["mine2"],
         links=[("relates_to", "decision/sharedonly")])
b.upsert("decision/orphan", "decision", "Orphan yak plan", body="yak orphan", projects=[])
b.upsert("requirement/yakrule", "requirement", "Global yak rule", body="yak rule", scope="global", projects=["mine2"])
ppl = b.Viewer(people=True, owner="otherperson")
s = b.read_search("yak", viewer=ppl)
ok("people: search finds shared notes", "decision/sharedonly" in s, s)
ok("people: search hides the owner's, mixed, unfiled notes and rules",
   all(x not in s for x in ("decision/mineonly", "decision/mixed", "decision/orphan", "requirement/yakrule")), s)
ok("people: projects list shows only shared", "open2" in b.read_projects(ppl) and all(x not in b.read_projects(ppl) for x in ("mine2", "pub", "sec2", "other")))
for name, fn in (("owner's project", lambda: b.read_project("mine2", viewer=ppl)), ("owner's note", lambda: b.read_note("decision/mineonly", viewer=ppl)),
                 ("mixed note", lambda: b.read_note("decision/mixed", viewer=ppl)), ("public project (now the owner's)", lambda: b.read_project("pub", viewer=ppl))):
    try:
        fn(); ok(f"people: reading the {name} refused", False)
    except b.Problem:
        ok(f"people: reading the {name} refused", True)
ok("people: a shared note doesn't link to hidden ones", "decision/mineonly" not in b.read_note("decision/sharedonly", 2, viewer=ppl))
ok("people: graph of all projects shows only shared", {n.get("id") for n in b.graph_all(ppl)["nodes"]} & {"decision/mineonly", "decision/mixed", "decision/orphan"} == set())
ok("agents still read the owner's projects", "Mine yak plan" in b.read_project("mine2", viewer=b.Viewer("pub")))
b.set_shared("mine2", True)
ok("sharing opens it to people", "Mine yak plan" in b.read_project("mine2", viewer=b.Viewer(people=True, owner="otherperson")))
b.set_private("mine2", True)
ok("making it private unshares it", b.project("mine2")["shared"] == 0 and "mine2" not in b.read_projects(b.Viewer(people=True, owner="otherperson")))
b.set_shared("mine2", True)
ok("sharing a private project makes it not private", b.project("mine2")["private"] == 0)

# Two people: a second person's brain next to the hub user's (A = b.HUB_OWNER, B = "kyjtest")
A, B = b.HUB_OWNER, "kyjtest"
b.create("a-open"); b.create("a-shared", shared=True); b.create("a-priv", private=True)
b.create("b-proj", owner=B); b.create("b-priv", private=True, owner=B)
b.upsert("decision/a-open-note", "decision", "A open quokka", body="quokka a open", projects=["a-open"])
b.upsert("decision/a-shared-note", "decision", "A shared quokka", body="quokka a shared", projects=["a-shared"])
b.upsert("decision/a-mixed-note", "decision", "A mixed quokka", body="quokka a mixed", projects=["a-shared", "a-open"])
b.upsert("decision/a-priv-note", "decision", "A private quokka", body="quokka a private", projects=["a-priv"])
b.upsert("tech/a-loose", "tech", "A loose quokka tool", body="quokka a loose")
b.upsert("requirement/a-rule", "requirement", "A quokka rule", body="quokka a rule", scope="global")
b.upsert("decision/b-note", "decision", "B quokka", body="quokka b", projects=["b-proj"], owner=B)
b.upsert("requirement/b-rule", "requirement", "B quokka rule", body="quokka b rule", scope="global", owner=B)
b.set_home("toby-kyjtest/agent1", "b-proj")
bv = b.Viewer("b-proj", owner=B)
s = b.read_search("quokka", viewer=bv)
ok("B's agent: reads its own notes and A's shared one", "decision/b-note" in s and "decision/a-shared-note" in s, s)
ok("B's agent: doesn't read A's own, private, mixed or loose notes", all(x not in s for x in
   ("decision/a-open-note", "decision/a-priv-note", "decision/a-mixed-note", "tech/a-loose")), s)
ok("B's agent: rules are B's only", "B quokka rule" in b.read_rules(bv) and "A quokka rule" not in b.read_rules(bv))
ok("A's agent: rules are A's only", "A quokka rule" in b.read_rules(b.Viewer()) and "B quokka rule" not in b.read_rules(b.Viewer()))
ok("B's agent: projects list shows B's and A's shared only",
   all(x in b.read_projects(bv) for x in ("b-proj", "a-shared")) and all(x not in b.read_projects(bv) for x in ("a-open", "a-priv", "b-priv")))
ok("A's agent: doesn't see B's project or notes", "b-proj" not in b.read_projects(b.Viewer()) and "decision/b-note" not in b.read_search("quokka", viewer=b.Viewer()))
try:
    b.read_project("a-open", viewer=bv); ok("B's agent: A's own project refused", False)
except b.Problem:
    ok("B's agent: A's own project refused", True)
ok("B on the web: own private project shown, A's shared too", all(x in b.read_projects(b.Viewer(people=True, owner=B)) for x in ("b-priv", "b-proj", "a-shared")))
ok("A on the web: sees all A's projects, none of B's", "a-priv" in b.read_projects(b.Viewer(people=True)) and "b-proj" not in b.read_projects(b.Viewer(people=True)))
prompt, shown = b.writer_input("toby-kyjtest/agent1", "b-proj", "slice", owner=B)
ok("B's writer sees B's and A's shared notes only", "B quokka" in prompt and "A shared quokka" in prompt and "A open quokka" not in prompt
   and "A quokka rule" not in prompt and "A loose" not in prompt)
b.apply({"notes": [{"id": "decision/a-shared-note", "title": "A shared quokka", "body": "overwritten by B"},
                   {"id": "decision/b-new", "title": "B new", "projects": ["a-shared", "b-proj", "a-open"]},
                   {"id": "tech/a-loose", "title": "A loose quokka tool", "body": "B's version"}]}, "src", "b-proj", shown, owner=B)
ok("B's writer can't change A's shared note", b.note("decision/a-shared-note")["body"] == "quokka a shared")
ok("... or file into A's projects, even shared ones", b.note("decision/b-new")["projects"] == ["b-proj"] and b.note("decision/b-new")["owner"] == B)
ok("... or take over A's loose note of the same id", b.note("tech/a-loose")["body"] == "quokka a loose" and b.note("tech/a-loose")["owner"] == A)
ok("B's new notes are B's", all(n["owner"] == B for i, n in b.notes().items() if i.startswith(("decision/b-new", "decision/a-shared-note-", "tech/a-loose-"))))
b.delete("a-open")
ok("deleting A's project leaves B's notes alone", b.note("decision/b-note") is not None and b.note("decision/b-new") is not None)
