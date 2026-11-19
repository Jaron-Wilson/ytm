// The guest page, one self-contained HTML document served at /r/<code>.
// All relay and user text is written with textContent only. The page loads one
// external script, the YouTube IFrame API, and only after the user taps
// "Listen along".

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
  // err = player position minus target position, in seconds
  var a = Math.abs(err);
  if (a < 0.15) return { kind: "none", rate: 1 };
  if (a < 1) return { kind: "rate", rate: err > 0 ? 0.95 : 1.05 };
  return { kind: "seek", rate: 1 };
}
function fmtTime(s) {
  s = Math.max(0, Math.floor(s || 0));
  var m = Math.floor(s / 60), r = s % 60;
  return m + ":" + (r < 10 ? "0" : "") + r;
}
`;

const CSS = String.raw`
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#0f1115;color:#e8eaed;font:16px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:640px;margin:0 auto;padding:16px 16px 48px}
h1{font-size:20px;margin:8px 0}
h2{font-size:15px;margin:20px 0 8px;color:#9aa0a6;text-transform:uppercase;letter-spacing:.06em}
.code{font-family:ui-monospace,Menlo,Consolas,monospace;letter-spacing:.12em;color:#8ab4f8}
button,input[type=text]{font:inherit;color:inherit}
button{min-height:48px;min-width:48px;padding:0 18px;border-radius:12px;border:0;background:#2a2f3a;cursor:pointer}
button.primary{background:#3b82f6;color:#fff;font-weight:600}
button.danger{background:#3a2227;color:#ffb4b4}
button:disabled{opacity:.5}
input[type=text]{width:100%;min-height:48px;padding:0 14px;border-radius:12px;border:1px solid #3a4150;background:#171a21}
label.chk{display:flex;align-items:center;gap:12px;min-height:48px}
label.chk input{width:24px;height:24px}
.card{background:#171a21;border-radius:14px;padding:14px;margin:12px 0}
.row{display:flex;gap:8px;align-items:center}
.row>input{flex:1}
.muted{color:#9aa0a6;font-size:14px}
.title{font-size:20px;font-weight:600;word-break:break-word}
.bar{height:8px;background:#2a2f3a;border-radius:4px;overflow:hidden;margin:12px 0 4px}
.fill{height:100%;width:0;background:#3b82f6}
.times{display:flex;justify-content:space-between}
ul{list-style:none;margin:0;padding:0}
li.item{display:flex;gap:8px;align-items:center;min-height:56px;padding:6px 0;border-bottom:1px solid #232834}
li.item .txt{flex:1;min-width:0}
li.item .t{word-break:break-word}
li.item.cur{border-left:4px solid #3b82f6;padding-left:8px;background:#1b2130}
.tag{font-size:12px;color:#8ab4f8;text-transform:uppercase}
a{color:#8ab4f8}
#toast{position:fixed;left:12px;right:12px;bottom:12px;background:#3a2227;color:#ffd6d6;padding:12px;border-radius:12px;display:none}
.note{font-size:13px;color:#9aa0a6}
.names span{display:inline-block;background:#232834;border-radius:999px;padding:6px 12px;margin:0 6px 6px 0}
#yt{width:100%;aspect-ratio:16/9;max-height:240px;background:#000;border-radius:12px;overflow:hidden}
`;

const BODY = String.raw`
<main>
<h1>Jam <span class="code" id="code"></span></h1>

<section id="v-join" hidden>
  <div class="card">
    <label for="name" class="muted">Your display name</label>
    <input type="text" id="name" maxlength="24" autocomplete="nickname" placeholder="Name">
    <label class="chk"><input type="checkbox" id="c-listen" checked> Listen along</label>
    <label class="chk"><input type="checkbox" id="c-add" checked> Add songs</label>
    <button class="primary" id="b-join" style="width:100%">Request to join</button>
  </div>
</section>

<section id="v-wait" hidden>
  <div class="card"><div class="title">Waiting for the host to accept</div><div class="muted">Keep this page open.</div>
  <button id="b-cancel" style="margin-top:12px">Cancel</button></div>
</section>

<section id="v-end" hidden>
  <div class="card"><div class="title" id="end-msg"></div></div>
</section>

<section id="v-main" hidden>
  <div class="card">
    <div class="tag" id="np-tag">Now playing</div>
    <div class="title" id="np-title"></div>
    <div class="muted" id="np-artist"></div>
    <div class="bar"><div class="fill" id="np-fill"></div></div>
    <div class="times muted"><span id="np-pos">0:00</span><span id="np-dur">0:00</span></div>
    <div class="muted" id="host-off" hidden>The host is offline right now.</div>
    <div style="margin-top:8px"><a id="np-link" target="_blank" rel="noopener noreferrer" hidden>Open in YouTube Music</a></div>
  </div>

  <div class="card" id="listen-card" hidden>
    <button class="primary" id="b-listen" style="width:100%">Listen along</button>
    <div id="yt-wrap" hidden><div id="yt"></div></div>
    <div id="yt-err" class="muted" hidden></div>
    <p class="note">Honest limits: some videos do not allow embedding. Without YouTube Premium you may hear ads, which breaks sync for that track. Phones may need a tap to start audio. Sync is approximate, about a second.</p>
  </div>

  <div class="row" style="margin:12px 0">
    <button id="b-vote" style="flex:1"></button>
    <button id="b-leave" class="danger">Leave</button>
  </div>

  <h2>In the jam</h2>
  <div class="names" id="members"></div>

  <div id="search-card">
    <h2>Add a song</h2>
    <div class="row"><input type="text" id="q" maxlength="100" placeholder="Search songs" enterkeyhint="search"><button id="b-search" class="primary">Search</button></div>
    <ul id="results"></ul>
    <h2>Ask the host</h2>
    <div class="row"><input type="text" id="ask-q" maxlength="120" placeholder="e.g. calm piano to read to"><button id="b-ask">Ask</button></div>
    <p class="muted">The host's AI suggests songs, and the host approves them before anything plays.</p>
  </div>

  <h2>Queue</h2>
  <ul id="queue"></ul>
  <div class="muted" id="queue-empty" hidden>The queue is empty.</div>
</main>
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
  function show(id) {
    ["v-join", "v-wait", "v-end", "v-main"].forEach(function (v) { $(v).hidden = v !== id; });
  }
  function ended(msg) {
    wantOpen = false;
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
  var addButtons = [];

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
      if (tok || joining) sendHello(tok);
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

  function sendHello(tok) {
    var m = { t: "hello", name: ($("name").value || ls("ytm_jam_name") || "").slice(0, 24), mode: myMode };
    if (tok) m.token = tok;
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
      case "results": renderResults(m); break;
      case "ack":
        if (m.what === "add") { var b = addButtons.shift(); if (b) { b.textContent = "Added"; b.disabled = true; } }
        if (m.what === "ask") toast("Your request reached the host.");
        break;
      case "error":
        var b2 = addButtons.shift();
        if (b2) { b2.textContent = "Add"; b2.disabled = false; }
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
  function onState(m) {
    if (m.light) {
      if (!S) return;
      S.play = m.play; S.host_online = m.host_online;
      renderNow();
      return;
    }
    if (S && typeof m.v === "number" && typeof S.v === "number" && m.v < S.v && m.v > S.v - 1e6) return;
    S = m;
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

  function renderAll() {
    renderNow();
    var mem = $("members");
    mem.textContent = "";
    (S.members || []).forEach(function (x) {
      var s = el("span", "", x.name + (x.mode === "queue" ? " (queue)" : x.mode === "listen" ? " (listening)" : ""));
      mem.appendChild(s);
    });
    var q = $("queue");
    q.textContent = "";
    var cur = curIndex();
    (S.queue || []).forEach(function (it, i) {
      var li = el("li", "item" + (i === cur ? " cur" : ""));
      var txt = el("div", "txt");
      txt.appendChild(el("div", "t", it.title || it.id));
      var sub = (it.artist || "") + (it.artist ? " - " : "") + (it.by ? "added by " + it.by : "from the host");
      txt.appendChild(el("div", "muted", sub));
      li.appendChild(txt);
      if (i === cur) li.appendChild(el("span", "tag", "now"));
      q.appendChild(li);
    });
    $("queue-empty").hidden = (S.queue || []).length > 0;
    var v = S.votes || { n: 0, needed: 0, mine: false };
    var vb = $("b-vote");
    vb.textContent = (v.mine ? "Voted skip" : "Vote skip") + " (" + v.n + "/" + v.needed + ")";
    $("search-card").hidden = !(S.settings && S.settings.add) || myMode === "listen";
    $("listen-card").hidden = !(S.settings && S.settings.listen);
    if ($("listen-card").hidden) stopListening();
  }

  function renderNow() {
    if (!S || !S.play) return;
    var p = S.play;
    $("np-title").textContent = p.vid ? (p.title || p.vid) : "Nothing playing";
    $("np-artist").textContent = p.artist || "";
    $("np-tag").textContent = p.state === "paused" ? "Paused" : p.state === "stopped" ? "Stopped" : "Now playing";
    $("host-off").hidden = !!S.host_online;
    var link = $("np-link");
    if (VID.test(p.vid || "")) {
      link.href = "https://music.youtube.com/watch?v=" + p.vid;
      link.hidden = false;
    } else link.hidden = true;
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

  function renderResults(m) {
    if (m.rid !== lastRid) return;
    var ul = $("results");
    ul.textContent = "";
    var items = Array.isArray(m.items) ? m.items : [];
    if (!items.length) { ul.appendChild(el("li", "muted", "No results.")); return; }
    items.forEach(function (it) {
      if (!it || !VID.test(String(it.id))) return;
      var li = el("li", "item");
      var txt = el("div", "txt");
      txt.appendChild(el("div", "t", String(it.title || it.id)));
      txt.appendChild(el("div", "muted", String(it.artist || "") + (it.duration ? " - " + fmtTime(it.duration) : "")));
      li.appendChild(txt);
      var b = el("button", "", "Add");
      b.onclick = function () {
        b.disabled = true; b.textContent = "Adding";
        addButtons.push(b);
        send({ t: "add", vid: it.id, title: String(it.title || ""), artist: String(it.artist || "") });
      };
      li.appendChild(b);
      ul.appendChild(li);
    });
  }

  // ---------- actions ----------
  var lastRid = "";
  function doSearch() {
    var q = $("q").value.trim();
    if (!q) return;
    lastRid = Math.random().toString(36).slice(2, 10);
    $("results").textContent = "";
    $("results").appendChild(el("li", "muted", "Searching..."));
    send({ t: "search", q: q.slice(0, 100), rid: lastRid });
  }
  $("b-search").onclick = doSearch;
  $("q").onkeydown = function (e) { if (e.key === "Enter") doSearch(); };
  $("b-ask").onclick = function () {
    var t = $("ask-q").value.trim();
    if (!t) return;
    send({ t: "ask", text: t.slice(0, 120) });
    $("ask-q").value = "";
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
  };
  $("name").value = ls("ytm_jam_name") || "";

  // ---------- listen along ----------
  var player = null, playerReady = false, listening = false, curVid = "", loadedAt = 0, seekedAt = 0, apiLoading = false;
  var driftTimer = 0, curRate = 1;

  function stopListening() {
    listening = false;
    clearInterval(driftTimer);
    if (player && player.destroy) { try { player.destroy(); } catch (e) {} }
    player = null; playerReady = false; curVid = "";
    $("yt-wrap").hidden = true;
    $("yt-err").hidden = true;
    var b = $("b-listen");
    if (b) b.textContent = "Listen along";
    // the destroyed player removes its target node, so put it back
    if (!$("yt")) { var d = el("div"); d.id = "yt"; $("yt-wrap").appendChild(d); }
  }

  $("b-listen").onclick = function () {
    if (listening) { stopListening(); return; }
    listening = true;
    $("b-listen").textContent = "Stop listening";
    $("yt-wrap").hidden = false;
    if (window.YT && window.YT.Player) makePlayer();
    else if (!apiLoading) {
      apiLoading = true;
      window.onYouTubeIframeAPIReady = function () { if (listening) makePlayer(); };
      var s = document.createElement("script");
      s.src = "https://www.youtube.com/iframe_api";
      document.head.appendChild(s);
    }
  };

  function makePlayer() {
    if (player || !S || !S.play) return;
    var vid = VID.test(S.play.vid || "") ? S.play.vid : undefined;
    player = new YT.Player("yt", {
      videoId: vid,
      playerVars: { playsinline: 1, controls: 0, rel: 0, modestbranding: 1, disablekb: 1 },
      events: {
        onReady: function () { playerReady = true; curVid = vid || ""; loadedAt = Date.now(); },
        onError: onPlayerError
      }
    });
    clearInterval(driftTimer);
    driftTimer = setInterval(driftTick, 500);
  }

  function onPlayerError(e) {
    var c = e && e.data;
    var box = $("yt-err");
    box.textContent = "";
    var vid = S && S.play && S.play.vid;
    if (c === 101 || c === 150) box.appendChild(document.createTextNode("This video cannot be played here: "));
    else box.appendChild(document.createTextNode("This video could not be played here: "));
    if (vid && VID.test(vid)) {
      var a = el("a", "", "open in YouTube Music");
      a.href = "https://music.youtube.com/watch?v=" + vid;
      a.target = "_blank"; a.rel = "noopener noreferrer";
      box.appendChild(a);
    }
    box.hidden = false;
  }

  function driftTick() {
    if (!listening || !player || !playerReady || !S || !S.play) return;
    var p = S.play, now = Date.now();
    var target = targetPos(p, relayNow());
    var ps;
    try { ps = player.getPlayerState(); } catch (e) { return; }
    if (!VID.test(p.vid || "") || p.state === "stopped") {
      if (ps === 1 || ps === 3) player.pauseVideo();
      return;
    }
    if (p.vid !== curVid) {
      curVid = p.vid; loadedAt = now; curRate = 1;
      $("yt-err").hidden = true;
      player.loadVideoById({ videoId: p.vid, startSeconds: target });
      if (p.state === "paused") setTimeout(function () { try { player.pauseVideo(); } catch (e) {} }, 300);
      return;
    }
    if (p.state === "paused") {
      if (ps === 1 || ps === 3) player.pauseVideo();
      return;
    }
    if (ps === 2 || ps === 5 || ps === -1 || ps === 0) { player.playVideo(); return; }
    if (ps !== 1) return;
    if (now - loadedAt < 2500 || now - seekedAt < 2500) return;
    var err = player.getCurrentTime() - target;
    var act = driftAction(err);
    if (act.kind === "seek") {
      player.seekTo(target, true); seekedAt = now; setRate(1);
    } else if (act.kind === "rate") {
      if (!setRate(act.rate) && Math.abs(err) > 0.5) { player.seekTo(target, true); seekedAt = now; }
    } else setRate(1);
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

  connect();
})();
`;

export const GUEST_PAGE =
  '<!doctype html><html lang="en"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=device-width,initial-scale=1">' +
  '<meta name="referrer" content="no-referrer"><meta name="color-scheme" content="dark">' +
  "<title>ytm jam</title><style>" + CSS + "</style></head><body>" + BODY +
  "<script>" + PURE_JS + APP_JS + "</script></body></html>";
