"""Restarts of failed jobs, keyword generation, small helpers, access control."""
from datetime import datetime
from types import SimpleNamespace

import pytest

INP = "! B3LYP def2-SVP Opt\n\n* xyz 0 1\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n*\n"


def fake_parser(**kw):
    base = dict(scf_failed=False, opt_maxcycles=False, cycle=0, imag_freqs=[])
    base.update(kw)
    return SimpleNamespace(**base)


def test_retry_names(ob, tmp_path):
    ob.manager.settings.update(autoretry=True, maxretry=2)
    assert ob.next_retry_name(str(tmp_path), "mol.inp") == "mol_retry1.inp"
    assert ob.next_retry_name(str(tmp_path), "mol_retry1.inp") == "mol_retry2.inp"
    assert ob.next_retry_name(str(tmp_path), "mol_retry2.inp") is None       # limit reached
    (tmp_path / "mol_retry1.inp").write_text("")
    assert ob.next_retry_name(str(tmp_path), "mol.inp") is None              # already exists
    ob.manager.settings["autoretry"] = False
    assert ob.next_retry_name(str(tmp_path), "x.inp") is None


def test_make_retry_scf(ob, tmp_path):
    (tmp_path / "mol.inp").write_text(INP)
    name, why = ob.make_retry(str(tmp_path), "mol.inp", fake_parser(scf_failed=True))
    assert name == "mol_retry1.inp" and "SCF" in why
    text = (tmp_path / name).read_text()
    assert "SlowConv" in text.splitlines()[0]
    assert "%scf\n   MaxIter 500\nend" in text
    assert "* xyz 0 1" in text


def test_make_retry_maxcycles_continues_from_last_geometry(ob, tmp_path):
    (tmp_path / "mol.inp").write_text(INP)
    (tmp_path / "mol.xyz").write_text("2\nlast\nH 0.0 0.0 0.0\nH 0.0 0.0 0.80\n")
    (tmp_path / "mol.gbw").write_bytes(b"")
    name, why = ob.make_retry(str(tmp_path), "mol.inp", fake_parser(opt_maxcycles=True, cycle=5))
    text = (tmp_path / name).read_text()
    assert "MaxIter 300" in text and "MORead" in text and '%moinp "mol.gbw"' in text
    assert "0.80" in text and "0.74" not in text
    assert "cycle 5" in why


def test_make_retry_nothing_to_fix(ob, tmp_path):
    (tmp_path / "mol.inp").write_text(INP)
    assert ob.make_retry(str(tmp_path), "mol.inp", fake_parser()) is None


@pytest.mark.parametrize("method, solv, expected", [
    ("B3LYP", "water", "! Opt B3LYP RIJCOSX def2-SVP def2/J CPCM(water)"),
    ("r2SCAN-3c", "none", "! Opt r2SCAN-3c"),
    ("B3LYP", "SMD(toluene)", "! Opt B3LYP RIJCOSX def2-SVP def2/J SMD(toluene)"),
])
def test_build_keywords(ob, method, solv, expected):
    o = dict(ri="RIJCOSX", basis="def2-SVP", aux="def2/J", solv=solv)
    assert ob.build_keywords("Opt", method, o) == expected


def test_small_helpers(ob):
    assert ob.fmt_dur(59) == "59 s"
    assert ob.fmt_dur(3725) == "1 h 2 min"
    assert ob.fmt_size(512) == "512 B"
    assert ob.fmt_size(1536) == "1.5 KB"
    assert ob.parse_bool("вкл") is True and ob.parse_bool("off") is False
    with pytest.raises(ValueError):
        ob.parse_bool("maybe")
    assert ob.code("a<b") == "<code>a&lt;b</code>"
    assert ob.clip("x" * 10, limit=5).startswith("xxxxx\n")


@pytest.mark.parametrize("quiet, hour, expected", [
    ("23-8", 2, True), ("23-8", 23, True), ("23-8", 12, False),
    ("9-18", 10, True), ("9-18", 18, False), ("", 3, False),
])
def test_in_quiet(ob, quiet, hour, expected):
    ob.manager.settings["quiet"] = quiet
    assert ob.in_quiet(datetime(2026, 1, 1, hour)) is expected


def test_user_ok_private_chat(ob, monkeypatch):
    monkeypatch.setattr(ob, "CHAT_ID", 111)
    monkeypatch.setattr(ob, "ALLOWED_USERS", set())
    assert ob.user_ok(111, SimpleNamespace(id=111))
    assert not ob.user_ok(222, SimpleNamespace(id=222))
    assert not ob.user_ok(111, None)


def test_user_ok_group_needs_allowlist(ob, monkeypatch):
    monkeypatch.setattr(ob, "CHAT_ID", -100500)
    monkeypatch.setattr(ob, "ALLOWED_USERS", set())
    assert not ob.user_ok(-100500, SimpleNamespace(id=111))     # no allow-list: nobody
    monkeypatch.setattr(ob, "ALLOWED_USERS", {111})
    assert ob.user_ok(-100500, SimpleNamespace(id=111))
    assert not ob.user_ok(-100500, SimpleNamespace(id=222))     # another group member
    assert not ob.user_ok(-1, SimpleNamespace(id=111))          # another chat


def test_unconfigured_bot_accepts_nobody(ob, monkeypatch):
    monkeypatch.setattr(ob, "CHAT_ID", 0)
    monkeypatch.setattr(ob, "ALLOWED_USERS", set())
    assert not ob.user_ok(0, SimpleNamespace(id=0))
