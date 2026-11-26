"""SQLite 持久化：班次、名单版本、核查结论。

设计要点
========
- 每个班次一行 ``shifts``，保存**固定记录号后**的当前底稿与最近求解结论，
  以及不可变的抽样参数（seed / quotas）和当前生效版本号。
- 每次底稿补正成功都在 ``list_versions`` 留一个不可变版本快照（底稿、求解、
  当版名单），旧版名单与估值因此始终可查。
- 核查结论是**班次级身份事实**，按
  ``(shift, 原记录号规范编码, 门, from, to)`` 唯一。版本名单只决定哪些身份
  “仍入选”，从而自然实现跨版携带与迟到回填。
- 换版的“插版本行 + 推进当前版本指针”在同一个 SQLite 事务里提交；任何一步
  失败整体回滚，原名单/估值不受影响。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from .audit import rid_token

DEFAULT_DB_FILENAME = "audit.db"

# 单 uvicorn 进程 / Compose 单副本部署下，串行化“读当前版本 -> 写下一版本”
# 以及结论的 check-then-insert，避免版本号竞争与幂等插入竞争。
# 多副本部署应进一步改用数据库序列/重试（见 README 未完成项）。
WRITE_LOCK = threading.RLock()

_default_path: Optional[str] = None
_initialized_paths: set[str] = set()
_init_lock = threading.Lock()


class StoreConflict(Exception):
    """写入冲突（如同一笔已有相反结论）。"""


class NotFound(Exception):
    """班次 / 版本 / 名单条目不存在。"""


def db_path() -> str:
    """SQLite 文件位置。

    优先级：``AUDIT_DB_PATH`` 环境变量 > 当前工作目录下 audit.db（若可写）>
    系统临时目录。Docker 镜像通过 ENV 固定为 /data/audit.db。
    """
    global _default_path
    env_path = os.environ.get("AUDIT_DB_PATH")
    if env_path:
        return env_path
    if _default_path is not None:
        return _default_path
    candidate = os.path.join(os.getcwd(), DEFAULT_DB_FILENAME)
    try:
        with open(candidate, "a", encoding="utf-8"):
            pass
        _default_path = candidate
    except OSError:
        _default_path = os.path.join(
            tempfile.gettempdir(), f"access_audit_{os.getuid()}.db"
        )
    return _default_path


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = db_path()
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        # 兼容测试在 import 后通过环境变量/monkeypatch 更换 DB 路径：
        # 首次连接某个新路径时惰性建表。
        if path == ":memory:":
            conn.executescript(_SCHEMA)
        elif path not in _initialized_paths:
            with _init_lock:
                if path not in _initialized_paths:
                    conn.executescript(_SCHEMA)
                    conn.commit()
                    _initialized_paths.add(path)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS shifts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    request_json    TEXT NOT NULL,
    solve_json      TEXT NOT NULL,
    feasible        INTEGER NOT NULL,
    seed            INTEGER,
    quotas_json     TEXT,
    current_version INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS list_versions (
    shift_code   TEXT NOT NULL,
    version      INTEGER NOT NULL,
    request_json TEXT NOT NULL,
    solve_json   TEXT NOT NULL,
    seed         INTEGER NOT NULL,
    quotas_json  TEXT NOT NULL,
    items_json   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (shift_code, version)
);

CREATE TABLE IF NOT EXISTS verdicts (
    shift_code       TEXT NOT NULL,
    rid_token        TEXT NOT NULL,
    record_id_json   TEXT NOT NULL,
    door             TEXT NOT NULL,
    direction_from   TEXT NOT NULL,
    direction_to     TEXT NOT NULL,
    passed           INTEGER NOT NULL,
    source_version   INTEGER,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (shift_code, rid_token, door, direction_from, direction_to)
);

CREATE INDEX IF NOT EXISTS idx_versions_shift ON list_versions(shift_code);
CREATE INDEX IF NOT EXISTS idx_verdicts_shift ON verdicts(shift_code);
"""


def init_db() -> None:
    path = db_path()
    parent = os.path.dirname(os.path.abspath(path))
    # :memory: 或当前目录时 parent 始终存在
    if path != ":memory:":
        os.makedirs(parent, exist_ok=True)
    with connect() as conn:
        conn.executescript(_SCHEMA)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------- 行 <-> dict ----------
def _shift_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "shift_code": row["code"],
        "code": row["code"],
        "request": json.loads(row["request_json"]),
        "solve": json.loads(row["solve_json"]),
        "feasible": bool(row["feasible"]),
        "seed": row["seed"],
        "quotas": json.loads(row["quotas_json"]) if row["quotas_json"] else None,
        "current_version": row["current_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _version_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "shift_code": row["shift_code"],
        "version": row["version"],
        "request": json.loads(row["request_json"]),
        "solve": json.loads(row["solve_json"]),
        "seed": row["seed"],
        "quotas": json.loads(row["quotas_json"]),
        "items": json.loads(row["items_json"]),
        "created_at": row["created_at"],
    }


def _verdict_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "shift_code": row["shift_code"],
        "rid_token": row["rid_token"],
        "record_id_value": json.loads(row["record_id_json"]),
        "door": row["door"],
        "direction_from": row["direction_from"],
        "direction_to": row["direction_to"],
        "passed": bool(row["passed"]),
        "source_version": row["source_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# ---------- shifts ----------
def create_shift(
    code: str,
    request: dict,
    solve_result: dict,
    seed: Optional[int],
    quotas: Optional[dict],
    first_items: Optional[list[dict]],
) -> dict[str, Any]:
    now = utc_now_iso()
    feasible = 1 if solve_result.get("feasible") else 0
    with connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM shifts WHERE code=?", (code,)
        ).fetchone()
        if exists:
            raise StoreConflict(f"班次已存在：{code}")
        cur = conn.execute(
            """
            INSERT INTO shifts
              (code, request_json, solve_json, feasible, seed, quotas_json,
               current_version, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                code,
                json.dumps(request, ensure_ascii=False),
                json.dumps(solve_result, ensure_ascii=False),
                feasible,
                seed,
                json.dumps(quotas, ensure_ascii=False) if quotas is not None else None,
                1 if first_items is not None else None,
                now,
                now,
            ),
        )
        shift_pk = cur.lastrowid
        if first_items is not None:
            conn.execute(
                """
                INSERT INTO list_versions
                  (shift_code, version, request_json, solve_json, seed,
                   quotas_json, items_json, created_at)
                VALUES (?,1,?,?,?,?,?,?)
                """,
                (
                    code,
                    json.dumps(request, ensure_ascii=False),
                    json.dumps(solve_result, ensure_ascii=False),
                    seed,
                    json.dumps(quotas, ensure_ascii=False),
                    json.dumps(first_items, ensure_ascii=False),
                    now,
                ),
            )
        row = conn.execute("SELECT * FROM shifts WHERE id=?", (shift_pk,)).fetchone()
        return _shift_row_to_dict(row)


def get_shift(identifier: str | int) -> Optional[dict[str, Any]]:
    key = str(identifier)
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM shifts WHERE code=?", (key,)
        ).fetchone()
        if row is None and key.lstrip("-").isdigit():
            row = conn.execute(
                "SELECT * FROM shifts WHERE id=?", (int(key),)
            ).fetchone()
        return _shift_row_to_dict(row) if row else None


def require_shift(identifier: str) -> dict[str, Any]:
    shift = get_shift(identifier)
    if shift is None:
        raise NotFound(f"班次不存在：{identifier}")
    return shift


def list_shifts() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM shifts ORDER BY created_at, id"
        ).fetchall()
        return [_shift_row_to_dict(r) for r in rows]


def delete_shift(identifier: str) -> bool:
    shift = get_shift(identifier)
    if shift is None:
        return False
    code = shift["code"]
    with connect() as conn:
        conn.execute("DELETE FROM list_versions WHERE shift_code=?", (code,))
        conn.execute("DELETE FROM verdicts WHERE shift_code=?", (code,))
        conn.execute("DELETE FROM shifts WHERE code=?", (code,))
    return True


def save_sampling_config(
    code: str, seed: int, quotas: dict, items: list[dict], solve_result: dict, request: dict
) -> dict[str, Any]:
    """为已保存但尚无抽样配置的班次生成第 1 版名单。

    若已存在相同配置则幂等返回当前版本；配置不同则冲突。
    """
    with connect() as conn:
        row = conn.execute("SELECT * FROM shifts WHERE code=?", (code,)).fetchone()
        if row is None:
            raise NotFound(f"班次不存在：{code}")
        shift = _shift_row_to_dict(row)
        now = utc_now_iso()
        if shift["seed"] is not None:
            if shift["seed"] != seed or shift["quotas"] != quotas:
                raise StoreConflict(
                    "种子与名额在班次内固定；补正底稿会沿用原配置重抽，"
                    "不允许直接更换抽样参数"
                )
            vrow = conn.execute(
                "SELECT * FROM list_versions WHERE shift_code=? AND version=?",
                (code, shift["current_version"]),
            ).fetchone()
            return _version_row_to_dict(vrow)

        conn.execute(
            "UPDATE shifts SET seed=?, quotas_json=?, current_version=1, "
            "request_json=?, solve_json=?, feasible=?, updated_at=? WHERE code=?",
            (
                seed,
                json.dumps(quotas, ensure_ascii=False),
                json.dumps(request, ensure_ascii=False),
                json.dumps(solve_result, ensure_ascii=False),
                1 if solve_result.get("feasible") else 0,
                now,
                code,
            ),
        )
        conn.execute(
            """
            INSERT INTO list_versions
              (shift_code, version, request_json, solve_json, seed,
               quotas_json, items_json, created_at)
            VALUES (?,1,?,?,?,?,?,?)
            """,
            (
                code,
                json.dumps(request, ensure_ascii=False),
                json.dumps(solve_result, ensure_ascii=False),
                seed,
                json.dumps(quotas, ensure_ascii=False),
                json.dumps(items, ensure_ascii=False),
                now,
            ),
        )
        vrow = conn.execute(
            "SELECT * FROM list_versions WHERE shift_code=? AND version=1", (code,)
        ).fetchone()
        return _version_row_to_dict(vrow)


# ---------- versions ----------
def _insert_version_row(
    conn: sqlite3.Connection,
    code: str,
    next_version: int,
    request: dict,
    solve_result: dict,
    seed: int,
    quotas: dict,
    items: list[dict],
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO list_versions
          (shift_code, version, request_json, solve_json, seed,
           quotas_json, items_json, created_at)
        VALUES (?,?,?,?,?,?,?,?)
        """,
        (
            code,
            next_version,
            json.dumps(request, ensure_ascii=False),
            json.dumps(solve_result, ensure_ascii=False),
            seed,
            json.dumps(quotas, ensure_ascii=False),
            json.dumps(items, ensure_ascii=False),
            now,
        ),
    )


def _advance_shift_current(
    conn: sqlite3.Connection,
    code: str,
    next_version: int,
    request: dict,
    solve_result: dict,
    now: str,
) -> None:
    conn.execute(
        """
        UPDATE shifts
           SET request_json=?, solve_json=?, feasible=?,
               current_version=?, updated_at=?
         WHERE code=?
        """,
        (
            json.dumps(request, ensure_ascii=False),
            json.dumps(solve_result, ensure_ascii=False),
            1 if solve_result.get("feasible") else 0,
            next_version,
            now,
            code,
        ),
    )


def create_next_version(
    code: str,
    request: dict,
    solve_result: dict,
    items: list[dict],
) -> dict[str, Any]:
    """用班次既有的 seed/quotas 落一版新名单，并把它置为生效版。

    调用前 service 必须已确认 solve_result.feasible。插入版本行与推进指针
    在同一事务；``_advance_shift_current`` 若抛错，前一条插入一并回滚。
    """
    now = utc_now_iso()
    with WRITE_LOCK:
        with connect() as conn:
            row = conn.execute("SELECT * FROM shifts WHERE code=?", (code,)).fetchone()
            if row is None:
                raise NotFound(f"班次不存在：{code}")
            shift = _shift_row_to_dict(row)
            if shift["seed"] is None or shift["quotas"] is None:
                raise StoreConflict("该班次尚未设置 seed/quotas，不能换版")
            next_version = (shift["current_version"] or 0) + 1
            _insert_version_row(
                conn,
                code,
                next_version,
                request,
                solve_result,
                shift["seed"],
                shift["quotas"],
                items,
                now,
            )
            _advance_shift_current(
                conn, code, next_version, request, solve_result, now
            )
            vrow = conn.execute(
                "SELECT * FROM list_versions WHERE shift_code=? AND version=?",
                (code, next_version),
            ).fetchone()
            return _version_row_to_dict(vrow)


def get_version(code: str, version: Optional[int] = None) -> dict[str, Any]:
    shift = require_shift(code)
    target = version if version is not None else shift["current_version"]
    if target is None:
        raise NotFound("该班次尚未生成名单版本")
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM list_versions WHERE shift_code=? AND version=?",
            (shift["code"], target),
        ).fetchone()
    if row is None:
        raise NotFound(f"名单版本不存在：{shift['code']} v{target}")
    v = _version_row_to_dict(row)
    v["is_effective_version"] = target == shift["current_version"]
    v["effective_version"] = shift["current_version"]
    return v


def list_versions(code: str) -> list[dict[str, Any]]:
    shift = require_shift(code)
    with connect() as conn:
        rows = conn.execute(
            "SELECT version, created_at, seed, quotas_json, items_json "
            "FROM list_versions WHERE shift_code=? ORDER BY version",
            (shift["code"],),
        ).fetchall()
    out = []
    for r in rows:
        items = json.loads(r["items_json"])
        out.append(
            {
                "version": r["version"],
                "created_at": r["created_at"],
                "seed": r["seed"],
                "quotas": json.loads(r["quotas_json"]),
                "list_size": len(items),
                "is_effective_version": r["version"] == shift["current_version"],
            }
        )
    return out


# ---------- verdicts ----------
def load_snapshot(
    identifier: str, version: Optional[int] = None
) -> tuple[dict[str, Any], Optional[dict[str, Any]], list[dict[str, Any]]]:
    """同一 SQLite 连接/读事务内取 shift、指定（或生效）版本、全部结论。

    保证“名单与估值对应同一生效版”：版本指针、版本快照、结论集合来自同一
    一致性读快照，不会读到换版/回填交错产生的拼接状态。
    """
    key = str(identifier)
    with connect() as conn:
        # 显式开启读事务：shift 指针、版本快照、结论集合来自同一一致性快照，
        # 不会读到换版/回填交错产生的拼接状态。
        conn.execute("BEGIN")
        row = conn.execute("SELECT * FROM shifts WHERE code=?", (key,)).fetchone()
        if row is None and key.lstrip("-").isdigit():
            row = conn.execute("SELECT * FROM shifts WHERE id=?", (int(key),)).fetchone()
        if row is None:
            raise NotFound(f"班次不存在：{identifier}")
        shift = _shift_row_to_dict(row)

        target = version if version is not None else shift["current_version"]
        vdict: Optional[dict[str, Any]] = None
        if target is not None:
            vrow = conn.execute(
                "SELECT * FROM list_versions WHERE shift_code=? AND version=?",
                (shift["code"], target),
            ).fetchone()
            if vrow is None:
                raise NotFound(f"名单版本不存在：{shift['code']} v{target}")
            vdict = _version_row_to_dict(vrow)
            vdict["is_effective_version"] = target == shift["current_version"]
            vdict["effective_version"] = shift["current_version"]

        vrows = conn.execute(
            "SELECT * FROM verdicts WHERE shift_code=? ORDER BY created_at",
            (shift["code"],),
        ).fetchall()
        verdicts = [_verdict_row_to_dict(r) for r in vrows]
        return shift, vdict, verdicts


def list_verdicts(code: str) -> list[dict[str, Any]]:
    shift = require_shift(code)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM verdicts WHERE shift_code=? ORDER BY created_at",
            (shift["code"],),
        ).fetchall()
    return [_verdict_row_to_dict(r) for r in rows]


def put_verdicts(
    code: str,
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """原子写入一批结论（同身份同结论幂等，异结论 StoreConflict 整批回滚）。"""
    with WRITE_LOCK:
        return _put_verdicts_inner(code, entries)


def _put_verdicts_inner(
    code: str,
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """put_verdicts 的无锁实现（外层已持 WRITE_LOCK）。"""
    now = utc_now_iso()
    results: list[dict[str, Any]] = []
    with connect() as conn:
        srow = conn.execute("SELECT code FROM shifts WHERE code=?", (code,)).fetchone()
        if srow is None:
            raise NotFound(f"班次不存在：{code}")
        for e in entries:
            rid = e["record_id"]
            token = rid_token(rid)
            door = e["door"]
            frm = e["direction_from"]
            to = e["direction_to"]
            passed = 1 if e["passed"] else 0
            row = conn.execute(
                """
                SELECT * FROM verdicts
                 WHERE shift_code=? AND rid_token=? AND door=?
                   AND direction_from=? AND direction_to=?
                """,
                (code, token, door, frm, to),
            ).fetchone()
            if row is not None:
                existing = _verdict_row_to_dict(row)
                if existing["passed"] == bool(passed):
                    results.append({**existing, "status": "duplicate"})
                    continue
                raise StoreConflict(
                    "结论冲突：同一笔（原记录号=%r, 门=%s, %s->%s）已有相反结论"
                    % (rid, door, frm, to)
                )
            conn.execute(
                """
                INSERT INTO verdicts
                  (shift_code, rid_token, record_id_json, door,
                   direction_from, direction_to, passed, source_version,
                   created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    code,
                    token,
                    token,
                    door,
                    frm,
                    to,
                    passed,
                    e.get("source_version"),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM verdicts
                 WHERE shift_code=? AND rid_token=? AND door=?
                   AND direction_from=? AND direction_to=?
                """,
                (code, token, door, frm, to),
            ).fetchone()
            results.append({**_verdict_row_to_dict(row), "status": "created"})
    return results
