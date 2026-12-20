# Fleet

A dashboard for the Claude Code sessions running on your machines.

- **fleetd** runs on every host as a systemd user service. It does the host-side work (agents and the
  Terminal tab's shells) and listens only on a unix socket.
- **fleet-web** runs on one host, the hub, in a locked-down Docker container. It handles sign-in and
  accounts and talks to fleetd. There is no sign-up page; an admin creates every account.

## Install

Every machine needs curl and tar (git is used if it's there, but isn't required); the hub also needs Docker. Nothing needs sudo, and the installer
fetches [uv](https://docs.astral.sh/uv/) if it's missing.

On the hub (once):

```sh
curl -fsSL https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/install.sh | sh -s -- --hub --origin https://fleet.example.com
fleet admin create you@example.com      # prints a one-time password
```

Point your tunnel (cloudflared or similar) for that origin at `http://fleet-web:8080` on the Docker
network `public_proxy` (change it with `FLEET_NETWORK` in `.env`). Fleet never publishes a host port.

On every other machine, then add it on the hub:

```sh
curl -fsSL https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/install.sh | sh
fleet devices add NAME                  # on the hub; NAME is how the hub reaches it with ssh
```

Rerun the same curl line to update; the hub remembers its settings in `.env`. From a checkout,
`./install.sh [--hub ...]` installs that checkout instead.

To have fleetd start at boot rather than at your first login, run once:
`sudo loginctl enable-linger $USER`.

The Devices tab shows each machine's connection and versions. Add `--show-hardware` to the hub
install to also show CPU, memory, disk and GPUs.

## Agents

An admin starts an agent from the Agents tab: a name, a device, a folder, and what to run (Claude
Code, Codex, Pi, opencode, a shell or any command; only what's installed on that device is offered). Each agent
runs as its own systemd user unit, `fleet-agent@NAME`, holding its own tmux server, so it keeps
running when the browser, ssh, fleetd or the hub goes away, and one agent failing doesn't touch the
others. Open it from the tab to work in it; closing the page only detaches.

- An agent that exits stays on screen with its exit code until you restart or stop it.
- Start, and a reboot if "Start again after a reboot" is on, resume where it left off: Claude Code
  and Pi reopen the agent's own conversation.
- When memory runs out, the kernel stops an agent before fleetd or sshd.
- With Remote control on, a Claude Code agent whose Remote Control gave up (it stops retrying after
  about 30 minutes offline) is reconnected once the network is back: fleetd types `/remote-control`
  into it, but only while it's idle and nothing is typed at its prompt.
- Without linger (above), agents stop when you log out of that machine.
- Its files are in `~/.local/state/fleet/agents/`. Without Fleet, `ssh` there and run
  `tmux -S ~/.local/state/fleet/agents/NAME.sock attach`.

Other tmux sessions on each machine are listed below the agents; Fleet can open them but leaves them alone.

Idle agents (no output and no typing for 30 minutes, set in Settings → Agents) are put to sleep to
free their memory and wake when opened. Only agents that can resume their conversation sleep; pin
one to keep it awake.

## Files

The Files tab (admins only) browses every device's files, and each agent card opens its folder there:
preview images, video, audio, PDFs, Markdown, CSV and text, edit text files, download a file or a folder
as a zip, upload, and make, rename or delete folders. Every change and download goes in the audit log.

Nothing extra runs on the devices: each action is a short standard-library Python script over the
ssh connection Fleet already uses. Uploads go in 32 MB pieces, so a tunnel's limit on request size
doesn't limit the file. A dropped connection is retried, and uploading the same file again within 3
days continues it.

### Share links

Share a file or folder with someone who has no Fleet account: Share, on a file or folder, makes a
link and a password (yours, or one Fleet makes), working for 1 day (or 7 or 30), optionally for a number
of downloads. Or, with No password, a link anyone who has it can use: its code is 32 characters
instead of 10, so it can only be copied, not guessed, and it always ends: within 7 days and after
10 downloads, or fewer if you choose (at most 100). Fleet copies it to the hub when you share it (a folder as a zip), so the link keeps
working while that device is off and later changes aren't shared. Settings → Shares lists your links
with their downloads, and turns one off.

The links are served by a second container, `fleet-share`, at its own address, because fleet-web's
address usually sits behind a login (Cloudflare Access or similar) that the person you share with
can't pass. fleet-share gets the shared copies read-only and nothing else of Fleet's: no fleetd
socket, no database, no sign-in. It only shows the password page and sends the file, and stops a link
taking passwords for an hour after 10 wrong ones. To turn it on:

```sh
./install.sh --hub --share-origin https://share.example.com
```

and point that hostname at `http://fleet-share:8080` on the same Docker network, with no login in
front of it. Without `--share-origin`, there's no Share button.

## Projects and the brain

The brain is one database of small linked notes shared by every project: decisions and what they
ruled out, your requirements, tech, components, problems and fixes, conventions, todos, milestones,
and rules for every agent. Fleet writes it from Claude Code and Pi agents' conversations whenever
one goes quiet, and every 2 hours while one stays busy, filing each note under the projects it
concerns (one, several or none). Agents never write it; they read it.

- A project is a folder on one machine. An agent's home project is the one whose folder holds its
  own, unless you pick another (or none) on its Edit page; it reads that project's part first.
  Agents in no project still feed the brain.
- Rules for every agent (Projects tab) are read by every agent at the start of a task. Fleet adds
  one when you tell an agent something applies everywhere; you can add, edit or remove them.
- Creating a project adds a short section to the folder's `AGENTS.md` saying how to read the brain,
  and `@AGENTS.md` to `CLAUDE.md` so Claude Code reads it too. Nothing else in those files changes.
- A project can be private (when you create it, or from its page). Only agents in it can read it, and
  they can still read every public project. Agents prove who they are with a token Fleet gives them when
  they start; existing agents get theirs at their next restart. Among Fleet's users only admins see private
  projects. This keeps agents out through the brain, but it isn't a wall: agents run as the same OS user, so
  one that goes looking can still read the database file or another agent's files on the same machine.
- Agents read it with `curl` through `~/.local/state/fleet/brain.sock`: `/me/$FLEET_AGENT` (the rules
  and their project), `/search?q=`, `/n/KIND/SLUG?depth=`, `/path?from=&to=`. On the hub fleetd serves
  that socket; every other device gets the same path forwarded over ssh, so nothing is copied.
- The writer runs `claude -p` on the hub with the Claude subscription signed in there (no API key),
  or with an Anthropic or OpenAI-compatible key: Settings → Brain.
- It's stored on the hub in `~/.local/share/fleet/brain.sqlite3`, and written out as markdown in
  `~/.local/share/fleet/brain/` for Obsidian.
- The Projects tab has search, the rules, each project's notes, todos and milestones with a graph,
  a page per note (editable), and a graph of all projects joined by what they share.

## Commands for your agents

`/fleet-push` files the current session into the brain now, and `/fleet-pull` picks a project back up
from it. Install them for each coding agent you use, on each machine. Rerun the same line to update.

Claude Code ([script](skills/install-claude.sh)):

```sh
curl -fsSL https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/skills/install-claude.sh | sh
```

pi ([script](skills/install-pi.sh)):

```sh
curl -fsSL https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/skills/install-pi.sh | sh
```

opencode ([script](skills/install-opencode.sh)), `/fleet-pull` only for now:

```sh
curl -fsSL https://raw.githubusercontent.com/kahngjoonkoh/fleet/main/skills/install-opencode.sh | sh
```

## License

GNU AGPL v3 (`LICENSE`). If you run a modified version for others over a network, you must offer them its source. Keep `NOTICE` and the "Based on Fleet" credit it asks for (an additional term under AGPL section 7(b)).
