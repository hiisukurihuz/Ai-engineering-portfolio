"""sql_guard 只读护栏测试（先写测试，再手敲实现，让测试变绿）。

分两层：
1. 纯 AST 校验（不连数据库）：拦截一切非 SELECT / 多语句 / 危险函数 / 越权表；
2. 数据库层：只读账号即便绕过应用层，也无法写入。
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.agents.tools.sql_guard import UnsafeSqlError, run_readonly_query, validate_readonly_sql
from app.infrastructure.database.session import ro_engine


# ---------- 合法查询 ----------
def test_plain_select_gets_limit_appended() -> None:
    sql = validate_readonly_sql("SELECT sub_style, COUNT(*) FROM product_insight_tag GROUP BY sub_style")
    assert "LIMIT 500" in sql.upper()


def test_existing_limit_is_preserved() -> None:
    sql = validate_readonly_sql("SELECT * FROM product_info LIMIT 10")
    assert "LIMIT 10" in sql.upper()
    assert "LIMIT 500" not in sql.upper()


def test_join_and_subquery_allowed() -> None:
    validate_readonly_sql(
        "SELECT p.item_id FROM product_info p JOIN product_insight_tag t ON p.item_id = t.item_id "
        "WHERE p.effective_price > (SELECT AVG(effective_price) FROM product_info)"
    )


def test_cte_alias_is_not_treated_as_unknown_table() -> None:
    validate_readonly_sql(
        "WITH top_items AS (SELECT item_id FROM product_daily_snapshot ORDER BY sales_count DESC LIMIT 5) "
        "SELECT * FROM top_items"
    )


# ---------- 必须拦截 ----------
@pytest.mark.parametrize(
    "bad_sql",
    [
        "DELETE FROM product_info",
        "UPDATE product_info SET price = 0",
        "INSERT INTO product_info (item_id) VALUES ('x')",
        "DROP TABLE product_info",
        "TRUNCATE TABLE product_info",
        "ALTER TABLE product_info ADD COLUMN x INT",
        "SELECT 1; DROP TABLE product_info",
        "/* 伪装 */ DELETE FROM product_info",
        "SELECT * FROM product_info INTO OUTFILE '/tmp/x'",
        "SELECT * FROM product_info FOR UPDATE",
        "SELECT SLEEP(10)",
        "select sleep(10)",
        "SELECT LOAD_FILE('/etc/passwd')",
        "select load_file('/etc/passwd')",
        "SELECT * FROM mysql.user",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM analysis_session",
        "",
        "   ",
    ],
)
def test_dangerous_sql_rejected(bad_sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        validate_readonly_sql(bad_sql)


# ---------- 数据库层双保险（需要 Step 1 已执行 init_db.py） ----------
def test_readonly_account_can_select_taxonomy() -> None:
    rows = run_readonly_query("SELECT category_root, COUNT(*) AS cnt FROM design_tag_taxonomy GROUP BY category_root")
    assert {r["category_root"] for r in rows} == {"women_shoes", "women_clothing"}


def test_readonly_account_cannot_write_even_if_guard_bypassed() -> None:
    """直接用只读引擎绕过应用层校验，数据库权限必须拒绝写入。"""
    with ro_engine.connect() as conn:
        with pytest.raises(DBAPIError):
            conn.execute(text("DELETE FROM design_tag_taxonomy WHERE id = -1"))
