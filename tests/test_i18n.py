"""Translations: every interface string is translated and keeps its placeholders and markup."""
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import i18n_keys  # noqa: E402

KEYS = i18n_keys.source_keys()
LANGS = ["ru", "uk"]


def catalog(lang):
    with open(os.path.join(ROOT, "locales", f"{lang}.json"), encoding="utf-8") as f:
        return json.load(f)


def placeholders(s):
    return sorted(set(re.findall(r"\{(\w*)\}", s)))


@pytest.mark.parametrize("lang", LANGS)
def test_catalog_complete(lang):
    cat = catalog(lang)
    missing = [k for k in KEYS if not cat.get(k)]
    unused = [k for k in cat if k not in KEYS]
    assert not missing, f"untranslated ({len(missing)}): {missing[:5]}"
    assert not unused, f"stale keys ({len(unused)}): {unused[:5]}"


@pytest.mark.parametrize("lang", LANGS)
def test_placeholders_and_markup_preserved(lang):
    for key, value in catalog(lang).items():
        assert placeholders(key) == placeholders(value), key
        for tag in ("<b>", "</b>", "&lt;", "&gt;"):
            assert key.count(tag) == value.count(tag), (tag, key)


def test_switching_language(ob):
    try:
        ob.set_lang("uk")
        assert ob.tr("Status") == "Стан"
        assert ob.fmt_dur(3725) == "1 год 2 хв"
        ob.set_lang("ru")
        assert ob.tr("Started: {name} ({i}/{n})", name="a.inp", i=1, n=3) == "Начат расчёт: a.inp (1/3)"
        ob.set_lang("xx")              # unknown language → English
        assert ob.LANG == "en" and ob.tr("Status") == "Status"
    finally:
        ob.set_lang("en")


def test_detect_lang(monkeypatch, ob):
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LANG", "uk_UA.UTF-8")
    assert ob.detect_lang() == "uk"
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert ob.detect_lang() == "en"
