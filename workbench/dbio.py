"""数据层后端：默认内置 SQLite，配置 ``WORKBENCH_DB_URL`` 后切到 MySQL。

业务代码只写一套可移植 SQL（``?`` 占位、``ON CONFLICT ... DO UPDATE``、
``INSERT OR IGNORE``），方言差异在这里消化；建表语句也只有 ``db.SCHEMA``
一份，MySQL 的 DDL 在运行时由 SQLite 语法转换得到。

为什么不上 ORM：仓库层是手写 SQL、按列名取行，换 ORM 等于把 800 多行查询
全部重写，还多一层隐式开销。这里只替换「连接 + 方言」，调用方一行不用改。

支持三种配置：

    WORKBENCH_DB_URL=                                   # 空 → 本地 SQLite（零配置默认）
    WORKBENCH_DB_URL=sqlite:///D:/data/workbench.db     # 显式 SQLite
    WORKBENCH_DB_URL=mysql://user:pwd@host:3306/workbench

MySQL 侧约定：utf8mb4、InnoDB、表名小写；建库由本模块自动完成。
"""

from __future__ import annotations

import queue
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import parse_qs, unquote, urlparse

from workbench.config import settings

_local = threading.local()

MYSQL_SCHEMES = ("mysql", "mysql+pymysql", "mariadb", "mariadb+pymysql")

# 远程 MySQL 单次建连要 130~200ms（TCP + 握手 + 认证，公网 RTT 约 19ms），
# 而一次单表查询只要 9ms。每个 HTTP 请求都新建连接的话，接口基线就是几百毫秒，
# 所以这里放一个小连接池：借出时按空闲时长决定是否 ping，归还时回滚残留事务。
_POOL_SIZE = 8
_POOL_IDLE_PING = 15.0  # 空闲超过这个秒数才探活，避免每次借出都多一次往返
_pool: "queue.LifoQueue[tuple[Any, float]] | None" = None
_pool_lock = threading.Lock()
_generation = 0  # 换库 / 重置时自增，供各模块判断「建表已跑过」是否仍然有效


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------


def backend() -> str:
    """当前后端名：``sqlite`` 或 ``mysql``。"""
    url = (settings.db_url or "").strip().lower()
    return "mysql" if url.split("://", 1)[0] in MYSQL_SCHEMES else "sqlite"


def mysql_conf() -> dict[str, Any]:
    p = urlparse(settings.db_url.strip())
    q = parse_qs(p.query)
    return {
        "host": p.hostname or "127.0.0.1",
        "port": p.port or 3306,
        "user": unquote(p.username or "root"),
        "password": unquote(p.password or ""),
        "database": (p.path or "/workbench").lstrip("/") or "workbench",
        "charset": q.get("charset", ["utf8mb4"])[0],
    }


def describe() -> dict[str, Any]:
    """给 CLI / 健康检查用的后端描述，不回显密码。"""
    if backend() == "mysql":
        conf = mysql_conf()
        return {
            "backend": "mysql",
            "target": f"mysql://{conf['user']}@{conf['host']}:{conf['port']}/{conf['database']}",
            "database": conf["database"],
            "host": conf["host"],
            "port": conf["port"],
        }
    return {"backend": "sqlite", "target": str(settings.db_path), "database": ""}


# ---------------------------------------------------------------------------
# SQL 方言翻译
# ---------------------------------------------------------------------------


def _strip_comments(sql: str) -> str:
    """去掉 ``--`` 行注释（不碰字符串里的减号）。"""
    out: list[str] = []
    i, n, quote = 0, len(sql), ""
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and sql.startswith("--", i):
            while i < n and sql[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def split_statements(sql: str) -> list[str]:
    """按顶层分号拆分多条语句（括号内与字符串内的分号不切）。"""
    stmts: list[str] = []
    buf: list[str] = []
    depth, i, quote = 0, 0, ""
    while i < len(sql):
        ch = sql[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            text = "".join(buf).strip()
            if text:
                stmts.append(text)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    text = "".join(buf).strip()
    if text:
        stmts.append(text)
    return stmts


def _split_top_level(body: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth, i, quote = 0, 0, ""
    while i < len(body):
        ch = body[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                if i + 1 < len(body) and body[i + 1] == quote:
                    buf.append(body[i + 1])
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _to_qmark(sql: str) -> str:
    """``?`` 占位符 → pymysql 的 ``%s``（跳过字符串字面量）。"""
    out: list[str] = []
    i, n, quote = 0, len(sql), ""
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = ""
            elif ch == "\\" and quote in "'\"":
                if i + 1 < n:
                    out.append(sql[i + 1])
                    i += 2
                    continue
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_RESERVED_IDENTS = frozenset({"key", "value", "role", "groups", "rank", "system"})


_KEYWORD_KEEP = frozenset({"primary", "duplicate", "foreign"})  # KEY 在这些词后是语法关键字


def _quote_reserved(sql: str) -> str:
    """给 MySQL 保留字列名加反引号（``kv.key`` 这类），跳过字符串字面量。"""
    out: list[str] = []
    i, n, quote, prev = 0, len(sql), "", ""
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            word = sql[i:j]
            low = word.lower()
            keep = low == "key" and prev in _KEYWORD_KEEP
            out.append(word if keep else (f"`{word}`" if low in _RESERVED_IDENTS else word))
            prev = low
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def mysql_sql(sql: str) -> str:
    """把可移植 SQL 翻译成 MySQL 方言。"""
    s = _quote_reserved(sql)
    s = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT IGNORE INTO", s, flags=re.I)
    s = re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", "REPLACE INTO", s, flags=re.I)
    if re.match(r"\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", s, re.I):
        # MySQL 没有 CREATE INDEX IF NOT EXISTS，重名由调用方忽略 1061
        s = re.sub(r"\bIF\s+NOT\s+EXISTS\s+", "", s, flags=re.I)
    s = re.sub(
        r"\bON\s+CONFLICT\s*\([^)]*\)\s*DO\s+UPDATE\s+SET\b",
        "ON DUPLICATE KEY UPDATE",
        s,
        flags=re.I,
    )
    if re.search(r"\bON\s+DUPLICATE\s+KEY\s+UPDATE\b", s, re.I):
        s = re.sub(r"\bexcluded\.`?(\w+)`?", r"VALUES(\1)", s)
    # 让只读工具里的 SQLite 习惯查询在内置 MySQL 库上也能跑
    if re.search(r"\bsqlite_master\b", s, re.I):
        s = re.sub(
            r"\bsqlite_master\b",
            "(SELECT table_name AS name, 'table' AS type FROM information_schema.tables "
            "WHERE table_schema=DATABASE()) AS sqlite_master",
            s,
            flags=re.I,
        )
    return _to_qmark(s)


# ---------------------------------------------------------------------------
# 建表语句转换
# ---------------------------------------------------------------------------

_TABLE_OPTS = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
INDEXED_TEXT_BYTES = "VARCHAR(400)"  # 400*4=1600 < 3072，utf8mb4 索引前缀安全
_PK_HINT = re.compile(r"\b(PRIMARY\s+KEY|UNIQUE)\b", re.I)


def _table_indexed_columns(stmt: str, table: str, sink: dict[str, set[str]]) -> None:
    """收集建表语句里的 PRIMARY KEY / UNIQUE 列，这些列不能是 LONGTEXT。"""
    m = re.search(r"\((.*)\)", stmt, re.S)
    if not m:
        return
    for item in _split_top_level(m.group(1)):
        head = item.split("(", 1)[0].upper()
        if not head.startswith(("PRIMARY KEY", "UNIQUE", "KEY ", "INDEX ")):
            continue
        cols = re.search(r"\(([^)]*)\)", item)
        if not cols:
            continue
        sink.setdefault(table, set()).update(
            c.strip().strip("`\"").split("(")[0].strip().lower()
            for c in cols.group(1).split(",")
            if c.strip()
        )


def _column_ddl(item: str, indexed: set[str]) -> str:
    m = re.match(r"^(`?)(\w+)(`?)\s+([A-Za-z]+)\s*(.*)$", item, re.S)
    if not m:
        return item
    col = m.group(2)
    typ = m.group(4).upper()
    rest = m.group(5).strip()
    upper = rest.upper()

    if typ in ("INTEGER", "INT", "BIGINT") and "AUTOINCREMENT" in upper:
        # MySQL 要求 AUTO_INCREMENT 出现在 PRIMARY KEY 之前
        rest = re.sub(r"\bAUTOINCREMENT\b", "", rest, flags=re.I)
        rest = re.sub(r"\bPRIMARY\s+KEY\b", "", rest, flags=re.I).strip(" ,")
        tail = " ".join(p for p in ("NOT NULL", rest, "AUTO_INCREMENT", "PRIMARY KEY") if p)
        return f"{col} BIGINT {tail}"
    elif typ in ("TEXT", "CLOB"):
        if col.lower() in indexed or _PK_HINT.search(rest):
            typ = INDEXED_TEXT_BYTES
        else:
            # MySQL 的 TEXT 家族不能带默认值，去掉 DEFAULT ''
            rest = re.sub(r"\s+DEFAULT\s+'(?:[^']|'')*'", "", rest, flags=re.I)
            rest = re.sub(r'\s+DEFAULT\s+"(?:[^"]|"")*"', "", rest, flags=re.I)
            rest = re.sub(r"\s+DEFAULT\s+NULL", "", rest, flags=re.I)
            typ = "LONGTEXT"
    elif typ in ("BLOB",):
        typ = "LONGBLOB"
        rest = re.sub(r"\s+DEFAULT\s+'(?:[^']|'')*'", "", rest, flags=re.I)
    elif typ == "REAL":
        typ = "DOUBLE"
    elif typ == "BOOLEAN":
        typ = "TINYINT"
    elif typ == "INTEGER":
        typ = "BIGINT"

    return f"{col} {typ}{(' ' + rest) if rest else ''}"


def mysql_ddl(script: str) -> list[str]:
    """把一份 SQLite 建表脚本转成 MySQL 语句列表。"""
    cleaned = _strip_comments(script)
    stmts = split_statements(cleaned)

    indexed: dict[str, set[str]] = {}
    for stmt in stmts:
        head = stmt.lstrip()
        m = re.match(
            r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s+ON\s+`?(\w+)`?\s*\(([^)]*)\)",
            head,
            re.I,
        )
        if m:
            indexed.setdefault(m.group(2).lower(), set()).update(
                c.strip().strip("`\"").lower() for c in m.group(3).split(",") if c.strip()
            )

    out: list[str] = []
    for stmt in stmts:
        head = stmt.lstrip()
        tm = re.match(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s*\(",
            head,
            re.I,
        )
        if tm:
            table = tm.group(1)
            _table_indexed_columns(stmt, table.lower(), indexed)
        if not tm:
            if re.match(r"CREATE\s+(?:UNIQUE\s+)?INDEX\b", head, re.I):
                out.append(re.sub(r"IF\s+NOT\s+EXISTS\s+", "", stmt, flags=re.I))
            else:
                out.append(stmt)
            continue

        table = tm.group(1)
        open_at = head.index("(", tm.end() - 1)
        close_at = head.rindex(")")
        body = head[open_at + 1: close_at]
        cols = [
            _column_ddl(part, indexed.get(table.lower(), set()))
            for part in _split_top_level(body)
        ]
        out.append(
            f"CREATE TABLE IF NOT EXISTS {table} (\n  "
            + ",\n  ".join(cols)
            + f"\n) {_TABLE_OPTS}"
        )
    return out


def column_ddl(ddl: str) -> str:
    """单列 DDL 方言化，用于 ``ALTER TABLE ... ADD COLUMN``。"""
    text = re.sub(r"\bINTEGER\b", "BIGINT", ddl, flags=re.I)
    text = re.sub(r"\bREAL\b", "DOUBLE", text, flags=re.I)
    # MySQL 的 TEXT 不能带默认值，改成变长字符
    return re.sub(r"\bTEXT\b", "VARCHAR(400)", text, flags=re.I)


# ---------------------------------------------------------------------------
# 连接封装
# ---------------------------------------------------------------------------


class Cur:
    """游标薄包装：两种驱动都提供 fetchone/fetchall/lastrowid/rowcount。"""

    __slots__ = ("_c", "backend")

    def __init__(self, cur: Any, backend: str) -> None:
        self._c = cur
        self.backend = backend

    def __getattr__(self, name: str) -> Any:
        return getattr(self._c, name)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._c)

    def close(self) -> None:
        try:
            self._c.close()
        except Exception:
            pass


class Conn:
    """跨方言连接：``execute`` 自动翻译 SQL，其余交给底层驱动。"""

    def __init__(self, backend: str, raw: Any) -> None:
        self.backend = backend
        self.raw = raw
        self.generation = _generation

    # -- 执行 ---------------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] = ()) -> Cur:
        if self.backend == "sqlite":
            cur = self.raw.execute(sql, tuple(params or ()))
            return Cur(cur, "sqlite")
        return Cur(self._mysql_execute(sql, params), "mysql")

    def executemany(self, sql: str, seq: Sequence[Sequence[Any]]) -> Cur:
        rows = list(seq)
        if self.backend == "sqlite":
            cur = self.raw.executemany(sql, [tuple(r) for r in rows])
            return Cur(cur, "sqlite")
        cur = self.raw.cursor()
        cur.executemany(mysql_sql(sql), [tuple(r) for r in rows])
        return Cur(cur, "mysql")

    def _mysql_execute(self, sql: str, params: Sequence[Any]) -> Any:
        import pymysql

        pragma = re.match(r"\s*PRAGMA\s+table_info\s*\(\s*['\"`]?([\w]+)['\"`]?\s*\)", sql, re.I)
        if pragma:
            sql = (
                "SELECT COLUMN_NAME AS name, DATA_TYPE AS type, "
                "IF(IS_NULLABLE='YES',0,1) AS notnull "
                "FROM information_schema.columns "
                "WHERE table_schema=DATABASE() AND table_name=%s "
                "ORDER BY ORDINAL_POSITION"
            )
            params = (pragma.group(1),)
        else:
            sql = mysql_sql(sql)

        last_error: Exception | None = None
        for attempt in (0, 1):
            try:
                cur = self.raw.cursor()
                cur.execute(sql, tuple(params) if params else None)
                return cur
            except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as exc:
                code = exc.args[0] if exc.args else 0
                last_error = exc
                if attempt == 0 and code in (2006, 2013, 0):
                    try:
                        self.raw.close()
                    except Exception:
                        pass
                    self.raw = _pool_get()
                    continue
                raise
        raise last_error  # pragma: no cover

    def executescript(self, sql: str) -> None:
        if self.backend == "sqlite":
            self.raw.executescript(sql)
            return
        for stmt in mysql_ddl(sql):
            try:
                self.execute(stmt)
            except Exception as exc:  # 索引重名 / 表已存在都属正常重跑
                code = getattr(exc, "args", [0])[0]
                if code in (1050, 1061, 1060):
                    continue
                raise

    # -- 事务与自省 ---------------------------------------------------------
    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        try:
            self.raw.rollback()
        except Exception:
            pass

    def close(self) -> None:
        raw, self.raw = self.raw, None
        if raw is None:
            return
        if self.backend == "mysql" and self.generation == _generation:
            _pool_put(raw)  # 归还池，不真关：下次请求省掉 130~200ms 握手
            return
        try:
            raw.close()
        except Exception:
            pass

    def tables(self) -> list[str]:
        if self.backend == "sqlite":
            rows = self.raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            return [r["name"] for r in rows]
        rows = self.execute(
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema=DATABASE() AND table_type='BASE TABLE' ORDER BY table_name"
        ).fetchall()
        return [r["name"] for r in rows]

    def table_info(self, table: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.execute(f"PRAGMA table_info({table})").fetchall()]

    def table_info_many(self, tables: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        """一次取回多张表的列信息，避免远程库逐表往返。"""
        if self.backend == "sqlite":
            return {t: self.table_info(t) for t in tables}
        rows = self.execute(
            "SELECT table_name AS tbl, column_name AS name, data_type AS type "
            "FROM information_schema.columns WHERE table_schema=DATABASE() "
            "ORDER BY table_name, ordinal_position"
        ).fetchall()
        out: dict[str, list[dict[str, Any]]] = {t: [] for t in tables}
        for row in rows:
            if row["tbl"] in out:
                out[row["tbl"]].append({"name": row["name"], "type": row["type"]})
        return out

    def count_rows_many(self, tables: Sequence[str]) -> dict[str, int]:
        """一次取回多张表的行数；MySQL 用 UNION ALL 合并成一条语句。"""
        names = list(tables)
        if not names:
            return {}
        if self.backend == "sqlite":
            return {t: self.count_rows(t) for t in names}
        union = " UNION ALL ".join(
            f"SELECT '{t}' AS name, COUNT(*) AS n FROM `{t}`" for t in names
        )
        return {row["name"]: int(row["n"]) for row in self.execute(union).fetchall()}

    def count_rows(self, table: str) -> int:
        quote = "`" if self.backend == "mysql" else '"'
        row = self.execute(f"SELECT COUNT(*) AS n FROM {quote}{table}{quote}").fetchone()
        return int(row["n"])

    def begin(self) -> None:
        if self.backend == "mysql":
            self.raw.begin()
        else:
            if not self.raw.in_transaction:
                self.raw.execute("BEGIN")


def _mysql_connect(conf: dict[str, Any]) -> Any:
    import pymysql
    from pymysql.cursors import DictCursor

    raw = pymysql.connect(
        **conf, cursorclass=DictCursor, autocommit=True,
        connect_timeout=4, read_timeout=5, write_timeout=5,
    )
    # PyMySQL 没有公开的超时设置方法，握手后恢复长查询的读写时限。
    raw._read_timeout = raw._write_timeout = 180
    return raw


def _create_database(conf: dict[str, Any]) -> None:
    raw = _mysql_connect({**conf, "database": None})
    try:
        with raw.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{conf['database']}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        raw.close()


def _pool_get() -> Any:
    """从池里借一条 MySQL 连接；池空或连接失效就新建。"""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = queue.LifoQueue(maxsize=_POOL_SIZE)
        pool = _pool
    conf = mysql_conf()
    while True:
        try:
            raw, released_at = pool.get_nowait()
        except queue.Empty:
            break
        try:
            if not getattr(raw, "open", False):
                raise RuntimeError("closed")
            if time.monotonic() - released_at > _POOL_IDLE_PING:
                # ping(reconnect=True) 会自动重连，省掉一次完整握手
                raw.ping(reconnect=True)
            return raw
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
            continue
    return _mysql_connect(conf)


def _pool_put(raw: Any) -> None:
    """归还连接：先收尾未结束的事务，池满就真关掉。"""
    if raw is None:
        return
    pool = _pool
    if pool is None:
        try:
            raw.close()
        except Exception:
            pass
        return
    try:
        if not getattr(raw, "open", False):
            return
        raw.rollback()  # autocommit 下无副作用；有残留事务则清干净
    except Exception:
        try:
            raw.close()
        except Exception:
            pass
        return
    try:
        pool.put_nowait((raw, time.monotonic()))
    except queue.Full:
        try:
            raw.close()
        except Exception:
            pass


def _pool_drain() -> None:
    """换库 / 自测隔离用：把池里所有连接真关掉。"""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is None:
        return
    while True:
        try:
            raw, _ = pool.get_nowait()
        except queue.Empty:
            break
        try:
            raw.close()
        except Exception:
            pass


def generation() -> int:
    """连接代次：换库后自增，模块用它判断本地缓存（建表标志）是否过期。"""
    return _generation


def connect() -> Conn:
    """新建一条连接（不做线程缓存），迁移脚本与自测用。"""
    if backend() == "mysql":
        import pymysql

        try:
            return Conn("mysql", _pool_get())
        except pymysql.err.OperationalError as exc:
            if exc.args and exc.args[0] == 1049:  # 库不存在，建完再来
                _create_database(mysql_conf())
                return Conn("mysql", _pool_get())
            raise
    path = Path(settings.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(path), timeout=15, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA foreign_keys=ON")
    return Conn("sqlite", raw)


def connection() -> Conn:
    """换库后，其他线程首次取用时关闭旧连接，不能放回新库的池子。"""
    conn = getattr(_local, "conn", None)
    if conn is None or conn.generation != _generation:
        if conn is not None:
            conn.close()
        conn = connect()
        _local.conn = conn
    return conn


# ---------------------------------------------------------------------------
# 本地索引库：向量 + 全文分块固定落本地 SQLite，不随 db_url 上远程。
# ---------------------------------------------------------------------------

_index_local = threading.local()


def _connect_index() -> Conn:
    path = Path(settings.index_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA synchronous=NORMAL")
    return Conn("sqlite", raw)


def index_connection() -> Conn:
    """每线程一条本地索引库长连接（SQLite），与业务库完全隔离。"""
    conn = getattr(_index_local, "conn", None)
    if conn is None:
        conn = _connect_index()
        _index_local.conn = conn
    return conn


def init_index_schema(script: str) -> None:
    """在本地索引库建索引表（幂等）。"""
    index_connection().executescript(script)


@contextmanager
def index_transaction() -> Iterator[Conn]:
    conn = index_connection()
    try:
        conn.begin()
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def close_thread_connections() -> None:
    """释放当前线程的连接，不切换数据库或清理其他线程的池。"""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        del _local.conn
    iconn = getattr(_index_local, "conn", None)
    if iconn is not None:
        iconn.close()
        del _index_local.conn


def reset() -> None:
    """丢弃当前线程的连接；切换库或自测隔离时调用。"""
    close_thread_connections()
    _pool_drain()
    global _generation
    _generation += 1


@contextmanager
def transaction() -> Iterator[Conn]:
    conn = connection()
    try:
        conn.begin()
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_schema(script: str) -> None:
    """建表（幂等）。MySQL 侧自动转换成对应 DDL。"""
    connection().executescript(script)


def init_sqlite_schema(path: Path, script: str) -> None:
    """给迁移脚本用：直接对一个 SQLite 文件建表。"""
    raw = sqlite3.connect(str(path))
    try:
        raw.executescript(script)
        raw.commit()
    finally:
        raw.close()
