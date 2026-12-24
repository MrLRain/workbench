"""把内置 SQLite 库整体搬到 MySQL（或反向校验），逐表核对行数。

    wb.cmd db migrate --from workbench/data/workbench.db --dry-run
    wb.cmd db migrate --from workbench/data/workbench.db

目标库由 ``--to`` 或 ``WORKBENCH_DB_URL`` 指定；库不存在会自动创建，
表结构由 ``db.SCHEMA`` 现算，不需要手工建表。默认拒绝写入非空目标库，
确认要覆盖时加 ``--replace``。

搬迁只做「建表 + 复制行」，不改业务逻辑。索引表（code_files / doc_chunks
等向量+全文）已迁到本地 SQLite，不随本脚本搬，迁完在本机重新索引即可。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from workbench import dbio
from workbench.config import settings

BATCH = 500


def _sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def inspect(source: Path) -> dict[str, int]:
    """源库每张表的行数。"""
    conn = sqlite3.connect(str(source))
    try:
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in _sqlite_tables(conn)}
    finally:
        conn.close()


def migrate(
    source: str | Path,
    target_url: str = "",
    replace: bool = False,
    dry_run: bool = False,
    batch: int = BATCH,
) -> dict[str, Any]:
    """执行搬迁；返回每张表的源行数 / 目标行数与耗时。"""
    source = Path(source).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"源库不存在：{source}")

    previous_url = settings.db_url
    if target_url:
        settings.db_url = target_url.strip()
    if dbio.backend() != "mysql":
        settings.db_url = previous_url
        raise ValueError("目标不是 MySQL：请用 --to 指定，或设置 WORKBENCH_DB_URL")

    src = sqlite3.connect(str(source))
    src.row_factory = sqlite3.Row
    report: dict[str, Any] = {
        "source": str(source),
        "target": dbio.describe()["target"],
        "dry_run": dry_run,
        "tables": {},
    }
    try:
        dbio.reset()
        if dry_run:
            counts = inspect(source)
            report["plan"] = counts
            report["total_rows"] = sum(counts.values())
            return report

        # 1) 目标侧建表：主 schema + 人员门户 + 各模块自管表（群讨论 / 模型 / 规则 / 自动化 / 角色技能）
        from workbench import db as db_module
        from workbench import automations, discussion, models, roles, rules, skills

        dbio.init_schema(db_module.SCHEMA)
        roles.ensure_tables()
        discussion.ensure_tables()
        models.ensure_tables()
        rules.ensure_tables()
        automations.ensure_tables()
        skills.ensure_tables()

        target = dbio.connection()
        target_tables = set(target.tables())
        source_tables = [t for t in _sqlite_tables(src) if t in target_tables]
        skipped = [t for t in _sqlite_tables(src) if t not in target_tables]

        # 2) 目标非空则拒绝（除非 --replace）
        occupied: dict[str, int] = {}
        for table in source_tables:
            existing = target.count_rows(table)
            if existing:
                occupied[table] = existing
        if occupied and not replace:
            raise RuntimeError(
                "目标库已有数据，未执行搬迁：" + ", ".join(f"{k}={v}" for k, v in occupied.items())
                + "；确认覆盖请加 --replace"
            )

        # 3) 逐表复制
        for table in source_tables:
            src_cols = _sqlite_columns(src, table)
            dst_cols = {r["name"] for r in target.table_info(table)}
            cols = [c for c in src_cols if c in dst_cols]
            if not cols:
                report["tables"][table] = {"source": 0, "target": 0, "skipped": "无公共列"}
                continue
            if replace:
                target.execute(f"DELETE FROM {table}")
            rows = src.execute(
                f'SELECT {", ".join(cols)} FROM "{table}"'
            ).fetchall()
            placeholders = ",".join("?" for _ in cols)
            column_sql = ",".join(cols)
            payload = [tuple(r) for r in rows]
            for i in range(0, len(payload), batch):
                target.executemany(
                    f"INSERT INTO {table}({column_sql}) VALUES({placeholders})",
                    payload[i: i + batch],
                )
            target.commit()
            report["tables"][table] = {
                "source": len(payload),
                "target": target.count_rows(table),
            }

        # 4) 行数核对
        mismatched = [
            name for name, item in report["tables"].items()
            if "skipped" not in item and item["source"] != item["target"]
        ]
        report["skipped_tables"] = skipped
        report["mismatched"] = mismatched
        report["total_rows"] = sum(
            item.get("target", 0) for item in report["tables"].values()
        )
        report["ok"] = not mismatched
        return report
    finally:
        src.close()
        if target_url:
            settings.db_url = previous_url
            dbio.reset()
