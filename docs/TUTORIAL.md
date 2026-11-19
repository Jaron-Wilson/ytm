# ytm tutorial

This walks through the everyday things: install, first play, search, the queue, the viewer keys, asking the AI,
settings, moving playback between your machines, and listening together (Jam). The full command list is in the
README (`ytm help` prints it too).

## 1. Install

**Linux** (no root needed):

1. Install mpv with your package manager, for example `sudo apt install mpv`.
2. Get the code and install:

       git clone https://github.com/Jaron-Wilson/ytm.git && cd ytm
       ./install.sh

3. If it says to, add `~/.local/bin` to your PATH.

**Windows** (no admin needed), in PowerShell from the repo folder:

1. Get the code: `git clone https://github.com/Jaron-Wilson/ytm.git` and then `cd ytm`.
2. Run `powershell -ExecutionPolicy Bypass -File install.ps1`.
3. Open a new terminal. The `ytm` command is now there.

Check that it works with `ytm doctor`. It lists what is missing.

**After an update:** the background player keeps running the old code until it restarts. Run `ytm reload` and it restarts on the
installed code, keeping your queue, the current track, the position and whether it was paused. (`ytm restart` is different: it plays the
current song again from the start.)

## 2. First play

1. Run `ytm play "daft punk get lucky"`. It searches, plays the top hit, and returns to the prompt.
2. Run `ytm status` to see what is playing.
3. Run `ytm p` (or `ytm pause`) to pause and resume. `ytm next` and `ytm prev` change track.

The player runs in the background, so your terminal is free again. Closing the terminal does not stop the music.

## 3. Search

1. Run `ytm search "some artist" -n 8`. The results are numbered.
2. Run `ytm play 3` to play result 3 of your last search. `ytm play 1 4 6` and `ytm play 2-5` work too.
3. Add `-i` to pick from a list, or `--json` for scripts.

## 4. The queue

1. Add a song with `ytm queue "song name"`. It goes to the end. Add `--next` to play it after the current track.
2. Run `ytm queue` to see the list.
3. Use `ytm jump 3` to play entry 3, `ytm remove 3` to drop it, and `ytm clear` to empty the upcoming tracks.
4. `ytm shuffle on` and `ytm autoplay off` change how the queue moves on. Autoplay keeps adding related songs when the queue runs out.

## 5. The viewer

Run `ytm view` for a full-screen view with album art, progress, level bars, the queue and search.
Press `?` in the viewer to see the keys in a box.

Keys, by panel:

- **Everywhere:** Space pauses. `+` and `-` change volume. `s` shuffles the upcoming tracks. Tab moves to the next panel.
  `/` searches. `D` or F2 opens the devices. `a` asks the AI for songs. `[` and `]` make the album art darker or brighter
  (saved). `0` puts the art brightness back to the default, 1.00. The help box shows the current level. `r` or Ctrl+L
  redraws. `?` is the help. `q` quits.
- **Now playing:** `n` and `p` go to the next or previous track. `<` and `>` seek 10 s back or forward. `m` makes a mix from
  this track (`M` adds it to the end). `t` takes the session from another device.
- **Queue:** Up and Down select (or `j` and `k`). Enter jumps to the track. `d` removes it. `.` or Home goes back to the
  current track. `K` moves a track up, Shift+Up and Shift+Down move it up or down. `c` clears after, before, or all upcoming tracks.
- **Search:** Enter plays now, `a` adds to the queue, `n` plays next, `m` starts a mix. `P` plays all answers, `A` adds all.
- **Devices:** Enter views that device. Esc goes back.
- **Jam:** `J` opens the Jam panel from any panel. It shows your state at the top, join requests, and the open jams.
  Up and Down choose a jam, Enter joins it, `S` starts a jam from what is playing here, `L` leaves, `E` ends a jam you host,
  and `Y` or `N` accepts or declines the first request while you host. `R` refreshes, Esc or `J` closes it.

## 6. Ask the AI

1. Set it up once with `ytm ai setup`. It asks for the gateway address, the model and the token. The token is typed hidden.
2. Run `ytm ask "chill songs for a rainy evening"`. The answers can be played or added to the queue.
3. In the viewer, press `a` in the Now playing or Queue panel to ask. `P` plays the answers, `A` adds them.
4. `ytm ai status` checks the setup and `ytm ai test` sends one test request.

## 7. Settings

Every setting can be changed from the command line.

- `ytm config` lists all settings, their values, and where each value comes from.
- `ytm config set <key> <value>` changes one. `ytm config unset <key>` goes back to the default.
- `ytm config get <key>` prints one value.

Useful keys: `autoplay`, `history`, `art_brightness`, `yield` (pause when another of your devices starts playing),
`device.name` (this machine's name in `ytm devices`), `jam.vote` and `jam.latency` (see Jam below).

## 8. Devices and handoff

Your machines can share one sync service. It runs on one machine, reachable over your private network only.

1. On each machine, run `ytm sync setup --url <service address>`. Paste the token when it asks; it is typed hidden.
2. Run `ytm devices` to see what each machine last played.
3. `ytm take laptop` moves the session from the laptop to here. `ytm send pc` sends what you are playing here to the PC.
4. `ytm view pc` watches and controls the PC's player from here. The viewer keys work on it too.
5. `ytm sync status` checks the connection. `ytm yield off` stops ytm from pausing when another device starts playing.

## 9. Jam: listen together

Easiest way: press `J` in `ytm view` and use the keys shown in the panel (no typing needed for the common cases).
The commands below do the same thing from a terminal.

In a jam the main viewer screen also shows a small strip (name, role, members, join link, open skip vote, settings). As host, `Y` accepts the
top request, `X` declines it and `Z` moves to the next one, without opening `J`. As a member or public guest, `n` casts a skip vote instead of
skipping at once. `ytm config jam.strip off` hides the strip.

**Hosting from the viewer:** press `J`, then `S`. Choose `1` for a local jam (your own devices, over your private network)
or `2` for a public jam. A public jam needs `cloudflared`, which the installer downloads for you; if it is missing, `2` asks (y/N, one key) whether to fetch it now.
Nothing else to set up: the link is temporary and stops when you end the jam.
Once you host, the top of the panel shows the jam name, the join code and who is in it. `R` renames the jam,
`E` stops hosting, and `O` opens Host settings, which you can also change before you start:

- `1` who may add songs (everyone, host only, or approval),
- `2` where added songs go (end of the queue or after the playing track),
- `3` AI requests (this computer, or guests use their own),
- `4` search for guests,
- `5` skip votes (0 lets anyone skip at once),
- `6` lock the queue.

From a terminal the same start is `ytm jam start` (local) or `ytm jam start --public`.

**If the connection drops:** the panel says `reconnecting...` and a short message appears. The player keeps
trying again, backing off up to every 10 s, and picks the jam up where it was when the connection is back.
A notice also says when you are no longer in the jam (kicked, or the host ended it). `ytm jam status` lists the
connection history (the same record is in the jam status file in the player's run folder).

A jam lets several of your machines play the same track at the same position. One machine hosts it, the others follow.
Members follow the host's track, its position, and its queue. A follower that drifts more than 1 s is moved back into
step. Small drifts are corrected slowly, so you should not hear jumps.

You need the sync service set up on every machine (step 8). The host must be playing something.

1. On the host, run `ytm jam start`. It prints a code, for example `ABC234`.
2. On another machine, run `ytm jam join ABC234`, or `ytm jam join` alone to pick from the open jams.
3. The host accepts or declines: `ytm jam accept laptop`, or `ytm jam decline laptop`.
4. Anyone in the jam can add a song: `ytm jam add "song name"`. The host can stop that with `ytm jam lock`
   and open it again with `ytm jam unlock`.
5. Skips: the host's `ytm jam skip` skips at once. A member's `ytm jam skip` is a vote. Enough votes skip the track.
   `jam.vote` sets the share of the other members that must vote (default 50). 0 lets anyone skip at once.
6. `ytm jam status` shows the jam, who is in it, what is playing, and pending requests. `J` in the viewer shows the same.
7. `ytm jam leave` leaves. Your own queue comes back, paused, so you can press play. The host leaving, or `ytm jam end`,
   ends the jam for everyone.
8. `ytm jam kick laptop` removes a member.

Audio delay: if one machine's sound is late (Bluetooth is often 100 to 200 ms), set that machine's
`ytm config set jam.latency 150`. Its player then runs that much ahead, so the sound lines up.

Local jams work over the private network only, for your own devices. For friends, use a public jam (below).

### Start a public jam

1. `cloudflared` comes with ytm (the installer downloads it into the ytm folder). `ytm doctor` shows its version and path; `ytm update-cloudflared` refreshes it.
2. Run `ytm jam start --public`, or press `J`, `S`, `2` in `ytm view`. ytm prints a link such as
   `https://some-random-words.trycloudflare.com/r/<code>` and a QR code (in the viewer the link sits on one line under the Jam box: `C` copies it, `I` shows the QR). The panel lists who is in, who is waiting, and song requests: `Y` accepts, `N` declines.
3. Send the link to your friends. When someone asks to join, accept with `ytm jam accept <name>` (or Y in the Jam panel).
4. The link is temporary. It stops when you run `ytm jam end`, when you quit ytm on this machine, or after 30 minutes
   with nothing happening. Next time you start a new jam you get a new link.

### Join a jam from a friend's link

1. Open the link (or scan the QR code) on any phone or computer. No login and no install.
2. Type a name and press **Request to join**. The host sees the request and accepts it.
3. Tick **Listen along** to hear the host's song at the host's position, and **Add songs** to add your own.
4. **Search** finds songs without a login. Press **Add** on a result to send it to the host's queue.
5. **Ask the host** takes a mood or a request, such as "calm piano to read to". The host's computer suggests songs.
   Nothing plays until the host approves the suggestion. Requests are limited, so wait a little between them.
6. **Leave** ends your part. The host's jam goes on for everyone else.

The host can change who may add songs, lock the queue, and remove people from the host's side. If the host ends the
jam, the page says the jam has ended, and the link stops working.


## 10. Config file location and more help

- `ytm config path` shows the config file. The settings file for the sync service is kept beside it.
- `ytm help` lists every command. `ytm doctor` checks this machine.
- The README has the details for each part: Library, Ask, Mix, History, Resume on another device, the phone page and Troubleshooting.

### Hand a public jam to someone else

Leaving would end the jam for everyone, because the temporary link lives on your machine. Instead hand it over: `ytm jam transfer <name>`
(`ytm jam transfer --cancel` stops it). Only members who joined with ytm can take over, not browser guests. They see
"<you> wants to hand you the jam" in their viewer and press `Y` to accept or `X` to decline (nothing moves until they accept, and the offer lapses
after 60 seconds). Their ytm then starts its own public link, you send the settings across, and every guest page and every ytm guest jumps to the
new link by itself, already approved, at the same place in the song. You become a member, and your old tunnel stops. The tickets that let people
into the new room work once, expire after 2 minutes, and are never shown on any screen; the new host makes its own room secret. This works for
public jams; a local jam keeps its host on the sync service.

### Join someone's public jam from your own ytm

Run `ytm jam join <link>` with the link they sent. They accept the request; your ytm then plays their queue in sync. `ytm jam leave` stops it.
