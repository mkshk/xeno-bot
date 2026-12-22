import pytest

from ael.diagnostics import CompileError
from ael.lexer import T, tokenize


def kinds(src):
    return [t.kind for t in tokenize(src)][:-1]


def test_keywords_identifiers_and_contextual_words():
    toks = tokenize("workflow input step timeout")
    assert [(t.kind, t.text) for t in toks[:-1]] == [
        (T.KEYWORD, "workflow"), (T.IDENT, "input"), (T.KEYWORD, "step"), (T.IDENT, "timeout")]


def test_numbers_and_durations():
    toks = tokenize("1_000 2.5 250ms 30s 5m 2h 1d")
    assert toks[0].value == 1000 and toks[1].value == 2.5
    assert [t.value for t in toks[2:7]] == [250, 30_000, 300_000, 7_200_000, 86_400_000]
    assert all(t.kind is T.DURATION for t in toks[2:7])


def test_bad_duration_unit():
    with pytest.raises(CompileError) as exc:
        tokenize("10weeks")
    assert exc.value.diagnostic.code == "E0004"


def test_operators_and_punctuation():
    assert kinds("a == b != c <= d >= e -> f? @ ;") == [
        T.IDENT, T.OP, T.IDENT, T.OP, T.IDENT, T.OP, T.IDENT, T.OP, T.IDENT, T.ARROW, T.IDENT,
        T.QUESTION, T.AT, T.SEMI]


def test_comments_are_skipped():
    assert kinds("a // x\n# y\n/* z\n */ b") == [T.IDENT, T.IDENT]


def test_unterminated_block_comment():
    with pytest.raises(CompileError) as exc:
        tokenize("/* never closed")
    assert exc.value.diagnostic.code == "E0003"


def test_string_escapes_and_interpolation():
    tok = tokenize(r'"a\n\"b\" \${x} ${input.name}!"')[0]
    parts = tok.value
    assert parts[0].text == 'a\n"b" ${x} ' and not parts[0].is_expr
    assert parts[1].is_expr and parts[1].text == "input.name"
    assert parts[2].text == "!"


def test_triple_quoted_string_is_dedented():
    tok = tokenize('"""\n    line one\n      line two\n    """')[0]
    assert "".join(p.text for p in tok.value) == "line one\n  line two"


def test_triple_quoted_string_dedents_around_interpolation():
    tok = tokenize('"""\n    Hello ${name},\n      read ${doc}\n    """')[0]
    assert [(p.text, p.is_expr) for p in tok.value] == [
        ("Hello ", False), ("name", True), (",\n  read ", False), ("doc", True)]


@pytest.mark.parametrize("src,code", [
    ('"open', "E0002"),
    (r'"\q"', "E0005"),
    ('"${unclosed"', "E0006"),
    ("a ! b", "E0001"),
    ("a && b", "E0001"),
])
def test_lexer_errors(src, code):
    with pytest.raises(CompileError) as exc:
        tokenize(src)
    assert exc.value.diagnostic.code == code


def test_spans_are_one_based():
    toks = tokenize("a\n  bb")
    assert (toks[1].span.line, toks[1].span.col, toks[1].span.end_col) == (2, 3, 5)
