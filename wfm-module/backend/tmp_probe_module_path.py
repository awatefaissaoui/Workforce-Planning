import inspect
import app.planner as p

print("planner_file", p.__file__)
src = inspect.getsource(p.generate_schedule)
print("has_extra_marker", "base 8h + extra" in src)
print("has_old_raise_text", "C2 impossible (cible" in src)
print("has_new_soft_text", "C2 Bloc 5: cible" in src)
