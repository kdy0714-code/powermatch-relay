# -*- coding: utf-8 -*-
"""대결 방식 규칙. 이 PC 대결(pm_group)·원격 대결(pm_remote)·중계 서버(pm_relay)가 함께 쓴다.

선수 한 명의 계산(Rider.step)은 그 선수의 PC가 하고, 순위·탈락·끝 판정은
이 PC 대결이면 pm_group, 원격이면 중계 서버가 이 파일의 함수로 한다.
"""
import json
import math
import os
import random
import sys


def load_shared():
    """PC 와 폰이 함께 쓰는 규칙 값(web/rules.json)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (os.path.join(here, "web"), os.path.join(getattr(sys, "_MEIPASS", here), "web")):
        p = os.path.join(base, "rules.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return json.load(f)
    raise RuntimeError("web/rules.json 을 찾지 못했습니다.")


SHARED = load_shared()

KINDS = {
    "course": {"ko": "코스 경주", "desc": "고른 코스를 끝까지 먼저 달린 사람이 이깁니다.", "track": True},
    "ghost": {"ko": "고스트 대결", "desc": "코스(또는 구간)에서 여러 사람의 기록을 고스트로 세워 놓고, 나(우리)와 함께 달립니다.", "track": True},
    "dist": {"ko": "거리 경주", "desc": "정한 거리(또는 코스의 한 구간)를 가장 빨리 간 사람이 이깁니다.", "track": True},
    "tt": {"ko": "타임 트라이얼", "desc": "정한 시간 동안 가장 멀리 간 사람이 이깁니다.", "track": True},
    "chase": {"ko": "추격전", "desc": "FTP가 낮은 사람이 먼저 출발합니다. 실력이 달라도 끝까지 접전이 됩니다.", "track": True},
    "elim": {"ko": "탈락전", "desc": "정한 시간마다 가장 뒤에 있는 사람이 탈락합니다. 마지막 한 명이 이깁니다.", "track": True},
    "time": {"ko": "W/kg 드래그 레이스", "desc": "정한 시간 동안 평균 W/kg이 가장 높은 사람이 이깁니다.", "track": False},
    "zone": {"ko": "존 과녁", "desc": "자기 FTP 기준 목표 존 안에 머물수록 점수가 쌓이고, 오래 머물면 콤보가 붙습니다.", "track": False},
    "zchal": {"ko": "존 챌린지", "desc": "목표 존이 45초마다 바뀝니다. 빨리 맞추고 오래 머문 사람이 이깁니다.", "track": False},
    "sprint": {"ko": "스프린트", "desc": "신호가 나오면 10초 전력 질주. 라운드마다 W/kg 순위로 점수를 받습니다.", "track": False},
}
ORDER = ["course", "ghost", "dist", "tt", "chase", "elim", "time", "zone", "zchal", "sprint"]
FLAT_KINDS = ("tt", "chase", "elim")          # 코스를 고르지 않으면 평지에서
BIKE_KG = 8.0
SPRINT_WARM, SPRINT_GO, SPRINT_REST = (SHARED["sprint"][k] for k in ("warm", "go", "rest"))
ZCHAL_EVERY = SHARED["zchal_every_sec"]
POINTS = SHARED["points"]                        # 스프린트 라운드 등수 점수
MIN_SAVE = SHARED["min_save_sec"]                # 이보다 짧은 기록은 저장하지 않는다(3분)


def _num(v, lo, hi, d):
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return d
    if not math.isfinite(v):
        return d
    return max(lo, min(hi, v))


def ko(kind):
    return KINDS.get(kind, {}).get("ko", kind)


def normalize(cfg, remote=False):
    """화면에서 온 설정을 정리한다. 0 도 올바른 값으로 받는다. remote: 원격 대결(고스트 대결은 아직 못 씀)."""
    cfg = cfg if isinstance(cfg, dict) else {}
    kind = cfg.get("kind")
    if kind not in KINDS:
        raise ValueError("대결 방식을 골라 주세요.")
    if remote and kind == "ghost":
        raise ValueError("고스트 대결은 이 PC에서만 할 수 있습니다.")
    out = {"kind": kind,
           "minutes": int(_num(cfg.get("minutes"), 1, 180, 20)),
           "zone": int(_num(cfg.get("zone"), 1, 6, 3)),
           "difficulty": int(_num(cfg.get("difficulty"), 0, 100, 50)),
           "grade": round(_num(cfg.get("grade"), -5, 15, 1.0), 1),
           "km": round(_num(cfg.get("km"), 0.5, 200, 10), 1),
           "rounds": int(_num(cfg.get("rounds"), 1, 10, 3)),
           "every": int(_num(cfg.get("every"), 1, 30, 3)),
           "course_id": cfg.get("course_id") or None,
           "seg": None}
    seg = cfg.get("seg")
    if isinstance(seg, (list, tuple)) and len(seg) == 2:
        a, b = _num(seg[0], 0, 1e6, 0), _num(seg[1], 0, 1e6, 0)
        if b - a >= 200:
            out["seg"] = [round(a), round(b)]
    if kind in ("course", "ghost") and not out["course_id"]:
        raise ValueError("코스를 골라 주세요.")
    if kind not in ("course", "ghost", "dist", "tt", "chase", "elim"):
        out["course_id"] = None
    if not out["course_id"]:
        out["seg"] = None
    if kind == "elim":
        out["minutes"] = 0
    return out


def flat_course(dist_m):
    n = int(dist_m / 10) + 2
    return {"step": 10.0, "dist": float(dist_m), "ele": [0.0] * n, "grade": [0.0] * n, "map": [], "ascent": 0,
            "name": "평지 %.1fkm" % (dist_m / 1000.0), "flat": True}


def cut_course(c, a, b):
    """코스의 a~b m 구간만 잘라 새 코스로 (구간 훈련·구간 대결)."""
    step = c["step"]
    i, j = int(round(a / step)), min(len(c["ele"]) - 1, int(math.ceil(b / step)))
    if j - i < 5:
        raise ValueError("구간이 너무 짧습니다.")
    mp = c.get("map") or []
    k = 5                                   # 경로는 10m 점 5개마다 하나(pm_course.MAP_STEP)
    ele = c["ele"][i:j + 1]
    asc = sum(max(0.0, ele[x + 1] - ele[x]) for x in range(len(ele) - 1))
    a0, b0 = i * step, j * step
    climbs = []
    for x in c.get("climbs") or []:
        s0, e0 = max(x["start"], a0), min(x["end"], b0)
        if e0 - s0 >= 200:
            climbs.append(dict(x, start=s0 - a0, end=e0 - a0, len=round(e0 - s0)))
    return {"step": step, "dist": (j - i) * step, "ele": ele, "grade": c["grade"][i:j + 1],
            "map": mp[i // k:j // k + 1], "ascent": int(round(asc)), "name": c.get("name", "구간"),
            "climbs": climbs, "loop": False, "kind": c.get("kind"), "seg": [a0, b0]}


def build_course(cfg, get_course, meta_name=None):
    """방식에 맞는 코스. track 방식이 아니면 None."""
    kind = cfg["kind"]
    if not KINDS[kind]["track"]:
        return None
    c = get_course(cfg["course_id"]) if cfg.get("course_id") else None
    if cfg.get("course_id") and not c:
        raise ValueError("코스를 찾지 못했습니다.")
    seg = cfg.get("seg") if c is not None else None
    if c is not None:
        out = cut_course(c, seg[0], seg[1]) if seg else dict(c)
    elif kind == "dist" or kind == "chase":
        out = flat_course(cfg["km"] * 1000)
    else:   # tt, elim: 시간 안에 얼마나 가나 — 끝나지 않게 길게
        out = flat_course(300000)
    out["name"] = meta_name if (c is not None and meta_name) else out.get("name")
    if seg and out.get("name"):
        out["name"] += " %.1f–%.1fkm" % (seg[0] / 1000.0, seg[1] / 1000.0)
    return out


# ------------------------------------------------------------------ 시작 전에 정하는 것
def flat_speed(power, mass):
    """평지에서 이 파워로 꾸준히 달릴 때의 속도(m/s)."""
    import pm_course
    v = 0.0
    for _ in range(300):
        v = pm_course.speed_step(v, power, 0.0, mass)
    return v


def plan(cfg, riders):
    """riders: [{id, ftp, weight}] → 출발 시각 차이(추격전), 존 챌린지 순서 등."""
    out = {"seed": random.randint(1, 10 ** 6), "delays": {}}
    if cfg["kind"] == "chase":
        dist = cfg["km"] * 1000.0
        t = {}
        for r in riders:
            mass = (r.get("weight") or 75.0) + BIKE_KG
            v = max(1.0, flat_speed(0.85 * (r.get("ftp") or 200), mass))
            if r.get("vref") and not r.get("weight"):      # 체중·FTP 비공개: 기준 속도만 받음
                v = max(1.0, float(r["vref"]))
            t[r["id"]] = dist / v
        slow = max(t.values()) if t else 0
        for k, v in t.items():   # 느린 사람이 먼저(0초), 빠른 사람일수록 늦게 출발
            out["delays"][k] = int(min(600, round(slow - v)))
    return out


def zone_at(cfg, seed, el):
    """존 과녁은 고정, 존 챌린지는 45초마다 바뀐다(모두 같은 순서)."""
    if cfg["kind"] != "zchal":
        return cfg["zone"]
    rnd = random.Random(seed)
    z, seq = 0, []
    for _ in range(int(el // ZCHAL_EVERY) + 1):
        z = rnd.choice([x for x in (2, 3, 4, 5) if x != z])
        seq.append(z)
    return seq[-1]


def zone_next_in(el):
    return ZCHAL_EVERY - int(el) % ZCHAL_EVERY


def sprint_phase(cfg, el):
    """(라운드 번호 1부터, 'warm'|'go'|'rest'|'done', 이 단계 남은 초)"""
    el = int(el)
    if el < SPRINT_WARM:
        return 1, "warm", SPRINT_WARM - el
    x = el - SPRINT_WARM
    rnd, w = divmod(x, SPRINT_GO + SPRINT_REST)
    if rnd >= cfg["rounds"]:
        return cfg["rounds"], "done", 0
    if w < SPRINT_GO:
        return rnd + 1, "go", SPRINT_GO - w
    left = SPRINT_GO + SPRINT_REST - w
    if rnd + 1 >= cfg["rounds"]:
        return rnd + 1, "done", 0
    return rnd + 2, "rest", left


def time_limit(cfg):
    """시간이 정해진 방식이면 초, 아니면 None."""
    k = cfg["kind"]
    if k in ("tt", "time", "zone", "zchal"):
        return cfg["minutes"] * 60
    if k == "sprint":
        return SPRINT_WARM + cfg["rounds"] * (SPRINT_GO + SPRINT_REST) - SPRINT_REST
    return None


def sim_grade(cfg):
    """코스가 없는 방식에서 트레이너에 줄 경사."""
    return cfg["grade"] if cfg["kind"] in ("time", "zone", "zchal", "sprint") else 0.0


# ------------------------------------------------------------------ 선수 한 명 계산
class Rider:
    def __init__(self, cfg, ftp, weight, course=None, delay=0, seed=0):
        self.cfg = cfg
        self.kind = cfg["kind"]
        self.ftp = ftp or 200
        self.weight = weight
        self.mass = (weight or 75.0) + BIKE_KG
        self.course = course
        self.delay = int(delay or 0)
        self.seed = seed
        self.d = self.v = 0.0
        self.n = 0
        self.sum = self.max = 0.0
        self.hr_sum, self.hr_n = 0.0, 0
        self.zin = self.zn = 0
        self.pts = 0.0
        self.streak = self.best_streak = 0
        self.zstate = None
        self.finish = None
        self.out = None              # 탈락한 시각(초)
        self.gain = 0.0
        self.grade = None
        self.sent = None
        self.recent = []
        self.rounds = []             # 스프린트: 라운드별 10초 평균 W/kg
        self._sp = []
        self.p3 = 0.0
        self.hr = self.cad = None
        self.target_zone = cfg.get("zone")

    def wkg(self, p):
        return p / self.weight if self.weight else p / 75.0

    def step(self, el, power, hr, cad):
        """1초. 트레이너에 새로 보낼 경사가 있으면 돌려준다."""
        p = max(0.0, power or 0.0)
        self.recent = (self.recent + [p])[-3:]
        self.p3 = sum(self.recent) / len(self.recent)
        self.hr, self.cad = hr, cad
        limit = time_limit(self.cfg)
        if self.finish is not None or self.out is not None or (limit is not None and el > limit):
            return None
        self.n += 1
        self.sum += p
        self.max = max(self.max, p)
        if hr is not None:
            self.hr_sum += hr
            self.hr_n += 1
        send = None
        if self.course is not None:
            if el <= self.delay:           # 추격전: 내 출발 차례를 기다리는 중
                self.v = 0.0
            else:
                import pm_course
                e0, g = pm_course.at(self.course, self.d)
                self.v = pm_course.speed_step(self.v, p, g, self.mass)
                self.d = min(self.course["dist"], self.d + self.v)
                e1, g = pm_course.at(self.course, self.d)
                self.gain += max(0.0, e1 - e0)
                self.grade = g
                s = round(g * self.cfg["difficulty"] / 100.0, 1)
                if self.sent is None or abs(s - self.sent) >= 0.2:
                    self.sent = send = s
                if self.kind in ("course", "ghost", "dist", "chase") and self.d >= self.course["dist"] - 0.5:
                    self.finish = el
        if self.kind in ("zone", "zchal"):
            import pm_zones
            z = zone_at(self.cfg, self.seed, el)
            if z != self.target_zone:
                self.target_zone = z
            lo, hi = pm_zones.power_bounds(z, self.ftp)
            self.zn += 1
            self.zstate = -1 if self.p3 < lo else (1 if self.p3 >= hi else 0)
            if self.zstate == 0:
                self.zin += 1
                self.streak += 1
                self.best_streak = max(self.best_streak, self.streak)
                self.pts += 10 * (1 + min(2, self.streak // 20))      # 20초마다 콤보 ×2, ×3
            else:
                self.streak = 0
        if self.kind == "sprint":
            rnd, ph, _ = sprint_phase(self.cfg, el)
            if ph == "go":
                self._sp.append(p)
            elif self._sp:
                self.rounds.append(round(self.wkg(sum(self._sp) / len(self._sp)), 2))
                self._sp = []
        return send

    def sprint_now(self):
        return round(self.wkg(sum(self._sp) / len(self._sp)), 2) if self._sp else None

    def state(self, el):
        """서버로 보내거나 순위표에 쓰는 값."""
        avg = self.sum / self.n if self.n else 0.0
        st = {"t": el, "d": round(self.d, 1), "v": round(self.v * 3.6, 1), "pw": round(self.p3),
              "wkg": round(self.wkg(self.p3), 2), "cad": None if self.cad is None else round(self.cad),
              "avg": round(avg), "wkg_avg": round(self.wkg(avg), 2) if self.n else 0.0, "max": int(self.max),
              "kj": round(self.sum / 1000.0), "zin": round(100.0 * self.zin / self.zn) if self.zn else None,
              "zstate": self.zstate, "grade": self.grade, "pct": round(self.p3 / self.ftp * 100) if self.ftp else None,
              "hr": None if self.hr is None else round(self.hr),
              "hr_avg": round(self.hr_sum / self.hr_n) if self.hr_n else None,
              "finish": self.finish, "pts": round(self.pts), "streak": self.streak, "best_streak": self.best_streak,
              "tz": self.target_zone, "rounds": list(self.rounds), "sp_now": self.sprint_now(),
              "delay": self.delay, "gain": round(self.gain)}
        return {k: v for k, v in st.items() if v is not None}


# ------------------------------------------------------------------ 순위·탈락·끝 (여러 선수)
def sprint_points(states):
    """states: {id: state} → 라운드마다 W/kg 순위대로 점수를 매겨 합한다."""
    tot = {k: 0 for k in states}
    n = max([len(s.get("rounds") or []) for s in states.values()] + [0])
    for i in range(n):
        order = sorted((k for k in states if len(states[k].get("rounds") or []) > i),
                       key=lambda k: -states[k]["rounds"][i])
        for r, k in enumerate(order):
            tot[k] += POINTS[min(r, len(POINTS) - 1)]
    return tot


def score_key(kind, st, sp=None):
    """정렬 키(작을수록 앞). st 에 out(탈락 시각)·gone(연결 끊겨 기권)이 있을 수 있다."""
    if st.get("gone"):
        return (3, -(st.get("d") or 0), 0)
    if kind == "elim":
        if st.get("out") is not None:
            return (1, -st["out"], -(st.get("d") or 0))
        return (0, -(st.get("d") or 0), 0)
    if kind in ("course", "ghost", "dist", "chase"):
        if st.get("finish") is not None:
            return (0, st["finish"], 0)
        return (1, -(st.get("d") or 0), 0)
    if kind == "tt":
        return (0, -(st.get("d") or 0), 0)
    if kind in ("zone", "zchal"):
        return (0, -(st.get("pts") or 0), -(st.get("zin") or 0))
    if kind == "sprint":
        return (0, -((sp or {}).get("pts") or 0), -max(st.get("rounds") or [0]))
    return (0, -(st.get("wkg_avg") or 0), -(st.get("avg") or 0))


def rank(kind, states):
    """states: {id: state} → [id, ...] 순위대로. 스프린트는 점수를 st['sp_pts']에 넣는다."""
    sp = sprint_points(states) if kind == "sprint" else {}
    for k, s in states.items():
        if kind == "sprint":
            s["sp_pts"] = sp.get(k, 0)
    return sorted(states, key=lambda k: score_key(kind, states[k], {"pts": sp.get(k, 0)}))


def elim_due(cfg, el, last_cut):
    """탈락전: 이번 초에 탈락을 정할 때인가."""
    every = cfg["every"] * 60
    return el > 0 and el % every == 0 and el != last_cut


def elim_pick(states):
    """탈락전: 아직 남은 사람 중 가장 뒤에 있는 사람."""
    alive = [k for k, s in states.items() if s.get("out") is None and not s.get("gone")]
    if len(alive) < 2:
        return None
    return min(alive, key=lambda k: states[k].get("d") or 0)


def is_done(cfg, el, states):
    kind = cfg["kind"]
    live = {k: s for k, s in states.items() if not s.get("gone")}
    if not live or el >= 6 * 3600:
        return True
    if kind in ("course", "ghost", "dist", "chase"):
        return all(s.get("finish") is not None for s in live.values())
    if kind == "elim":
        return sum(1 for s in live.values() if s.get("out") is None) <= 1
    lim = time_limit(cfg)
    return lim is not None and el >= lim


def gap_text(kind, lead, st):
    """1위와의 차이 글자."""
    if kind in ("course", "ghost", "dist", "chase", "tt", "elim"):
        if lead.get("finish") is not None and st.get("finish") is not None:
            s = int(st["finish"] - lead["finish"])
            return "+%d:%02d" % (s // 60, s % 60)
        return "−%dm" % round((lead.get("d") or 0) - (st.get("d") or 0))
    return None


def describe(cfg, course_name=None, course_dist=None):
    k = cfg["kind"]
    seg = cfg.get("seg")
    if seg and course_name and "km" not in course_name[-4:]:
        course_name = "%s %.1f–%.1fkm" % (course_name, seg[0] / 1000.0, seg[1] / 1000.0)
    if k == "course":
        return "%s · %s · 경사 반영 %d%%" % (ko(k), course_name or "코스", cfg["difficulty"])
    if k == "ghost":
        return "%s · %s · 경사 반영 %d%%" % (ko(k), course_name or "코스", cfg["difficulty"])
    if k == "dist":
        if course_name:
            return "%s · %s %.1fkm" % (ko(k), course_name, (course_dist or 0) / 1000.0)
        return "%s · 평지 %.1fkm" % (ko(k), cfg["km"])
    if k == "tt":
        return "%s · %d분%s" % (ko(k), cfg["minutes"], " · " + course_name if course_name else " · 평지")
    if k == "chase":
        return "%s · %s%.1fkm" % (ko(k), course_name + " " if course_name else "", (course_dist or cfg["km"] * 1000) / 1000.0)
    if k == "elim":
        return "%s · %d분마다 탈락%s" % (ko(k), cfg["every"], " · " + course_name if course_name else "")
    if k == "sprint":
        return "%s · %d라운드" % (ko(k), cfg["rounds"])
    if k == "zone":
        return "%s · Z%d · %d분" % (ko(k), cfg["zone"], cfg["minutes"])
    if k == "zchal":
        return "%s · %d분 · 45초마다 존이 바뀜" % (ko(k), cfg["minutes"])
    return "%s · %d분 · 경사 %.1f%%" % (ko(k), cfg["minutes"], cfg["grade"])


def phase(cfg, el, seed=0, alive=None):
    """방식별 진행 정보: 스프린트 단계, 지금 목표 존, 탈락까지 남은 시간, 남은 시간."""
    k = cfg["kind"]
    el = int(el)
    if k == "sprint":
        rnd, ph, left = sprint_phase(cfg, el)
        return {"round": rnd, "rounds": cfg["rounds"], "ph": ph, "left": left}
    lim = time_limit(cfg)
    out = {"left": max(0, lim - el) if lim else None}
    if k in ("zone", "zchal"):
        out["zone"] = zone_at(cfg, seed, el)
        out["next"] = zone_next_in(el) if k == "zchal" else None
    if k == "elim":
        every = cfg["every"] * 60
        out["next"] = every - el % every
        out["alive"] = alive
    return out


def course_payload(c, name=None):
    """원격 대결 서버로 보낼 코스. 평지는 길이만 보낸다."""
    if c is None:
        return None
    if c.get("flat"):
        return {"flat": True, "dist": c["dist"], "name": c.get("name")}
    return {"step": c["step"], "dist": c["dist"], "ele": c["ele"], "grade": c["grade"], "map": c.get("map") or [],
            "ascent": c.get("ascent", 0), "name": name or c.get("name") or "코스"}


def course_from_payload(c):
    if c and c.get("flat"):
        out = flat_course(c["dist"])
        out["name"] = c.get("name") or out["name"]
        return out
    return c
