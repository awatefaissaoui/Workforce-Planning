import inspect
import app.main as m
src = inspect.getsource(m.build_plan)
print('has_build_timeout', 'build_timeout_sec' in src)
print('has_408', 'status_code=408' in src)
print('has_extra_hours', 'extra_hours_per_agent' in src)
