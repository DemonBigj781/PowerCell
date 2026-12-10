import ast
import tempfile
from pathlib import Path
tree = ast.parse(Path("main.py").read_text())
node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "read_external_power_alert_sample")
env = {"Path": Path}
exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py", "exec"), env)
read = env[node.name]
with tempfile.TemporaryDirectory() as tmp:
    p = Path(tmp)
    assert read(p) is None
    for d, values in {
        "ACAD": {"type": "Mains", "online": "1"},
        "BAT1": {"type": "Battery", "status": "Charging", "capacity": "65"},
        "hid_battery": {"type": "Battery", "status": "Discharging", "capacity": "18"},
    }.items():
        (p/d).mkdir()
        for k,v in values.items(): (p/d/k).write_text(v)
    assert read(p)=={"online":True,"status":"Charging","capacity":65}
    (p/"ACAD"/"online").write_text("0")
    (p/"BAT1"/"status").write_text("Discharging")
    assert read(p)=={"online":False,"status":"Discharging","capacity":65}
    (p/"ACAD"/"online").unlink()
    assert read(p) is None
print("PASS synthetic sysfs tests")
