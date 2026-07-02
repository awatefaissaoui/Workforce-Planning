import json
import urllib.request
import urllib.error

base = "http://127.0.0.1:8002"

def get_json(path):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))

agents = get_json("/agents")
tasks = get_json("/tasks")
print("agents", len(agents), "tasks", len(tasks))
if not agents or not tasks:
    print("missing seed data")
    raise SystemExit(0)

daily = [0.0] * 31
daily[2] = 144.0

demand = []
for h in range(8, 20):
    demand.append({
        "task_id": int(tasks[0]["id"]),
        "day_of_week": 1,
        "hour": h,
        "percent_required": 100.0,
        "min_agents": 0
    })

payload = {
  "config": {
    "year": 2026,
    "month": 3,
    "retry_count": 5,
    "c5_target_avg_hours": 8.0,
    "c5_target_tolerance_hours": 0.5,
    "off_days_per_week": 2,
    "max_lunch_breaks": 3,
    "week_start": "Monday",
    "working_days": [0,1,2,3,4,5],
    "day_hours": {"0":{"start":8,"end":20},"1":{"start":8,"end":20},"2":{"start":8,"end":20},"3":{"start":8,"end":20},"4":{"start":8,"end":20},"5":{"start":8,"end":20},"6":{"start":8,"end":13}},
    "shift_options": [{"min":4,"max":10}],
    "peak_hours": [11,12,13,16,17,18],
    "lunch_slots": [[11,12],[12,13],[14,15],[15,16]],
    "daily_required_hours": daily,
    "lunch_required": True,
    "exception_day": {"day_of_week": 6, "required_agents": 3, "start": "08:00", "end": "13:00"},
    "planning_conditions": {
      "c1_coverage_active": True,
      "c3_weekly_off": True,
      "c10_sunday_three_agents_0800_1300": True,
      "c8_bloc6_priority_staggered": True,
      "c5_eight_hours_day": True,
      "c4_max_6h_with_break": True,
      "c2_strict_daily_target": True,
      "c6_auto_reinforcement": True,
      "c7_daily_etp": True
    }
  },
  "demand_cells": demand
}

req = urllib.request.Request(
    base + "/plans/generate",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)

try:
    with urllib.request.urlopen(req, timeout=300) as r:
        status = r.status
        body = r.read().decode("utf-8")
except urllib.error.HTTPError as e:
    status = e.code
    body = e.read().decode("utf-8")

print("status", status)
try:
    data = json.loads(body)
except Exception:
    print(body[:600])
    raise SystemExit(0)

if status >= 400:
    print("detail:", data.get("detail"))
else:
    alerts = data.get("alerts") or []
    print("alerts_count", len(alerts))
    for a in alerts:
        if "C2 Bloc 5" in str(a):
            print("C2 alert:", a)
            break
    checks = data.get("condition_checks") or []
    for c in checks:
        if c.get("condition") == "C7":
            print("C7 check:", c)
            break
