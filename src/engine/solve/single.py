"""engine.solve.single — solve a built model and extract results."""
import sys

import pyomo.environ as pyo

SOLVER = "appsi_highs"


def solver_ready() -> tuple[bool, str]:
    """Is the HiGHS solver usable from this Python? (ok, message)"""
    try:
        ok = bool(pyo.SolverFactory(SOLVER).available(exception_flag=False))
    except Exception as e:                          # noqa: BLE001
        ok, err = False, str(e)
    else:
        err = ""
    if ok:
        return True, ""
    return False, (f"The HiGHS solver is not available in this Python:\n  {sys.executable}\n"
                   "Usually this means the project's virtual environment is not active, or "
                   "highspy is not installed in it. Fix:\n"
                   "  .\\.venv\\Scripts\\Activate.ps1      (Windows; macOS/Linux: source .venv/bin/activate)\n"
                   "  pip install -r requirements.txt\n"
                   + (f"Detail: {err}" if err else ""))


def solve(m, tee=False):
    solver = pyo.SolverFactory(SOLVER)
    return solver.solve(m, tee=tee)
