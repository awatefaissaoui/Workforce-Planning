from app.main import _enforce_c6_continuity_on_schedule

schedule = [
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 480, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 540, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 600, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 720, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 780, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 900, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 1080, "slot_type": "work"},
    {"agent_name": "AYADI", "date": "2025-04-21", "hour": 1140, "slot_type": "work"},
]

config = {
    "day_hours": {"0": {"start": 8, "end": 20}},
    "planning_conditions": {"c5_eight_hours_day": True}
}

out = _enforce_c6_continuity_on_schedule(schedule, config)
print([r["hour"] for r in out if r["agent_name"] == "AYADI" and r["slot_type"] == "work"])
