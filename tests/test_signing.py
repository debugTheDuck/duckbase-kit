"""Подпись временных ссылок: HMAC, срок, подмена."""

import pytest

from duckbase.signing import sign, verify


def test_sign_verify_and_tamper():
    t = sign("k", "cheat-sheets", "a.pdf", 2000, "Шпаргалка.pdf")
    assert verify("k", "cheat-sheets", "a.pdf", 2000, "Шпаргалка.pdf", t, now=1999)
    assert not verify("k", "cheat-sheets", "a.pdf", 2000, "Шпаргалка.pdf", t, now=2001)  # истёк
    assert not verify("k", "cheat-sheets", "b.pdf", 2000, "Шпаргалка.pdf", t, now=1999)  # другой файл
    assert not verify("k", "cheat-sheets", "a.pdf", 2000, None, t, now=1999)  # другое имя
    assert not verify("k2", "cheat-sheets", "a.pdf", 2000, "Шпаргалка.pdf", t, now=1999)  # другой ключ
    assert not verify("k", "cheat-sheets", "a.pdf", 9999, "Шпаргалка.pdf", t, now=1999)  # продлённый срок
    assert not verify("k", "other", "a.pdf", 2000, "Шпаргалка.pdf", t, now=1999)  # другой бакет


def test_token_is_hex_hmac_sha256():
    t = sign("k", "b", "a.pdf", 2000, None)
    assert len(t) == 64 and int(t, 16) >= 0


def test_expiry_boundary_is_exclusive():
    t = sign("k", "b", "a", 2000, None)
    assert verify("k", "b", "a", 2000, None, t, now=2000)
    assert not verify("k", "b", "a", 2000, None, t, now=2001)


def test_empty_download_equals_none():
    assert sign("k", "b", "a", 1, None) == sign("k", "b", "a", 1, "")


@pytest.mark.parametrize("token", ["", "abc", "zz" * 32, "ы" * 64, "a" * 63, "a" * 65, "é"])
def test_malformed_token_is_false_not_error(token):
    assert verify("k", "b", "a", 2000, None, token, now=1) is False


@pytest.mark.parametrize("bad", ["a\nb", "a\rb", "a\tb", "a\x00b", "a\x7fb"])
def test_sign_refuses_control_characters(bad):
    with pytest.raises(ValueError):
        sign("k", bad, "a", 1, None)
    with pytest.raises(ValueError):
        sign("k", "b", bad, 1, None)
    with pytest.raises(ValueError):
        sign("k", "b", "a", 1, bad)


@pytest.mark.parametrize("bad", ["a\nb", "a\rb", "a\tb", "a\x7fb"])
def test_verify_is_false_for_control_characters(bad):
    t = sign("k", "b", "a", 2000, None)
    assert verify("k", "b", bad, 2000, None, t, now=1) is False
    assert verify("k", bad, "a", 2000, None, t, now=1) is False
    assert verify("k", "b", "a", 2000, bad, t, now=1) is False
