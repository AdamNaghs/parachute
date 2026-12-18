"""The app's launcher guard: Briefcase copies this file to Parachute.app/Contents/Resources/app/sitecustomize.py
(pyproject `sources`). Briefcase's launcher runs the module named by BRIEFCASE_MAIN_MODULE in place of the app's
(MainModule = parachute), inside the signed app with its grants, so any other module could run as Parachute. Python
imports sitecustomize while it starts (site, before the .pth files and the main module), so this stops it first.
stdlib only: nothing from parachute, nothing heavy. scripts/build_app.sh checks it in the signed app."""
import os
import sys

REFUSED = 78  # EX_CONFIG


def refuse(env) -> str | None:
    """The one stderr line if env picks a main module other than the app's own; None if it doesn't."""
    module = env.get("BRIEFCASE_MAIN_MODULE")
    if module is None or module == "parachute":
        return None
    return f"Parachute: refusing to start: BRIEFCASE_MAIN_MODULE={module[:60]!r} isn't allowed"


_why = refuse(os.environ)
if _why:
    sys.stderr.write(_why + "\n")
    sys.stderr.flush()
    os._exit(REFUSED)  # not sys.exit: site would turn SystemExit into exit 1, and nothing else may run
