"""Run model-written check scripts with limits.

The scripts are written by a model that is shown text a user typed, so they are untrusted code.
Layers, outermost first:
  1. A static check: an import allowlist, no dynamic-execution builtins, no dunder or private
     attributes, no attribute that reaches the operating system or a file (os, sys, load,
     fromfile, lambdify, ...), and no string literal containing a dunder.
  2. A separate interpreter (-I) in an empty temp directory with a scrubbed environment: no
     API keys, no home directory.
  3. A runtime guard on SymPy's string evaluation (sympify, parse_expr and every call that
     passes a string to them), which is otherwise an eval(): only names SymPy defines, no
     attributes, no builtins.
  4. A wall-clock timeout, a memory cap, a CPU limit and a file-size limit.
  5. Where the OS allows it (Linux with unprivileged user namespaces), no network.

What this is NOT: a security boundary. A determined script can still find a way past a Python
level check. Where that matters, run with LEPENSEUR_CHECKS=0 or give the checking worker its own
container without secrets (see SECURITY.md).
"""
from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

ALLOWED_IMPORTS = {"sympy", "numpy", "math", "cmath", "fractions", "decimal", "random",
                   "itertools", "functools", "statistics", "collections"}
BANNED_NAMES = {"__import__", "eval", "exec", "compile", "open", "input", "breakpoint",
                "globals", "locals", "vars", "getattr", "setattr", "delattr"}
# Attributes (and imported names) that reach the OS, read or write files, import a module by name,
# or evaluate text. Real check scripts use none of them.
BANNED_ATTRS = {"os", "sys", "subprocess", "importlib", "builtins", "ctypes", "ctypeslib", "load", "loadtxt",
                "genfromtxt", "fromfile", "tofile", "save", "savetxt", "savez", "savez_compressed", "memmap",
                "f2py", "distutils", "lib", "lookfor", "source", "lambdify", "sympify", "parse_expr",
                "parsing", "utilities", "external", "import_module", "interactive", "plotting", "printing",
                "preview", "codegen", "system", "popen", "spawn", "environ", "getenv", "read", "write"}
# Names SymPy's string evaluation must never resolve, on top of BANNED_NAMES.
EVAL_BANNED_NAMES = BANNED_NAMES | {"type", "object", "super", "classmethod", "staticmethod", "property"}

_RUNNER = """
import ast, sys
_BANNED = {banned!r}
def _vet(code):
    for n in ast.walk(ast.parse(code, mode="eval")):
        if isinstance(n, ast.Attribute):
            raise ValueError("attribute access is not allowed in a SymPy string")
        if isinstance(n, ast.Name) and ("__" in n.id or n.id in _BANNED):
            raise ValueError("the name %r is not allowed in a SymPy string" % n.id)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and "__" in n.value:
            raise ValueError("a double underscore is not allowed in a SymPy string")
src = open(sys.argv[1], encoding="utf-8").read()
if "sympy" in src:
    import sympy.parsing.sympy_parser as _sp
    _orig = _sp.eval_expr
    def eval_expr(code, local_dict, global_dict):
        _vet(code)
        return _orig(code, local_dict, global_dict)
    _sp.eval_expr = eval_expr
exec(compile(src, "check.py", "exec"), {{"__name__": "__main__"}})
"""

_NET_PREFIX: list[str] | None = None


def network_prefix() -> list[str]:
    """`unshare -rn` when this OS lets an unprivileged process drop its network, else nothing."""
    global _NET_PREFIX
    if _NET_PREFIX is None:
        _NET_PREFIX = []
        if sys.platform.startswith("linux") and shutil.which("unshare"):
            try:
                if subprocess.run(["unshare", "-rn", "true"], capture_output=True, timeout=5).returncode == 0:
                    _NET_PREFIX = ["unshare", "-rn"]
            except Exception:
                pass
    return _NET_PREFIX
MAX_OUTPUT = 4000


@dataclass
class SandboxResult:
    ok: bool
    exit_code: int | None
    output: str
    timed_out: bool = False
    blocked: bool = False


def static_check(code: str) -> str | None:
    """Returns a reason to refuse the script, or None if it may run."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"syntax error: {e}"
    # numpy.testing is reached only through its assertion helpers: np.testing.assert_allclose and
    # friends. The rest of that package builds and loads C extensions.
    assertion_uses = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                      and n.attr.startswith("assert_") and isinstance(n.value, ast.Attribute) and n.value.attr == "testing"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods = [node.module or ""] if node.level == 0 else [""]
        else:
            mods = []
        for mod in mods:
            if mod.split(".")[0] not in ALLOWED_IMPORTS:
                return f"import of {mod!r} is not allowed"
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in BANNED_ATTRS:
                    return f"import of {alias.name!r} is not allowed"
                if "testing" in (node.module or "") and not alias.name.startswith("assert_"):
                    return f"import of {alias.name!r} from numpy.testing is not allowed"
        if isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            return f"use of {node.id!r} is not allowed"
        if isinstance(node, ast.Attribute) and (node.attr.startswith("_") or node.attr in BANNED_ATTRS):
            return f"access to {node.attr!r} is not allowed"
        if isinstance(node, ast.Attribute) and node.attr == "testing" and id(node) not in assertion_uses:
            return "numpy.testing may only be used for its assert_ functions"
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value and node.value != "__main__":
            return "a string containing a double underscore is not allowed"
    return None


def _cap_memory_windows(proc: subprocess.Popen, memory_mb: int):
    """Put the process in a Job Object with a per-process memory limit. Returns the job handle."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rt", "wt", "ot")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = 0x100 | 0x2000  # PROCESS_MEMORY | KILL_ON_JOB_CLOSE
    info.ProcessMemoryLimit = memory_mb * 1024 * 1024
    ok = k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    ok = ok and k32.AssignProcessToJobObject(job, wintypes.HANDLE(int(proc._handle)))
    if not ok:
        k32.CloseHandle(job)
        return None
    return (k32, job)


def run_python(code: str, timeout_s: float = 20.0, memory_mb: int = 512) -> SandboxResult:
    reason = static_check(code)
    if reason:
        return SandboxResult(False, None, f"refused: {reason}", blocked=True)

    env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if k in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    # One BLAS thread: per-thread buffers otherwise exceed the memory cap on import numpy.
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        env[var] = "1"
    preexec = None
    if os.name == "posix":
        def preexec():  # noqa: E306
            import resource
            limit = memory_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
            cpu = int(timeout_s) + 5
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
            os.setsid()

    with tempfile.TemporaryDirectory(prefix="lepenseur_check_") as tmp:
        script, runner = os.path.join(tmp, "check.py"), os.path.join(tmp, "run.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(code)
        with open(runner, "w", encoding="utf-8") as f:
            f.write(_RUNNER.format(banned=sorted(EVAL_BANNED_NAMES)))
        proc = subprocess.Popen(
            [*network_prefix(), sys.executable, "-I", "-X", "utf8", runner, script], cwd=tmp, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            preexec_fn=preexec,
        )
        job = _cap_memory_windows(proc, memory_mb) if os.name == "nt" else None
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            out, _ = proc.communicate()
        finally:
            if job:
                job[0].CloseHandle(job[1])
    text = out.decode("utf-8", errors="replace")[-MAX_OUTPUT:]
    if timed_out:
        return SandboxResult(False, None, f"timed out after {timeout_s}s\n{text}", timed_out=True)
    return SandboxResult(proc.returncode == 0, proc.returncode, text)
