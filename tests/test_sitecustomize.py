"""bundle/sitecustomize.py, the app's launcher guard (SEC1). Loaded under another name, never as this process's
sitecustomize; the exit itself only ever happens in a child interpreter."""
import ast
import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
GUARD = ROOT / "bundle" / "sitecustomize.py"


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.delenv("BRIEFCASE_MAIN_MODULE", raising=False)  # so loading it here never exits
    spec = importlib.util.spec_from_file_location("parachute_guard_under_test", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("env", [{}, {"BRIEFCASE_MAIN_MODULE": "parachute"}, {"HOME": "/tmp/x"}])
def test_refuse_lets_the_app_s_own_module_through(guard, env):
    assert guard.refuse(env) is None


@pytest.mark.parametrize("module", ["code", "this", "pdb", "", "parachute.x", "Parachute", " parachute",
                                    "parachute\n", "x" * 200])
def test_refuse_stops_any_other_main_module_with_one_line(guard, module):
    why = guard.refuse({"BRIEFCASE_MAIN_MODULE": module})
    assert why.startswith("Parachute: refusing to start: BRIEFCASE_MAIN_MODULE=") and "\n" not in why
    assert len(why) < 160


@pytest.mark.parametrize("module, rc, out", [("this", 78, ""), ("parachute.x", 78, ""), (None, 0, "ran\n"),
                                             ("parachute", 0, "ran\n")])
def test_importing_it_exits_78_with_one_stderr_line_before_anything_else_runs(module, rc, out):
    env = {} if module is None else {"BRIEFCASE_MAIN_MODULE": module}
    code = f"import sys; sys.path.insert(0, {str(GUARD.parent)!r}); import sitecustomize; print('ran')"
    r = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, env=env, timeout=20)
    assert (r.returncode, r.stdout) == (rc, out)
    assert r.stderr.count("\n") == (1 if rc else 0) and ("refusing to start" in r.stderr) == bool(rc)


def test_briefcase_copies_it_to_the_top_of_resources_app():
    """Briefcase copies each `sources` entry to Resources/app/<its name>: so Resources/app/sitecustomize.py."""
    sources = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["briefcase"]["app"]["parachute"]["sources"]
    assert "bundle/sitecustomize.py" in sources and (ROOT / "bundle/sitecustomize.py").is_file()
    assert [Path(s).name for s in sources].count("sitecustomize.py") == 1


def test_it_imports_only_os_and_sys():
    tree = ast.parse(GUARD.read_text())
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                for alias in node.names}
    assert imported == {"os", "sys"} and not any(isinstance(node, ast.ImportFrom) for node in ast.walk(tree))
