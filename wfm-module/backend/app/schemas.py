from typing import Dict, List, Optional, Union

from pydantic import BaseModel, Field


HourValue = Union[int, str]


class TaskCreate(BaseModel):
    name: str
    color: str = "#4C78A8"
    min_start_agents: int = 0
    min_end_agents: int = 0
    fixed_windows: Optional[List[Dict]] = None


class TaskRead(TaskCreate):
    id: int

    class Config:
        from_attributes = True


class TaskUpdate(BaseModel):
    name: str


class AgentCreate(BaseModel):
    name: str
    max_end_hour: Optional[HourValue] = None
    monthly_target_hours: int = 160
    task_ids: List[int] = Field(default_factory=list)


class AgentRead(BaseModel):
    id: int
    name: str
    max_end_hour: Optional[str] = None
    monthly_target_hours: int
    task_ids: List[int] = Field(default_factory=list)


class AgentUpdate(BaseModel):
    task_ids: List[int] = Field(default_factory=list)


class DemandCell(BaseModel):
    task_id: int
    day_of_week: int
    hour: HourValue
    percent_required: float
    min_agents: int = 0


class ExceptionDayConfig(BaseModel):
    day_of_week: int = Field(default=6, ge=0, le=6)
    required_agents: int = Field(default=3, ge=0, le=100)
    start: str = "08:00"
    end: str = "13:00"


class PlanningConfigIn(BaseModel):
    year: int
    month: int
    retry_count: int = Field(default=5, ge=1, le=5)
    generation_timeout_seconds: int = Field(default=140, ge=20, le=140)
    c5_target_avg_hours: float = Field(default=8.0, ge=6.0, le=10.0)
    c5_target_tolerance_hours: float = Field(default=0.5, ge=0.0, le=2.0)
    off_days_per_week: int = Field(default=2, ge=1, le=3)
    max_lunch_breaks: int = Field(default=3, ge=1, le=8)
    week_start: str = "Monday"
    working_days: List[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5])
    day_hours: Dict[int, Dict[str, HourValue]]
    shift_options: List[Dict[str, HourValue]]
    peak_hours: List[HourValue] = Field(default_factory=lambda: [11, 12, 13, 16, 17, 18])
    lunch_slots: List[List[HourValue]] = Field(default_factory=lambda: [[11, 12], [12, 13], [14, 15], [15, 16]])
    total_month_hours: Optional[int] = None
    daily_required_hours: Optional[List[float]] = None
    lunch_required: bool = True
    exception_day: Optional[ExceptionDayConfig] = None
    planning_conditions: Optional[Dict[str, bool]] = None


class GeneratePlanRequest(BaseModel):
    config: PlanningConfigIn
    demand_cells: List[DemandCell]


class ScheduleItem(BaseModel):
    id: Optional[int] = None
    date: str
    hour: str
    time: Optional[str] = None
    agent_name: str
    task_name: str
    slot_type: str


class ScheduleEntryUpdate(BaseModel):
    agent_name: Optional[str] = None
    date: Optional[str] = None
    hour: Optional[HourValue] = None
    task_name: Optional[str] = None
    slot_type: Optional[str] = None


class ScheduleEntryCreate(BaseModel):
    date: str
    hour: HourValue
    agent_name: str
    task_name: str
    slot_type: str = "work"


class ScheduleEntryBulkReplaceRequest(BaseModel):
    entries: List[ScheduleEntryCreate] = Field(default_factory=list)


class AbsenceRequest(BaseModel):
    agent_name: str
    date: str


class AgentSummary(BaseModel):
    agent_name: str
    assigned_hours: float
    target_hours: float


class ConditionCheck(BaseModel):
    condition: str
    label: str
    enabled: bool
    status: str
    details: str


class PlanningDayRow(BaseModel):
    date: str
    per_agent: Dict[str, float] = Field(default_factory=dict)
    generated_total: float = 0
    active_agents: int = 0


class PlanResponse(BaseModel):
    plan_id: str
    generated_at: Optional[str] = None
    schedule: List[ScheduleItem]
    summary: List[AgentSummary]
    planning_rows: Optional[List[PlanningDayRow]] = None
    config_snapshot: Optional[Dict] = None
    alerts: List[str]
    condition_checks: Optional[List[ConditionCheck]] = None
    weekly_diagnostics: Optional[List[str]] = None


class PlanHistoryRead(BaseModel):
    plan_id: str
    generated_at: str
    month: int
    year: int
    agents_count: int
    tasks_count: int
    alerts_count: int
