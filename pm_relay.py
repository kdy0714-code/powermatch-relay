# -*- coding: utf-8 -*-
"""원격 대결 중계 서버.

여러 곳의 PowerMatch 가 이 서버에 1초마다 자기 상태를 보내고, 방 전체 상태를 받아 간다.
표준 라이브러리만 쓴다. 보통 127.0.0.1 에만 열어 두고 터널(Tailscale Funnel, Cloudflare)로 바깥에 내보낸다.

    python pm_relay.py --port 8770 --key 우리가게
"""
import argparse
import json
import math
import os
import random
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pm_rules

RELAY_VERSION = 7
# 이보다 낮은 앱은 방을 만들거나 들어갈 수 없다(앱이 버전을 보내지 않은 아주 오래된 앱은 막지 않는다).
MIN_CLIENT = {"pc": "3.12.3", "phone": "0.5.2"}
HOST_AWAY = 20                      # 방장이 이 시간(초) 넘게 소식이 없으면 다른 온라인 참가자에게 방장을 넘긴다
SNAP_KEEP = 15 * 60                 # 서버를 다시 켠 뒤 이 시간(초) 안에 소식이 있던 대기실만 되살린다
MAX_ROOMS = 50
MAX_PEOPLE = pm_rules.SHARED["max_people"]
MAX_BODY = 3 * 1024 * 1024          # 코스 데이터 포함
LIB_BODY = 12 * 1024 * 1024         # 공유함에 올리는 기록 하나
LIB_MAX_ITEMS = 600
LIB_MAX_BYTES = 300 * 1024 * 1024
LIB_KINDS = ("course", "ride", "race")
LOBBY_TTL = 3 * 3600                # 시작하지 않은 방은 3시간 뒤 정리
GHOST_TTL = 60                      # 모두 사라진 대기실은 1분 뒤 정리(방장이 창을 그냥 닫은 경우)
DONE_TTL = 40 * 60                  # 끝난 방은 40분 보관
OFFLINE = pm_rules.SHARED["offline_sec"]                        # 이 시간(초) 동안 소식이 없으면 연결 끊김
GIVE_UP = pm_rules.SHARED["give_up_sec"]                        # 경주 중 이 시간 동안 소식이 없으면 기권 처리
COUNTDOWN = pm_rules.SHARED["countdown_sec"]
TRACE_EVERY = pm_rules.SHARED["trace_every_sec"]
KINDS = tuple(pm_rules.KINDS)
STATE_KEYS = ("d", "v", "pw", "wkg", "cad", "avg", "wkg_avg", "max", "kj", "zin", "zstate", "grade", "pct", "hr",
              "hr_avg", "t", "pts", "streak", "best_streak", "tz", "sp_now", "delay", "gain")
COLORS = ["#3987e5", "#d95926", "#2fa36b", "#a55bd6", "#c99a06", "#0f9fb0", "#d0457f", "#6b7a8f"]
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # 헷갈리는 글자(0,O,1,I) 제외


def _num(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(v):
        return default
    return max(lo, min(hi, v))


def _clean_course(c):
    """방장이 보낸 코스에서 경주에 필요한 값만 검사해 남긴다."""
    if not isinstance(c, dict):
        raise ValueError("코스 데이터가 없습니다.")
    if c.get("flat"):
        return {"flat": True, "dist": round(_num(c.get("dist"), 200, 400000, 10000), 1),
                "name": str(c.get("name") or "평지")[:40], "ascent": 0}
    step = _num(c.get("step"), 1, 100, 10)
    ele, grade = c.get("ele"), c.get("grade")
    if not (isinstance(ele, list) and isinstance(grade, list) and 50 <= len(ele) == len(grade) <= 40000):
        raise ValueError("코스 데이터가 올바르지 않습니다.")
    ele = [round(_num(x, -500, 9000, 0), 1) for x in ele]
    grade = [round(_num(x, -20, 20, 0), 1) for x in grade]
    mp = c.get("map") if isinstance(c.get("map"), list) else []
    mp = [[_num(p[0], -90, 90, 0), _num(p[1], -180, 180, 0)] for p in mp[:5000]
          if isinstance(p, list) and len(p) == 2]
    return {"step": step, "dist": round(min(_num(c.get("dist"), 500, 400000, 0), (len(ele) - 1) * step + step), 1),
            "ele": ele, "grade": grade, "map": mp, "ascent": int(_num(c.get("ascent"), 0, 20000, 0)),
            "name": str(c.get("name") or "코스")[:40]}


class Library:
    """공유함: 서버 열쇠가 같은 사람끼리 코스·주행 기록·대결 기록을 나눈다. 서버 PC의 폴더에 보관한다."""

    def __init__(self, folder, log=print):
        self.dir = folder
        self.log = log
        self.lock = threading.Lock()
        self.admin = secrets.token_urlsafe(24)       # 서버를 켠 PowerMatch 만 아는 관리자 열쇠
        self.index = []
        if folder:
            os.makedirs(folder, exist_ok=True)
            try:
                with open(os.path.join(folder, "index.json"), "r", encoding="utf-8") as f:
                    self.index = [m for m in json.load(f) if isinstance(m, dict) and m.get("id")]
            except Exception:
                self.index = []

    def _save(self):
        if not self.dir:
            return
        tmp = os.path.join(self.dir, "index.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.index, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(self.dir, "index.json"))

    @staticmethod
    def _pub(m):
        return {k: v for k, v in m.items() if k != "owner_token"}

    def handle(self, op, b):
        with self.lock:
            if op == "list":
                tok = str(b.get("owner_token") or "")
                adm = bool(b.get("admin")) and secrets.compare_digest(str(b.get("admin")), self.admin)
                return {"items": [dict(self._pub(m), mine=bool(tok) and secrets.compare_digest(tok, m["owner_token"]))
                                  for m in self.index], "admin": adm}
            if op == "put":
                kind = b.get("kind")
                if kind not in LIB_KINDS:
                    raise ValueError("공유할 수 없는 종류입니다.")
                data = b.get("data")
                if not isinstance(data, dict):
                    raise ValueError("공유할 내용이 없습니다.")
                raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                tok = str(b.get("owner_token") or "")
                if len(tok) < 16:
                    raise ValueError("올린 사람 표시가 올바르지 않습니다.")
                ref = str(b.get("ref") or "")[:80]
                old = next((m for m in self.index if ref and m.get("ref") == ref and m.get("owner_token") == tok), None)
                if old is not None:                  # 같은 기록을 다시 올리면 바꿔 넣는다
                    self._drop(old)
                if len(self.index) >= LIB_MAX_ITEMS or sum(m.get("size", 0) for m in self.index) + len(raw) > LIB_MAX_BYTES:
                    raise ValueError("공유함이 가득 찼습니다. 서버를 연 사람에게 오래된 것을 지워 달라고 해 주세요.")
                iid = "s%d%s" % (int(time.time() * 1000), secrets.token_hex(2))
                m = {"id": iid, "kind": kind, "ref": ref, "owner": str(b.get("owner") or "?")[:24],
                     "owner_token": tok, "title": str(b.get("title") or "")[:80], "size": len(raw),
                     "date": time.strftime("%Y-%m-%d %H:%M"), "meta": b.get("meta") if isinstance(b.get("meta"), dict) else {}}
                if self.dir:
                    with open(os.path.join(self.dir, iid + ".json"), "wb") as f:
                        f.write(raw)
                else:
                    m["_data"] = data
                self.index.insert(0, m)
                self._save()
                self.log("공유함에 올림: %s · %s (%s)" % (kind, m["title"], m["owner"]))
                return {"ok": True, "id": iid}
            if op == "get":
                m = next((x for x in self.index if x["id"] == b.get("id")), None)
                if m is None:
                    raise ValueError("공유함에서 찾지 못했습니다. 이미 내려간 것 같습니다.")
                if "_data" in m:
                    data = m["_data"]
                else:
                    with open(os.path.join(self.dir, m["id"] + ".json"), "r", encoding="utf-8") as f:
                        data = json.load(f)
                return {"item": self._pub(dict(m, _data=None)), "data": data}
            if op == "del":
                m = next((x for x in self.index if x["id"] == b.get("id")), None)
                if m is None:
                    return {"ok": True}
                tok = str(b.get("owner_token") or "")
                adm = str(b.get("admin") or "")
                if not (secrets.compare_digest(tok, m["owner_token"]) or (adm and secrets.compare_digest(adm, self.admin))):
                    raise ValueError("올린 사람이나 서버를 연 사람만 내릴 수 있습니다.")
                self._drop(m)
                self._save()
                return {"ok": True}
            raise ValueError("알 수 없는 요청입니다.")

    def _drop(self, m):
        self.index = [x for x in self.index if x["id"] != m["id"]]
        if self.dir:
            try:
                os.remove(os.path.join(self.dir, m["id"] + ".json"))
            except OSError:
                pass


class Relay:
    def __init__(self, key="", log=print, state_file=None):
        self.key = key or ""
        self.log = log
        self.rooms = {}
        self.lock = threading.Lock()
        self.hits = {}
        self.state_file = state_file
        self._snap_t = 0.0
        self._load_state()

    # ---------------------------------------------------------------- 서버를 다시 켜도 대기실이 남도록 파일에 보관
    def _save_state(self, force=False):
        if not self.state_file or (not force and time.time() - self._snap_t < 3):
            return
        self._snap_t = time.time()
        try:
            keep = {c: r for c, r in self.rooms.items() if r["status"] == "lobby"}   # 경주 중·끝난 방은 되살리지 않는다
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"saved": time.time(), "rooms": keep}, f, ensure_ascii=False)
            os.replace(tmp, self.state_file)
        except Exception as e:
            self.log("방 정보 보관 실패: %r" % (e,))

    def _load_state(self):
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, encoding="utf-8") as f:
                d = json.load(f)
            now = time.time()
            if now - float(d.get("saved") or 0) > SNAP_KEEP:
                return
            for c, r in (d.get("rooms") or {}).items():
                if r.get("status") != "lobby" or not r.get("people"):
                    continue
                for q in r["people"].values():
                    q["seen"] = now                 # 다시 연결할 시간을 준다
                r["created"] = now
                self.rooms[c] = r
            if self.rooms:
                self.log("보관해 둔 대기실 %d개를 되살렸습니다." % len(self.rooms))
        except Exception as e:
            self.log("보관한 방 정보를 읽지 못했습니다: %r" % (e,))

    # ---------------------------------------------------------------- 도움
    def _code(self):
        for _ in range(100):
            c = "".join(random.choice(CODE_CHARS) for _ in range(5))
            if c not in self.rooms:
                return c
        raise ValueError("방 번호를 만들지 못했습니다.")

    def _room(self, code):
        r = self.rooms.get(str(code or "").strip().upper())
        if r is None:
            raise ValueError("방을 찾지 못했습니다. 방 번호를 확인해 주세요.")
        return r

    def _me(self, r, pid, token):
        p = r["people"].get(str(pid))
        if p is None or not secrets.compare_digest(str(token or ""), p["token"]):
            raise ValueError("이 방의 참가자가 아닙니다. 다시 들어와 주세요.")
        return p

    def _limit(self, ip, n=30):
        """같은 곳에서 방 만들기·들어가기를 너무 자주 하지 못하게 한다."""
        now = time.time()
        q = [t for t in self.hits.get(ip, []) if now - t < 60]
        if len(q) >= n:
            raise ValueError("요청이 너무 많습니다. 잠시 뒤에 다시 해 주세요.")
        q.append(now)
        self.hits[ip] = q

    def _person(self, r, nick, info):
        if len(r["people"]) >= MAX_PEOPLE:
            raise ValueError("방이 가득 찼습니다 (%d명)." % MAX_PEOPLE)
        nick = " ".join(str(nick or "").split())[:16]
        if not nick:
            raise ValueError("이름(닉네임)을 넣어 주세요.")
        if any(p["nick"] == nick for p in r["people"].values()):
            raise ValueError("같은 이름이 이미 방에 있습니다. 다른 이름을 써 주세요.")
        r["seq"] += 1
        used = {p["color"] for p in r["people"].values()}
        color = next((c for c in COLORS if c not in used), COLORS[r["seq"] % len(COLORS)])
        info = info if isinstance(info, dict) else {}
        p = {"pid": str(r["seq"]), "token": secrets.token_urlsafe(16), "nick": nick, "color": color,
             "ready": False, "seen": time.time(), "joined": time.time(), "left": False, "out": False,
             "weight": _num(info.get("weight"), 30, 200, None) if info.get("weight") else None,
             "vref": _num(info.get("vref"), 1, 30, None) if info.get("vref") else None,
             "ftp": _num(info.get("ftp"), 50, 600, None) if info.get("ftp") else None,
             "share_hr": bool(info.get("share_hr")), "state": {}, "trace": [], "finish": None, "elim": None,
             "rounds": []}
        r["people"][p["pid"]] = p
        return p

    def _cleanup(self):
        now = time.time()
        for code, r in list(self.rooms.items()):
            idle = now - max(p["seen"] for p in r["people"].values()) if r["people"] else now - r["created"]
            if (r["status"] == "finished" and now - r["ended"] > DONE_TTL) or \
               (r["status"] == "lobby" and (now - r["created"] > LOBBY_TTL or idle > GHOST_TTL)) or \
               (r["status"] != "finished" and idle > 5 * 60) or \
               idle > 2 * 3600:
                del self.rooms[code]
        for ip in list(self.hits):
            if not [t for t in self.hits[ip] if now - t < 60]:
                del self.hits[ip]

    # ---------------------------------------------------------------- 진행
    def _states(self, r):
        out = {}
        for p in r["people"].values():
            if p["pid"] in r["racers"]:
                st = dict(p["state"])
                st["finish"] = p["finish"]
                st["out"] = p.get("elim")
                st["gone"] = bool(p["out"])
                st["rounds"] = list(p.get("rounds") or [])
                out[p["pid"]] = st
        return out

    def _advance(self, r):
        now = time.time()
        for p in r["people"].values():
            p["online"] = (not p["left"]) and now - p["seen"] < OFFLINE
        h = r["people"].get(r.get("host"))
        if h is not None and (h["left"] or now - h["seen"] > HOST_AWAY):
            alive = sorted((q for q in r["people"].values() if q.get("online") and q is not h),
                           key=lambda q: q["joined"])
            if alive:                                   # 방장이 사라지면 가장 먼저 들어온 온라인 참가자가 방장
                r["host"] = alive[0]["pid"]
                self.log("방 %s 방장 이어받음: %s" % (r["code"], alive[0]["nick"]))
        if r["status"] == "countdown" and now >= r["start_at"]:
            r["status"] = "running"
        if r["status"] != "running":
            return
        el = int(now - r["start_at"])
        racers = [p for p in r["people"].values() if p["pid"] in r["racers"]]
        for p in racers:
            if p["finish"] is None and not p["out"] and (p["left"] or now - p["seen"] > GIVE_UP):
                p["out"] = True
        cfg = r["cfg"]
        if cfg["kind"] == "elim" and pm_rules.elim_due(cfg, el, r.get("last_cut", 0)):
            r["last_cut"] = el
            k = pm_rules.elim_pick(self._states(r))
            if k is not None:
                r["people"][k]["elim"] = el
                self.log("방 %s 탈락: %s" % (r["code"], r["people"][k]["nick"]))
        # 시간이 정해진 방식은 마지막 기록이 들어오도록 3초 더 기다린다
        if pm_rules.is_done(cfg, el - (3 if pm_rules.time_limit(cfg) else 0), self._states(r)) or not racers:
            self._end(r, False)

    def _end(self, r, aborted):
        r["status"] = "finished"
        r["ended"] = time.time()
        r["aborted"] = aborted
        r["final"] = self._board(r)
        self.log("방 %s 경주 끝: %s" % (r["code"], ", ".join("%d위 %s" % (b["rank"], b["nick"]) for b in r["final"])))

    def _board(self, r):
        states = self._states(r)
        kind = r["cfg"]["kind"]
        order = pm_rules.rank(kind, states)
        out = []
        lead = states[order[0]] if order else None
        for i, k in enumerate(order):
            p, st = r["people"][k], states[k]
            b = {"rank": i + 1, "pid": p["pid"], "nick": p["nick"], "color": p["color"], "online": p.get("online"),
                 "out": p["out"], "elim": p.get("elim"), "finish": p["finish"], "weight": p["weight"], "ftp": p["ftp"],
                 "rounds": st.get("rounds"), "sp_pts": st.get("sp_pts"),
                 "delay": (r.get("plan") or {}).get("delays", {}).get(k)}
            for key in STATE_KEYS:
                if key not in ("hr", "hr_avg"):
                    b[key] = st.get(key)
            if p["share_hr"]:
                b["hr"], b["hr_avg"] = st.get("hr"), st.get("hr_avg")
            if lead is not None and i > 0:
                g = pm_rules.gap_text(kind, lead, st)
                if g:
                    b["gap"] = g
            out.append(b)
        return out

    def _listing(self):
        """열린 방 목록(들어올 수 있는 방과 진행 중인 방). 방 번호는 목록에 보여 준다."""
        out = []
        for r in self.rooms.values():
            if r["status"] == "finished":
                continue
            if r["people"] and all(time.time() - p["seen"] >= OFFLINE or p["left"] for p in r["people"].values()):
                continue        # 아무도 접속해 있지 않은 방은 목록에 보이지 않는다
            host = r["people"].get(r.get("host"))
            c = r["cfg"]
            out.append({"code": r["code"], "kind": c["kind"], "ko": pm_rules.ko(c["kind"]),
                        "track": bool(pm_rules.KINDS[c["kind"]]["track"]), "status": r["status"],
                        "host": host["nick"] if host else "", "n": sum(1 for p in r["people"].values() if not p["left"]),
                        "locked": bool(r.get("password")),
                        "desc": pm_rules.describe(c, r["course"]["name"] if r["course"] and not r["course"].get("flat") else None,
                                                  r["course"]["dist"] if r["course"] else None),
                        "age": int(time.time() - r["created"])})
        out.sort(key=lambda x: (x["status"] != "lobby", x["age"]))
        return out

    def view(self, r, me=None, full=False):
        now = time.time()
        c = r["cfg"]
        v = {"code": r["code"], "status": r["status"], "kind": c["kind"], "minutes": c["minutes"],
             "zone": c["zone"], "diff": c["difficulty"], "grade": c["grade"], "host": r["host"],
             "course_name": r["course"]["name"] if r["course"] else None,
             "course_dist": r["course"]["dist"] if r["course"] else None,
             "course_ascent": r["course"]["ascent"] if r["course"] else None,
             "now": now, "start_at": r.get("start_at"), "aborted": r.get("aborted", False), "locked": bool(r.get("password")),
             "elapsed": int(now - r["start_at"]) if r["status"] == "running" else
             (int(r["ended"] - r["start_at"]) if r["status"] == "finished" and r.get("start_at") else 0),
             "people": [{"pid": p["pid"], "nick": p["nick"], "color": p["color"], "ready": p["ready"],
                         "online": p.get("online", True), "left": p["left"], "racer": p["pid"] in r["racers"],
                         "weight": p["weight"], "ftp": p["ftp"],
                         "voice": bool(p.get("voice") and now - p.get("voice_at", 0) < 6)}
                        for p in r["people"].values() if not (p["left"] and p["pid"] not in r["racers"])],
             "board": r.get("final") or (self._board(r) if r["status"] in ("running", "countdown") else []),
             "round": r["round"], "course_rev": r.get("course_rev", 0), "cfg": r["cfg"],
             "seed": (r.get("plan") or {}).get("seed", 0), "delays": (r.get("plan") or {}).get("delays", {}),
             "desc": pm_rules.describe(r["cfg"], r["course"]["name"] if r["course"] and not r["course"].get("flat") else None,
                                       r["course"]["dist"] if r["course"] else None),
             "course_flat": bool(r["course"] and r["course"].get("flat"))}
        if r["status"] == "running":
            v["phase"] = pm_rules.phase(r["cfg"], v["elapsed"], v["seed"],
                                        sum(1 for p in r["people"].values() if p["pid"] in r["racers"] and p.get("elim") is None))
        if me is not None:
            v["me"] = me["pid"]
        if full and r["course"]:
            v["course"] = r["course"]
        if r["status"] == "finished":
            v["traces"] = {p["pid"]: {"nick": p["nick"], "color": p["color"], "rows": p["trace"],
                                      "hr": p["share_hr"]}
                           for p in r["people"].values() if p["pid"] in r["racers"]}
        return v

    # ---------------------------------------------------------------- API
    @staticmethod
    def _vt(v):
        out = []
        for p in str(v).split("."):
            try:
                out.append(int(p))
            except ValueError:
                out.append(0)
        return tuple(out)

    def _check_client(self, b):
        """앱이 보낸 'pc/3.13.0' 같은 값이 최소 버전보다 낮으면 막는다."""
        cv = str(b.get("cv") or "")
        if "/" not in cv:
            return
        kind, ver = cv.split("/", 1)
        need = MIN_CLIENT.get(kind)
        if need and self._vt(ver) < self._vt(need):
            raise ValueError("앱이 너무 오래되어 대결을 할 수 없습니다. 새 버전(v%s 이상)으로 업데이트해 주세요." % need)

    def handle(self, path, b, ip):
        out = self._handle(path, b, ip)
        if path not in ("hello", "list", "sync", "voice"):
            with self.lock:
                self._save_state(True)
        elif path == "sync":
            with self.lock:
                self._save_state()
        return out

    def _handle(self, path, b, ip):
        with self.lock:
            self._cleanup()
            if path == "hello":
                return {"app": "PowerMatch relay", "relay": RELAY_VERSION, "now": time.time(),
                        "key": bool(self.key), "rooms": len(self.rooms), "lib": True}
            if path == "list":
                self._limit(ip, 120)
                return {"now": time.time(), "max": MAX_PEOPLE, "rooms": self._listing(), "min": MIN_CLIENT}
            want = None
            if path == "restore":
                # 서버가 다시 켜져 방이 사라졌을 때 앱이 같은 번호로 방을 다시 열거나 다시 들어온다
                self._check_client(b)
                code = str(b.get("code") or "").strip().upper()
                if len(code) != 5 or any(ch not in CODE_CHARS for ch in code):
                    raise ValueError("방 번호가 올바르지 않습니다.")
                if code in self.rooms:
                    path = "join"
                elif b.get("was_host") and b.get("cfg"):
                    path, want = "create", code
                else:
                    raise ValueError("방이 다시 열리기를 기다리는 중입니다.")
            if path in ("create", "join"):
                self._check_client(b)
            if path == "create":
                self._limit(ip)
                if self.key and not secrets.compare_digest(str(b.get("key") or ""), self.key):
                    raise ValueError("서버 열쇠가 맞지 않습니다. 서버를 연 사람에게 열쇠를 물어 보세요.")
                if len(self.rooms) >= MAX_ROOMS:
                    raise ValueError("서버에 방이 너무 많습니다. 잠시 뒤에 다시 해 주세요.")
                cfg = pm_rules.normalize(b.get("cfg") or b, True)
                kind = cfg["kind"]
                course = _clean_course(b.get("course")) if pm_rules.KINDS[kind]["track"] else None
                code = want or self._code()
                r = {"code": code, "course": course, "course_rev": 1, "status": "lobby", "people": {}, "seq": 0,
                     "racers": [], "created": time.time(), "round": 0, "cfg": cfg,
                     "password": str(b.get("password") or "").strip()[:12]}
                p = self._person(r, b.get("nick"), b.get("info"))
                r["host"] = p["pid"]
                self.rooms[code] = r
                self._advance(r)
                self.log("방 %s 만듦: %s, 방장 %s" % (code, kind, p["nick"]))
                return {"pid": p["pid"], "token": p["token"], "room": self.view(r, p, full=True)}
            if path == "join":
                self._limit(ip)
                r = self._room(b.get("code"))
                if r.get("password") and not secrets.compare_digest(str(b.get("password") or "").strip(), r["password"]):
                    raise ValueError("방 비밀번호가 맞지 않습니다.")
                if r["status"] != "lobby" and r["status"] != "finished":
                    raise ValueError("이미 경주가 시작된 방입니다. 끝난 뒤에 들어와 주세요.")
                old = next((q for q in r["people"].values() if q["nick"] == " ".join(str(b.get("nick") or "").split())[:16]
                            and not q.get("online", True)), None) if b.get("rejoin") else None
                if old is not None:                         # 같은 사람이 다시 들어오는 경우(연결이 끊겼다 돌아옴)
                    old["token"] = secrets.token_urlsafe(16)
                    old["left"] = False
                    old["seen"] = time.time()
                    p = old
                else:
                    p = self._person(r, b.get("nick"), b.get("info"))
                self._advance(r)
                self.log("방 %s 들어옴: %s" % (r["code"], p["nick"]))
                return {"pid": p["pid"], "token": p["token"], "room": self.view(r, p, full=True)}

            r = self._room(b.get("code"))
            p = self._me(r, b.get("pid"), b.get("token"))
            p["seen"] = time.time()
            if p["left"] and path != "leave":
                p["left"] = False
            if path == "sync":
                if p["out"] and r["status"] == "running" and p["finish"] is None:
                    p["out"] = False                 # 잠깐 끊겼다 돌아오면 계속 달린다
                self._advance(r)
                st = b.get("state")
                if isinstance(st, dict) and r["status"] == "running" and p["pid"] in r["racers"] and not p["out"]:
                    keep = {}
                    rr = st.get("rounds")
                    if isinstance(rr, list):
                        p["rounds"] = [round(_num(x, 0, 50, 0), 2) for x in rr[:10]]
                    for k in STATE_KEYS:
                        x = st.get(k)
                        if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) \
                                and abs(x) < 1e7:
                            keep[k] = round(float(x), 2)
                    if r["course"] and "d" in keep:
                        keep["d"] = min(keep["d"], r["course"]["dist"])
                    p["state"] = keep
                    if p["finish"] is None and st.get("finish") is not None:
                        p["finish"] = int(_num(st.get("finish"), 0, 6 * 3600, 0))
                    t = int(keep.get("t") or 0)
                    if t and (not p["trace"] or t - p["trace"][-1][0] >= TRACE_EVERY) and len(p["trace"]) < 5000:
                        p["trace"].append([t, keep.get("pw"), keep.get("hr") if p["share_hr"] else None,
                                           keep.get("cad"), keep.get("d"), keep.get("v")])
                    self._advance(r)
                return {"room": self.view(r, p, full=bool(b.get("full")))}
            if path == "voice":
                # 음성 대화 연결 정보(WebRTC 신호)만 전달한다. 소리는 서버를 거치지 않는다.
                p["voice"] = bool(b.get("on"))
                p["voice_at"] = time.time()
                st = b.get("st")
                if isinstance(st, dict):
                    p["vst"] = {str(k)[:12]: v for k, v in list(st.items())[:8] if v in ("ok", "try", "fail")}
                if p["voice"]:
                    for m in (b.get("out") or [])[:30]:
                        if not isinstance(m, dict):
                            continue
                        q = r["people"].get(str(m.get("to")))
                        msg = m.get("m")
                        if q is None or q is p or not isinstance(msg, str) or len(msg) > 8000:
                            continue
                        box = q.setdefault("vbox", [])
                        box.append({"from": p["pid"], "m": msg})
                        del box[:-60]
                vin = p.pop("vbox", []) if p["voice"] else []
                p.pop("vbox", None) if not p["voice"] else None
                on = [q["pid"] for q in r["people"].values()
                      if q.get("voice") and time.time() - q.get("voice_at", 0) < 6 and not q["left"]]
                vst = {q["pid"]: q.get("vst") or {} for q in r["people"].values() if q["pid"] in on}
                return {"vin": vin, "von": on, "vst": vst}
            if path == "ready":
                if r["status"] == "lobby":
                    p["ready"] = bool(b.get("ready"))
                return {"room": self.view(r, p)}
            if path == "settings":
                if p["pid"] != r["host"]:
                    raise ValueError("방장만 바꿀 수 있습니다.")
                if r["status"] not in ("lobby", "finished"):
                    raise ValueError("경주 중에는 바꿀 수 없습니다.")
                cfg = pm_rules.normalize(b.get("cfg") or dict(r["cfg"], **{k: b[k] for k in b if k in r["cfg"]}), True)
                kind = cfg["kind"]
                if pm_rules.KINDS[kind]["track"]:
                    if b.get("course"):
                        r["course"] = _clean_course(b.get("course"))
                        r["course_rev"] = r.get("course_rev", 0) + 1
                    elif not r["course"]:
                        raise ValueError("코스 정보가 없습니다.")
                else:
                    r["course"] = None
                r["cfg"] = cfg
                r["round"] += 1
                if r["status"] == "finished":
                    self._reset(r)
                for q in r["people"].values():
                    q["ready"] = False
                return {"room": self.view(r, p, full=True)}
            if path == "start":
                if p["pid"] != r["host"]:
                    raise ValueError("방장만 출발시킬 수 있습니다.")
                if r["status"] == "finished":
                    raise ValueError("「새 경주 준비」를 먼저 눌러 참가자들이 다시 준비하게 해 주세요.")
                if r["status"] != "lobby":
                    raise ValueError("이미 출발했습니다.")
                self._advance(r)
                racers = [q for q in r["people"].values() if q.get("online") and (q["ready"] or q is p)]
                if len(racers) < 2:
                    raise ValueError("준비를 마친 참가자가 두 명 이상이어야 합니다.")
                r["racers"] = [q["pid"] for q in racers]
                for q in r["people"].values():
                    q.update(state={}, trace=[], finish=None, out=False, elim=None, rounds=[])
                r["plan"] = pm_rules.plan(r["cfg"], [{"id": q["pid"], "ftp": q["ftp"], "weight": q["weight"], "vref": q.get("vref")} for q in racers])
                r["last_cut"] = 0
                r["start_at"] = time.time() + COUNTDOWN
                r["status"] = "countdown"
                r["final"] = None
                r["round"] += 1
                self.log("방 %s 출발 준비: %d명" % (r["code"], len(racers)))
                return {"room": self.view(r, p)}
            if path == "stop":
                if p["pid"] != r["host"]:
                    raise ValueError("방장만 멈출 수 있습니다.")
                if r["status"] in ("countdown", "running"):
                    self._end(r, True)
                return {"room": self.view(r, p)}
            if path == "reset":
                if p["pid"] != r["host"]:
                    raise ValueError("방장만 할 수 있습니다.")
                if r["status"] == "finished":
                    self._reset(r)
                return {"room": self.view(r, p)}
            if path == "handoff":
                if p["pid"] != r["host"]:
                    raise ValueError("방장만 넘길 수 있습니다.")
                self._advance(r)
                q = r["people"].get(str(b.get("to")))
                if q is None or q is p or q["left"] or not q.get("online"):
                    raise ValueError("지금 방에 접속해 있는 다른 참가자를 골라 주세요.")
                r["host"] = q["pid"]
                self.log("방 %s 방장 넘김: %s → %s" % (r["code"], p["nick"], q["nick"]))
                return {"room": self.view(r, p)}
            if path == "leave":
                p["left"] = True
                p["ready"] = False
                if r["status"] in ("countdown", "running") and p["pid"] in r["racers"] and p["finish"] is None:
                    p["out"] = True
                live = [q for q in r["people"].values() if not q["left"]]
                if not live:
                    del self.rooms[r["code"]]
                    return {"ok": True}
                if r["host"] == p["pid"]:
                    r["host"] = live[0]["pid"]      # 방장이 나가면 다음 사람이 방장
                self._advance(r)
                return {"ok": True}
            raise ValueError("알 수 없는 요청")

    def _reset(self, r):
        r["status"] = "lobby"
        r["racers"] = []
        r["final"] = None
        r["start_at"] = None
        r["people"] = {k: q for k, q in r["people"].items() if not q["left"]}
        for q in r["people"].values():
            q.update(state={}, trace=[], finish=None, out=False, ready=False, elim=None, rounds=[])


def _mmss(s):
    s = int(round(s))
    return "%d:%02d" % (s // 60, s % 60) if s < 3600 else "%d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)


def make_handler(relay, library=None):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30          # 아무것도 보내지 않고 연결만 잡고 있는 경우 끊는다

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):            # 폰 앱(다른 출처)이 보내는 사전 확인
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _ip(self):
            # 터널(Cloudflare)이 넣는 값을 먼저 믿고, X-Forwarded-For 는 맨 뒤(마지막 프록시가 붙인 값)를 쓴다
            return (self.headers.get("Cf-Connecting-Ip") or self.headers.get("X-Forwarded-For") or
                    self.client_address[0]).split(",")[-1].strip()[:64]

        def do_GET(self):
            p = urlparse(self.path).path
            if p in ("/", "/api/hello"):
                if p == "/":
                    page = ("<!doctype html><meta charset=utf-8><title>PowerMatch 대결 서버</title>"
                            "<body style='font-family:sans-serif;padding:40px'><h2>PowerMatch 대결 서버가 켜져 있습니다</h2>"
                            "<p>PowerMatch 의 「대결 → 원격」 화면에서 열린 방을 보고 들어갈 수 있습니다.</p>"
                            "<p>방 %d개</p>" % len(relay.rooms)).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                    return
                return self._json(relay.handle("hello", {}, self._ip()))
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            p = urlparse(self.path).path
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if not 0 <= n <= (LIB_BODY if p.startswith("/api/lib/") else MAX_BODY):
                self.close_connection = True
                return self._json({"error": "보낸 데이터가 너무 큽니다."}, 413)
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
                if not isinstance(body, dict):
                    body = {}
            except Exception:
                return self._json({"error": "요청 형식이 올바르지 않습니다."}, 400)
            if p.startswith("/api/lib/") and library is not None:
                try:
                    if relay.key and not secrets.compare_digest(str(body.get("key") or ""), relay.key):
                        raise ValueError("서버 열쇠가 맞지 않습니다. 공유함은 같은 열쇠를 쓰는 사람끼리만 볼 수 있습니다.")
                    return self._json(library.handle(p[len("/api/lib/"):], body))
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except Exception as e:
                    relay.log("공유함 오류: %r" % (e,))
                    return self._json({"error": "서버 오류가 났습니다."}, 500)
            if not p.startswith("/api/room/"):
                return self._json({"error": "not found"}, 404)
            try:
                return self._json(relay.handle(p[len("/api/room/"):], body, self._ip()))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                relay.log("중계 서버 오류: %r" % (e,))
                return self._json({"error": "서버 오류가 났습니다."}, 500)
    return H


class RelayServer:
    """PowerMatch 안에서 켜고 끄는 중계 서버."""

    def __init__(self, port=8770, key="", host="127.0.0.1", log=print, lib_dir=None, state_file=None):
        self.relay = Relay(key, log, state_file)
        self.library = Library(lib_dir, log)
        self.srv = ThreadingHTTPServer((host, port), make_handler(self.relay, self.library))
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.host = host
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def main():
    ap = argparse.ArgumentParser(description="PowerMatch 원격 대결 중계 서버")
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--key", default="", help="방을 만들 때 필요한 서버 열쇠(비워 두면 누구나 방을 만듦)")
    ap.add_argument("--lan", action="store_true", help="같은 공유기 안의 다른 PC도 바로 접속하게 연다")
    a = ap.parse_args()
    port = int(os.environ.get("PORT") or a.port)            # Render 같은 곳은 PORT 를 알려 준다
    host = "0.0.0.0" if (a.lan or os.environ.get("PORT")) else "127.0.0.1"
    key = a.key or os.environ.get("RELAY_KEY", "")
    here = os.path.dirname(os.path.abspath(__file__))
    rs = RelayServer(port, key, host, state_file=os.environ.get("RELAY_STATE") or os.path.join(here, "relay_state.json"),
                     log=lambda m: print(time.strftime("%H:%M:%S"), m, flush=True),
                     lib_dir=os.path.join(os.path.dirname(os.path.abspath(__file__)), "share_server"))
    print("PowerMatch 대결 서버: http://%s:%d/  (열쇠 %s)" % (host, rs.port, "있음" if key else "없음"), flush=True)
    print("터널 예) tailscale funnel --bg %d   또는   cloudflared tunnel --url http://localhost:%d" % (rs.port, rs.port),
          flush=True)
    print("끄려면 이 창을 닫거나 Ctrl+C", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        rs.stop()


if __name__ == "__main__":
    main()
