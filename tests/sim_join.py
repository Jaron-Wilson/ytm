"""Counts the seeks a joining follower makes with a slow player (the file takes 300 ms to load and each IPC call 20 ms).
Usage: python tests/sim_join.py [folder with the ytm.py to test]   prints the number of seek commands."""
import sys
import time
from pathlib import Path

root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root))
import ytm  # noqa: E402

import os
LOAD_S, IPC_S = float(os.environ.get("LOAD_S", "0.3")), 0.02
M = {"loaded_at": None, "pos0": 0.0, "paused": True, "seeks": [], "speed": 1.0, "resumed": 0.0, "q": [], "idx": 0}


def pos():
    if M["loaded_at"] is None or time.time() < M["loaded_at"]:
        return None
    return M["pos0"] + (0 if M["paused"] else (time.time() - M["resumed"]) * M["speed"])


def ipc(cmd, *a, **k):
    time.sleep(IPC_S)
    c = cmd[0]
    if c == "get_property":
        n = cmd[1]
        if n == "time-pos":
            return pos()
        if n == "pause":
            return M["paused"]
        if n == "paused-for-cache":
            return False
        return {"playlist-pos": M["idx"], "playlist-count": len(M["q"]), "idle-active": False}.get(n)
    if c == "seek":
        M["seeks"].append(cmd[1])
        M["pos0"], M["resumed"] = cmd[1], time.time()
    elif c == "set_property" and cmd[1] == "pause":
        if M["paused"] and not cmd[2]:
            M["resumed"] = time.time()
        elif not M["paused"] and cmd[2]:
            M["pos0"] = pos() or M["pos0"]
        M["paused"] = cmd[2]
    elif c == "set_property" and cmd[1] == "speed":
        M["speed"] = cmd[2]
    return None


def load(items, mode, plist="", shuffle=False, start=None, **k):
    time.sleep(IPC_S)
    M["q"], M["idx"], M["pos0"] = [i["id"] for i in items], start[0], start[1]
    M["loaded_at"] = M["resumed"] = time.time() + LOAD_S
    M["paused"] = True


ytm.ipc, ytm.load, ytm.mark_pause = ipc, load, lambda *a: None
ytm.dlog = lambda *a: None
ytm.jam_local = lambda props: {"queue": [{"id": i} for i in M["q"]], "index": M["idx"], "state": "playing", "pos": pos() or 0.0, "dur": 200.0, "title": "", "vid": ""}
ytm.JAM["offset"] = 0.0
ytm.jam_latency = lambda: 0.0
view = {"role": "member", "index": 0, "queue": [{"id": "aaaaaaaaaaa", "title": "x"}, {"id": "bbbbbbbbbbb", "title": "y"}],
        "state": {"state": "playing", "pos": 30.0, "t": time.time(), "vid": "aaaaaaaaaaa"}}
for _ in range(12):                                    # about 12 polls of the follower loop
    ytm.jam_follow(view, {})
    time.sleep(0.5)
print(len(M["seeks"]))
