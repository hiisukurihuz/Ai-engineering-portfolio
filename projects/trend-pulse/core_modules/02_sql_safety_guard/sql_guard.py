"""
Agent 只读 SQL 护栏: AST校验 + 表白名单 +强制LIMIT + 只读连接池执行
"""
from typing import Any

import sqlglot
from sqlalchemy import text
from sqlglot import exp # exp内定义的是类 每个类表示sql语法树的一个节点类型 exp.CTE表示CTE节点(临时表语句)

from app.infrastructure.database.session import ro_engine

ALLOWED_TABLES = {
    "design_tag_taxonomy",
    "product_info",
    "product_daily_snapshot",
    "product_sku_variant",
    "product_insight_tag",
    "brand_runway_show",
    "brand_runway_look",
}

FORBIDDEN_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Alter,
    exp.Create,
    exp.Command,
    exp.TruncateTable,
    exp.Into,
    exp.Lock,
)

#函数黑名单
#只需要 SELECT 权限就能执行,是 SQL 注入 / Prompt 注入最常用的 4 种破坏手段
#SLEEP->让数据库连接线程原地休眠   LOAD_FILE(路径)-> 读取主机磁盘上的敏感文件
#BENCHMARK->在数据库里把一个耗时计算强行循环跑几千万次   GET_LOCK->申请并长期霸占数据库命名锁
FORBIDDEN_FUNCS = {"SLEEP", "LOAD_FILE", "BENCHMARK", "GET_LOCK"}

DEFAULT_LIMIT = 500


class UnsafeSqlError(ValueError):
    """SQL未通过只读安全校验"""

def validate_readonly_sql(sql:str,max_limit:int = DEFAULT_LIMIT)-> str:
    """校验并规划化SQL，通过则返回带LIMIT的安全SQL，否则抛出UnsafeSqlError
    设计规则：判断表名用白名单  判断操作或函数用黑名单
    """
    if not sql or not sql.strip():
        raise UnsafeSqlError("SQL为空")

    try:
        statements=[s for s in sqlglot.parse(sql,read="mysql") if s is not None]  #parse(a,read="mysql")将a语句解析为mysql语法树,返回list,每条语句一个
    except sqlglot.errors.ParseError as e:
        raise UnsafeSqlError(f"SQL解析失败: {str(e)}")

    if len(statements) != 1:
        raise UnsafeSqlError("只允许单条语句")

    tree=statements[0]
    if not isinstance(tree, (exp.Select,exp.Union)):
        raise UnsafeSqlError("只允许SELECT语句")

    #alias_or_name:有别名就返回别名，没有就返回name
    cte_name={c.alias_or_name for c in tree.find_all(exp.CTE)}  #大模型会先生成CTE临时表，所以这里获取CTE的别名或名称

    for node in tree.walk():  #.walk()遍历语法树所有节点，包括嵌套内的节点
        if isinstance(node,FORBIDDEN_NODES):  #判断节点是否在不允许的节点列表中
            raise UnsafeSqlError(f"包含不允许的SQL操作: {type(node).__name__}") #错误消息先拿到类，再拿类名称

        if isinstance(node, exp.Func):  #判断节点是否为函数节点
            #已知函数的.name 取的是它的参数，不是函数名，所以用.sql_name()获取函数名
            #exp.Anonymous 未知节点的函数名就存在.name，直接取
            name=(node.name if isinstance(node,exp.Anonymous) else node.sql_name()).upper()
            if name in FORBIDDEN_FUNCS:
                raise UnsafeSqlError(f"包含不允许的SQL函数: {name}")

        if isinstance(node, exp.Table) and node.name:  #判断节点是否为表节点
            if node.db or node.name not in ALLOWED_TABLES | cte_name: #判断表用白名单
                raise UnsafeSqlError(f"包含不允许的表: {node.name}")

    if not tree.args.get("limit"):
        tree=tree.limit(max_limit)

    return tree.sql(dialect="mysql")  #将语法树重新转成文本


def run_readonly_query(sql: str, max_limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """先校验，再通过只读连接池执行，返回字典列表。"""
    safe_sql = validate_readonly_sql(sql, max_limit)
    with ro_engine.connect() as conn:
        result = conn.execute(text(safe_sql))
        return [dict(r) for r in result.mappings().all()] #mapping()内置转换,将结果包装成字典,.all()取出全部行




















