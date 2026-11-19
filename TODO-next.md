# ytm: remaining work (state at 2026-11-19)

Done and pushed (commit cf22403, installed identical on server, laptop, PC; backups ytm.py.bak-config): config CLI (ytm config / ai / sync, one config path per OS, Windows legacy merge), device switcher sorting and highlight, queue follow (next song on top, `.`/Home), `a` ask in the viewer (P play all, A add all). 189 tests pass (python3 -m unittest discover tests, about 100 s).

Not done, in order:

1. Crossfade setting (`crossfade` key in CONFIG_KEYS, seconds, 0 = off, default off; help + README + view toggle optional).
   Plan: a second mpv (own socket/pipe, ao from YTM_AO) preloads the next track paused at T-N-8 s; at T-N unpause, equal-power fade (main volume * cos(pi/2 x), deck volume * sin(pi/2 x)); main then loads the next track with start=N and the deck mutes once main is aligned. Overrides for the single "now playing" at the midpoint must go through one helper used by write_state, MPRIS Metadata/Position, build_snapshot. No blend on manual skip, seek, pause (cut or 0.3 s fade). ipc() and _pipe_ipc() need an address parameter. Tests: curve math, should_blend decisions, a silent real-mpv test with two local wav files; run on the PC too.
2. Jam (see the original brief). Nothing is committed. Design decided:
   - New stdlib modules ytm_jam.py (hub logic, clock offset NTP style against the hub, drift controller 150 ms / 1 s / seek, minimal WebSocket client, relay transport) and ytm_qr.py (pure Python QR encoder). install.sh and install.ps1 must copy them; update the file lists.
   - Hub ops (same JSON for the local sync service over HTTP long-poll `/v1/jam/...` and for the relay over WebSocket): hello/request, accept, decline, kick, lock, end, publish state (vid, pos, hub-time t, state, qv, queue with `by`), add, vote (needed = min(members, floor(members*vote/100)+1), host not counted), search/results (relay only), ping/pong.
   - Daemon: CLI writes RUN/jam-want.json, a daemon task applies it and writes jam-status.json; follower saves its queue to restore on `ytm jam leave`; yield watcher must skip while in a jam; viewer: J key, JAM badge, members in the devices panel, accept/decline prompt; phone page /m jam view; one-line stderr notice for pending requests.
   - Config keys already registered: jam.relay, jam.vote, jam.latency.
   - Measure sync error between two machines (median and p95) with silent playback (YTM_AO=null) against a separate sync instance (other port, temp dir, own token).
3. jam-relay/ is BUILT (helper finished after the first report): Worker, SQLite Room and Limiter Durable Objects, guest page, wrangler.toml with placeholders, wrangler 4.165.0 as a devDependency, 36 passing tests (`cd jam-relay && npm test`, about 55 s, starts its own `wrangler dev --local`). Hibernation checked locally. Unverified: the guest page in a real browser (YouTube IFrame, drift correction, mobile layout), anything on real Cloudflare. Remaining: the Python side (hub, relay WebSocket client, host/guest flows, QR) and the README deploy section with the free-tier conclusion. Do NOT deploy or log in to Cloudflare.
4. Dated entry in ~/ops/CHANGELOG.md for the config/viewer work (not written yet).
5. Rules: no Claude attribution anywhere, no em or en dashes or emojis, secret scan staged files, never touch his real playback or sync instance in tests, install copies must match the repo (server ~/.local/share/ytm, laptop via ssh, PC %LOCALAPPDATA%\ytm via winpc push), back up with .bak-jam.

## State (2026-11-19, after the Jam round)
Committed: 7b5c044 Jam (ytm_jam.py hub, /v1/jam routes, daemon jam loop, `ytm jam ...`, viewer J box, tests/test_jam.py),
2da03c8 viewer 0 resets art brightness (help box shows the level), f2353a2 docs/TUTORIAL.md (linked from README),
c5424ea install lists include ytm_jam.py. Full suite: 212 tests OK (`python3 -m unittest discover tests`).
Installed (identical hashes): server (ytm-sync restarted), laptop (files only; its player was stopped), PC (files only; its player was playing).
Backups *.bak-jam on all three. Changelog entry written in ~/ops/CHANGELOG.md.

Jam still open:
- Not tested on a second real device, and the daemon jam loop is not tested with real mpv. Measure sync error (median, p95) with silent playback (YTM_AO=null) on a private sync instance.
- Restart the laptop and PC daemons while idle so they run the jam loop (the old daemons do not have it).
- `ytm next` on a member does not become a vote yet (only `ytm jam skip`). Viewer `n` on a member is a local skip and will desync it.
- Accept or decline prompt in the viewer (now CLI only: ytm jam accept|decline); JAM badge and members in the devices panel; phone page jam view; one-line stderr notice is only in the daemon log.
- Cloudflare relay (jam-relay/) is not wired to Python yet (no WebSocket client). Nothing deployed; do not deploy without Jaron's go.

Crossfade: not started (plan above in this file, section 1).

## Update (2026-11-19, later): Jam panel done, relay NOT started
- 900f221: `J` in ytm view opens the Jam panel from any panel (state at top, pending Y/N, open jams with Up/Down + Enter, S start, L leave, E end, R refresh, Esc/J close). Queue J no longer moves down; Shift+Down does. Tests: 215 OK (system python; 2 pyte tests skip there), and the 2 pyte tests pass in a scratch venv with pyte (`/tmp/pytevenv`, not in the repo).
- Installs are now STALE for ytm.py: server, laptop and PC have 7b5c044-era code (no panel). Reinstall the three copies when next touching installs (server also restarts ytm-sync only if ytm_sync.py changed).
- Relay for public guests (jam-relay, ytm_qr.py, guest flows, README deploy steps, tutorial "join from a friend's link"): NOT started. Needs: Python WebSocket client, host/guest flows tested against `wrangler dev --local`, guest page with no login, AI requests on the host returning suggestions only, QR encoder, deploy section for Jaron to approve. Do NOT deploy or log in to Cloudflare; the real Cloudflare path is untested until he says go.

## Update (later): Jam hub settings done (00675f3); public guest relay and settings panel still open
Done and tested (29 Jam tests pass): hub `settings` (host only): add everyone|host|approval, insert end|next, ai host|guest,
search on|off, vote 0 to 100, lock. Approval queue with `approve` (on/off per member). Routes in ytm_sync.py: POST /v1/jam/settings, /v1/jam/approve.
Known gaps, do not claim them as working:
- insert "next" is recorded and applied by the hub only. The host daemon and the followers do not yet apply a middle insert: a follower
  would reload the queue (a short restart of that track). Fix in jam_host_step / jam_follow (apply inserts with loadfile + playlist-move).
- ai "guest" and the guest-side AI token are not implemented (the hub only stores the choice).
- The viewer has no settings panel yet (no wide/narrow layout, no keys). Plan: `T` in the Jam panel opens settings when the terminal is >= 100 columns;
  narrow terminals get the settings as a list inside the panel. Test with pyte at 120x30 and 70x30.
- Approval requests are visible only in the hub view (`asks`); the Jam panel does not show them yet.
Still NOT started: public guest relay (Python WebSocket client against `wrangler dev --local`, guest page without login, plain search,
AI suggestions from the host, ytm_qr.py, README deploy steps for Jaron to approve, tutorial "join from a friend's link").
Nothing deployed; no Cloudflare login. The installs on server, laptop and PC are older than 900f221 and 00675f3 (reinstall when touching installs).

## Update (latest): panel hosting, connection handling (cc3e563, 1ebd5e3); hub settings 00675f3
Done and tested (42 tests in test_view JamPanel/JamConnection + test_jam, all OK under /tmp/pytevenv with pyte; system python skips the pyte ones):
- Jam panel: not in a jam: "[S] Host a jam from this song (local or public)"; S then 1 = local, 2 = public (public refused: "Public jam: not built yet. Local jam works now.").
  Hosting: name, code, join line, members, pending Y/N, E stop hosting, R rename, O settings. Host settings screen (O) works before you start (values sent with the start).
- CLI: `ytm jam start [--local|--public]` (public refused the same way). Hub rename (host only).
- Connection: JamLink (ytm_jam.py): 10 s silence = drop, backoff 1 to 10 s, "reconnecting..." in the panel, toasts for drop and return and for leaving the jam, history in RUN/jam-status.json; `ytm jam status` prints it. Hub status view no longer consumes kick/end notes (the daemon's poll does).
Tested only by fakes: the drop test uses a local fake server that drops connections; the kicked/ended toast path is not covered by a test yet.
Known gaps (honest):
- insert "next" applied by the hub only (followers reload the queue when a middle insert arrives).
- The settings screen is a list inside the panel, not a side-by-side layout at wide sizes (tested at 70 and 120 columns for hosting, settings only at 70).
- Public jam and the relay client: NOT built. Relay steps in the README deploy section still to write. Nothing deployed, no Cloudflare login.
- Installs on server, laptop and PC are older than cc3e563 (reinstall when touching installs).
- Ctrl+C does not leave the viewer under the pty test harness (also true for the original viewer in that harness); q is the key that quits.

## Update: the not-in-a-jam line (232fede)
When not in a jam, the Jam panel's first line reads "Not in a jam. Press S to start one (host)," with "or pick a jam below and press Enter to join." on the second line (two lines so the narrow box shows all of it). Tested with pyte at 120 and 70 columns. The tutorial's Jam section already says S hosts.

## Installed (28bdb2c)
All three machines run 28bdb2c's files (hashes checked; install.sh on server and laptop, install.ps1 on the PC). Daemons restarted; ytm-sync restarted on the server. Doctor: ok on all three (server has no audio output, as before). Next time the PC player is idle, nothing else is needed.

## Public jam wording (latest)
The panel and CLI now say "Public jam: not built yet. Local jam works now." (the relay client and guest page are not built, and the relay is not deployed).

## Reinstall (HEAD 7730a61, hashes ytm.py 6a2f63dc, ytm_sync.py 4486b880, ytm_jam.py 0bfe10ca, ytm_external.py e8323c36)
Server: installed, daemon stopped (no playback). Laptop: installed, daemon restarted (was stopped), doctor ok.
PC: installed, daemon NOT restarted because it was playing; the PC song was paused during the run ("paused by remote: ytm view"),
source not confirmed. PC runs the old daemon until it is idle and restarted. Doctor on PC ok.

## Public Jam: NOT built in this round
Still to do, in order (each needs its own tests against `wrangler dev --local`, with a fake guest):
1. Python WebSocket client (stdlib, handshake, masked frames), ytm_relay.py. Host and guest flows.
2. Relay rules: only jam state (video ids, positions, queue, names); no sync tokens, no commands; the player accepts jam state from the relay and never runs anything from it; cap guests per jam; rate-limit joins; end idle jams.
3. Guest page (no login, listens in sync, plain search, AI requests answered by the host's machine as suggestions only).
4. ytm_qr.py (pure Python QR) for the join link.
5. README deploy steps for Jaron to approve (no deploy done, no Cloudflare login).
6. Tutorial section "join a jam from a friend's link".
Untested on real Cloudflare: everything in the relay.

## Jam fixes (b23c19f): NOT installed yet
- Drift: jam_follow raised NameError (expected_pos not qualified) and the jam loop died silently, so listeners never resynced. Fixed; the loop now logs unexpected errors and keeps going. Test: two fake clients (real hub + follower), 25 s ahead is seeked back to 87 s; 0.5 s ahead is nudged, not seeked.
- Accepted join: "Asked to join" message cleared when the member view arrives.
- Lock and add: separate lines ("Who may add: ...", "Lock: on/off") from the same settings.
- Layout: panel lines wrapped to the narrow box; pyte test at 120 columns, no "~" cut.
- Viewer shows the jam track, position and "in jam: <name>" when nothing plays here; the queue panel falls back to the jam queue.
Not verified on real devices. Daemons on laptop and PC still run the old code until reinstalled and restarted (the drift bug is in the daemon).

## Laptop jam test (HEAD, after b23c19f): audio starts, follow is NOT stable yet
Laptop installed at HEAD (ytm.py f49a1029...), daemon restarted, joined PC's jam JHCUTP (accepted on the PC). The laptop did play
"Pt. 8: Starry dream" from the jam position (0:09 vs PC 0:10 at first). Then the laptop daemon log showed:
- repeated playlist reloads (start/end reason=stop every ~2 s), so start_session runs on most polls;
- seeks every 2 s with the local position running ahead by 6 s per 2 s between seeks (not explained yet);
- a pause from the jam loop ("paused (unknown ...)") at 05:58:58, then the laptop sat paused.
Suspects, unverified: local queue ids never equal the hub queue in jam_follow (so start_session replaces every poll); and seeks
racing a reload. Next: log the local ids and hub ids side by side in jam_follow, and run the two-fake-client test with the real
playlist shape (a reload must not happen when the ids match).
Laptop left in the jam, paused, not leaving it so the state can be inspected.

## Public Jam: part 1 done (b09a9bf). Still open
Built and tested (8 tests, `python3 -m unittest tests.test_relay_client`, starts `wrangler dev --local` on its own port with its own state folder):
the Python relay client (ytm_relay.py: stdlib WebSocket, POST /api/rooms, HostLink, GuestLink). Host state goes out as video ids,
text, positions and queue only. A guest cannot end the room or change settings. Caps and limits are the Worker's (approval,
lock, max guests, join rate, per-guest rate limits, frame sizes).
Still NOT done, in this order:
1. Host bridge: the daemon's jam loop (or a small thread) publishes local playback and queue to the relay, and turns relay adds into
   local queue appends; relay searches are answered with the host's ytm search and sent back as results. Settings from the viewer
   (the Public choice) create the room and keep the secret in sync.json next to the sync token (same permissions, never printed again).
2. `ytm jam start --public` and the viewer's Public choice: show the join link (the relay's /r/<code> page) and a QR code.
   ytm_qr.py (pure Python QR encoder) is not written.
3. Guest page: the relay already serves a page (jam-relay/src/page.js, YouTube IFrame, drift code). Not yet checked in a real browser;
   the AI suggestion path (guest asks, host's machine answers, suggestions only) is not built.
4. Auto-end of idle jams is the Worker's existing alarm (JAM_IDLE_HOURS); check it in a test.
5. README deploy steps for Jaron's approval (not written). Tutorial section "join a jam from a friend's link" (not written).
Untested on real Cloudflare: all of it. No deploy, no Cloudflare login.

- Public jam part 3 (ebdf6ac): ytm_qr.py (pure Python QR, reference-checked) shows the join link QR in `ytm jam start --public` output and the Jam panel (key I). Next: part 4 (guest AI requests answered on the host through its gateway, host approves; new relay message type `ask`, host-side only), then part 5 (headless Chrome check of the guest page against wrangler dev --local), part 6 (README deploy steps for Jaron to approve; tutorial section), then install all three machines from a clean export.

## Update (2026-11-19, tunnel): public jam without deploying
Default for `ytm jam start --public` and the viewer's Public choice: a stdlib relay on 127.0.0.1 (ytm_tunnel.py, serves the guest page
ytm_jam_page.html, same protocol as jam-relay/) behind `cloudflared tunnel --url` (a quick tunnel, URL dies with the process). Runs as one
detached process (`ytm.py _jamtunnel`, status file RUN/jam-tunnel.json) that ends with the jam, SIGTERM, host gone, or 30 minutes idle.
`jam.relay` still selects the Worker relay. `ytm doctor` reports cloudflared. Tests: tests/test_localrelay.py (30). Live check passed
(server test daemon + sync on :18996 with YTM_AO=null, Edge on the PC through the trycloudflare URL: join, search, add, end; URL then 530).
Gotchas found: a ~/.cloudflared/config.yml makes quick tunnels answer 404, so the tunnel runs with its own config file; a fresh trycloudflare
name can take a few seconds to resolve and a resolver that asked too early may cache the miss.
Open: guest AI path through the tunnel not exercised live (host-approve flow is unit tested); Windows tunnel run not live tested.

## Update (2026-11-19, cloudflared ships with ytm, public jam panel and guest join)
- cloudflared: `ytm_tunnel.fetch_cloudflared` (official GitHub release, API digest checked, PE/ELF/Mach-O magic, `--version`, atomic replace); installers call `ytm update-cloudflared --if-missing`; lookup order ytm folder, then PATH; `ytm doctor` shows version and path; y/N offer in `jam start --public`, one-key prompt in the viewer. Windows ARM uses the amd64 build (no arm64 release file). Tests: tests/test_cloudflared.py.
- Root cause of "Not in a jam" while hosting public: the Jam panel only read the hub view (V.jam_view); the public room's members, join requests and asks live in the bridge's RELAY_STATUS and RELAY_ASKS files, which only the CLI read. The panel now reads them (HOSTING (public), Y/N accept or decline, C copies the link, link on one line under the box). CLI: `ytm jam requests`, accept/decline by name. Tests: tests/test_public_flow.py, PublicJamPanelTests in tests/test_view.py (pyte, 120 and 70 columns).
- `ytm jam join <link>` joins a public jam as a guest (daemon thread relay_guest_thread, state in sync.json "relay_guest"); the host accepts as usual. Open: a running daemon needs one restart to get the guest thread; not tried with real mpv on two machines.
