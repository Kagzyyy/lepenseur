"""Models write LaTeX inside JSON and often forget to double the backslashes."""
from lepenseur.harness.loop import extract_json

BS = chr(92)   # one backslash, spelled out so this file has no escaping puzzles


def test_single_backslash_latex_is_repaired():
    raw = '{"a": "one' + BS + 'ntwo $' + BS + 'frac{1}{n} ' + BS + 'sum x_i$, $' + BS + 'theta ' + BS + 'to ' + BS + 'nu$, ' \
          + BS + '{x' + BS + '}"}'
    out = extract_json(raw)["a"]
    assert out == "one\ntwo $" + BS + "frac{1}{n} " + BS + "sum x_i$, $" + BS + "theta " + BS + "to " + BS + "nu$, " \
        + BS + "{x" + BS + "}"


def test_correct_json_escapes_are_left_alone():
    raw = '{"b": "$' + BS + BS + 'beta$ ' + BS + '"q' + BS + '" tab' + BS + 'tx caf' + BS + 'u00e9 $' + BS + 'underline{x}$"}'
    out = extract_json(raw)["b"]
    assert out == "$" + BS + 'beta$ "q" tab\tx café $' + BS + "underline{x}$"
