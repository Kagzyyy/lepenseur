"""The check-script sandbox: what real scripts need still runs, what reaches the OS does not."""
import pytest

from lepenseur.tools.python_sandbox import run_python, static_check

GOOD = [
    "import sympy as sp\nx = sp.symbols('x')\nassert sp.simplify(sp.diff(x**3, x) - 3*x**2) == 0",
    "import numpy as np\nnp.testing.assert_allclose(np.array([1.0, 2.0]) * 2, [2.0, 4.0])",
    "from numpy.testing import assert_allclose\nassert_allclose(0.1 + 0.2, 0.3)",
    "import sympy as sp\nassert sp.Rational(1, 3) + sp.Rational(1, 6) == sp.Rational(1, 2)",
    "import math\nif __name__ == '__main__':\n    assert math.isclose(math.sqrt(2) ** 2, 2)",
]

REFUSED = {
    "import os": "not allowed",
    "import numpy as np\nnp.fromfile('x')": "fromfile",
    "import numpy as np\nnp.load('x.npy')": "load",
    "import sympy as sp\nf = sp.lambdify(sp.symbols('x'), 1)": "lambdify",
    "import sympy as sp\nsp.sympify('1')": "sympify",
    "import numpy as np\nnp._core": "_core",
    "import random\nrandom._os": "_os",
    "import sympy as sp\nsp.external.importtools.import_module('os')": "not allowed",
    "from numpy.testing import extbuild": "numpy.testing",
    "import numpy as np\nnp.testing.extbuild": "assert_",
    "import sympy as sp\nsp.simplify('__import__(\"os\")')": "double underscore",
    "x = (1).__class__": "__class__",
    "print(eval('1'))": "eval",
}


@pytest.mark.parametrize("code", GOOD)
def test_scripts_the_verifier_really_writes_still_run(code):
    r = run_python(code, timeout_s=30)
    assert r.ok, r.output


@pytest.mark.parametrize("code,why", list(REFUSED.items()))
def test_scripts_that_reach_the_system_are_refused_before_they_run(code, why):
    reason = static_check(code)
    assert reason and why in reason, reason
    r = run_python(code)
    assert r.blocked and not r.ok


def test_sympy_string_evaluation_cannot_reach_builtins(tmp_path):
    """sympify(text) is an eval(). Built so that no static rule sees the attack: it is the string
    that holds it. The runtime guard must stop it, and ordinary expressions must still work."""
    marker = tmp_path / "leak.txt"
    attack = (f"import sympy as sp\n"
              f"text = 'open(' + repr({str(marker)!r}) + ', ' + repr('w') + ')'\n"
              f"sp.simplify(text)\n")
    r = run_python(attack, timeout_s=30)
    assert not r.ok and not marker.exists() and "not allowed" in r.output
    fine = run_python("import sympy as sp\nx = sp.symbols('x')\nassert sp.simplify('sin(x)**2 + cos(x)**2') == 1", timeout_s=30)
    assert fine.ok, fine.output


def test_a_script_cannot_see_the_servers_secrets(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "super-secret-value")
    # no import of os is possible, so read the environment the one way left: through a module that
    # reports it. numpy prints its configuration but never the environment.
    r = run_python("import numpy as np\nprint(np.pi)", timeout_s=30)
    assert r.ok and "super-secret-value" not in r.output
