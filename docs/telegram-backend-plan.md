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
                                                     └─▶ runs the command as root, relays its stdout/stderr
                                                         to the client, logs to a root-owned log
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

One length-prefixed JSON request per connection, which must arrive whole
within 10 s; after it the client sends nothing (any further byte cancels):

- request: `argv`, `cwd`, `reason`, `agent` (claimed), captured `stdin`
  (base64, the same 10 s capture agent-sudo already does), `timeout`;
- replies, one JSON line each: `pending` → `approved` | `denied` | `expired`
  | `cancelled`, then `out` chunks (`fd` 1 or 2, base64 data) → `exit <code>`.

File descriptors were passed with `SCM_RIGHTS` until the Codex review: a
client could hand root a socket or device as stdout, which the approval never
showed. The daemon now owns the pipes and relays the output.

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

- The daemon opens the requested cwd when the request arrives and shows the
  resolved path; the command runs in that very directory (`/proc/self/fd/N`),
  whatever happens to the path meanwhile. It sets a reset environment
  (`PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`,
  `LANG`, `HOME=/root`), writes the captured stdin into a pipe, and relays
  stdout and stderr to the client.
- If the client disconnects before approval, or before an approved command
  starts, the request is cancelled and the phone message updated. Once the
  command has started it runs to the end even if the client leaves (the
  daemon keeps draining its output), and its exit code is logged.
- At most a few pending requests at once (default 3); more are refused with 69.

### Logging

- Root-owned `/var/log/agent-sudo-rootd.log`, in the same TSV format as the
  client log, plus peer uid/pid, detected agent, approval method, request id
  and stdin sha256. A `started` record is written before an approved command
  runs (if it can't be written, nothing runs) and keeps every field whole;
  other records cap each field at 2000 characters, and refusals are logged at
  most once per 10 s per uid. Agents cannot edit it, unlike the user's
  `log.tsv`. logrotate rotates it.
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
2. print a fresh challenge as a `t.me/<bot>?start=CODE` link; only a
   private `/start CODE` message counts, so an older or foreign `/start` can't
   be picked; record that sender's user id after the user confirms it;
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
| Antigravity | headless `agy -p` denies every tool; see the run with `--dangerously-skip-permissions` below |
| Codex, sandboxed | blocked as expected: inside `codex sandbox` (`NoNewPrivs 1`), `connect()` to the socket fails with EPERM, also with `sandbox_workspace_write.network_access=true`. Codex must escalate the `agent-sudo` call, as the skill already says. Escalated run: see below |
| `NoNewPrivileges` systemd user service (`systemd-run --user -p NoNewPrivileges=yes`, standing in for the nanobot gateway) | OK: `NoNewPrivs 1` in the service, request 82de5a83 approved with TOTP, `id -u` printed `0`, exit 0. The nanobot broker tool itself is still to do (broker repository) |
| nanobot broker `root_request` (from Telegram) | OK: approved with TOTP, `id -u` → `0` |
| After the review fixes (efc6217, a310f2f reinstalled): Claude Code, `AGENT_SUDO_BACKEND=telegram` | OK: request 8384416e; output relayed over the socket byte for byte (a CR in stdin arrived as `^M`); outcome file `approved` |
| Pi 1.8.0, `pi -p`, default `auto`, screen locked | OK: `auto` printed "seems away from the desktop (screen locked)", request 123dab49 approved with TOTP, Pi got `0`, exit 0, `log.tsv` row `Pi approved 0 telegram` |
| Codex 0.174.0, `codex exec` with its default sandbox | as the skill says: Codex asked for escalation before running `agent-sudo`; `codex exec` can't grant it ("approval request failed"), so nothing reached the phone. An escalated run needs an interactive Codex session the user approves |
| Codex 0.174.0, `codex exec -s danger-full-access` (standing in for an escalated call), default `auto`, screen locked | OK: Codex read the skill, ran `timeout 10m agent-sudo --reason … -- id -u` (it honoured the long tool timeout), `auto` picked the phone (screen locked), request b532c571 approved with TOTP in 18 s, Codex got `0`, exit 0, `log.tsv` row `Codex approved 0 telegram` |
| Antigravity CLI 1.5.24, `agy --dangerously-skip-permissions -p`, default `auto`, screen locked | OK: request bc1e4e2e approved with TOTP, `id -u` → `0`, exit 0, `log.tsv` row `Antigravity CLI approved 0 telegram`. agy ran the call as a background task and waited for it, against the skill's "don't background it"; harmless here since it waited, but worth watching |

## Codex review fixes (2026-12-04)

A Codex review of phases 1-5 found 23 issues; all are fixed, with tests:

- **Approval integrity.** A code counts only as a reply to its own request's
  message or code prompt (no guessing when one request waits). Button taps
  must come from the original message in the private chat, so a forwarded
  copy does nothing. Every final state is set in one place under one lock;
  an approval that lands after the deadline or after the client left counts
  as expired or cancelled, and the client is checked again just before the
  command starts.
- **What the phone shows is what runs.** Untrusted fields are set apart with
  Telegram entities (no parse mode), hidden and layout-changing characters
  are shown as `⟦U+XXXX⟧` (bash `$'...'` in argv), stdin that isn't plain
  short text is attached with its exact bytes, and an over-long request is
  cut with marks and attached in full. The directory is pinned at arrival.
  Reason, agent and argv have size limits.
- **No client file descriptors in root.** Output is relayed over the socket.
- **Root-side paths.** Config, state and log are opened without following
  links and checked (`fstat`); the state dir must be private; temp files are
  exclusive; the installer and `self_check` verify every directory up to `/`;
  `--allow-non-root` never relaxes config ownership for euid 0; a live socket
  is never unlinked, and an activation fd must be a listening unix socket.
- **Replay state fails closed.** A damaged state file stops the daemon; a code
  whose use can't be saved denies the request.
- **DoS.** Peer uid is checked before a thread is spent; at most
  `max_connections` (16) connections at once; a request must arrive within
  10 s in total; accept survives fd exhaustion.
- **Setup.** A fresh `/start CODE` challenge; the TOTP URI goes to `qrencode`
  on stdin, not argv; the config is written through an exclusive temp file.
- **Callers.** `AGENT_SUDO_OUTCOME_FILE` gives programs the outcome word apart
  from the exit code (an approved command may exit 77). The nanobot broker
  maps outcomes, keeps output bounded and decodes it leniently, and on its
  own timeout sends SIGTERM and reports an approved command as possibly
  still running (`interrupted-running`).
- **Leftover output** (after the review, Pat's choice): output pipes still
  held 1 s after the command exits, or held by a running command when the
  daemon stops, go to a detached `drain` process (the daemon's own file,
  `pass_fds`, own session; KillMode=process keeps it across restarts). It
  copies them to `background-<rid>.log` in `background_dir` (0700, file
  0600 `O_EXCL|O_NOFOLLOW`), keeps `background_cap` bytes (4 MiB), reads and
  drops the rest, and exits at EOF; an empty file is removed. The client
  gets one stderr line, the log a `background-output` record.
- Not changed: refusing to run code from user-writable folders is policy, not
  authentication; the README says so. When away detection can't tell, `auto`
  assumes the desktop, as documented.

## Final review fixes (2026-12-04)

A second Codex review of the fixes above. Changed:

- **Errors after launch** never read as "not run". "approved" reaches the
  client before the "started" record, which is fsynced before root acts; if
  that record can't be written, nothing runs (`"ran": false`). After the
  command, a failed completion record only adds a note to the phone's "Ran"
  edit; the client still gets the real exit code. An `error` after the start
  without `"ran": false` is reported as `lost` (result unknown, don't rerun).
- **Relay**: no feeder thread; stdin is written non-blocking from the
  selector loop. Output already queued when the command exits is relayed
  (up to 2 s / 16 MiB) before the leftovers go to the drainer. A failed
  reply shuts the connection down.
- **Protocol**: requests carry `"protocol": 2`; an older client, which still
  expected passed fds, is refused with 69 and told to update.
- **Escaping**: variation selectors (U+FE00–FE0F, U+E0100–E01EF) and `⟦`
  itself are escaped, so a written-out `⟦U+200B⟧` can't pass for an escape.
  The stdin preview is built from its first 2000 characters only; the
  request file renders at most 64 KiB of stdin (the exact bytes are attached).
- **State and files**: one daemon per `state_dir` (flock on `state_dir/lock`);
  config, state and log are opened `O_NONBLOCK` (a FIFO can't hang the
  daemon); log lines are written in full. A socket bound by a daemon that
  then fails to start is removed.
- **Background logs**: the drainer counts bytes actually written and notes a
  cap only when something was dropped; `background_cap` must be ≥ 1. The
  daemon deletes `background-*.log` older than 90 days at each hand-off;
  the logrotate stanza is gone (it could unlink a file still being written).
- **nanobot broker** (separate repo): agent-sudo runs in its own session and
  the group is killed if SIGTERM doesn't stop it; stdin is fed from a thread,
  the deadline counts from spawn, and output collected so far is returned
  even if a reader is still blocked. No outcome means "may have run".
  `rotate-telegram-token` sends tokens only to Telegram or localhost, writes
  the symlink's target with mode 0600, and removes its temp file on failure.
- Not changed: code in user-writable folders (policy, documented); an option
  to turn TOTP off (setup can, deliberately); a code replied to the request
  message itself (it is that request's message); `auto` assuming the desktop
  when away checks are inconclusive; anything that needs root or the same uid
  as the daemon to tamper with (outcome file, state dir, standalone socket).
