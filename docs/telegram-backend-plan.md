# Plan: approving root requests from a phone (`telegram` backend + `agent-sudo-rootd`)

Status: phases 1 to 3 and 5 done; phase 4 live checks partly done
(2026-12-04). Open: phase 3's clean-VM check, phase 4's Antigravity and
escalated Codex runs, and the optional "both" mode of phase 5.

## Problem

agent-sudo asks for approval on the desktop: zenity for sudo, or the polkit
prompt for pkexec and run0. That fails, or asks the wrong place, when the user
is not at the screen:

- an agent driven remotely while the session runs on this machine (Claude
  Code over Remote Control, an agent reached over ssh, Antigravity left
  running);
- a chat-driven agent such as nanobot, whose gateway runs as a systemd user
  unit with `NoNewPrivileges=yes`, so sudo and pkexec cannot work there at all.

Today the first case shows a dialog on an empty screen and times out (77). The
second case exits 69.

## Goal

Keep `agent-sudo --reason ... -- cmd` the same for every agent. Add a backend
that sends the request to the user's phone (Telegram), shows the same details
as the desktop dialog, and runs the command as root once the user approves.
As with the other backends, agent-sudo authenticates and logs; it decides no
policy.

Out of scope: agents running on someone else's machines (cloud sessions). They
cannot reach a local socket.

## Design

```
agent ─▶ agent-sudo (client, user) ─unix socket─▶ agent-sudo-rootd (root, system service)
                                                     ├─▶ Telegram bot ▶ phone: request + [Approve] [Deny]
                                                     │                        (+ TOTP code reply)
                                                     └─▶ runs the command as root, stdout/stderr straight
                                                         to the client's fds, logs to a root-owned log
```

### Why a root daemon

- Under `no_new_privs`, setuid sudo and pkexec cannot raise privileges. A unix
  socket to a process that already has them still works.
- A process running as the same user cannot be trusted to check the approval:
  any other process of that user could read or forge it. So the check (bot
  token, TOTP secret, pending requests) has to live in a root-owned process
  and root-owned files.
- The user's sudo password is never typed into Telegram (messages are stored
  on Telegram's servers). The phone factor replaces it.

### Daemon: `agent-sudo-rootd`

- Python 3 standard library only (`socket`, `urllib`, `json`, `hmac`), one
  file, installed as a **root-owned copy** in `/usr/local/libexec/`. Never a
  symlink into the user's clone: root would run code the user (and any agent)
  can edit.
- Started by socket activation (`agent-sudo-rootd.socket`, path
  `/run/agent-sudo-rootd.sock`). It polls Telegram only while requests are
  pending and exits after a short idle period.
- Accepts only the uids listed in its config, checked with `SO_PEERCRED`.
- Config and secrets in `/etc/agent-sudo-rootd/config`, root 0600: bot token,
  the allowed Telegram user id, the TOTP secret, timeouts, allowed uids.
- Its own bot, separate from any other bot on the machine. Telegram delivers
  each bot's updates to one poller only, so sharing a bot with a chat agent
  is not possible anyway.

### Protocol (client ↔ daemon)

One JSON request per connection, plus file descriptors:

- request: `argv`, `cwd`, `reason`, `agent` (claimed), captured `stdin`
  (base64, the same 10 s capture agent-sudo already does), `timeout`;
- the client's stdout and stderr fds passed with `SCM_RIGHTS`, so the
  command's output reaches the agent directly, as with sudo;
- replies: `pending` → `approved` | `denied` | `expired` → `exit <code>`.

The daemon also derives the agent from the peer pid's process ancestry (the
same detection as the client) and shows both names when they differ. Both are
labels only, since anything running as the user can fake them.

### Approval on the phone

1. The bot sends: agent (claimed / detected), reason (marked unverified),
   cwd, exact command, stdin (in full when short, otherwise as an attached
   file with its hash), request id, expiry. Buttons: **Approve** / **Deny**.
2. Each button press is checked: it must come from the allowed Telegram user
   id, carry a one-use random nonce bound to the request, and arrive before
   the request expires.
3. With TOTP on (the default): after Approve, the bot asks for the 6-digit
   code as a reply. The daemon checks it (RFC 6238, ±1 step, a step is never
   accepted twice) and then tries to delete that message.
4. The message is then edited to show the outcome: denied, expired,
   cancelled, or ran (exit code and duration). **Command output never goes to
   Telegram.**

Why TOTP by default: a tap only proves someone has the unlocked phone, so a
lost Telegram account would mean root one tap away. The code is checked by
the daemon and never passes through the agent, its model, or the client.

### Execution

- The daemon forks, sets the requested cwd and a reset environment
  (`PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`,
  `LANG`, `HOME=/root`), writes the captured stdin into a pipe, and execs
  argv with the passed stdout and stderr.
- If the client disconnects before approval, the request is cancelled and the
  phone message updated. Once the command has started it runs to the end, and
  its exit code is logged.
- At most a few pending requests at once (default 3); more are refused with 69.

### Logging

- Root-owned `/var/log/agent-sudo-rootd.log`, in the same TSV format as the
  client log, plus peer uid/pid, detected agent and approval method. Agents
  cannot edit it, unlike the user's `log.tsv`.
- The client still writes its usual `log.tsv` line with `backend=telegram`.

### Client: `telegram` backend in `agent-sudo`

- `backend = telegram` (config or `AGENT_SUDO_BACKEND`). Works under
  `no_new_privs`, since a socket connect is enough.
- Under `confirm = auth` as well, every telegram request is reviewed, the
  same as with pkexec and run0. There is no remembered login to reuse.
- Exit codes are unchanged: 77 for denied, expired or cancelled; 69 when the
  daemon is not installed or not reachable, or too many requests are pending;
  otherwise the command's own code.
- `--timeout` (default 300 s for this backend) must fit the calling agent's
  tool timeout. Claude Code's Bash tool times out after 2 min by default and
  10 min at most, so the skill should tell agents to set their tool timeout or
  expect 77.
- `auto` does not pick telegram while the desktop is in use. Phase 5 adds an
  "away" rule.

### Setup

`agent-sudo-rootd setup` (run with sudo, interactive):

1. ask for the bot token (from BotFather);
2. ask the user to send `/start` to the bot, then record that user id;
3. generate the TOTP secret and print an `otpauth://` URI (as a QR code with
   `qrencode` when installed);
4. write the config, install the units, and enable the socket.

`install.sh --rootd` copies the daemon and units (root-owned) and runs setup.
Uninstall removes the units, the copy and `/etc/agent-sudo-rootd/`.

## Phases

| # | Work | Done when |
|---|---|---|
| 0 | Decisions: TOTP default on; output never sent to Telegram; command keeps running after the client disconnects; max pending; default timeout | written in this file |
| 1 | Daemon core: socket, `SO_PEERCRED`, fd passing, exec, root log, TOTP, fake Telegram server for tests (`api_base` config); test mode runs as the current user | hermetic tests pass in CI, never as root |
| 2 | Client backend `telegram` in `scripts/agent-sudo` + dry-run + tests in `tests/run.sh` against a fake daemon socket | existing tests still pass, new cases cover 0/69/77, stdin and output |
| 3 | `setup`, units, `install.sh --rootd`, README sections (Backends, Security model, Install, and the file-ownership rule below) | install, setup and uninstall on a clean VM |
| 4 | Live checks on the real desktop: Claude Code over Remote Control, ssh, Antigravity, Codex (sandboxed and escalated), a `no_new_privs` systemd user service | each result recorded below |
| 5 | `auto` picks telegram when the user is away: session `LockedHint` via `loginctl`, or idle time; optional "both" mode (desktop dialog and phone, first answer wins) | tests + live check |
| 6 | Release (minor version bump), release notes | tag pushed (maintainer's step) |

## Integrations outside this repository

- **nanobot** (private broker repository): a `root_request(argv, reason)` broker
  tool that calls `agent-sudo --backend telegram --agent nanobot`. The broker's
  MCP tool timeout is 660 s, so a blocking call within the default 300 s fits.
  The agent's own bwrap sandbox never needs agent-sudo.
- **Codex**: its sandbox blocks the system bus and most of the filesystem.
  Whether it also blocks a connect to `/run/agent-sudo-rootd.sock` is checked
  in phase 4. If it does, the documented path stays "request escalation".

## Phase 3 notes

- `agent-sudo-rootd setup` (root): asks for the bot token (hidden when typed
  in a terminal), checks it with `getMe`, waits for `/start` from the phone
  and asks the user to confirm the sender, takes the requesting uid from
  `SUDO_UID` (or `--uid`), generates a 160-bit TOTP secret, prints the
  `otpauth://` URI (and a QR code with `qrencode`), and writes the config only
  after one correct code. `--no-totp` turns TOTP off. An existing config is
  only replaced with `--force`. When done it sends a confirmation to the
  phone.
- `agent-sudo-rootd check [--send-test]` validates the config and reaches the
  bot.
- Units: `agent-sudo-rootd.socket` (`/run/agent-sudo-rootd.sock`, mode 0666;
  access is checked per peer) and `agent-sudo-rootd.service`
  (`/usr/bin/python3 -I`, `KillMode=process` so stopping or upgrading the
  daemon doesn't kill an approved command still running, no sandboxing because
  approved commands need full root). Both pass `systemd-analyze verify`.
- `sudo ./install.sh --rootd` hands over to `rootd/install-rootd.sh`: root-owned
  copies (never links into the clone), daemon-reload, setup if there is no
  config, `check`, enable the socket, `try-restart` the service so an upgrade
  takes effect. `--uninstall-rootd [--purge]` removes it; the log is always
  kept. `--root DIR` stages into a directory for tests. As root it never runs
  git in the user's clone, because a user's git config can run commands.
- Tests: 41 in `tests/rootd.py` (setup with and without TOTP, wrong code,
  unconfirmed sender, missing `/start`, bad token, existing config, staged
  install and purge, needs root, units verify). Python 3.9 and 3.14.

## Phase 5 notes

- `auto` picks `telegram` when agent-sudo-rootd is reachable (its socket
  exists and the client is installed) and the user seems away. In order:
  no graphical session; `no_new_privs` with no run0 or no system bus (until
  now that was exit 69); the graphical session's `LockedHint` from
  `loginctl show-user $UID -p Display` then `show-session`; idle time from
  `org.gnome.Mutter.IdleMonitor.GetIdletime` at or past `away_idle` (default
  300 s, `0` turns it off). Each probe has a 2 s timeout, and no probe
  needs root or calls sudo. agent-sudo says on stderr why it asks the phone.
- `away = desktop` turns the automatic choice off; an explicit backend always
  wins.
- While the user is away, a fresh sudo login is not used: the request goes to
  the phone even if sudo would have run it without a prompt. Being away is
  exactly when silent root is least wanted, and agent-sudo never probes sudo
  to find out.
- The skill now asks for a 6-minute tool timeout on every call, since an
  agent can't know in advance where the request will go.
- Not done: the optional "both" mode (desktop dialog and phone at once, first
  answer wins). With sudo, the dialog is sudo's askpass, so running a race
  would need its own process supervision. Revisit if the away rules turn out
  to guess wrong in practice.
- Tests: 13 cases in `tests/run.sh` with fake `loginctl` and `gdbus`, plus a
  bound, non-listening socket standing in for the daemon. `run.sh` now always
  points `AGENT_SUDO_ROOTD_SOCKET` at a missing path, so an installed daemon
  on the test machine is never reached.

## File ownership (all backends)

Approved commands run as root with umask 022: from `agent-sudo` through
sudo, pkexec or run0, and from `agent-sudo-rootd` too. Every file they
create is `root:root` 0644, so in the user's own folders the user can no
longer edit it without root.

- Skill (done in phase 2): agents write files in the user's own folders with
  their normal tools, never through `agent-sudo`. When root is genuinely
  needed to place a file that should stay the user's, the ownership change
  goes in the same approved command, so it shows in the approval:
  `install -o NAME -g NAME -m 644 SRC DEST`, or `chown NAME:NAME …` in the
  same `sh -c` script, with the user's name written out (`$USER` is `root`
  inside the command).
- README (done in phase 3): the same rule, in the Security model section.
- Rejected: a "run as the requesting user" mode. It gives no root, which is
  the only reason to call agent-sudo; the agent's own tools already run as
  that user.

## Open questions

- Could the Telegram polling run as an unprivileged helper, leaving root
  only for the executor? That would mean less root code facing the network,
  but whoever runs the helper can approve, so its uid would need protecting
  as much as root. Revisit after phase 1.
- Other transports (ntfy, Matrix, Signal) behind the same daemon interface?
  Not before the Telegram path is proven.

## Phase 1 notes

- One file, two subcommands: `serve` (the daemon) and `request` (a Python
  client, because passing file descriptors needs `SCM_RIGHTS`, which Bash
  can't do). Phase 2 calls `request` from the `telegram` backend.
- Under root, `serve` refuses to start unless its own file and directory are
  owned by root and not writable by group or others, and the config is root
  0600.
- `--allow-non-root` exists for tests only. It runs commands as the current
  user and accepts a config file owned by that user.
- Log record: time, claimed agent, outcome (`approved`, `denied`, `expired`,
  `cancelled`, `refused`), exit code, cwd, reason, command, `rootd-telegram`,
  peer uid, peer pid, detected agent, approval (`tap`, `tap+totp`,
  `wrong code`).
- Tests (25, about 45 s, Python 3.9 to 3.14): tap and TOTP approval, deny,
  expiry, client disconnect, wrong user, wrong nonce, code replay, three wrong
  codes, stdin inline, as an attachment and binary, exit codes (signal, missing
  command), uid not allowed, too many pending, Telegram unreachable, daemon
  absent, private config, RFC 6238 vectors. One test checks that command
  output never reaches the fake Telegram API.

## Phase 2 notes

- The client moved out of the daemon into
  `plugin/skills/agent-sudo/scripts/agent-sudo-rootd-client`, next to
  `agent-sudo`, so skill and plugin installs ship it. The daemon file now only
  has `serve`.
- `AGENT_SUDO_BACKEND=telegram` (or `backend = telegram`) skips the display
  and `no_new_privs` checks. `auto` never picks it yet (phase 5).
- The socket path is `/run/agent-sudo-rootd.sock`, or
  `AGENT_SUDO_ROOTD_SOCKET`. Pointing it at another daemon gains nothing: the
  command would run with that daemon's rights.
- The client runs as a child of `agent-sudo`. A TERM, INT or HUP to
  `agent-sudo` kills the client, and the daemon then cancels the pending
  request.
- New outcomes in the user's `log.tsv`: `approved`, `denied`, `expired`,
  `cancelled`, `interrupted` (signal), `rootd-unavailable`, and `rootd-lost`
  (the daemon went away mid-request). Backend column: `telegram`.
- Tests: the plan put these in `tests/run.sh`, but they live in
  `tests/rootd.py` (class `AgentSudoBackend`), which already has the fake
  Telegram API and a real daemon. They cover approve without a display, the
  5-minute default and an explicit timeout, deny, heredoc stdin, a signal
  cancelling the request, running under `setpriv --no-new-privs`, the daemon
  absent, and a dry run never contacting the daemon.
- The skill tells agents to give the call a tool timeout of at least 6
  minutes when it waits on the phone.

## Live check results

First real install on the maintainer's desktop on 2026-12-04 (Ubuntu, systemd
259, Python 3.14): `sudo ./install.sh --rootd`, a new bot with group joins
disabled, TOTP in Google Authenticator. The copy matches the repo, root-owned
0755; `/etc/agent-sudo-rootd` is 0700, so a user can't even list it; the
socket is enabled and the service starts on demand.

| Agent / setting | Result |
|---|---|
| Claude Code, local desktop session, `AGENT_SUDO_BACKEND=telegram` | OK: request 5049b828, Approve + TOTP, `id -u` printed `0`, exit 0; `log.tsv` row `approved 0 … telegram`; root log created 0600 |
| Claude Code over Remote Control | not run separately: the session runs on the desktop with the same environment as the row above, so with an explicit `telegram` backend nothing differs. What Remote Control does need is the backend picked without the user setting it (phase 5) |
| ssh session | not run: no sshd on this desktop. Covered in part by the hermetic test without a display |
| Antigravity | to do: needs an interactive session (headless `agy -p` denies every tool) |
| Codex, sandboxed | blocked as expected: inside `codex sandbox` (`NoNewPrivs 1`), `connect()` to the socket fails with EPERM, also with `sandbox_workspace_write.network_access=true`. Codex must escalate the `agent-sudo` call, as the skill already says. Escalated run: to do |
| `NoNewPrivileges` systemd user service (`systemd-run --user -p NoNewPrivileges=yes`, standing in for the nanobot gateway) | OK: `NoNewPrivs 1` in the service, request 82de5a83 approved with TOTP, `id -u` printed `0`, exit 0. The nanobot broker tool itself is still to do (broker repository) |
