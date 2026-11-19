# ytm: a terminal YouTube Music player

`ytm` plays YouTube Music from the terminal. It searches with [ytmusicapi](https://github.com/sigma67/ytmusicapi) (no login needed),
streams audio with [mpv](https://mpv.io) and [yt-dlp](https://github.com/yt-dlp/yt-dlp), and runs as a small background player that
you control with short commands. It works on Linux and Windows from one codebase, and several machines can hand a session to each other.

It is a personal tool: it uses yt-dlp and mpv to play audio you could play in YouTube Music yourself, with your own account when you
sign in. Use it for personal listening and respect the terms of the services involved.

New here? The step-by-step guide (install, first play, search, queue, viewer keys, settings, devices, Jam) is in [docs/TUTORIAL.md](docs/TUTORIAL.md).

## Features

- Search and play with no account: `ytm play "daft punk get lucky"`
- Queue, jump, remove, seek, volume, and a numbered `ytm search` you can pick from (`ytm play 3`)
- Autoplay (radio): when the queue runs out it continues with related tracks, like the app does
- Your playlists and liked songs after a one time login (browser headers or Google sign-in)
- A system media player: MPRIS on Linux (media keys, headphone buttons, KDE and GNOME widgets), Windows media controls through mpv
- Resume on another device: `ytm devices`, `ytm take`, `ytm send`, plus a phone web page
- Yield: pauses itself when something else of yours starts playing (a browser tab, another device, your phone)
- `ytm view`: a full screen ASCII viewer with album art and level bars
- Pipe friendly: tab separated output, `--json`, `--ids`, reads from stdin
- `ytm ask "<request>"`: an AI-made playlist, resolved against YouTube Music (needs an OpenAI compatible endpoint, off until configured)
- `ytm mix`: start a mix from a seed track, refilled from YouTube Music's radio and marked `[mix]`
- Play history, `ytm recap` of your own listening, Google Takeout import, optional scrobbling to your YouTube Music history
- `ytm doctor`: a self-check of the machine (tools, audio, player, sync service, publisher, yield)

```mermaid
flowchart TB
    subgraph laptop[Laptop]
        L1[ytm commands] --> L2[ytm daemon: mpv and queue]
        L3[ytm_external publisher]
    end
    subgraph pc[Windows PC]
        P1[ytm commands] --> P2[ytm daemon: mpv and queue]
        P3[ytm_external publisher]
    end
    L2 <-->|sessions and commands| S[ytm_sync service]
    P2 <-->|sessions and commands| S
    L3 -->|browser tabs and apps| S
    P3 -->|browser tabs and apps| S
    S --> W[Phone web page /m]
    W -->|play here, pause everything| S
```

## Install

### Linux

Needs `python3` (with `venv`) and `mpv`. `playerctl` is optional.

    git clone https://github.com/Jaron-Wilson/ytm.git && cd ytm
    ./install.sh

This creates a venv under `~/.local/share/ytm`, installs `ytmusicapi`, `yt-dlp`, `pillow` and `dbus-next`, copies the program, and
writes a `~/.local/bin/ytm` launcher. Add `~/.local/bin` to your `PATH` if it is not there.

After updating (a new `git pull` and `./install.sh`), the background player keeps running the old code until it restarts. Run `ytm reload`
to restart it on the installed code: it keeps the queue, the current track, the position and the paused state.

### Windows

Needs Python 3.10 or newer on `PATH`. No administrator rights are required.

    git clone https://github.com/Jaron-Wilson/ytm.git
    cd ytm
    powershell -ExecutionPolicy Bypass -File install.ps1

It creates a venv in `%LOCALAPPDATA%\ytm`, downloads the mpv Windows build from `github.com/shinchiro/mpv-winbuild-cmake` (the build
mpv.io points to) over HTTPS, checks it against the SHA-256 digest GitHub publishes for that release asset, unpacks it to
`%LOCALAPPDATA%\ytm\mpv`, and writes `ytm.cmd` into `%USERPROFILE%\.local\bin`, adding that folder to your user `PATH`. Open a new
terminal afterwards. Data and logs live in `%LOCALAPPDATA%\ytm`, settings in `%APPDATA%\ytm` (an existing
`%USERPROFILE%\.config\ytm\sync.json` is used if it is already there). On Windows the daemon is started detached with `pythonw.exe`
and talks to mpv over a named pipe (`\\.\pipe\ytm-mpv`).

## Commands

    ytm help                          all commands, grouped by task
    ytm play <query | number | ->     search and play the top hit   (-n 5 queues five, -i picks interactively, --no-autoplay)
    ytm search <query> [-n 8]         numbered results; `ytm play 3`, `ytm queue 1 4 6` and `ytm queue 2-5` use the last search
    ytm queue [<query>]               add to the queue; with no argument show it (alias q, list). [radio] marks autoplayed tracks
    ytm jump 3 | remove 3 | clear     act on queue positions as numbered by `ytm queue`
    ytm clear --after N | --before N  remove the tracks after (or before) queue position N; the playing track is never removed
    ytm move <n> <to | next | top | bottom>  (alias mv)   move a queue item; `ytm next-up <n>` plays it right after the current track
    ytm queue "song" --next           add a search result right after the current track
    ytm shuffle [on|off] | unshuffle  shuffle the upcoming tracks (the playing one stays); off restores the original order; on also
                                      keeps new additions shuffled; the state shows in status, the viewer and the phone page
    ytm clip [--queue]                (alias paste) play or queue the link or text on the clipboard
    ytm pause | resume | toggle | next | prev | stop        (aliases: skip, back; prev restarts the track after 3 seconds)
    ytm vol 50 | +5 | -5
    ytm seek 5s | -30s | 1m30s | 1:30 | @90 | 50%          ytm ff [s] | rw [s] | restart (this song again)
    ytm reload                        restart the background player on the installed code, keeping the queue, track, position and paused state
    ytm status [--json | --format '{state} {title} {pos}/{dur}' | -q | --local]
    ytm view [--mono]                 the ASCII viewer (alias viz)
    ytm autoplay [on|off]             related tracks when the queue ends (default on)
    ytm yield [on|off]                pause when another session of yours starts playing (default on)
    ytm play | ytm p                  with no argument: resume, or start the loaded queue, or point at another device's session
    ytm doctor                        self-check of this machine
    ytm config | ai | sync            settings from the command line, see "Settings" below
    ytm ask | mix | history | recap | scrobble     see the sections below

Links work for play and queue: `watch?v=` (with an optional `list=` and `&t=` start time), `youtu.be/...`, `playlist?list=` (playlists,
radio and album ids such as RDCLAK..., OLAK5uy_..., RDAMVM..., PL...), and `music.youtube.com/browse/...` album pages. A video shows its
real title and artist, a playlist loads all its tracks (`Playing playlist "<title>" (N tracks)`), tracking parameters are ignored. Public
and radio playlists need no login; private ones use your sign-in. Windows cmd cuts an unquoted link at every `&` and tries to run the
rest as commands, which ytm cannot prevent: put links in quotes, or copy the link and run `ytm clip`. When ytm sees a link that looks
cut it prints that tip.

Music video titles are cleaned for display and matching: decorations such as `(Official Video)`, `[Official Lyric Video]` or `(HD)` are
dropped, `Artist - Song` is split into artist and song when one side names the known artist (VEVO and `- Topic` are ignored), and a title
where neither side matches is left alone. Real parentheses like `(feat. X)`, `(Live)` or `(Remastered 2011)` are kept, and the video id is never changed.

If you mistype a command ytm suggests up to three, preferring prefix matches (`ytm shuff` suggests `shuffle`).

Numbers refer to your last `ytm search`. To search for a song whose title is a number use `ytm queue --search 3`. Text arguments are
first matched against the titles of the last search, then searched afresh. With `--no-autoplay`, `ytm play` stops at the end of the
queue. `ytm next` on the last track continues with related tracks while autoplay is on. `pause --all` and `resume --all` ask a local
flowlink mediactl helper to pause every player on every machine; they only work where that helper is installed.

## Your library: playlists and liked songs

Search and play never need a login. For your own playlists and liked songs sign in once per machine. Nothing is copied between
machines: sign in on each one yourself. Secrets stay in your user profile (`~/.config/ytm` with mode 700 and 600 on Linux,
`%APPDATA%\ytm` on Windows).

    ytm playlists [--dupes]           numbered list; repeated names are marked (2 of 2) and never hidden; --dupes lists only repeated names
    ytm playlist [<number or name>] [--shuffle]     (alias pl) list, or play by number or case-insensitive name
    ytm play-playlist "<name or id>"  ytm liked [--shuffle]    ytm lib
    ytm play liked | ytm play <playlist name>      when signed in, these words and exact playlist names play your music
    ytm play --song workout | --playlist workout     force the song search or the playlist

When signed in, `play` and `queue` first check the keywords `liked`, `likes`, `likedsongs`, `favorites`, then your playlist names
(cached for five minutes), and only then search for a song. The output says which: `Playing playlist "workout" (70 tracks)` versus
`Playing: Workout - Some Artist [2:52]`. When signed out nothing changes.

### Option 1: browser headers (`ytm login`)
1. Log in at https://music.youtube.com in a browser and click around once so requests fire.
2. Open the developer tools, Network tab, filter `youtubei`, click a POST request with status 200.
3. Copy the request headers (they must include `cookie`, `authorization` and `x-goog-authuser`).
4. Run `ytm login`, paste, press Enter, then Ctrl-D (Ctrl-Z then Enter on Windows).

Headers expire after days or weeks; repeat when ytm says so. ytmusicapi marks this method as deprecated but it works. It is the only
login that gives the full `ytm lib` view (songs, albums, artists).

### Option 2: Google sign-in (`ytm login --oauth`)
Create a Google Cloud project, enable "YouTube Data API v3", create an OAuth client of type "TVs and Limited Input devices", add yourself
as a test user, then run `ytm login --oauth --client-file <downloaded json>` (or `--setup` to paste the id and secret) and approve the code
it prints. YouTube Music's internal API rejects OAuth tokens, so with this login ytm uses the official YouTube Data API v3 instead.

| Command | Google sign-in | Browser headers |
|---|---|---|
| `playlists`, `play-playlist`, `liked` | Data API (1 quota unit per 50 items, 10000 per day) | ytmusicapi |
| `lib` | playlist and liked counts only | songs, albums, artists |
| search, play, queue | public, no login | same |

With the sign-in, tracks show the channel name as the artist and no duration, deleted and private videos are skipped, and playlists
shared by others are not listed (but `play-playlist <id or URL>` plays any you can open). While the consent screen is in "Testing"
Google expires the token after 7 days; set the app to "In production" (no review needed for personal use) to avoid that.

## Ask: an AI-made playlist

    ytm ask "calm piano for studying" [--n 25] [--queue] [--dry] [--json] [--like-me] [--save "Name" [--yes]]

The request goes to an OpenAI compatible chat completions endpoint that you configure; ask is off until you do, and says so in one
line. Add an `ai` section to `config.json` in the ytm settings folder (`~/.config/ytm`, `%APPDATA%\ytm`; see `examples/ai.json.example`):

    {"ai": {"url": "https://<host>/v1", "model": "<model name>", "token_env": "YTM_AI_TOKEN", "reasoning_effort": "none"}}

`url` may be the base (`.../v1`) or the full `/chat/completions` address. The token comes from the environment variable named in
`token_env`, or from `token_file` (a file holding just the token, or `KEY=VALUE` lines when `token_env` also names the key; a `url_env`
key can be read from the same file). Neither the url nor the token is ever printed. `reasoning_effort` is only sent when set; the
request times out after 60 s. The model is asked for strict JSON (a title and 15 to 30 `{title, artist}` items); invalid JSON gets one
retry with a stricter prompt, then a one line error. Each suggestion is looked up with the no-login search, preferring an exact title
and artist match; misses are skipped and counted. The numbered list is printed and then played (`--queue` appends instead, `--dry`
only prints, `--json` and the other list flags print and do not play; the numbers work with `ytm play 3` afterwards).

`--like-me` adds a sample of up to 40 of your liked songs (titles and artists) to the prompt. That sends those titles to the configured
endpoint, and only there; it needs `ytm login` and ytm prints a note each time. `--save "Name"` makes a private playlist on your account:
with the Google sign-in this uses the YouTube Data API (playlists.insert and playlistItems.insert cost 50 quota units each, so 20
tracks cost 1050 of the 10000 daily units); ytm prints the estimate and requires `--yes` above 1000. With the browser-headers login
it uses YouTube Music itself and no quota.

## Mix

    ytm mix "song name" | ytm mix 3 | ytm mix | ytm mix --artist "name"   [--dry]

Plays the seed, then continues with YouTube Music's radio for it, topping the queue up as it goes; those tracks are marked `[mix]` in
`ytm queue`, `ytm status` and the viewer. A number is a result of the last `ytm search`; no argument (or `current`) uses the track that
plays now and keeps its position. `--artist` seeds from the artist's top songs (two public API calls). A mix keeps refilling even when
autoplay is off.

## History, recap and scrobbling

The player logs every track it really plays (video id, title, artist, start, seconds heard, where it came from: search, playlist,
radio, mix, ask or taken from a device) into `history.db` in the data folder. A play counts after 30 seconds of listening, or half the
track if that is shorter. Pauses do not count. It is on by default.

    ytm history [--since 7d|2026-08-01] [-n 50] [--json]     newest first, numbered
    ytm history off | on | clear --yes
    ytm history import <watch-history.json | takeout.zip>
    ytm recap <range> [--top 40] [--dry] [--save "Name"] [--yes]
    ytm recap --youtube [<number>]
    ytm scrobble [on|off]

`ytm recap` ranks tracks by listening time, then by play count, and plays the top of them. Ranges: `aug-nov`, `aug-nov 2025`, `nov`,
`2026`, `last 30d`, `this month`, `last month`, `this year`, `2026-08-01..2026-09-30`. It always prints the date your history starts and
says that it only covers plays through ytm (and imported history) since then: the history cannot know what you played in the YouTube
Music app, in a browser or on your phone.

To recap months before ytm started logging, import a Google Takeout export: choose "YouTube and YouTube Music", history, format
JSON, and give ytm the `watch-history.json` (or the zip). Only entries marked YouTube Music are kept; repeats of one track within five
minutes and re-imports are skipped. Takeout has no listening time, so each imported play counts as one typical track (3 minutes) in the
ranking.

`ytm recap --youtube` looks for YouTube Music's own recap playlists (names containing replay, recap or wrapped) in your library and home
feed and lists or plays them. It needs the browser-headers login (`ytm login`); with only the Google sign-in it says so. YouTube Music
publishes these around the end of the year, so there may be none to find; which of them ytmusicapi exposes is not under ytm's control.

`ytm scrobble on` (off by default) reports each counted terminal play to your YouTube Music history (ytmusicapi `add_history_item`) so
the app's history and recommendations reflect terminal listening. It needs the browser-headers login; with only the Google sign-in it
explains why it cannot be enabled. Use it knowing it changes your account's recommendations.

## Playback safety

- Without an audio output (a server), `ytm take` and sends refuse with one line, and the viewer's `t` is off. Setting `YTM_AO` skips the check.
- A track that cannot play (yt-dlp error, unrecognised file) is skipped after a short, growing wait (1, 2, 4, 8 s); the viewer and the
  jam guests are told "skipped: can't play <title>", and the daemon log names the video id and yt-dlp's error (`FAIL vid=...`). Only
  5 failures in a row, or more than 6 starts within 10 seconds, stop the player and show the reason in `ytm status`, the viewer and
  `ytm devices`. Alone, that also empties the queue; in a jam the queue stays, the room stays up and the guests see "host player stopped".
- A take sets a short handoff lease on both devices: the yield rule is suspended during it and the device that was just taken from
  refuses to take straight back (`ytm take --force` overrides). Taking what already plays here does nothing.
- The daemon log (`daemon.log`, emptied above 1 MB) has a line per track start (video id), per end with its reason, per remote command
  with its origin, and per take or yield decision. Titles are not logged.
- After `ytm clear`, radio continues from the track that is playing (the last item of the live queue) and waits until that track is
  within 30 seconds of ending.

## Resume on another device

Each machine's daemon publishes its session (queue, current track, position, state) to a small sync service, `ytm_sync.py`, and
long-polls it for commands. The service keeps the last session of every device.

    ytm devices [--forget <name>]    every device, what it plays or played, how long ago
    ytm take [device]                continue that device's session here (it pauses there)
    ytm send <device>                start what plays here on another machine (this one pauses)
    ytm resume --from <device>       same as take

Setup: run the service on one always-on machine, bound to a private address (a VPN or LAN address, never `0.0.0.0`; the service
refuses it): `python3 ytm_sync.py --bind <address> --port 8996 --config ~/.config/ytm/sync.json` (see `examples/ytm-sync.service`).
On every machine create `~/.config/ytm/sync.json` (see `examples/sync.json.example`):
`{"url": "http://<address>:8996", "token": "<long random secret>", "device": "<name>"}`. The token is its own secret, the same on all
machines, unrelated to any Google account. Without the file ytm works as a single machine player. If the service is unreachable
playback is unaffected and ytm prints one short note. `send` needs a ytm player running on the target.

When something else of yours starts playing after ytm did, ytm pauses itself (yield, on by default, `ytm yield off` to disable). It
ignores sessions that were already playing before it started, needs the other session to play for about 3 seconds with an advancing
position, and cannot ping-pong with another ytm. `ytm status` says why a pause happened, for example `(paused by remote: phone page)`,
`(paused by yield to laptop)` or `(paused by media key or desktop (MPRIS))`. `ytm status` also lists other sessions that are playing
(`also playing: ...`); `--local` skips that lookup.

### Phone page
Open `http://<address>:8996/m?t=<token>` on a phone (private network only). The page updates live every two seconds without reloading,
shows each device's state, progress and queue position, and has a button "I'm listening on this phone now: pause everything else"
(pauses every ytm player and, through each machine's publisher, browser tabs and apps), per session **Play on this phone**, **Play on
<device>** and **Pause** buttons, and a box to paste a YouTube Music link and play it on a computer.

Limit: the YouTube Music app on a phone does not expose what it plays, so the page cannot see it, except in the two cases below. To
make the terminal stop when the phone starts:
- **Bluetooth or KDE Connect.** A phone connected to a Linux machine that runs the publisher shows up there as an MPRIS player. ytm
  recognises it by the bus name (`bluez` or `mpris-proxy`, or `kdeconnect`), shows it as `phone (via <host> bluetooth|kdeconnect)`,
  applies the yield rule to it, and `ytm take phone` pauses only that player. This works only while the phone is connected to such a machine.
- **Notification forwarding (any Android).** With MacroDroid or Tasker add a rule triggered by the YouTube Music media notification that
  sends an HTTP request: `PUT http://<address>:8996/v1/external/phone` with header `Authorization: Bearer <token>`, content type
  `application/json` and body
  `{"sessions":[{"key":"phone","kind":"app","app":"YouTube Music","title":"[title]","artist":"[artist]","state":"playing"}]}` (use
  `"paused"` when the notification shows pause). Repeat the request every 15 seconds while playing; entries expire after 45 seconds.
  The yield rule treats it like any other device. It cannot be paused from the terminal; use the phone page's pause or the app.

## Music playing outside ytm

`ytm_external.py` runs on each machine you want watched (a systemd user unit on Linux, a scheduled task on Windows, see `examples/`).
It reads the operating system's media sessions through flowlink's `mediactl` helpers (MPRIS on Linux, System Media Transport Controls
on Windows) and publishes browser tabs and apps as extra sessions of that device, so they appear in `ytm devices`, can be taken with
`ytm take`, and appear on the phone page. Limits: title, artist, state, position and duration are available everywhere, but the page URL
(an exact video id) only on Linux and only from players that report it (Firefox, KDE plasma-browser-integration); otherwise `take`
matches by title and artist and says so. Sessions live in memory only and vanish 45 seconds after the publisher stops. ytm's own player
is excluded by its bus name. This feature needs flowlink's `mediactl.py` (set `YTM_MEDIACTL=<path>` to point at it).

## Media keys and headphones
- Linux: the daemon owns `org.mpris.MediaPlayer2.ytm` on the session bus with metadata (title, artist, length, art URL),
  `PlaybackStatus`, `Position`, volume, and `Next` and `Previous` mapped to ytm's queue (including autoplay). Media keys, Bluetooth
  headphone buttons, the KDE and GNOME media widgets and `playerctl` control it. With no session bus (an ssh login, a server) it is skipped silently.
- Windows: mpv's built in `--media-controls` (System Media Transport Controls) is enabled when the mpv build supports it.

## Public jam: anyone with a link

Hand the jam to another ytm member with `ytm jam transfer <name>` (they accept with `Y` in their viewer; guests follow to the new link by themselves; see docs/TUTORIAL.md).


A public jam lets people outside your network join with a link or a QR code, with no login. By default there is nothing to
deploy: `ytm jam start --public` starts a small relay on your own machine (bound to 127.0.0.1 on a random port) and opens a
Cloudflare quick tunnel to it. The link looks like `https://<random words>.trycloudflare.com/r/<room code>`. It needs no account,
and it dies with the process: it stops when you run `ytm jam end`, when the host quits, or after 30 minutes with nothing happening.

Needs `cloudflared`, which comes with ytm: the installers (`install.ps1`, `install.sh`) download the official release from
Cloudflare's GitHub releases into the ytm folder (`%LOCALAPPDATA%\ytm` or `~/.local/share/ytm`), check the SHA-256 GitHub publishes for
the file, and run `--version`. No admin, no sudo, no package manager, PATH untouched, and a cloudflared you installed yourself is
never touched (ytm prefers its own copy in the ytm folder, then PATH). If the download fails the install carries on and public jams say it
is missing. `ytm update-cloudflared` fetches or refreshes it later; `ytm jam start --public` offers to fetch it (y/N) when it is
missing, and the viewer asks with a one-key prompt. `ytm doctor` shows the version and the path.
The link shows in the terminal (once, in your scrollback, when the jam starts) and in the viewer's Jam panel on one unbroken line
below the box, so it can be selected; `C` copies it (clip.exe, pbcopy, wl-copy or xclip), `I` shows the QR code.

Hosting shows in the panel as "HOSTING (public)" with the members, the join requests and the songs or AI suggestions waiting for you;
`Y` accepts the first one and `N` declines it. In a terminal: `ytm jam requests`, `ytm jam accept <name>`, `ytm jam decline <name>`.

Joining a public jam from another machine: `ytm jam join <link>` (the trycloudflare address or a Worker relay link ending in `/r/<room>`).
The host sees a join request and accepts; then this machine plays the host's queue in sync with mpv. `ytm jam leave` ends it and gives you
your own queue back, paused. (A running player needs one restart to learn this.)

What the relay carries is jam state only: video ids, titles, positions, the queue, names, adds and searches. It never sees your
sync token or any command, and the AI token stays on the host. Guests can listen, ask for songs and search; you approve joins
(`ytm jam accept`) and adds (`ytm jam approve-add`), and guest AI requests are answered on your machine only with your approval.
Safety limits: random 12 character room code in the path, a guest cap (10 by default), per address and per guest rate limits,
size limits on every request and message, nothing is served except the guest page and the jam endpoints, and the relay listens on
127.0.0.1 only. The tunnel runs with its own empty config, so an existing `~/.cloudflared/config.yml` is neither read nor changed.

Optional: your own Worker relay (a fixed address, no tunnel). These steps are for you to approve and run; ytm does not deploy anything.
When `jam.relay` is set, it is used instead of the tunnel.

1. Once: create a free Cloudflare account, then run `npx wrangler login` inside `jam-relay/`.
2. Optional: set your own hostname in `jam-relay/wrangler.toml` (uncomment the `routes` line, then fill it in).
3. In `jam-relay/`: `npm ci`, then `npx wrangler deploy`. The command prints the worker's address.
4. On each machine that hosts public jams: `ytm config set jam.relay <that address>`. (`ytm config unset jam.relay` goes back to the tunnel.)

Worker limits: a room ends after 4 hours without activity, or when the host has been offline for 15 minutes,
rooms can be created 10 times per address per hour, and each guest and room has request limits.

## Settings

Everything can be set from the command line; no file needs editing by hand. There is one config file per OS, read in this order
(earlier wins): `YTM_CONFIG` (a full path, if set), then `~/.config/ytm/config.json` on Linux or `%APPDATA%\ytm\config.json` on
Windows, then on Windows the legacy `%USERPROFILE%\.config\ytm\config.json`. On Windows the legacy file is merged into the default
once (values already in the default win), kept as `config.json.migrated`, and ytm prints one notice; other files that only existed in the
legacy folder (`sync.json`, sign-in files) are copied over. Device name and the sync service address and token live in `sync.json`
next to it (user-only permissions); the commands below hide that.

    ytm config                        every setting, its value and where it comes from (secrets masked; --json, or tab separated in a pipe)
    ytm config get <key>              print one value (a group such as `ai` prints all its keys)
    ytm config set <key> <value>      typed and validated (on/off, numbers with ranges, http(s) addresses); unknown keys are rejected with suggestions
    ytm config unset <key>            back to the default
    ytm config edit                   open the file in $VISUAL, $EDITOR or notepad (terminal only; invalid JSON is rolled back)
    ytm config path [--all]           the file in use (and every file that is read)

Keys: `autoplay`, `history`, `scrobble`, `art_brightness`, `art_contrast`, `yield`, `device.name`, `sync.url`, `sync.token`,
`ai.url`, `ai.model`, `ai.token_file`, `ai.token_env`, `ai.url_env`, `ai.reasoning_effort`, `ai.timeout`, `jam.relay`, `jam.vote`, `jam.strip`,
`jam.latency`. The older commands (`ytm autoplay off`, `ytm yield off`, `ytm history off`, `ytm scrobble on`, `ytm view --art-brightness`) change the same settings.

    ytm ai setup [--from-env]         asks for the gateway address and model (default auto) and the token with hidden input; or give
                                      --url, --model, --token-file <path> or --token-env <NAME>. The token goes into a file only you can
                                      read (mode 600 on Linux, an ACL for your user on Windows) named by `ai.token_file`, never into
                                      config.json and never printed. Then one tiny test request runs and prints ok or the exact error.
                                      --from-env reuses ODYSSEUS_URL and ODYSSEUS_TOKEN from the environment or ~/.config/opencode/odysseus-token.env.
    ytm ai status | test | off        show address, model and a masked token; re-run the test; remove the settings and the saved token
    ytm sync setup --url <address> [--device NAME] [--token-file F | --token-env NAME]     join the sync service (token hidden when asked)
    ytm sync status | off

Still environment only (advanced or test knobs): `YTM_HOME`, `YTM_AUTH_DIR`, `YTM_CONFIG`, `YTM_AO` (audio output driver), `YTM_MEDIACTL`.

## The ASCII viewer
`ytm view` draws a full screen: album art as characters (truecolor or 256 colours when available, `--mono` for plain ASCII; needs Pillow,
otherwise a framed logo), title, artist, progress bar, volume, state, queue position, the next track (with its title), level bars, and
the queue. The bars are driven by real measured levels (an mpv `astats` filter attached only while the viewer is open), but they are
level driven bars, not a true FFT spectrum. Lines are cut to the real width of the terminal (wide characters count two columns) and the
last column is never written, so nothing wraps. Not a terminal: it prints one status line.

```
+------------------------------------+   Example Song
|          ...::--==++**##           |   Example Artist
|        ..::--==++**##%%@@          |
|       ::--==++**##%%@@@@@          |   1:23 [=============>--------------] 3:20
|        ..::--==++**##%%@@          |   PLAYING   vol 80   track 3/27   [mix]
|          ...::--==++**##           |   next: Next Track - Other Band
+------------------------------------+   #  # ##    #
                                         ####### ##### #### # ##
                                         Queue: 27 tracks, 24 after the current one, about 1:20:05 left
                                          *  3 Example Song - Example Artist       3:20
                                             4 Next Track - Other Band             4:01 [mix]
                                          >  5 Another Track - Some Act            2:48 [mix]
space pause  n/p next prev  +/- vol  </> or arrows seek  Tab panels  / search  D devices  t take  ? help  q quit
```

Panels (Tab cycles now playing, queue, search; on a wide terminal the queue sits under the player, on a small one each panel gets the
screen). `?` opens a box with every key, one section per panel, in two columns on a wide terminal and scrollable (up and down) when it does not fit; the viewer stays visible, dimmed, behind it. `--mono` draws the box with plain ASCII.
- Now playing: space pause, n next, p previous, plus and minus volume, left and right (or `<` `>`) seek 10 s, `t` take from the most recent other device, `m` start a mix from the current track (`M` adds the mix to the end of the queue).
- Everywhere (except while typing in the search prompt): `s` shuffles the upcoming tracks on or off (the header shows `SHUFFLE`), `r` or Ctrl+L redraws the screen (re-detects the terminal, refetches the art, rereads the queue), `?` opens the key help.
- Queue: up and down (or j and k) select, Enter jumps, `d` or Delete removes, `K` and `J` (or Shift+up and down) move the item, `m` starts a mix from the highlighted track (replacing the upcoming queue, after a y/n when more than 10 hand-picked tracks would go; `M` adds the mix to the end instead), `c` asks `[a] after this song  [b] before this song  [u] all upcoming` with the number of tracks each would remove (the playing track is never removed). The playing track is pinned on its own `now playing` line and the list under it starts with the next song, selected, so Enter plays it; played tracks stay above (the header says how many) and you can scroll up to them and jump back. On every track change the list follows again (a different track, skip or end of a song), unless you moved the selection in the last few seconds; then a `'.' or Home: jump to current` hint shows, and `.` or Home re-centres.
- Search: `/` opens a prompt at the bottom (backspace, paste, UTF-8 and Ctrl+U work), Enter searches in the background while the player and bars keep running. In the results Enter plays now, `a` adds, `n` plays next, `m` starts a mix, Esc closes. Signed in, typing `liked` or one of your playlist names offers it as the first result.
- Ask: `a` (Now playing and Queue panels) opens an input line, type a request such as `calm piano for studying`, Enter. It runs the same code path as `ytm ask` (the configured AI gateway, then YouTube Music search to resolve each song; set it up with `ytm ai setup`) in the background, shows `(thinking...)` while the rest of the viewer keeps running, then lists the tracks in the search panel: Enter plays one, `a` adds, `n` plays next, `m` mix, `P` plays all, `A` adds all to the queue, Esc cancels or closes. Errors show as one line. It works on a remote device's view too (the tracks are sent to it).
- Devices: `D` or F2 lists every device and what it plays, sorted playing first (most recently active first), then paused, taken, stopped and offline; playing rows have a green play symbol and bright text, paused a dim pause symbol, offline are greyed, each with title, artist and position, and this machine is tagged `(this machine)`. The selection starts on the first playing device that is not this machine; Enter views it.

- In a jam, local or public, a strip shows on this screen without opening `J`: the jam name, your role (HOSTING or LISTENING), the member
  count, the join link (`C` copies it), the open skip vote (X of Y) and the settings at a glance. On a terminal 140 columns or wider it is a
  column at the right; on a narrower one it is 1 to 3 lines above the footer. As host it also lists join requests and song requests or AI
  suggestions: `Y` accepts the top one, `X` declines it, `Z` moves to the next (`N` is "next track" and Tab changes panels, so these are the
  free keys); a new request shows a toast and the strip title blinks. `ytm config jam.strip off` hides the strip.
- Skip keys in a jam: the host skips at once; a member (or a public guest who joined with `ytm jam join <link>`) casts a vote, the same as `ytm jam skip`,
  and the toast says `vote counted: X of Y needed` or `skipped`. This covers `n` in the viewer, media keys through MPRIS, and the remote view keys.

State words: a session that another device took shows `TAKEN by <device>` (and `v` follows it there, `t` takes it back); one the yield
rule paused shows `YIELDED to <device>`; `PAUSED` is only a pause you made. `ytm status` and `ytm devices` use the same words, and
`ytm status --json` has `state: "taken"` with `taken_by` and `taken_at`.

### Viewing another device
`ytm view <device>` (for example `ytm view pc`) shows that device's session in the same screen, headed `viewing: pc (remote)`: art
by video id, title, artist, a progress bar that advances smoothly between sync updates, queue position, next track and that device's
queue. Keys control it through the sync service: space, n, p, plus and minus, seek, Enter to jump, d to remove, and search results
sent to it (play now, add, play next). Key presses update the screen at once and are reconciled with the next sync update. `t` takes
the viewed session here and switches the view back to this machine. If the service is unreachable a banner says so and the viewer keeps retrying.
For music outside ytm (a browser tab, the phone) the viewer shows title, artist, position and state, with no queue, and only pause is
possible where the publisher can do it. The bars use real levels while the target daemon is watched (the viewer asks it every 8 s; it
then sends about 4 small level updates a second for 15 s and nothing otherwise); without levels they are labelled simulated.

## Scripting and pipes
When stdout is not a terminal there are no colours and no redraws, one result per line, tab separated, errors on stderr, data on stdout.

| Command | Columns |
|---|---|
| `search`, `queue`, `liked` and `play-playlist` (with a list flag) | `videoId`, `title`, `artist`, `duration` |
| `playlists`, `playlist` | `playlistId`, `title`, `count` |
| `devices` | `device`, `state`, `title`, `position`, `duration` |

Every list command takes `--ids`, `--json` (one document), `--jsonl` and `--format '{title} - {artist}'`. `ytm liked --ids` and
`ytm play-playlist <name> --ids` list instead of playing. `ytm play -` and `ytm queue -` read stdin (also when stdin is piped and no
argument is given): lines may be video ids, YouTube or YouTube Music URLs, ytm's own tab separated lines, or free text queries.

    ytm search "some artist" | head -3 | ytm queue -
    ytm search "daft punk" --ids | ytm play -
    cat songs.txt | ytm queue -
    ytm liked --ids | shuf | head -20 | ytm play -
    ytm playlists | grep -i car | ytm play-playlist -
    ytm status --format '{state} {title} {pos}/{dur}'      # for a prompt, tmux or polybar
    ytm status -q && echo "something is playing"           # exit 0 when playing, 1 when not

## Troubleshooting
- `ytm: player did not start`: mpv is missing or not found. Linux: install mpv. Windows: re-run `install.ps1`. Read the daemon log
  (`$XDG_RUNTIME_DIR/ytm/daemon.log`, or `%LOCALAPPDATA%\ytm\run\daemon.log`).
- A command prints `ytm: ...; run with YTM_DEBUG=1 for details`: set `YTM_DEBUG=1` to get the full traceback.
- Silent test: `YTM_AO=null ytm play ...` uses a null audio output. On Windows the player is audio only (`--vo=null`).
- Unexplained pauses: `ytm status` shows the reason. `unknown` usually means the audio device changed or another program paused mpv.
- `ytm devices` shows a stale device: `ytm devices --forget <name>`.
- Windows: processes started from a remote or job controlled shell can be killed when that shell exits; start ytm from a normal terminal.

## Tests
`python3 -m unittest discover tests` covers the yield rule with scripted timelines, pipes, numbering, seek parsing, "no traceback for
bad arguments", ask, mix, history, recap, the runaway guard and radio seeding, title cleaning, remote viewing logic, the publisher, and
the viewer driven under a pseudo terminal (Linux only) with a fake player. Search, accounts and the AI endpoint are stubbed, so no
network or player is needed.

## Files
`ytm.py` the player and CLI, `ytm_sync.py` the sync service and phone page, `ytm_external.py` the publisher, `install.sh`, `install.ps1`,
`examples/` (config, systemd units, a Windows scheduled task), `tests/`. License: MIT.
