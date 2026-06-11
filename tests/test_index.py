import pytest

from index import (
    VaultIndex,
    build_fts_and_query,
    build_fts_or_query,
    build_fts_query,
    decode_text_content,
)


def test_build_fts_and_query_single_token() -> None:
    assert build_fts_and_query("phoenix") == '"phoenix"'


def test_build_fts_and_query_multi_token() -> None:
    assert build_fts_and_query("project phoenix budget") == (
        '"project" "phoenix" "budget"'
    )


def test_build_fts_or_query_multi_token() -> None:
    assert build_fts_or_query("project phoenix budget") == (
        '"project" OR "phoenix" OR "budget"'
    )


def test_build_fts_query_special_characters() -> None:
    assert build_fts_or_query('foo "bar" baz!') == '"foo" OR "bar" OR "baz"'
    assert build_fts_and_query('foo "bar" baz!') == '"foo" "bar" "baz"'


def test_build_fts_query_empty() -> None:
    assert build_fts_and_query("!!!") == '""'
    assert build_fts_and_query("") == '""'


def test_decode_text_content_valid_utf8() -> None:
    assert decode_text_content("hello".encode()) == "hello"


def test_decode_text_content_null_bytes() -> None:
    assert decode_text_content(b"hello\x00world") is None


def test_decode_text_content_invalid_utf8() -> None:
    assert decode_text_content(b"\xff\xfe") is None


@pytest.fixture
def vault_index(tmp_path) -> VaultIndex:
    return VaultIndex(str(tmp_path / "index.db"))


def test_vault_index_round_trip(vault_index: VaultIndex) -> None:
    vault_index.upsert("/notes/a.md", "project phoenix budget details", 100)
    vault_index.upsert("/notes/b.md", "phoenix only", 200)
    vault_index.upsert("/archive/c.md", "project archive", 300)

    exact = vault_index.search("project phoenix")
    assert len(exact) == 1
    assert exact[0].path == "/notes/a.md"
    assert exact[0].match_quality == "exact"

    partial = vault_index.search("phoenix missingterm")
    assert len(partial) == 1
    assert partial[0].path == "/notes/b.md"
    assert partial[0].match_quality == "partial"

    scoped = vault_index.search("project", path_filter="/notes")
    assert len(scoped) == 1
    assert scoped[0].path == "/notes/a.md"

    assert vault_index.count() == 3
    vault_index.remove("/notes/a.md")
    assert vault_index.count() == 2
    assert vault_index.get_modified_time("/notes/a.md") is None
