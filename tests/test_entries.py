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
