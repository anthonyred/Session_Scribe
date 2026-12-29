import atexit
import gc
import os
import re
import shutil
import subprocess
import sys
import tempfile

# Ensure global test timeout watchdog is active
import tests  # noqa: F401

# Task 0a: Guarantee NO test ever writes to the real %LOCALAPPDATA%\SessionScribe
_TEST_DATA_ROOT = tempfile.mkdtemp(prefix="ss_pytest_appdata_")
os.environ.setdefault("SESSION_SCRIBE_DATA_DIR", os.path.join(_TEST_DATA_ROOT, "SessionScribe"))
if not os.environ.get("_SS_ALLOW_REAL_LOCALAPPDATA"):
    os.environ["LOCALAPPDATA"] = _TEST_DATA_ROOT


def _cleanup_test_appdata() -> None:
    shutil.rmtree(_TEST_DATA_ROOT, ignore_errors=True)


atexit.register(_cleanup_test_appdata)

# Ensure TCL_LIBRARY and TK_LIBRARY are consistently set on Windows
if sys.platform == "win32":
    tcl_dir = os.path.join(sys.base_prefix, "tcl", "tcl8.6")
    tk_dir = os.path.join(sys.base_prefix, "tcl", "tk8.6")
    if os.path.isdir(tcl_dir):
        os.environ["TCL_LIBRARY"] = tcl_dir
    if os.path.isdir(tk_dir):
        os.environ["TK_LIBRARY"] = tk_dir


def pytest_runtest_teardown(item, nextitem):
    """Collect dead Tk/Tcl cycles on the main thread before background threads run."""
    if "tkinter" in sys.modules:
        gc.collect()


def pytest_collection_modifyitems(session, config, items):
    """Mark multi-file pytest runs so Tk UI audit suites isolate cleanly in subprocesses."""
    files = {os.path.normcase(os.path.abspath(str(getattr(it, "path", getattr(it, "fspath", ""))))) for it in items}
    if len(files) > 1 and os.environ.get("_SS_IN_UI_SUBPROC") != "1":
        os.environ["_SS_ISOLATE_DIALOG_SUITES"] = "1"
    else:
        os.environ.pop("_SS_ISOLATE_DIALOG_SUITES", None)


def run_isolated_pytest_suite(test_file_path: str) -> tuple[int, dict[str, str], str]:
    """Run a Tk UI test file once in a fresh subprocess and return (returncode, {test_name: outcome}, output)."""
    env = os.environ.copy()
    env["_SS_IN_UI_SUBPROC"] = "1"
    env.pop("_SS_ISOLATE_DIALOG_SUITES", None)
    cmd = [sys.executable, "-m", "pytest", test_file_path, "-vv", "--tb=short", "-p", "no:faulthandler"]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    outcomes: dict[str, str] = {}
    for line in combined.splitlines():
        m = re.search(r"::([A-Za-z0-9_]+)\s+(PASSED|FAILED|SKIPPED|ERROR)\b", line)
        if m:
            outcomes[m.group(1)] = m.group(2)
    return proc.returncode, outcomes, combined
