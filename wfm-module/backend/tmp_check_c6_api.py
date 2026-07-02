import json
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.request import urlopen, Request
from urllib.error import HTTPError

base = "http://127.0.0.1:8002"

def get_json(path):
    with urlopen(base + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))

def post_json(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = Request(base + path, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=180) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        print("HTTP", e.code, body)
        raise

agents = get_json("/agents")
agent_ids = [a["id"] for a in agents]

tasks = get_json("/tasks")
all_task_ids = [t["id"] for t in tasks]

start_date = "2025-04-21"
end_date = "2025-04-26"

def make_demand_cells(start_date, end_date, start_hour=8, end_hour=20, demand=3):
    out = []
    d0 = datetime.strptime(start_date, "%Y-%m-%d").date()
    d1 = datetime.strptime(end_date, "%Y-%m-%d").date()
    d = d0
    while d <= d1:
        for h in range(start_hour, end_hour):
            out.append({"date": d.isoformat(), "hour": h * 60, "demand": demand})
        d += timedelta(days=1)
    return out

flags = {
    "c1_coverage_active": True,
    "c2_peak_coverage": True,
    "c3_weekly_off": True,
    "c4_break_after_4h": True,
    "c5_eight_hours_day": True,
    "c6_five_days_per_week": True,
    "c7_max_41h_per_week": True,
    "c8_bloc6_priority_staggered": False,
    "c9_no_half_hour_end": False,
    "c10_sunday_three_agents_0800_1300": False,
}

payload = {
    "agent_ids": agent_ids,
    "task_ids": all_task_ids,
    "start_date": start_date,
    "end_date": end_date,
    "day_hours": {str(i): {"start": 8, "end": 20} for i in range(6)},
    "peak_hours": [{"start": 10*60, "end": 16*60}],
    "average_hours_target": 6,
    "hours_tolerance": 2,
    "planning_conditions": flags,
    "demand_cells": make_demand_cells(start_date, end_date, 8, 20, 3)
}

status, j = post_json("/plans/generate", payload)
print("status", status)
print("plan_id", j.get("plan_id"))
