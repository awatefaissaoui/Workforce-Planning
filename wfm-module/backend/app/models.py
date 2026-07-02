from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from datetime import datetime

from .database import Base

agent_task_table = Table(
    "agent_task",
    Base.metadata,
    Column("agent_id", ForeignKey("agents.id"), primary_key=True),
    Column("task_id", ForeignKey("tasks.id"), primary_key=True),
)


class Agent(Base):
    __tablename__ = "agents"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False, index=True)
    max_end_hour = Column(Integer, nullable=True)
    monthly_target_hours = Column(Integer, default=160)

    tasks = relationship("Task", secondary=agent_task_table, back_populates="agents")


class Task(Base):
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False, index=True)
    color = Column(String, default="#4C78A8")
    min_start_agents = Column(Integer, default=0)
    min_end_agents = Column(Integer, default=0)
    fixed_windows = Column(JSON, nullable=True)

    agents = relationship("Agent", secondary=agent_task_table, back_populates="tasks")


class DemandProfile(Base):
    __tablename__ = "demand_profiles"
    __table_args__ = (UniqueConstraint("task_id", "day_of_week", "hour", name="uq_demand_cell"),)

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False)
    day_of_week = Column(Integer, nullable=False)
    hour = Column(Integer, nullable=False)
    percent_required = Column(Float, default=0.0)


class PlanningConfig(Base):
    __tablename__ = "planning_config"

    id = Column(Integer, primary_key=True)
    month = Column(Integer, nullable=False)
    year = Column(Integer, nullable=False)
    off_days_per_week = Column(Integer, default=2)
    max_lunch_breaks = Column(Integer, default=3)
    week_start = Column(String, default="Monday")
    working_days = Column(JSON, nullable=False)
    day_hours = Column(JSON, nullable=False)
    shift_options = Column(JSON, nullable=False)
    peak_hours = Column(JSON, nullable=True)
    lunch_slots = Column(JSON, nullable=True)
    total_month_hours = Column(Integer, nullable=True)
    lunch_required = Column(Boolean, default=True)


class ScheduleEntry(Base):
    __tablename__ = "schedule_entries"

    id = Column(Integer, primary_key=True)
    plan_id = Column(String, index=True)
    date = Column(String, index=True)
    hour = Column(Integer, index=True)
    agent_name = Column(String, index=True)
    task_name = Column(String, nullable=False)
    slot_type = Column(String, default="work")


class PlanHistory(Base):
    __tablename__ = "plan_history"

    id = Column(Integer, primary_key=True)
    plan_id = Column(String, unique=True, index=True, nullable=False)
    generated_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    month = Column(Integer, nullable=False)
    year = Column(Integer, nullable=False)
    agents_count = Column(Integer, default=0)
    tasks_count = Column(Integer, default=0)
    alerts_count = Column(Integer, default=0)
    config_snapshot = Column(JSON, nullable=True)
