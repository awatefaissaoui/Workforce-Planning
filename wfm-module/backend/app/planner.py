import calendar
import math
import random
import re
import time
import uuid
from collections import defaultdict
from datetime import date
from functools import lru_cache
from typing import Dict, List, Set, Tuple, Optional

from .models import Agent, Task
from .schemas import DemandCell, PlanningConfigIn


ITERATION_LIMIT = 5
_C5_ALLOWED_SHIFT_LENGTHS = (4, 5, 6, 7, 9, 10)


_RENFORT_ALIAS_TO_INDEX = {
    "RENFORT 1 CHAIMA": 1,
    "RENFORT 2 YESSER": 2,
}


def _is_reinforcement_agent(agent_or_name: Agent | str) -> bool:
    name = agent_or_name if isinstance(agent_or_name, str) else str(getattr(agent_or_name, "name", ""))
    return name.upper().startswith("RENFORT")


def _canonical_reinforcement_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""

    normalized = re.sub(r"\s+", " ", raw).upper()
    auto_match = re.match(r"^RENFORT AUTO\s*([1-4])$", normalized)
    if auto_match:
        return f"RENFORT AUTO {int(auto_match.group(1))}"

    named_match = re.match(r"^RENFORT\s*([1-4])(.*)$", normalized)
    if named_match:
        idx = int(named_match.group(1))
        return f"RENFORT AUTO {idx}"

    if normalized in _RENFORT_ALIAS_TO_INDEX:
        return f"RENFORT AUTO {_RENFORT_ALIAS_TO_INDEX[normalized]}"

    return raw


def _value_to_minutes(value: int | float | str) -> int:
    if isinstance(value, str) and ":" in value:
        hh, mm = value.split(":", 1)
        return int(hh) * 60 + int(mm)
    iv = int(float(value))
    if iv <= 24:
        return iv * 60
    return iv


def _month_days(year: int, month: int) -> List[date]:
    _, month_len = calendar.monthrange(year, month)
    return [date(year, month, d) for d in range(1, month_len + 1)]


def _build_reinforcement_agents(existing_agents: List[Agent], tasks: List[Task], count: int = 4) -> List[Agent]:
    existing_names = {_canonical_reinforcement_name(a.name) for a in existing_agents}
    reinforcement_agents = []
    # C7.2: renforts plafonnes a 4 agents maximum.
    target = max(0, min(4, int(count or 4)))
    missing_indexes = [
        idx for idx in range(1, target + 1)
        if f"RENFORT AUTO {idx}" not in existing_names
    ]

    for idx in missing_indexes:
        reinforcement_agents.append(
            Agent(
                name=f"RENFORT AUTO {idx}",
                max_end_hour=20,
                monthly_target_hours=999,
                tasks=list(tasks),
            )
        )
    return reinforcement_agents


def _daily_target_hours_for_date(current_day: date, config: PlanningConfigIn) -> int | None:
    if config.exception_day and current_day.weekday() == int(config.exception_day.day_of_week):
        exception_start = _value_to_minutes(config.exception_day.start)
        exception_end = _value_to_minutes(config.exception_day.end)
        exception_slots = max(0, int((exception_end - exception_start) / 60))
        exception_agents = max(0, int(config.exception_day.required_agents or 0))
        if exception_slots > 0 and exception_agents > 0:
            return int(exception_slots * exception_agents)

    if not config.daily_required_hours:
        return None
    idx = current_day.day - 1
    if idx < 0 or idx >= len(config.daily_required_hours):
        return None
    return int(max(0, round(float(config.daily_required_hours[idx] or 0))))


def _day_window_for_weekday(config: PlanningConfigIn, weekday: int) -> Tuple[int, int]:
    raw = config.day_hours.get(weekday)
    if raw is None and isinstance(config.day_hours, dict):
        raw = config.day_hours.get(str(weekday))
    raw = raw or {"start": 8, "end": 20}
    return _value_to_minutes(raw["start"]), _value_to_minutes(raw["end"])


def _requires_lunch_break_for_day(
    current_day: date,
    start_m: int,
    end_m: int,
    config: PlanningConfigIn,
) -> bool:
    if not config.lunch_required:
        return False
    if current_day.weekday() == 6 and start_m == 8 * 60 and end_m == 13 * 60:
        return False
    return True


def _is_special_sunday_full_block_day(
    current_day: date,
    config: PlanningConfigIn,
    c2_active: bool,
    c5_active: bool,
) -> bool:
    if not (c2_active and c5_active and current_day.weekday() == 6):
        return False
    start_m, end_m = _day_window_for_weekday(config, current_day.weekday())
    if start_m != 8 * 60 or end_m != 13 * 60:
        return False
    target = _daily_target_hours_for_date(current_day, config)
    return int(target or 0) > 0


def _is_c10_forced_sunday(current_day: date, c10_active: bool) -> bool:
    return bool(c10_active and current_day.weekday() == 6)


def _weekly_high_demand_threshold_hours(
    agent_count: int,
    active_days: int,
    off_days_per_week: int,
    average_hours_per_agent: int = 8,
) -> int:
    if agent_count <= 0 or active_days <= 0:
        return 0
    expected_work_days = _expected_weekly_work_days(active_days, off_days_per_week)
    average_agents_available = (agent_count * expected_work_days) / max(1, active_days)
    return max(0, int(round(average_agents_available * max(1, average_hours_per_agent))))


def _assign_off_days_to_all_agents(
    agents: List[Agent],
    dates: List[date],
    working_days: Set[int],
    off_days_per_week: int = 2,
    excluded_dates: Optional[Set[date]] = None,
    config: Optional[PlanningConfigIn] = None,
    c10_sunday_dates: Optional[Set[date]] = None,
    rotation_seed: int = 0,
) -> Dict[Tuple[int, int], Dict[str, Set[int]]]:
    """
    Assigne les jours OFF C2 par semaines ISO.

    Regles:
    - Exactement off_days_per_week OFF par agent, par semaine (ni plus ni moins)
    - PRIORITE au dimanche : si le dimanche est un jour actif (meme C10), il est
      systématiquement assigné comme 1er jour OFF pour TOUS les agents, SAUF les
      agents desiganes pour travailler ce dimanche C10 (rotation equitable).
      → equite mensuelle garantie : meme nombre de dimanches OFF sur le mois.
    - Les jours OFF non-dimanche sont dispatches en rotation sur les autres jours
      de la semaine pour eviter les concentrations / jours perdus :
      chaque agent a un jour de repos different de son voisin pendant la meme semaine,
      et le pattern tourne d'une semaine a l'autre.
    """
    SUNDAY = 6
    C10_WORKERS_PER_SUNDAY = 3  # nombre d'agents qui travaillent un dimanche C10

    excluded_dates = excluded_dates or set()
    c10_sunday_dates = c10_sunday_dates or set()

    # Grouper les dates actives par semaine ISO
    # On inclut les dimanches C10 dans le pool (ne pas les exclure)
    by_weekdays: Dict[Tuple[int, int], List[date]] = defaultdict(list)
    for current_day in dates:
        if current_day in excluded_dates:
            continue
        # Dimanche non-C10 dans working_days ? on inclut. C10 ? on inclut aussi.
        if current_day.weekday() in working_days or current_day in c10_sunday_dates:
            by_weekdays[current_day.isocalendar()[:2]].append(current_day)

    # Regrouper les dimanches C10 par semaine ISO
    c10_sundays_by_week: Dict[Tuple[int, int], Set[int]] = defaultdict(set)
    for d in c10_sunday_dates:
        c10_sundays_by_week[d.isocalendar()[:2]].add(d.weekday())  # weekday() == 6

    off_map: Dict[Tuple[int, int], Dict[str, Set[int]]] = defaultdict(dict)
    sorted_weeks = sorted(by_weekdays.keys())
    n_agents = len(agents)

    if n_agents == 0:
        return off_map

    for week_idx, week_key in enumerate(sorted_weeks):
        week_dates = by_weekdays[week_key]
        available_weekdays = sorted({d.weekday() for d in week_dates})
        active_days = len(available_weekdays)
        expected_off_days = min(off_days_per_week, max(0, active_days - 1)) if active_days > 0 else 0

        if not available_weekdays or expected_off_days <= 0:
            for agent in agents:
                off_map[week_key][agent.name] = set()
            continue

        sunday_active = SUNDAY in available_weekdays
        has_c10_this_week = bool(c10_sundays_by_week.get(week_key))

        # Pour les dimanches C10 : exactement C10_WORKERS_PER_SUNDAY agents travaillent.
        # On les choisit en rotation (les moins utilises = moins de jours travailles).
        # Ces agents N'auront PAS le dimanche comme OFF cette semaine.
        c10_workers_this_week: Set[str] = set()
        if sunday_active and has_c10_this_week:
            # Rotation : chaque semaine C10 on decale de C10_WORKERS_PER_SUNDAY agents
            # pour que tous les agents aient un nombre egal de dimanches travailles
            sorted_agents_for_c10 = sorted(agents, key=lambda a: a.name)
            n = len(sorted_agents_for_c10)
            start = ((rotation_seed + week_idx) * C10_WORKERS_PER_SUNDAY) % n
            for i in range(C10_WORKERS_PER_SUNDAY):
                c10_workers_this_week.add(sorted_agents_for_c10[(start + i) % n].name)

        # Non-Sunday weekdays tries (Lun=0 → Sam=5), utilises pour spread rotation
        non_sunday_days = [d for d in available_weekdays if d != SUNDAY]
        n_non_sunday = len(non_sunday_days)

        for agent_idx, agent in enumerate(agents):
            off_days: Set[int] = set()
            remaining = expected_off_days

            # --- Priorite 1 : Dimanche ---
            # Si dimanche actif, c'est le 1er jour OFF — SAUF si l'agent est
            # designe pour travailler ce dimanche C10.
            if sunday_active and remaining > 0:
                if agent.name not in c10_workers_this_week:
                    off_days.add(SUNDAY)
                    remaining -= 1
                # Si l'agent travaille ce dimanche C10, on lui attribue
                # un OFF non-dimanche a la place (pas d'OFF dimanche cette semaine)

            # --- Priorite 2 : jours non-dimanche en rotation ---
            for i in range(remaining):
                if n_non_sunday == 0:
                    break
                if i == 0:
                    base_idx = (rotation_seed + week_idx + agent_idx) % n_non_sunday
                else:
                    base_idx = (rotation_seed + week_idx + agent_idx + max(1, n_non_sunday // 2)) % n_non_sunday

                candidate = non_sunday_days[base_idx]
                if candidate not in off_days:
                    off_days.add(candidate)
                else:
                    for j in range(1, n_non_sunday):
                        alt = non_sunday_days[(base_idx + j) % n_non_sunday]
                        if alt not in off_days:
                            off_days.add(alt)
                            break

            off_map[week_key][agent.name] = off_days

        # Garantir entree pour tous les agents
        for agent in agents:
            off_map[week_key].setdefault(agent.name, set())

    return off_map


def _calculate_daily_requirements(
    config: PlanningConfigIn,
    current_day: date,
    available_agents: int,
    slot_count: int,
    c2_active: bool,
    c7_active: bool,
) -> Dict:
    """Calcule les besoins en séparant explicitement C2 et C7 (ETP)."""
    
    # Récupère la valeur cible
    target = _daily_target_hours_for_date(current_day, config)
    
    if target is None:
        # Pas de cible définie, utiliser la capacité disponible
        default_hours_per_agent = min(8, max(1, slot_count))
        return {
            "required_agents": available_agents,
            "required_hours": available_agents * default_hours_per_agent,
            "mode": "DEFAULT"
        }
    
    if c7_active:
        # C7 actif: pilotage ETP base sur la cible journaliere en heures.
        # L'ETP sert a estimer le nombre d'agents, sans gonfler la cible horaire.
        target_hours = max(0, int(target))
        required_agents = 0 if target_hours <= 0 else max(1, math.ceil(target_hours / 8.0))
        required_hours = target_hours
        return {
            "required_agents": required_agents,
            "required_hours": required_hours,
            "mode": "C7"
        }

    if c2_active:
        # C2 actif: target interprete en heures
        required_hours = max(0, int(target))
        required_agents = 0 if required_hours <= 0 else max(1, math.ceil(required_hours / max(1, slot_count)))
        return {
            "required_agents": required_agents,
            "required_hours": required_hours,
            "mode": "C2"
        }

    # C2/C7 inactifs: pas de pilotage par target Bloc5.
    default_hours_per_agent = min(8, max(1, slot_count))
    required_hours = available_agents * default_hours_per_agent
    return {
        "required_agents": available_agents,
        "required_hours": required_hours,
        "mode": "DEFAULT"
    }


def _get_available_agents_with_renfort(
    all_agents: List[Agent],
    base_agents: List[Agent],
    reinforcement_agents: List[Agent],
    weekday: int,
    week_key: Tuple[int, int],
    off_map: Dict,
    required_agents: int,
    worked_hours: Dict[str, float],
    worked_days_count: Dict[str, int],
    required_hours: int = 0,
    c2_active: bool = False,
    c7_active: bool = False,
    max_hours_per_agent: int = 10,
) -> List[Agent]:
    """C7: renfort uniquement si objectif journalier > 120h et capacite base insuffisante."""
    
    # Agents de base disponibles (pas en OFF)
    available_base = [
        a for a in base_agents
        if weekday not in off_map.get(week_key, {}).get(a.name, set())
    ]
    
    # C6: Renforts requis si agents de base ne sufisent pas pour target heures stricte
    # Utilise la capacite reelle (limitee par la duree du jour) et non 10h fixe.
    effective_max = max(1, max_hours_per_agent)
    base_capacity = len(available_base) * effective_max
    
    # Toujours garder tout le pool de base pour respecter C3/C5 pendant la generation.
    result = list(available_base)

    # Renfort strictement conditionne par C2 + C7 + objectif > 120h + insuffisance de capacite.
    if (
        (not c2_active)
        or (not c7_active)
        or (not _c7_requires_reinforcement(required_hours))
        or required_hours <= 0
        or base_capacity >= required_hours
    ):
        return result
    
    # Sinon, on complete avec renforts pour combler la cible journaliere > 120h.
    remaining_hours = max(0, required_hours - base_capacity)
    renforts_needed = max(0, math.ceil(remaining_hours / effective_max))

    # C7: plafonner chaque renfort a 10 jours travailles par mois.
    c7_renfort_max_days_per_month = 10

    # Renforts disponibles (priorite a ceux qui ont le moins travaille)
    # et respect du plafond mensuel C7 quand C7 est active.
    reinforcement_available = sorted(
        [
            r
            for r in reinforcement_agents
            if (not c7_active) or worked_days_count.get(r.name, 0) < c7_renfort_max_days_per_month
        ],
        key=lambda a: worked_hours.get(a.name, 0),
    )

    result.extend(reinforcement_available[:renforts_needed])
    return result


def _calculate_agent_capacity(
    agent: Agent, 
    day_rows: List[dict], 
    minute_slots: List[int]
) -> Dict:
    """Calcule la capacité d'un agent pour la journée"""
    
    # Heures déjà assignées
    current_hours = sum(1 for row in day_rows 
                       if row.get("agent_name") == agent.name 
                       and row.get("slot_type") == "work")
    
    # Capacité restante selon les règles
    remaining_slots = len(minute_slots) - current_hours
    
    # Règle C5 : 4h min, 10h max
    min_possible = max(0, 4 - current_hours)
    max_possible = min(remaining_slots, 10 - current_hours)
    
    return {
        "current": current_hours,
        "min_additional": min_possible,
        "max_additional": max_possible,
        "can_work": max_possible >= min_possible and max_possible > 0
    }


def _select_weekday_off_dates(
    weekday_dates: List[date],
    target_hours_by_date: Dict[date, int],
    off_load_by_date: Dict[date, int],
    count: int,
    rotation_index: int,
) -> List[date]:
    if count <= 0 or not weekday_dates:
        return []

    size = len(weekday_dates)
    ordered = sorted(
        weekday_dates,
        key=lambda current_day: (
            int(target_hours_by_date.get(current_day, 0)),
            int(off_load_by_date.get(current_day, 0)),
            (weekday_dates.index(current_day) - (rotation_index % max(1, size))) % max(1, size),
            current_day.isoformat(),
        ),
    )

    selected: List[date] = []
    for current_day in ordered:
        if current_day in selected:
            continue
        selected.append(current_day)
        if len(selected) >= count:
            break
    return selected


def _candidate_shift_values(max_hours: int, remaining: int, require_positive: bool) -> List[int]:
    cap = min(int(max_hours or 0), int(remaining or 0))
    if cap < 4:
        return [] if require_positive else [0]

    preferred = 8
    positive_values = [hours for hours in _C5_ALLOWED_SHIFT_LENGTHS if 4 <= int(hours) <= cap]
    positive_values.sort(key=lambda hours: (abs(hours - preferred), -hours))
    return positive_values if require_positive else positive_values + [0]


def _find_shift_assignment(
    agent_names: List[str],
    max_hours_by_agent: Dict[str, int],
    target_hours: int,
    require_all: bool = False,
) -> Optional[Dict[str, int]]:
    ordered_names = [name for name in agent_names if int(max_hours_by_agent.get(name, 0)) > 0]
    if not ordered_names:
        return {} if target_hours <= 0 else None

    if require_all and any(int(max_hours_by_agent.get(name, 0)) < 4 for name in ordered_names):
        return None

    max_values = [max(0, int(max_hours_by_agent.get(name, 0))) for name in ordered_names]
    suffix_max = [0] * (len(ordered_names) + 1)
    suffix_min = [0] * (len(ordered_names) + 1)
    for idx in range(len(ordered_names) - 1, -1, -1):
        suffix_max[idx] = suffix_max[idx + 1] + max_values[idx]
        suffix_min[idx] = suffix_min[idx + 1] + (4 if require_all else 0)

    @lru_cache(maxsize=None)
    def _search(index: int, remaining: int) -> Optional[Tuple[int, ...]]:
        if remaining < 0:
            return None
        if index >= len(ordered_names):
            return tuple() if remaining == 0 else None
        if remaining > suffix_max[index] or remaining < suffix_min[index]:
            return None

        options = _candidate_shift_values(max_values[index], remaining, require_all)
        for hours in options:
            result = _search(index + 1, remaining - hours)
            if result is not None:
                return (hours, *result)
        return None

    resolved = _search(0, int(max(0, target_hours)))
    if resolved is None:
        return None

    return {
        ordered_names[idx]: int(hours)
        for idx, hours in enumerate(resolved)
        if int(hours) > 0
    }


def generate_weekly_planning_rows(
    agents: List[Agent],
    tasks: List[Task],
    config: PlanningConfigIn,
):
    plan_id = str(uuid.uuid4())
    base_agents = list(agents)
    reinforcement_agents = _build_reinforcement_agents(base_agents, tasks, count=4)
    all_agents = base_agents + reinforcement_agents
    agent_names: List[str] = []
    seen_agent_names: Set[str] = set()
    for agent in all_agents:
        canonical_name = _canonical_reinforcement_name(str(getattr(agent, "name", "") or "").strip())
        if not canonical_name or canonical_name in seen_agent_names:
            continue
        seen_agent_names.add(canonical_name)
        agent_names.append(canonical_name)

    dates = _month_days(config.year, config.month)
    if not dates:
        return plan_id, [], [], ["Aucun jour dans le mois selectionne."], []

    dates_by_week: Dict[Tuple[int, int], List[date]] = defaultdict(list)
    for current_day in dates:
        dates_by_week[current_day.isocalendar()[:2]].append(current_day)

    monthly_hours = defaultdict(int)
    sunday_work_count = defaultdict(int)
    planning_rows: List[dict] = []
    alerts: List[str] = []
    weekly_diagnostics: List[str] = []

    for week_index, week_key in enumerate(sorted(dates_by_week.keys())):
        week_dates = sorted(dates_by_week[week_key])
        target_hours_by_date = {
            current_day: max(0, int(_daily_target_hours_for_date(current_day, config) or 0))
            for current_day in week_dates
        }
        week_hours = defaultdict(int)
        off_dates_by_agent: Dict[str, Set[date]] = {name: set() for name in agent_names}
        off_load_by_date = defaultdict(int)

        sunday_date = next((current_day for current_day in week_dates if current_day.weekday() == 6), None)
        sunday_target = int(target_hours_by_date.get(sunday_date, 0)) if sunday_date else 0
        sunday_workers: List[str] = []

        if sunday_date and sunday_target > 0:
            sunday_candidates = sorted(
                agent_names,
                key=lambda name: (
                    _is_reinforcement_agent(name),
                    sunday_work_count.get(name, 0),
                    monthly_hours.get(name, 0),
                    name,
                ),
            )
            desired_workers = 3 if sunday_target >= 12 else min(3, max(1, math.ceil(sunday_target / 4)))
            sunday_workers = sunday_candidates[:desired_workers]
            for name in sunday_workers:
                sunday_work_count[name] += 1

        weekday_dates = [current_day for current_day in week_dates if current_day != sunday_date]
        for agent_index, agent_name in enumerate(agent_names):
            weekday_off_count = 2 if (not sunday_date or agent_name in sunday_workers or sunday_target <= 0) else 1
            if sunday_date and sunday_target > 0 and agent_name not in sunday_workers:
                off_dates_by_agent[agent_name].add(sunday_date)

            weekday_offs = _select_weekday_off_dates(
                weekday_dates,
                target_hours_by_date,
                off_load_by_date,
                weekday_off_count,
                rotation_index=week_index + agent_index,
            )
            for off_day in weekday_offs:
                if off_day in off_dates_by_agent[agent_name]:
                    continue
                off_dates_by_agent[agent_name].add(off_day)
                off_load_by_date[off_day] += 1

        if sunday_date:
            if sunday_workers:
                weekly_diagnostics.append(
                    f"Semaine {week_key[1]} | Dimanche {sunday_date.isoformat()} travaille par: {', '.join(sunday_workers)}"
                )
            else:
                weekly_diagnostics.append(
                    f"Semaine {week_key[1]} | Dimanche {sunday_date.isoformat()} OFF pour tous les agents"
                )

        for current_day in week_dates:
            target_hours = int(target_hours_by_date.get(current_day, 0))
            day_start, day_end = _day_window_for_weekday(config, current_day.weekday())
            day_window_hours = max(0, int((day_end - day_start) / 60))
            max_shift_hours = max(4, min(10, day_window_hours if day_window_hours > 0 else 10))
            day_retry_attempts = max(4, int(getattr(config, "retry_count", 1) or 1) * 6)

            sunday_reserved_hours = 0
            if (
                sunday_date
                and sunday_target > 0
                and current_day < sunday_date
                and len(sunday_workers) > 0
            ):
                sunday_reserved_hours = min(5, max(0, int(math.ceil(sunday_target / max(1, len(sunday_workers))))))

            def _ordered_attempt_names(source_names: List[str], attempt: int) -> List[str]:
                if not source_names:
                    return []
                names = list(source_names)
                shift = int(attempt or 0) % len(names)
                ordered = names[shift:] + names[:shift]
                # Alternate direction to explore different search branches.
                if ((int(attempt or 0) // max(1, len(names))) % 2) == 1:
                    ordered.reverse()
                return ordered

            if current_day == sunday_date and sunday_workers:
                available_names = list(sunday_workers)
                require_all = len(sunday_workers) == 3 and target_hours >= 12
            else:
                available_names = [
                    name for name in agent_names
                    if current_day not in off_dates_by_agent.get(name, set())
                ]
                available_names.sort(
                    key=lambda name: (
                        _is_reinforcement_agent(name),
                        week_hours.get(name, 0),
                        monthly_hours.get(name, 0),
                        name,
                    )
                )
                require_all = False

            max_hours_by_agent = {
                name: min(
                    max_shift_hours,
                    max(
                        0,
                        (48 - sunday_reserved_hours if name in sunday_workers else 48) - int(week_hours.get(name, 0)),
                    ),
                )
                for name in available_names
            }
            available_names = [name for name in available_names if int(max_hours_by_agent.get(name, 0)) >= 4]

            assigned_hours: Dict[str, int] = {}
            effective_target = target_hours
            while effective_target > 0 and not assigned_hours:
                for attempt in range(day_retry_attempts):
                    attempt_names = _ordered_attempt_names(available_names, attempt)
                    assigned_hours = _find_shift_assignment(
                        attempt_names,
                        max_hours_by_agent,
                        effective_target,
                        require_all=require_all,
                    ) or {}
                    if assigned_hours:
                        break
                if not assigned_hours:
                    effective_target -= 1

            generated_initial = sum(int(v) for v in assigned_hours.values())
            missing_hours = max(0, target_hours - generated_initial)

            # Retry pass: if objective is not reached while weekly capacity remains,
            # recompute with expanded pool (including OFF agents) while preserving C5 allowed shift lengths.
            can_expand_off_pool = not (current_day == sunday_date and sunday_workers)
            if missing_hours > 0 and can_expand_off_pool:
                expanded_names = sorted(
                    agent_names,
                    key=lambda name: (
                        _is_reinforcement_agent(name),
                        week_hours.get(name, 0),
                        monthly_hours.get(name, 0),
                        name,
                    )
                )
                expanded_max_hours_by_agent = {
                    name: min(
                        max_shift_hours,
                        max(
                            0,
                            (48 - sunday_reserved_hours if name in sunday_workers else 48) - int(week_hours.get(name, 0)),
                        ),
                    )
                    for name in expanded_names
                }
                expanded_names = [name for name in expanded_names if int(expanded_max_hours_by_agent.get(name, 0)) >= 4]

                retry_assignment: Dict[str, int] = {}
                retry_target = target_hours
                while retry_target > 0 and not retry_assignment:
                    for attempt in range(day_retry_attempts):
                        attempt_names = _ordered_attempt_names(expanded_names, attempt)
                        retry_assignment = _find_shift_assignment(
                            attempt_names,
                            expanded_max_hours_by_agent,
                            retry_target,
                            require_all=False,
                        ) or {}
                        if retry_assignment:
                            break
                    if not retry_assignment:
                        retry_target -= 1

                if sum(int(v) for v in retry_assignment.values()) > sum(int(v) for v in assigned_hours.values()):
                    assigned_hours = {name: int(hours) for name, hours in retry_assignment.items()}

            per_agent = {name: 0 for name in agent_names}
            for name, hours in assigned_hours.items():
                per_agent[name] = int(hours)
                week_hours[name] += int(hours)
                monthly_hours[name] += int(hours)

            generated_total = sum(per_agent.values())
            active_agents = sum(1 for hours in per_agent.values() if int(hours) > 0)
            if generated_total < target_hours:
                alerts.append(
                    f"{current_day.isoformat()}: objectif {target_hours}h, planifie {generated_total}h avec contraintes hebdomadaires/off/48h."
                )

            planning_rows.append(
                {
                    "date": current_day.isoformat(),
                    "per_agent": per_agent,
                    "generated_total": generated_total,
                    "active_agents": active_agents,
                }
            )

    target_hours_by_agent: Dict[str, float] = {}
    for agent in all_agents:
        canonical_name = _canonical_reinforcement_name(str(getattr(agent, "name", "") or "").strip())
        if not canonical_name:
            continue
        if canonical_name in target_hours_by_agent:
            continue
        target_hours_by_agent[canonical_name] = 0 if _is_reinforcement_agent(canonical_name) else float(agent.monthly_target_hours)

    summary = [
        {
            "agent_name": name,
            "assigned_hours": round(float(monthly_hours.get(name, 0)), 2),
            "target_hours": float(target_hours_by_agent.get(name, 0)),
        }
        for name in agent_names
        if float(monthly_hours.get(name, 0)) > 0
    ]

    return plan_id, planning_rows, summary, _compact_alerts(alerts), weekly_diagnostics


def _can_assign(
    agent: Agent, 
    hour: int, 
    day_rows: List[dict], 
    worked_hours: Dict[str, float],
    minute_slots: List[int],
    enforce_continuity: bool = False,
    max_consecutive: int = 6,
) -> bool:
    """Vérifie si un agent peut prendre un créneau.

    C5:
    - max 6h de travail consecutives sans pause
    - continuite intra-shift optionnelle
    """
    
    # Déjà assigné à cette heure ?
    if any(r.get("hour") == hour and r.get("agent_name") == agent.name for r in day_rows):
        return False
    
    # Vérifie la capacité
    capacity = _calculate_agent_capacity(agent, day_rows, minute_slots)
    if not capacity["can_work"] or capacity["max_additional"] <= 0:
        return False
    
    # Verifie la regle des 6h consecutives (continuite stricte optionnelle)
    agent_rows = [r for r in day_rows if r.get("agent_name") == agent.name and r.get("slot_type") == "work"]
    agent_rows.sort(key=lambda r: int(r.get("hour", -1)))
    
    if agent_rows:
        work_hours = sorted(int(r.get("hour", -1)) for r in agent_rows)
        min_h, max_h = work_hours[0], work_hours[-1]

        if enforce_continuity:
            # Autorise seulement l'extension du bloc continu (pas de trous).
            break_slots = _break_slots_by_agent(day_rows).get(agent.name, set())
            extends_before = hour == (min_h - 60) or (hour == (min_h - 120) and (min_h - 60) in break_slots)
            extends_after = hour == (max_h + 60) or (hour == (max_h + 120) and (max_h + 60) in break_slots)
            if not (extends_before or extends_after):
                return False

        prospective_work_hours = sorted(work_hours + [hour])
        if _max_consecutive_work(prospective_work_hours) > max(1, int(max_consecutive or 6)):
            return False
    
    return True


def _apply_lunch_breaks_intelligent(
    day_rows: List[dict],
    lunch_slots: List[Tuple[int, int]],
    worked_hours: Dict[str, float],
    max_consecutive: int = 6,
    max_simultaneous_breaks: int = 3,
    timeout_guard=None,
) -> Tuple[List[dict], Dict[str, int], List[Tuple[int, str]]]:
    """Applique les pauses en respectant la règle des 6h max consécutives"""
    
    by_agent: Dict[str, List[dict]] = defaultdict(list)
    for row in day_rows:
        if row.get("slot_type") == "work":
            by_agent[str(row.get("agent_name") or "")].append(row)
    
    break_count: Dict[str, int] = defaultdict(int)
    removed_slots = []  # Slots qui seront supprimés pour être réaffectés
    removed_slot_keys: Set[Tuple[str, int]] = set()
    break_count_by_hour: Dict[int, int] = defaultdict(int)

    # Prendre en compte les pauses deja presentes dans les lignes du jour.
    for row in day_rows:
        if row.get("slot_type") == "break":
            break_count_by_hour[int(row.get("hour", -1))] += 1
    
    # Convertir les créneaux pause en minutes
    lunch_minutes = set()
    for start_m, end_m in lunch_slots:
        for minute_slot in range(start_m, end_m, 60):
            lunch_minutes.add(minute_slot)
    
    for agent_name, rows in by_agent.items():
        if timeout_guard is not None and timeout_guard():
            return day_rows, break_count, removed_slots
        rows.sort(key=lambda r: int(r.get("hour", -1)))
        
        # Identifie les séquences trop longues
        i = 0
        while i < len(rows):
            if timeout_guard is not None and timeout_guard():
                return day_rows, break_count, removed_slots
            # Trouve le début d'une séquence
            sequence = [rows[i]]
            j = i + 1
            
            while j < len(rows) and int(rows[j].get("hour", -1)) - int(rows[j-1].get("hour", -1)) == 60:
                sequence.append(rows[j])
                j += 1
            
            # Si séquence trop longue (> max_consecutive)
            if len(sequence) > max_consecutive:
                # Choisit la pause qui minimise la plus longue séquence restante.
                pause_placed = False
                best_pause_idx: Optional[int] = None
                best_max_streak: Optional[int] = None
                for idx, row in enumerate(sequence):
                    hour = int(row.get("hour", -1))
                    if hour not in lunch_minutes:
                        continue
                    # Ne pas depasser le nombre de pauses dejeuner simultanees autorise.
                    if break_count_by_hour.get(hour, 0) >= max(1, int(max_simultaneous_breaks or 3)):
                        continue
                    before_len = len(sequence[:idx])
                    after_len = len(sequence[idx + 1:])
                    max_streak = max(before_len, after_len)
                    if best_pause_idx is None or max_streak < int(best_max_streak):
                        best_pause_idx = idx
                        best_max_streak = max_streak

                if best_pause_idx is not None:
                    pause_row = sequence[best_pause_idx]
                    pause_hour = int(pause_row.get("hour", -1))
                    pause_row["task_name"] = "PAUSE"
                    pause_row["slot_type"] = "break"
                    break_count[agent_name] += 1
                    break_count_by_hour[pause_hour] += 1
                    pause_placed = True

                    before_pause = sequence[:best_pause_idx]
                    after_pause = sequence[best_pause_idx + 1:]

                    if len(before_pause) > max_consecutive:
                        for extra_row in before_pause[max_consecutive:]:
                            hour = int(extra_row.get("hour", -1))
                            removed_slots.append((hour, agent_name))
                            removed_slot_keys.add((agent_name, hour))

                    if len(after_pause) > max_consecutive:
                        for extra_row in after_pause[max_consecutive:]:
                            hour = int(extra_row.get("hour", -1))
                            removed_slots.append((hour, agent_name))
                            removed_slot_keys.add((agent_name, hour))
                
                if not pause_placed and len(sequence) > max_consecutive:
                    # Pas de pause disponible - supprimer les heures en trop
                    for extra_row in sequence[max_consecutive:]:
                        hour = int(extra_row.get("hour", -1))
                        removed_slots.append((hour, agent_name))
                        removed_slot_keys.add((agent_name, hour))
            
            i = j
    
    # Retire effectivement les creaneaux marques comme "supprimes" avant reaffectation.
    if removed_slot_keys:
        filtered_rows: List[dict] = []
        for row in day_rows:
            if row.get("slot_type") != "work":
                filtered_rows.append(row)
                continue
            key = (str(row.get("agent_name") or ""), int(row.get("hour", -1)))
            if key in removed_slot_keys:
                continue
            filtered_rows.append(row)
        day_rows = filtered_rows

    # Evite les doublons de reaffectation (agent, heure).
    removed_slots = sorted(set(removed_slots), key=lambda x: (x[0], x[1]))

    return day_rows, break_count, removed_slots


def _normalize_continuous_work_blocks(
    day_rows: List[dict],
    minute_slots: List[int],
    timeout_guard=None,
) -> List[dict]:
    """C6: force un bloc de travail continu par agent/jour (sans heure vide).

    Entre min(heures_travail) et max(heures_travail), il ne doit y avoir aucun trou
    (sauf les pauses explicites assignées). Cette fonction réarrange les heures de travail
    pour garantir la continuité, même après que C4 ait placé des pauses.
    
    Fait jusqu'à 5 tentatives par agent pour éliminer tous les trous.
    """

    if not minute_slots:
        return day_rows

    slot_sequence = sorted(set(int(x) for x in minute_slots))
    if len(slot_sequence) < 2:
        return day_rows

    by_agent: Dict[str, List[dict]] = defaultdict(list)
    break_hours_by_agent: Dict[str, Set[int]] = defaultdict(set)
    for row in day_rows:
        if row.get("slot_type") == "work":
            by_agent[str(row.get("agent_name") or "")].append(row)
        elif row.get("slot_type") == "break":
            break_hours_by_agent[str(row.get("agent_name") or "")].add(int(row.get("hour", -1)))

    # Boucle de retry jusqu'à 5 fois par agent pour éliminer tous les trous
    for retry_count in range(ITERATION_LIMIT):
        if timeout_guard is not None and timeout_guard():
            return day_rows
        all_continuous = True  # Assume tout est continu jusqu'à preuve du contraire
        
        for agent_name, rows in by_agent.items():
            if timeout_guard is not None and timeout_guard():
                return day_rows
            if len(rows) < 1:
                continue

            rows_sorted = sorted(rows, key=lambda r: int(r.get("hour", -1)))
            current_hours = [int(r.get("hour", -1)) for r in rows_sorted]
            current_hour_set = set(current_hours)
            agent_breaks = break_hours_by_agent.get(agent_name, set())

            if len(current_hours) <= 1:
                continue

            min_h = min(current_hours)
            max_h = max(current_hours)

            # Vérifie s'il y a des trous entre min et max (en excluant les pauses).
            has_gap = False
            gap_hours: List[int] = []
            for h in range(min_h, max_h + 60, 60):
                if h not in current_hour_set and h not in agent_breaks:
                    has_gap = True
                    gap_hours.append(h)
                    all_continuous = False

            if not has_gap:
                # Déjà continu, rien à faire pour cet agent.
                continue

            # S'il y a des trous, chercher un bloc continu sans trous.
            work_count = len(rows_sorted)
            best_block: Optional[List[int]] = None
            best_score = -1
            best_center_dist = None
            current_center = sum(current_hours) / float(len(current_hours))

            # Chercher tous les blocs continus qui pourraient accueillir le travail + les pauses.
            for start_idx in range(len(slot_sequence)):
                if timeout_guard is not None and timeout_guard():
                    return day_rows
                # Construire un bloc continu à partir de start_idx.
                # Le bloc doit avoir exactement work_count heures travail + pauses existantes.
                work_added = 0
                block: List[int] = []
                
                for j in range(start_idx, len(slot_sequence)):
                    slot = slot_sequence[j]
                    
                    # Soit c'est une pause existante, soit du travail
                    if slot in agent_breaks:
                        # C'est une pause, on l'inclut
                        block.append(slot)
                    elif work_added < work_count:
                        # C'est du travail, on l'ajoute
                        block.append(slot)
                        work_added += 1
                    else:
                        # On a assez de travail, on arrête
                        break
                
                # On doit avoir exactement work_count heures de travail
                if work_added < work_count:
                    continue
                
                # Vérifier que le bloc est continu dans le slot_sequence
                is_continuous = all((block[i] - block[i-1]) == 60 for i in range(1, len(block)))
                if not is_continuous:
                    continue
                
                # Vérifier qu'il n'y a pas de trou entre min et max (sauf pauses)
                block_min = min(block)
                block_max = max(block)
                has_internal_gap = False
                for h in range(block_min, block_max + 60, 60):
                    if h not in block and h not in agent_breaks:
                        has_internal_gap = True
                        break
                if has_internal_gap:
                    continue
                
                # Scorer ce bloc (préférer celui qui chevauche le plus les heures actuelles)
                overlap_score = sum(1 for h in block if h in current_hour_set)
                block_center = sum(block) / float(len(block))
                center_dist = abs(block_center - current_center)
                
                if overlap_score > best_score or (
                    overlap_score == best_score and (best_center_dist is None or center_dist < best_center_dist)
                ):
                    best_score = overlap_score
                    best_center_dist = center_dist
                    best_block = block
            
            # Réassigner les heures de travail au nouveau bloc continu
            if best_block:
                work_idx = 0
                for hour in best_block:
                    if hour in agent_breaks:
                        # C'est une pause, on ne la modifie pas
                        continue
                    if work_idx < len(rows_sorted):
                        rows_sorted[work_idx]["hour"] = int(hour)
                        work_idx += 1
        
        # Si tout est continu, on peut arrêter early
        if all_continuous:
            break

    return day_rows


def _max_consecutive_work(slots: List[int]) -> int:
    if not slots:
        return 0
    ordered = sorted(set(slots))
    best = 1
    cur = 1
    for i in range(1, len(ordered)):
        if ordered[i] - ordered[i - 1] == 60:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 1
    return best


def _break_slots_by_agent(day_rows: List[dict]) -> Dict[str, Set[int]]:
    out: Dict[str, Set[int]] = defaultdict(set)
    for row in day_rows:
        if row.get("slot_type") == "break":
            out[str(row.get("agent_name") or "")].add(int(row.get("hour", -1)))
    return out


def _work_slots_by_agent(day_rows: List[dict]) -> Dict[str, Set[int]]:
    out: Dict[str, Set[int]] = defaultdict(set)
    for row in day_rows:
        if row.get("slot_type") == "work":
            out[str(row.get("agent_name") or "")].add(int(row.get("hour", -1)))
    return out


def _cleanup_invalid_breaks(
    day_rows: List[dict],
    lunch_slots: List[Tuple[int, int]],
    max_simultaneous_breaks: int,
) -> List[dict]:
    allowed_break_hours: Set[int] = set()
    for start_m, end_m in lunch_slots:
        for minute_slot in range(start_m, end_m, 60):
            allowed_break_hours.add(minute_slot)

    work_by_agent = _work_slots_by_agent(day_rows)
    break_rows: List[dict] = [row for row in day_rows if row.get("slot_type") == "break"]
    kept_break_keys: Set[Tuple[str, int]] = set()
    break_count_by_hour: Dict[int, int] = defaultdict(int)

    ordered_break_rows = sorted(
        break_rows,
        key=lambda row: (
            str(row.get("agent_name") or ""),
            int(row.get("hour", -1)),
        ),
    )

    for row in ordered_break_rows:
        agent_name = str(row.get("agent_name") or "")
        hour = int(row.get("hour", -1))
        if not agent_name or hour < 0:
            continue
        if hour not in allowed_break_hours:
            continue
        work_hours = work_by_agent.get(agent_name, set())
        if not work_hours:
            continue
        if (hour - 60) not in work_hours or (hour + 60) not in work_hours:
            continue
        if any(existing_agent == agent_name for existing_agent, _ in kept_break_keys):
            continue
        if break_count_by_hour[hour] >= max(1, int(max_simultaneous_breaks or 5)):
            continue
        kept_break_keys.add((agent_name, hour))
        break_count_by_hour[hour] += 1

    filtered_rows: List[dict] = []
    for row in day_rows:
        if row.get("slot_type") != "break":
            filtered_rows.append(row)
            continue
        key = (str(row.get("agent_name") or ""), int(row.get("hour", -1)))
        if key in kept_break_keys:
            filtered_rows.append(row)
    return filtered_rows


def _repair_breaks_after_reassignment(
    day_rows: List[dict],
    minute_slots: List[int],
    lunch_slots: List[Tuple[int, int]],
    max_simultaneous_breaks: int,
    max_retries: int = 12,
) -> List[dict]:
    allowed_break_hours: Set[int] = set()
    for start_m, end_m in lunch_slots:
        for minute_slot in range(start_m, end_m, 60):
            allowed_break_hours.add(minute_slot)

    for _ in range(max(1, int(max_retries or 12))):
        day_rows = _cleanup_invalid_breaks(day_rows, lunch_slots, max_simultaneous_breaks)
        changed = False
        work_by_agent = _work_slots_by_agent(day_rows)
        break_by_agent = _break_slots_by_agent(day_rows)
        break_count_by_hour: Dict[int, int] = defaultdict(int)
        for break_hours in break_by_agent.values():
            for hour in break_hours:
                break_count_by_hour[hour] += 1

        for agent_name, work_hours in sorted(work_by_agent.items()):
            ordered = sorted(work_hours)
            if len(ordered) <= 6:
                continue
            existing_breaks = break_by_agent.get(agent_name, set())
            if len(existing_breaks) >= 1:
                continue

            best_hour: Optional[int] = None
            best_score: Optional[int] = None
            for hour in ordered:
                if hour not in allowed_break_hours:
                    continue
                if (hour - 60) not in work_hours or (hour + 60) not in work_hours:
                    continue
                if break_count_by_hour.get(hour, 0) >= max(1, int(max_simultaneous_breaks or 5)):
                    continue
                before = len([value for value in ordered if value < hour])
                after = len([value for value in ordered if value > hour])
                score = max(before, after)
                if best_hour is None or score < int(best_score):
                    best_hour = hour
                    best_score = score

            if best_hour is None:
                continue

            day_rows = [
                row for row in day_rows
                if not (
                    row.get("slot_type") == "work"
                    and str(row.get("agent_name") or "") == agent_name
                    and int(row.get("hour", -1)) == best_hour
                )
            ]
            day_rows.append(
                {
                    "plan_id": next((row.get("plan_id") for row in day_rows if row.get("plan_id")), ""),
                    "date": next((row.get("date") for row in day_rows if str(row.get("agent_name") or "") == agent_name), ""),
                    "hour": int(best_hour),
                    "agent_name": agent_name,
                    "task_name": "PAUSE",
                    "slot_type": "break",
                }
            )
            break_count_by_hour[best_hour] += 1
            changed = True

        if not changed:
            break

    return _cleanup_invalid_breaks(day_rows, lunch_slots, max_simultaneous_breaks)


def _pick_reassignment_task_name(day_rows: List[dict], hour: int, fallback: str = "RENFORT") -> str:
    # Prefer a real business task already used on the same hour/day.
    for row in day_rows:
      if row.get("slot_type") == "work" and int(row.get("hour", -1)) == int(hour):
          name = str(row.get("task_name") or "").strip()
          if name and name.upper() != "PAUSE":
              return name
    for row in day_rows:
        if row.get("slot_type") == "work":
            name = str(row.get("task_name") or "").strip()
            if name and name.upper() != "PAUSE":
                return name
    return fallback


def _pick_monthly_c2_repair_block(
    schedule: List[dict],
    date_str: str,
    agent_name: str,
    fallback_start: int = 8 * 60,
    block_size: int = 4,
) -> List[int]:
    day_work_rows = [
        row for row in schedule
        if row.get("slot_type") == "work" and str(row.get("date") or "") == date_str
    ]
    day_slots = sorted({int(row.get("hour", -1)) for row in day_work_rows if int(row.get("hour", -1)) >= 0})
    occupied = {
        int(row.get("hour", -1))
        for row in schedule
        if row.get("slot_type") == "work"
        and str(row.get("date") or "") == date_str
        and str(row.get("agent_name") or "") == agent_name
        and int(row.get("hour", -1)) >= 0
    }

    if len(day_slots) >= block_size:
        for index in range(0, len(day_slots) - block_size + 1):
            block = day_slots[index:index + block_size]
            if any(block[i] - block[i - 1] != 60 for i in range(1, len(block))):
                continue
            if any(hour in occupied for hour in block):
                continue
            return block

    contiguous_free: List[int] = []
    best_block: List[int] = []
    for slot in day_slots:
        if slot in occupied:
            contiguous_free = []
            continue
        if contiguous_free and slot - contiguous_free[-1] != 60:
            contiguous_free = []
        contiguous_free.append(slot)
        if len(contiguous_free) > len(best_block):
            best_block = list(contiguous_free[:block_size])
    if best_block:
        return best_block

    synthetic = [fallback_start + (offset * 60) for offset in range(block_size)]
    if not any(hour in occupied for hour in synthetic):
        return synthetic
    return []


def _daily_work_count_by_agent(day_rows: List[dict]) -> Dict[str, int]:
    counts: Dict[str, int] = defaultdict(int)
    for row in day_rows:
        if row.get("slot_type") != "work":
            continue
        counts[str(row.get("agent_name") or "")] += 1
    return counts


def _has_agent_worked_today(day_rows: List[dict], agent_name: str) -> bool:
    return any(
        row.get("slot_type") == "work" and str(row.get("agent_name") or "") == agent_name
        for row in day_rows
    )


def _agent_work_hours_today(day_rows: List[dict], agent_name: str) -> int:
    return sum(
        1
        for row in day_rows
        if row.get("slot_type") == "work" and str(row.get("agent_name") or "") == agent_name
    )


def _expected_weekly_work_days(active_days: int, off_days_per_week: int) -> int:
    if active_days <= 0:
        return 0
    expected_off_days = min(off_days_per_week, max(0, active_days - 1))
    return max(0, active_days - expected_off_days)


def _daily_target_margin_hours(target_hours: int) -> int:
    return math.ceil(max(1, int(target_hours)) * 0.10)


def _c7_requires_reinforcement(required_hours: int) -> bool:
    return int(required_hours or 0) > 120


def _remaining_week_days(week_dates: List[date], current_day: date) -> int:
    return sum(1 for day in week_dates if day >= current_day)


def _worked_days_in_week(
    worked_days_by_week: Dict[Tuple[int, int], Dict[str, Set[str]]],
    week_key: Tuple[int, int],
    agent_name: str,
) -> int:
    return len(worked_days_by_week.get(week_key, {}).get(agent_name, set()))


def _must_work_today(
    worked_days_by_week: Dict[Tuple[int, int], Dict[str, Set[str]]],
    week_key: Tuple[int, int],
    week_dates: List[date],
    current_day: date,
    agent_name: str,
    expected_work_days: int,
) -> bool:
    worked_days = _worked_days_in_week(worked_days_by_week, week_key, agent_name)
    remaining_work_days = max(0, expected_work_days - worked_days)
    remaining_days = _remaining_week_days(week_dates, current_day)
    if remaining_work_days <= 0:
        return False
    return remaining_days <= remaining_work_days


def _build_weekly_off_diagnostics(
    base_agents: List[Agent],
    off_map: Dict[Tuple[int, int], Dict[str, Set[int]]],
    week_active_days_count: Dict[Tuple[int, int], int],
    worked_days_by_week: Dict[Tuple[int, int], Dict[str, Set[str]]],
    relaxed_off_days_by_week: Dict[Tuple[int, int], Dict[str, Set[str]]],
    off_days_per_week: int,
) -> List[str]:
    diagnostics: List[str] = []
    for week_key in sorted(off_map.keys()):
        active_days = week_active_days_count.get(week_key, 0)
        expected_off_days = min(off_days_per_week, max(0, active_days - 1)) if active_days > 0 else 0
        expected_work_days = max(0, active_days - expected_off_days)
        for agent in sorted(base_agents, key=lambda item: item.name):
            planned_off_days = len(off_map.get(week_key, {}).get(agent.name, set()))
            worked_days = len(worked_days_by_week.get(week_key, {}).get(agent.name, set()))
            relaxed_off_days = len(relaxed_off_days_by_week.get(week_key, {}).get(agent.name, set()))
            real_off_days = max(0, active_days - worked_days)
            diagnostics.append(
                f"Semaine {week_key[1]} | {agent.name} | travailles={worked_days}/{max(0, expected_work_days - relaxed_off_days)} | OFF reels={real_off_days}/{expected_off_days + relaxed_off_days} | OFF planifies={planned_off_days} | OFF relaxes={relaxed_off_days}"
            )
    return diagnostics


def _compact_alerts(alerts: List[str]) -> List[str]:
    if not alerts:
        return []

    per_condition_cap = {
        "C1": 8,
        "C2": 8,
        "C3": 8,
        "C4": 6,
        "C5": 8,
        "C6": 6,
        "C7": 6,
        "C8": 10,
        "C9": 6,
        "C10": 6,
    }

    kept: List[str] = []
    kept_by_condition: Dict[str, int] = defaultdict(int)
    suppressed_by_condition: Dict[str, int] = defaultdict(int)

    for msg in alerts:
        m = re.search(r"\((C\d+)\)\s*$", str(msg))
        condition = m.group(1) if m else "OTHER"
        cap = per_condition_cap.get(condition, 6)
        if kept_by_condition[condition] < cap:
            kept.append(str(msg))
            kept_by_condition[condition] += 1
        else:
            suppressed_by_condition[condition] += 1

    for condition, count in sorted(suppressed_by_condition.items()):
        if count > 0:
            kept.append(f"{condition}: {count} alerte(s) supplementaire(s) masquee(s) pour limiter le bruit")

    return kept


def _bloc6_total_min_by_day_hour(demand_cells: List[DemandCell]) -> Dict[Tuple[int, int], int]:
    out: Dict[Tuple[int, int], int] = defaultdict(int)
    for cell in demand_cells:
        try:
            weekday = int(cell.day_of_week)
            minute = _value_to_minutes(cell.hour)
            mn = int(max(0, getattr(cell, "min_agents", 0) or 0))
        except Exception:
            continue
        out[(weekday, minute)] += mn
    return out


def _is_condition_enabled(flags: dict, key: str) -> bool:
    # Active uniquement si la valeur booleenne true est explicitement envoyee par le front.
    return flags.get(key) is True


def generate_schedule(
    agents: List[Agent],
    tasks: List[Task],
    config: PlanningConfigIn,
    demand_cells: List[DemandCell],
    extra_hours_per_agent: int = 0,
    attempt_seed: int = 0,
):
    generation_started = time.monotonic()
    timeout_sec = max(20, min(140, int(getattr(config, "generation_timeout_seconds", 90) or 90)))

    def _timeout_reached() -> bool:
        return (time.monotonic() - generation_started) >= timeout_sec

    bloc6_min_map = _bloc6_total_min_by_day_hour(demand_cells)

    plan_id = str(uuid.uuid4())
    base_agents = list(agents)
    reinforcement_agents = _build_reinforcement_agents(base_agents, tasks, count=4)
    all_agents = base_agents + reinforcement_agents

    dates = _month_days(config.year, config.month)
    working_days = {int(d) for d in config.working_days}
    task_names = [
        str(t.name).strip()
        for t in tasks
        if str(getattr(t, "name", "") or "").strip()
        and str(getattr(t, "name", "") or "").strip().upper() != "RATTRAPAGE"
    ]
    if not task_names:
        task_names = ["TRAVAIL"]
    off_days_per_week = max(1, min(3, int(getattr(config, "off_days_per_week", 2) or 2)))
    flags = config.planning_conditions or {}
    
    # Récupération stricte des flags C1..C10 (seulement les cases cochees cote front)
    c1_coverage_active = _is_condition_enabled(flags, "c1_coverage_active")
    c2_strict_daily_target = _is_condition_enabled(flags, "c2_strict_daily_target")
    c3_weekly_off = _is_condition_enabled(flags, "c3_weekly_off")
    c4_max_6h_with_break = _is_condition_enabled(flags, "c4_max_6h_with_break")
    c5_eight_hours_day = _is_condition_enabled(flags, "c5_eight_hours_day")
    c6_auto_reinforcement = _is_condition_enabled(flags, "c6_auto_reinforcement")
    c7_daily_etp = _is_condition_enabled(flags, "c7_daily_etp")
    c7_business_active = c2_strict_daily_target and c6_auto_reinforcement
    c8_bloc6_priority_staggered = _is_condition_enabled(flags, "c8_bloc6_priority_staggered")
    c9_emit_alerts = _is_condition_enabled(flags, "c9_emit_alerts")
    c10_sunday_three_agents = _is_condition_enabled(flags, "c10_sunday_three_agents_0800_1300")
    # C5 inclut la continuite de shift: on l'active automatiquement quand C5 est coche.
    # Le flag explicite c5_strict_continuity reste supporte pour compatibilite.
    c5_strict_continuity = c5_eight_hours_day or _is_condition_enabled(flags, "c5_strict_continuity")
    c5_target_avg_hours = float(getattr(config, "c5_target_avg_hours", 8.0) or 8.0)
    c5_target_tolerance_hours = float(getattr(config, "c5_target_tolerance_hours", 0.5) or 0.5)

    # C3 strict: 2 OFF fixes par semaine, independamment du parametre UI.
    if c3_weekly_off:
        off_days_per_week = 2

    emit_alerts = c9_emit_alerts

    special_sunday_dates = {
        d for d in dates
        if _is_special_sunday_full_block_day(
            d,
            config,
            c2_strict_daily_target,
            c5_eight_hours_day,
        )
    }
    c10_sunday_dates = {d for d in dates if _is_c10_forced_sunday(d, c10_sunday_three_agents)}
    forced_sunday_dates = special_sunday_dates | c10_sunday_dates

    exception_day = config.exception_day if config.exception_day and config.exception_day.required_agents > 0 else None
    lunch_slots = [
        (11 * 60, 12 * 60),
        (12 * 60, 13 * 60),
        (14 * 60, 15 * 60),
        (15 * 60, 16 * 60),
        (16 * 60, 17 * 60),
    ]
    
    # OFF applique aux agents de base. Les renforts servent a couvrir les manques.
    # C3 strict: exactement 2 OFF fixes/sem par agent.
    # On exclut uniquement les special_sunday_dates (pas les C10 sundays qui sont gerees
    # en interne par la fonction via la rotation des workers C10).
    off_map = _assign_off_days_to_all_agents(
        base_agents,
        dates,
        working_days,
        off_days_per_week,
        excluded_dates=special_sunday_dates,
        config=config,
        c10_sunday_dates=c10_sunday_dates,
        rotation_seed=attempt_seed,
    ) if c3_weekly_off else defaultdict(dict)

    week_active_days_count: Dict[Tuple[int, int], int] = defaultdict(int)
    week_dates_by_key: Dict[Tuple[int, int], List[date]] = defaultdict(list)
    for d in dates:
        if d in forced_sunday_dates:
            continue
        if d.weekday() in working_days:
            week_active_days_count[d.isocalendar()[:2]] += 1
            week_dates_by_key[d.isocalendar()[:2]].append(d)

    # Support C2 mensuel (OFF <= 9): nombre total de jours actifs du mois
    # pris en compte pour le calcul des OFF reels.
    month_active_dates_for_c2 = sorted(
        {
            d
            for d in dates
            if (
                d.weekday() in working_days
                or d in c10_sunday_dates
                or (exception_day is not None and d.weekday() == int(exception_day.day_of_week))
            )
        }
    )
    month_active_weeks_for_c2 = {
        d.isocalendar()[:2]
        for d in month_active_dates_for_c2
    }
    c2_monthly_off_cap = 10 if len(month_active_weeks_for_c2) >= 5 else 9
    month_min_work_days_for_c2 = max(0, len(month_active_dates_for_c2) - c2_monthly_off_cap)

    alerts: List[str] = []

    # Validation C3: verifier la faisabilite sans bloquer les semaines partielles
    if c3_weekly_off:
        for week_key, week_dates in week_dates_by_key.items():
            unique_dates = sorted(set(d for d in week_dates if d not in forced_sunday_dates))
            working_weekdays_this_week = {d.weekday() for d in unique_dates}
            active_days = len(working_weekdays_this_week)
            expected_off_days_this_week = min(off_days_per_week, max(0, active_days - 1)) if active_days > 0 else 0

            if active_days < off_days_per_week:
                alerts.append(
                    f"Semaine {week_key[0]}-{week_key[1]}: C3 partiellement relachee "
                    f"({active_days} jours travailles pour {off_days_per_week} OFF configures)"
                )
            
            # Compte les agents OFF par jour
            agents_off_by_weekday = defaultdict(int)
            for agent in base_agents:
                off_days_set = off_map.get(week_key, {}).get(agent.name, set())
                if len(off_days_set) != expected_off_days_this_week and active_days >= 3:
                    alerts.append(
                        f"Semaine {week_key[0]}-{week_key[1]}: C3 alerte "
                        f"({agent.name}: {len(off_days_set)} OFF assignes, attendu {expected_off_days_this_week})"
                    )
                for wd in off_days_set:
                    agents_off_by_weekday[wd] += 1
            
            # Alerte si un jour a trop d'agents OFF (impossible à couvrir)
            for weekday in working_weekdays_this_week:
                agents_working_today = len(base_agents) - agents_off_by_weekday.get(weekday, 0)
                if agents_working_today <= 0:
                    alerts.append(
                        f"C3 alerte semaine {week_key[0]}-{week_key[1]}: "
                        f"jour {['Lun', 'Mar', 'Mer', 'Jeu', 'Ven', 'Sam', 'Dim'][weekday]} "
                        f"a TOUS les agents OFF - demande impossible!"
                    )

    schedule: List[dict] = []
    worked_hours: Dict[str, float] = defaultdict(float)
    worked_days_by_week: Dict[Tuple[int, int], Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    warned_partial_weeks: Set[Tuple[int, int]] = set()
    worked_days_count: Dict[str, int] = defaultdict(int)
    strict_violations: List[str] = []
    c3_relaxed_off_days_by_week: Dict[Tuple[int, int], Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    base_agent_names = {a.name for a in base_agents}

    for current_day in dates:
        if _timeout_reached():
            raise ValueError(f"Generation interrompue: delai depasse ({timeout_sec}s)")

        weekday = current_day.weekday()
        is_exception_day = bool(exception_day and weekday == exception_day.day_of_week)
        is_c10_sunday = current_day in c10_sunday_dates
        if weekday not in working_days and not is_exception_day and not is_c10_sunday:
            continue

        if is_c10_sunday:
            start_m = 8 * 60
            end_m = 13 * 60
            day_agent_limit = 3
        elif is_exception_day:
            start_m = _value_to_minutes(exception_day.start)
            end_m = _value_to_minutes(exception_day.end)
            day_agent_limit = int(max(0, exception_day.required_agents or 0))
        else:
            start_m, end_m = _day_window_for_weekday(config, weekday)
            day_agent_limit = None

        if end_m <= start_m:
            continue

        week_key = current_day.isocalendar()[:2]
        is_special_sunday = current_day in forced_sunday_dates
        
        minute_slots = list(range(start_m, end_m, 60))
        if not minute_slots:
            continue

        # Calcul des besoins du jour avec separation C2/C7.
        if is_c10_sunday:
            requirements = {
                "required_agents": 3,
                "required_hours": 15,
                "mode": "C10",
            }
        else:
            requirements = _calculate_daily_requirements(
                config=config,
                current_day=current_day,
                available_agents=max(1, len(base_agents)),
                slot_count=len(minute_slots),
                c2_active=c2_strict_daily_target,
                c7_active=c7_daily_etp,
            )
        required_agents = requirements["required_agents"]
        required_hours = requirements["required_hours"]
        
        # C3: for partial weeks at month boundary, force at least 1 work day
        # (prevent total exclusion when week has <= off_days_per_week days)
        week_dates_this_week = week_dates_by_key.get(week_key, [])
        active_days_in_week = len([d for d in week_dates_this_week if d.month == current_day.month])
        if active_days_in_week <= off_days_per_week and active_days_in_week > 0:
            # Partial week with few days: ensure at least 1 day must be worked
            expected_work_days_this_week = 1
        else:
            expected_work_days_this_week = _expected_weekly_work_days(
                week_active_days_count.get(week_key, 0),
                off_days_per_week,
            )

        # C2/C3: identifier les agents normaux a "rappeler" au travail quand ils
        # depassent (ou vont depasser) les limites OFF hebdo/mensuelles.
        forced_return_base_names: Set[str] = set()
        if c3_weekly_off:
            week_dates_for_key = sorted(set(week_dates_by_key.get(week_key, [])))
            elapsed_week_days = sum(1 for d in week_dates_for_key if d <= current_day)
            elapsed_month_days = sum(1 for d in month_active_dates_for_c2 if d <= current_day)
            remaining_month_days_incl_today = sum(1 for d in month_active_dates_for_c2 if d >= current_day)

            for base_agent in base_agents:
                ag_name = str(base_agent.name)
                is_off_today = weekday in off_map.get(week_key, {}).get(ag_name, set())
                if not is_off_today:
                    continue

                worked_week = _worked_days_in_week(worked_days_by_week, week_key, ag_name)
                real_off_week_so_far = max(0, elapsed_week_days - worked_week)
                weekly_over = real_off_week_so_far > off_days_per_week
                weekly_must = _must_work_today(
                    worked_days_by_week,
                    week_key,
                    week_dates_for_key,
                    current_day,
                    ag_name,
                    expected_work_days_this_week,
                )

                worked_month = int(worked_days_count.get(ag_name, 0))
                real_off_month_so_far = max(0, elapsed_month_days - worked_month)
                monthly_over = real_off_month_so_far > c2_monthly_off_cap
                monthly_must = (worked_month + max(0, remaining_month_days_incl_today - 1)) < month_min_work_days_for_c2

                if weekly_over or weekly_must or monthly_over or monthly_must:
                    forced_return_base_names.add(ag_name)

        # Calcul de la capacité max par agent (C5) - avant appel renfort pour eviter surestimation
        day_requires_lunch_break = _requires_lunch_break_for_day(
            current_day,
            start_m,
            end_m,
            config,
        )
        pause_buffer = 1 if (c4_max_6h_with_break and day_requires_lunch_break) else 0
        base_daily_cap = max(1, len(minute_slots) - pause_buffer)
        base_work_max_per_agent = min(8, base_daily_cap) if c5_eight_hours_day else base_daily_cap
        # C7: extension +1/+2h geree uniquement en phase de rattrapage C2.
        c7_extra = 0
        work_max_per_agent = min(10, base_work_max_per_agent + c7_extra)
        work_max_per_agent = max(1, min(work_max_per_agent, base_daily_cap))
        c7_repair_cap_per_agent = work_max_per_agent
        if c7_business_active:
            # Retry progressif: +1h a la 1ere tentative, puis jusqu'a +2h.
            c7_retry_extra = min(2, max(1, int(attempt_seed) + 1))
            c7_repair_cap_per_agent = min(10, work_max_per_agent + c7_retry_extra)

        base_available_agents = [
            a for a in base_agents
            if weekday not in off_map.get(week_key, {}).get(a.name, set())
        ]

        if is_c10_sunday:
            available_agents = sorted(
                base_available_agents,
                key=lambda agent: (worked_hours.get(agent.name, 0.0), agent.name),
            )[:3]
            if len(available_agents) < 3 and c6_auto_reinforcement:
                missing_agents = 3 - len(available_agents)
                reinforcement_candidates = sorted(
                    reinforcement_agents,
                    key=lambda agent: (worked_hours.get(agent.name, 0.0), agent.name),
                )
                available_agents.extend(reinforcement_candidates[:missing_agents])
            if len(available_agents) < 3:
                raise ValueError(
                    f"{current_day.isoformat()}: C10 impossible (3 agents requis sur dimanche 08h-13h, disponibles {len(available_agents)})"
                )

        # Sélection des agents disponibles avec gestion intelligente des renforts (C6)
        elif c6_auto_reinforcement:
            available_agents = _get_available_agents_with_renfort(
                all_agents, base_agents, reinforcement_agents,
                weekday, week_key, off_map, required_agents, worked_hours, worked_days_count, required_hours,
                c2_active=c2_strict_daily_target,
                c7_active=c7_business_active,
                max_hours_per_agent=work_max_per_agent,
            )
        else:
            # Sans renfort, seulement les agents de base disponibles
            available_agents = list(base_available_agents)

        # C2/C3: reinjecter les agents OFF excedentaires dans le pool du jour.
        if forced_return_base_names:
            reinjected = {
                str(a.name)
                for a in available_agents
                if str(a.name) in forced_return_base_names
            }
            for base_agent in base_agents:
                ag_name = str(base_agent.name)
                if ag_name in forced_return_base_names and ag_name not in reinjected:
                    available_agents.append(base_agent)
                    reinjected.add(ag_name)

        # C3 strict: aucun levee d'OFF pour compenser C2.

        if day_agent_limit is not None and day_agent_limit > 0:
            available_agents = available_agents[:day_agent_limit]

        # Initialise must_work_agents pour que le bloc ancrage y ait acces meme si c3 est off.
        must_work_agents: List[Agent] = []

        if c3_weekly_off and not is_special_sunday:
            prioritized_agents: List[Agent] = []
            must_work_agents = []
            for agent in available_agents:
                if agent.name not in base_agent_names:
                    prioritized_agents.append(agent)
                    continue

                worked_days = _worked_days_in_week(worked_days_by_week, week_key, agent.name)
                if worked_days >= expected_work_days_this_week:
                    # C3 strict: quota atteint.
                    # En mode C7 (objectif journalier strict), conserver ces agents en option
                    # pour rattraper la cible quand la capacite des agents "must work" ne suffit pas.
                    if c7_business_active and required_hours > 0:
                        prioritized_agents.append(agent)
                    continue

                must_work_agents.append(agent)

            available_agents = must_work_agents + prioritized_agents

        sunday_full_block_mode = is_special_sunday
        if sunday_full_block_mode:
            target_agents_for_day = max(1, min(len(available_agents), required_agents))
            selected_agents = available_agents[:target_agents_for_day]
            selected_agent_names = {agent.name for agent in selected_agents}
            available_agents = selected_agents
            must_work_agents = [agent for agent in must_work_agents if agent.name in selected_agent_names]
            
        if not available_agents:
            # Evite les jours perdus: si la cible du jour est > 0, relacher C3 localement
            # et mobiliser uniquement des agents normaux (jamais les renforts).
            if required_hours > 0 and not is_c10_sunday:
                emergency_base_agents = sorted(
                    base_agents,
                    key=lambda agent: (
                        _worked_days_in_week(worked_days_by_week, week_key, agent.name),
                        worked_hours.get(agent.name, 0.0),
                        agent.name,
                    ),
                )
                if emergency_base_agents:
                    available_agents = emergency_base_agents
                    alerts.append(
                        f"{current_day.isoformat()}: C3 partiellement relachee (agents normaux uniquement) pour eviter jour perdu"
                    )

        if not available_agents:
            alerts.append(f"{current_day.isoformat()}: aucun agent disponible ({'C10' if is_c10_sunday else 'C6'})")
            continue

        # Capacite totale / cible effective du jour.
        total_capacity = len(available_agents) * c7_repair_cap_per_agent
        effective_target_hours = min(required_hours, total_capacity)
        hours_to_assign = effective_target_hours
        coverage_start = max(start_m, 8 * 60)
        coverage_end = min(end_m, 20 * 60)
        coverage_slots = list(range(coverage_start, coverage_end, 60))
        
        # C10/C3 Sunday strict: garder exactement 3 agents x 5h (08h-13h), sans extension.
        # Donc on n'applique pas ici le gonflage via minima Bloc6.
        if c5_eight_hours_day and not is_c10_sunday:
            bloc6_min_for_day = sum(
                int(bloc6_min_map.get((weekday, slot), 0))
                for slot in minute_slots
            )
            # S'assurer que hours_to_assign respecte les minima du Bloc 6
            hours_to_assign = max(hours_to_assign, bloc6_min_for_day)
            if hours_to_assign > total_capacity:
                # Capacity insuffisante, impossible de respecter les minima
                if emit_alerts:
                    alerts.append(
                        f"{current_day.isoformat()}: C5 impossible - min Bloc6 {bloc6_min_for_day}h > capacite {total_capacity}h"
                    )
                hours_to_assign = total_capacity  # Assigner autant qu'on peut
        
        # Prefer assignments up to the current per-agent cap (C7.3 can raise it to 9/10h).
        preferred_daily_hours = work_max_per_agent

        # C2: accepte un ecart maximum de 10% entre la cible et la capacite/realisation du jour.
        c2_margin_hours = _daily_target_margin_hours(required_hours)
        minimum_acceptable_hours = max(0, required_hours - c2_margin_hours)
        if c2_strict_daily_target and total_capacity < minimum_acceptable_hours:
            selected_renfort_count = sum(1 for agent in available_agents if _is_reinforcement_agent(agent))
            # Correction inline: capacite physiquement insuffisante, retry ne peut pas aider.
            # On emet une alerte et on continue en best-effort (pas de raise - evite 400).
            c2_alert = (
                f"{current_day.isoformat()}: C2 Bloc 5: cible {required_hours}h"
                f", capacite {total_capacity}h"
                f", minimum acceptable {minimum_acceptable_hours}h"
                f", marge 10% = {c2_margin_hours}h"
            )
            if c6_auto_reinforcement:
                c2_alert += (
                    f". Contexte: base dispo {len(base_available_agents)}"
                    f", renforts utilises {selected_renfort_count}/{len(reinforcement_agents)}"
                    f", max {work_max_per_agent}h/agent"
                )
                if selected_renfort_count >= len(reinforcement_agents) and reinforcement_agents:
                    c2_alert += ", tous les renforts C6 sont deja mobilises"
            alerts.append(c2_alert)
            hours_to_assign = total_capacity  # best-effort: utilise toute la capacite disponible

        # C1 prioritaire: garantir un budget minimal pour couvrir chaque creneau 08h-20h actif.
        if c1_coverage_active and coverage_slots:
            if total_capacity < len(coverage_slots):
                if emit_alerts:
                    alerts.append(
                        f"{current_day.isoformat()}: C1 impossible - capacite {total_capacity}h < creneaux a couvrir {len(coverage_slots)}h (C1)"
                    )
            else:
                hours_to_assign = max(hours_to_assign, len(coverage_slots))

        # Ordre des créneaux (C9): utilise Total min agents du Bloc 6 par heure
        ordered_minute_slots = list(minute_slots)
        slot_agent_count_map: Dict[int, int] = {}  # minute_slot -> min agents requis par Bloc6
        for slot in minute_slots:
            slot_agent_count_map[slot] = int(bloc6_min_map.get((weekday, slot), 0))
        
        if c8_bloc6_priority_staggered and minute_slots:
            # Trier par nombre min d'agents décroissant (heures de forte demande d'abord)
            ordered_minute_slots = sorted(
                minute_slots,
                key=lambda s: (slot_agent_count_map.get(s, 0), -s),
                reverse=True
            )

        day_rows: List[dict] = []
        used_slot_agent: Set[Tuple[int, str]] = set()
        assigned_by_agent: Dict[str, int] = defaultdict(int)
        next_agent_index = 0
        next_task_index = 0
        assigned = 0
        
        # C8: démarrages décalés (8h/9h/10h) et aléatoires entre agents.
        agent_start_times: Dict[str, int] = {}  # agent_name -> start minute
        available_start_hours = [8, 9, 10]
        if c8_bloc6_priority_staggered:
            shuffled_agents = list(available_agents)
            random.shuffle(shuffled_agents)
            for idx, agent in enumerate(shuffled_agents):
                # Les renforts doivent demarrer a 08:00 (pas 06:00 ni demarrage decale).
                if _is_reinforcement_agent(agent):
                    start_hour = 8
                else:
                    start_hour = available_start_hours[idx % len(available_start_hours)]
                agent_start_times[agent.name] = start_hour * 60
        else:
            for agent in available_agents:
                agent_start_times[agent.name] = 8 * 60

        def _add_assignment(
            minute_slot: int,
            ignore_start_time: bool = False,
            preferred_agent: Agent | None = None,
            max_hours_override: int | None = None,
            normal_agents_only: bool = False,
            bypass_c5_opening_guard: bool = False,
        ) -> bool:
            nonlocal next_agent_index, next_task_index
            if not available_agents:
                return False

            cap_limit = int(max_hours_override) if max_hours_override is not None else int(work_max_per_agent)

            candidate_agents: List[Agent]
            if preferred_agent is not None:
                candidate_agents = [preferred_agent]
            else:
                start_index = next_agent_index % len(available_agents)
                rotated_agents = available_agents[start_index:] + available_agents[:start_index]
                candidate_agents = sorted(
                    rotated_agents,
                    key=lambda agent: (
                        0 if not _is_reinforcement_agent(agent) else 1,
                        0 if (c7_business_active and assigned_by_agent[agent.name] == 0) else 1,
                        worked_days_count.get(agent.name, 0) if c7_business_active else 0,
                        0 if 0 < assigned_by_agent[agent.name] < 4 else 1,
                        0 if assigned_by_agent[agent.name] < preferred_daily_hours else 1,
                        0 if _has_agent_worked_today(day_rows, agent.name) else 1,
                        assigned_by_agent[agent.name],
                        worked_hours.get(agent.name, 0.0),
                    ),
                )
                next_agent_index += 1

            if normal_agents_only:
                candidate_agents = [
                    agent for agent in candidate_agents
                    if agent.name in base_agent_names
                ]
                if not candidate_agents:
                    return False

            for agent in candidate_agents:
                consecutive_cap = 9 if (c7_business_active and c4_max_6h_with_break and day_requires_lunch_break) else 6
                
                key = (minute_slot, agent.name)
                if key in used_slot_agent:
                    continue

                # Priorite stricte: un renfort ne doit pas "ouvrir" sa journee
                # tant qu'un agent normal disponible peut prendre ce creneau.
                if _is_reinforcement_agent(agent) and assigned_by_agent[agent.name] == 0:
                    base_can_start_now = any(
                        (not _is_reinforcement_agent(base_agent))
                        and assigned_by_agent[base_agent.name] == 0
                        and (minute_slot, base_agent.name) not in used_slot_agent
                        and (
                            ignore_start_time
                            or minute_slot >= agent_start_times.get(base_agent.name, 8 * 60)
                        )
                        and _can_assign(
                            base_agent,
                            minute_slot,
                            day_rows,
                            worked_hours,
                            minute_slots,
                            enforce_continuity=c5_strict_continuity,
                            max_consecutive=consecutive_cap,
                        )
                        for base_agent in available_agents
                    )
                    if base_can_start_now:
                        continue

                # C7: plafond strict 10 jours/mois par renfort.
                # Si le renfort n'a pas encore travaille aujourd'hui et a deja atteint le cap,
                # on le saute definitivement pour ce creneau.
                if c7_business_active and _is_reinforcement_agent(agent) and not _has_agent_worked_today(day_rows, agent.name):
                    if worked_days_count.get(agent.name, 0) >= 10:
                        continue

                # C8: respecte l'heure de demarrage uniquement avant la 1ere affectation.
                # Une fois demarre, on laisse C5 (continuite) guider l'extension du shift.
                if (
                    not ignore_start_time
                    and assigned_by_agent[agent.name] == 0
                    and minute_slot < agent_start_times.get(agent.name, 8 * 60)
                ):
                    continue
                    
                # Vérifie la capacité de l'agent
                capacity = _calculate_agent_capacity(agent, day_rows, minute_slots)
                if not capacity["can_work"] or assigned_by_agent[agent.name] >= cap_limit:
                    continue

                # C5 hard: eviter d'ouvrir un nouveau shift tant qu'un shift deja ouvert est <4h.
                # Exception: ancrage C3 (preferred_agent) doit toujours reussir.
                if (
                    c5_eight_hours_day
                    and assigned_by_agent[agent.name] == 0
                    and preferred_agent is None
                    and not bypass_c5_opening_guard
                ):
                    pending_under_min = any(
                        0 < assigned_by_agent.get(a.name, 0) < 4
                        for a in available_agents
                    )
                    if pending_under_min:
                        continue
                    
                # Vérifie les contraintes de continuité
                if not _can_assign(
                    agent,
                    minute_slot,
                    day_rows,
                    worked_hours,
                    minute_slots,
                    enforce_continuity=c5_strict_continuity,
                    max_consecutive=consecutive_cap,
                ):
                    continue
                
                task_name = task_names[next_task_index % len(task_names)]
                next_task_index += 1
                
                day_rows.append({
                    "plan_id": plan_id,
                    "date": current_day.isoformat(),
                    "hour": minute_slot,
                    "agent_name": agent.name,
                    "task_name": task_name,
                    "slot_type": "work",
                })
                used_slot_agent.add(key)
                assigned_by_agent[agent.name] += 1
                worked_hours[agent.name] += 1.0
                return True
            return False

        def _inject_over_off_agents_for_c2(
            cap_limit: int,
            assigned_now: int,
            target_hours: int,
        ) -> int:
            """Rappelle les agents OFF surcharges (semaine/mois) pour rattraper C2."""
            if not (c2_strict_daily_target and c3_weekly_off):
                return assigned_now
            if assigned_now >= target_hours:
                return assigned_now

            week_dates = sorted(set(week_dates_by_key.get(week_key, [])))
            elapsed_week_days = sum(1 for d in week_dates if d <= current_day)
            elapsed_month_days = sum(1 for d in month_active_dates_for_c2 if d <= current_day)
            remaining_month_days_incl_today = sum(1 for d in month_active_dates_for_c2 if d >= current_day)

            candidates: List[Agent] = []
            for agent in base_agents:
                agent_name = str(agent.name)
                # On injecte uniquement les agents OFF aujourd'hui.
                if weekday not in off_map.get(week_key, {}).get(agent_name, set()):
                    continue
                if _has_agent_worked_today(day_rows, agent_name):
                    continue

                worked_week = _worked_days_in_week(worked_days_by_week, week_key, agent_name)
                # OFF reels deja accumules dans la semaine en cours.
                real_off_week_so_far = max(0, elapsed_week_days - worked_week)
                weekly_over = real_off_week_so_far > off_days_per_week
                weekly_must = _must_work_today(
                    worked_days_by_week,
                    week_key,
                    week_dates,
                    current_day,
                    agent_name,
                    expected_work_days_this_week,
                )

                worked_month = int(worked_days_count.get(agent_name, 0))
                real_off_month_so_far = max(0, elapsed_month_days - worked_month)
                monthly_over = real_off_month_so_far > 9
                # S'il ne peut plus atteindre le minimum de jours travailles mensuels sans aujourd'hui,
                # on le force a revenir travailler.
                monthly_must = (worked_month + max(0, remaining_month_days_incl_today - 1)) < month_min_work_days_for_c2

                if weekly_over or weekly_must or monthly_over or monthly_must:
                    candidates.append(agent)

            if not candidates:
                return assigned_now

            candidates = sorted(
                candidates,
                key=lambda a: (
                    worked_days_count.get(a.name, 0),
                    worked_hours.get(a.name, 0.0),
                    a.name,
                ),
            )

            recovery_slots = list(dict.fromkeys(ordered_minute_slots + minute_slots))
            if not recovery_slots:
                return assigned_now

            # Passes de rattrapage: on continue tant qu'on progresse vers la cible.
            for _ in range(ITERATION_LIMIT):
                progressed = False
                for agent in candidates:
                    if assigned_now >= target_hours:
                        return assigned_now
                    for minute_slot in recovery_slots:
                        if _add_assignment(
                            minute_slot,
                            preferred_agent=agent,
                            max_hours_override=cap_limit,
                            normal_agents_only=True,
                        ):
                            assigned_now += 1
                            progressed = True
                            break
                if not progressed:
                    break

            return assigned_now

        if sunday_full_block_mode and effective_target_hours == len(available_agents) * len(minute_slots):
            for agent in available_agents:
                for minute_slot in minute_slots:
                    task_name = task_names[next_task_index % len(task_names)]
                    next_task_index += 1
                    day_rows.append({
                        "plan_id": plan_id,
                        "date": current_day.isoformat(),
                        "hour": minute_slot,
                        "agent_name": agent.name,
                        "task_name": task_name,
                        "slot_type": "work",
                    })
                    used_slot_agent.add((minute_slot, agent.name))
                    assigned_by_agent[agent.name] += 1
                    worked_hours[agent.name] += 1.0
                    assigned += 1

        if c3_weekly_off and not is_special_sunday:
            anchor_slots = list(dict.fromkeys(([8 * 60] if (8 * 60) in minute_slots else []) + ordered_minute_slots + minute_slots))
            # Ancrage uniquement pour les agents qui DOIVENT travailler aujourd'hui.
            # Les agents optionnels seront pris en charge par la boucle d'assignation generale.
            for agent in must_work_agents:
                if agent.name not in base_agent_names:
                    continue
                if _has_agent_worked_today(day_rows, agent.name):
                    continue

                placed_anchor = False
                for minute_slot in anchor_slots:
                    if _add_assignment(minute_slot, preferred_agent=agent):
                        assigned += 1
                        placed_anchor = True
                        break

                if not placed_anchor:
                    raise ValueError(
                        f"{current_day.isoformat()}: C3 impossible ({agent.name} sans affectation sur jour non-OFF)"
                    )

        # C7: reutiliser les "jours perdus" en faisant tourner les agents sous-utilises
        # (priorite aux agents avec le moins de jours travailles dans le mois).
        if c7_business_active and not is_special_sunday and not is_c10_sunday and hours_to_assign > assigned:
            c7_anchor_slots = list(dict.fromkeys(([8 * 60] if (8 * 60) in minute_slots else []) + ordered_minute_slots + minute_slots))
            c7_candidates = sorted(
                [agent for agent in available_agents if agent.name in base_agent_names],
                key=lambda agent: (
                    worked_days_count.get(agent.name, 0),
                    worked_hours.get(agent.name, 0.0),
                    agent.name,
                ),
            )

            # Avec C5 actif, eviter d'ouvrir plus de shifts que ce que la cible peut absorber a 4h mini.
            c7_anchor_limit = len(c7_candidates)
            if c5_eight_hours_day:
                c7_anchor_limit = max(0, hours_to_assign // 4)

            c7_anchored = 0
            for agent in c7_candidates:
                if assigned >= hours_to_assign:
                    break
                if c7_anchored >= c7_anchor_limit:
                    break
                if _has_agent_worked_today(day_rows, agent.name):
                    continue

                placed_c7_anchor = False
                for minute_slot in c7_anchor_slots:
                    if _add_assignment(minute_slot, preferred_agent=agent):
                        assigned += 1
                        c7_anchored += 1
                        placed_c7_anchor = True
                        break

                if not placed_c7_anchor:
                    continue

        # C8 uniquement: priorite 08h avant les demarrages decales.
        slot_8h = 8 * 60
        if c8_bloc6_priority_staggered and slot_8h in minute_slots:
            min_at_8h = int(slot_agent_count_map.get(slot_8h, 0))
            guard_8h = 0
            while min_at_8h > 0:
                if _timeout_reached():
                    break
                current_at_8h = sum(
                    1
                    for row in day_rows
                    if row.get("slot_type") == "work" and int(row.get("hour", -1)) == slot_8h
                )
                if current_at_8h >= min_at_8h:
                    break
                if assigned >= hours_to_assign:
                    break
                if guard_8h >= ITERATION_LIMIT:
                    break
                if _add_assignment(slot_8h, ignore_start_time=True):
                    assigned += 1
                else:
                    guard_8h += 1

        # Assignation prioritaire sur la plage active (C1: 8h-20h avec C8: starts décalés)
        if c1_coverage_active:
            coverage_start = max(start_m, 8 * 60)
            coverage_end = min(end_m, 20 * 60)
            
            # Assigner par agent avec respect de son heure de début (C8)
            for agent in available_agents:
                agent_start = agent_start_times.get(agent.name, 8 * 60)
                agent_coverage_start = max(coverage_start, agent_start)
                
                for minute_slot in range(agent_coverage_start, coverage_end, 60):
                    if assigned >= hours_to_assign:
                        break
                    if (minute_slot, agent.name) not in used_slot_agent:
                        if _add_assignment(minute_slot):
                            assigned += 1

        # C5: Forcer STRICTEMENT les minima du Bloc 6 par créneau (pas de négociation)
        # C10/C3 Sunday: exactement 3 agents x 5h, le Bloc6 minimum ne s'applique pas.
        if c5_eight_hours_day and not is_c10_sunday:
            for minute_slot in ordered_minute_slots:
                required_min_agents = int(slot_agent_count_map.get(minute_slot, 0))
                if required_min_agents <= 0:
                    continue

                # Compter les agents actuels au créneau
                current_agents_at_slot = sum(
                    1
                    for row in day_rows
                    if row.get("slot_type") == "work" and int(row.get("hour", -1)) == minute_slot
                )
                
                # Ajouter des agents jusqu'à atteindre le minimum requis
                needed = required_min_agents - current_agents_at_slot
                if needed <= 0:
                    continue
                
                # Trouver les agents non encore assignés à ce créneau
                agents_at_slot = {
                    row.get("agent_name")
                    for row in day_rows
                    if row.get("slot_type") == "work" and int(row.get("hour", -1)) == minute_slot
                }
                available_for_slot = [
                    agent for agent in available_agents
                    if agent.name not in agents_at_slot
                ]
                available_for_slot = sorted(
                    available_for_slot,
                    key=lambda agent: (
                        0 if not _is_reinforcement_agent(agent) else 1,
                        assigned_by_agent.get(agent.name, 0),
                        worked_hours.get(agent.name, 0.0),
                        agent.name,
                    ),
                )
                
                # Ajouter les agents nécessaires (en priorité ceux qui travaillent déjà ce jour)
                added = 0
                for agent in available_for_slot:
                    if added >= needed:
                        break

                    # Priorite stricte en mode C5: un renfort ne demarre pas
                    # tant qu'un agent normal peut encore etre demarre sur ce creneau.
                    if _is_reinforcement_agent(agent) and assigned_by_agent.get(agent.name, 0) == 0:
                        base_can_start_now = any(
                            (not _is_reinforcement_agent(base_agent))
                            and assigned_by_agent.get(base_agent.name, 0) == 0
                            and base_agent.name not in agents_at_slot
                            for base_agent in available_for_slot
                        )
                        if base_can_start_now:
                            continue

                    # C7: plafond strict 10 jours/mois par renfort (bloc C5).
                    if c7_business_active and _is_reinforcement_agent(agent) and not _has_agent_worked_today(day_rows, agent.name):
                        if worked_days_count.get(agent.name, 0) >= 10:
                            continue

                    # Pour C5, on force l'assignation même si ça dépasse 8h
                    # (on appliquera les limites à posteriori)
                    day_rows.append({
                        "plan_id": plan_id,
                        "date": current_day.isoformat(),
                        "hour": minute_slot,
                        "agent_name": agent.name,
                        "task_name": _pick_reassignment_task_name(day_rows, minute_slot, task_names[0] if task_names else "TRAVAIL"),
                        "slot_type": "work",
                    })
                    worked_hours[agent.name] = worked_hours.get(agent.name, 0.0) + 1.0
                    assigned_by_agent[agent.name] = assigned_by_agent.get(agent.name, 0) + 1
                    used_slot_agent.add((minute_slot, agent.name))
                    added += 1
                
                if emit_alerts and added < needed:
                    alerts.append(
                        f"{current_day.isoformat()} {int(minute_slot/60):02d}h: min Bloc6 {required_min_agents}, affectes {current_agents_at_slot + added}, manque {needed - added} agents (C5)"
                    )

        # C8: imposer le minimum d'agents Bloc6 par heure (mode doux, sait échouer).
        elif c8_bloc6_priority_staggered:
            for minute_slot in ordered_minute_slots:
                required_min_agents = int(slot_agent_count_map.get(minute_slot, 0))
                if required_min_agents <= 0:
                    continue

                guard = 0
                while True:
                    if _timeout_reached():
                        break
                    current_agents_at_slot = sum(
                        1
                        for row in day_rows
                        if row.get("slot_type") == "work" and int(row.get("hour", -1)) == minute_slot
                    )
                    if current_agents_at_slot >= required_min_agents:
                        break
                    if assigned >= hours_to_assign:
                        break
                    if guard >= ITERATION_LIMIT:
                        break

                    if _add_assignment(minute_slot):
                        assigned += 1
                    else:
                        guard += 1

                if emit_alerts:
                    current_agents_at_slot = sum(
                        1
                        for row in day_rows
                        if row.get("slot_type") == "work" and int(row.get("hour", -1)) == minute_slot
                    )
                    if current_agents_at_slot < required_min_agents:
                        alerts.append(
                            f"{current_day.isoformat()} {int(minute_slot/60):02d}h: min Bloc6 {required_min_agents}, affectes {current_agents_at_slot} (C8)"
                        )

        # C1: verifier la couverture continue 08h-20h.
        if c1_coverage_active and emit_alerts:
            coverage_start = max(start_m, 8 * 60)
            coverage_end = min(end_m, 20 * 60)
            uncovered_slots = []
            for minute_slot in range(coverage_start, coverage_end, 60):
                covered = any(
                    row.get("slot_type") == "work" and int(row.get("hour", -1)) == minute_slot
                    for row in day_rows
                )
                if not covered:
                    uncovered_slots.append(minute_slot)
            if uncovered_slots:
                alerts.append(
                    f"{current_day.isoformat()}: {len(uncovered_slots)} creneau(x) non couvert(s) entre 08h et 20h (C1)"
                )

        # Assignation sur les autres créneaux
        slot_idx = 0
        no_progress_cycles = 0
        max_no_progress_cycles = ITERATION_LIMIT
        while assigned < hours_to_assign and ordered_minute_slots:
            if _timeout_reached():
                if emit_alerts:
                    alerts.append(f"{current_day.isoformat()}: arret securise de la generation (delai depasse) (C9)")
                break
            minute_slot = ordered_minute_slots[slot_idx % len(ordered_minute_slots)]
            slot_idx += 1
            if _add_assignment(minute_slot):
                assigned += 1
                no_progress_cycles = 0
            else:
                no_progress_cycles += 1
                if no_progress_cycles >= max_no_progress_cycles:
                    if emit_alerts:
                        alerts.append(
                            f"{current_day.isoformat()}: arret securise de la generation (plus d'affectation possible sur les creneaux restants) (C9)"
                        )
                    break

        # C10/C3 Sunday strict: bloc deja impose a 08h-13h, ne pas re-normaliser ici.
        if c5_eight_hours_day and not is_c10_sunday:
            day_rows = _normalize_continuous_work_blocks(day_rows, minute_slots, timeout_guard=_timeout_reached)

        # Application des pauses intelligentes (C4)
        if c4_max_6h_with_break and day_requires_lunch_break:
            max_lunch_breaks_cfg = 5
            day_rows, day_breaks, removed_slots = _apply_lunch_breaks_intelligent(
                day_rows,
                lunch_slots,
                worked_hours,
                max_consecutive=6,
                max_simultaneous_breaks=max_lunch_breaks_cfg,
                timeout_guard=_timeout_reached,
            )
            
            # Réaffectation des heures supprimées par les pauses
            for hour, original_agent in removed_slots:
                for agent in available_agents:
                    if agent.name != original_agent and _can_assign(
                        agent,
                        hour,
                        day_rows,
                        worked_hours,
                        minute_slots,
                        enforce_continuity=c5_strict_continuity,
                    ):
                        day_rows.append({
                            "plan_id": plan_id,
                            "date": current_day.isoformat(),
                            "hour": hour,
                            "agent_name": agent.name,
                            "task_name": _pick_reassignment_task_name(day_rows, hour, task_names[0] if task_names else "TRAVAIL"),
                            "slot_type": "work",
                        })
                        worked_hours[agent.name] += 1.0
                        assigned_by_agent[agent.name] += 1
                        used_slot_agent.add((hour, agent.name))
                        assigned += 1
                        break

            day_rows = _cleanup_invalid_breaks(
                day_rows,
                lunch_slots,
                max_lunch_breaks_cfg,
            )
            day_rows = _repair_breaks_after_reassignment(
                day_rows,
                minute_slots,
                lunch_slots,
                max_lunch_breaks_cfg,
                max_retries=12,
            )

        # C2 strict: reconciliation avant finalisation du jour, pas seulement alerte apres coup.
        if c2_strict_daily_target and effective_target_hours > 0:
            assigned = sum(1 for row in day_rows if row.get("slot_type") == "work")
            repair_slots = list(dict.fromkeys(ordered_minute_slots + minute_slots))
            no_progress_repair = 0
            max_repair_cycles = ITERATION_LIMIT
            repair_index = 0
            repair_cap = c7_repair_cap_per_agent
            while assigned < effective_target_hours and repair_slots:
                if _timeout_reached():
                    break
                minute_slot = repair_slots[repair_index % len(repair_slots)]
                repair_index += 1
                if _add_assignment(
                    minute_slot,
                    max_hours_override=repair_cap,
                    normal_agents_only=True,
                    bypass_c5_opening_guard=True,
                ):
                    assigned += 1
                    no_progress_repair = 0
                else:
                    no_progress_repair += 1
                    if no_progress_repair >= max_repair_cycles:
                        break

            # C2: si on est encore sous cible, rappeler les agents avec surplus OFF.
            assigned = _inject_over_off_agents_for_c2(
                cap_limit=repair_cap,
                assigned_now=assigned,
                target_hours=effective_target_hours,
            )

        # C7 strict: rattrapage journalier agressif avec agents normaux disponibles
        # pour atteindre au minimum la cible journaliere avec marge 10%.
        if c7_business_active and not is_c10_sunday and required_hours > 0:
            assigned = sum(1 for row in day_rows if row.get("slot_type") == "work")
            c7_margin = _daily_target_margin_hours(required_hours)
            c7_min_acceptable = max(0, required_hours - c7_margin)

            if assigned < c7_min_acceptable:
                c7_repair_slots = sorted(set(minute_slots))
                c7_candidates = sorted(
                    [agent for agent in available_agents if agent.name in base_agent_names],
                    key=lambda agent: (
                        worked_days_count.get(agent.name, 0),
                        worked_hours.get(agent.name, 0.0),
                        assigned_by_agent.get(agent.name, 0),
                        agent.name,
                    ),
                )
                c7_max_cycles = max(ITERATION_LIMIT, int(c7_repair_cap_per_agent))

                for _ in range(c7_max_cycles):
                    if assigned >= c7_min_acceptable:
                        break
                    progressed = False
                    for agent in c7_candidates:
                        if assigned >= c7_min_acceptable:
                            break
                        for minute_slot in c7_repair_slots:
                            if _add_assignment(
                                minute_slot,
                                preferred_agent=agent,
                                max_hours_override=c7_repair_cap_per_agent,
                                normal_agents_only=True,
                                bypass_c5_opening_guard=True,
                            ):
                                assigned += 1
                                progressed = True
                                break
                    if not progressed:
                        break

            # Si la cible C7 n'est toujours pas atteinte, rappeler des agents normaux OFF
            # (si disponibles) pour eviter un deficit journalier alors que de la capacite existe.
            assigned = sum(1 for row in day_rows if row.get("slot_type") == "work")
            if assigned < c7_min_acceptable:
                recall_candidates = sorted(
                    [agent for agent in base_agents if not _has_agent_worked_today(day_rows, agent.name)],
                    key=lambda agent: (
                        worked_days_count.get(agent.name, 0),
                        worked_hours.get(agent.name, 0.0),
                        assigned_by_agent.get(agent.name, 0),
                        agent.name,
                    ),
                )

                for agent in recall_candidates:
                    if assigned >= c7_min_acceptable:
                        break
                    if agent.name not in {a.name for a in available_agents}:
                        available_agents.append(agent)
                        if agent.name not in agent_start_times:
                            agent_start_times[agent.name] = 8 * 60
                    if c3_weekly_off and weekday in off_map.get(week_key, {}).get(agent.name, set()):
                        forced_return_base_names.add(agent.name)

                c7_repair_slots = sorted(set(minute_slots))
                c7_recall_cycles = max(ITERATION_LIMIT, int(c7_repair_cap_per_agent))
                for _ in range(c7_recall_cycles):
                    if assigned >= c7_min_acceptable:
                        break
                    progressed = False
                    for agent in recall_candidates:
                        if assigned >= c7_min_acceptable:
                            break
                        for minute_slot in c7_repair_slots:
                            if _add_assignment(
                                minute_slot,
                                preferred_agent=agent,
                                max_hours_override=c7_repair_cap_per_agent,
                                normal_agents_only=True,
                                bypass_c5_opening_guard=True,
                            ):
                                assigned += 1
                                progressed = True
                                break
                    if not progressed:
                        break

        # C5 strict: tenter de porter les shifts courts (<4h) a 4h sans trous, si possible.
        # C10/C3 Sunday: chaque agent travaille exactement 5h en continu, pas d'extension.
        if c5_eight_hours_day and not is_c10_sunday:
            for agent in available_agents:
                while True:
                    if _timeout_reached():
                        break
                    # Stopper si C2 cible journaliere est deja atteinte (eviter sur-assignation).
                    if c2_strict_daily_target and effective_target_hours > 0:
                        current_total = sum(1 for row in day_rows if row.get("slot_type") == "work")
                        if current_total >= effective_target_hours:
                            break

                    agent_hours = sorted(
                        int(r.get("hour", -1))
                        for r in day_rows
                        if r.get("slot_type") == "work" and r.get("agent_name") == agent.name
                    )
                    if len(agent_hours) == 0 or len(agent_hours) >= 4:
                        break

                    first_h, last_h = agent_hours[0], agent_hours[-1]
                    candidate_slots = []
                    if (first_h - 60) in minute_slots:
                        candidate_slots.append(first_h - 60)
                    if (last_h + 60) in minute_slots:
                        candidate_slots.append(last_h + 60)

                    placed = False
                    for candidate in candidate_slots:
                        if candidate < agent_start_times.get(agent.name, 8 * 60):
                            continue
                        if _can_assign(
                            agent,
                            candidate,
                            day_rows,
                            worked_hours,
                            minute_slots,
                            enforce_continuity=c5_strict_continuity,
                        ):
                            day_rows.append({
                                "plan_id": plan_id,
                                "date": current_day.isoformat(),
                                "hour": candidate,
                                "agent_name": agent.name,
                                "task_name": _pick_reassignment_task_name(day_rows, candidate, task_names[0] if task_names else "TRAVAIL"),
                                "slot_type": "work",
                            })
                            used_slot_agent.add((candidate, agent.name))
                            assigned_by_agent[agent.name] += 1
                            worked_hours[agent.name] += 1.0
                            assigned += 1
                            placed = True
                            break

                    if not placed:
                        break

        # C7: quand des renforts sont actives, viser 8h/jour/renfort quand possible
        # sans depasser l objectif journalier du jour.
        if c7_business_active:
            current_total = sum(1 for row in day_rows if row.get("slot_type") == "work")
            c7_day_cap = max(0, int(required_hours))
            for renfort_agent in [a for a in available_agents if _is_reinforcement_agent(a)]:
                while True:
                    if _timeout_reached():
                        break
                    if current_total >= c7_day_cap:
                        break

                    renfort_hours = sorted(
                        int(r.get("hour", -1))
                        for r in day_rows
                        if r.get("slot_type") == "work" and r.get("agent_name") == renfort_agent.name
                    )
                    if len(renfort_hours) == 0 or len(renfort_hours) >= 8:
                        break

                    first_h, last_h = renfort_hours[0], renfort_hours[-1]
                    candidates = []
                    if (first_h - 60) in minute_slots:
                        candidates.append(first_h - 60)
                    if (last_h + 60) in minute_slots:
                        candidates.append(last_h + 60)

                    placed = False
                    for candidate in candidates:
                        if candidate < agent_start_times.get(renfort_agent.name, 8 * 60):
                            continue
                        if _can_assign(
                            renfort_agent,
                            candidate,
                            day_rows,
                            worked_hours,
                            minute_slots,
                            enforce_continuity=c5_strict_continuity,
                        ):
                            day_rows.append({
                                "plan_id": plan_id,
                                "date": current_day.isoformat(),
                                "hour": candidate,
                                "agent_name": renfort_agent.name,
                                "task_name": _pick_reassignment_task_name(day_rows, candidate, task_names[0] if task_names else "TRAVAIL"),
                                "slot_type": "work",
                            })
                            used_slot_agent.add((candidate, renfort_agent.name))
                            assigned_by_agent[renfort_agent.name] = assigned_by_agent.get(renfort_agent.name, 0) + 1
                            worked_hours[renfort_agent.name] = worked_hours.get(renfort_agent.name, 0.0) + 1.0
                            assigned += 1
                            current_total += 1
                            placed = True
                            break

                    if not placed:
                        break

        # Verrou C6 final: reserver tous les creneaux du debut a la fin du shift sans trous.
        # Place ici pour capter aussi les ecarts potentiels introduits apres C4/C2/C5.
        # C10/C3 Sunday: 5 slots contigus deja assignes, la normalisation est inutile.
        if c5_eight_hours_day and not is_c10_sunday:
            day_rows = _normalize_continuous_work_blocks(day_rows, minute_slots, timeout_guard=_timeout_reached)

        # Vérifications finales
        # C10/C3 Sunday: 5h par agent est correct (pas 8h), on saute la verification C5.
        if c5_eight_hours_day and not is_c10_sunday:
            work_counts = _daily_work_count_by_agent(day_rows)
            total_day_work = sum(work_counts.values())
            for agent_name, count in work_counts.items():
                if _is_reinforcement_agent(agent_name):
                    continue
                if count < 4 or count > 10:
                    # Si C2 a plafonne le total ET/OU si C3 a force des ancres qui depassent
                    # la cible (must_work_agents * 4h > target), alerter seulement.
                    c2_c3_c5_incompatible = (
                        c2_strict_daily_target
                        and c3_weekly_off
                        and len(must_work_agents) * 4 > max(1, effective_target_hours)
                    )
                    c2_caused_shortfall = (
                        c2_strict_daily_target
                        and effective_target_hours > 0
                        and (
                            total_day_work <= effective_target_hours + 1
                            or c2_c3_c5_incompatible
                        )
                    )
                    if c2_caused_shortfall:
                        if emit_alerts:
                            alerts.append(
                                f"{current_day.isoformat()}: C5 {agent_name} = {count}h (limite par cible C2 {effective_target_hours}h) (C5)"
                            )
                    else:
                        if emit_alerts:
                            alerts.append(
                                f"{current_day.isoformat()}: C5 impossible ({agent_name} = {count}h, attendu 4-10h) (C5)"
                            )

        if c5_eight_hours_day and emit_alerts and not sunday_full_block_mode:
            work_counts = _daily_work_count_by_agent(day_rows)
            base_counts = {
                agent_name: value
                for agent_name, value in work_counts.items()
                if not _is_reinforcement_agent(agent_name)
            }
            day_average = (
                sum(base_counts.values()) / max(1, len(base_counts))
                if base_counts else 0.0
            )
            if base_counts and abs(day_average - c5_target_avg_hours) > 1.0:
                alerts.append(
                    f"{current_day.isoformat()}: moyenne journaliere {day_average:.2f}h/agent (cible prioritaire {c5_target_avg_hours:.2f}h) (C5)"
                )

        # C2: target heures stricte avec marge erreur 10%
        if c2_strict_daily_target and required_hours > 0:
            planned_hours = sum(1 for row in day_rows if row.get("slot_type") == "work")
            effective_target = effective_target_hours
            margin_10pct = _daily_target_margin_hours(effective_target)
            if abs(planned_hours - effective_target) > margin_10pct:
                # Soft failure: alert + best-effort (pas de raise - le retry dans main.py gere)
                alerts.append(
                    f"{current_day.isoformat()}: C2 Bloc 5: cible {required_hours}h"
                    f", realise {planned_hours}h sur {effective_target}h effectifs"
                    f", ecart {abs(planned_hours - effective_target)}h > marge {margin_10pct}h (10%)"
                )

        # Filet de securite C3: aucun agent de base ne doit apparaitre un jour OFF assigne.
        if c3_weekly_off:
            off_today = off_map.get(week_key, {})
            day_rows = [
                row
                for row in day_rows
                if not (
                    str(row.get("agent_name") or "") in base_agent_names
                    and weekday in off_today.get(str(row.get("agent_name") or ""), set())
                    and str(row.get("agent_name") or "") not in forced_return_base_names
                )
            ]

        # Reconciliation C2 finale: certains slots peuvent etre retires tardivement
        # (ex: filtre OFF C3). On tente un dernier rattrapage avant d'ajouter au schedule.
        if c2_strict_daily_target and effective_target_hours > 0:
            assigned = sum(1 for row in day_rows if row.get("slot_type") == "work")
            if assigned < effective_target_hours:
                repair_slots = list(dict.fromkeys(ordered_minute_slots + minute_slots))
                no_progress_repair = 0
                max_repair_cycles = ITERATION_LIMIT
                repair_index = 0
                repair_cap = c7_repair_cap_per_agent
                while assigned < effective_target_hours and repair_slots:
                    if _timeout_reached():
                        break
                    minute_slot = repair_slots[repair_index % len(repair_slots)]
                    repair_index += 1
                    if _add_assignment(
                        minute_slot,
                        max_hours_override=repair_cap,
                        normal_agents_only=True,
                        bypass_c5_opening_guard=True,
                    ):
                        assigned += 1
                        no_progress_repair = 0
                    else:
                        no_progress_repair += 1
                        if no_progress_repair >= max_repair_cycles:
                            break

                # Derniere chance C2: reinjection ciblee des agents OFF surcharges.
                assigned = _inject_over_off_agents_for_c2(
                    cap_limit=repair_cap,
                    assigned_now=assigned,
                    target_hours=effective_target_hours,
                )

        # Verrou final C7: ne jamais depasser l'objectif journalier Bloc 5.
        if c7_business_active and required_hours > 0:
            c7_daily_cap = max(0, int(required_hours))
            work_rows = [row for row in day_rows if row.get("slot_type") == "work"]
            overflow = len(work_rows) - c7_daily_cap
            if overflow > 0:
                # Priorite de retrait: renforts d'abord, puis heures tardives.
                removable = sorted(
                    work_rows,
                    key=lambda row: (
                        0 if _is_reinforcement_agent(str(row.get("agent_name") or "")) else 1,
                        -int(row.get("hour", -1)),
                    ),
                )
                to_remove = removable[:overflow]
                remove_keys = {
                    (
                        str(r.get("agent_name") or ""),
                        str(r.get("date") or ""),
                        int(r.get("hour", -1)),
                    )
                    for r in to_remove
                }
                day_rows = [
                    row for row in day_rows
                    if (
                        str(row.get("slot_type") or "") != "work"
                        or (
                            str(row.get("agent_name") or ""),
                            str(row.get("date") or ""),
                            int(row.get("hour", -1)),
                        ) not in remove_keys
                    )
                ]
                for rr in to_remove:
                    ag_name = str(rr.get("agent_name") or "")
                    hh = int(rr.get("hour", -1))
                    worked_hours[ag_name] = max(0.0, worked_hours.get(ag_name, 0.0) - 1.0)
                    assigned_by_agent[ag_name] = max(0, assigned_by_agent.get(ag_name, 0) - 1)
                    used_slot_agent.discard((hh, ag_name))
                if emit_alerts:
                    alerts.append(
                        f"{current_day.isoformat()}: C7 cap applique ({overflow}h retirees pour respecter cible {c7_daily_cap}h) (C7)"
                    )

        # C1 final: combler explicitement les creneaux restants non couverts 08h-20h.
        if c1_coverage_active and coverage_slots:
            uncovered_after_caps = [
                slot for slot in coverage_slots
                if not any(
                    row.get("slot_type") == "work" and int(row.get("hour", -1)) == slot
                    for row in day_rows
                )
            ]
            if uncovered_after_caps:
                c1_candidates = sorted(
                    [agent for agent in all_agents if (not day_agent_limit) or assigned_by_agent.get(agent.name, 0) < c7_repair_cap_per_agent],
                    key=lambda agent: (
                        0 if agent.name in base_agent_names else 1,
                        assigned_by_agent.get(agent.name, 0),
                        worked_hours.get(agent.name, 0.0),
                        agent.name,
                    ),
                )

                for minute_slot in uncovered_after_caps:
                    if _add_assignment(
                        minute_slot,
                        max_hours_override=c7_repair_cap_per_agent,
                        bypass_c5_opening_guard=True,
                    ):
                        assigned += 1
                        continue

                    filled = False
                    for agent in c1_candidates:
                        if (minute_slot, agent.name) in used_slot_agent:
                            continue
                        day_rows.append({
                            "plan_id": plan_id,
                            "date": current_day.isoformat(),
                            "hour": minute_slot,
                            "agent_name": agent.name,
                            "task_name": _pick_reassignment_task_name(day_rows, minute_slot, task_names[0] if task_names else "TRAVAIL"),
                            "slot_type": "work",
                        })
                        used_slot_agent.add((minute_slot, agent.name))
                        assigned_by_agent[agent.name] = assigned_by_agent.get(agent.name, 0) + 1
                        worked_hours[agent.name] = worked_hours.get(agent.name, 0.0) + 1.0
                        assigned += 1
                        filled = True
                        break

                    if not filled and emit_alerts:
                        alerts.append(
                            f"{current_day.isoformat()} {int(minute_slot/60):02d}h: C1 non couvert faute d'agent assignable (C1)"
                        )

        schedule.extend(day_rows)

        if c3_weekly_off:
            worked_base_agents_today = {
                str(row.get("agent_name") or "")
                for row in day_rows
                if row.get("slot_type") == "work" and str(row.get("agent_name") or "") in base_agent_names
            }

            non_off_base_agents_today = {
                agent.name
                for agent in base_agents
                if weekday not in off_map.get(week_key, {}).get(agent.name, set())
            }
            pending_base_agents_today = {
                agent_name
                for agent_name in non_off_base_agents_today
                if _worked_days_in_week(worked_days_by_week, week_key, agent_name) < expected_work_days_this_week
            }

            missing_required_agents = sorted(pending_base_agents_today - worked_base_agents_today)
            if missing_required_agents and not is_special_sunday and c3_weekly_off:
                if emit_alerts:
                    alerts.append(
                        f"{current_day.isoformat()}: C3 alerte - agents non-OFF non affectes (capacite insuffisante?): {', '.join(missing_required_agents[:3])}{'...' if len(missing_required_agents) > 3 else ''}"
                    )

            if not is_special_sunday:
                for agent_name in worked_base_agents_today:
                    worked_days_by_week[week_key][agent_name].add(current_day.isoformat())
        
        # Comptage global des jours travailles (utilise notamment par C7 pour reduire les jours perdus).
        worked_agents_today = {
            str(row.get("agent_name") or "")
            for row in day_rows
            if row.get("slot_type") == "work"
        }
        for agent_name in worked_agents_today:
            worked_days_count[agent_name] += 1

        if is_c10_sunday:
            sunday_work_rows = [
                row for row in day_rows
                if row.get("slot_type") == "work"
            ]
            sunday_agents = sorted({str(row.get("agent_name") or "") for row in sunday_work_rows})
            if len(sunday_agents) != 3:
                raise ValueError(
                    f"{current_day.isoformat()}: C10 impossible ({len(sunday_agents)} agents affectes au lieu de 3)"
                )
            for agent_name in sunday_agents:
                agent_slots = sorted(
                    int(row.get("hour", -1))
                    for row in sunday_work_rows
                    if str(row.get("agent_name") or "") == agent_name
                )
                if agent_slots != [8 * 60, 9 * 60, 10 * 60, 11 * 60, 12 * 60]:
                    raise ValueError(
                        f"{current_day.isoformat()}: C10 impossible ({agent_name} doit travailler 08h-13h en continu)"
                    )

    # Vérification finale C5 (moyenne 8h/jour)
    if c5_eight_hours_day:
        for agent_name, days in worked_days_count.items():
            if _is_reinforcement_agent(agent_name):
                continue
            if days > 0:
                avg_work = worked_hours.get(agent_name, 0.0) / days
                lower_bound = c5_target_avg_hours - c5_target_tolerance_hours
                upper_bound = c5_target_avg_hours + c5_target_tolerance_hours
                if avg_work < lower_bound or avg_work > upper_bound:
                    if emit_alerts:
                        alerts.append(
                            f"C5 impossible ({agent_name}: moyenne {avg_work:.2f}h/j sur {days}j, cible {c5_target_avg_hours:.2f}h ±{c5_target_tolerance_hours:.2f}h) (C5)"
                        )

    # Vérification C3 (2 jours OFF par semaine)
    if c3_weekly_off:
        for week_key in off_map:
            active_days = week_active_days_count.get(week_key, 0)
            expected_off_days = min(off_days_per_week, max(0, active_days - 1)) if active_days > 0 else 0
            expected_work_days = max(0, active_days - expected_off_days)
            for agent in base_agents:
                off_days = off_map[week_key].get(agent.name, set())
                worked_days = len(worked_days_by_week.get(week_key, {}).get(agent.name, set()))
                real_off_days = max(0, active_days - worked_days)

                if len(off_days) != expected_off_days and active_days >= 3:
                    alerts.append(
                        f"C3 alerte semaine {week_key[1]} ({agent.name}: OFF planifies {len(off_days)} au lieu de {expected_off_days})"
                    )

                if active_days >= 3 and worked_days != expected_work_days:
                    alerts.append(
                        f"C3 alerte semaine {week_key[1]} ({agent.name}: OFF reels {real_off_days}, travailles {worked_days}, attendu {expected_off_days} OFF / {expected_work_days} travailles)"
                    )

    weekly_diagnostics = _build_weekly_off_diagnostics(
        base_agents=base_agents,
        off_map=off_map,
        week_active_days_count=week_active_days_count,
        worked_days_by_week=worked_days_by_week,
        relaxed_off_days_by_week=c3_relaxed_off_days_by_week,
        off_days_per_week=off_days_per_week,
    ) if c3_weekly_off else []

    # C3 strict mensuel: retry jusqu'a ce que chaque agent normal (base)
    # ait au plus 9 jours OFF sur la matrice du mois.
    # Si OFF > 9, on reaffecte des jours OFF en travail (1 slot par jour),
    # ce qui augmente les jours travailles et diminue les jours OFF.
    if c3_weekly_off and not c5_eight_hours_day:
        c3_max_off_days_month = c2_monthly_off_cap
        c3_iteration = 0
        c3_max_iterations = ITERATION_LIMIT
        while c3_iteration < c3_max_iterations:
            c3_iteration += 1
            if _timeout_reached():
                break

            # Dates actives du mois (matrice): toutes les dates ayant du travail.
            month_active_dates = sorted({
                str(row.get("date") or "")
                for row in schedule
                if row.get("slot_type") == "work" and str(row.get("date") or "")
            })
            if not month_active_dates:
                break

            worked_dates_by_agent: Dict[str, Set[str]] = defaultdict(set)
            occupied_slots_by_agent_day: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
            for row in schedule:
                if row.get("slot_type") != "work":
                    continue
                date_str = str(row.get("date") or "")
                agent_name = str(row.get("agent_name") or "")
                if not date_str or not agent_name:
                    continue
                worked_dates_by_agent[agent_name].add(date_str)
                occupied_slots_by_agent_day[(agent_name, date_str)].add(int(row.get("hour", -1)))

            # Violations: agents de base avec plus de 9 OFF sur les dates actives du mois.
            violations: Dict[str, List[str]] = {}
            for agent in base_agents:
                name = str(agent.name)
                worked_dates = worked_dates_by_agent.get(name, set())
                off_dates = [d for d in month_active_dates if d not in worked_dates]
                if len(off_dates) > c3_max_off_days_month:
                    violations[name] = off_dates

            if not violations:
                break

            progress = False
            for agent_name, off_dates in violations.items():
                excess_off = len(off_dates) - c3_max_off_days_month
                if excess_off <= 0:
                    continue

                # Priorite aux dates les plus anciennes pour mieux spreader le mois.
                target_dates = [
                    d for d in sorted(off_dates)
                    if date.fromisoformat(d) not in c10_sunday_dates
                ][:excess_off]
                for date_str in target_dates:
                    day_rows = [
                        row for row in schedule
                        if row.get("slot_type") == "work" and str(row.get("date") or "") == date_str
                    ]
                    if not day_rows:
                        continue

                    # Choisir un slot existant du jour non encore occupe par cet agent.
                    day_slots = sorted({int(r.get("hour", -1)) for r in day_rows})
                    chosen_slot = None
                    for slot in day_slots:
                        if slot not in occupied_slots_by_agent_day.get((agent_name, date_str), set()):
                            chosen_slot = slot
                            break
                    if chosen_slot is None:
                        continue

                    # Reaffecter 1 slot de travail sur ce jour OFF.
                    task_fallback = task_names[0] if task_names else "TRAVAIL"
                    task_name = _pick_reassignment_task_name(day_rows, chosen_slot, task_fallback)
                    schedule.append(
                        {
                            "plan_id": plan_id,
                            "date": date_str,
                            "hour": int(chosen_slot),
                            "agent_name": agent_name,
                            "task_name": task_name,
                            "slot_type": "work",
                        }
                    )

                    worked_hours[agent_name] = worked_hours.get(agent_name, 0.0) + 1.0
                    if date_str not in worked_dates_by_agent.get(agent_name, set()):
                        worked_days_count[agent_name] = worked_days_count.get(agent_name, 0) + 1
                    worked_dates_by_agent[agent_name].add(date_str)
                    occupied_slots_by_agent_day[(agent_name, date_str)].add(int(chosen_slot))
                    progress = True

            if not progress:
                if emit_alerts:
                    alerts.append(
                        "C3: retry mensuel OFF>9 bloque (aucun slot reaffectable trouve) (C3)"
                    )
                break

        if c3_iteration >= c3_max_iterations and emit_alerts:
            alerts.append("C3: max iterations atteintes sur retry mensuel OFF>9 (C3)")

    # C7: enforcement strict final - boucle retry pour garantir le plafond 10 jours/mois
    # pour chaque renfort. Supprime les jours en trop (les plus recents) et les reassigne
    # aux agents normaux disponibles ce meme jour.
    if c7_business_active:
        iteration = 0
        max_iterations = ITERATION_LIMIT  # garde-fou anti-boucle infinie
        _c7_base_daily_max = 10  # C7: permettre +1/+2h sur agents normaux (max 10h/j)
        while iteration < max_iterations:
            iteration += 1
            if _timeout_reached():
                break
            # Compter les jours travailles par renfort dans le schedule final
            renfort_days_worked: Dict[str, Set[str]] = defaultdict(set)
            for row in schedule:
                name = str(row.get("agent_name") or "")
                if _is_reinforcement_agent(name) and row.get("slot_type") == "work":
                    renfort_days_worked[name].add(str(row.get("date") or ""))

            # Verifier si tous les renforts respectent le plafond
            violations = {
                name: sorted(days, reverse=True)
                for name, days in renfort_days_worked.items()
                if len(days) > 10
            }
            if not violations:
                break  # condition atteinte

            # Supprimer les jours en exces (les plus recents en premier)
            # et reassigner les slots aux agents normaux disponibles
            for renfort_name, days_sorted in violations.items():
                # Ne jamais toucher aux dimanches C10 (doivent rester 3 agents 08h-13h).
                excess_days = {
                    d for d in days_sorted[:len(days_sorted) - 10]
                    if date.fromisoformat(d) not in c10_sunday_dates
                }
                if not excess_days:
                    continue

                # Collecter les lignes a supprimer, groupees par date
                removed_rows_by_date: Dict[str, List[dict]] = defaultdict(list)
                for row in schedule:
                    if (
                        str(row.get("agent_name") or "") == renfort_name
                        and str(row.get("date") or "") in excess_days
                        and row.get("slot_type") == "work"
                    ):
                        removed_rows_by_date[str(row.get("date") or "")].append(row)

                # Retirer toutes les lignes de ces jours excedentaires du schedule
                schedule = [
                    row for row in schedule
                    if not (
                        str(row.get("agent_name") or "") == renfort_name
                        and str(row.get("date") or "") in excess_days
                    )
                ]

                # Reassigner les slots liberes aux agents normaux disponibles
                for date_str, rows_to_reassign in removed_rows_by_date.items():
                    day_obj = date.fromisoformat(date_str)
                    weekday = day_obj.weekday()
                    week_key = (day_obj.isocalendar()[0], day_obj.isocalendar()[1])

                    # Construire la carte des slots deja occupes ce jour par agent
                    occupied_today: Dict[str, Set[int]] = defaultdict(set)
                    for row in schedule:
                        if str(row.get("date") or "") == date_str:
                            occupied_today[str(row.get("agent_name") or "")].add(
                                int(row.get("hour", -1))
                            )

                    # Agents normaux disponibles ce jour (cap journalier non atteint)
                    # Tries par jours travailles croissant pour equilibrer la charge.
                    # Les agents en OFF sont aussi candidats (C7 prioritaire sur C3 ici).
                    available_base_today = sorted(
                        [
                            a for a in base_agents
                            if len(occupied_today.get(a.name, set())) < _c7_base_daily_max
                        ],
                        key=lambda a: (
                            worked_days_count.get(a.name, 0),
                            worked_hours.get(a.name, 0.0),
                        ),
                    )

                    for row_to_reassign in rows_to_reassign:
                        hour_slot = int(row_to_reassign.get("hour", -1))
                        reassigned = False
                        for base_agent in available_base_today:
                            if hour_slot in occupied_today.get(base_agent.name, set()):
                                continue
                            if len(occupied_today.get(base_agent.name, set())) >= _c7_base_daily_max:
                                continue

                            # C5: eviter de creer des shifts discontinus/isolés en post-traitement.
                            if c5_eight_hours_day:
                                existing_hours = sorted(occupied_today.get(base_agent.name, set()))
                                # On n'ouvre pas un nouveau shift ici (risque fort de <4h).
                                if not existing_hours:
                                    continue
                                prospective = sorted(set(existing_hours + [hour_slot]))
                                if len(prospective) > 10:
                                    continue
                                if any((prospective[i] - prospective[i - 1]) != 60 for i in range(1, len(prospective))):
                                    continue

                            # C'est un nouveau jour pour cet agent ?
                            is_new_day = len(occupied_today.get(base_agent.name, set())) == 0
                            # Reassigner le slot
                            new_row = dict(row_to_reassign)
                            new_row["agent_name"] = base_agent.name
                            schedule.append(new_row)
                            occupied_today[base_agent.name].add(hour_slot)
                            worked_hours[base_agent.name] = worked_hours.get(base_agent.name, 0.0) + 1.0
                            if is_new_day:
                                worked_days_count[base_agent.name] = worked_days_count.get(base_agent.name, 0) + 1
                            reassigned = True
                            break
                        if not reassigned and emit_alerts:
                            h = hour_slot // 60
                            m = hour_slot % 60
                            alerts.append(
                                f"C7 {date_str}: slot {h}h{m:02d} libere par {renfort_name}"
                                f" - aucun agent normal disponible pour reassignation (C7)"
                            )

                # Recalculer worked_hours et worked_days_count pour le renfort traite
                worked_hours[renfort_name] = float(sum(
                    1 for r in schedule
                    if str(r.get("agent_name") or "") == renfort_name
                    and r.get("slot_type") == "work"
                ))
                worked_days_count[renfort_name] = len(set(
                    str(r.get("date") or "")
                    for r in schedule
                    if str(r.get("agent_name") or "") == renfort_name
                    and r.get("slot_type") == "work"
                ))

                if emit_alerts:
                    alerts.append(
                        f"C7 renfort {renfort_name}: plafond 10j/mois, "
                        f"{len(excess_days)} jour(s) reassigne(s) aux agents normaux"
                        f" (iteration {iteration}) (C7)"
                    )

    # C2 final (agents normaux uniquement): reduire OFF hebdo (>2) et OFF mensuel (>9)
    # en reinjectant des jours de travail de 4h continues sur des jours OFF existants.
    if c3_weekly_off:
        month_dates_str = [d.isoformat() for d in month_active_dates_for_c2]
        worked_dates_by_agent: Dict[str, Set[str]] = defaultdict(set)
        occupied_slots_by_agent_day: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
        day_slots_map: Dict[str, List[int]] = defaultdict(list)

        for row in schedule:
            if row.get("slot_type") != "work":
                continue
            date_str = str(row.get("date") or "")
            agent_name = str(row.get("agent_name") or "")
            hour = int(row.get("hour", -1))
            if not date_str or not agent_name or hour < 0:
                continue
            day_slots_map[date_str].append(hour)
            if agent_name in base_agent_names:
                worked_dates_by_agent[agent_name].add(date_str)
                occupied_slots_by_agent_day[(agent_name, date_str)].add(hour)

        def _pick_4h_contiguous_block(date_str: str, agent_name: str) -> List[int]:
            """Retourne un bloc contigu de slots disponibles pour l'agent sur ce jour.
            Priorite au bloc de 4h; repli sur bloc plus court (>=1h); dernier recours:
            synthese depuis le debut de la journee."""
            day_slots = sorted(set(day_slots_map.get(date_str, [])))
            occupied = occupied_slots_by_agent_day.get((agent_name, date_str), set())

            # Priorite: bloc 4h contigu depuis les slots deja planifies
            if len(day_slots) >= 4:
                for i in range(0, len(day_slots) - 3):
                    block = day_slots[i:i + 4]
                    if block[1] - block[0] != 60 or block[2] - block[1] != 60 or block[3] - block[2] != 60:
                        continue
                    if any(h in occupied for h in block):
                        continue
                    return block

            # Repli: le plus long bloc contigu disponible (au moins 1h)
            best: List[int] = []
            run: List[int] = []
            for slot in day_slots:
                if slot in occupied:
                    run = []
                    continue
                if run and slot - run[-1] != 60:
                    run = []
                run.append(slot)
                if len(run) > len(best):
                    best = list(run[:4])
            if best:
                return best

            # Dernier recours: synthetiser 4h depuis le premier slot du jour ou 08h
            start = day_slots[0] if day_slots else 8 * 60
            synth = [start + i * 60 for i in range(4)]
            if not any(h in occupied for h in synth):
                return synth
            return []

        month_progress = True
        month_guard = 0
        while month_progress and month_guard < ITERATION_LIMIT:
            month_guard += 1
            month_progress = False

            for agent in base_agents:
                ag_name = str(agent.name)
                worked_dates = set(worked_dates_by_agent.get(ag_name, set()))
                off_dates = [d for d in month_dates_str if d not in worked_dates]
                off_month = len(off_dates)
                if off_month <= c2_monthly_off_cap:
                    continue

                needed_days = off_month - c2_monthly_off_cap

                # Priorite aux semaines ou OFF reels > 2
                off_by_week: Dict[Tuple[int, int], List[str]] = defaultdict(list)
                for d in off_dates:
                    dd = date.fromisoformat(d)
                    off_by_week[(dd.isocalendar()[0], dd.isocalendar()[1])].append(d)

                candidate_dates: List[str] = []
                over_weeks = [wk for wk, ds in off_by_week.items() if len(ds) > off_days_per_week]
                for wk in sorted(over_weeks):
                    # Eviter les dimanches C10 pour ne pas perturber C3.
                    wk_dates = [d for d in sorted(off_by_week[wk]) if date.fromisoformat(d) not in c10_sunday_dates]
                    candidate_dates.extend(wk_dates)

                if len(candidate_dates) < needed_days:
                    remaining = [
                        d for d in sorted(off_dates)
                        if d not in candidate_dates and date.fromisoformat(d) not in c10_sunday_dates
                    ]
                    candidate_dates.extend(remaining)

                for date_str in candidate_dates[:needed_days]:
                    block = _pick_4h_contiguous_block(date_str, ag_name)
                    if not block:
                        continue

                    day_rows = [
                        row for row in schedule
                        if row.get("slot_type") == "work" and str(row.get("date") or "") == date_str
                    ]
                    task_fallback = task_names[0] if task_names else "TRAVAIL"
                    for hour in block:
                        schedule.append(
                            {
                                "plan_id": plan_id,
                                "date": date_str,
                                "hour": int(hour),
                                "agent_name": ag_name,
                                "task_name": _pick_reassignment_task_name(day_rows, int(hour), task_fallback),
                                "slot_type": "work",
                            }
                        )

                    worked_dates_by_agent[ag_name].add(date_str)
                    occupied_slots_by_agent_day[(ag_name, date_str)].update(block)
                    day_slots_map[date_str].extend(block)
                    worked_hours[ag_name] = worked_hours.get(ag_name, 0.0) + 4.0
                    worked_days_count[ag_name] = len(worked_dates_by_agent[ag_name])
                    month_progress = True

        if month_guard >= ITERATION_LIMIT and emit_alerts:
            alerts.append("C2: max iterations atteintes sur rattrapage OFF hebdo/mensuel (C3)")

    # Verrou final C7 sur le schedule complet (apres tous les post-traitements):
    # 1) total heures/jour ne depasse jamais l'objectif journalier.
    # 2) quand des renforts sont utilises, viser 8h/jour par renfort (par permutation,
    #    sans augmenter le total du jour).
    if c7_business_active:
        work_rows = [row for row in schedule if row.get("slot_type") == "work"]
        rows_by_date: Dict[str, List[dict]] = defaultdict(list)
        for row in work_rows:
            rows_by_date[str(row.get("date") or "")].append(row)

        # 1) Cap journalier strict C7: jamais au-dessus de la cible.
        for date_str, rows in rows_by_date.items():
            if not date_str:
                continue
            day_obj = date.fromisoformat(date_str)
            day_target = int(max(0, _daily_target_hours_for_date(day_obj, config) or 0))
            overflow = len(rows) - day_target
            if overflow <= 0:
                continue

            # C1 prioritaire: ne jamais retirer le dernier agent d'un creneau couvert
            # sur la fenetre 08h-20h active du jour.
            start_m, end_m = _day_window_for_weekday(config, day_obj.weekday())
            c1_start = max(8 * 60, start_m)
            c1_end = min(20 * 60, end_m)
            slot_coverage_count: Dict[int, int] = defaultdict(int)
            for rr in rows:
                hh = int(rr.get("hour", -1))
                if c1_start <= hh < c1_end:
                    slot_coverage_count[hh] += 1

            removable = sorted(
                rows,
                key=lambda row: (
                    0 if _is_reinforcement_agent(str(row.get("agent_name") or "")) else 1,
                    -int(row.get("hour", -1)),
                ),
            )
            to_remove: List[dict] = []
            for cand in removable:
                if len(to_remove) >= overflow:
                    break
                hour_slot = int(cand.get("hour", -1))
                if c1_coverage_active and day_target > 0 and c1_start <= hour_slot < c1_end:
                    if slot_coverage_count.get(hour_slot, 0) <= 1:
                        continue
                to_remove.append(cand)
                if c1_coverage_active and day_target > 0 and c1_start <= hour_slot < c1_end:
                    slot_coverage_count[hour_slot] = max(0, slot_coverage_count.get(hour_slot, 0) - 1)

            # Si on ne peut pas retirer assez sans casser C1, on retire seulement ce qui est possible.
            if not to_remove:
                continue
            remove_keys = {
                (
                    str(r.get("agent_name") or ""),
                    str(r.get("date") or ""),
                    int(r.get("hour", -1)),
                )
                for r in to_remove
            }
            schedule = [
                row for row in schedule
                if (
                    str(row.get("slot_type") or "") != "work"
                    or (
                        str(row.get("agent_name") or ""),
                        str(row.get("date") or ""),
                        int(row.get("hour", -1)),
                    ) not in remove_keys
                )
            ]
            if emit_alerts:
                alerts.append(
                    f"{date_str}: C7 verrou final ({overflow}h retirees, cap {day_target}h) (C7)"
                )

        # 2) Renforts a 8h/jour (quand possible) sans augmenter le total du jour.
        work_rows = [row for row in schedule if row.get("slot_type") == "work"]
        rows_by_date = defaultdict(list)
        for row in work_rows:
            rows_by_date[str(row.get("date") or "")].append(row)

        for date_str, rows in rows_by_date.items():
            if not date_str:
                continue

            # Index des heures deja occupees par agent pour eviter doublons.
            occupied: Dict[str, Set[int]] = defaultdict(set)
            for r in rows:
                occupied[str(r.get("agent_name") or "")].add(int(r.get("hour", -1)))

            renfort_names = sorted({
                str(r.get("agent_name") or "")
                for r in rows
                if _is_reinforcement_agent(str(r.get("agent_name") or ""))
            })
            if not renfort_names:
                continue

            for renfort_name in renfort_names:
                renfort_rows = [
                    r for r in rows
                    if str(r.get("agent_name") or "") == renfort_name
                ]
                if not renfort_rows:
                    continue

                needed = 8 - len(renfort_rows)
                if needed <= 0:
                    continue

                # Heures candidates a permuter depuis des agents normaux vers le renfort.
                donor_rows = sorted(
                    [
                        r for r in rows
                        if not _is_reinforcement_agent(str(r.get("agent_name") or ""))
                        and int(r.get("hour", -1)) not in occupied.get(renfort_name, set())
                    ],
                    key=lambda r: int(r.get("hour", -1)),
                )

                moved = 0
                for donor in donor_rows:
                    if moved >= needed:
                        break
                    donor_agent = str(donor.get("agent_name") or "")
                    donor_hour = int(donor.get("hour", -1))
                    if donor_hour in occupied.get(renfort_name, set()):
                        continue

                    # Permutation logique: le slot reste au meme horaire, change d'agent.
                    donor["agent_name"] = renfort_name
                    occupied[donor_agent].discard(donor_hour)
                    occupied[renfort_name].add(donor_hour)
                    moved += 1

                if moved > 0 and emit_alerts:
                    alerts.append(
                        f"{date_str}: C7 renfort {renfort_name} ajuste a {len(renfort_rows) + moved}h (cible 8h)"
                    )

        # Recalcul global des compteurs apres ajustements finaux.
        worked_hours = defaultdict(float)
        worked_days_count = defaultdict(int)
        worked_dates_tmp: Dict[str, Set[str]] = defaultdict(set)
        for row in schedule:
            if row.get("slot_type") != "work":
                continue
            ag = str(row.get("agent_name") or "")
            ds = str(row.get("date") or "")
            worked_hours[ag] += 1.0
            if ds:
                worked_dates_tmp[ag].add(ds)
        for ag_name, ds_set in worked_dates_tmp.items():
            worked_days_count[ag_name] = len(ds_set)

    # Verrou final C1 sur le schedule complet:
    # combler les trous 08h-20h par permutation intra-jour, sans changer le total du jour.
    if c1_coverage_active:
        work_rows = [row for row in schedule if row.get("slot_type") == "work"]
        rows_by_date: Dict[str, List[dict]] = defaultdict(list)
        for row in work_rows:
            rows_by_date[str(row.get("date") or "")].append(row)

        breaks_by_agent_day: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
        for row in schedule:
            if str(row.get("slot_type") or "") != "break":
                continue
            ds = str(row.get("date") or "")
            ag = str(row.get("agent_name") or "")
            hh = int(row.get("hour", -1))
            if ds and ag and hh >= 0:
                breaks_by_agent_day[(ag, ds)].add(hh)

        for date_str, rows in rows_by_date.items():
            if not date_str:
                continue
            try:
                day_obj = date.fromisoformat(date_str)
            except Exception:
                continue

            start_m, end_m = _day_window_for_weekday(config, day_obj.weekday())
            c1_start = max(8 * 60, start_m)
            c1_end = min(20 * 60, end_m)
            if c1_end <= c1_start:
                continue

            day_target = int(max(0, _daily_target_hours_for_date(day_obj, config) or 0))
            if c7_business_active and day_target <= 0:
                continue

            coverage_count: Dict[int, int] = defaultdict(int)
            occupied_by_agent: Dict[str, Set[int]] = defaultdict(set)
            for rr in rows:
                hh = int(rr.get("hour", -1))
                ag = str(rr.get("agent_name") or "")
                if c1_start <= hh < c1_end:
                    coverage_count[hh] += 1
                if ag and hh >= 0:
                    occupied_by_agent[ag].add(hh)

            missing_hours = [
                hh for hh in range(c1_start, c1_end, 60)
                if coverage_count.get(hh, 0) <= 0
            ]
            if not missing_hours:
                continue

            for missing_h in missing_hours:
                if coverage_count.get(missing_h, 0) > 0:
                    continue

                donor_candidates = sorted(
                    [rr for rr in rows if int(rr.get("hour", -1)) >= 0],
                    key=lambda rr: (
                        0 if (c1_start <= int(rr.get("hour", -1)) < c1_end and coverage_count.get(int(rr.get("hour", -1)), 0) > 1) else 1,
                        -coverage_count.get(int(rr.get("hour", -1)), 0),
                        abs(int(rr.get("hour", -1)) - missing_h),
                    ),
                )

                moved = False
                for donor in donor_candidates:
                    donor_h = int(donor.get("hour", -1))
                    donor_ag = str(donor.get("agent_name") or "")
                    if donor_h == missing_h or not donor_ag:
                        continue
                    if c1_start <= donor_h < c1_end and coverage_count.get(donor_h, 0) <= 1:
                        continue
                    if missing_h in occupied_by_agent.get(donor_ag, set()):
                        continue
                    if missing_h in breaks_by_agent_day.get((donor_ag, date_str), set()):
                        continue

                    donor["hour"] = int(missing_h)
                    donor["time"] = f"{missing_h // 60:02d}:00"
                    coverage_count[donor_h] = max(0, coverage_count.get(donor_h, 0) - 1)
                    coverage_count[missing_h] = coverage_count.get(missing_h, 0) + 1
                    occupied_by_agent[donor_ag].discard(donor_h)
                    occupied_by_agent[donor_ag].add(missing_h)
                    moved = True
                    break

                if moved and emit_alerts:
                    alerts.append(
                        f"{date_str}: C1 verrou final permutation vers {missing_h // 60:02d}h (C1)"
                    )

                if coverage_count.get(missing_h, 0) <= 0:
                    force_donor = next(
                        (
                            rr for rr in sorted(
                                [x for x in rows if int(x.get("hour", -1)) >= 0],
                                key=lambda x: -coverage_count.get(int(x.get("hour", -1)), 0),
                            )
                            if int(rr.get("hour", -1)) != missing_h
                            and not (
                                c1_start <= int(rr.get("hour", -1)) < c1_end
                                and coverage_count.get(int(rr.get("hour", -1)), 0) <= 1
                            )
                        ),
                        None,
                    )
                    if force_donor is not None:
                        donor_h = int(force_donor.get("hour", -1))
                        force_ag = str(force_donor.get("agent_name") or "")
                        force_donor["hour"] = int(missing_h)
                        force_donor["time"] = f"{missing_h // 60:02d}:00"
                        coverage_count[donor_h] = max(0, coverage_count.get(donor_h, 0) - 1)
                        coverage_count[missing_h] = coverage_count.get(missing_h, 0) + 1
                        if force_ag:
                            occupied_by_agent[force_ag].discard(donor_h)
                            occupied_by_agent[force_ag].add(missing_h)
                        if emit_alerts:
                            alerts.append(
                                f"{date_str}: C1 verrou final permutation forcee vers {missing_h // 60:02d}h (C1)"
                            )

                if coverage_count.get(missing_h, 0) <= 0:
                    # Ultime secours C1: ajouter 1 agent si une permutation est impossible.
                    # En mode C7 actif, respecter le cap journalier strict.
                    current_day_total = len(rows)
                    if c7_business_active and current_day_total >= day_target:
                        continue

                    add_candidates = [
                        ag for ag in all_agents
                        if missing_h not in occupied_by_agent.get(str(ag.name), set())
                        and missing_h not in breaks_by_agent_day.get((str(ag.name), date_str), set())
                    ]
                    if not add_candidates:
                        continue

                    chosen_agent = sorted(
                        add_candidates,
                        key=lambda ag: (
                            0 if _is_reinforcement_agent(ag) else 1,
                            worked_hours.get(str(ag.name), 0.0),
                        ),
                    )[0]

                    new_row = {
                        "plan_id": plan_id,
                        "date": date_str,
                        "hour": int(missing_h),
                        "time": f"{missing_h // 60:02d}:00",
                        "agent_name": str(chosen_agent.name),
                        "task_name": _pick_reassignment_task_name(rows, int(missing_h), task_fallback),
                        "slot_type": "work",
                    }
                    schedule.append(new_row)
                    rows.append(new_row)
                    coverage_count[missing_h] = coverage_count.get(missing_h, 0) + 1
                    occupied_by_agent[str(chosen_agent.name)].add(missing_h)
                    worked_hours[str(chosen_agent.name)] = worked_hours.get(str(chosen_agent.name), 0.0) + 1.0
                    if emit_alerts:
                        alerts.append(
                            f"{date_str}: C1 verrou final ajout {missing_h // 60:02d}h (C1)"
                        )

    # ================================================================== #
    # Enforcement final C2: exactement off_days_per_week jours OFF/sem   #
    # Runs AFTER C7 and C1 final passes (last step before return) to     #
    # correct any residual violations in both directions:                 #
    #   - real_off > off_days_per_week → inject 1 work slot on an OFF day#
    #   - real_off < off_days_per_week → remove agent work from 1 day    #
    # ================================================================== #
    if c3_weekly_off:
        _c2_max_sweeps = 60
        for _sweep in range(_c2_max_sweeps):
            # Rebuild per-agent-day worked map from current schedule
            _worked_by_ag: Dict[str, Set[str]] = defaultdict(set)
            _slots_by_ag_day: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
            _slots_by_day: Dict[str, Set[int]] = defaultdict(set)
            for _row in schedule:
                if _row.get("slot_type") != "work":
                    continue
                _ag = str(_row.get("agent_name") or "")
                _ds = str(_row.get("date") or "")
                _hr = int(_row.get("hour", -1))
                if not _ag or not _ds or _hr < 0:
                    continue
                if _ag in base_agent_names:
                    _worked_by_ag[_ag].add(_ds)
                _slots_by_ag_day[(_ag, _ds)].add(_hr)
                _slots_by_day[_ds].add(_hr)

            _any_fix = False

            for _wk, _wk_dates in sorted(week_dates_by_key.items()):
                _active = week_active_days_count.get(_wk, 0)
                # Respect partial weeks: same formula as during generation
                _exp_off = min(off_days_per_week, max(0, _active - 1)) if _active > 0 else 0
                if _exp_off <= 0 or _active < 3:
                    continue
                _wk_strs = sorted(d.isoformat() for d in _wk_dates)

                for _agent in base_agents:
                    _an = str(_agent.name)
                    _worked_wk = _worked_by_ag.get(_an, set()) & set(_wk_strs)
                    _real_off = _active - len(_worked_wk)

                    # --- Too many OFF days: inject 1 work slot on the earliest eligible OFF day ---
                    if _real_off > _exp_off:
                        _off_cands = [
                            _d for _d in _wk_strs
                            if _d not in _worked_wk
                            and date.fromisoformat(_d) not in c10_sunday_dates
                            and date.fromisoformat(_d) not in special_sunday_dates
                        ]
                        _off_cands = sorted(
                            _off_cands,
                            key=lambda _d: (
                                -sum(
                                    1
                                    for _base_name in base_agent_names
                                    if _d not in _worked_by_ag.get(_base_name, set())
                                ),
                                _d,
                            ),
                        )
                        for _date_str in _off_cands[:_real_off - _exp_off]:
                            _avail = sorted(
                                _slots_by_day.get(_date_str, set())
                                - _slots_by_ag_day.get((_an, _date_str), set())
                            )
                            if len(_avail) >= 4:
                                _block = []
                                for _idx in range(0, len(_avail) - 3):
                                    _candidate = _avail[_idx:_idx + 4]
                                    if all(_candidate[i] - _candidate[i - 1] == 60 for i in range(1, len(_candidate))):
                                        _block = _candidate
                                        break
                                if not _block:
                                    _block = _avail[:4]
                            elif _avail:
                                _block = list(_avail)
                            else:
                                _block = [8 * 60, 9 * 60, 10 * 60, 11 * 60]

                            for _chosen in _block:
                                schedule.append({
                                    "plan_id": plan_id,
                                    "date": _date_str,
                                    "hour": int(_chosen),
                                    "agent_name": _an,
                                    "task_name": task_names[0] if task_names else "TRAVAIL",
                                    "slot_type": "work",
                                })
                                _slots_by_ag_day[(_an, _date_str)].add(_chosen)
                                _slots_by_day[_date_str].add(_chosen)
                                worked_hours[_an] = worked_hours.get(_an, 0.0) + 1.0
                            _worked_by_ag[_an].add(_date_str)
                            worked_days_count[_an] = len(_worked_by_ag[_an])
                            _any_fix = True

                    # --- Too few OFF days: remove agent work from 1 day to create an OFF ---
                    elif _real_off < _exp_off:
                        # Prefer planned-OFF days that were forced to work first
                        _planned_off_wds = off_map.get(_wk, {}).get(_an, set())
                        _forced_work = [
                            _d for _d in sorted(_worked_wk)
                            if date.fromisoformat(_d).weekday() in _planned_off_wds
                            and date.fromisoformat(_d) not in c10_sunday_dates
                            and date.fromisoformat(_d) not in special_sunday_dates
                        ]
                        # Fall back to the day with the fewest agent slots (least impact)
                        _other_work = sorted(
                            [_d for _d in _worked_wk if _d not in _forced_work
                             and date.fromisoformat(_d) not in c10_sunday_dates
                             and date.fromisoformat(_d) not in special_sunday_dates],
                            key=lambda _d: len(_slots_by_ag_day.get((_an, _d), set())),
                        )
                        _removal_cands = _forced_work + _other_work
                        for _date_str in _removal_cands[:_exp_off - _real_off]:
                            _rows_to_remove = [
                                _r for _r in schedule
                                if ((_r.get("slot_type") == "work" or _r.get("slot_type") == "break")
                                    and str(_r.get("agent_name") or "") == _an
                                    and str(_r.get("date") or "") == _date_str)
                            ]
                            if not _rows_to_remove:
                                continue
                            _n_removed = len(_rows_to_remove)
                            schedule = [
                                _r for _r in schedule
                                if not (
                                    ((_r.get("slot_type") == "work" or _r.get("slot_type") == "break")
                                     and str(_r.get("agent_name") or "") == _an
                                     and str(_r.get("date") or "") == _date_str)
                                )
                            ]
                            _worked_by_ag[_an].discard(_date_str)
                            _slots_by_ag_day[(_an, _date_str)] = set()
                            worked_hours[_an] = max(0.0, worked_hours.get(_an, 0.0) - _n_removed)
                            worked_days_count[_an] = len(_worked_by_ag[_an])
                            _any_fix = True
                            break  # Process one day per agent per sweep

            if not _any_fix:
                break  # Convergence reached

    # Verrou mensuel C2 final: agents de base a max 10 OFF/mois strictement.
    if c3_weekly_off:
        _monthly_max_iterations = 120
        for _monthly_sweep in range(_monthly_max_iterations):
            _worked_dates_by_agent: Dict[str, Set[str]] = defaultdict(set)
            for _row in schedule:
                if _row.get("slot_type") != "work":
                    continue
                _agent_name = str(_row.get("agent_name") or "")
                _date_str = str(_row.get("date") or "")
                if _agent_name in base_agent_names and _date_str:
                    _worked_dates_by_agent[_agent_name].add(_date_str)

            _monthly_progress = False
            for _agent in base_agents:
                _agent_name = str(_agent.name)
                _off_dates = [
                    _date_str
                    for _date_str in month_dates_str
                    if _date_str not in _worked_dates_by_agent.get(_agent_name, set())
                ]
                _excess_off = len(_off_dates) - 10
                if _excess_off <= 0:
                    continue

                _off_dates = sorted(
                    [
                        _date_str for _date_str in _off_dates
                        if date.fromisoformat(_date_str) not in c10_sunday_dates
                        and date.fromisoformat(_date_str) not in special_sunday_dates
                    ],
                    key=lambda _date_str: (
                        -sum(
                            1
                            for _other_agent in base_agents
                            if _date_str not in _worked_dates_by_agent.get(str(_other_agent.name), set())
                        ),
                        _date_str,
                    ),
                )

                for _date_str in _off_dates[:_excess_off]:
                    _block = _pick_monthly_c2_repair_block(
                        schedule,
                        _date_str,
                        _agent_name,
                    )
                    if not _block:
                        continue

                    _day_rows = [
                        row for row in schedule
                        if row.get("slot_type") == "work" and str(row.get("date") or "") == _date_str
                    ]
                    _task_fallback = task_names[0] if task_names else "TRAVAIL"
                    for _hour in _block:
                        schedule.append(
                            {
                                "plan_id": plan_id,
                                "date": _date_str,
                                "hour": int(_hour),
                                "agent_name": _agent_name,
                                "task_name": _pick_reassignment_task_name(_day_rows, int(_hour), _task_fallback),
                                "slot_type": "work",
                            }
                        )
                    worked_hours[_agent_name] = worked_hours.get(_agent_name, 0.0) + float(len(_block))
                    _worked_dates_by_agent[_agent_name].add(_date_str)
                    worked_days_count[_agent_name] = len(_worked_dates_by_agent[_agent_name])
                    _monthly_progress = True

            if not _monthly_progress:
                # Retry de secours: si un agent reste >10 OFF, injecter 1 jour de travail
                # sur le prochain OFF eligible, meme avec bloc synthetique.
                for _agent in base_agents:
                    _agent_name = str(_agent.name)
                    _off_dates = [
                        _date_str
                        for _date_str in month_dates_str
                        if _date_str not in _worked_dates_by_agent.get(_agent_name, set())
                        and date.fromisoformat(_date_str) not in c10_sunday_dates
                        and date.fromisoformat(_date_str) not in special_sunday_dates
                    ]
                    if len(_off_dates) <= 10:
                        continue

                    _date_str = sorted(_off_dates)[0]
                    _block = [8 * 60, 9 * 60, 10 * 60, 11 * 60]
                    _task_fallback = task_names[0] if task_names else "TRAVAIL"
                    for _hour in _block:
                        schedule.append(
                            {
                                "plan_id": plan_id,
                                "date": _date_str,
                                "hour": int(_hour),
                                "agent_name": _agent_name,
                                "task_name": _task_fallback,
                                "slot_type": "work",
                            }
                        )
                    worked_hours[_agent_name] = worked_hours.get(_agent_name, 0.0) + 4.0
                    _worked_dates_by_agent[_agent_name].add(_date_str)
                    worked_days_count[_agent_name] = len(_worked_dates_by_agent[_agent_name])
                    _monthly_progress = True

            if not _monthly_progress:
                break

        if _monthly_sweep >= (_monthly_max_iterations - 1) and emit_alerts:
            alerts.append("C2: max iterations atteintes sur verrou mensuel OFF<=10 (C2)")

    # ================================================================== #
    # Cleanup: Remove orphaned breaks (pauses sans travail adjacent)     #
    # Une pause orpheline est une pause qui n'a pas d'heures de travail #
    # avant ou apres sur le meme jour pour le meme agent.               #
    # ================================================================== #
    if c3_weekly_off:
        # Rebuild work slots map from current schedule
        for _cleanup_retry in range(12):
            _final_work_by_ag_day: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
            for _row in schedule:
                if _row.get("slot_type") == "work":
                    _ag = str(_row.get("agent_name") or "")
                    _ds = str(_row.get("date") or "")
                    _hr = int(_row.get("hour", -1))
                    if _ag and _ds and _hr >= 0:
                        _final_work_by_ag_day[(_ag, _ds)].add(_hr)

            _allowed_break_hours: Set[int] = set()
            for _start_m, _end_m in lunch_slots:
                for _minute_slot in range(_start_m, _end_m, 60):
                    _allowed_break_hours.add(_minute_slot)

            _breaks_to_keep: Set[Tuple[str, str, int]] = set()
            _breaks_per_agent_day: Dict[Tuple[str, str], int] = defaultdict(int)
            _breaks_per_hour_day: Dict[Tuple[str, int], int] = defaultdict(int)
            _schedule_changed = False
            for _row in schedule:
                if _row.get("slot_type") != "break":
                    continue
                _ag = str(_row.get("agent_name") or "")
                _ds = str(_row.get("date") or "")
                _hr = int(_row.get("hour", -1))
                if not _ag or not _ds or _hr < 0:
                    _schedule_changed = True
                    continue
                if _hr not in _allowed_break_hours:
                    _schedule_changed = True
                    continue

                _work_hrs = _final_work_by_ag_day.get((_ag, _ds), set())
                if (_hr - 60) not in _work_hrs or (_hr + 60) not in _work_hrs:
                    _schedule_changed = True
                    continue
                if _breaks_per_agent_day[(_ag, _ds)] >= 1:
                    _schedule_changed = True
                    continue
                if _breaks_per_hour_day[(_ds, _hr)] >= 5:
                    _schedule_changed = True
                    continue
                _breaks_to_keep.add((_ag, _ds, _hr))
                _breaks_per_agent_day[(_ag, _ds)] += 1
                _breaks_per_hour_day[(_ds, _hr)] += 1

            schedule = [
                _r for _r in schedule
                if not (
                    _r.get("slot_type") == "break"
                    and (
                        str(_r.get("agent_name") or ""),
                        str(_r.get("date") or ""),
                        int(_r.get("hour", -1)),
                    ) not in _breaks_to_keep
                )
            ]

            if not _schedule_changed:
                break

    # Recompute worked_hours and worked_days_count from final schedule
    # to ensure consistency after all C2 sweeps and cleanups
    worked_hours = defaultdict(float)
    worked_days_count = defaultdict(int)
    worked_dates_final: Dict[str, Set[str]] = defaultdict(set)
    for _row in schedule:
        if _row.get("slot_type") == "work":
            _ag = str(_row.get("agent_name") or "")
            _ds = str(_row.get("date") or "")
            if _ag and _ds:
                worked_hours[_ag] += 1.0
                worked_dates_final[_ag].add(_ds)
    for _ag, _dates in worked_dates_final.items():
        worked_days_count[_ag] = len(_dates)

    alerts = _compact_alerts(alerts)

    summary = [
        {
            "agent_name": agent.name,
            "assigned_hours": round(worked_hours[agent.name], 2),
            "target_hours": 0 if _is_reinforcement_agent(agent) else agent.monthly_target_hours,
        }
        for agent in all_agents
        if worked_hours[agent.name] > 0
    ]

    return plan_id, schedule, summary, alerts, weekly_diagnostics