import sqlite3, json, collections
from collections import defaultdict

DB = r"C:\Users\awatef.aissaoui\Desktop\wfm\wfm_planner.db"
PLAN_ID = "f9163124-aa36-422f-b00b-7e780aa6ad0b"

conn = sqlite3.connect(DB)
cur = conn.cursor()

# Try plan_history first
row = cur.execute("SELECT month, year, config_snapshot FROM plan_history WHERE plan_id=?", (PLAN_ID,)).fetchone()
if not row:
    print("Plan not found in plan_history, trying plans table")
    row2 = cur.execute("SELECT data FROM plans WHERE plan_id=?", (PLAN_ID,)).fetchone()
    if not row2:
        print("Not found at all"); exit()
    data = json.loads(row2[0])
    schedule = data.get("schedule", [])
    agent_off = defaultdict(set)
    agent_work_h = defaultdict(float)
    for r in schedule:
        ag = r.get("agent_name","")
        dt = r.get("date","")
        st = r.get("shift_type","")
        if st == "OFF":
            agent_off[ag].add(dt)
        elif st == "work":
            agent_work_h[ag] += 0.5
    agents = sorted(set(list(agent_off.keys())+list(agent_work_h.keys())))
    rows_out = [(ag, len(agent_off[ag]), agent_work_h[ag]) for ag in agents]
else:
    month, year, snap = row
    cfg = json.loads(snap) if snap else {}

    rows_db = cur.execute(
        "SELECT date, hour, agent_name, slot_type FROM schedule_entries WHERE plan_id=?",
        (PLAN_ID,)
    ).fetchall()

    agents_db = [r[0] for r in cur.execute("SELECT name FROM agents ORDER BY name").fetchall()]
    agent_set = set(agents_db)

    agent_work_slots = defaultdict(set)
    agent_off_days = defaultdict(set)

    for d, h, a, s in rows_db:
        if a.upper().startswith("RENFORT"):
            continue
        if a in agent_set:
            if s == "work":
                agent_work_slots[a].add((d, int(h)))
            elif s == "OFF":
                agent_off_days[a].add(d)

    rows_out = []
    for ag in sorted(agent_set):
        off_cnt = len(agent_off_days[ag])
        # count distinct work dates
        work_dates = set(d for d,h in agent_work_slots[ag])
        work_h = len(agent_work_slots[ag]) * 0.5
        rows_out.append((ag, off_cnt, len(work_dates), work_h))

    # detect OFF from not working on working days
    import calendar
    from datetime import date as Date
    working_days = set(int(x) for x in (cfg.get("working_days") or [0,1,2,3,4,5,6]))
    all_plan_dates = []
    _,mlen = calendar.monthrange(year, month)
    for day in range(1, mlen+1):
        dt = Date(year, month, day)
        if dt.weekday() in working_days:
            all_plan_dates.append(dt.isoformat())

    print(f"Plan: {PLAN_ID}")
    print(f"Month: {year}-{month:02d}  Working dates: {len(all_plan_dates)}")
    print()
    rows_out.sort(key=lambda x: x[3])  # sort by work hours
    print(f"{'Agent':<30} {'OFF_explicit':>12} {'Work_days':>10} {'Work_hours':>11}")
    print("-"*67)
    for ag, off_cnt, wd, wh in rows_out:
        print(f"{ag:<30} {off_cnt:>12} {wd:>10} {wh:>10.1f}h")

    off_counts = [r[1] for r in rows_out]
    wd_counts  = [r[2] for r in rows_out]
    wh_counts  = [r[3] for r in rows_out]
    print()
    print(f"OFF days    → min={min(off_counts)}, max={max(off_counts)}, diff={max(off_counts)-min(off_counts)}")
    print(f"Work days   → min={min(wd_counts)}, max={max(wd_counts)}, diff={max(wd_counts)-min(wd_counts)}")
    print(f"Work hours  → min={min(wh_counts):.1f}h, max={max(wh_counts):.1f}h, diff={max(wh_counts)-min(wh_counts):.1f}h")

    # Weekly OFF analysis
    from datetime import date as Date
    week_dates = defaultdict(list)
    for ds in all_plan_dates:
        dt = Date.fromisoformat(ds)
        wk = dt.isocalendar()[:2]
        week_dates[wk].append(ds)

    off_days_per_week = int(cfg.get("off_days_per_week", 2))
    print(f"\nOFF days per week rule: {off_days_per_week}")
    print("\n--- Weekly OFF violations (first 20) ---")
    all_real_agents = [ag for ag, off, wd, wh in rows_out if not ag.upper().startswith("RENFORT")]
    viol_count = 0
    for wk, days in sorted(week_dates.items()):
        expected_off = off_days_per_week
        for ag in sorted(all_real_agents):
            work_dates_ag = set(d for d,h in agent_work_slots[ag])
            actual_off_in_week = len([d for d in days if d not in work_dates_ag])
            if actual_off_in_week != expected_off:
                viol_count += 1
                if viol_count <= 20:
                    print(f"  {ag} week={wk} off_in_week={actual_off_in_week} expected={expected_off} days={days}")
    print(f"Total weekly OFF violations: {viol_count}")

conn.close()
