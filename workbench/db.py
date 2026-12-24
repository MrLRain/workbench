"""数据层：内置工作台库（SQLite 或 MySQL）+ 可选外部只读库。

存储放哪由 ``WORKBENCH_DB_URL`` 决定：留空用项目内 SQLite，写成
``mysql://user:pwd@host:3306/workbench`` 就用 MySQL 存任务、需求、文档与
代码索引；SQL 只有一套，方言翻译在 :mod:`workbench.dbio` 里完成。

外部库通过 ``WORKBENCH_EXTERNAL_DB_URL`` 配置，只允许只读查询工具访问。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from workbench import dbio
from workbench.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'todo',
    priority      TEXT NOT NULL DEFAULT 'medium',
    assignee      TEXT NOT NULL DEFAULT '',
    tags          TEXT NOT NULL DEFAULT '[]',
    source        TEXT NOT NULL DEFAULT 'web',
    due_date      TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',
    metadata      TEXT NOT NULL DEFAULT '{}',
    req_id        INTEGER NOT NULL DEFAULT 0,
    est_days      REAL NOT NULL DEFAULT 0,
    act_days      REAL NOT NULL DEFAULT 0,
    plan_date     TEXT NOT NULL DEFAULT '',
    link          TEXT NOT NULL DEFAULT '',
    review_note   TEXT NOT NULL DEFAULT '',
    review_at     TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    completed_at  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_req ON tasks(req_id);
CREATE INDEX IF NOT EXISTS idx_tasks_plan ON tasks(plan_date);

-- 需求：任务的父级，一个需求下挂多个任务，人天在此汇总
CREATE TABLE IF NOT EXISTS requirements (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'feature',
    status      TEXT NOT NULL DEFAULT 'open',
    priority    TEXT NOT NULL DEFAULT 'medium',
    owner       TEXT NOT NULL DEFAULT '',
    link        TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    done_at     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_req_status ON requirements(status);

-- 日小记：一天一条，done 可自动草稿后人工改写
CREATE TABLE IF NOT EXISTS daily_notes (
    day         TEXT PRIMARY KEY,
    done        TEXT NOT NULL DEFAULT '',
    blocked     TEXT NOT NULL DEFAULT '',
    next        TEXT NOT NULL DEFAULT '',
    hours       REAL NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 资源：网页 / 数据库 / 服务器 / 仓库；凭证只记环境变量名，不落密码
CREATE TABLE IF NOT EXISTS resources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL DEFAULT 'web',
    name        TEXT NOT NULL,
    url         TEXT NOT NULL DEFAULT '',
    env_var     TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    tags        TEXT NOT NULL DEFAULT '[]',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_kind ON resources(kind);

CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    actions     TEXT NOT NULL DEFAULT '[]',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'chat',
    tool        TEXT NOT NULL,
    capability  TEXT NOT NULL DEFAULT 'read',
    args        TEXT NOT NULL DEFAULT '{}',
    ok          INTEGER NOT NULL DEFAULT 1,
    detail      TEXT NOT NULL DEFAULT ''
);

-- 代码空间：可选、可增加，同一时间只有一个 active
CREATE TABLE IF NOT EXISTS workspaces (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    root_path   TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL DEFAULT 'repo',
    note        TEXT NOT NULL DEFAULT '',
    is_active   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ws_active ON workspaces(is_active);

-- 代码索引与文档索引（code_files / code_chunks / doc_files / doc_chunks）已迁到
-- 本地 SQLite（见 INDEX_SCHEMA），远程 MySQL 只存业务数据，不再建这些表。

-- 写代码留痕：每次写/改/删都记一条，backup 指向可回滚的快照
CREATE TABLE IF NOT EXISTS code_writes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    ws_id       INTEGER NOT NULL DEFAULT 0,
    actor       TEXT NOT NULL DEFAULT 'chat',
    op          TEXT NOT NULL,
    path        TEXT NOT NULL,
    backup      TEXT NOT NULL DEFAULT '',
    bytes       INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT '',
    run_id      INTEGER NOT NULL DEFAULT 0,
    task_id     INTEGER NOT NULL DEFAULT 0,
    snapshot    TEXT
);
CREATE INDEX IF NOT EXISTS idx_code_writes_ts ON code_writes(ts);
-- idx_writes_run 由 _migrate 补：老表先建索引会因 run_id 列不存在报 1072

-- 任务执行（把一条任务派给 Agent 去写代码）：一次运行一行，进度可回看
CREATE TABLE IF NOT EXISTS task_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL DEFAULT 0,
    ws_id       INTEGER NOT NULL DEFAULT 0,
    title       TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'queued',
    phase       TEXT NOT NULL DEFAULT 'intake',
    mode        TEXT NOT NULL DEFAULT 'dry',
    model       TEXT NOT NULL DEFAULT '',
    progress    INTEGER NOT NULL DEFAULT 0,
    plan        TEXT NOT NULL DEFAULT '[]',
    checklist   TEXT NOT NULL DEFAULT '[]',
    summary     TEXT NOT NULL DEFAULT '',
    brief       TEXT NOT NULL DEFAULT '',
    phase_timing TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    cancel_req  INTEGER NOT NULL DEFAULT 0,
    tool_calls  INTEGER NOT NULL DEFAULT 0,
    write_count INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_runs_task ON task_runs(task_id);
CREATE INDEX IF NOT EXISTS idx_runs_status ON task_runs(status);

-- 运行步骤：前端时间线逐条追加，seq 单调递增以便增量拉取
CREATE TABLE IF NOT EXISTS run_steps (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    seq    INTEGER NOT NULL DEFAULT 0,
    kind   TEXT NOT NULL DEFAULT 'note',
    phase  TEXT NOT NULL DEFAULT '',
    title  TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    tool   TEXT NOT NULL DEFAULT '',
    ok     INTEGER NOT NULL DEFAULT 1,
    ms     INTEGER NOT NULL DEFAULT 0,
    item   INTEGER NOT NULL DEFAULT 0,
    ts     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_steps_run ON run_steps(run_id, seq);

-- 链路产物：一次运行产出的「修改项 / 文档 / 依据 / 验证」，任务 → 改动靠它串起来
-- kind: change（文件改动，带 write_id 可回滚）| doc_out（产出的文档）
--       ref_code / ref_doc（作为依据检索到的代码/文档）| verify（验证结果）
CREATE TABLE IF NOT EXISTS run_artifacts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL DEFAULT 0,
    task_id  INTEGER NOT NULL DEFAULT 0,
    ws_id    INTEGER NOT NULL DEFAULT 0,
    kind     TEXT NOT NULL DEFAULT 'ref',
    op       TEXT NOT NULL DEFAULT '',
    path     TEXT NOT NULL DEFAULT '',
    title    TEXT NOT NULL DEFAULT '',
    write_id INTEGER NOT NULL DEFAULT 0,
    score    REAL NOT NULL DEFAULT 0,
    detail   TEXT NOT NULL DEFAULT '',
    ts       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_artifacts_task ON run_artifacts(task_id, id);
CREATE INDEX IF NOT EXISTS idx_artifacts_run ON run_artifacts(run_id, id);
CREATE INDEX IF NOT EXISTS idx_artifacts_path ON run_artifacts(path);

-- 子任务：一条任务（tasks）可拆成多个子任务，独立状态流。
-- 来源 source 记 web(手工) / discussion(讨论组自动拆)，discussion_id 回链到群。
CREATE TABLE IF NOT EXISTS subtasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       INTEGER NOT NULL DEFAULT 0,
    title         TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'todo',
    priority      TEXT NOT NULL DEFAULT 'medium',
    assignee      TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT 'web',
    discussion_id INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    completed_at  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_subtasks_task ON subtasks(task_id, id);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 索引表（向量 + 全文分块）单独一份 schema，只建在本地 SQLite（dbio.index_connection）。
# 远程 MySQL 只存上面的业务表，不建这些重表，避免跨公网传全文/向量把索引拖慢。
INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS code_files (
    ws_id       INTEGER NOT NULL DEFAULT 0,
    path        TEXT NOT NULL,
    mtime       REAL NOT NULL,
    size        INTEGER NOT NULL,
    lang        TEXT NOT NULL DEFAULT '',
    chunk_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ws_id, path)
);
CREATE INDEX IF NOT EXISTS idx_code_files_ws ON code_files(ws_id);

CREATE TABLE IF NOT EXISTS code_chunks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ws_id       INTEGER NOT NULL DEFAULT 0,
    path        TEXT NOT NULL,
    start_line  INTEGER NOT NULL,
    end_line    INTEGER NOT NULL,
    content     TEXT NOT NULL,
    vector      TEXT NOT NULL,
    norm        REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON code_chunks(ws_id, path);
CREATE INDEX IF NOT EXISTS idx_chunks_ws ON code_chunks(ws_id);

CREATE TABLE IF NOT EXISTS doc_files (
    ws_id       INTEGER NOT NULL DEFAULT 0,
    path        TEXT NOT NULL,
    doc_type    TEXT NOT NULL DEFAULT '',
    mtime       REAL NOT NULL,
    size        INTEGER NOT NULL,
    digest      TEXT NOT NULL,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    token_count INTEGER NOT NULL DEFAULT 0,
    indexed_at  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (ws_id, path)
);
CREATE INDEX IF NOT EXISTS idx_doc_files_ws ON doc_files(ws_id);

CREATE TABLE IF NOT EXISTS doc_chunks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ws_id        INTEGER NOT NULL DEFAULT 0,
    path         TEXT NOT NULL,
    ord          INTEGER NOT NULL,
    level        INTEGER NOT NULL DEFAULT 0,
    heading      TEXT NOT NULL DEFAULT '',
    heading_path TEXT NOT NULL DEFAULT '[]',
    start_line   INTEGER NOT NULL DEFAULT 0,
    end_line     INTEGER NOT NULL DEFAULT 0,
    content      TEXT NOT NULL,
    token_count  INTEGER NOT NULL DEFAULT 0,
    kind         TEXT NOT NULL DEFAULT 'prose',
    summary      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_doc_chunks_path ON doc_chunks(ws_id, path);

-- 索引元数据（code_index_at / code_index_provider / 进度）也放本地，跟索引走
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 老库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加列，这里按需 ALTER
_TASK_COLUMNS = {
    "req_id": "INTEGER NOT NULL DEFAULT 0",
    "est_days": "REAL NOT NULL DEFAULT 0",
    "act_days": "REAL NOT NULL DEFAULT 0",
    "plan_date": "TEXT NOT NULL DEFAULT ''",
    "link": "TEXT NOT NULL DEFAULT ''",
    "review_note": "TEXT NOT NULL DEFAULT ''",
    "review_at": "TEXT NOT NULL DEFAULT ''",
}

# 写入记录挂到「哪次运行 / 哪条任务」，是任务 → 修改项这条链路的根
_WRITE_COLUMNS = {
    "run_id": "INTEGER NOT NULL DEFAULT 0",
    "task_id": "INTEGER NOT NULL DEFAULT 0",
}


def _ensure_default_workspace(conn: dbio.Conn) -> int:
    """保证至少有一个空间并返回其 id。

    优先级：上次操作过的空间 → is_active → 第一个 → 新建。
    启动时按 last_space_id 校正 is_active，重启后进来的就是上次那个空间。
    """
    last = conn.execute("SELECT value FROM kv WHERE key='last_space_id'").fetchone()
    if last and str(last["value"]).strip().isdigit():
        row = conn.execute(
            "SELECT id FROM workspaces WHERE id=?", (int(str(last["value"]).strip()),)
        ).fetchone()
        if row:
            cur = conn.execute(
                "SELECT id FROM workspaces WHERE is_active=1 ORDER BY id LIMIT 1"
            ).fetchone()
            if cur is None or int(cur["id"]) != int(row["id"]):
                conn.execute("UPDATE workspaces SET is_active=0")
                conn.execute("UPDATE workspaces SET is_active=1 WHERE id=?", (row["id"],))
            return int(row["id"])
    row = conn.execute(
        "SELECT id FROM workspaces WHERE is_active=1 ORDER BY id LIMIT 1"
    ).fetchone()
    if row:
        return int(row["id"])
    row = conn.execute("SELECT id FROM workspaces ORDER BY id LIMIT 1").fetchone()
    if row:
        conn.execute("UPDATE workspaces SET is_active=1 WHERE id=?", (row["id"],))
        return int(row["id"])
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO workspaces(name,root_path,kind,note,is_active,created_at,updated_at) "
        "VALUES(?,?,?,?,1,?,?)",
        ("默认空间", str(settings.code_root), "repo", "", ts, ts),
    )
    return int(cur.lastrowid or 1)


def backfill_writes(conn: dbio.Conn) -> int:
    """把历史 ``actor='run:N'`` 的写入回填 run_id/task_id。幂等，只补 run_id=0 的行。"""
    try:
        rows = conn.execute(
            "SELECT id, actor FROM code_writes WHERE run_id=0 AND actor LIKE 'run:%'"
        ).fetchall()
    except Exception:  # 老库可能还没有这两列
        return 0
    fixed = 0
    for row in rows:
        try:
            run_id = int(str(row["actor"]).split(":", 1)[1])
        except (IndexError, ValueError):
            continue
        task = conn.execute("SELECT task_id FROM task_runs WHERE id=?", (run_id,)).fetchone()
        conn.execute(
            "UPDATE code_writes SET run_id=?, task_id=? WHERE id=?",
            (run_id, int(task["task_id"]) if task else 0, row["id"]),
        )
        fixed += 1
    return fixed


def _migrate(conn: dbio.Conn) -> list[str]:
    """给旧库补上新增列 / 新表，返回实际改了什么。幂等。"""
    added: list[str] = []
    have = {row["name"] for row in conn.table_info("tasks")}
    for name, ddl in _TASK_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {dbio.column_ddl(ddl)}")
            added.append(name)
    if "req_id" in added:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_req ON tasks(req_id)")
    if "plan_date" in added:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_plan ON tasks(plan_date)")
    # 老库已补过列但索引缺失时也要补
    _safe_index(conn, "idx_tasks_req", "tasks(req_id)")
    _safe_index(conn, "idx_tasks_plan", "tasks(plan_date)")

    # 写入记录挂 run_id：老行按 actor='run:N' 回填一次，历史改动也能反查
    write_cols = {row["name"] for row in conn.table_info("code_writes")}
    for name, ddl in _WRITE_COLUMNS.items():
        if name not in write_cols:
            conn.execute(f"ALTER TABLE code_writes ADD COLUMN {name} {dbio.column_ddl(ddl)}")
            added.append(f"code_writes.{name}")
    if "snapshot" not in write_cols:
        # 改后内容快照可能很长，不能用 column_ddl 的 VARCHAR(400)
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        conn.execute(f"ALTER TABLE code_writes ADD COLUMN snapshot {kind}")
        added.append("code_writes.snapshot")
    backfill_writes(conn)
    _safe_index(conn, "idx_writes_run", "code_writes(run_id, id)")

    # 清单逐条执行：步骤归属哪条清单（item），运行级清单状态（checklist）
    step_cols = {row["name"] for row in conn.table_info("run_steps")}
    if "item" not in step_cols:
        conn.execute(f"ALTER TABLE run_steps ADD COLUMN item {dbio.column_ddl('INTEGER NOT NULL DEFAULT 0')}")
        added.append("run_steps.item")
    run_cols = {row["name"] for row in conn.table_info("task_runs")}
    if "checklist" not in run_cols:
        # 可空：旧版服务的 INSERT 不带这列，NOT NULL 无默认值会把旧代码写挂
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        conn.execute(f"ALTER TABLE task_runs ADD COLUMN checklist {kind}")
        added.append("task_runs.checklist")
    if "token_usage" not in run_cols:
        # 模型用量 JSON：{agent 标签: {input, output, turns}}，可空以兼容旧代码
        # 列名避开 MySQL 关键字 usage
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        conn.execute(f"ALTER TABLE task_runs ADD COLUMN token_usage {kind}")
        added.append("task_runs.token_usage")
    if "brief" not in run_cols:
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        conn.execute(f"ALTER TABLE task_runs ADD COLUMN brief {kind}")
        added.append("task_runs.brief")
    if "phase_timing" not in run_cols:
        kind = "LONGTEXT" if conn.backend == "mysql" else "TEXT"
        conn.execute(f"ALTER TABLE task_runs ADD COLUMN phase_timing {kind}")
        added.append("task_runs.phase_timing")

    default_id = _ensure_default_workspace(conn)

    # 索引表（code_files/code_chunks/doc_files/doc_chunks）已迁到本地 SQLite，
    # 由 init_db 里的 init_index_schema(INDEX_SCHEMA) 统一建表，这里不再迁移。

    return added


def _safe_index(conn: dbio.Conn, name: str, target: str) -> None:
    """建索引；已存在就跳过（MySQL 不支持 CREATE INDEX IF NOT EXISTS）。"""
    try:
        conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")
    except Exception as exc:  # 1061 duplicate key name
        if (getattr(exc, "args", [0]) or [0])[0] != 1061:
            raise


def connection() -> dbio.Conn:
    """每线程一条长连接，避免频繁打开。"""
    return dbio.connection()


@contextmanager
def transaction() -> Iterator[dbio.Conn]:
    with dbio.transaction() as conn:
        yield conn


def index_connection() -> dbio.Conn:
    """本地索引库长连接（向量 + 全文分块，固定 SQLite）。"""
    return dbio.index_connection()


@contextmanager
def index_transaction() -> Iterator[dbio.Conn]:
    with dbio.index_transaction() as conn:
        yield conn


def init_db() -> dict[str, Any]:
    conn = connection()
    dbio.init_schema(SCHEMA)
    added = _migrate(conn)
    conn.commit()
    # 索引库独立落在本地 SQLite（向量 + 全文），与业务库分离
    dbio.init_index_schema(INDEX_SCHEMA)
    info = dbio.describe()
    return {
        "db": info["target"],
        "backend": info["backend"],
        "tables": conn.tables(),
        "index_db": str(settings.index_db_path),
        "migrated": added,
    }


def kv_get(key: str, default: str = "") -> str:
    row = connection().execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(key: str, value: str) -> None:
    with transaction() as conn:
        conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def index_kv_get(key: str, default: str = "") -> str:
    """本地索引库的 kv（code_index_at / code_index_provider / 进度）。"""
    row = dbio.index_connection().execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def index_kv_set(key: str, value: str) -> None:
    with dbio.index_transaction() as conn:
        conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def audit(tool: str, capability: str, args: dict[str, Any], ok: bool, detail: str, actor: str = "chat") -> None:
    from datetime import datetime, timezone

    with transaction() as conn:
        conn.execute(
            "INSERT INTO audit(ts,actor,tool,capability,args,ok,detail) VALUES(?,?,?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                actor, tool, capability,
                json.dumps(args, ensure_ascii=False, default=str)[:4000],
                1 if ok else 0, detail[:1000],
            ),
        )


# ---------------------------------------------------------------------------
# 外部数据库连接（可选）
# ---------------------------------------------------------------------------

import re

_FORBIDDEN_SQL = (
    "insert", "update", "delete", "drop", "alter", "create", "replace",
    "attach", "detach", "pragma", "vacuum", "reindex", "trigger",
    "exec", "execute", "grant", "revoke", "truncate", "merge",
)
# 用单词边界匹配，避免把 created_at / updated_at 这类字段名误判成写操作
_FORBIDDEN_SQL_RE = re.compile(r"\b(?:" + "|".join(_FORBIDDEN_SQL) + r")\b", re.I)


class ExternalDB:
    """只读外部数据库访问。默认内置 SQLite 文件；可切 Postgres（需 psycopg）。"""

    def __init__(self, url: str) -> None:
        self.url = url.strip()
        self.backend = "none"
        if self.url.startswith("sqlite:///"):
            self.backend = "sqlite"
            self._path = self.url[len("sqlite:///"):]
        elif self.url.startswith("postgres://") or self.url.startswith("postgresql://"):
            self.backend = "postgres"
        elif self.url:
            raise ValueError(f"不支持的数据库 URL：{self.url.split('://')[0]}://")

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def reconfigure(self, url: str) -> None:
        """切换外部库连接（本地配置保存后热生效，持有同一实例的地方都能看到）。"""
        self.__init__(url)

    @staticmethod
    def validate(sql: str) -> str:
        """仅允许单条只读 SELECT / WITH 查询。"""
        statement = sql.strip().rstrip(";").strip()
        if not statement:
            raise ValueError("SQL 不能为空")
        if ";" in statement:
            raise ValueError("不允许一次执行多条语句")
        first = statement.lstrip("(").lower().split(None, 1)[0] if statement.lstrip("(") else ""
        if first not in ("select", "with", "show", "describe", "explain"):
            raise ValueError("只允许只读查询（SELECT / WITH / SHOW / DESCRIBE / EXPLAIN）")
        hit = _FORBIDDEN_SQL_RE.search(statement)
        if hit:
            raise ValueError(f"只读模式下禁止出现关键字：{hit.group(0).upper()}")
        return statement

    def query(self, sql: str, limit: int = 100) -> list[dict[str, Any]]:
        statement = self.validate(sql)
        limit = max(1, min(int(limit), 500))
        if not self.configured:
            # 开箱即用：未配置外部库时查询内置工作台库（仍强制只读校验）
            rows = connection().execute(statement).fetchmany(limit)
            return [dict(r) for r in rows]
        if self.backend == "sqlite":
            conn = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(statement).fetchmany(limit)
                return [dict(r) for r in rows]
            finally:
                conn.close()
        if self.backend == "postgres":
            try:
                import psycopg  # type: ignore
            except ImportError as exc:
                raise RuntimeError("连接 Postgres 需要安装 psycopg[binary]") from exc
            with psycopg.connect(self.url) as conn:  # type: ignore[attr-defined]
                with conn.cursor() as cur:
                    cur.execute(statement)
                    names = [d.name for d in cur.description] if cur.description else []
                    return [dict(zip(names, row)) for row in cur.fetchmany(limit)]
        raise RuntimeError(f"未知后端：{self.backend}")

    def tables(self) -> list[str]:
        if not self.configured:
            return dbio.connection().tables()
        if self.backend == "sqlite":
            rows = self.query(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
            return [r["name"] for r in rows]
        if self.backend == "postgres":
            rows = self.query(
                "SELECT table_name AS name FROM information_schema.tables "
                "WHERE table_schema='public' ORDER BY table_name"
            )
            return [r["name"] for r in rows]
        return []


external_db = ExternalDB(settings.external_db_url)
