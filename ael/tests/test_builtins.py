import pytest

from ael import types as ty
from ael.builtins import BUILTINS


def call(name, *args):
    return BUILTINS[name].impl(*args)


def rule(name, *types):
    return BUILTINS[name].rule(list(types))


def test_implementations():
    assert call("join", ["a", 1, True], ", ") == "a, 1, True"
    assert call("default", None, 3) == 3 and call("default", 0, 3) == 0
    assert call("present", None) is False
    assert call("unique", [3, 1, 3, 2, 1]) == [3, 1, 2]
    assert call("flatten", [[1], [2, 3]]) == [1, 2, 3]
    assert call("first", []) is None and call("last", [1, 2]) == 2
    assert call("extension", "/a/b.TXT") == "txt" and call("extension", "/a/.bashrc") == ""
    assert call("join_path", "/a", "b", "c.txt") == "/a/b/c.txt"
    assert call("round", 2.567, 1) == 2.6 and call("round", 2.5) == 2
    assert call("str", None) == "null" and call("str", False) == "false"


def test_type_rules():
    assert rule("len", ty.ListT(ty.INT)) == ty.INT
    assert isinstance(rule("len", ty.INT), str)
    assert rule("first", ty.ListT(ty.STRING)) == ty.Opt(ty.STRING)
    assert rule("default", ty.Opt(ty.INT), ty.INT) == ty.INT
    assert isinstance(rule("default", ty.INT, ty.INT), str)  # never null: default() is pointless
    assert rule("sum", ty.ListT(ty.FLOAT)) == ty.FLOAT
    assert isinstance(rule("sum", ty.ListT(ty.STRING)), str)
    assert rule("flatten", ty.ListT(ty.ListT(ty.INT))) == ty.ListT(ty.INT)
    assert rule("round", ty.FLOAT) == ty.INT and rule("round", ty.FLOAT, ty.INT) == ty.FLOAT


@pytest.mark.parametrize("name", sorted(BUILTINS))
def test_every_builtin_documented(name):
    b = BUILTINS[name]
    assert b.signature.startswith(name + "(") and b.doc
