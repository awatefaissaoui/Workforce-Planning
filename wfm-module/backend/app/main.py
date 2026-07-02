import csv
import io
import json
import math
import calendar
import re
import time
from collections import defaultdict
from io import BytesIO
from datetime import date as dt_date, datetime as dt_datetime
from typing import Dict, List, Optional, Set

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from sqlalchemy.orm import Session

from .database import Base, engine, get_db
from .models import Agent, DemandProfile, PlanHistory, ScheduleEntry, Task
from .planner import generate_schedule, generate_weekly_planning_rows
from .schemas import (
    AgentCreate,
    AgentRead,
    AgentUpdate,
    AbsenceRequest,
    GeneratePlanRequest,
    PlanHistoryRead,
    PlanResponse,
    ScheduleEntryBulkReplaceRequest,
    ScheduleEntryUpdate,
    ScheduleEntryCreate,
    TaskCreate,
    TaskRead,
    TaskUpdate,
)


def _is_reinforcement_name(name: str) -> bool:
    return str(name or "").upper().startswith("RENFORT")


def _c7_day_spread_score(schedule: List[dict], agents: List[Agent]) -> int:
    """Proxy metric for "jours perdus": maximize worked-day spread on base agents."""
    base_names = {
        str(a.name)
        for a in agents
        if str(getattr(a, "name", "") or "") and not _is_reinforcement_name(str(getattr(a, "name", "") or ""))
    }
    worked_dates_by_agent: Dict[str, Set[str]] = defaultdict(set)
    for row in schedule or []:
        if str(row.get("slot_type") or "") != "work":
            continue
        agent_name = str(row.get("agent_name") or "")
        if agent_name not in base_names:
            continue
        date_value = str(row.get("date") or "")
        if date_value:
            worked_dates_by_agent[agent_name].add(date_value)
    return sum(len(worked_dates_by_agent.get(name, set())) for name in base_names)


def _c7_daily_target_violations(schedule: List[dict], config_snapshot: dict | None) -> List[str]:
    """Return C7 daily objective mismatches.

    Rule:
    - Under-target is tolerated within -10% margin.
    - Over-target is never tolerated (hard cap at objective).
    """
    cfg = config_snapshot if isinstance(config_snapshot, dict) else {}
    try:
        year = int(cfg.get("year"))
        month = int(cfg.get("month"))
    except Exception:
        return []

    daily_required_hours = cfg.get("daily_required_hours") if isinstance(cfg.get("daily_required_hours"), list) else []
    exception_day = cfg.get("exception_day") if isinstance(cfg.get("exception_day"), dict) else None

    work_total_by_day: Dict[str, int] = defaultdict(int)
    for row in schedule or []:
        if str(row.get("slot_type") or "") != "work":
            continue
        day = str(row.get("date") or "")
        if day:
            work_total_by_day[day] += 1

    _, month_len = calendar.monthrange(year, month)
    violations: List[str] = []
    for day_num in range(1, month_len + 1):
        current_day = dt_date(year, month, day_num)
        target_hours = None

        if exception_day is not None:
            try:
                exc_wd = int(exception_day.get("day_of_week"))
                exc_agents = int(max(0, exception_day.get("required_agents") or 0))
                exc_start = _to_hour_int(exception_day.get("start"), None)
                exc_end = _to_hour_int(exception_day.get("end"), None)
                if (
                    current_day.weekday() == exc_wd
                    and exc_start is not None
                    and exc_end is not None
                    and exc_end > exc_start
                    and exc_agents > 0
                ):
                    target_hours = int(((exc_end - exc_start) / 60) * exc_agents)
            except Exception:
                target_hours = None

        if target_hours is None and daily_required_hours:
            idx = day_num - 1
            if 0 <= idx < len(daily_required_hours):
                try:
                    target_hours = int(max(0, round(float(daily_required_hours[idx] or 0))))
                except Exception:
                    target_hours = None

        if target_hours is None:
            continue

        day_key = current_day.isoformat()
        planned_hours = int(work_total_by_day.get(day_key, 0))
        margin_hours = 0 if target_hours <= 0 else max(1, math.ceil(target_hours * 0.10))
        min_acceptable = max(0, target_hours - margin_hours)
        max_acceptable = target_hours
        if planned_hours < min_acceptable or planned_hours > max_acceptable:
            violations.append(
                f"{day_key}: {planned_hours}h non conforme pour objectif {target_hours}h "
                f"(plage acceptable {min_acceptable}h-{max_acceptable}h)"
            )

    return violations


_ALLOWED_PLANNING_CONDITION_KEYS = {
    "c1_coverage_active",
    "c2_strict_daily_target",
    "c3_weekly_off",
    "c4_max_6h_with_break",
    "c5_eight_hours_day",
    "c6_auto_reinforcement",
    "c7_daily_etp",
    "c8_bloc6_priority_staggered",
    "c9_emit_alerts",
    "c10_sunday_three_agents_0800_1300",
    # compat legacy
    "c5_strict_continuity",
}


def _sanitize_planning_conditions(flags: dict | None) -> dict:
    """Keep only explicitly enabled (True) condition flags accepted by the planner."""
    raw = flags if isinstance(flags, dict) else {}

    cleaned = {
        str(k): True
        for k, v in raw.items()
        if str(k) in _ALLOWED_PLANNING_CONDITION_KEYS and v is True
    }

    return cleaned


def _build_condition_checks(
    config_snapshot: dict | None,
    alerts: List[str],
    schedule: Optional[List[dict]] = None,
    demand_cells: Optional[List] = None,
) -> List[dict]:
    raw_flags = ((config_snapshot or {}).get("planning_conditions") or {}) if isinstance(config_snapshot, dict) else {}
    flags = _sanitize_planning_conditions(raw_flags)
    conditions = [
        {
            "code": "C1",
            "label": "C1 - Couverture prioritaire et continue sur 08h00-20h00, sans creneau non couvert, blocs A 08h00-12h00, B 11h00-15h00, C 16h00-20h00, D 12h00-17h00, E 13h00-17h00, F 14h00-18h00, G 09h00-13h00",
            "keys": ["c1_coverage_active"],
            "alert_codes": ["C1"],
            "require_all": False,
        },
        {
            "code": "C2",
            "label": "C2 - Exactement 2 jours OFF par semaine et par agent (ni plus ni moins, max 5 jours travailles)",
            "keys": ["c3_weekly_off"],
            "alert_codes": ["C3"],
            "require_all": False,
        },
        {
            "code": "C3",
            "label": "C3 - Tous les dimanches, strictement 3 agents travaillent en continu (5h) de 08h00 a 13h00 sans pause",
            "keys": ["c10_sunday_three_agents_0800_1300"],
            "alert_codes": ["C3", "C10"],
            "require_all": False,
        },
        {
            "code": "C4",
            "label": "C4 - Force le respect des Total min agents par heure de Bloc 6",
            "keys": ["c8_bloc6_priority_staggered"],
            "alert_codes": ["C8"],
            "require_all": False,
        },
        {
            "code": "C5",
            "label": "C5 - Shift continu sans heure vide, 4H attachees minimum, cible moyenne 8H attachees par jour. Un agent peut travailler 4H, 5H, 6H, 7H, 9H ou 10H en shift continu",
            "keys": ["c5_eight_hours_day"],
            "alert_codes": ["C5"],
            "require_all": False,
        },
        {
            "code": "C6",
            "label": "C6 - Max 6h consecutives sans pause; pause 1h seulement sur 11h00-12h00, 12h00-13h00, 14h00-15h00, 15h00-16h00, pause inseree dans un bloc continu. Une seule pause par jour pour chaque agent, max 4 pauses dejeuner simultanees",
            "keys": ["c4_max_6h_with_break"],
            "alert_codes": ["C4"],
            "require_all": False,
        },
        {
            "code": "C7",
            "label": "C7 - Respect strict des objectifs journaliers Bloc 5 avec marge 10% et activer des renforts si imperativement l objectif journalier depasse 120H, limite a 4 agents max. Plafonner les renforts a 10 jours/mois maximum. Ajout 1 ou 2 heure supplementaire au shift continu de C5 pour atteindre objectif journalier. Depassement journalier interdit",
            "keys": ["c2_strict_daily_target", "c6_auto_reinforcement"],
            "alert_codes": ["C7"],
            "require_all": True,
        },
        {
            "code": "C8",
            "label": "C8 - Mode ETP/capacite quotidienne : la cible quotidienne est interpretee en nombre d agents requis",
            "keys": ["c7_daily_etp"],
            "alert_codes": [],
            "require_all": False,
        },
    ]

    upper_alerts = [str(a or "").upper() for a in (alerts or [])]

    strict_violations: Dict[str, List[str]] = defaultdict(list)
    if schedule:
        work_by_day_hour: Dict[tuple[str, int], int] = defaultdict(int)
        work_total_by_day: Dict[str, int] = defaultdict(int)
        work_by_agent_day: Dict[tuple[str, str], List[int]] = defaultdict(list)
        breaks_by_agent_day: Dict[tuple[str, str], Set[int]] = defaultdict(set)
        days_present: Set[str] = set()

        for row in schedule:
            day = str(row.get("date") or "")
            if not day:
                continue
            days_present.add(day)
            slot_type = str(row.get("slot_type") or "work")
            hour = int(row.get("hour", -1))
            agent = str(row.get("agent_name") or "")
            if slot_type == "work":
                work_by_day_hour[(day, hour)] += 1
                work_total_by_day[day] += 1
                work_by_agent_day[(agent, day)].append(hour)
            elif slot_type == "break":
                breaks_by_agent_day[(agent, day)].add(hour)

        # C1 strict: couverture continue 08h-20h (chaque heure couverte)
        if flags.get("c1_coverage_active") is True:
            day_hours_cfg = config_snapshot.get("day_hours") if isinstance(config_snapshot, dict) else None

            def _c1_window_for_day(day_iso: str) -> tuple[int, int]:
                try:
                    yyyy, mm, dd = [int(x) for x in str(day_iso).split("-")]
                    wd = dt_date(yyyy, mm, dd).weekday()
                except Exception:
                    return 8 * 60, 20 * 60

                if not isinstance(day_hours_cfg, dict):
                    return 8 * 60, 20 * 60

                raw = day_hours_cfg.get(wd)
                if raw is None:
                    raw = day_hours_cfg.get(str(wd))
                raw = raw or {"start": 8, "end": 20}

                start_m = _to_hour_int(raw.get("start"), 8 * 60)
                end_m = _to_hour_int(raw.get("end"), 20 * 60)
                start_m = 8 * 60 if start_m is None else int(start_m)
                end_m = 20 * 60 if end_m is None else int(end_m)
                return max(8 * 60, start_m), min(20 * 60, end_m)

            missing = 0
            for day in days_present:
                c1_start, c1_end = _c1_window_for_day(day)
                if c1_end <= c1_start:
                    continue
                for h in range(c1_start, c1_end, 60):
                    if work_by_day_hour.get((day, h), 0) <= 0:
                        missing += 1
            if missing > 0:
                strict_violations["C1"].append(f"{missing} creneau(x) non couvert(s) 08h-20h")

        # C3 strict: tous les dimanches du mois configure doivent etre conformes
        # (08h-13h, exactement 3 agents, continu 5h sans pause).
        if flags.get("c10_sunday_three_agents_0800_1300") is True:
            sundays_to_check: List[str] = []
            try:
                cfg = config_snapshot if isinstance(config_snapshot, dict) else {}
                year = int(cfg.get("year"))
                month = int(cfg.get("month"))
                _, month_len = calendar.monthrange(year, month)
                sundays_to_check = [
                    dt_date(year, month, d).isoformat()
                    for d in range(1, month_len + 1)
                    if dt_date(year, month, d).weekday() == 6
                ]
            except Exception:
                # Fallback sur les dimanches detectes dans le schedule.
                sundays_to_check = []
                for day in sorted(days_present):
                    try:
                        yyyy, mm, dd = [int(x) for x in day.split("-")]
                        if dt_date(yyyy, mm, dd).weekday() == 6:
                            sundays_to_check.append(day)
                    except Exception:
                        continue

            non_conform_days: List[str] = []
            for day in sundays_to_check:
                try:
                    yyyy, mm, dd = [int(x) for x in day.split("-")]
                    if dt_date(yyyy, mm, dd).weekday() != 6:
                        continue
                except Exception:
                    continue
                sunday_rows = [
                    r for r in schedule
                    if str(r.get("date") or "") == day and str(r.get("slot_type") or "") == "work"
                ]
                agents = sorted({str(r.get("agent_name") or "") for r in sunday_rows})
                if len(agents) != 3:
                    non_conform_days.append(f"{day} ({len(agents)} agent(s) au lieu de 3)")
                    continue
                for agent_name in agents:
                    hours = sorted(
                        int(r.get("hour", -1))
                        for r in sunday_rows
                        if str(r.get("agent_name") or "") == agent_name
                    )
                    if hours != [8 * 60, 9 * 60, 10 * 60, 11 * 60, 12 * 60]:
                        non_conform_days.append(f"{day} ({agent_name}: horaire hors 08h-13h continu)")
                        break
            if non_conform_days:
                strict_violations["C3"].append(f"{len(non_conform_days)} dimanche(s) non conformes")
                strict_violations["C3"].extend(non_conform_days[:4])

        # C4 strict (Bloc6 min agents): chaque heure doit respecter le minimum
        if flags.get("c8_bloc6_priority_staggered") is True and demand_cells:
            bloc6_min_map: Dict[tuple[int, int], int] = defaultdict(int)
            for cell in demand_cells:
                try:
                    wd = int(getattr(cell, "day_of_week"))
                    minute = _to_hour_int(getattr(cell, "hour"), None)
                    mn = int(max(0, getattr(cell, "min_agents", 0) or 0))
                    if minute is None:
                        continue
                    bloc6_min_map[(wd, minute)] += mn
                except Exception:
                    continue
            under_min = 0
            for day in days_present:
                try:
                    yyyy, mm, dd = [int(x) for x in day.split("-")]
                    wd = dt_date(yyyy, mm, dd).weekday()
                except Exception:
                    continue
                for (day_wd, minute), req in bloc6_min_map.items():
                    if day_wd != wd or req <= 0:
                        continue
                    if work_by_day_hour.get((day, minute), 0) < req:
                        under_min += 1
            if under_min > 0:
                strict_violations["C4"].append(f"{under_min} creneau(x) sous min Bloc6")

        # C5 strict: shifts continus, sans trous (hors pauses), et 4-10h/jour
        if flags.get("c5_eight_hours_day") is True:
            broken = 0
            for (agent, day), hours in work_by_agent_day.items():
                ordered = sorted(set(int(h) for h in hours))
                if not ordered:
                    continue
                if len(ordered) < 4 or len(ordered) > 10:
                    broken += 1
                    continue
                break_hours = breaks_by_agent_day.get((agent, day), set())
                for h in range(ordered[0], ordered[-1] + 60, 60):
                    if h not in ordered and h not in break_hours:
                        broken += 1
                        break

            # Pauses orphelines: pause presente sans aucun slot de travail
            # sur le meme agent/jour => non conforme C5.
            for key, break_hours in breaks_by_agent_day.items():
                if not break_hours:
                    continue
                if key not in work_by_agent_day:
                    broken += 1

            if broken > 0:
                strict_violations["C5"].append(f"{broken} shift(s) non continus ou hors 4-10h")

        # C6 strict: une pause unique, autorisee, inseree dans un bloc continu,
        # entouree de travail, et pas plus de 6h consecutives sans pause.
        if flags.get("c4_max_6h_with_break") is True:
            bad_streak_or_break = 0
            allowed_breaks = {11 * 60, 12 * 60, 14 * 60, 15 * 60}
            for (agent, day), hours in work_by_agent_day.items():
                ordered = sorted(set(int(h) for h in hours))
                if not ordered:
                    continue
                break_hours = sorted(set(int(b) for b in breaks_by_agent_day.get((agent, day), set())))
                if len(break_hours) != 1:
                    bad_streak_or_break += 1
                    continue
                break_hour = break_hours[0]
                if break_hour not in allowed_breaks:
                    bad_streak_or_break += 1
                    continue
                if (break_hour - 60) not in ordered or (break_hour + 60) not in ordered:
                    bad_streak_or_break += 1
                    continue

                combined_slots = set(ordered)
                combined_slots.add(break_hour)
                span_start = min(min(ordered), break_hour)
                span_end = max(max(ordered), break_hour)
                if any(h not in combined_slots for h in range(span_start, span_end + 60, 60)):
                    bad_streak_or_break += 1
                    continue

                streak = 0
                max_streak = 0
                for h in range(span_start, span_end + 60, 60):
                    if h == break_hour:
                        streak = 0
                        continue
                    if h not in combined_slots:
                        bad_streak_or_break += 1
                        streak = -1
                        break
                    streak += 1
                    max_streak = max(max_streak, streak)

                if streak == -1 or max_streak > 6:
                    bad_streak_or_break += 1

            for key, break_hours in breaks_by_agent_day.items():
                if break_hours and key not in work_by_agent_day:
                    bad_streak_or_break += 1
            if bad_streak_or_break > 0:
                strict_violations["C6"].append(
                    f"{bad_streak_or_break} shift(s) sans pause unique valide, hors plage, non continue ou >6h consecutives"
                )

        # C2 strict: exactement 2 OFF par semaine par agent de base
        if flags.get("c3_weekly_off") is True:
            date_to_week: Dict[str, str] = {}
            week_to_dates: Dict[str, List[str]] = defaultdict(list)
            for d in days_present:
                try:
                    yyyy, mm, dd = [int(x) for x in d.split("-")]
                    iso = dt_date(yyyy, mm, dd).isocalendar()
                    wk = f"{iso[0]}-W{iso[1]}"
                    date_to_week[d] = wk
                    week_to_dates[wk].append(d)
                except Exception:
                    continue
            # work_by_agent_day keys are (agent_name, day). We must extract only
            # the agent_name; otherwise each tuple becomes a fake distinct "agent".
            base_names_in_sch = {
                str(ag)
                for (ag, _d) in work_by_agent_day.keys()
                if not _is_reinforcement_name(str(ag))
            }
            agent_worked_days_set: Dict[str, Set[str]] = defaultdict(set)
            for (ag, d) in work_by_agent_day:
                if not _is_reinforcement_name(str(ag)):
                    agent_worked_days_set[str(ag)].add(str(d))
            c2_violations = 0
            for wk, dates_in_week in week_to_dates.items():
                if len(dates_in_week) < 3:
                    continue  # semaine partielle: skip
                for ag in base_names_in_sch:
                    worked = agent_worked_days_set.get(ag, set())
                    off_count = sum(1 for d in dates_in_week if d not in worked)
                    if off_count != 2:
                        c2_violations += 1
            if c2_violations > 0:
                strict_violations["C2"].append(
                    f"{c2_violations} non-conformite(s) : OFF != 2j/semaine/agent"
                )

            # Contrainte mensuelle additionnelle demandee: OFF <= 9 sur la matrice du mois.
            # S'applique uniquement aux agents normaux (pas aux renforts).
            # OFF mensuel max: 10 si le mois couvre 5 semaines actives (sinon 9).
            month_weeks = set()
            for d in days_present:
                try:
                    yyyy, mm, dd = [int(x) for x in str(d).split("-")]
                    iso = dt_date(yyyy, mm, dd).isocalendar()
                    month_weeks.add((iso[0], iso[1]))
                except Exception:
                    continue
            c3_monthly_off_cap = 10 if len(month_weeks) >= 5 else 9
            month_dates = sorted(days_present)
            worked_dates_by_agent_all: Dict[str, Set[str]] = defaultdict(set)
            all_agent_names_in_schedule: Set[str] = set()
            for (ag, d) in work_by_agent_day:
                ag_name = str(ag)
                dt = str(d)
                if _is_reinforcement_name(ag_name):
                    continue
                all_agent_names_in_schedule.add(ag_name)
                worked_dates_by_agent_all[ag_name].add(dt)

            monthly_off_violations: List[str] = []
            for ag_name in sorted(all_agent_names_in_schedule):
                worked_dates = worked_dates_by_agent_all.get(ag_name, set())
                off_count = sum(1 for d in month_dates if d not in worked_dates)
                if off_count > c3_monthly_off_cap:
                    monthly_off_violations.append(
                        f"{ag_name}: {off_count} OFF/mois (max {c3_monthly_off_cap})"
                    )

            if monthly_off_violations:
                strict_violations["C2"].extend(monthly_off_violations)

        # C7 strict:
        # - sous objectif: marge 10% autorisee
        # - depassement objectif: interdit (cap strict)
        # + max 4 renforts + max 10 jours/mois par renfort.
        if flags.get("c2_strict_daily_target") is True and flags.get("c6_auto_reinforcement") is True:
            renfort_days_map: Dict[str, Set[str]] = defaultdict(set)
            for (ag, d) in work_by_agent_day:
                if _is_reinforcement_name(str(ag)):
                    renfort_days_map[str(ag)].add(str(d))
            active_renforts = [name for name, days in renfort_days_map.items() if days]
            c7_viol: List[str] = []

            cfg = config_snapshot if isinstance(config_snapshot, dict) else {}
            daily_required_hours = cfg.get("daily_required_hours") if isinstance(cfg.get("daily_required_hours"), list) else []
            exception_day = cfg.get("exception_day") if isinstance(cfg.get("exception_day"), dict) else None

            for day in sorted(days_present):
                try:
                    yyyy, mm, dd = [int(x) for x in day.split("-")]
                    current_day = dt_date(yyyy, mm, dd)
                except Exception:
                    continue

                target_hours = None
                if exception_day is not None:
                    try:
                        exc_wd = int(exception_day.get("day_of_week"))
                        exc_agents = int(max(0, exception_day.get("required_agents") or 0))
                        exc_start = _to_hour_int(exception_day.get("start"), None)
                        exc_end = _to_hour_int(exception_day.get("end"), None)
                        if current_day.weekday() == exc_wd and exc_start is not None and exc_end is not None and exc_end > exc_start and exc_agents > 0:
                            target_hours = int(((exc_end - exc_start) / 60) * exc_agents)
                    except Exception:
                        target_hours = None

                if target_hours is None and daily_required_hours:
                    idx = current_day.day - 1
                    if 0 <= idx < len(daily_required_hours):
                        try:
                            target_hours = int(max(0, round(float(daily_required_hours[idx] or 0))))
                        except Exception:
                            target_hours = None

                if target_hours is None:
                    continue

                planned_hours = int(work_total_by_day.get(day, 0))
                margin_hours = 0 if target_hours <= 0 else max(1, math.ceil(target_hours * 0.10))
                min_acceptable = max(0, target_hours - margin_hours)
                max_acceptable = target_hours
                if planned_hours < min_acceptable or planned_hours > max_acceptable:
                    c7_viol.append(
                        f"{day}: {planned_hours}h non conforme pour objectif {target_hours}h "
                        f"(plage acceptable {min_acceptable}h-{max_acceptable}h)"
                    )

                if target_hours <= 120:
                    renforts_that_day = sorted(
                        {
                            str(ag)
                            for (ag, d) in work_by_agent_day
                            if str(d) == day and _is_reinforcement_name(str(ag))
                        }
                    )
                    if renforts_that_day:
                        c7_viol.append(
                            f"{day}: renfort(s) actif(s) sous seuil 120H ({', '.join(renforts_that_day[:4])})"
                        )

            if len(active_renforts) > 4:
                c7_viol.append(f"{len(active_renforts)} renforts actifs (max 4)")
            for name, days in renfort_days_map.items():
                if len(days) > 10:
                    c7_viol.append(f"{name}: {len(days)}j/mois (max 10)")
            if c7_viol:
                strict_violations["C7"].extend(c7_viol)

    checks: List[dict] = []
    for cond in conditions:
        code = cond["code"]
        label = cond["label"]
        keys = cond["keys"]
        alert_codes = cond["alert_codes"]
        require_all = bool(cond.get("require_all", False))

        enabled = all(flags.get(k) is True for k in keys) if require_all else any(flags.get(k) is True for k in keys)
        related = [
            a
            for a in upper_alerts
            if any((f"{ac}:" in a or f"({ac})" in a) for ac in alert_codes)
        ]

        if not enabled:
            status = "inactive"
            details = "Condition non activee"
        elif strict_violations.get(code):
            status = "nok"
            details = "; ".join(strict_violations.get(code, []))
        elif related:
            status = "nok"
            details = f"{len(related)} alerte(s) detectee(s)"
        else:
            status = "ok"
            details = "Respectee dans le plan genere"

        if code == "C5" and enabled:
            c5_rule_text = "Durees autorisees: 4H, 5H, 6H, 7H, 9H, 10H"
            if details:
                details = f"{details} | {c5_rule_text}"
            else:
                details = c5_rule_text

        checks.append(
            {
                "condition": code,
                "label": label,
                "enabled": enabled,
                "status": status,
                "details": details,
            }
        )
    return checks


def _sanitize_generated_output(schedule: List[dict], alerts: List[str], tasks: List[Task]) -> tuple[List[dict], List[str]]:
    # Fallback: first real task that is not RATTRAPAGE
    fallback_task_name = next(
        (str(t.name) for t in tasks
         if str(t.name or "").strip()
         and str(t.name or "").strip().upper() != "RATTRAPAGE"),
        "TRAVAIL"
    )

    cleaned_schedule: List[dict] = []
    for row in schedule:
        item = dict(row)
        if str(item.get("task_name") or "").strip().upper() == "RATTRAPAGE":
            item["task_name"] = fallback_task_name
        cleaned_schedule.append(item)

    cleaned_alerts: List[str] = [str(alert or "").strip() for alert in (alerts or []) if str(alert or "").strip()]

    return cleaned_schedule, cleaned_alerts


def _compact_alerts_for_ui(alerts: List[str]) -> List[str]:
    if not alerts:
        return []

    per_condition_cap = {
        "C1": 6,
        "C2": 6,
        "C3": 6,
        "C4": 4,
        "C5": 6,
        "C6": 4,
        "C7": 4,
        "C8": 8,
        "C9": 4,
        "C10": 4,
    }

    kept: List[str] = []
    kept_by_condition: Dict[str, int] = defaultdict(int)
    suppressed_by_condition: Dict[str, int] = defaultdict(int)

    for msg in alerts:
        m = re.search(r"\((C\d+)\)\s*$", str(msg))
        condition = m.group(1) if m else "OTHER"
        cap = per_condition_cap.get(condition, 5)
        if kept_by_condition[condition] < cap:
            kept.append(str(msg))
            kept_by_condition[condition] += 1
        else:
            suppressed_by_condition[condition] += 1

    for condition, count in sorted(suppressed_by_condition.items()):
        if count > 0:
            kept.append(f"{condition}: {count} alerte(s) supplementaire(s) masquees")

    return kept


def _enforce_c6_continuity_on_schedule(schedule: List[dict], config_snapshot: dict | None) -> List[dict]:
    """Normalize generated shifts for C5/C6 before strict condition checks.

    - C5 keeps worked slots attached inside the day window.
    - C6 adds exactly one valid break inside a continuous span when enabled.
    """

    if not schedule:
        return schedule

    flags = ((config_snapshot or {}).get("planning_conditions") or {}) if isinstance(config_snapshot, dict) else {}
    c5_enabled = flags.get("c5_eight_hours_day") is True
    c6_enabled = flags.get("c4_max_6h_with_break") is True
    if not c5_enabled and not c6_enabled:
        return schedule
    allowed_breaks = {11 * 60, 12 * 60, 14 * 60, 15 * 60}
    max_lunch_breaks = max(1, int((config_snapshot or {}).get("max_lunch_breaks") or 4)) if isinstance(config_snapshot, dict) else 4

    day_hours_cfg = (config_snapshot or {}).get("day_hours") if isinstance(config_snapshot, dict) else None

    def _weekday_window_minutes(weekday: int) -> tuple[int, int]:
        if not isinstance(day_hours_cfg, dict):
            return 8 * 60, 20 * 60
        raw = day_hours_cfg.get(weekday)
        if raw is None:
            raw = day_hours_cfg.get(str(weekday))
        raw = raw or {"start": 8, "end": 20}
        start_m = _to_hour_int(raw.get("start"), 8 * 60)
        end_m = _to_hour_int(raw.get("end"), 20 * 60)
        if start_m is None:
            start_m = 8 * 60
        if end_m is None:
            end_m = 20 * 60
        return int(start_m), int(end_m)

    # Index mutable rows by (agent,date) for work and break.
    work_by_agent_day: Dict[tuple[str, str], List[dict]] = defaultdict(list)
    break_rows_by_agent_day: Dict[tuple[str, str], List[dict]] = defaultdict(list)

    for row in schedule:
        agent = str(row.get("agent_name") or "")
        day = str(row.get("date") or "")
        key = (agent, day)
        slot_type = str(row.get("slot_type") or "work")
        hour = int(row.get("hour", -1))
        if slot_type == "work":
            work_by_agent_day[key].append(row)
        elif slot_type == "break":
            break_rows_by_agent_day[key].append(row)

    break_load_by_day_hour: Dict[tuple[str, int], int] = defaultdict(int)
    for (agent_name, day_str), break_rows in break_rows_by_agent_day.items():
        del agent_name
        for row in break_rows:
            hour = int(row.get("hour", -1))
            if hour >= 0:
                break_load_by_day_hour[(day_str, hour)] += 1

    rows_to_remove: Set[int] = set()

    def _choose_c5_block(slot_sequence: List[int], current_hours: List[int], target_work_count: int | None = None) -> list[int] | None:
        work_count = int(target_work_count) if target_work_count is not None else len(current_hours)
        if work_count <= 0:
            return None
        if work_count > len(slot_sequence):
            return None
        best_block: list[int] | None = None
        best_score = -1
        best_center_dist: float | None = None
        current_set = set(current_hours)
        current_center = sum(current_hours) / float(len(current_hours))
        for i in range(0, len(slot_sequence) - work_count + 1):
            block = slot_sequence[i : i + work_count]
            overlap = sum(1 for h in block if h in current_set)
            center_dist = abs((sum(block) / float(len(block))) - current_center)
            if overlap > best_score or (overlap == best_score and (best_center_dist is None or center_dist < best_center_dist)):
                best_score = overlap
                best_center_dist = center_dist
                best_block = block
        return best_block

    def _choose_c6_layout(
        slot_sequence: List[int],
        current_hours: List[int],
        existing_break_hours: Set[int],
        day_str: str,
        target_work_count: int | None = None,
    ) -> tuple[list[int], int] | None:
        work_count = int(target_work_count) if target_work_count is not None else len(current_hours)
        total_span = work_count + 1
        if work_count < 2 or total_span > len(slot_sequence):
            return None

        current_set = set(current_hours)
        if current_hours:
            current_center = sum(current_hours) / float(len(current_hours))
        else:
            current_center = sum(slot_sequence) / float(len(slot_sequence))
        def _pick_best(enforce_break_cap: bool) -> tuple[list[int], int] | None:
            best_layout: tuple[list[int], int] | None = None
            best_score: tuple[int, int, int, float] | None = None

            for i in range(0, len(slot_sequence) - total_span + 1):
                span = slot_sequence[i : i + total_span]
                for break_hour in span:
                    if break_hour not in allowed_breaks:
                        continue
                    break_idx = span.index(break_hour)
                    before_count = break_idx
                    after_count = total_span - break_idx - 1
                    if before_count < 1 or after_count < 1:
                        continue
                    if before_count > 6 or after_count > 6:
                        continue

                    current_break_load = int(break_load_by_day_hour.get((day_str, break_hour), 0))
                    if enforce_break_cap and current_break_load >= max_lunch_breaks:
                        continue

                    work_block = [h for h in span if h != break_hour]
                    overlap = sum(1 for h in work_block if h in current_set)
                    break_overlap = 1 if break_hour in existing_break_hours else 0
                    center_dist = abs((sum(work_block) / float(len(work_block))) - current_center)
                    score = (overlap, break_overlap, -current_break_load, -center_dist)
                    if best_score is None or score > best_score:
                        best_score = score
                        best_layout = (work_block, break_hour)

            return best_layout

        return _pick_best(True) or _pick_best(False)

    for (agent_name, day_str), rows in work_by_agent_day.items():
        if not rows:
            continue

        try:
            yyyy, mm, dd = [int(x) for x in day_str.split("-")]
            weekday = dt_date(yyyy, mm, dd).weekday()
        except Exception:
            continue

        start_m, end_m = _weekday_window_minutes(weekday)
        if end_m <= start_m:
            continue
        slot_sequence = list(range(start_m, end_m, 60))
        if not slot_sequence:
            continue

        # C3 strict: le dimanche 08h-13h doit rester 5h continues sans pause.
        c3_sunday_strict = (
            flags.get("c10_sunday_three_agents_0800_1300") is True
            and weekday == 6
        )
        if c3_sunday_strict:
            target_c3_hours = [8 * 60, 9 * 60, 10 * 60, 11 * 60, 12 * 60]
            rows_sorted = sorted(rows, key=lambda r: int(r.get("hour", -1)))
            task_fallback = next(
                (
                    str(r.get("task_name") or "").strip()
                    for r in rows_sorted
                    if str(r.get("task_name") or "").strip()
                    and str(r.get("task_name") or "").strip().upper() != "PAUSE"
                ),
                "TRAVAIL",
            )

            keep_one_by_hour: Dict[int, dict] = {}
            for row in rows_sorted:
                hour = int(row.get("hour", -1))
                if hour not in target_c3_hours:
                    rows_to_remove.add(id(row))
                    continue
                if hour in keep_one_by_hour:
                    rows_to_remove.add(id(row))
                    continue
                keep_one_by_hour[hour] = row

            for hour in target_c3_hours:
                if hour not in keep_one_by_hour:
                    schedule.append(
                        {
                            "date": day_str,
                            "hour": int(hour),
                            "time": _hour_to_hhmm(int(hour)),
                            "agent_name": agent_name,
                            "task_name": task_fallback,
                            "slot_type": "work",
                        }
                    )

            # C3 impose explicitement "sans pause" le dimanche 08h-13h.
            for br in break_rows_by_agent_day.get((agent_name, day_str), []):
                break_hour = int(br.get("hour", -1))
                if break_hour >= 0:
                    break_load_by_day_hour[(day_str, break_hour)] = max(0, int(break_load_by_day_hour.get((day_str, break_hour), 0)) - 1)
                rows_to_remove.add(id(br))
            continue

        rows_sorted = sorted(rows, key=lambda r: int(r.get("hour", -1)))
        current_hours = [int(r.get("hour", -1)) for r in rows_sorted]
        break_rows = sorted(break_rows_by_agent_day.get((agent_name, day_str), []), key=lambda r: int(r.get("hour", -1)))
        break_hours = {int(r.get("hour", -1)) for r in break_rows}

        for break_hour in break_hours:
            if break_hour >= 0:
                break_load_by_day_hour[(day_str, break_hour)] = max(0, int(break_load_by_day_hour.get((day_str, break_hour), 0)) - 1)

        target_work_hours: list[int] | None = None
        target_break_hour: int | None = None

        target_work_count = len(rows_sorted)
        if c5_enabled:
            # C5 hard target per day: enforce [4..10] attached hours when possible.
            target_work_count = max(4, min(10, target_work_count))
            target_work_count = min(target_work_count, len(slot_sequence))

        if c6_enabled:
            # Reserve one slot for break in C6 mode.
            if target_work_count >= len(slot_sequence):
                target_work_count = max(2, len(slot_sequence) - 1)
            chosen_layout = _choose_c6_layout(slot_sequence, current_hours, break_hours, day_str, target_work_count=target_work_count)
            if chosen_layout is not None:
                target_work_hours, target_break_hour = chosen_layout
        elif c5_enabled and len(slot_sequence) >= 1:
            target_work_hours = _choose_c5_block(slot_sequence, current_hours, target_work_count=target_work_count)

        if target_work_hours is not None:
            task_fallback = next(
                (
                    str(r.get("task_name") or "").strip()
                    for r in rows_sorted
                    if str(r.get("task_name") or "").strip()
                    and str(r.get("task_name") or "").strip().upper() != "PAUSE"
                ),
                "TRAVAIL",
            )

            # Expand short shifts to C5 target by creating additional contiguous rows.
            while len(rows_sorted) < len(target_work_hours):
                new_row = {
                    "date": day_str,
                    "hour": int(target_work_hours[len(rows_sorted)]),
                    "time": _hour_to_hhmm(int(target_work_hours[len(rows_sorted)])),
                    "agent_name": agent_name,
                    "task_name": task_fallback,
                    "slot_type": "work",
                }
                schedule.append(new_row)
                rows_sorted.append(new_row)

            # Shrink long shifts to C5 target by removing overflow rows.
            if len(rows_sorted) > len(target_work_hours):
                for extra_row in rows_sorted[len(target_work_hours):]:
                    rows_to_remove.add(id(extra_row))
                rows_sorted = rows_sorted[: len(target_work_hours)]

            for idx, row in enumerate(rows_sorted):
                row["hour"] = int(target_work_hours[idx])

        if not c6_enabled:
            continue

        if target_break_hour is None:
            for extra_row in break_rows:
                rows_to_remove.add(id(extra_row))
            continue

        break_load_by_day_hour[(day_str, int(target_break_hour))] = int(break_load_by_day_hour.get((day_str, int(target_break_hour)), 0)) + 1

        if break_rows:
            primary_break_row = break_rows[0]
            primary_break_row["hour"] = int(target_break_hour)
            primary_break_row["slot_type"] = "break"
            primary_break_row["task_name"] = str(primary_break_row.get("task_name") or "PAUSE")
            for extra_row in break_rows[1:]:
                rows_to_remove.add(id(extra_row))
        else:
            schedule.append(
                {
                    "date": day_str,
                    "hour": int(target_break_hour),
                    "time": _hour_to_hhmm(int(target_break_hour)),
                    "agent_name": agent_name,
                    "task_name": "PAUSE",
                    "slot_type": "break",
                }
            )

    if c6_enabled:
        for key, break_rows in break_rows_by_agent_day.items():
            if key in work_by_agent_day:
                continue
            for row in break_rows:
                rows_to_remove.add(id(row))

    # Rebuild work hours after repositioning to identify orphaned breaks
    final_work_hours: Dict[tuple[str, str], Set[int]] = defaultdict(set)
    for row in schedule:
        if row.get("slot_type") == "work":
            agent = str(row.get("agent_name") or "")
            day = str(row.get("date") or "")
            hour = int(row.get("hour", -1))
            if hour >= 0:
                final_work_hours[(agent, day)].add(hour)

    # Remove breaks that do not have work before and after, and any break overlapping work.
    for row in schedule:
        if row.get("slot_type") == "break":
            agent = str(row.get("agent_name") or "")
            day = str(row.get("date") or "")
            break_hour = int(row.get("hour", -1))
            work_hours = final_work_hours.get((agent, day), set())
            
            if break_hour < 0 or not work_hours:
                # Break has no valid hour or no work in this day
                rows_to_remove.add(id(row))
            else:
                if break_hour in work_hours:
                    rows_to_remove.add(id(row))
                    continue
                # Check if there's work before and after the break
                has_work_before = any(h < break_hour for h in work_hours)
                has_work_after = any(h > break_hour for h in work_hours)
                if not (has_work_before and has_work_after):
                    rows_to_remove.add(id(row))

    # Keep at most one break per agent/day (C6.4), prefer the earliest valid one.
    breaks_by_agent_day_final: Dict[tuple[str, str], List[dict]] = defaultdict(list)
    for row in schedule:
        if row.get("slot_type") != "break" or id(row) in rows_to_remove:
            continue
        key = (str(row.get("agent_name") or ""), str(row.get("date") or ""))
        breaks_by_agent_day_final[key].append(row)
    for _key, brs in breaks_by_agent_day_final.items():
        if len(brs) <= 1:
            continue
        brs_sorted = sorted(brs, key=lambda r: int(r.get("hour", -1)))
        for extra_row in brs_sorted[1:]:
            rows_to_remove.add(id(extra_row))

    if rows_to_remove:
        schedule = [row for row in schedule if id(row) not in rows_to_remove]

    return schedule


def _repair_c1_coverage_after_c6(schedule: List[dict], config_snapshot: dict | None) -> List[dict]:
    if not schedule:
        return schedule

    cfg = config_snapshot if isinstance(config_snapshot, dict) else {}
    flags = (cfg.get("planning_conditions") or {}) if isinstance(cfg, dict) else {}
    if flags.get("c1_coverage_active") is not True:
        return schedule

    c7_active = (
        flags.get("c2_strict_daily_target") is True
        and flags.get("c6_auto_reinforcement") is True
    )
    day_hours_cfg = cfg.get("day_hours") if isinstance(cfg, dict) else None
    daily_required_hours = cfg.get("daily_required_hours") if isinstance(cfg.get("daily_required_hours"), list) else []

    def _weekday_window_minutes(weekday: int) -> tuple[int, int]:
        if not isinstance(day_hours_cfg, dict):
            return 8 * 60, 20 * 60
        raw = day_hours_cfg.get(weekday)
        if raw is None:
            raw = day_hours_cfg.get(str(weekday))
        raw = raw or {"start": 8, "end": 20}
        start_m = _to_hour_int(raw.get("start"), 8 * 60)
        end_m = _to_hour_int(raw.get("end"), 20 * 60)
        return int(start_m or 8 * 60), int(end_m or 20 * 60)

    def _daily_target_minutes(day_value: dt_date) -> int:
        if not daily_required_hours:
            return 0
        idx = day_value.day - 1
        if idx < 0 or idx >= len(daily_required_hours):
            return 0
        try:
            return int(max(0, round(float(daily_required_hours[idx] or 0))))
        except Exception:
            return 0

    work_by_day_hour: Dict[tuple[str, int], int] = defaultdict(int)
    work_rows_by_agent_day: Dict[tuple[str, str], List[dict]] = defaultdict(list)
    break_hours_by_agent_day: Dict[tuple[str, str], Set[int]] = defaultdict(set)
    days_present: Set[str] = set()

    for row in schedule:
        day = str(row.get("date") or "")
        if not day:
            continue
        days_present.add(day)
        agent = str(row.get("agent_name") or "")
        hour = int(row.get("hour", -1))
        key = (agent, day)
        if str(row.get("slot_type") or "work") == "work":
            work_rows_by_agent_day[key].append(row)
            if hour >= 0:
                work_by_day_hour[(day, hour)] += 1
        elif hour >= 0 and str(row.get("slot_type") or "") == "break":
            break_hours_by_agent_day[key].add(hour)

    for day in sorted(days_present):
        try:
            yyyy, mm, dd = [int(x) for x in day.split("-")]
            day_obj = dt_date(yyyy, mm, dd)
        except Exception:
            continue

        if c7_active and _daily_target_minutes(day_obj) <= 0:
            continue

        start_m, end_m = _weekday_window_minutes(day_obj.weekday())
        c1_start = max(8 * 60, start_m)
        c1_end = min(20 * 60, end_m)
        if c1_end <= c1_start:
            continue

        missing_hours = [
            hour for hour in range(c1_start, c1_end, 60)
            if work_by_day_hour.get((day, hour), 0) <= 0
        ]
        if not missing_hours:
            continue

        agent_day_keys = [key for key in work_rows_by_agent_day.keys() if key[1] == day]
        for missing_h in missing_hours:
            if work_by_day_hour.get((day, missing_h), 0) > 0:
                continue

            repaired = False
            for key in agent_day_keys:
                rows = sorted(work_rows_by_agent_day[key], key=lambda r: int(r.get("hour", -1)))
                if not rows:
                    continue
                break_hours = sorted(break_hours_by_agent_day.get(key, set()))
                work_hours = sorted(int(r.get("hour", -1)) for r in rows if int(r.get("hour", -1)) >= 0)
                if missing_h in work_hours or missing_h in break_hours:
                    continue

                donor_hour = None
                if break_hours:
                    break_h = break_hours[0]
                    before = [h for h in work_hours if h < break_h]
                    after = [h for h in work_hours if h > break_h]
                    if break_h < missing_h and after and max(after) == missing_h - 60 and before:
                        donor_hour = min(before)
                    elif break_h > missing_h and before and min(before) == missing_h + 60 and after:
                        donor_hour = max(after)
                else:
                    if work_hours and max(work_hours) == missing_h - 60:
                        donor_hour = min(work_hours)
                    elif work_hours and min(work_hours) == missing_h + 60:
                        donor_hour = max(work_hours)

                if donor_hour is None:
                    continue

                donor_row = next((row for row in rows if int(row.get("hour", -1)) == donor_hour), None)
                if donor_row is None:
                    continue

                donor_row["hour"] = int(missing_h)
                donor_row["time"] = _hour_to_hhmm(int(missing_h))
                work_by_day_hour[(day, donor_hour)] = max(0, work_by_day_hour.get((day, donor_hour), 0) - 1)
                work_by_day_hour[(day, missing_h)] = work_by_day_hour.get((day, missing_h), 0) + 1
                repaired = True
                break

            if repaired:
                continue

    return schedule


def _repair_c7_daily_cap_after_postprocess(schedule: List[dict], config_snapshot: dict | None) -> List[dict]:
    if not schedule:
        return schedule

    cfg = config_snapshot if isinstance(config_snapshot, dict) else {}
    flags = (cfg.get("planning_conditions") or {}) if isinstance(cfg, dict) else {}
    c7_active = (
        flags.get("c2_strict_daily_target") is True
        and flags.get("c6_auto_reinforcement") is True
    )
    if not c7_active:
        return schedule

    c1_active = flags.get("c1_coverage_active") is True
    day_hours_cfg = cfg.get("day_hours") if isinstance(cfg, dict) else None
    daily_required_hours = cfg.get("daily_required_hours") if isinstance(cfg.get("daily_required_hours"), list) else []
    exception_day = cfg.get("exception_day") if isinstance(cfg.get("exception_day"), dict) else None

    def _weekday_window_minutes(weekday: int) -> tuple[int, int]:
        if not isinstance(day_hours_cfg, dict):
            return 8 * 60, 20 * 60
        raw = day_hours_cfg.get(weekday)
        if raw is None:
            raw = day_hours_cfg.get(str(weekday))
        raw = raw or {"start": 8, "end": 20}
        start_m = _to_hour_int(raw.get("start"), 8 * 60)
        end_m = _to_hour_int(raw.get("end"), 20 * 60)
        return int(start_m or 8 * 60), int(end_m or 20 * 60)

    def _target_for_day(day_obj: dt_date) -> int:
        if exception_day is not None:
            try:
                exc_wd = int(exception_day.get("day_of_week"))
                exc_agents = int(max(0, exception_day.get("required_agents") or 0))
                exc_start = _to_hour_int(exception_day.get("start"), None)
                exc_end = _to_hour_int(exception_day.get("end"), None)
                if (
                    day_obj.weekday() == exc_wd
                    and exc_agents > 0
                    and exc_start is not None
                    and exc_end is not None
                    and exc_end > exc_start
                ):
                    return int(((exc_end - exc_start) / 60) * exc_agents)
            except Exception:
                pass

        idx = day_obj.day - 1
        if 0 <= idx < len(daily_required_hours):
            try:
                return int(max(0, round(float(daily_required_hours[idx] or 0))))
            except Exception:
                return 0
        return 0

    work_rows = [row for row in schedule if str(row.get("slot_type") or "work") == "work"]
    rows_by_date: Dict[str, List[dict]] = defaultdict(list)
    break_hours_by_agent_day: Dict[tuple[str, str], Set[int]] = defaultdict(set)
    for row in work_rows:
        rows_by_date[str(row.get("date") or "")].append(row)
    for row in schedule:
        if str(row.get("slot_type") or "") != "break":
            continue
        day_str = str(row.get("date") or "")
        agent_name = str(row.get("agent_name") or "")
        hour_value = int(row.get("hour", -1))
        if day_str and agent_name and hour_value >= 0:
            break_hours_by_agent_day[(agent_name, day_str)].add(hour_value)

    rows_to_remove: Set[int] = set()
    for day_str, rows in rows_by_date.items():
        if not day_str:
            continue
        try:
            yyyy, mm, dd = [int(x) for x in day_str.split("-")]
            day_obj = dt_date(yyyy, mm, dd)
        except Exception:
            continue

        day_target = _target_for_day(day_obj)
        overflow = len(rows) - day_target
        if overflow <= 0:
            continue

        start_m, end_m = _weekday_window_minutes(day_obj.weekday())
        c1_start = max(8 * 60, start_m)
        c1_end = min(20 * 60, end_m)
        slot_coverage_count: Dict[int, int] = defaultdict(int)
        for rr in rows:
            hour_value = int(rr.get("hour", -1))
            if c1_start <= hour_value < c1_end:
                slot_coverage_count[hour_value] += 1

        work_rows_by_agent_day: Dict[str, List[dict]] = defaultdict(list)
        for rr in rows:
            work_rows_by_agent_day[str(rr.get("agent_name") or "")].append(rr)

        def _protected_floor(hour_value: int) -> int:
            if c1_active and day_target > 0 and c1_start <= hour_value < c1_end:
                return 1
            return 0

        def _agent_work_hours(agent_name: str) -> List[int]:
            return sorted(
                int(r.get("hour", -1))
                for r in work_rows_by_agent_day.get(agent_name, [])
                if id(r) not in rows_to_remove and int(r.get("hour", -1)) >= 0
            )

        def _can_remove_single_row(row: dict) -> bool:
            agent_name = str(row.get("agent_name") or "")
            hour_value = int(row.get("hour", -1))
            work_hours = _agent_work_hours(agent_name)
            if hour_value not in work_hours:
                return False
            if len(work_hours) <= 4:
                return False
            if hour_value not in {work_hours[0], work_hours[-1]}:
                return False
            if slot_coverage_count.get(hour_value, 0) <= _protected_floor(hour_value):
                return False
            return True

        def _remove_row(row: dict) -> None:
            hour_value = int(row.get("hour", -1))
            rows_to_remove.add(id(row))
            if c1_start <= hour_value < c1_end:
                slot_coverage_count[hour_value] = max(0, slot_coverage_count.get(hour_value, 0) - 1)

        removed = 0
        while removed < overflow:
            candidates = []
            for row in rows:
                if id(row) in rows_to_remove:
                    continue
                if not _can_remove_single_row(row):
                    continue
                agent_name = str(row.get("agent_name") or "")
                hour_value = int(row.get("hour", -1))
                work_hours = _agent_work_hours(agent_name)
                candidates.append((
                    0 if _is_reinforcement_name(agent_name) else 1,
                    -(slot_coverage_count.get(hour_value, 0) - _protected_floor(hour_value)),
                    -len(work_hours),
                    -hour_value,
                    row,
                ))
            if not candidates:
                break
            candidates.sort(key=lambda item: item[:-1])
            _remove_row(candidates[0][-1])
            removed += 1

        remaining_overflow = overflow - removed
        if remaining_overflow > 0:
            block_candidates = []
            for agent_name in sorted(work_rows_by_agent_day.keys()):
                work_hours = _agent_work_hours(agent_name)
                if not work_hours or len(work_hours) > remaining_overflow:
                    continue
                if any(slot_coverage_count.get(hour_value, 0) <= _protected_floor(hour_value) for hour_value in work_hours):
                    continue
                block_rows = [
                    row for row in work_rows_by_agent_day.get(agent_name, [])
                    if id(row) not in rows_to_remove and int(row.get("hour", -1)) in set(work_hours)
                ]
                if len(block_rows) != len(work_hours):
                    continue
                block_candidates.append((
                    0 if _is_reinforcement_name(agent_name) else 1,
                    -len(work_hours),
                    -max(work_hours),
                    agent_name,
                    block_rows,
                ))
            block_candidates.sort()
            for _priority, _size, _hour, _agent_name, block_rows in block_candidates:
                if remaining_overflow <= 0:
                    break
                if len(block_rows) > remaining_overflow:
                    continue
                for row in block_rows:
                    _remove_row(row)
                remaining_overflow -= len(block_rows)

    if rows_to_remove:
        schedule = [row for row in schedule if id(row) not in rows_to_remove]

    return schedule

Base.metadata.create_all(bind=engine)

app = FastAPI(title="WFM Planner API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {
        "status": "ok",
        "message": "WFM backend is running.",
        "frontend_url": "http://127.0.0.1:5173",
        "docs_url": "http://127.0.0.1:8002/docs",
    }


@app.get("/health")
def health():
    return {"status": "ok"}


def _to_int(value, default=None):
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except Exception:
        return default


def _to_hour_int(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, str) and ":" in value:
        try:
            hh, mm = value.split(":", 1)
            return int(hh) * 60 + int(mm)
        except Exception:
            return default
    as_int = _to_int(value, default)
    if as_int is None:
        return default
    if as_int <= 24:
        return int(as_int) * 60
    return int(as_int)


def _hour_to_hhmm(hour: int) -> str:
    total_minutes = int(hour)
    if total_minutes <= 24:
        total_minutes *= 60
    hh = total_minutes // 60
    mm = total_minutes % 60
    return f"{hh:02d}:{mm:02d}"


def _serialize_hour_value(value, default=None):
    minute_value = _to_hour_int(value, None)
    if minute_value is None:
        return default
    return _hour_to_hhmm(int(minute_value))


def _serialize_fixed_windows(windows):
    if not isinstance(windows, list):
        return windows

    serialized = []
    for window in windows:
        if not isinstance(window, dict):
            serialized.append(window)
            continue
        item = dict(window)
        if "start" in item:
            item["start"] = _serialize_hour_value(item.get("start"), item.get("start"))
        if "end" in item:
            item["end"] = _serialize_hour_value(item.get("end"), item.get("end"))
        serialized.append(item)
    return serialized


def _serialize_agent(agent: Agent | None) -> dict | None:
    if agent is None:
        return None
    return {
        "id": agent.id,
        "name": agent.name,
        "max_end_hour": _serialize_hour_value(agent.max_end_hour, None),
        "monthly_target_hours": agent.monthly_target_hours,
        "task_ids": [t.id for t in agent.tasks],
    }


def _serialize_task(task: Task | None) -> dict | None:
    if task is None:
        return None
    return {
        "id": task.id,
        "name": task.name,
        "color": task.color,
        "min_start_agents": task.min_start_agents,
        "min_end_agents": task.min_end_agents,
        "fixed_windows": _serialize_fixed_windows(task.fixed_windows),
    }


def _serialize_schedule_entry(entry: ScheduleEntry | dict) -> dict:
    if isinstance(entry, dict):
        hour_value = _to_hour_int(entry.get("hour", entry.get("time")), 0)
        return {
            "id": entry.get("id"),
            "date": entry.get("date"),
            "hour": _hour_to_hhmm(int(hour_value)),
            "time": _hour_to_hhmm(int(hour_value)),
            "agent_name": entry.get("agent_name"),
            "task_name": entry.get("task_name"),
            "slot_type": entry.get("slot_type"),
        }

    return {
        "id": entry.id,
        "date": entry.date,
        "hour": _hour_to_hhmm(entry.hour),
        "time": _hour_to_hhmm(entry.hour),
        "agent_name": entry.agent_name,
        "task_name": entry.task_name,
        "slot_type": entry.slot_type,
    }


def _serialize_config_snapshot_hours(snapshot):
    if not isinstance(snapshot, dict):
        return snapshot

    serialized = dict(snapshot)

    day_hours = serialized.get("day_hours")
    if isinstance(day_hours, dict):
        next_day_hours = {}
        for key, value in day_hours.items():
            if isinstance(value, dict):
                next_day_hours[key] = {
                    **value,
                    "start": _serialize_hour_value(value.get("start"), value.get("start")),
                    "end": _serialize_hour_value(value.get("end"), value.get("end")),
                }
            else:
                next_day_hours[key] = value
        serialized["day_hours"] = next_day_hours

    shift_options = serialized.get("shift_options")
    if isinstance(shift_options, list):
        serialized["shift_options"] = [
            {
                **option,
                "start": _serialize_hour_value(option.get("start"), option.get("start")),
                "end": _serialize_hour_value(option.get("end"), option.get("end")),
            }
            if isinstance(option, dict) else option
            for option in shift_options
        ]

    peak_hours = serialized.get("peak_hours")
    if isinstance(peak_hours, list):
        serialized["peak_hours"] = [_serialize_hour_value(value, value) for value in peak_hours]

    lunch_slots = serialized.get("lunch_slots")
    if isinstance(lunch_slots, list):
        serialized["lunch_slots"] = [
            [_serialize_hour_value(value, value) for value in slot]
            if isinstance(slot, list) else slot
            for slot in lunch_slots
        ]

    exception_day = serialized.get("exception_day")
    if isinstance(exception_day, dict):
        serialized["exception_day"] = {
            **exception_day,
            "start": _serialize_hour_value(exception_day.get("start"), exception_day.get("start")),
            "end": _serialize_hour_value(exception_day.get("end"), exception_day.get("end")),
        }

    return serialized


def _sanitize_schedule_entry_row(plan_id: str, row: dict) -> dict | None:
    hour = _to_hour_int(row.get("hour", row.get("time")), None)
    date_value = str(row.get("date") or "").strip()
    agent_name = str(row.get("agent_name") or "").strip()
    task_name = str(row.get("task_name") or "").strip()
    slot_type = str(row.get("slot_type") or "work").strip() or "work"

    if not plan_id or hour is None or not date_value or not agent_name or not task_name:
        return None

    return {
        "plan_id": plan_id,
        "date": date_value,
        "hour": int(hour),
        "agent_name": agent_name,
        "task_name": task_name,
        "slot_type": slot_type,
    }


def _to_float(value, default=0.0):
    if value is None or value == "":
        return default
    try:
        return float(value)
    except Exception:
        return default


def _extract_day_number(value):
    if value is None:
        return None
    if isinstance(value, dt_datetime):
        d = int(value.day)
        return d if 1 <= d <= 31 else None
    if isinstance(value, dt_date):
        d = int(value.day)
        return d if 1 <= d <= 31 else None
    if isinstance(value, (int, float)):
        d = int(value)
        return d if 1 <= d <= 31 else None
    text = str(value).strip()
    if not text:
        return None

    # Accept ISO-style dates (YYYY-MM-DD) and use the day part.
    if "-" in text:
        parts = text.split("-")
        if len(parts) >= 3:
            try:
                day_part = re.findall(r"\d+", parts[-1])
                if not day_part:
                    raise ValueError("no day")
                d = int(day_part[0])
                return d if 1 <= d <= 31 else None
            except Exception:
                pass

    # Accept values like 01/03/2026 or 1/3.
    if "/" in text:
        parts = text.split("/")
        if parts:
            try:
                day_part = re.findall(r"\d+", parts[0])
                if not day_part:
                    raise ValueError("no day")
                d = int(day_part[0])
                return d if 1 <= d <= 31 else None
            except Exception:
                pass

    # Fallback to numeric day value in plain text.
    try:
        d = int(float(text))
        return d if 1 <= d <= 31 else None
    except Exception:
        return None


def _parse_daily_hours_rows(rows: List[dict]):
    # Returns a 31-length list with imported hours by day (1..31).
    daily_hours = [0.0 for _ in range(31)]
    imported_count = 0

    def _parse_hours_value(raw):
        if raw is None:
            return None
        if isinstance(raw, str):
            text = raw.strip().replace(",", ".")
            if not text:
                return None
            try:
                return max(0, int(round(float(text))))
            except Exception:
                return None
        try:
            return max(0, int(round(float(raw))))
        except Exception:
            return None

    def _parse_hours_tokens(raw) -> List[float]:
        if raw is None:
            return []
        if isinstance(raw, (int, float)):
            value = _parse_hours_value(raw)
            return [value] if value is not None else []
        text = str(raw).strip()
        if not text:
            return []
        for sep in [";", "|", "\\t", "\n"]:
            text = text.replace(sep, ",")
        tokens = [tok.strip() for tok in text.split(",") if tok.strip()]
        out = []
        for tok in tokens:
            value = _parse_hours_value(tok)
            if value is not None:
                out.append(value)
        return out

    # Format 1: explicit day + hours columns.
    for row in rows:
        day_raw = row.get("day") or row.get("jour") or row.get("date")
        day = _extract_day_number(day_raw)
        if day is None:
            continue

        hours = _parse_hours_value(
            row.get("hours")
            or row.get("heures")
            or row.get("heure")
            or row.get("daily_hours")
        )
        if hours is None:
            continue

        daily_hours[day - 1] = hours
        imported_count += 1

    if imported_count > 0:
        return daily_hours, imported_count

    # Format 2: headers are day numbers (1..31), value in row cells.
    for row in rows:
        for key, raw_value in row.items():
            key_text = str(key or "").strip()
            if key_text in {"day", "jour", "date", "hours", "heures", "heure", "daily_hours"}:
                continue
            day = _extract_day_number(key_text)
            if day is None:
                continue
            value = _parse_hours_value(raw_value)
            if value is None:
                continue
            daily_hours[day - 1] = value
            imported_count += 1

    if imported_count > 0:
        return daily_hours, imported_count

    # Format 3: single column 'hours/heures/heure/daily_hours' in row order (day1..dayN).
    sequential_values: List[float] = []
    for row in rows:
        raw_value = (
            row.get("hours")
            or row.get("heures")
            or row.get("heure")
            or row.get("daily_hours")
        )
        if raw_value is None:
            continue
        sequential_values.extend(_parse_hours_tokens(raw_value))

    if sequential_values:
        for idx, value in enumerate(sequential_values[:31]):
            daily_hours[idx] = value
            imported_count += 1

        return daily_hours, imported_count


def _clean_header(v: str) -> str:
    return (v or "").strip().lower().replace(" ", "_")


def _normalize_rows(rows: List[List]):
    if not rows:
        return []
    headers = [_clean_header(str(x)) for x in rows[0]]
    out = []
    for row in rows[1:]:
        if all(x is None or str(x).strip() == "" for x in row):
            continue
        d = {}
        for i, h in enumerate(headers):
            if h:
                d[h] = row[i] if i < len(row) else None
        out.append(d)
    return out


def _split_skills(raw):
    if raw is None:
        return []
    text = str(raw)
    for sep in ["/", ";", "|"]:
        text = text.replace(sep, ",")
    return [x.strip() for x in text.split(",") if x.strip()]


def _upsert_task(db: Session, row: dict):
    name = str(row.get("name") or row.get("task") or "").strip()
    if not name:
        return None, False
    existing = db.query(Task).filter(Task.name == name).first()
    if existing:
        return existing, False
    fixed_windows = row.get("fixed_windows")
    if isinstance(fixed_windows, str) and fixed_windows.strip():
        try:
            fixed_windows = json.loads(fixed_windows)
        except Exception:
            fixed_windows = None
    task = Task(
        name=name,
        color=str(row.get("color") or "#4C78A8"),
        min_start_agents=_to_int(row.get("min_start_agents"), 0) or 0,
        min_end_agents=_to_int(row.get("min_end_agents"), 0) or 0,
        fixed_windows=fixed_windows,
    )
    db.add(task)
    db.flush()
    return task, True


def _upsert_agent(db: Session, row: dict):
    name = str(row.get("name") or row.get("agent") or "").strip()
    if not name:
        return None, False
    existing = db.query(Agent).filter(Agent.name == name).first()
    if existing:
        return existing, False

    task_names = _split_skills(row.get("skills") or row.get("tasks") or row.get("competences"))
    tasks = []
    for task_name in task_names:
        t = db.query(Task).filter(Task.name == task_name).first()
        if t:
            tasks.append(t)

    agent = Agent(
        name=name,
        max_end_hour=_to_int(row.get("max_end_hour"), None),
        monthly_target_hours=_to_int(row.get("monthly_target_hours"), 160) or 160,
        tasks=tasks,
    )
    db.add(agent)
    db.flush()
    return agent, True


def _parse_csv_rows(content: bytes):
    text = content.decode("utf-8-sig", errors="ignore")
    reader = csv.reader(io.StringIO(text))
    return [row for row in reader]


def _import_workbook_content(db: Session, filename: str, content: bytes):
    task_rows = []
    agent_rows = []
    demand_rows = []
    daily_hours_rows = []

    lower_name = filename.lower()
    if lower_name.endswith(".xlsx"):
        wb = load_workbook(io.BytesIO(content), data_only=True)
        sheets = {s.lower(): s for s in wb.sheetnames}

        if "tasks" in sheets:
            ws = wb[sheets["tasks"]]
            task_rows = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])
        if "agents" in sheets:
            ws = wb[sheets["agents"]]
            agent_rows = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])
        if "demand" in sheets:
            ws = wb[sheets["demand"]]
            demand_rows = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])
        if "hours" in sheets:
            ws = wb[sheets["hours"]]
            daily_hours_rows = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])
        if "heures" in sheets:
            ws = wb[sheets["heures"]]
            daily_hours_rows = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])
        if "objectifs" in sheets:
            ws = wb[sheets["objectifs"]]
            daily_hours_rows = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])

        if not task_rows and not agent_rows and not demand_rows and wb.sheetnames:
            ws = wb[wb.sheetnames[0]]
            generic = _normalize_rows([list(r) for r in ws.iter_rows(values_only=True)])
            headers = set(generic[0].keys()) if generic else set()
            if "percent_required" in headers or "hour" in headers:
                demand_rows = generic
            elif "hours" in headers or "heures" in headers or "heure" in headers or "daily_hours" in headers:
                daily_hours_rows = generic
            elif "skills" in headers or "competences" in headers:
                agent_rows = generic
            else:
                task_rows = generic
    elif lower_name.endswith(".csv"):
        generic = _normalize_rows(_parse_csv_rows(content))
        headers = set(generic[0].keys()) if generic else set()
        if "percent_required" in headers or "hour" in headers:
            demand_rows = generic
        elif "hours" in headers or "heures" in headers or "heure" in headers or "daily_hours" in headers:
            daily_hours_rows = generic
        elif "skills" in headers or "competences" in headers:
            agent_rows = generic
        else:
            task_rows = generic
    else:
        raise HTTPException(status_code=400, detail="Format supporte: .csv ou .xlsx")

    created_tasks = 0
    created_agents = 0

    for row in task_rows:
        _, created = _upsert_task(db, row)
        if created:
            created_tasks += 1

    db.flush()

    for row in agent_rows:
        _, created = _upsert_agent(db, row)
        if created:
            created_agents += 1

    db.commit()

    task_name_map = {t.name: t.id for t in db.query(Task).all()}
    imported_demand = []
    skipped_demand = 0
    for row in demand_rows:
        raw_name = str(row.get("task") or row.get("task_name") or row.get("name") or "").strip()
        task_id = _to_int(row.get("task_id"), None)
        if task_id is None and raw_name:
            task_id = task_name_map.get(raw_name)
        if task_id is None:
            skipped_demand += 1
            continue
        day = _to_int(row.get("day") or row.get("day_of_week"), None)
        hour = _to_hour_int(row.get("hour"), None)
        percent = _to_float(row.get("percent") or row.get("percent_required"), 0.0)
        if day is None or hour is None:
            skipped_demand += 1
            continue
        imported_demand.append(
            {
                "task_id": task_id,
                "day_of_week": day,
                "hour": hour,
                "percent_required": percent,
            }
        )

    imported_daily_hours, imported_daily_hours_count = _parse_daily_hours_rows(daily_hours_rows)

    return {
        "created_tasks": created_tasks,
        "created_agents": created_agents,
        "imported_demand": imported_demand,
        "skipped_demand": skipped_demand,
        "imported_daily_hours": imported_daily_hours,
        "imported_daily_hours_count": imported_daily_hours_count,
    }


@app.post("/tasks", response_model=TaskRead)
def create_task(payload: TaskCreate, db: Session = Depends(get_db)):
    if db.query(Task).filter(Task.name == payload.name).first():
        raise HTTPException(status_code=400, detail="Task already exists")

    task = Task(
        name=payload.name,
        color=payload.color,
        min_start_agents=payload.min_start_agents,
        min_end_agents=payload.min_end_agents,
        fixed_windows=payload.fixed_windows,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return _serialize_task(task)


@app.get("/tasks", response_model=List[TaskRead])
def list_tasks(db: Session = Depends(get_db)):
    return [_serialize_task(task) for task in db.query(Task).order_by(Task.name).all()]


@app.patch("/tasks/{task_id}", response_model=TaskRead)
def update_task(task_id: int, payload: TaskUpdate, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    existing = db.query(Task).filter(Task.name == payload.name, Task.id != task_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Task already exists")

    task.name = payload.name.strip()
    db.commit()
    db.refresh(task)
    return _serialize_task(task)


@app.delete("/tasks/{task_id}")
def delete_task(task_id: int, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    db.query(DemandProfile).filter(DemandProfile.task_id == task_id).delete()
    task.agents = []
    db.delete(task)
    db.commit()
    return {"ok": True}


@app.post("/agents", response_model=AgentRead)
def create_agent(payload: AgentCreate, db: Session = Depends(get_db)):
    if db.query(Agent).filter(Agent.name == payload.name).first():
        raise HTTPException(status_code=400, detail="Agent already exists")

    tasks = []
    if payload.task_ids:
        tasks = db.query(Task).filter(Task.id.in_(payload.task_ids)).all()

    agent = Agent(
        name=payload.name,
        max_end_hour=_to_hour_int(payload.max_end_hour, None),
        monthly_target_hours=payload.monthly_target_hours,
        tasks=tasks,
    )
    db.add(agent)
    db.commit()
    db.refresh(agent)

    return _serialize_agent(agent)


@app.get("/agents", response_model=List[AgentRead])
def list_agents(db: Session = Depends(get_db)):
    agents = db.query(Agent).order_by(Agent.name).all()
    return [_serialize_agent(agent) for agent in agents]


@app.patch("/agents/{agent_id}", response_model=AgentRead)
def update_agent(agent_id: int, payload: AgentUpdate, db: Session = Depends(get_db)):
    agent = db.query(Agent).filter(Agent.id == agent_id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    tasks = []
    if payload.task_ids:
        tasks = db.query(Task).filter(Task.id.in_(payload.task_ids)).all()
    agent.tasks = tasks

    db.commit()
    db.refresh(agent)
    return _serialize_agent(agent)


@app.delete("/agents/{agent_id}")
def delete_agent(agent_id: int, db: Session = Depends(get_db)):
    agent = db.query(Agent).filter(Agent.id == agent_id).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    db.delete(agent)
    db.commit()
    return {"ok": True}


@app.post("/plans/generate", response_model=PlanResponse)
def build_plan(payload: GeneratePlanRequest, db: Session = Depends(get_db)):
    agents = db.query(Agent).all()
    tasks = db.query(Task).all()

    if not agents:
        raise HTTPException(status_code=400, detail="No agents available")
    if not tasks:
        raise HTTPException(status_code=400, detail="No tasks available")

    cleaned_flags = _sanitize_planning_conditions(getattr(payload.config, "planning_conditions", None))
    configured_attempts = min(5, int(getattr(payload.config, "retry_count", 5) or 5))
    c2_requested = cleaned_flags.get("c2_strict_daily_target") is True
    c7_business_mode_requested = (
        cleaned_flags.get("c2_strict_daily_target") is True
        and cleaned_flags.get("c6_auto_reinforcement") is True
    )
    # C2/C7: continuer les retries au-dela des 5 essais standard quand la condition est active,
    # jusqu'a convergence ou timeout global.
    max_attempts = max(configured_attempts, 20) if (c2_requested or c7_business_mode_requested) else configured_attempts
    external_config = payload.config.model_copy(update={"planning_conditions": cleaned_flags})

    summary_only_mode = True
    if summary_only_mode:
        plan_id, planning_rows, planning_summary, alerts, weekly_diagnostics = generate_weekly_planning_rows(
            agents=agents,
            tasks=tasks,
            config=external_config,
        )

        config_snapshot = external_config.model_dump()
        config_snapshot["planning_conditions"] = _sanitize_planning_conditions(config_snapshot.get("planning_conditions"))
        config_snapshot["planning_rows"] = planning_rows
        config_snapshot["_condition_checks"] = []

        db.query(ScheduleEntry).filter(ScheduleEntry.plan_id == plan_id).delete()

        history = PlanHistory(
            plan_id=plan_id,
            month=payload.config.month,
            year=payload.config.year,
            agents_count=len(agents),
            tasks_count=len(tasks),
            alerts_count=len(alerts),
            config_snapshot=config_snapshot,
        )
        db.add(history)
        db.commit()
        db.refresh(history)

        return {
            "plan_id": plan_id,
            "generated_at": history.generated_at.isoformat() if history.generated_at else None,
            "schedule": [],
            "summary": planning_summary,
            "planning_rows": planning_rows,
            "config_snapshot": config_snapshot,
            "alerts": alerts,
            "condition_checks": [],
            "weekly_diagnostics": weekly_diagnostics,
        }

    plan_id = ""
    schedule = []
    alerts = []
    weekly_diagnostics = []
    condition_checks = []
    accepted_config = None
    last_error: Optional[str] = None
    # Retry tracking.
    prev_nok_frozenset: Optional[frozenset] = None
    latest_candidate: Optional[tuple] = None  # (plan_id, schedule, alerts, diagnostics, checks, config)
    best_candidate: Optional[tuple] = None
    best_candidate_score: Optional[tuple] = None
    extra_hours_per_agent: int = 0  # compat: conserve la signature planner sans escalade +1h/+2h
    retry_trace_alerts: List[str] = []
    build_started = time.monotonic()
    build_timeout_sec = max(
        20,
        min(140, int(getattr(payload.config, "generation_timeout_seconds", 140) or 140)),
    )
    # POST_PROCESS_MARGIN: budget reserved for post-processing after generate_schedule
    # (_enforce_c6_continuity, _build_condition_checks) + DB writes + response serialization.
    # This margin is subtracted from the remaining build time before each attempt so that
    # the planner never runs so close to the deadline that the TCP connection is dropped.
    _POST_PROCESS_MARGIN_SEC = 25

    def _enabled_nok_conditions(checks: List[dict]) -> set[str]:
        return {
            str(chk.get("condition") or "")
            for chk in (checks or [])
            if chk.get("status") == "nok" and chk.get("enabled") is True
        }

    def _fallback_to_latest_persisted(reason: str) -> Optional[tuple]:
        latest_history = db.query(PlanHistory).order_by(PlanHistory.generated_at.desc()).first()
        if not latest_history:
            return None

        persisted_entries = (
            db.query(ScheduleEntry)
            .filter(ScheduleEntry.plan_id == latest_history.plan_id)
            .order_by(ScheduleEntry.date, ScheduleEntry.hour, ScheduleEntry.agent_name)
            .all()
        )
        if not persisted_entries:
            return None

        fallback_plan_id = str(uuid.uuid4())
        fallback_schedule = [
            {
                "plan_id": fallback_plan_id,
                "date": e.date,
                "hour": e.hour,
                "agent_name": e.agent_name,
                "task_name": e.task_name,
                "slot_type": e.slot_type,
            }
            for e in persisted_entries
        ]

        fallback_alerts = [
            f"Best effort: reutilisation du dernier planning valide ({latest_history.plan_id})",
            f"Cause: {reason}",
        ]
        raw_checks = None
        if isinstance(latest_history.config_snapshot, dict):
            raw_checks = latest_history.config_snapshot.get("_condition_checks")
        fallback_checks = raw_checks if isinstance(raw_checks, list) else []
        return fallback_plan_id, fallback_schedule, fallback_alerts, [], fallback_checks, external_config

    def _c7_total_delta_hours(schedule_rows: List[dict], snapshot: dict | None) -> int:
        cfg = snapshot if isinstance(snapshot, dict) else {}
        try:
            year = int(cfg.get("year"))
            month = int(cfg.get("month"))
        except Exception:
            return 10**9

        daily_required_hours = cfg.get("daily_required_hours") if isinstance(cfg.get("daily_required_hours"), list) else []
        exception_day = cfg.get("exception_day") if isinstance(cfg.get("exception_day"), dict) else None
        work_total_by_day: Dict[str, int] = defaultdict(int)
        for row in schedule_rows or []:
            if str(row.get("slot_type") or "") != "work":
                continue
            day = str(row.get("date") or "")
            if day:
                work_total_by_day[day] += 1

        _, month_len = calendar.monthrange(year, month)
        total_delta = 0
        for day_num in range(1, month_len + 1):
            current_day = dt_date(year, month, day_num)
            target_hours = None
            if exception_day is not None:
                try:
                    exc_wd = int(exception_day.get("day_of_week"))
                    exc_agents = int(max(0, exception_day.get("required_agents") or 0))
                    exc_start = _to_hour_int(exception_day.get("start"), None)
                    exc_end = _to_hour_int(exception_day.get("end"), None)
                    if (
                        current_day.weekday() == exc_wd
                        and exc_agents > 0
                        and exc_start is not None
                        and exc_end is not None
                        and exc_end > exc_start
                    ):
                        target_hours = int(((exc_end - exc_start) / 60) * exc_agents)
                except Exception:
                    target_hours = None

            if target_hours is None and daily_required_hours:
                idx = day_num - 1
                if 0 <= idx < len(daily_required_hours):
                    try:
                        target_hours = int(max(0, round(float(daily_required_hours[idx] or 0))))
                    except Exception:
                        target_hours = None

            if target_hours is None:
                continue
            total_delta += abs(int(work_total_by_day.get(current_day.isoformat(), 0)) - int(target_hours))

        return total_delta

    def _candidate_score(checks: List[dict], schedule_rows: List[dict], snapshot: dict | None) -> tuple:
        enabled_nok = {
            str(chk.get("condition") or "")
            for chk in (checks or [])
            if chk.get("status") == "nok" and chk.get("enabled") is True
        }
        c7_violations = _c7_daily_target_violations(schedule_rows, snapshot)
        status_map = {str(chk.get("condition") or ""): str(chk.get("status") or "") for chk in (checks or [])}
        non_c2_nok = {code for code in enabled_nok if code != "C2"}
        return (
            0 if status_map.get("C7") == "ok" and not c7_violations else 1,
            len(c7_violations),
            _c7_total_delta_hours(schedule_rows, snapshot),
            0 if status_map.get("C1") == "ok" else 1,
            0 if status_map.get("C5") == "ok" else 1,
            0 if status_map.get("C2") == "ok" else 1,
            len(non_c2_nok),
            len(enabled_nok),
            -_c7_day_spread_score(schedule_rows, agents),
        )

    for attempt in range(1, max_attempts + 1):
        elapsed = time.monotonic() - build_started
        if elapsed >= build_timeout_sec:
            if (best_candidate or latest_candidate) is not None:
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = (best_candidate or latest_candidate)
                alerts = list(alerts or [])
                planner_timeout_sec = build_timeout_sec - _POST_PROCESS_MARGIN_SEC
                alerts.append(
                    f"Best effort: planning retourne apres {planner_timeout_sec}s moteur / {build_timeout_sec}s global avec conditions restantes eventuellement NOK"
                )
                break
            persisted_fallback = _fallback_to_latest_persisted(
                f"Generation timeout apres {build_timeout_sec}s"
            )
            if persisted_fallback is not None:
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = persisted_fallback
                break
            # Dernier recours: retourner une matrice vide au lieu d'un echec bloquant.
            plan_id = str(uuid.uuid4())
            schedule = []
            alerts = [
                f"Best effort: timeout global apres {build_timeout_sec}s, aucun planning valide precedent disponible",
            ]
            weekly_diagnostics = []
            condition_checks = []
            accepted_config = external_config
            break

        # Dynamically cap this attempt's planner timeout to the remaining budget minus
        # the post-processing margin. This guarantees the total request time stays
        # under build_timeout_sec even across multiple attempts.
        remaining = build_timeout_sec - elapsed
        planner_timeout_sec = max(10, int(remaining) - _POST_PROCESS_MARGIN_SEC)
        working_config = external_config.model_copy(update={"generation_timeout_seconds": planner_timeout_sec})

        try:
            candidate_plan_id, candidate_schedule, _summary, candidate_alerts, candidate_weekly_diagnostics = generate_schedule(
                agents=agents,
                tasks=tasks,
                config=working_config,
                demand_cells=payload.demand_cells,
                extra_hours_per_agent=extra_hours_per_agent,
                attempt_seed=attempt - 1,
            )

            candidate_schedule, candidate_alerts = _sanitize_generated_output(candidate_schedule, candidate_alerts, tasks)
            candidate_schedule = _enforce_c6_continuity_on_schedule(candidate_schedule, working_config.model_dump())
            candidate_schedule = _repair_c1_coverage_after_c6(candidate_schedule, working_config.model_dump())
            candidate_schedule = _repair_c7_daily_cap_after_postprocess(candidate_schedule, working_config.model_dump())
            candidate_alerts = _compact_alerts_for_ui(candidate_alerts)
            candidate_snapshot = external_config.model_dump()
            candidate_snapshot["planning_conditions"] = _sanitize_planning_conditions(
                candidate_snapshot.get("planning_conditions") if isinstance(candidate_snapshot, dict) else {}
            )
            candidate_checks = _build_condition_checks(
                candidate_snapshot,
                candidate_alerts,
                schedule=candidate_schedule,
                demand_cells=payload.demand_cells,
            )

            # Save latest successful generation as fallback best-effort result.
            latest_candidate = (
                candidate_plan_id, candidate_schedule, candidate_alerts,
                candidate_weekly_diagnostics, candidate_checks, external_config,
            )
            candidate_score = _candidate_score(candidate_checks, candidate_schedule, candidate_snapshot)
            if best_candidate_score is None or candidate_score < best_candidate_score:
                best_candidate_score = candidate_score
                best_candidate = latest_candidate

            # Retry gate: only retry for enabled conditions that are nok.
            enabled_nok = sorted(_enabled_nok_conditions(candidate_checks))

            cleaned_flags = external_config.planning_conditions or {}
            c7_active = (
                cleaned_flags.get("c2_strict_daily_target") is True
                and cleaned_flags.get("c6_auto_reinforcement") is True
            )
            if c7_active:
                c7_target_violations = _c7_daily_target_violations(
                    candidate_schedule,
                    candidate_snapshot,
                )
                if c7_target_violations:
                    enabled_nok = sorted(set(enabled_nok) | {"C7"})
                    retry_trace_alerts.append(
                        f"Tentative {attempt}/{max_attempts}: C7 objectif journalier non conforme ({len(c7_target_violations)} jour(s) hors marge), nouvelle tentative"
                    )
                    for chk in candidate_checks:
                        if str(chk.get("condition") or "") == "C7" and chk.get("enabled") is True:
                            chk["status"] = "nok"
                            chk["details"] = "; ".join(c7_target_violations[:4])
                            break

            if not enabled_nok:
                # All checked conditions satisfied.
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = latest_candidate
                break

            cur_nok_frozenset = frozenset(enabled_nok)
            last_error = (
                f"Tentative {attempt}/{max_attempts}: conditions non respectees ({', '.join(sorted(enabled_nok))})"
            )

            if attempt >= max_attempts:
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = (best_candidate or latest_candidate)
                alerts = list(alerts or [])
                alerts.append(f"Best effort: planning retourne apres {max_attempts} essais avec conditions restantes eventuellement NOK")
                break

            # Detection deterministe: meme set NOK d'une tentative a l'autre.
            # C2 et C7 beneficient d'un seed different a chaque tentative → ne jamais
            # court-circuiter tant que l'une de ces conditions est encore NOK.
            seeded_conditions = {"C2", "C7"}
            nok_has_seeded = bool(cur_nok_frozenset & seeded_conditions)
            is_deterministic = (
                prev_nok_frozenset is not None
                and cur_nok_frozenset == prev_nok_frozenset
                and not nok_has_seeded
            )
            prev_nok_frozenset = cur_nok_frozenset
            if is_deterministic:
                # Keep retrying until max_attempts, then fail hard.
                continue

            continue
        except ValueError as exc:
            last_error = str(exc)
            if "delai depasse" in last_error.lower():
                if (best_candidate or latest_candidate) is not None:
                    plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = (best_candidate or latest_candidate)
                    alerts = list(alerts or [])
                    alerts.append(
                        f"Best effort: planning retourne apres timeout moteur ({planner_timeout_sec}s) / timeout global ({build_timeout_sec}s)"
                    )
                    break
                if attempt < max_attempts:
                    continue
                persisted_fallback = _fallback_to_latest_persisted(last_error)
                if persisted_fallback is not None:
                    plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = persisted_fallback
                    break
                plan_id = str(uuid.uuid4())
                schedule = []
                alerts = [f"Best effort: timeout moteur, aucun planning valide precedent disponible ({last_error})"]
                weekly_diagnostics = []
                condition_checks = []
                accepted_config = external_config
                break

            if attempt < max_attempts:
                continue

            # All attempts failed with hard ValueError (not C2/capacity - those are now soft).
            if (best_candidate or latest_candidate) is not None:
                _lp, _ls, _la, _lwd, latest_checks, _lac = latest_candidate
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = (best_candidate or latest_candidate)
                alerts = list(alerts or [])
                alerts.append("Best effort: dernier planning valide retourne apres erreur finale")
            else:
                persisted_fallback = _fallback_to_latest_persisted(last_error or "erreur finale")
                if persisted_fallback is not None:
                    plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = persisted_fallback
                    break
                plan_id = str(uuid.uuid4())
                schedule = []
                alerts = [f"Best effort: generation non conforme, aucun planning valide precedent disponible ({last_error or 'erreur finale'})"]
                weekly_diagnostics = []
                condition_checks = []
                accepted_config = external_config
                break
        except Exception as exc:  # noqa: BLE001 - endpoint must stay best-effort
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < max_attempts:
                continue
            if (best_candidate or latest_candidate) is not None:
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = (best_candidate or latest_candidate)
                alerts = list(alerts or [])
                alerts.append(f"Best effort: dernier planning valide retourne apres exception ({last_error})")
                break
            persisted_fallback = _fallback_to_latest_persisted(last_error)
            if persisted_fallback is not None:
                plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = persisted_fallback
                break
            plan_id = str(uuid.uuid4())
            schedule = []
            alerts = [f"Best effort: exception finale, aucun planning valide precedent disponible ({last_error})"]
            weekly_diagnostics = []
            condition_checks = []
            accepted_config = external_config
            break

    if not plan_id:
        persisted_fallback = _fallback_to_latest_persisted(
            last_error or f"Generation impossible: aucune tentative conforme apres {max_attempts} essais"
        )
        if persisted_fallback is not None:
            plan_id, schedule, alerts, weekly_diagnostics, condition_checks, accepted_config = persisted_fallback
        else:
            plan_id = str(uuid.uuid4())
            schedule = []
            alerts = [
                "Best effort: generation impossible, retour vide sans blocage HTTP 400",
                f"Detail: {last_error or 'aucune tentative conforme'}",
            ]
            weekly_diagnostics = []
            condition_checks = []
            accepted_config = external_config

    if retry_trace_alerts:
        # Conserver une trace lisible des retries C7 dans la reponse API.
        deduped_trace: List[str] = []
        seen_trace: set[str] = set()
        for msg in retry_trace_alerts:
            normalized = str(msg or "").strip()
            if not normalized or normalized in seen_trace:
                continue
            seen_trace.add(normalized)
            deduped_trace.append(normalized)
        alerts = deduped_trace + list(alerts or [])

    db.query(ScheduleEntry).filter(ScheduleEntry.plan_id == plan_id).delete()
    persisted_schedule: list[dict] = []
    for row in schedule:
        sanitized_row = _sanitize_schedule_entry_row(plan_id, row)
        if sanitized_row is None:
            continue
        db.add(ScheduleEntry(**sanitized_row))
        persisted_schedule.append(sanitized_row)
    schedule = persisted_schedule

    config_snapshot = (accepted_config or external_config).model_dump()
    config_snapshot["planning_conditions"] = _sanitize_planning_conditions(config_snapshot.get("planning_conditions"))
    config_snapshot["_condition_checks"] = condition_checks

    history = PlanHistory(
        plan_id=plan_id,
        month=payload.config.month,
        year=payload.config.year,
        agents_count=len(agents),
        tasks_count=len(tasks),
        alerts_count=len(alerts),
        config_snapshot=config_snapshot,
    )
    db.add(history)
    db.commit()
    db.refresh(history)

    stored_entries = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id)
        .order_by(ScheduleEntry.date, ScheduleEntry.hour, ScheduleEntry.agent_name)
        .all()
    )

    # Agent totals are computed on unique worked slots only (pause excluded).
    summary_map = {}
    unique_work_slots = set()
    for e in stored_entries:
        if e.slot_type != "work":
            continue
        slot_key = (e.date, int(e.hour), e.agent_name)
        if slot_key in unique_work_slots:
            continue
        unique_work_slots.add(slot_key)
        slot_hours = 0.5 if int(e.hour) > 24 and int(e.hour) % 60 != 0 else 1.0
        summary_map[e.agent_name] = summary_map.get(e.agent_name, 0.0) + slot_hours

    db_target_map = {a.name: float(a.monthly_target_hours) for a in agents}
    summary = [
        {
            "agent_name": name,
            "assigned_hours": round(float(hrs), 2),
            "target_hours": 0.0 if _is_reinforcement_name(name) else float(db_target_map.get(name, 160)),
        }
        for name, hrs in sorted(summary_map.items(), key=lambda x: x[0])
    ]

    schedule_out = [_serialize_schedule_entry(e) for e in stored_entries]

    return {
        "plan_id": plan_id,
        "generated_at": history.generated_at.isoformat(),
        "schedule": schedule_out,
        "summary": summary,
        "config_snapshot": _serialize_config_snapshot_hours(history.config_snapshot),
        "alerts": alerts,
        "condition_checks": condition_checks,
        "weekly_diagnostics": weekly_diagnostics,
    }


@app.get("/plans/history", response_model=List[PlanHistoryRead])
def list_plan_history(db: Session = Depends(get_db)):
    items = db.query(PlanHistory).order_by(PlanHistory.generated_at.desc()).all()
    return [
        {
            "plan_id": x.plan_id,
            "generated_at": x.generated_at.isoformat(),
            "month": x.month,
            "year": x.year,
            "agents_count": x.agents_count,
            "tasks_count": x.tasks_count,
            "alerts_count": x.alerts_count,
        }
        for x in items
    ]


@app.get("/plans/{plan_id}")
def get_plan(plan_id: str, db: Session = Depends(get_db)):
    history = db.query(PlanHistory).filter(PlanHistory.plan_id == plan_id).first()
    entries = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id)
        .order_by(ScheduleEntry.date, ScheduleEntry.hour, ScheduleEntry.agent_name)
        .all()
    )
    if not entries:
        planning_rows = []
        if history and isinstance(history.config_snapshot, dict):
            raw_rows = history.config_snapshot.get("planning_rows")
            if isinstance(raw_rows, list):
                planning_rows = raw_rows

        if not planning_rows:
            raise HTTPException(status_code=404, detail="Plan not found")

        summary_map = {}
        for row in planning_rows:
            per_agent = row.get("per_agent") if isinstance(row, dict) else None
            if not isinstance(per_agent, dict):
                continue
            for agent_name, hours in per_agent.items():
                value = float(hours or 0)
                if value <= 0:
                    continue
                summary_map[str(agent_name)] = summary_map.get(str(agent_name), 0.0) + value

        agent_targets = {a.name: a.monthly_target_hours for a in db.query(Agent).all()}
        summary = [
            {
                "agent_name": name,
                "assigned_hours": round(float(hrs), 2),
                "target_hours": 0.0 if _is_reinforcement_name(name) else float(agent_targets.get(name, 160)),
            }
            for name, hrs in sorted(summary_map.items(), key=lambda x: x[0])
        ]

        condition_checks = None
        if history and isinstance(history.config_snapshot, dict):
            raw_checks = history.config_snapshot.get("_condition_checks")
            if isinstance(raw_checks, list):
                condition_checks = raw_checks

        return {
            "plan_id": plan_id,
            "generated_at": history.generated_at.isoformat() if history and history.generated_at else None,
            "schedule": [],
            "summary": summary,
            "planning_rows": planning_rows,
            "config_snapshot": _serialize_config_snapshot_hours(history.config_snapshot) if history and history.config_snapshot else None,
            "alerts": [],
            "condition_checks": condition_checks,
        }

    summary_map = {}
    unique_work_slots = set()
    for e in entries:
        if e.slot_type != "work":
            continue
        slot_key = (e.date, int(e.hour), e.agent_name)
        if slot_key in unique_work_slots:
            continue
        unique_work_slots.add(slot_key)
        raw_hour = int(e.hour)
        slot_hours = 0.5 if raw_hour > 24 and raw_hour % 60 != 0 else 1.0
        summary_map[e.agent_name] = summary_map.get(e.agent_name, 0.0) + slot_hours

    agent_targets = {a.name: a.monthly_target_hours for a in db.query(Agent).all()}

    summary = [
        {
            "agent_name": name,
            "assigned_hours": round(float(hrs), 2),
            "target_hours": 0.0 if _is_reinforcement_name(name) else float(agent_targets.get(name, 160)),
        }
        for name, hrs in sorted(summary_map.items(), key=lambda x: x[0])
    ]

    schedule = [_serialize_schedule_entry(e) for e in entries]
    generated_at = history.generated_at.isoformat() if history else None
    condition_checks = None
    planning_rows = None
    if history and isinstance(history.config_snapshot, dict):
        raw_checks = history.config_snapshot.get("_condition_checks")
        if isinstance(raw_checks, list):
            condition_checks = raw_checks
        raw_rows = history.config_snapshot.get("planning_rows")
        if isinstance(raw_rows, list):
            planning_rows = raw_rows

    return {
        "plan_id": plan_id,
        "generated_at": generated_at,
        "schedule": schedule,
        "summary": summary,
        "planning_rows": planning_rows,
        "config_snapshot": _serialize_config_snapshot_hours(history.config_snapshot) if history and history.config_snapshot else None,
        "alerts": [],
        "condition_checks": condition_checks,
    }


@app.patch("/plans/{plan_id}/entries/{entry_id}")
def update_schedule_entry(
    plan_id: str,
    entry_id: int,
    payload: ScheduleEntryUpdate,
    db: Session = Depends(get_db),
):
    entry = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.id == entry_id, ScheduleEntry.plan_id == plan_id)
        .first()
    )
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")

    if payload.agent_name is not None:
        entry.agent_name = payload.agent_name
    if payload.date is not None:
        entry.date = payload.date
    if payload.hour is not None:
        parsed_hour = _to_hour_int(payload.hour, None)
        if parsed_hour is None:
            raise HTTPException(status_code=422, detail="Invalid hour format")
        entry.hour = parsed_hour
    if payload.task_name is not None:
        entry.task_name = payload.task_name
    if payload.slot_type is not None:
        entry.slot_type = payload.slot_type

    db.commit()
    db.refresh(entry)
    return _serialize_schedule_entry(entry)


@app.delete("/plans/{plan_id}/entries/{entry_id}")
def delete_schedule_entry(
    plan_id: str,
    entry_id: int,
    db: Session = Depends(get_db),
):
    entry = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.id == entry_id, ScheduleEntry.plan_id == plan_id)
        .first()
    )
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")

    db.delete(entry)
    db.commit()
    return {"ok": True, "id": entry_id}


@app.post("/plans/{plan_id}/entries")
def create_schedule_entry(
    plan_id: str,
    payload: ScheduleEntryCreate,
    db: Session = Depends(get_db),
):
    # Refuse duplicate slot for same agent/date/hour.
    parsed_hour = _to_hour_int(payload.hour, None)
    if parsed_hour is None:
        raise HTTPException(status_code=422, detail="Invalid hour format")

    existing = (
        db.query(ScheduleEntry)
        .filter(
            ScheduleEntry.plan_id == plan_id,
            ScheduleEntry.agent_name == payload.agent_name,
            ScheduleEntry.date == payload.date,
            ScheduleEntry.hour == int(parsed_hour),
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail="Entry already exists for target agent/date/hour")

    entry = ScheduleEntry(
        plan_id=plan_id,
        date=payload.date,
        hour=int(parsed_hour),
        agent_name=payload.agent_name,
        task_name=payload.task_name,
        slot_type=payload.slot_type or "work",
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return _serialize_schedule_entry(entry)


@app.post("/plans/{plan_id}/entries/bulk-replace")
def bulk_replace_schedule_entries(
    plan_id: str,
    payload: ScheduleEntryBulkReplaceRequest,
    db: Session = Depends(get_db),
):
    history = db.query(PlanHistory).filter(PlanHistory.plan_id == plan_id).first()
    if not history:
        raise HTTPException(status_code=404, detail="Plan not found")

    raw_entries = payload.entries if isinstance(payload.entries, list) else []
    normalized_entries = []
    seen_slots = set()
    for item in raw_entries:
        parsed_hour = _to_hour_int(item.hour, None)
        if parsed_hour is None:
            continue
        slot_key = (str(item.date), int(parsed_hour), str(item.agent_name))
        if slot_key in seen_slots:
            continue
        seen_slots.add(slot_key)
        normalized_entries.append(
            {
                "plan_id": plan_id,
                "date": str(item.date),
                "hour": int(parsed_hour),
                "agent_name": str(item.agent_name),
                "task_name": str(item.task_name),
                "slot_type": str(item.slot_type or "work"),
            }
        )

    deleted_count = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id)
        .delete(synchronize_session=False)
    )

    if normalized_entries:
        db.bulk_insert_mappings(ScheduleEntry, normalized_entries)

    db.commit()
    return {
        "ok": True,
        "deleted_count": int(deleted_count or 0),
        "created_count": len(normalized_entries),
    }


@app.post("/plans/{plan_id}/postprocess-daily", response_model=PlanResponse)
def postprocess_daily_plan(plan_id: str, db: Session = Depends(get_db)):
    history = db.query(PlanHistory).filter(PlanHistory.plan_id == plan_id).first()
    if not history:
        raise HTTPException(status_code=404, detail="Plan not found")

    entries = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id)
        .order_by(ScheduleEntry.date, ScheduleEntry.hour, ScheduleEntry.agent_name)
        .all()
    )
    if not entries:
        raise HTTPException(status_code=400, detail="Aucune entree journaliere a post-traiter")

    config_snapshot = history.config_snapshot if isinstance(history.config_snapshot, dict) else {}
    config_snapshot = dict(config_snapshot)
    config_snapshot["planning_conditions"] = _sanitize_planning_conditions(config_snapshot.get("planning_conditions"))

    schedule = [
        {
            "id": e.id,
            "date": e.date,
            "hour": e.hour,
            "time": _hour_to_hhmm(e.hour),
            "agent_name": e.agent_name,
            "task_name": e.task_name,
            "slot_type": e.slot_type,
        }
        for e in entries
    ]

    schedule = _enforce_c6_continuity_on_schedule(schedule, config_snapshot)
    schedule = _repair_c1_coverage_after_c6(schedule, config_snapshot)
    schedule = _repair_c7_daily_cap_after_postprocess(schedule, config_snapshot)

    demand_cells = db.query(DemandProfile).all()
    condition_checks = _build_condition_checks(config_snapshot, [], schedule=schedule, demand_cells=demand_cells)

    db.query(ScheduleEntry).filter(ScheduleEntry.plan_id == plan_id).delete()
    for row in schedule:
        sanitized_row = _sanitize_schedule_entry_row(plan_id, row)
        if sanitized_row is None:
            continue
        db.add(ScheduleEntry(**sanitized_row))

    config_snapshot["_condition_checks"] = condition_checks
    history.config_snapshot = config_snapshot
    history.alerts_count = 0
    db.commit()

    return get_plan(plan_id, db)


@app.post("/plans/{plan_id}/swap")
def swap_schedule_entries(plan_id: str, payload: dict, db: Session = Depends(get_db)):
    source_id = payload.get("source_entry_id")
    target_id = payload.get("target_entry_id")
    if not source_id or not target_id:
        raise HTTPException(status_code=400, detail="source_entry_id et target_entry_id requis")

    source = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id, ScheduleEntry.id == int(source_id))
        .first()
    )
    target = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id, ScheduleEntry.id == int(target_id))
        .first()
    )
    if not source or not target:
        raise HTTPException(status_code=404, detail="Entries not found")

    source_agent = source.agent_name
    source_task = source.task_name
    source_slot_type = source.slot_type

    source.agent_name = target.agent_name
    source.task_name = target.task_name
    source.slot_type = target.slot_type

    target.agent_name = source_agent
    target.task_name = source_task
    target.slot_type = source_slot_type

    db.commit()
    return {
        "ok": True,
        "source": {
            "id": source.id,
            "agent_name": source.agent_name,
            "task_name": source.task_name,
            "slot_type": source.slot_type,
        },
        "target": {
            "id": target.id,
            "agent_name": target.agent_name,
            "task_name": target.task_name,
            "slot_type": target.slot_type,
        },
    }


@app.post("/plans/{plan_id}/absences")
def handle_absence(plan_id: str, payload: AbsenceRequest, db: Session = Depends(get_db)):
    absent_slots = (
        db.query(ScheduleEntry)
        .filter(
            ScheduleEntry.plan_id == plan_id,
            ScheduleEntry.agent_name == payload.agent_name,
            ScheduleEntry.date == payload.date,
            ScheduleEntry.slot_type == "work",
        )
        .all()
    )
    if not absent_slots:
        return {"replaced": 0, "alerts": ["Aucun slot de travail pour cet agent/date"]}

    agents = db.query(Agent).all()
    task_map = {t.name: t for t in db.query(Task).all()}
    replaced = 0
    alerts = []

    for slot in absent_slots:
        candidates = []
        for a in agents:
            if a.name == payload.agent_name:
                continue
            task = task_map.get(slot.task_name)
            if not task:
                continue
            if task not in a.tasks:
                continue
            collision = (
                db.query(ScheduleEntry)
                .filter(
                    ScheduleEntry.plan_id == plan_id,
                    ScheduleEntry.agent_name == a.name,
                    ScheduleEntry.date == slot.date,
                    ScheduleEntry.hour == slot.hour,
                    ScheduleEntry.slot_type == "work",
                )
                .first()
            )
            if collision is None:
                candidates.append(a)

        if not candidates:
            alerts.append(
                f"Pas de remplacant pour {slot.task_name} le {slot.date} a {_hour_to_hhmm(slot.hour)}"
            )
            continue

        candidates.sort(key=lambda x: x.name)
        slot.agent_name = candidates[0].name
        replaced += 1

    db.commit()
    return {"replaced": replaced, "alerts": alerts}


@app.post("/imports/workbook")
async def import_workbook(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    result = _import_workbook_content(db, file.filename or "upload", content)
    return result


@app.get("/plans/{plan_id}/export")
def export_plan(plan_id: str, db: Session = Depends(get_db)):
    entries = (
        db.query(ScheduleEntry)
        .filter(ScheduleEntry.plan_id == plan_id)
        .order_by(ScheduleEntry.agent_name, ScheduleEntry.date, ScheduleEntry.hour)
        .all()
    )
    if not entries:
        raise HTTPException(status_code=404, detail="Plan not found")

    wb = Workbook()
    ws = wb.active
    ws.title = "Planning"

    hour_values = sorted({int(e.hour) for e in entries})
    headers = ["Agent", "Date"] + [_hour_to_hhmm(h) for h in hour_values]
    ws.append(headers)

    by_agent_date = {}
    for e in entries:
        key = (e.agent_name, e.date)
        by_agent_date.setdefault(key, {})[e.hour] = e.task_name

    for (agent_name, d), cells in sorted(by_agent_date.items(), key=lambda x: (x[0][0], x[0][1])):
        row = [agent_name, d]
        for h in hour_values:
            row.append(cells.get(h, ""))
        ws.append(row)

    file_obj = BytesIO()
    wb.save(file_obj)
    file_obj.seek(0)

    return StreamingResponse(
        file_obj,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=planning_{plan_id}.xlsx"},
    )
