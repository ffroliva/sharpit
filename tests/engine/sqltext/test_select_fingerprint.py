"""Tests for the shared SELECT fingerprint keyword-boundary check."""

from __future__ import annotations

from sharpit.engine.sqltext import is_select_fingerprint


def test_is_select_fingerprint_requires_a_keyword_boundary() -> None:
    assert is_select_fingerprint("select") is True
    assert is_select_fingerprint("SELECT") is True
    assert is_select_fingerprint("select * from orders where id = ?") is True
    assert is_select_fingerprint("SELECT\t1") is True
    assert is_select_fingerprint("select\n1") is True
    assert is_select_fingerprint("select(1)") is True
    assert is_select_fingerprint("select/*c*/1") is True
    assert is_select_fingerprint(None) is False
    assert is_select_fingerprint("") is False
    assert is_select_fingerprint("sel") is False
    assert is_select_fingerprint(" select * from orders") is False
    assert is_select_fingerprint("insert into orders values (?)") is False
    assert is_select_fingerprint("selectx from orders") is False
    assert is_select_fingerprint("select_into_orders(?)") is False
    assert is_select_fingerprint("SELECT_DATA(…") is False
    assert is_select_fingerprint("select1 from orders") is False
    assert is_select_fingerprint("select$fn()") is False
