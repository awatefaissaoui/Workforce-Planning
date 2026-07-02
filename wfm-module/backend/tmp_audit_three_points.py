import sqlite3, json, calendar
from datetime import date
from collections import defaultdict

pid = "a1a805a7-0835-461d-8d7e-5d83499e9318"
db = r"c:\Users\awatef.aissaoui\Desktop\wfm\wfm_planner.db"

con = sqlite3.connect(db)
cur = con.cursor()
ph = cur.execute(
    "select month,year,config_snapshot from plan_history where plan_id=?",
    (pid,),
).fetchone()
if not ph:
    print("PLAN_NOT_FOUND")
    raise SystemExit

month, year, snap = ph
cfg = json.loads(snap) if snap else {}
working_days = set(int(x) for x in (cfg.get("working_days") or [0, 1, 2, 3, 4, 5, 6]))
off_days = int(cfg.get("off_days_per_week", 2))
ex = cfg.get("exception_day") or {}
ex_day = ex.get("day_of_week", None)

rows = cur.execute(
    "select date,hour,agent_name,slot_type from schedule_entries where plan_id=?",
    (pid,),
).fetchall()
agents = [r[0] for r in cur.execute("select name from agents order by name").fetchall()]
agent_set = set(agents)

work_by_day_agent = defaultdict(set)
real_work_dates = defaultdict(set)
renfort_by_day = defaultdict(set)
for d, h, a, s in rows:
    if s != "work":
        continue
    if a.upper().startswith("RENFORT"):
        renfort_by_day[d].add((a, h))
        continue
    if a in agent_set:
        work_by_day_agent[(d, a)].add(int(h))
        real_work_dates[a].add(d)

_, mlen = calendar.monthrange(year, month)
week_days = defaultdict(list)
for day in range(1, mlen + 1):
    dt = date(year, month, day)
    wd = dt.weekday()
    if wd in working_days or (ex_day is not None and wd == int(ex_day)):
        week_days[dt.isocalendar()[:2]].append(dt.isoformat())

viol = []
for wk, days in sorted(week_days.items()):
    desired = max(0, len(days) - off_days)
    for a in agents:
        worked = len(set(days) & real_work_dates[a])
        if worked != desired:
            viol.append((a, wk, worked, desired, len(days) - worked))

print("PLAN", pid)
print("WEEKLY_EXACT_OFF_VIOLATIONS", len(viol))
for v in viol[:20]:
    print(" ", v[0], "week", v[1], "worked", v[2], "expected", v[3], "off", v[4])

max_end = {r[0]: r[1] for r in cur.execute("select name,max_end_hour from agents").fetchall()}
dh = cfg.get("day_hours") or {}
norm_dh = {
    int(k): v
    for k, v in (dh.items() if isinstance(dh, dict) else [])
    if str(k).lstrip("-").isdigit()
}
ex_start = ex.get("start", "08:00")
ex_end = ex.get("end", "13:00")

def to_min(v):
    if isinstance(v, str) and ":" in v:
        hh, mm = v.split(":", 1)
        return int(hh) * 60 + int(mm)
    iv = int(float(v))
    return iv * 60 if iv <= 24 else iv

renfort_misuse = []
for day in range(1, mlen + 1):
    dt = date(year, month, day)
    ds = dt.isoformat()
    wd = dt.weekday()
    renf_hours = len(renfort_by_day.get(ds, set()))
    if renf_hours == 0:
        continue
    if ex_day is not None and wd == int(ex_day):
        start_m, end_m = to_min(ex_start), to_min(ex_end)
    else:
        r = norm_dh.get(wd, {"start": 8, "end": 20})
        start_m, end_m = to_min(r.get("start", 8)), to_min(r.get("end", 20))

    lunch_required = bool(cfg.get("lunch_required", True)) and not (ex_day is not None and wd == int(ex_day))
    real_cap = 0
    for a in agents:
        ae = end_m
        meh = max_end.get(a)
        if meh is not None:
            m = to_min(meh)
            ae = min(ae, m)
        avail = max(0, (ae - start_m) // 60)
        break_buf = 1 if lunch_required and avail > 6 else 0
        max_work = max(0, min(10, avail - break_buf))
        real_cap += max_work

    real_planned = sum(len(work_by_day_agent.get((ds, a), set())) for a in agents)
    drh = cfg.get("daily_required_hours") or []
    target = 0
    if day - 1 < len(drh):
        target = max(0, int(round(float(drh[day - 1] or 0))))
    overloaded = max(target, real_planned) > real_cap
    if not overloaded:
        renfort_misuse.append((ds, renf_hours, real_planned, target, real_cap))

print("RENFORT_MISUSE_DAYS", len(renfort_misuse))
for r in renfort_misuse[:20]:
    print(" ", r)

over10 = []
for day in range(1, mlen + 1):
    ds = date(year, month, day).isoformat()
    off_agents = [a for a in agents if len(work_by_day_agent.get((ds, a), set())) == 0]
    for a in agents:
        h = len(work_by_day_agent.get((ds, a), set()))
        if h > 10:
            over10.append((ds, a, h, len(off_agents)))

print("OVER10_WITH_OFFINFO", len(over10))
for o in over10[:30]:
    print(" ", o)
