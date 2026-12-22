"""Table names and write targets read from SQL text (BootUI ``SqlTablesTests``).

BootUI's ``SqlTables.writes`` (candidate targets of a batch) has no counterpart: no sharpit check reads candidates.
"""

from __future__ import annotations

import pytest

from sharpit.engine.capture.request_journal.sql_tables import sql_tables, write_target


# ported: SqlTablesTests.readsTheTablesAStatementNamesAfterFromJoinIntoAndUpdate
@pytest.mark.parametrize(
    ("sql", "tables"),
    [
        (
            "select o.id from Orders o join order_lines l on l.order_id = o.id where o.id = ?",
            ["orders", "order_lines"],
        ),
        ('insert into "Audit"."Events" (id) values (?)', ["audit.events"]),
        ("UPDATE `stock` SET count = ? WHERE id = ?", ["stock"]),
        ("delete from [dbo].[Carts] where id = ?", ["dbo.carts"]),
        ("select count(*) from (select id from orders) t", ["orders"]),
        ('select * from "order-items" join "café"."orders" on true', ["order-items", "café.orders"]),
    ],
)
def test_reads_the_tables_a_statement_names_after_from_join_into_and_update(sql: str, tables: list[str]) -> None:
    assert sql_tables(sql) == tables


# ported: SqlTablesTests.namesNoTableForStatementsWithoutOne
@pytest.mark.parametrize("sql", [None, "select 1", "select * from unnest(?)", "select 1 from dual"])
def test_names_no_table_for_statements_without_one(sql: str | None) -> None:
    assert sql_tables(sql) == []


# ported: SqlTablesTests.ignoresTableLikeWordsInsideUnterminatedLiterals
@pytest.mark.parametrize("literal", ["$$join sëcrét", "'from sëcrét"])
def test_ignores_table_like_words_inside_unterminated_literals(literal: str) -> None:
    assert sql_tables(f"select * from orders where note = {literal}") == ["orders"]


# ported: SqlTablesTests.identifiesOnlyTheWrittenTargetAndPreservesReadSideTableExtraction
@pytest.mark.parametrize(
    ("sql", "target"),
    [
        ("insert into audit_log select id from products", "audit_log"),
        ("delete from cart_items where cart_id in (select id from carts)", "cart_items"),
        ("update orders set name = c.name from customers c where c.id = customer_id", "orders"),
        ("update orders o set name = c.name from customers c where c.id = o.customer_id", "orders"),
        (
            "merge into stock using deliveries on stock.id = deliveries.id when matched then update set qty = ?",
            "stock",
        ),
        (
            '/* update secrets */ -- from passwords\n INSERT INTO "Audit"."Events" values (\'from secrets\')',
            "audit.events",
        ),
        ("UPDATE `stock` SET count = ? WHERE id = ?", "stock"),
        ("delete from [dbo].[Carts] where id = ?", "dbo.carts"),
    ],
)
def test_identifies_only_the_written_target(sql: str, target: str) -> None:
    assert write_target(sql) == target


# ported: SqlTablesTests.identifiesOnlyTheWrittenTargetAndPreservesReadSideTableExtraction
def test_an_insert_select_still_names_the_table_it_reads() -> None:
    assert sql_tables("insert into audit_log select id from products") == ["audit_log", "products"]


# ported: SqlTablesTests.uncertainHeadsNeverPromoteReadSourcesOrModifiersToWrittenTables
@pytest.mark.parametrize(
    "sql",
    [
        "select * from products",
        "with c as (select * from products) insert into audit_log select * from c",
        "update only orders set qty = ?",
        "update low_priority orders set qty = ?",
        "update ignore orders set qty = ?",
        "update top (5) orders set qty = ?",
        "delete top (5) from orders",
        "insert ignore into orders values (?)",
        "insert all into orders values (?) into audit values (?) select * from products",
        "replace into orders values (?)",
        "insert orders values (?)",
        "merge orders using products on orders.id = products.id when matched then update set qty = ?",
        "update t1 join t2 on t1.id = t2.id set t2.qty = ?",
        "update t1, t2 set t2.qty = ?",
        "update u set name = ? from users u join orders o on o.user_id = u.id",
        "update u set name = ? from users as u",
        "delete from u from users u join orders o on o.user_id = u.id",
        "delete from audit_log, payroll using audit_log join payroll on true",
        "update u set name = ? from orders o, users u where o.user_id = u.id",
        "delete from u from orders o, users u where o.user_id = u.id",
        "update u set name = ? from (select * from users) u",
        "update u set name = ? from orders o cross apply usersFor(o.id) u",
        'update "u" set name = ? from users "u"',
        "(insert into orders values (?))",
        "'insert into secret' select * from products",
        None,
        " ",
    ],
)
def test_uncertain_heads_never_promote_read_sources_or_modifiers_to_written_tables(sql: str | None) -> None:
    assert write_target(sql) is None


# ported: SqlTablesTests.truncatedBatchPreviewsRecoverLaterTargetsOnlyAsCandidates
def test_a_truncated_statement_names_no_written_table() -> None:
    assert write_target("delete from customer_or…") is None


# ported: SqlTablesTests.uncertainCommentSyntaxNeverTurnsCommentedDmlIntoExactWrites
@pytest.mark.parametrize(
    "sql",
    [
        "insert into audit_log values (?) # ; delete from secrets;",
        "insert into audit_log values (?) /* outer /* inner */ ; delete from secrets; */",
        "insert into audit_log values (?) /* outer /* inner */ ; delete from secrets ' */",
        "update a /*! join secrets s on s.id = a.id */ set s.x = 1",
        "update a /*M! join secrets s on s.id = a.id */ set s.x = 1",
    ],
)
def test_uncertain_comment_syntax_never_names_a_written_table(sql: str) -> None:
    assert write_target(sql) is None


# ported: SqlTablesTests.deleteUsingRetainsTheRealTableAsACandidateInsteadOfProvingItsAliasWasWritten
def test_delete_using_an_alias_does_not_prove_the_alias_was_written() -> None:
    assert write_target("delete from a using audit_log as a join products p on p.id = a.id") is None
