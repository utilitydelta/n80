import subprocess

import pytest

from n80 import entries

RUST = '''/// Decides when a batch is sealed.
/// Second line.
pub fn seal(size: usize) -> bool {
    // Too small to be worth a write.
    if size < 10 {
        // nested, stays out
        return false;
    }
    true
}

pub fn bare() {}

pub struct Undocumented;
'''


@pytest.fixture
def root(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    (tmp_path / "a.rs").write_text(RUST)
    (tmp_path / "b.rs").write_text("/// Alone.\npub const X: u8 = 1;\n")
    return tmp_path


def test_one_entry_per_function_and_no_code(root):
    """Runs the real c80: its output format is the thing most likely to change under us."""
    found = entries.code_entries(root, ["a.rs", "b.rs"])
    seal, bare = found["a.rs"]
    assert (seal.line, seal.title, seal.summary) == (3, "pub fn seal(size: usize) -> bool", "Decides when a batch is sealed.")
    assert "Second line." in seal.text and "Too small to be worth a write." in seal.text
    assert "nested" not in seal.text and "return false" not in seal.text
    assert bare.title == "pub fn bare()"
    assert [e.summary for e in found["b.rs"]] == ["Alone."]
    assert list(entries.code_entries(root, ["b.rs"])) == ["b.rs"]


def test_a_file_c80_cannot_read_is_absent_from_the_result(root):
    assert list(entries.code_entries(root, ["a.rs", "missing.rs"])) == ["a.rs"]


def test_an_old_c80_is_refused_by_name(root, monkeypatch):
    monkeypatch.setattr(entries, "C80_MINIMUM", (99, 0, 0))
    with pytest.raises(entries.C80Unusable, match="c80 99.0.0 or later"):
        entries.check_c80()


@pytest.mark.parametrize("reply", ['{"result": {"file": "a.rs", "symbols": []}}', '{"result": {"file": "/elsewhere/a.rs", "symbols": [], "truncated": false}}', "not json"])
def test_an_odd_reply_is_a_failure_of_these_files_and_nothing_else(root, monkeypatch, reply):
    monkeypatch.setattr(entries, "_c80", lambda *a, **k: subprocess.CompletedProcess(a, 0, reply, ""))
    with pytest.raises(entries.ExtractionFailed):
        entries.code_entries(root, ["a.rs"])


def test_test_code_is_marked_and_the_rest_is_not(root):
    """Needs a c80 newer than 0.10.0."""
    assert entries.marks_tests(), "this c80 does not mark tests"
    (root / "c.rs").write_text("fn real() {}\n\n#[cfg(test)]\nmod tests {\n    fn helper() {}\n    #[test]\n    fn checks() {}\n}\n")
    found = entries.code_entries(root, ["c.rs"])["c.rs"]
    assert [(e.title, e.test) for e in found] == [("fn real()", False), ("fn helper()", True), ("fn checks()", True)]


@pytest.fixture
def two_c80s(tmp_path, monkeypatch):
    """One on PATH and one for the config to name. Each answers with its own name and the runtime folder it was given."""
    for name, says in (("bin/c80", "installed"), ("built/c80", "isTest")):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text(f'#!/bin/sh\necho "{says} ${{C80_RUNTIME_DIR:-shared}}"\n')
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:/usr/bin:/bin")
    monkeypatch.setenv("N80_STATE", str(tmp_path / "state"))
    monkeypatch.delenv("C80_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(entries, "_marks", False)
    yield tmp_path
    entries.use_c80("")


def test_a_c80_from_the_config_is_used_with_daemons_of_its_own(two_c80s):
    """c80 reuses a running daemon of the same version, whichever build it came from."""
    assert entries._c80("x").stdout == "installed shared\n" and not entries.marks_tests()
    entries.use_c80(str(two_c80s / "built/c80"))
    assert entries._c80("x").stdout == f"isTest {two_c80s}/state/c80\n" and entries.marks_tests()
    entries.use_c80("")
    assert not entries.marks_tests(), "remembered from the other c80"


def test_a_function_holds_its_doc_and_the_top_level_comments_of_its_body(root):
    [seal, _] = entries.code_entries(root, ["a.rs"])["a.rs"]
    assert seal.text == ("Decides when a batch is sealed.\nSecond line.\npub fn seal(size: usize) -> bool\n"
                         "Too small to be worth a write.")


def test_each_entry_knows_what_it_is(root):
    (root / "d.rs").write_text("/// A.\npub struct S {\n    /// B.\n    pub f: u8,\n}\n\nimpl S {\n    pub fn m(&self) {}\n}\n\n"
                               "/// C.\npub enum E {\n    /// D.\n    V,\n}\n\n/// F.\npub trait T {}\n\n/// G.\npub const K: u8 = 1;\n\nfn free() {}\n")
    found = entries.code_entries(root, ["d.rs"])["d.rs"]
    assert [e.symbol for e in sorted(found)] == ["struct", "field", "method", "enum", "field", "trait", "constant", "function"]


def test_a_c80_that_does_not_mark_tests_leaves_them_unknown(root, monkeypatch):
    monkeypatch.setattr(entries, "marks_tests", lambda: False)
    assert [e.test for e in entries.code_entries(root, ["a.rs"])["a.rs"]] == [None, None]
