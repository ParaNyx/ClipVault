"""Windows console-flash guard: every child process spawn in tools/*.py
must be windowless, or a console-subsystem child (python/ffmpeg/ffprobe/
opencode-cli) of a console-less server flashes a visible console window.

Rule (AST scan): every subprocess.run / subprocess.Popen call site passes
creationflags=. The value must be the shared NO_WINDOW_FLAGS
(clip_common: CREATE_NO_WINDOW on Windows, 0 elsewhere), except for the
two allowlisted detached-updater handoffs below, which pass their own
`flags` variable built from CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS:
a detached process has no console by construction, and CREATE_NO_WINDOW
must not be stacked on DETACHED_PROCESS/CREATE_NEW_CONSOLE semantics.

Also guards: no shell=True and no os.system anywhere in tools/*.py
(token-scan source text, so comments mentioning the words in prose
describing the ban do not need special-casing - keep such prose free of
the literal call forms).
"""
import ast
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

from clip_common import NO_WINDOW_FLAGS  # noqa: E402

# (file, enclosing function) -> why it does not use NO_WINDOW_FLAGS.
DETACHED_ALLOWLIST = {
    ("apply_update.py", "launch_server"):
        "detached server relaunch: CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS, "
        "no console by construction",
    ("serve_index.py", "_start_update_apply_locked"):
        "detached updater handoff: CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS, "
        "no console by construction",
}


def _enclosing_function(funcs, lineno):
    best, best_size = "<module>", None
    for f in funcs:
        if f.lineno <= lineno <= (f.end_lineno or f.lineno):
            size = (f.end_lineno or f.lineno) - f.lineno
            if best_size is None or size < best_size:
                best, best_size = f.name, size
    return best


def _scan():
    """Yield (filename, lineno, funcname, kind, creationflags_value_node,
    has_shell_true) for every subprocess.run/Popen call in tools/*.py."""
    sites = []
    for path in sorted(TOOLS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        funcs = [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if not (isinstance(f, ast.Attribute)
                    and isinstance(f.value, ast.Name)
                    and f.value.id == "subprocess"
                    and f.attr in ("run", "Popen")):
                continue
            kws = {k.arg: k.value for k in node.keywords if k.arg}
            shell_true = (
                "shell" in kws
                and isinstance(kws["shell"], ast.Constant)
                and kws["shell"].value is True)
            sites.append((path.name, node.lineno,
                          _enclosing_function(funcs, node.lineno),
                          f.attr, kws.get("creationflags"), shell_true))
    return sites


class TestNoWindowSubprocessGuard(unittest.TestCase):
    def test_no_window_flags_value(self):
        self.assertEqual(NO_WINDOW_FLAGS,
                         getattr(subprocess, "CREATE_NO_WINDOW", 0)
                         if os.name == "nt" else 0)
        if os.name == "nt":
            self.assertEqual(NO_WINDOW_FLAGS, 0x08000000)
            self.assertTrue(NO_WINDOW_FLAGS)

    def test_every_spawn_passes_creationflags(self):
        sites = _scan()
        self.assertTrue(sites, "expected subprocess call sites in tools/*.py")
        missing = [f"{fn}:{ln} ({enc}) subprocess.{kind} lacks creationflags"
                   for fn, ln, enc, kind, cf, _s in sites if cf is None]
        self.assertEqual(missing, [], "\n".join(missing))

    def test_shared_constant_used_except_detached_allowlist(self):
        for fn, ln, enc, kind, cf, _s in _scan():
            if (fn, enc) in DETACHED_ALLOWLIST:
                # Allowlisted detached handoff: still creationflags=..., but
                # a local `flags` variable, never NO_WINDOW_FLAGS itself.
                self.assertIsNotNone(cf, f"{fn}:{ln} allowlisted site lost creationflags")
                self.assertFalse(
                    isinstance(cf, ast.Name) and cf.id == "NO_WINDOW_FLAGS",
                    f"{fn}:{ln} detached handoff must not stack CREATE_NO_WINDOW")
                src = (TOOLS / fn).read_text(encoding="utf-8")
                self.assertIn("DETACHED_PROCESS", src)
            else:
                self.assertTrue(
                    isinstance(cf, ast.Name) and cf.id == "NO_WINDOW_FLAGS",
                    f"{fn}:{ln} ({enc}) subprocess.{kind} must pass "
                    f"creationflags=NO_WINDOW_FLAGS")

    def test_allowlist_sites_still_exist(self):
        sites = {(fn, enc) for fn, _ln, enc, _k, _cf, _s in _scan()}
        for key, why in DETACHED_ALLOWLIST.items():
            self.assertIn(key, sites, f"stale allowlist entry {key}: {why}")

    def test_no_shell_true_or_os_system(self):
        for path in sorted(TOOLS.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                # os.system(...) call
                if (isinstance(node.func, ast.Attribute)
                        and node.func.attr == "system"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "os"):
                    self.fail(f"{path.name}:{node.lineno} os.system is forbidden")
                for kw in node.keywords:
                    if (kw.arg == "shell" and isinstance(kw.value, ast.Constant)
                            and kw.value.value is True):
                        self.fail(f"{path.name}:{node.lineno} shell=True is forbidden")


if __name__ == "__main__":
    unittest.main()
