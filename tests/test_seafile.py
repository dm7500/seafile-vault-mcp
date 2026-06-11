import pytest

from seafile import SeafileError, normalize_path, split_parent_and_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/", "/"),
        ("", "/"),
        ("notes", "/notes"),
        ("/notes/", "/notes"),
        ("//notes//daily//", "/notes/daily"),
        ("  /foo/bar  ", "/foo/bar"),
    ],
)
def test_normalize_path(raw: str, expected: str) -> None:
    assert normalize_path(raw) == expected


def test_split_parent_and_name_nested() -> None:
    assert split_parent_and_name("/notes/2026/budget.md") == ("/notes/2026", "budget.md")


def test_split_parent_and_name_root_level() -> None:
    assert split_parent_and_name("/readme.md") == ("/", "readme.md")


def test_split_parent_and_name_root_raises() -> None:
    with pytest.raises(SeafileError, match="Cannot split root path"):
        split_parent_and_name("/")
