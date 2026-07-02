import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker


def _has_seed_data(db_path: Path) -> bool:
    if not db_path.exists() or db_path.stat().st_size == 0:
        return False
    try:
        con = sqlite3.connect(str(db_path))
        cur = con.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='agents'")
        has_agents_table = cur.fetchone() is not None
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'")
        has_tasks_table = cur.fetchone() is not None
        if not has_agents_table and not has_tasks_table:
            con.close()
            return False

        agents_count = cur.execute("SELECT COUNT(*) FROM agents").fetchone()[0] if has_agents_table else 0
        tasks_count = cur.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] if has_tasks_table else 0
        con.close()
        return (agents_count + tasks_count) > 0
    except Exception:
        return False


def _resolve_db_path() -> Path:
    backend_dir = Path(__file__).resolve().parent.parent
    backend_db = backend_dir / "wfm_planner.db"
    legacy_workspace_db = backend_dir.parent.parent / "wfm_planner.db"

    # Keep backend-local DB as default, but automatically reuse the legacy
    # workspace DB when it already contains imported agents/tasks.
    if _has_seed_data(legacy_workspace_db) and not _has_seed_data(backend_db):
        return legacy_workspace_db
    return backend_db


DATABASE_URL = f"sqlite:///{_resolve_db_path().as_posix()}"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
