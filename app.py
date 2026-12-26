"""求职数据仪表盘：FastAPI 只读查询 SQLite（支持 applications 与 applications_v2 双 schema）。

API:
- GET /api/overview   总览：真实漏斗 / 状态 / 来源 / 城市 / 关键词 / 薪资分布 / 锚定 MAX(ts) 近7天投递
- GET /api/trend      趋势：动态全渠道按天投递量（来源拆分 + 有效投递数）
- GET /api/detail     明细：分页 + 城市/来源/状态/关键词/hide_skipped 筛选
- GET /api/companies  公司去重统计：按规范化公司名聚合投递与互动反馈
- GET /api/healthz    健康检查：ok + 实际使用的 DB 路径 + 数据来源（env/local/demo）

数据库解析顺序
--------------
1. 环境变量 ``JOBINTEL_DB`` 指向的文件（显式指定；文件不存在直接报错，不静默降级）；
2. 本机真实库 ``../jobintel/data/jobintel.db``（开发者机器上沿用旧路径，source=local）；
3. 仓库内置合成 demo 库 ``demo/jobintel_demo.db``（外部 clone 没有第 2 条路径，自动落到这里）；
4. 都没有：抛出带下一步指引的 RuntimeError。
生成 demo 数据：``python3 scripts/make_demo_db.py``。
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEMO_DB_PATH = BASE_DIR / "demo" / "jobintel_demo.db"
# 开发者机器上的真实库（旧版默认路径）；公开 clone 里不存在
LEGACY_DB_PATH = BASE_DIR.parent / "jobintel" / "data" / "jobintel.db"

EFFECTIVE_STATUSES = ("applied", "uncertain", "verified")
EFFECTIVE_SQL_LIST = "('applied', 'uncertain', 'verified')"

SALARY_EDGES = [(0, 5), (5, 8), (8, 10), (10, 15), (15, 20), (20, 30), (30, 1e9)]
SALARY_LABELS = ["<5k", "5-8k", "8-10k", "10-15k", "15-20k", "20-30k", "30k+"]


@dataclass(frozen=True)
class SchemaAdapter:
    """描述当前 SQLite 库选用的主表及字段映射。"""

    table: str
    source_expr: str
    status_expr: str
    ts_expr: str
    bulk_col: str
    bulk_threshold: int
    job_expr: str
    company_expr: str
    company_norm_expr: str
    salary_raw_expr: str
    city_expr: str
    keyword_expr: str
    reason_expr: str
    score_expr: str
    has_engagement: bool
    has_salary_cols: bool


def resolve_db_path(
    env: Mapping[str, str] | None = None,
    demo_path: Path | None = None,
    legacy_path: Path | None = None,
) -> tuple[Path, str]:
    """按 JOBINTEL_DB → 本机真实库 → demo 库 → 报错 的顺序解析数据库路径。

    返回 ``(数据库路径, 来源)``，来源取值 ``"env"`` / ``"local"`` / ``"demo"``。
    ``demo_path`` / ``legacy_path`` 仅用于测试替换对应位置。
    """
    env = os.environ if env is None else env
    demo = Path(demo_path) if demo_path is not None else DEMO_DB_PATH
    legacy = Path(legacy_path) if legacy_path is not None else LEGACY_DB_PATH

    explicit = (env.get("JOBINTEL_DB") or "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.exists():
            # 显式指定却找不到：直接报错，不静默降级到 local/demo
            raise RuntimeError(
                "JOBINTEL_DB 指向的数据库不存在: %s\n"
                "请检查路径，或去掉 JOBINTEL_DB 使用本机真实库/内置 demo 数据。" % path
            )
        return path, "env"

    if legacy.exists():
        return legacy, "local"

    if demo.exists():
        return demo, "demo"

    raise RuntimeError(
        "找不到数据库：未设置环境变量 JOBINTEL_DB，本机真实库与内置 demo 库均不存在"
        "（检查过 %s 和 %s）。\n"
        "  · 生成合成 demo 数据后直接启动：python3 scripts/make_demo_db.py\n"
        "  · 或指向真实库：JOBINTEL_DB=/path/to/jobintel.db uvicorn app:app --port 8001"
        % (legacy, demo)
    )


DB_PATH, DB_SOURCE = resolve_db_path()

if DB_SOURCE == "local":
    print(
        "[jobintel-dashboard] 使用本机真实数据：%s" % DB_PATH,
        file=sys.stderr,
    )
elif DB_SOURCE == "demo":
    print(
        "[jobintel-dashboard] 未找到本机真实库，使用合成 demo 数据：%s\n"
        "                    真实数据请设置 JOBINTEL_DB=/path/to/jobintel.db" % DB_PATH,
        file=sys.stderr,
    )

app = FastAPI(title="求职数据仪表盘")


def _connect_ro(path: Path) -> sqlite3.Connection:
    """以 URI mode=ro + PRAGMA query_only=ON 打开只读连接。"""
    resolved = Path(path).resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def query(sql: str, params: tuple | list = ()) -> list[dict]:
    """只读查询，每次短连接。"""
    conn = _connect_ro(DB_PATH)
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _inspect_schema(conn: sqlite3.Connection) -> SchemaAdapter:
    """动态探测当前连接的表结构（支持测试期 monkeypatch DB_PATH）。"""
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "applications_v2" in tables:
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(applications_v2)").fetchall()
        }
        has_created = "created_at" in cols
        bulk_col = (
            "COALESCE(created_at,applied_at,'')"
            if has_created
            else "COALESCE(applied_at,'')"
        )
        company_norm = (
            "COALESCE(NULLIF(company_norm,''), LOWER(TRIM(COALESCE(company,''))))"
            if "company_norm" in cols
            else "LOWER(TRIM(COALESCE(company,'')))"
        )
        return SchemaAdapter(
            table="applications_v2",
            source_expr="LOWER(COALESCE(platform,''))" if "platform" in cols else "''",
            status_expr="LOWER(COALESCE(status,''))" if "status" in cols else "''",
            ts_expr="COALESCE(applied_at,'')" if "applied_at" in cols else "''",
            bulk_col=bulk_col,
            bulk_threshold=200,
            job_expr="COALESCE(title,'')" if "title" in cols else "''",
            company_expr="COALESCE(company,'')" if "company" in cols else "''",
            company_norm_expr=company_norm,
            salary_raw_expr="COALESCE(salary,'')" if "salary" in cols else "''",
            city_expr="COALESCE(city,'')" if "city" in cols else "''",
            keyword_expr="COALESCE(keyword,'')" if "keyword" in cols else "''",
            reason_expr="COALESCE(reason,'')" if "reason" in cols else "''",
            score_expr="score" if "score" in cols else "NULL",
            has_engagement={"read", "replied", "interview", "offer"} <= cols,
            has_salary_cols={"salary_min_k", "salary_unit"} <= cols,
        )

    if "applications" in tables:
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(applications)").fetchall()
        }
        has_created = "created_at" in cols
        has_ts = "ts" in cols
        if has_created and has_ts:
            bulk_col = "COALESCE(created_at,ts,'')"
        elif has_created:
            bulk_col = "COALESCE(created_at,'')"
        elif has_ts:
            bulk_col = "COALESCE(ts,'')"
        else:
            bulk_col = "''"

        return SchemaAdapter(
            table="applications",
            source_expr="LOWER(COALESCE(source,''))" if "source" in cols else "''",
            status_expr="LOWER(COALESCE(status,''))" if "status" in cols else "''",
            ts_expr="COALESCE(ts,'')" if has_ts else "''",
            bulk_col=bulk_col,
            bulk_threshold=200 if has_created else 50,
            job_expr="COALESCE(job,'')" if "job" in cols else "''",
            company_expr="COALESCE(company,'')" if "company" in cols else "''",
            company_norm_expr=(
                "LOWER(TRIM(COALESCE(company,'')))" if "company" in cols else "''"
            ),
            salary_raw_expr="COALESCE(salary_raw,'')" if "salary_raw" in cols else "''",
            city_expr="COALESCE(city,'')" if "city" in cols else "''",
            keyword_expr="COALESCE(keyword,'')" if "keyword" in cols else "''",
            reason_expr="COALESCE(reason,'')" if "reason" in cols else "''",
            score_expr="score" if "score" in cols else "NULL",
            has_engagement={"read", "replied", "interview", "offer"} <= cols,
            has_salary_cols={"salary_min_k", "salary_unit"} <= cols,
        )

    raise HTTPException(
        status_code=503, detail="数据库中未找到 applications 或 applications_v2 表"
    )


def _detect_bulk_minutes(
    conn: sqlite3.Connection, schema: SchemaAdapter
) -> tuple[list[str], int]:
    """识别同一分钟内有效投递 >= bulk_threshold 的批量导入分钟簇。"""
    rows = conn.execute(
        f"""SELECT substr({schema.bulk_col}, 1, 16) AS m, COUNT(*) AS c
            FROM {schema.table}
            WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
              AND substr({schema.bulk_col}, 1, 16) != ''
            GROUP BY m
            HAVING c >= ?
            ORDER BY m""",
        (schema.bulk_threshold,),
    ).fetchall()
    minutes = [r["m"] for r in rows]
    bulk_eff_count = sum(int(r["c"]) for r in rows)
    return minutes, bulk_eff_count


def _non_bulk_clause(
    schema: SchemaAdapter, bulk_minutes: list[str]
) -> tuple[str, list]:
    if not bulk_minutes:
        return "1=1", []
    placeholders = ",".join("?" for _ in bulk_minutes)
    return (
        f"substr({schema.bulk_col}, 1, 16) NOT IN ({placeholders})",
        list(bulk_minutes),
    )


def decode_boss_salary(raw: str) -> str:
    """解码 BOSS 直聘 PUA 混淆数字（0xE031-0xE03A 及旧版 0xE600-0xE609 -> 0-9）。"""
    out: list[str] = []
    for ch in raw:
        cp = ord(ch)
        if 0xE031 <= cp <= 0xE03A:
            out.append(chr(cp - 0xE031 + ord("0")))
        elif 0xE600 <= cp <= 0xE609:
            out.append(chr(cp - 0xE600 + ord("0")))
        else:
            out.append(ch)
    return "".join(out)


_SALARY_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(千|万|[kK])?")


def parse_salary_min_k(raw: str) -> float | None:
    """把原始薪资字符串解析为月薪下限（单位 K/月），无法解析返回 None。"""
    if not raw:
        return None
    s = decode_boss_salary(raw).strip()
    if not s or "面议" in s:
        return None
    base = s.split("·", 1)[0].strip()
    if any(u in base for u in ("元/时", "元每小时", "元/单", "元/周")):
        return None

    matches = _SALARY_NUM_RE.findall(base)
    if not matches:
        return None
    val_str, immediate_unit = matches[0]
    try:
        val = float(val_str)
    except ValueError:
        return None
    if val <= 0:
        return None

    is_annual = "年" in base
    unit_u = immediate_unit.upper()
    if unit_u in ("K", "千"):
        mk = val
    elif unit_u == "万":
        mk = val * 10.0 / 12.0 if is_annual else val * 10.0
    elif "万" in base:
        mk = val * 10.0 / 12.0 if is_annual else val * 10.0
    elif "K" in base or "k" in base or "千" in base:
        mk = val
    elif "元/天" in base or "元每天" in base:
        mk = val * 22.0 / 1000.0
    elif "元/年" in base or ("元" in base and is_annual):
        mk = val / 12000.0
    elif "元/月" in base or "元" in base:
        mk = val / 1000.0
    else:
        return None

    return mk if mk > 0 else None


def _bin_salaries(
    conn: sqlite3.Connection, schema: SchemaAdapter
) -> dict:
    bins = [0] * len(SALARY_EDGES)
    if schema.has_salary_cols:
        rows = conn.execute(
            f"""SELECT CASE salary_unit
                    WHEN '万' THEN salary_min_k * 10
                    WHEN '元/月' THEN salary_min_k / 1000.0
                    WHEN '元/天' THEN salary_min_k * 30 / 1000.0
                    ELSE salary_min_k END AS mk
               FROM {schema.table}
               WHERE salary_min_k IS NOT NULL AND salary_min_k > 0"""
        ).fetchall()
        values = [r["mk"] for r in rows]
    else:
        rows = conn.execute(
            f"""SELECT {schema.salary_raw_expr} AS s
                FROM {schema.table}
                WHERE {schema.salary_raw_expr} != ''"""
        ).fetchall()
        values = [
            mk for r in rows if (mk := parse_salary_min_k(r["s"])) is not None
        ]

    for mk in values:
        for i, (lo, hi) in enumerate(SALARY_EDGES):
            if lo <= mk < hi:
                bins[i] += 1
                break
    return {"labels": SALARY_LABELS, "bins": bins}


@app.get("/api/healthz")
def api_healthz() -> dict:
    """健康检查：确认进程活着且只读数据库可读。"""
    try:
        conn = _connect_ro(DB_PATH)
        try:
            schema = _inspect_schema(conn)
            rows = conn.execute(f"SELECT COUNT(*) c FROM {schema.table}").fetchone()[
                "c"
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:  # pragma: no cover - 损坏库才会走到
        raise HTTPException(status_code=503, detail="数据库不可读: %s" % exc) from exc
    return {"ok": True, "db": str(DB_PATH), "source": DB_SOURCE, "rows": rows}


@app.get("/api/overview")
def api_overview() -> dict:
    conn = _connect_ro(DB_PATH)
    try:
        schema = _inspect_schema(conn)
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM {schema.table}"
        ).fetchone()["c"]
        status = [
            dict(r)
            for r in conn.execute(
                f"SELECT {schema.status_expr} AS status, COUNT(*) AS c "
                f"FROM {schema.table} GROUP BY status ORDER BY c DESC"
            ).fetchall()
        ]
        sources = [
            dict(r)
            for r in conn.execute(
                f"SELECT {schema.source_expr} AS source, COUNT(*) AS c "
                f"FROM {schema.table} WHERE {schema.source_expr} != '' "
                f"GROUP BY source ORDER BY c DESC"
            ).fetchall()
        ]
        cities = [
            dict(r)
            for r in conn.execute(
                f"SELECT {schema.city_expr} AS city, COUNT(*) AS c "
                f"FROM {schema.table} WHERE {schema.city_expr} != '' "
                f"GROUP BY city ORDER BY c DESC LIMIT 10"
            ).fetchall()
        ]
        keywords = [
            dict(r)
            for r in conn.execute(
                f"SELECT {schema.keyword_expr} AS keyword, COUNT(*) AS c "
                f"FROM {schema.table} WHERE {schema.keyword_expr} != '' "
                f"GROUP BY keyword ORDER BY c DESC LIMIT 10"
            ).fetchall()
        ]
        salary = _bin_salaries(conn, schema)

        bulk_minutes, bulk_excluded = _detect_bulk_minutes(conn, schema)
        non_bulk_sql, non_bulk_params = _non_bulk_clause(schema, bulk_minutes)

        eng_cols = (
            "SUM(CASE WHEN COALESCE(read, 0) > 0 THEN 1 ELSE 0 END) AS read_c, "
            "SUM(CASE WHEN COALESCE(replied, 0) > 0 THEN 1 ELSE 0 END) AS replied_c, "
            "SUM(CASE WHEN COALESCE(interview, 0) > 0 THEN 1 ELSE 0 END) AS interview_c, "
            "SUM(CASE WHEN COALESCE(offer, 0) > 0 THEN 1 ELSE 0 END) AS offer_c"
            if schema.has_engagement
            else "0 AS read_c, 0 AS replied_c, 0 AS interview_c, 0 AS offer_c"
        )
        funnel_row = conn.execute(
            f"""SELECT COUNT(*) AS eff_c,
                       COUNT(DISTINCT CASE WHEN {schema.company_norm_expr} != ''
                             THEN {schema.company_norm_expr} END) AS uniq_comp,
                       {eng_cols}
                FROM {schema.table}
                WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                  AND {non_bulk_sql}""",
            non_bulk_params,
        ).fetchone()

        effective_applied = int(funnel_row["eff_c"] or 0)
        read_c = int(funnel_row["read_c"] or 0)
        replied_c = int(funnel_row["replied_c"] or 0)
        interview_c = int(funnel_row["interview_c"] or 0)
        offer_c = int(funnel_row["offer_c"] or 0)
        unique_companies = int(funnel_row["uniq_comp"] or 0)

        status_map = {r["status"]: int(r["c"]) for r in status}
        skipped_excluded = status_map.get("skipped", 0)
        failed_count = status_map.get("failed", 0)

        max_ts_row = conn.execute(
            f"SELECT MAX({schema.ts_expr}) AS max_ts FROM {schema.table} "
            f"WHERE {schema.ts_expr} != ''"
        ).fetchone()
        max_ts = (max_ts_row["max_ts"] or "") if max_ts_row else ""
        week_anchor_date = max_ts[:10] if len(max_ts) >= 10 else ""

        if week_anchor_date:
            week_rows = conn.execute(
                f"""SELECT substr({schema.ts_expr}, 1, 10) AS d, COUNT(*) AS c
                    FROM {schema.table}
                    WHERE {schema.ts_expr} != ''
                      AND {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                      AND substr({schema.ts_expr}, 1, 10) >= date(?, '-6 days')
                      AND substr({schema.ts_expr}, 1, 10) <= ?
                      AND {non_bulk_sql}
                    GROUP BY d
                    ORDER BY d ASC""",
                [week_anchor_date, week_anchor_date, *non_bulk_params],
            ).fetchall()
            week = [dict(r) for r in week_rows]
        else:
            week = []
    finally:
        conn.close()

    return {
        "total": total,
        "status": status,
        "sources": sources,
        "cities": cities,
        "keywords": keywords,
        "salary": salary,
        "week": week,
        "max_ts": max_ts,
        "week_anchor_date": week_anchor_date,
        "funnel": {
            "effective_applied": effective_applied,
            "read": read_c,
            "replied": replied_c,
            "interview": interview_c,
            "offer": offer_c,
            "unique_companies": unique_companies,
            "skipped_excluded": skipped_excluded,
            "bulk_excluded": bulk_excluded,
            "bulk_minutes": bulk_minutes,
            "failed_count": failed_count,
            "has_engagement_data": schema.has_engagement,
            "rates": {
                "read_rate": round(read_c / effective_applied, 4)
                if effective_applied
                else 0.0,
                "reply_rate": round(replied_c / effective_applied, 4)
                if effective_applied
                else 0.0,
                "interview_rate": round(interview_c / effective_applied, 4)
                if effective_applied
                else 0.0,
            },
        },
    }


@app.get("/api/trend")
def api_trend(days: int = Query(30, ge=1, le=365)) -> dict:
    conn = _connect_ro(DB_PATH)
    try:
        schema = _inspect_schema(conn)
        src_rows = conn.execute(
            f"""SELECT {schema.source_expr} AS src, COUNT(*) AS c
                FROM {schema.table}
                WHERE {schema.source_expr} != ''
                GROUP BY src
                ORDER BY c DESC, src ASC"""
        ).fetchall()
        sources = [r["src"] for r in src_rows]

        grouped = conn.execute(
            f"""SELECT d, src, COUNT(*) AS c,
                       SUM(CASE WHEN st IN {EFFECTIVE_SQL_LIST} THEN 1 ELSE 0 END) AS eff
                FROM (
                    SELECT substr({schema.ts_expr}, 1, 10) AS d,
                           {schema.source_expr} AS src,
                           {schema.status_expr} AS st
                    FROM {schema.table}
                    WHERE {schema.ts_expr} != ''
                )
                WHERE d IN (
                    SELECT DISTINCT substr({schema.ts_expr}, 1, 10) AS d2
                    FROM {schema.table}
                    WHERE {schema.ts_expr} != ''
                    ORDER BY d2 DESC
                    LIMIT ?
                )
                GROUP BY d, src
                ORDER BY d ASC""",
            (days,),
        ).fetchall()
    finally:
        conn.close()

    by_day: dict[str, dict] = {}
    for r in grouped:
        day = r["d"]
        entry = by_day.get(day)
        if entry is None:
            entry = {
                "d": day,
                "by_source": {s: 0 for s in sources},
                "applied": 0,
            }
            by_day[day] = entry
        src = r["src"]
        if src:
            entry["by_source"][src] = entry["by_source"].get(src, 0) + int(r["c"])
        entry["applied"] += int(r["eff"] or 0)

    day_list = []
    for day in sorted(by_day.keys()):
        entry = by_day[day]
        bs = entry["by_source"]
        day_list.append(
            {
                "d": day,
                "boss": bs.get("boss", 0),
                "j51": bs.get("51job", 0),
                "by_source": bs,
                "applied": entry["applied"],
            }
        )

    return {"sources": sources, "days": day_list}


@app.get("/api/insights")
def api_insights() -> dict:
    """决策洞察：从投递记录里回答「哪些值得投、哪些被规则误伤、投的质量如何」。

    全部只读查询，兼容 applications 与 applications_v2 双 schema；
    质量趋势锚定库内 MAX(ts) 近 30 天，保证历史/合成 demo 库也能正常展示。
    """
    conn = _connect_ro(DB_PATH)
    try:
        schema = _inspect_schema(conn)
        skip = [
            dict(r)
            for r in conn.execute(
                f"""SELECT {schema.reason_expr} AS reason, COUNT(*) AS c
                    FROM {schema.table}
                    WHERE {schema.reason_expr} != '' AND {schema.status_expr} = 'skipped'
                    GROUP BY reason ORDER BY c DESC LIMIT 12"""
            ).fetchall()
        ]
        fit_row = conn.execute(
            f"""SELECT
                  COALESCE(SUM(CASE WHEN {schema.score_expr} >= 70 THEN 1 ELSE 0 END), 0) AS high,
                  COALESCE(SUM(CASE WHEN {schema.score_expr} >= 40 AND {schema.score_expr} < 70 THEN 1 ELSE 0 END), 0) AS mid,
                  COALESCE(SUM(CASE WHEN {schema.score_expr} < 40 OR {schema.score_expr} IS NULL THEN 1 ELSE 0 END), 0) AS low,
                  ROUND(AVG({schema.score_expr}), 1) AS avg_score,
                  COUNT(*) AS applied_total
                FROM {schema.table}
                WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}"""
        ).fetchone()
        fit = dict(fit_row) if fit_row else {
            "high": 0, "mid": 0, "low": 0, "avg_score": None, "applied_total": 0
        }

        if schema.has_salary_cols:
            s_rows = conn.execute(
                f"""SELECT salary_min_k AS mk FROM {schema.table}
                    WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                      AND salary_min_k IS NOT NULL AND salary_min_k > 0
                    ORDER BY salary_min_k"""
            ).fetchall()
            sal_vals = [float(r["mk"]) for r in s_rows]
        else:
            raw_rows = conn.execute(
                f"""SELECT {schema.salary_raw_expr} AS sr FROM {schema.table}
                    WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                      AND {schema.salary_raw_expr} != ''"""
            ).fetchall()
            sal_vals = sorted(
                v for v in (parse_salary_min_k(r["sr"]) for r in raw_rows) if v is not None
            )
        median_k = round(sal_vals[len(sal_vals) // 2], 1) if sal_vals else None

        cities = [
            dict(r)
            for r in conn.execute(
                f"""SELECT {schema.city_expr} AS city, COUNT(*) AS c,
                           ROUND(AVG({schema.score_expr}), 1) AS avg_score
                    FROM {schema.table}
                    WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                      AND {schema.city_expr} != ''
                    GROUP BY city ORDER BY c DESC LIMIT 6"""
            ).fetchall()
        ]
        keywords = [
            dict(r)
            for r in conn.execute(
                f"""SELECT {schema.keyword_expr} AS keyword, COUNT(*) AS c,
                           ROUND(AVG({schema.score_expr}), 1) AS avg_score
                    FROM {schema.table}
                    WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                      AND {schema.keyword_expr} != ''
                    GROUP BY keyword ORDER BY c DESC LIMIT 6"""
            ).fetchall()
        ]

        max_ts_row = conn.execute(
            f"""SELECT MAX({schema.ts_expr}) AS mts FROM {schema.table}
                WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                  AND substr({schema.ts_expr}, 1, 10) LIKE '____-__-__'"""
        ).fetchone()
        anchor_date = (
            str(max_ts_row["mts"])[:10]
            if max_ts_row and max_ts_row["mts"]
            else None
        )
        if anchor_date:
            quality = [
                dict(r)
                for r in conn.execute(
                    f"""SELECT substr({schema.ts_expr}, 1, 10) AS d,
                               COUNT(*) AS c,
                               ROUND(AVG({schema.score_expr}), 1) AS avg_score
                        FROM {schema.table}
                        WHERE {schema.status_expr} IN {EFFECTIVE_SQL_LIST}
                          AND substr({schema.ts_expr}, 1, 10) >= date(?, '-29 days')
                          AND substr({schema.ts_expr}, 1, 10) <= ?
                        GROUP BY d ORDER BY d""",
                    (anchor_date, anchor_date),
                ).fetchall()
            ]
        else:
            quality = []
    finally:
        conn.close()

    return {
        "skip_reasons": skip,
        "fit": fit,
        "median_salary_k": median_k,
        "top_cities": cities,
        "top_keywords": keywords,
        "quality_trend": quality,
    }
@app.get("/api/detail")
def api_detail(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    city: str = "",
    source: str = "",
    status: str = "",
    kw: str = "",
    hide_skipped: bool = False,
) -> dict:
    conn = _connect_ro(DB_PATH)
    try:
        schema = _inspect_schema(conn)
        where: list[str] = []
        args: list = []
        if city:
            where.append(f"{schema.city_expr} = ?")
            args.append(city)
        if source:
            where.append(f"{schema.source_expr} = LOWER(?)")
            args.append(source)
        if status:
            where.append(f"{schema.status_expr} = LOWER(?)")
            args.append(status)
        elif hide_skipped:
            where.append(f"{schema.status_expr} != 'skipped'")
        if kw:
            where.append(
                f"({schema.job_expr} LIKE ? OR {schema.keyword_expr} LIKE ? OR {schema.company_expr} LIKE ?)"
            )
            args.extend([f"%{kw}%"] * 3)

        w = ("WHERE " + " AND ".join(where)) if where else ""
        total = int(
            conn.execute(f"SELECT COUNT(*) AS c FROM {schema.table} {w}", args).fetchone()[
                "c"
            ]
        )
        items = [
            dict(r)
            for r in conn.execute(
                f"""SELECT {schema.ts_expr} AS ts,
                           {schema.source_expr} AS source,
                           {schema.status_expr} AS status,
                           {schema.city_expr} AS city,
                           {schema.company_expr} AS company,
                           {schema.job_expr} AS job,
                           {schema.salary_raw_expr} AS salary_raw,
                           {schema.score_expr} AS score,
                           {schema.keyword_expr} AS keyword,
                           {schema.reason_expr} AS reason
                    FROM {schema.table} {w}
                    ORDER BY ts DESC
                    LIMIT ? OFFSET ?""",
                [*args, page_size, (page - 1) * page_size],
            ).fetchall()
        ]
    finally:
        conn.close()

    total_pages = max(1, (total + page_size - 1) // page_size)
    return {
        "total": total,
        "total_pages": total_pages,
        "page": page,
        "page_size": page_size,
        "items": items,
    }


@app.get("/api/companies")
def api_companies(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    kw: str = "",
    source: str = "",
    city: str = "",
    include_skipped: bool = False,
    include_bulk: bool = False,
) -> dict:
    conn = _connect_ro(DB_PATH)
    try:
        schema = _inspect_schema(conn)
        where = [f"{schema.company_norm_expr} != ''"]
        args: list = []

        if not include_skipped:
            where.append(f"{schema.status_expr} != 'skipped'")
        if not include_bulk:
            bulk_minutes, _ = _detect_bulk_minutes(conn, schema)
            non_bulk_sql, non_bulk_params = _non_bulk_clause(schema, bulk_minutes)
            if bulk_minutes:
                where.append(non_bulk_sql)
                args.extend(non_bulk_params)
        if city:
            where.append(f"{schema.city_expr} = ?")
            args.append(city)
        if source:
            where.append(f"{schema.source_expr} = LOWER(?)")
            args.append(source)
        if kw:
            where.append(
                f"({schema.company_expr} LIKE ? OR {schema.company_norm_expr} LIKE ? OR {schema.job_expr} LIKE ?)"
            )
            args.extend([f"%{kw}%"] * 3)

        w = "WHERE " + " AND ".join(where)
        totals_row = conn.execute(
            f"""SELECT COUNT(DISTINCT {schema.company_norm_expr}) AS total_companies,
                       COUNT(*) AS total_records
                FROM {schema.table} {w}""",
            args,
        ).fetchone()
        total_companies = int(totals_row["total_companies"] or 0)
        total_records = int(totals_row["total_records"] or 0)

        eng_sql = (
            f"SUM(CASE WHEN {schema.status_expr} IN {EFFECTIVE_SQL_LIST} AND COALESCE(read, 0) > 0 THEN 1 ELSE 0 END) AS read_count, "
            f"SUM(CASE WHEN {schema.status_expr} IN {EFFECTIVE_SQL_LIST} AND COALESCE(replied, 0) > 0 THEN 1 ELSE 0 END) AS replied_count, "
            f"SUM(CASE WHEN {schema.status_expr} IN {EFFECTIVE_SQL_LIST} AND COALESCE(interview, 0) > 0 THEN 1 ELSE 0 END) AS interview_count, "
            f"SUM(CASE WHEN {schema.status_expr} IN {EFFECTIVE_SQL_LIST} AND COALESCE(offer, 0) > 0 THEN 1 ELSE 0 END) AS offer_count"
            if schema.has_engagement
            else "0 AS read_count, 0 AS replied_count, 0 AS interview_count, 0 AS offer_count"
        )

        rows = conn.execute(
            f"""SELECT {schema.company_norm_expr} AS cnorm,
                       MAX({schema.company_expr}) AS company,
                       COUNT(*) AS total_count,
                       SUM(CASE WHEN {schema.status_expr} IN {EFFECTIVE_SQL_LIST} THEN 1 ELSE 0 END) AS applied_count,
                       SUM(CASE WHEN {schema.status_expr} = 'skipped' THEN 1 ELSE 0 END) AS skipped_count,
                       SUM(CASE WHEN {schema.status_expr} = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                       {eng_sql},
                       MAX({schema.ts_expr}) AS latest_ts
                FROM {schema.table} {w}
                GROUP BY cnorm
                ORDER BY applied_count DESC, total_count DESC, latest_ts DESC
                LIMIT ? OFFSET ?""",
            [*args, page_size, (page - 1) * page_size],
        ).fetchall()

        cnorms = [r["cnorm"] for r in rows]
        meta_by_cnorm: dict[str, dict] = {
            c: {"sources": [], "cities": [], "sample_jobs": []} for c in cnorms
        }
        if cnorms:
            ph = ",".join("?" for _ in cnorms)
            detail_rows = conn.execute(
                f"""SELECT {schema.company_norm_expr} AS cnorm,
                           {schema.source_expr} AS src,
                           {schema.city_expr} AS city,
                           {schema.job_expr} AS job,
                           {schema.ts_expr} AS ts
                    FROM {schema.table}
                    {w} AND {schema.company_norm_expr} IN ({ph})
                    ORDER BY ts DESC""",
                [*args, *cnorms],
            ).fetchall()
            for dr in detail_rows:
                m = meta_by_cnorm[dr["cnorm"]]
                if dr["src"] and dr["src"] not in m["sources"]:
                    m["sources"].append(dr["src"])
                if dr["city"] and dr["city"] not in m["cities"]:
                    m["cities"].append(dr["city"])
                if (
                    dr["job"]
                    and dr["job"] not in m["sample_jobs"]
                    and len(m["sample_jobs"]) < 5
                ):
                    m["sample_jobs"].append(dr["job"])
    finally:
        conn.close()

    items = []
    for r in rows:
        cn = r["cnorm"]
        m = meta_by_cnorm[cn]
        items.append(
            {
                "company": r["company"] or cn,
                "company_norm": cn,
                "total_count": int(r["total_count"] or 0),
                "applied_count": int(r["applied_count"] or 0),
                "skipped_count": int(r["skipped_count"] or 0),
                "failed_count": int(r["failed_count"] or 0),
                "read_count": int(r["read_count"] or 0),
                "replied_count": int(r["replied_count"] or 0),
                "interview_count": int(r["interview_count"] or 0),
                "offer_count": int(r["offer_count"] or 0),
                "sources": m["sources"],
                "cities": m["cities"],
                "latest_ts": r["latest_ts"] or "",
                "sample_jobs": m["sample_jobs"],
            }
        )

    total_pages = max(1, (total_companies + page_size - 1) // page_size)
    return {
        "total_companies": total_companies,
        "total_records": total_records,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "items": items,
    }


# ---------------------------------------------------------------------------
# 静态页面
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def page_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/trend", include_in_schema=False)
def page_trend() -> FileResponse:
    return FileResponse(STATIC_DIR / "trend.html")


@app.get("/insights", include_in_schema=False)
def page_insights() -> FileResponse:
    return FileResponse(STATIC_DIR / "insights.html")


@app.get("/detail", include_in_schema=False)
def page_detail() -> FileResponse:
    return FileResponse(STATIC_DIR / "detail.html")
