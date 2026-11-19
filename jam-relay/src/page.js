// The guest page, one self-contained HTML document served at /r/<code>.
// All relay and user text is written with textContent only. The page loads one
// external script, the YouTube IFrame API, and only after the guest starts
// listening. This file is generated from ytm_jam_page.html (the same page the
// local relay serves); change that file and regenerate, do not edit the copies apart.

// Pure functions, also exported as source text so tests can evaluate them.
export const PURE_JS = String.raw`
function computeOffset(samples) {
  // samples: [{c0, s, c1}] client send time, relay time, client receive time (ms)
  var best = null;
  for (var i = 0; i < samples.length; i++) {
    var x = samples[i];
    var rtt = x.c1 - x.c0;
    if (rtt < 0) continue;
    if (!best || rtt < best.rtt) best = { rtt: rtt, offset: x.s - (x.c0 + rtt / 2) };
  }
  return best;
}
function targetPos(play, relayNow) {
  var p = play.pos;
  if (play.state === "playing") p += (relayNow - play.t) / 1000;
  if (p < 0) p = 0;
  if (play.dur > 0 && p > play.dur) p = play.dur;
  return p;
}
function driftAction(err) {
  // err = player position minus target position, in seconds. Small gaps are closed by a playback-rate nudge (silent);
  // only a gap of 2 s or more is a seek.
  var a = Math.abs(err);
  if (a < 0.15) return { kind: "none", rate: 1 };
  if (a < 2) return { kind: "rate", rate: err > 0 ? 0.95 : 1.05 };
  return { kind: "seek", rate: 1 };
}
// Joining (and every track change): load muted (silent), ONE seek to the host position plus a lead for the time the
// seek and the start take, play, fade in. Nothing is audible until the fade. Afterwards only rate nudges (see driftAction).
// s = {phase, since, lead, locked}; i = {now (ms), ps (YT player state), cur (player seconds), target (host seconds), hostPaused}.
// Returns the new s plus acts: [{a: "load", pos} | {a: "pause"} | {a: "seek", pos} | {a: "play"} | {a: "fade"} | {a: "unmute"} | {a: "rate", rate}].
function joinStep(s, i) {
  var n = { phase: s.phase, since: s.since, lead: s.lead || 0.3, locked: !!s.locked, acts: [] };
  if (n.phase !== "idle" && n.phase !== "run" && i.now - s.since > 15000) n.phase = "idle";      // stuck: start over
  if (n.phase === "idle") {
    n.acts.push({ a: "load", pos: i.target });
    n.phase = "load"; n.since = i.now; n.locked = false;
  } else if (n.phase === "load") {
    if (i.ps === 1) {                       // playing (muted, so silent): do the ONE seek to where the host is by now, plus a lead
      n.lead = Math.min(0.6, 0.3 + (i.now - s.since) / 10000);     // a slower load means a slower seek
      n.acts.push({ a: "seek", pos: i.target + (i.hostPaused ? 0 : n.lead) });
      if (i.hostPaused) { n.acts.push({ a: "pause" }, { a: "unmute" }); n.phase = "run"; n.locked = true; }
      else { n.phase = "settle"; n.since = i.now; }
    }
  } else if (n.phase === "settle") {
    if (i.ps === 1 && i.now - s.since > 700) { n.acts.push({ a: "fade" }); n.phase = "run"; n.since = i.now; }
  } else if (n.phase === "run") {
    var d = driftAction(i.cur - i.target);
    n.locked = Math.abs(i.cur - i.target) < 0.4;
    if (d.kind === "seek") n.acts.push({ a: "seek", pos: i.target + 0.2 });
    n.acts.push({ a: "rate", rate: d.rate });
  }
  return n;
}
function fmtTime(s) {
  s = Math.max(0, Math.floor(s || 0));
  var m = Math.floor(s / 60), r = s % 60;
  return m + ":" + (r < 10 ? "0" : "") + r;
}

`;

const CSS = String.raw`
*{box-sizing:border-box}
[hidden]{display:none!important}
html{-webkit-text-size-adjust:100%}
:root{--bg:#0b0c10;--s1:#14161c;--s2:#1d2028;--tx:#eceef2;--mu:#8b909c;--ac:#8fa2ff;--bad:#ff8f8f}
body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:480px;margin:0 auto;padding:20px 20px 64px}
button,input{font:inherit;color:inherit}
button{min-height:44px;min-width:44px;padding:0 16px;border:0;border-radius:999px;background:var(--s2);cursor:pointer}
button.primary{background:var(--ac);color:#0b0c10;font-weight:600}
button.quiet{background:none;color:var(--mu)}
button:disabled{opacity:.4;cursor:default}
input[type=text]{width:100%;min-height:48px;padding:0 16px;border-radius:14px;border:1px solid transparent;background:var(--s1);outline:none}
input[type=text]:focus{border-color:var(--ac)}
.muted{color:var(--mu);font-size:14px}
.head{display:flex;justify-content:flex-start;gap:12px;align-items:center;margin-bottom:20px;color:var(--mu);font-size:13px;letter-spacing:.08em;text-transform:uppercase}
.code{font-family:ui-monospace,Menlo,Consolas,monospace;color:var(--ac)}
.card{background:var(--s1);border-radius:20px;padding:20px;margin:12px 0}
.stack>*+*{margin-top:12px}
.chk{display:flex;align-items:center;gap:12px;min-height:44px}
.chk input{width:22px;height:22px;accent-color:var(--ac)}
.art{position:relative;width:100%;aspect-ratio:1;border-radius:22px;overflow:hidden;background:var(--s1)}
.art img{width:100%;height:100%;object-fit:cover;display:block}
#tap{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:rgba(11,12,16,.72);font-size:20px;font-weight:600;border:0;border-radius:0;width:100%;height:100%}
#tap[hidden]{display:none}
.title{font-size:26px;font-weight:700;line-height:1.2;margin:20px 0 4px;word-break:break-word}
.artist{color:var(--mu);font-size:17px;word-break:break-word;min-height:1.4em}
.bar{height:4px;background:var(--s2);border-radius:2px;overflow:hidden;margin:20px 0 6px}
.fill{height:100%;width:0;background:var(--ac)}
.times{display:flex;justify-content:space-between;align-items:center;color:var(--mu);font-size:13px;font-variant-numeric:tabular-nums}
.sync{display:flex;align-items:center;gap:6px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mu)}
.dot.on{background:var(--ac)}
.dot.busy{background:#f5c26b}
.bg{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:-8px 0 14px;font-size:14px}
.controls{display:flex;align-items:center;gap:12px;margin:20px 0}
.controls input[type=range]{flex:1;accent-color:var(--ac);min-width:0}
.sbox{display:flex;gap:8px;margin-top:28px}
.sbox input{flex:1}
ul{list-style:none;margin:0;padding:0}
h2{font-size:13px;margin:28px 0 8px;color:var(--mu);font-weight:600;letter-spacing:.08em;text-transform:uppercase}
li.row{display:flex;gap:12px;align-items:center;padding:8px 0}
li.row img,li.row .ph{width:48px;height:48px;border-radius:10px;object-fit:cover;background:var(--s2);flex:none}
li.row .txt{flex:1;min-width:0}
li.row .t{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
li.row .muted{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
li.row.wait{opacity:.6}
li.row button.rm{width:44px;padding:0;font-size:18px;line-height:1;background:var(--s2);color:var(--bad)}
li.row button.add.req{width:auto;padding:0 14px;font-size:14px}
li.row button.add{width:44px;padding:0;font-size:22px;line-height:1;background:var(--s2);color:var(--ac)}
.tag{font-size:12px;color:var(--mu);border:1px solid var(--s2);border-radius:999px;padding:2px 10px;white-space:nowrap}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chips span{background:var(--s1);border-radius:999px;padding:4px 12px;font-size:14px;color:var(--mu)}
.foot{margin-top:36px;text-align:center}
.off{color:var(--bad);font-size:14px;margin-top:8px}
a{color:var(--ac)}
#toast{position:fixed;left:16px;right:16px;bottom:16px;max-width:448px;margin:0 auto;background:var(--s2);padding:12px 16px;border-radius:14px;display:none;text-align:center}
#yt-wrap{position:fixed;right:2px;bottom:2px;width:24px;height:14px;overflow:hidden;border-radius:2px;pointer-events:none;z-index:1}
#yt-wrap iframe{width:24px;height:14px;border:0}
#yt-err{color:var(--bad);font-size:14px;margin-top:8px}
body.term{background:#000;color:#d4d4d4;font:14px/1.25 ui-monospace,Menlo,Consolas,"DejaVu Sans Mono",monospace}
body.term main{max-width:104ch;padding:12px}
body.term .head{display:none}
#look{position:fixed;top:8px;right:8px;z-index:5;min-height:32px;font-size:13px;padding:0 12px}
#term{margin:0;white-space:pre;overflow:hidden;font:inherit}
#term .b{font-weight:700}#term .d{color:#767676}#term .c{color:#4fc3d9}#term .g{color:#6bd36b}#term .y{color:#e5c07b}#term .r{color:#ff6b6b}#term .sel{background:#d4d4d4;color:#000}
#term .k{cursor:pointer}
#tin{position:fixed;left:0;bottom:0;width:1px;height:1px;opacity:0;border:0;padding:0}
@media (min-width:900px){main{padding-top:48px}.art{width:300px;margin:0 auto}.title,.artist{text-align:center}}
`;

const BODY = String.raw`
<main>
<button class="quiet" id="look" aria-label="Switch look">Terminal</button>
<div class="head"><span>Jam</span><span class="code" id="code"></span></div>

<section id="v-join" hidden>
  <div class="card stack">
    <div class="muted">Your display name</div>
    <input type="text" id="name" maxlength="24" autocomplete="nickname" placeholder="Name">
    <label class="chk"><input type="checkbox" id="c-listen" checked> Listen along</label>
    <label class="chk"><input type="checkbox" id="c-add" checked> Add songs</label>
    <button class="primary" id="b-join" style="width:100%">Request to join</button>
  </div>
</section>

<section id="v-wait" hidden>
  <div class="card stack"><div class="title" style="margin:0">Waiting for the host</div><div class="muted">Keep this page open.</div>
  <button class="quiet" id="b-cancel">Cancel</button></div>
</section>

<section id="v-end" hidden>
  <div class="card"><div class="title" id="end-msg" style="margin:0"></div></div>
</section>

<section id="v-main" hidden>
<pre id="term" hidden></pre><input id="tin" type="text" autocomplete="off" autocapitalize="off" aria-hidden="true" tabindex="-1">
<div id="simple">
  <div class="art"><img id="np-art" alt="" referrerpolicy="no-referrer" hidden><button id="tap" hidden>Tap to start</button></div>
  <div class="tag" id="radio-badge" hidden></div>
  <div class="title" id="np-title"></div>
  <div class="artist" id="np-artist"></div>
  <div class="bar"><div class="fill" id="np-fill"></div></div>
  <div class="times"><span id="np-pos">0:00</span><span class="sync" id="sync"><i class="dot" id="sync-dot"></i><span id="sync-state"></span></span><span id="np-dur">0:00</span></div>
  <div class="off" id="host-off" hidden>The host is offline right now.</div>
  <div id="yt-err" hidden></div>

  <div class="controls">
    <button class="primary" id="b-listen" hidden aria-label="Play or mute">Play</button>
    <input type="range" id="vol" min="0" max="100" value="100" aria-label="Volume" hidden>
    <button id="b-vote">Skip</button>
  </div>

  <label class="bg" id="bg-row" hidden><input type="checkbox" id="bg-sw"><span>Background audio</span><span class="muted">keeps playing when the screen is locked; uses the host's upload</span></label>

  <div class="sbox" id="search-card">
    <input type="text" id="q" maxlength="120" placeholder="Search songs" enterkeyhint="search" aria-label="Search or ask">
    <button id="b-mode" aria-label="Switch between search and ask the AI" title="Search or ask the AI">Search</button>
    <button class="primary" id="b-search" aria-label="Go">Go</button>
  </div>
  <div class="muted" id="add-rule" style="margin-top:8px"></div>
  <ul id="results"></ul>

  <h2>Up next</h2>
  <ul id="queue"></ul>
  <div class="muted" id="queue-empty" hidden>Nothing queued.</div>

  <h2>In the jam</h2>
  <div class="chips" id="members"></div>
  <div class="foot"><button class="quiet" id="b-leave">Leave jam</button></div>
</div>
</section>
</main>
<div id="yt-wrap"><div id="yt"></div></div>
<audio id="bga" preload="none"></audio>
<div id="toast"></div>
`;

const APP_JS = String.raw`
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var VID = /^[A-Za-z0-9_-]{11}$/;
  var code = decodeURIComponent((location.pathname.split("/")[2] || "")).slice(0, 16);
  $("code").textContent = code;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function thumb(id) {
    if (!VID.test(String(id || ""))) return el("div", "ph");
    var im = el("img");
    im.src = "https://i.ytimg.com/vi/" + id + "/mqdefault.jpg";
    im.alt = ""; im.loading = "lazy"; im.referrerPolicy = "no-referrer";
    return im;
  }
  function show(id) {
    ["v-join", "v-wait", "v-end", "v-main"].forEach(function (v) { $(v).hidden = v !== id; });
  }
  // The jam moved to a new host. A new tunnel address often does not resolve for 10 to 30 s, so the page does not jump blindly (that
  // lands on a DNS error page that never retries): it shows a note, asks the new address until it answers, then goes there.
  var moving = false, moveTimer = 0;
  function startMove(url, xt) {
    if (moving) return;
    moving = true;
    wantOpen = false;
    var target = url + (xt ? "#xt=" + encodeURIComponent(xt) : "");
    var t0 = Date.now(), linkShown = false;
    $("end-msg").textContent = "Moving to the new host...";
    show("v-end");
    function tryGo() {
      if (!linkShown && Date.now() - t0 > 60000) {
        linkShown = true;
        var a = el("a", "", "Tap here to open the new link");
        a.href = target;
        a.style.display = "block";
        a.style.marginTop = "12px";
        $("end-msg").parentNode.appendChild(a);
      }
      fetch(url, { mode: "no-cors", cache: "no-store" }).then(function () { location.replace(target); }, function () { moveTimer = setTimeout(tryGo, 2000); });
    }
    tryGo();
  }
  function ended(msg) {
    if (moving) return;
    wantOpen = false;
    try { bgSet(false, true); } catch (e) {}
    stopListening();
    $("end-msg").textContent = msg;
    show("v-end");
  }
  var toastTimer = 0;
  function toast(msg) {
    var t = $("toast");
    t.textContent = msg;
    t.style.display = "block";
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.style.display = "none"; }, 3500);
  }
  function ss(k, v) { try { if (v === undefined) return sessionStorage.getItem(k); sessionStorage.setItem(k, v); } catch (e) {} return null; }
  function ls(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) {} return null; }

  // ---------- connection ----------
  var ws = null, wantOpen = true, joined = false, joining = false, backoff = 1000, reconTimer = 0;
  var offset = 0, samples = [], clockTimer = 0, clockBusy = false;
  var S = null; // last full state
  var myMode = "both";
  var addButtons = [];   // buttons waiting for the relay's answer to an add
  var waiting = [];      // songs this guest sent that wait for the host: {id, title, artist}
  var mode = "search";   // what the box does: search, or ask the host's AI

  function send(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }

  function connect() {
    clearTimeout(reconTimer);
    var proto = location.protocol === "https:" ? "wss://" : "ws://";
    ws = new WebSocket(proto + location.host + "/api/rooms/" + encodeURIComponent(code) + "/ws?role=guest");
    var mine = ws;
    ws.onopen = function () {
      backoff = 1000;
      startClock();
      var tok = ss("jam_token_" + code);
      if (tok || joining || xt) sendHello(tok);
      else if (!joined) { show("v-join"); }
    };
    ws.onmessage = function (ev) {
      var m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (mine === ws) onMsg(m);
    };
    ws.onclose = function () {
      if (mine !== ws) return;
      clearTimeout(clockTimer);
      if (!wantOpen) return;
      reconTimer = setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, 15000);
    };
  }

  // a host transfer sends the guest here with a one-time ticket in the address (#xt=...): it lets them in without a request
  var xt = ((location.hash || "").match(/xt=([A-Za-z0-9_-]{1,32})/) || [])[1] || "";
  if (xt) { try { history.replaceState(null, "", location.pathname); } catch (e) {} }
  function sendHello(tok) {
    var m = { t: "hello", name: ($("name").value || ls("ytm_jam_name") || "guest").slice(0, 24), mode: myMode };
    if (tok) m.token = tok;
    if (xt) { m.xt = xt; xt = ""; }
    send(m);
  }

  function onMsg(m) {
    switch (m.t) {
      case "pong": onPong(m); break;
      case "joined":
        joined = true; joining = false;
        ss("jam_token_" + code, String(m.token || ""));
        show("v-main");
        break;
      case "pending": joining = true; show("v-wait"); break;
      case "denied": ss("jam_token_" + code, ""); ended("The host did not let you in."); break;
      case "full": ended("This jam is full."); break;
      case "locked": ended("This jam is locked, no new people can join."); break;
      case "kicked": ss("jam_token_" + code, ""); ended("You were removed from this jam."); break;
      case "ended": ss("jam_token_" + code, ""); ended("This jam has ended or does not exist."); break;
      case "state": onState(m); break;
      case "moved":
        // the host handed the jam to someone else: go to the new link, already approved, and pick up at the same place
        if (/^https?:\/\/[A-Za-z0-9.:_\/-]{4,200}$/.test(String(m.url || ""))) startMove(String(m.url), m.xt ? String(m.xt).slice(0, 32) : "");
        break;
      case "results": if (m.off) toast(String(m.off)); renderResults(m); break;
      case "ack":
        if (m.what === "add") {
          var b = addButtons.shift();
          if (b) {
            b.textContent = isRadio() ? "Requested" : "✓"; b.disabled = true;
            if (S && S.settings && S.settings.review && b._song) { waiting.push(b._song); renderQueue(); }
          }
        }
        if (m.what === "ask") toast("Asking the host's AI...");
        if (m.what === "remove") rmWait = 0;
        break;
      case "notify":
        if (m.status === "declined" && m.vid) { waiting = waiting.filter(function (w) { return w.id !== m.vid; }); renderQueue(); }
        if (m.msg) toast(String(m.msg));
        break;
      case "remove_result": onRemoveResult(m); break;
      case "error":
        if (rmWait) { rmWait = 0; toast(String(m.msg || "Could not remove that")); break; }
        var b2 = addButtons.shift();
        if (b2) { b2.textContent = isRadio() ? "Request" : "+"; b2.disabled = false; }
        toast(String(m.msg || "Something went wrong"));
        break;
    }
  }

  // ---------- clock ----------
  function startClock() {
    clearTimeout(clockTimer);
    samples = [];
    clockBusy = true;
    sendPing();
  }
  function sendPing() { send({ t: "ping", c: Date.now() }); }
  function onPong(m) {
    if (typeof m.c !== "number" || typeof m.s !== "number") return;
    samples.push({ c0: m.c, s: m.s, c1: Date.now() });
    if (samples.length < 5) { sendPing(); return; }
    var best = computeOffset(samples);
    if (best) offset = best.offset;
    clockBusy = false;
    clockTimer = setTimeout(startClock, 60000);
  }
  function relayNow() { return Date.now() + offset; }

  // ---------- rendering ----------
  // the video the browser plays: the host names an embeddable twin (embed) when the real upload cannot be embedded
  function playId(p) {
    if (p) { p.pv = VID.test(p.embed || "") ? p.embed : (p.vid || ""); if (blockedVid && p.pv !== blockedVid) { blockedVid = ""; $("yt-err").hidden = true; } }
    return p;
  }
  function uaFamily() {        // browser family only, for the host's log
    var u = navigator.userAgent || "";
    var ios = /iPhone|iPad|iPod/.test(u) || (/Macintosh/.test(u) && navigator.maxTouchPoints > 1);
    return (ios ? "ios " : /Android/.test(u) ? "android " : "desktop ") + (/Edg\//.test(u) ? "edge" : /Chrome|CriOS/.test(u) ? "chrome" : /Firefox|FxiOS/.test(u) ? "firefox" : /Safari/.test(u) ? "safari" : "other");
  }
  window.ytmDebug = function () {        // what the player is on (for checks from a test browser)
    var v = ""; try { v = player && playerReady ? player.getVideoData().video_id : ""; } catch (e) {}
    return { cur: curVid, blocked: blockedVid, playing: v };
  };
  var reported = {};       // songs this page already told the host it cannot embed (once each)

  var lastNote = "";
  function noteCheck() {            // the host's player skipped or stopped: say it once
    var n = (S && S.play && S.play.note) || "";
    if (n && n !== lastNote) toast(n);
    lastNote = n;
  }

  function onState(m) {
    if (m.light) {
      if (!S) return;
      S.play = m.play; S.host_online = m.host_online;
      playId(S.play);
      kick();
      noteCheck();
      renderNow();
      return;
    }
    if (S && typeof m.v === "number" && typeof S.v === "number" && m.v < S.v && m.v > S.v - 1e6) return;
    S = m;
    playId(S.play);
    kick();
    noteCheck();
    if (!joined) { joined = true; show("v-main"); }
    renderAll();
  }

  function curIndex() {
    if (!S) return -1;
    var q = S.queue || [];
    var i = S.play && S.play.idx;
    if (typeof i === "number" && i >= 0 && i < q.length && q[i].id === S.play.vid) return i;
    for (var k = 0; k < q.length; k++) if (q[k].id === S.play.vid) return k;
    return -1;
  }

  // ---------- background audio: the host's MP3 stream in an <audio> element, for phones that stop video when locked ----------
  var bgOn = false, bgTried = false, bgUserPaused = false, bgEl = $("bga");
  function bgKey() { return "jam_bg_" + code; }
  function bgUrl(bust) { return "/api/rooms/" + encodeURIComponent(code) + "/audio?t=" + encodeURIComponent(ss("jam_token_" + code) || "") + (bust ? "&r=" + Date.now() : ""); }
  function bgUpdate() {                           // the switch is there only while the host has the stream turned on
    var av = !!(S && S.settings && S.settings.audio);
    $("bg-row").hidden = !av;
    if (!av && bgOn) bgSet(false, true);
    if (av && !bgOn && !bgTried && ss(bgKey()) === "1") { bgTried = true; bgSet(true, true); }      // this guest chose it before (this jam)
    $("bg-sw").checked = bgOn;
  }
  function bgSet(on, quiet) {
    if (on === bgOn) return;
    if (on) {
      if (!ss("jam_token_" + code)) { $("bg-sw").checked = false; return; }
      bgOn = true; bgUserPaused = false; ss(bgKey(), "1");
      try { if (player && playerReady) player.pauseVideo(); } catch (e) {}
      bgEl.src = bgUrl(false);
      var pr = bgEl.play();
      if (pr && pr.catch) pr.catch(function () { if (bgOn) { toast("Tap the Background audio switch to start it"); bgOn = false; ss(bgKey(), ""); bgEl.removeAttribute("src"); $("bg-sw").checked = false; } });
      setSync("background audio");
    } else {
      bgOn = false; ss(bgKey(), "");
      try { bgEl.pause(); bgEl.removeAttribute("src"); bgEl.load(); } catch (e) {}
      if (!quiet && listening && tapped) resumeLocal();      // the YouTube player is back, in sync with the host
    }
    $("bg-sw").checked = bgOn;
    msKey = "";
    updateMediaSession();
  }
  function bgRestart() {
    if (!bgOn || bgUserPaused) return;
    bgEl.src = bgUrl(true);
    var pr = bgEl.play(); if (pr && pr.catch) pr.catch(function () {});
  }
  $("bg-sw").onchange = function () { bgSet($("bg-sw").checked); };
  bgEl.onerror = function () { if (bgOn) { toast("Background audio is not available right now (full, or the host turned it off)"); bgSet(false); } };
  bgEl.onended = function () { setTimeout(bgRestart, 1500); };            // the stream ends between songs when the host pauses: ask again
  bgEl.onplaying = function () { if ("mediaSession" in navigator) { try { navigator.mediaSession.playbackState = "playing"; } catch (e) {} } };
  bgEl.onpause = function () { if ("mediaSession" in navigator && bgOn) { try { navigator.mediaSession.playbackState = "paused"; } catch (e) {} } };

  var rmAsked = {}, rmWait = 0;
  function isRadio() { return !!(S && S.settings && S.settings.radio); }
  function whoAdded(it) { return it.by === "radio" ? "radio (autoplay)" : it.by ? (isRadio() ? "requested by " : "added by ") + it.by : "from the host"; }
  // Radio mode: the host runs a station, guests listen, vote to skip and request songs (the host accepts them).
  function updateRadio() {
    var b = $("radio-badge");
    var on = isRadio();
    b.hidden = !on;
    if (on) b.textContent = "Radio: " + (S.settings.station || "the host's station");
    $("q").placeholder = on ? "Search songs to request" : "Search songs";
  }
  function canRemove() { return !!(S && S.settings && S.settings.add && !S.settings.locked); }
  // Ask to remove the song at queue position i (the video id travels with it, so a stale position removes nothing).
  // The host's player decides: a song you added goes at once, anyone else's is a request the host answers.
  function removeSong(i, it) {
    if (!canRemove()) { toast("The queue is locked or only the host changes it"); return false; }
    rmWait = 1;
    send({ t: "remove", idx: i, vid: it.id });
    return true;
  }
  function onRemoveResult(m) {
    rmWait = 0;
    var t = m.title || "the song";
    if (m.status === "asked") { rmAsked[m.vid] = true; toast("Asked the host to remove: " + t); }
    else {
      delete rmAsked[m.vid];
      if (m.status === "removed") toast("Removed: " + t);
      else if (m.status === "declined") toast("The host kept: " + t);
      else toast(String(m.msg || "Could not remove that"));
    }
    renderQueue(); renderTerm();
  }
  function renderQueue() {
    updateRadio();
    var q = $("queue");
    q.textContent = "";
    var cur = curIndex();
    var items = (S && S.queue) || [];
    var ids = {};
    items.forEach(function (it) { ids[it.id] = true; });
    waiting = waiting.filter(function (w) { return !ids[w.id]; });      // it made it in: no longer waiting
    var n = 0;
    items.forEach(function (it, i) {
      if (i <= cur) return;
      n++;
      var li = el("li", "row");
      li.appendChild(thumb(it.id));
      var txt = el("div", "txt");
      txt.appendChild(el("div", "t", it.title || it.id));
      txt.appendChild(el("div", "muted", (it.artist ? it.artist + " · " : "") + whoAdded(it)));
      li.appendChild(txt);
      if (rmAsked[it.id]) li.appendChild(el("span", "tag", "removal asked"));
      else if (canRemove()) {
        var rb = el("button", "rm", "\u2715");
        rb.setAttribute("aria-label", "Remove from the queue (the host decides if it is not your song)");
        rb.title = "Remove (the host decides if it is not your song)";
        rb.onclick = function () { removeSong(i, it); };
        li.appendChild(rb);
      }
      q.appendChild(li);
    });
    waiting.forEach(function (w) {
      n++;
      var li = el("li", "row wait");
      li.appendChild(thumb(w.id));
      var txt = el("div", "txt");
      txt.appendChild(el("div", "t", w.title || w.id));
      txt.appendChild(el("div", "muted", w.artist || ""));
      li.appendChild(txt);
      li.appendChild(el("span", "tag", isRadio() ? "request waiting" : "waiting for host"));
      q.appendChild(li);
    });
    $("queue-empty").hidden = n > 0;
  }

  function renderAll() {
    renderNow();
    var mem = $("members");
    mem.textContent = "";
    (S.members || []).forEach(function (x) {
      mem.appendChild(el("span", "", x.name + (x.mode === "queue" ? " (queue)" : x.mode === "listen" ? " (listening)" : "")));
    });
    renderQueue();
    renderTerm();
    var v = S.votes || { n: 0, needed: 0, mine: false };
    $("b-vote").textContent = (v.mine ? "Voted, tap to undo" : "Skip") + (v.n ? " · " + v.n + " of " + v.needed : "");
    $("b-vote").title = v.mine ? "Tap again to take your skip vote back" : "Vote to skip this song";
    var canAdd = !!(S.settings && S.settings.add);
    $("search-card").hidden = myMode === "listen";
    applyRules();
    var canListen = !!(S.settings && S.settings.listen) && myMode !== "queue";
    $("b-listen").hidden = !canListen;
    $("vol").hidden = !canListen;
    if (!canListen) stopListening();
    else if (!listening && !autoTried) { autoTried = true; startListening(); }      // the player is only made here (paused); playing waits for a tap
  }

  // what the box may do under the host's current rules (they arrive with every state frame, so a change shows at once)
  function applyRules() {
    if (!S || !S.settings) return;
    var st = S.settings, canAdd = !!st.add;
    var kindOk = mode === "ask" ? st.ask !== false : st.search !== false;
    var why = !canAdd ? "The host is not taking requests right now" : !kindOk ? (mode === "ask" ? "The host turned off asking the AI" : "The host turned off search") : "";
    ["q", "b-search"].forEach(function (id) { $(id).disabled = !!why; $(id).title = why; });
    $("b-mode").disabled = !canAdd;
    $("b-mode").title = canAdd ? "Search or ask the AI" : "The host is not taking requests right now";
    $("add-rule").textContent = why ? why + "." : (st.review ? "Songs you add wait for the host to approve them." : "");
  }

  function renderNow() {
    if (!S || !S.play) return;
    var p = S.play;
    $("np-title").textContent = p.vid ? (p.title || p.vid) : "Nothing playing";
    $("np-artist").textContent = (p.artist || "") + (p.state === "paused" ? (p.artist ? " · " : "") + "paused" : "");
    $("host-off").hidden = !!S.host_online;
    var art = $("np-art");
    if (VID.test(p.vid || "")) {
      var u = "https://i.ytimg.com/vi/" + p.vid + "/mqdefault.jpg";
      if (art.getAttribute("src") !== u) art.src = u;
      art.hidden = false;
    } else art.hidden = true;
    updateBar();
  }

  function updateBar() {
    if (!S || !S.play) return;
    var p = S.play;
    var pos = targetPos(p, relayNow());
    $("np-pos").textContent = fmtTime(pos);
    $("np-dur").textContent = fmtTime(p.dur);
    $("np-fill").style.width = (p.dur > 0 ? Math.min(100, (pos / p.dur) * 100) : 0) + "%";
  }
  setInterval(updateBar, 250);

  function addSong(it, b) {
    b.disabled = true; b.textContent = "\u2026";
    b._song = { id: it.id, title: String(it.title || ""), artist: String(it.artist || "") };
    addButtons.push(b);
    send({ t: "add", vid: it.id, title: String(it.title || ""), artist: String(it.artist || "") });
  }
  var lastResults = [], termNote = "";
  function renderResults(m) {
    if (m.rid !== lastRid && m.rid !== lastAskRid) return;
    lastResults = (Array.isArray(m.items) ? m.items : []).filter(function (it) { return it && VID.test(String(it.id)); });
    term.sel = 0; term.showResults = true; renderTerm();
    var ul = $("results");
    ul.textContent = "";
    var items = Array.isArray(m.items) ? m.items : [];
    if (!items.length) { ul.appendChild(el("li", "muted", "Nothing found.")); return; }
    var canAdd = !!(S && S.settings && S.settings.add);
    items.forEach(function (it) {
      if (!it || !VID.test(String(it.id))) return;
      var li = el("li", "row");
      li.appendChild(thumb(it.id));
      var txt = el("div", "txt");
      txt.appendChild(el("div", "t", String(it.title || it.id)));
      txt.appendChild(el("div", "muted", String(it.artist || "") + (it.duration ? (it.artist ? " · " : "") + fmtTime(it.duration) : "")));
      li.appendChild(txt);
      var b = el("button", isRadio() ? "add req" : "add", isRadio() ? "Request" : "+");
      b.setAttribute("aria-label", (isRadio() ? "Request " : "Add ") + String(it.title || it.id));
      if (!canAdd) { b.disabled = true; b.title = "The host is not taking requests right now"; }
      b.onclick = function () {
        b.disabled = true; b.textContent = "…";
        b._song = { id: it.id, title: String(it.title || ""), artist: String(it.artist || "") };
        addButtons.push(b);
        send({ t: "add", vid: it.id, title: String(it.title || ""), artist: String(it.artist || "") });
      };
      li.appendChild(b);
      ul.appendChild(li);
    });
  }

  // ---------- actions ----------
  var lastRid = "", lastAskRid = "";
  function go() {
    var q = $("q").value.trim();
    if (!q) return;
    var rid = Math.random().toString(36).slice(2, 10);
    $("results").textContent = "";
    if (mode === "ask") {
      lastAskRid = rid;
      $("results").appendChild(el("li", "muted", "The host's AI is thinking..."));
      send({ t: "ask", text: q.slice(0, 120), rid: rid });
    } else {
      lastRid = rid;
      $("results").appendChild(el("li", "muted", "Searching..."));
      send({ t: "search", q: q.slice(0, 100), rid: rid });
    }
  }
  $("b-search").onclick = go;
  $("q").onkeydown = function (e) { if (e.key === "Enter") go(); };
  $("b-mode").onclick = function () {
    mode = mode === "search" ? "ask" : "search";
    $("b-mode").textContent = mode === "search" ? "Search" : "Ask AI";
    $("q").placeholder = mode === "search" ? "Search songs" : "Ask the host's AI, e.g. calm piano to read to";
    applyRules();
    $("q").focus();
  };
  $("b-vote").onclick = function () { send({ t: "vote" }); };
  $("b-leave").onclick = function () {
    send({ t: "leave" });
    ss("jam_token_" + code, "");
    ended("You left the jam.");
  };
  $("b-cancel").onclick = function () { ss("jam_token_" + code, ""); wantOpen = false; if (ws) ws.close(); ended("Request cancelled."); };
  $("b-join").onclick = function () {
    var name = $("name").value.trim();
    if (!name) { toast("Please enter a name"); $("name").focus(); return; }
    ls("ytm_jam_name", name);
    var l = $("c-listen").checked, a = $("c-add").checked;
    myMode = l && a ? "both" : l ? "listen" : "queue";
    joining = true;
    sendHello(null);
    wantAudio = l;                         // the tap on this button is the gesture that lets the page start audio
  };
  $("name").value = ls("ytm_jam_name") || "";

  // ---------- listen along ----------
  var player = null, playerReady = false, listening = false, curVid = "", loadedAt = 0, seekedAt = 0, apiLoading = false;
  var userPaused = false, resumeTimer = 0, msKey = "";      // userPaused: paused here with the media key or the lock screen (the jam goes on)
  var driftTimer = 0, curRate = 1, tapped = false, autoTried = false, wantAudio = true, userMuted = false, userVol = 100;

  function setPlayLabel() {
    var b = $("b-listen");
    b.textContent = !listening ? "Play" : userPaused ? "Resume" : userMuted ? "Unmute" : "Mute";
  }

  function stopListening() {
    listening = false;
    clearInterval(driftTimer);
    if (player && player.destroy) { try { player.destroy(); } catch (e) {} }
    player = null; playerReady = false; curVid = "";
    join = { phase: "idle", since: 0, lead: 0.3, locked: false };
    clearInterval(fadeTimer);
    setSync("");
    $("tap").hidden = true;
    $("yt-err").hidden = true;
    setPlayLabel();
    // the destroyed player removes its target node, so put it back
    if (!$("yt")) { var d = el("div"); d.id = "yt"; $("yt-wrap").appendChild(d); }
  }

  function startListening() {
    if (listening) return;
    listening = true;
    setPlayLabel();
    if (window.YT && window.YT.Player) makePlayer();
    else if (!apiLoading) {
      apiLoading = true;
      window.onYouTubeIframeAPIReady = function () { if (listening) makePlayer(); };
      var s = document.createElement("script");
      s.src = "https://www.youtube.com/iframe_api";
      document.head.appendChild(s);
    }
  }

  $("b-listen").onclick = function () {
    if (!listening) { userMuted = false; startListening(); return; }
    if (!tapped) { $("tap").click(); return; }
    if (userPaused) { resumeLocal(); return; }
    userMuted = !userMuted;
    try { if (userMuted) player.mute(); else if (join.phase === "run") { player.unMute(); player.setVolume(userVol); } } catch (e) {}
    setPlayLabel();
  };
  $("vol").oninput = function () {
    userVol = +$("vol").value;
    try { if (player && join.phase === "run") player.setVolume(userVol); } catch (e) {}
  };
  // iOS (and in-app browsers) start audio only from a direct tap: playVideo() runs inside this click, then the sound comes in.
  $("tap").onclick = function () {
    $("tap").hidden = true;
    $("tap").textContent = "Tap to start";
    userPaused = false; setPlayLabel();
    tapped = true;
    join = { phase: "idle", since: 0, lead: 0.3, locked: false };
    try {
      if (player && playerReady && S && S.play && VID.test(S.play.pv || "")) {
        curVid = S.play.pv;
        player.mute();
        player.loadVideoById({ videoId: curVid, startSeconds: Math.max(0, targetPos(S.play, relayNow())) });
        player.playVideo();
        join = { phase: "load", since: Date.now(), lead: 0.3, locked: false };
      }
    } catch (e) {}
  };

  function makePlayer() {
    if (player || !S || !S.play) return;
    var vid = VID.test(S.play.pv || "") ? S.play.pv : undefined;
    player = new YT.Player("yt", {
      videoId: vid,
      width: 24, height: 14,
      host: "https://www.youtube-nocookie.com",
      playerVars: { playsinline: 1, controls: 0, rel: 0, fs: 0, disablekb: 1, modestbranding: 1, origin: location.origin, widget_referrer: location.origin },
      events: {
        onReady: function () { playerReady = true; curVid = vid || ""; loadedAt = Date.now(); },
        onAutoplayBlocked: function () { if (listening) $("tap").hidden = false; },
        onStateChange: onPlayerState,
        onError: onPlayerError
      }
    });
    clearInterval(driftTimer);
    driftTimer = setInterval(driftTick, 250);
  }

  // Song changes and resyncs do not wait for the timer (a hidden tab slows timers down): a new state frame and the end of a song
  // run driftTick at once, and coming back to the page resyncs and reconnects.
  function kick() {
    try { driftTick(); } catch (e) {}
    updateMediaSession();
    bgUpdate();
  }
  function onPlayerState(e) {
    var d = e && e.data;
    if ("mediaSession" in navigator && (d === 1 || d === 2)) { try { navigator.mediaSession.playbackState = d === 1 ? "playing" : "paused"; } catch (x) {} }
    if (d === 0) kick();           // ended: go on to the host's next song if its state already says so
  }
  function resyncNow() {
    if (wantOpen && (!ws || ws.readyState > 1)) { clearTimeout(reconTimer); backoff = 1000; connect(); }
    if (bgOn && bgEl.paused && !bgUserPaused) bgRestart();
    if (!listening || !tapped || userPaused || !player || !playerReady) return;
    kick();
    clearTimeout(resumeTimer);
    resumeTimer = setTimeout(function () {         // the browser paused us while hidden (phones do) and will not restart without a tap
      if (!listening || !tapped || userPaused || !S || !S.play || S.play.state !== "playing" || blockedVid || !player) return;
      var ps; try { ps = player.getPlayerState(); } catch (e) { return; }
      if (ps !== 1 && ps !== 3) { $("tap").textContent = "Tap to resume"; $("tap").hidden = false; setSync("tap to resume"); }
    }, 1500);
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) resyncNow(); });
  window.addEventListener("pageshow", resyncNow);
  window.addEventListener("focus", resyncNow);
  window.addEventListener("online", resyncNow);

  function resumeLocal() { userPaused = false; $("tap").click(); }
  function updateMediaSession() {
    if (!("mediaSession" in navigator) || !S || !S.play) return;
    var p = S.play, v = p.vid || "", k = v + "|" + (p.title || "") + "|" + (p.artist || "");
    if (k === msKey) return;
    msKey = k;
    try {
      navigator.mediaSession.metadata = v ? new MediaMetadata({
        title: p.title || "ytm jam", artist: p.artist || "", album: "ytm jam",
        artwork: VID.test(v) ? [{ src: "https://i.ytimg.com/vi/" + v + "/hqdefault.jpg", sizes: "480x360", type: "image/jpeg" }] : []
      }) : null;
    } catch (e) {}
  }
  (function setupMediaSession() {
    if (!("mediaSession" in navigator)) return;
    function h(name, fn) { try { navigator.mediaSession.setActionHandler(name, fn); } catch (e) {} }
    h("play", function () {
      if (bgOn) { bgUserPaused = false; if (bgEl.paused) bgRestart(); return; }
      if (!listening) { userMuted = false; startListening(); }
      else if (userPaused || !tapped) resumeLocal();
      else resyncNow();
    });
    h("pause", function () {          // pauses this page only: the jam goes on for everyone else
      if (bgOn) { bgUserPaused = true; try { bgEl.pause(); } catch (e) {} return; }
      if (!listening || !tapped) return;
      userPaused = true;
      try { player.pauseVideo(); } catch (e) {}
      try { navigator.mediaSession.playbackState = "paused"; } catch (e) {}
      setPlayLabel(); setSync("paused here");
    });
    h("nexttrack", function () { $("b-vote").click(); });
  })();

  var blockedVid = "";     // a track the browser cannot play (embedding turned off by the owner): skipped until the host moves on
  function onPlayerError(e) {
    var c = e && e.data;
    var box = $("yt-err");
    box.textContent = "";
    var vid = S && S.play && S.play.pv;
    blockedVid = vid || "";
    if ((c === 101 || c === 150) && vid && !reported[vid] && S.play.embed !== "none") {
      reported[vid] = true;      // the host looks for an embeddable twin and republishes; this page then switches to it
      send({ t: "embed_failed", vid: vid, code: c, ua: uaFamily() });
    }
    clearInterval(fadeTimer);
    $("tap").hidden = true;
    setSync("can't play here");
    box.appendChild(document.createTextNode("This song can't play in the browser" + (c === 101 || c === 150 ? " (the owner turned off embedding)" : "") + ". It will pick up with the next song. "));
    box.hidden = false;
  }

  var join = { phase: "idle", since: 0, lead: 0.3, locked: false }, fadeTimer = 0;
  function setSync(txt) {
    $("sync-state").textContent = txt;
    $("sync-dot").className = "dot" + (txt === "in sync" ? " on" : txt === "syncing..." ? " busy" : "");
  }

  function doAct(x) {
    try {
      if (x.a === "load") { player.mute(); player.setVolume(100); curRate = 1; player.loadVideoById({ videoId: curVid, startSeconds: Math.max(0, x.pos) }); }
      else if (x.a === "pause") player.pauseVideo();
      else if (x.a === "seek") { player.seekTo(Math.max(0, x.pos), true); seekedAt = Date.now(); }
      else if (x.a === "play") player.playVideo();
      else if (x.a === "unmute") { if (!userMuted) player.unMute(); player.setVolume(userVol); }
      else if (x.a === "rate") setRate(x.rate);
      else if (x.a === "fade") {
        clearInterval(fadeTimer);
        var v = 0;
        player.setVolume(0);
        if (!userMuted) player.unMute();
        fadeTimer = setInterval(function () {
          v += 10;
          try { player.setVolume(Math.min(userVol, v)); } catch (e) {}
          if (v >= userVol) clearInterval(fadeTimer);
        }, 50);
      }
    } catch (e) {}
  }

  function driftTick() {
    if (!listening || !player || !playerReady || !S || !S.play) return;
    var p = S.play, now = Date.now();
    var target = targetPos(p, relayNow());
    var ps;
    try { ps = player.getPlayerState(); } catch (e) { return; }
    if (bgOn) { try { if (ps === 1 || ps === 3) player.pauseVideo(); } catch (e) {} $("tap").hidden = true; setSync("background audio"); return; }
    if (!tapped) {                               // nothing plays before a tap; say so
      if (VID.test(p.vid || "") && p.state !== "stopped") { $("tap").hidden = false; setSync("tap to start"); }
      return;
    }
    if (userPaused) { try { if (ps === 1 || ps === 3) player.pauseVideo(); } catch (e) {} join.phase = "idle"; setSync("paused here"); return; }
    if (!VID.test(p.vid || "") || p.state === "stopped") {
      if (ps === 1 || ps === 3) player.pauseVideo();
      join.phase = "idle"; curVid = "";
      setSync("");
      return;
    }
    if (p.pv !== curVid) {
      curVid = p.pv; loadedAt = now; curRate = 1;
      $("yt-err").hidden = true;
      join = { phase: "idle", since: 0, lead: 0.3, locked: false };
    }
    if (blockedVid && p.pv !== blockedVid) blockedVid = "";
    if (blockedVid && p.pv === blockedVid) {       // this one cannot play here: stay quiet (no reloads, no overlay) until the next track
      $("tap").hidden = true;
      setSync("can't play here");
      try { if (ps === 1 || ps === 3) player.pauseVideo(); } catch (x) {}
      return;
    }
    if (join.phase === "load" && now - join.since > 6000 && ps !== 1 && ps !== 3) $("tap").hidden = false;   // nothing starts: the browser wants a tap
    else if (join.phase === "run" || ps === 1) $("tap").hidden = true;
    if (p.state === "paused" && join.phase === "run") {
      if (ps === 1 || ps === 3) player.pauseVideo();
      setSync("in sync");
      return;
    }
    if (join.phase === "run" && p.state === "playing" && (ps === 2 || ps === 5 || ps === -1 || ps === 0)) { player.playVideo(); return; }
    var cur = 0;
    try { cur = player.getCurrentTime(); } catch (e) {}
    if (join.phase === "run" && (now - seekedAt < 1500 || ps !== 1)) return;
    var r = joinStep(join, { now: now, ps: ps, cur: cur, target: target, hostPaused: p.state === "paused" });
    join = { phase: r.phase, since: r.since, lead: r.lead, locked: r.locked };
    r.acts.forEach(doAct);
    setSync(join.phase === "run" && join.locked ? "in sync" : "syncing...");
  }

  function setRate(r) {
    if (curRate === r) return true;
    try {
      var av = player.getAvailablePlaybackRates ? player.getAvailablePlaybackRates() : [];
      if (r !== 1 && av.indexOf(r) < 0) return false;
      player.setPlaybackRate(r);
      curRate = r;
      return true;
    } catch (e) { return false; }
  }

  // ---------- Terminal look: a character grid in the style of the ytm viewer, drawn from the same jam state (never a real terminal) ----------
  var term = { input: null, kind: "search", sel: 0, help: false, showResults: false };
  var look = ls("ytm_jam_look") === "terminal" ? "terminal" : "simple";
  var artCells = null, artVid = "";

  function applyLook() {
    var t = look === "terminal";
    document.body.className = t ? "term" : "";
    $("simple").hidden = t;
    $("term").hidden = !t;
    $("look").textContent = t ? "Simple" : "Terminal";
    if (t) renderTerm();
  }
  $("look").onclick = function () { look = look === "terminal" ? "simple" : "terminal"; ls("ytm_jam_look", look); applyLook(); };

  function loadArt(vid) {
    if (artVid === vid) return;
    artVid = vid; artCells = null;
    if (!VID.test(vid || "")) return;
    var im = new Image();
    im.crossOrigin = "anonymous";
    im.onload = function () {
      try {
        var w = 40, h = 11, c = document.createElement("canvas");
        c.width = w; c.height = h;
        var x = c.getContext("2d");
        x.drawImage(im, 0, 0, w, h);
        var d = x.getImageData(0, 0, w, h).data, ramp = " .:-=+*#%@", rows = [];
        for (var y = 0; y < h; y++) {
          var r = [];
          for (var i = 0; i < w; i++) {
            var k = (y * w + i) * 4, R = d[k], G = d[k + 1], B = d[k + 2];
            var l = (0.299 * R + 0.587 * G + 0.114 * B) / 255;
            r.push([ramp.charAt(Math.min(9, Math.floor(l * 10))), "rgb(" + R + "," + G + "," + B + ")"]);
          }
          rows.push(r);
        }
        if (artVid === vid) { artCells = rows; renderTerm(); }
      } catch (e) { /* a tainted canvas: the frame shows a plain logo box instead */ }
    };
    im.src = "https://i.ytimg.com/vi/" + vid + "/mqdefault.jpg";
  }

  function tlen(line) { var n = 0; for (var i = 0; i < line.length; i++) n += line[i][0].length; return n; }
  function tfit(str, w) { str = String(str); return str.length > w ? str.slice(0, Math.max(0, w - 1)) + "~" : str; }
  function T(text, cls) { return [text, cls || ""]; }

  function termLines(cols) {
    var out = [], p = (S && S.play) || {}, v = (S && S.votes) || { n: 0, needed: 0, mine: false };
    var artW = 42, hasArt = cols >= 70;
    var left = [];
    if (hasArt) {
      left.push([T("+" + "-".repeat(40) + "+", "d")]);
      for (var y = 0; y < 11; y++) {
        var row = [T("|", "d")];
        if (artCells) artCells[y].forEach(function (c) { row.push(T(c[0], c[1])); });
        else row.push(T(y === 5 ? "               ytm jam               " .slice(0, 40).padEnd(40) : " ".repeat(40), "d"));
        row.push(T("|", "d"));
        left.push(row);
      }
      left.push([T("+" + "-".repeat(40) + "+", "d")]);
    }
    var rw = cols - (hasArt ? artW + 3 : 0) - 1;
    var right = [];
    right.push([T("jam " + code, "c")]);
    right.push([T(tfit(p.vid ? (p.title || p.vid) : "Nothing playing", rw), "b")]);
    right.push([T(tfit(p.artist || "", rw))]);
    right.push([T("")]);
    var pos = targetPos(p, relayNow()), dur = p.dur || 0;
    var bw = Math.max(4, rw - 14), fill = dur ? Math.floor(bw * Math.min(1, pos / dur)) : 0;
    right.push([T(fmtTime(pos) + " [" + "=".repeat(Math.max(0, fill - 1)) + (fill ? ">" : "") + "-".repeat(bw - fill) + "] " + fmtTime(dur))]);
    var st = (p.state === "paused" ? "PAUSED" : p.state === "stopped" ? "STOPPED" : "PLAYING");
    right.push([T(st + "   ", "g"), T(((S && S.host_online) === false ? "host offline   " : "")), T(listening && !tapped ? "press space (or tap here) to start" : join.phase === "run" && join.locked ? "in sync" : (listening ? "syncing..." : "not listening"), listening && tapped && join.phase === "run" && join.locked ? "g" : "y"),
                T(v.needed ? "   skip votes " + v.n + "/" + v.needed + (v.mine ? " (yours)" : "") : "")]);
    var q = (S && S.queue) || [], cur = curIndex();
    var nx = q[cur + 1];
    right.push([T(tfit("next: " + (nx ? (nx.title || nx.id) : "(end of queue)"), rw), "d")]);
    right.push([T(tfit("in the jam: " + ((S && S.members) || []).map(function (m) { return m.name; }).join(", "), rw), "d")]);
    var n = Math.max(left.length, right.length);
    for (var i = 0; i < n; i++) {
      var l = left[i] || [T(" ".repeat(hasArt ? artW : 0))];
      out.push(hasArt ? l.concat([T("   ")], right[i] || []) : (right[i] || []));
    }
    out.push([T("")]);
    var rows = Math.max(6, Math.floor(window.innerHeight / 18) - n - 6);
    if (term.showResults && lastResults.length) {
      out.push([T("Results (j/k move, Enter adds, Esc closes)", "b")]);
      lastResults.slice(0, rows).forEach(function (it, i) {
        out.push([T(tfit((i === term.sel ? "> " : "  ") + (i + 1) + " " + (it.title || it.id) + (it.artist ? " - " + it.artist : ""), cols - 1), i === term.sel ? "sel" : "")]);
      });
    } else {
      out.push([T("Up next: " + Math.max(0, q.length - cur - 1) + " track(s)" + (isRadio() ? "   RADIO: " + (S.settings.station || "station") : ""), "b")]);
      q.slice(cur + 1, cur + 1 + rows).forEach(function (it, i) {
        out.push([T(tfit("  " + (cur + 2 + i) + " " + (it.title || it.id) + (it.artist ? " - " + it.artist : "") + "   " + whoAdded(it), cols - 1))]);
      });
      waiting.forEach(function (w) { out.push([T(tfit("    " + (w.title || w.id) + (isRadio() ? "   request waiting" : "   waiting for host"), cols - 1), "d")]); });
    }
    if (term.help) {
      var h = ["Keys", "  space   play / mute", "  n       vote to skip", "  /       search          a   ask the host's AI", "  x       remove a song: type its number (the host decides if it is not yours)", "  b       background audio on / off (when the host allows it)", "  j k     move in results; Enter adds", "  v       Simple look", "  ?       close this", "Only jam state is shown here, never a real terminal."];
      out.push([T("")]);
      out.push([T("+" + "-".repeat(56) + "+", "d")]);
      h.forEach(function (x) { out.push([T("| ", "d"), T(x.padEnd(55).slice(0, 55)), T("|", "d")]); });
      out.push([T("+" + "-".repeat(56) + "+", "d")]);
    }
    out.push([T("")]);
    if (term.input !== null) out.push([T((term.kind === "ask" ? "ask> " : term.kind === "remove" ? "remove #> " : "search> "), "c"), T(term.input + "_")]);
    else if (termNote) out.push([T(termNote, "y")]);
    else out.push([T("")]);
    var keys = [["space", "play/mute"], ["n", "skip vote"], ["/", "search"], ["a", "ask"], ["x", "remove"], ["b", "bg audio"], ["?", "help"], ["v", "simple"]];
    var foot = [];
    keys.forEach(function (k) { var sp = T(cols < 60 ? k[0] + " " + k[1].split("/")[0].slice(0, 4) + " " : k[0] + " " + k[1] + "  ", "d k"); sp.push(k[0]); foot.push(sp); });
    out.push(foot);
    return out;
  }

  function renderTerm() {
    if (look !== "terminal" || !S || $("v-main").hidden) return;
    var pre = $("term");
    var probe = pre._cw || (function () { var s = el("span", "", "0000000000"); pre.appendChild(s); var w = s.getBoundingClientRect().width / 10; pre.textContent = ""; return (pre._cw = w || 8); })();
    var cols = Math.max(40, Math.min(104, Math.floor((pre.parentNode.clientWidth || window.innerWidth) / probe) - 1));
    loadArt((S.play && S.play.vid) || "");
    var lines = termLines(cols);
    pre.textContent = "";
    lines.forEach(function (line) {
      line.forEach(function (seg) {
        var sp = document.createElement("span");
        sp.textContent = seg[0];
        var cls = seg[1] || "";
        if (cls.indexOf("rgb(") === 0) sp.style.color = cls; else if (cls) sp.className = cls;
        if (seg[2]) sp.onclick = function () { termKey(seg[2] === "space" ? " " : seg[2]); };
        pre.appendChild(sp);
      });
      pre.appendChild(document.createTextNode("\n"));
    });
  }
  setInterval(function () { if (look === "terminal") renderTerm(); }, 500);

  function termKey(k) {
    termNote = "";
    if (k === " ") $("b-listen").click();
    else if (k === "n") $("b-vote").click();
    else if (k === "/" || k === "a") {
      term.input = ""; term.kind = k === "a" ? "ask" : "search"; $("tin").value = ""; $("tin").focus();
    } else if (k === "b") {
      if (S && S.settings && S.settings.audio) { bgSet(!bgOn); termNote = bgOn ? "background audio on (the YouTube player is paused)" : "background audio off"; }
      else termNote = "the host has not turned background audio on";
    } else if (k === "x") {
      term.input = ""; term.kind = "remove"; $("tin").value = ""; $("tin").focus();
    } else if (k === "?") term.help = !term.help;
    else if (k === "v") { look = "simple"; ls("ytm_jam_look", look); applyLook(); return; }
    else if (k === "Escape") { term.help = false; term.showResults = false; }
    else if ((k === "j" || k === "ArrowDown") && lastResults.length) term.sel = Math.min(lastResults.length - 1, term.sel + 1);
    else if ((k === "k" || k === "ArrowUp") && lastResults.length) term.sel = Math.max(0, term.sel - 1);
    else if (k === "Enter" && term.showResults && lastResults[term.sel]) {
      var fake = { textContent: "", disabled: false }, it = lastResults[term.sel];
      if (S && S.settings && !S.settings.add) termNote = "The host is not taking requests right now";
      else { addSong(it, fake); termNote = "adding: " + (it.title || it.id); }
    }
    renderTerm();
  }
  function termInputKey(e) {
    if (e.key === "Enter") {
      var text = term.input.trim(); term.input = null; $("tin").blur();
      if (text && term.kind === "remove") {
        var rn = parseInt(text, 10), rq = (S && S.queue) || [];
        if (rn >= 1 && rn <= rq.length) { if (removeSong(rn - 1, rq[rn - 1])) termNote = "asking to remove entry " + rn + "..."; }
        else termNote = "no queue entry " + text;
      } else if (text) { mode = term.kind; $("q").value = text; go(); termNote = mode === "ask" ? "asking the host's AI..." : "searching..."; }
      e.preventDefault();
    } else if (e.key === "Escape") { term.input = null; $("tin").blur(); e.preventDefault(); }
    renderTerm();
  }
  $("term").onclick = function () { if (listening && !tapped) $("b-listen").click(); };
  $("tin").oninput = function () { if (term.input !== null) { term.input = $("tin").value.slice(0, 120); renderTerm(); } };
  $("tin").onkeydown = termInputKey;
  document.addEventListener("keydown", function (e) {
    if (look !== "terminal" || $("v-main").hidden || term.input !== null || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target && e.target.tagName === "INPUT") return;
    var k = e.key;
    if ([" ", "n", "/", "a", "x", "b", "?", "v", "Escape", "j", "k", "ArrowDown", "ArrowUp", "Enter"].indexOf(k) >= 0) { e.preventDefault(); termKey(k); }
  });
  applyLook();

  connect();
})();
`;

export const GUEST_PAGE =
  '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=device-width,initial-scale=1">' +
  '<meta name="referrer" content="strict-origin-when-cross-origin"><meta name="color-scheme" content="dark">' +
  "<title>ytm jam</title><style>" + CSS + "</style></head><body>" + BODY +
  "<script>" + PURE_JS + APP_JS + "</script></body></html>";
