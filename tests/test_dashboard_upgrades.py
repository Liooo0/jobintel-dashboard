"""升级功能验收测试：只读 SQLite、双 schema 适配、真实漏斗、公司去重、边界校验与前端安全。"""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"


def _make_v2_db(path: Path, bulk_rows: int = 205) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """CREATE TABLE applications_v2 (
                application_id TEXT PRIMARY KEY,
                job_id TEXT,
                platform TEXT,
                city TEXT,
                company TEXT,
                company_norm TEXT,
                title TEXT,
                salary TEXT,
                keyword TEXT,
                score INTEGER,
                status TEXT,
                reason TEXT,
                verified INTEGER,
                read INTEGER,
                replied INTEGER,
                interview INTEGER,
                offer INTEGER,
                applied_at TEXT,
                created_at TEXT
            )"""
        )
        rows = [
            # 有效投递 1（APPLIED + 已读 + 回复）
            (
                "a1", "j1", "BOSS", "深圳", "Acme AI", "acme ai",
                "大模型工程师", "\ue032\ue036-\ue033\ue031K", "大模型", 88,
                "APPLIED", "匹配度高", 0, 1, 1, 0, 0,
                "2026-10-10T10:00:00", "2026-10-10T10:00:00",
            ),
            # 有效投递 2（同公司，不同大小写 company，验证 company_norm 去重 + 0xE600 PUA + 万/年）
            (
                "a2", "j2", "direct_mail", "上海", "ACME AI", "",
                "Agent工程师", "\ue601\ue605-\ue603\ue600万/年", "Agent", 90,
                "UNCERTAIN", "邮箱直投", 0, 1, 0, 0, 0,
                "2026-10-12T11:00:00", "2026-10-12T11:00:00",
            ),
            # 有效投递 3（VERIFIED + 约面 + 元/天 + 8千-1.2万）
            (
                "a3", "j3", "51job", "杭州", "Beta Tech", "beta tech",
                "Python后端", "8千-1.2万·14薪", "Python", 85,
                "VERIFIED", "人工复核", 1, 1, 1, 1, 0,
                "2026-10-14T09:30:00", "2026-10-14T09:30:00",
            ),
            # 有效投递 4（在 7 天窗口外，用于测试 MAX(ts) 锚定）
            (
                "a4", "j4", "liepin", "北京", "Gamma Labs", "gamma labs",
                "算法工程师", "600元/天", "算法", 76,
                "applied", "推荐投递", 0, 0, 0, 0, 0,
                "2026-10-01T08:00:00", "2026-10-01T08:00:00",
            ),
            # SKIPPED 记录
            (
                "s1", "j5", "boss", "深圳", "Skip Corp", "skip corp",
                "外包测试", "8000-10000元/月", "测试", 10,
                "SKIPPED", "外包岗位", 0, 0, 0, 0, 0,
                "2026-10-14T08:00:00", "2026-10-14T08:00:00",
            ),
            # FAILED 记录
            (
                "f1", "j6", "boss", "广州", "Fail Corp", "fail corp",
                "Go开发", "15-20K", "Go", 60,
                "FAILED", "超时", 0, 0, 0, 0, 0,
                "2026-10-13T12:00:00", "2026-10-13T12:00:00",
            ),
        ]
        # 合成批量导入簇（同一 created_at 分钟 205 条）
        for i in range(bulk_rows):
            rows.append(
                (
                    f"bulk_{i}", f"jb_{i}", "boss", "深圳", f"BulkCo_{i % 20}", f"bulkco_{i % 20}",
                    "批量岗位", "10-15K", "Python", 50,
                    "APPLIED", "历史导入", 0, 0, 0, 0, 0,
                    f"2026-10-13T01:00:{i % 60:02d}", "2026-08-20T13:01:00",
                )
            )
        conn.executemany(
            """INSERT INTO applications_v2 (
                application_id, job_id, platform, city, company, company_norm,
                title, salary, keyword, score, status, reason, verified,
                read, replied, interview, offer, applied_at, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _make_v1_db(path: Path, bulk_rows: int = 55) -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """CREATE TABLE applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT, status TEXT, city TEXT, company TEXT, job TEXT,
                salary_raw TEXT, salary_min_k REAL, salary_max_k REAL,
                salary_unit TEXT, salary_months INTEGER,
                score REAL, keyword TEXT, reason TEXT, error TEXT, ts TEXT
            )"""
        )
        rows = [
            ("boss", "applied", "深圳", "Alpha", "Python开发", "15-20K", 15.0, 20.0, "K", 12, 80.0, "Python", "匹配", "", "2026-08-15T10:00:00"),
            ("direct_mail", "applied", "上海", "alpha ", "AI开发", "20-30K", 20.0, 30.0, "K", 14, 85.0, "AI", "匹配", "", "2026-08-14T10:00:00"),
            ("boss", "applied", "北京", "OldCo", "后端", "12-15K", 12.0, 15.0, "K", 12, 70.0, "后端", "匹配", "", "2026-08-01T10:00:00"),
            ("51job", "skipped", "广州", "SkipCo", "测试", "8-10K", 8.0, 10.0, "K", 12, 20.0, "测试", "不匹配", "", "2026-08-15T09:00:00"),
        ]
        for i in range(bulk_rows):
            rows.append(
                ("boss", "applied", "深圳", f"ClusterCo_{i % 10}", "开发", "10-15K", 10.0, 15.0, "K", 12, 60.0, "Python", "导入", "", f"2026-08-11T12:00:{i % 60:02d}")
            )
        conn.executemany(
            """INSERT INTO applications (
                source, status, city, company, job, salary_raw, salary_min_k,
                salary_max_k, salary_unit, salary_months, score, keyword, reason, error, ts
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return path


# ---------------------------------------------------------------------------
# 1. 只读 SQLite (?mode=ro + PRAGMA query_only=ON)
# ---------------------------------------------------------------------------
def test_connect_ro_blocks_writes(tmp_path):
    db = _make_v1_db(tmp_path / "ro.db", bulk_rows=0)
    before = db.read_bytes()
    conn = app_module._connect_ro(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 4
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO applications (source, status) VALUES ('x', 'applied')")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE hack (x INT)")
    finally:
        conn.close()
    assert db.read_bytes() == before


# ---------------------------------------------------------------------------
# 2. applications_v2 真实漏斗、PUA 薪资解析、MAX(ts) 锚定、全渠道趋势、公司去重
# ---------------------------------------------------------------------------
def test_v2_adapter_funnel_salary_and_anchor(monkeypatch, tmp_path):
    db = _make_v2_db(tmp_path / "v2.db", bulk_rows=205)
    monkeypatch.setattr(app_module, "DB_PATH", db)
    monkeypatch.setattr(app_module, "DB_SOURCE", "env")

    with TestClient(app_module.app) as client:
        ov = client.get("/api/overview").json()

    assert ov["total"] == 211
    assert ov["max_ts"] == "2026-10-14T09:30:00"
    assert ov["week_anchor_date"] == "2026-10-14"
    # 2026-10-08 ~ 2026-10-14 内的有效非批量记录：a1(10-10), a2(10-12), a3(10-14)；排除 a4(10-01) 和 bulk
    assert ov["week"] == [
        {"d": "2026-10-10", "c": 1},
        {"d": "2026-10-12", "c": 1},
        {"d": "2026-10-14", "c": 1},
    ]

    funnel = ov["funnel"]
    assert funnel["effective_applied"] == 4
    assert funnel["unique_companies"] == 3  # acme ai + beta tech + gamma labs
    assert funnel["read"] == 3
    assert funnel["replied"] == 2
    assert funnel["interview"] == 1
    assert funnel["offer"] == 0
    assert funnel["skipped_excluded"] == 1
    assert funnel["bulk_excluded"] == 205
    assert funnel["bulk_minutes"] == ["2026-08-20T13:01"]
    assert funnel["failed_count"] == 1
    assert funnel["has_engagement_data"] is True
    assert funnel["rates"]["read_rate"] == 0.75
    assert funnel["rates"]["reply_rate"] == 0.5
    assert funnel["rates"]["interview_rate"] == 0.25

    # 验证 PUA + 多单位薪资解析不为空且落在正确区间
    assert sum(ov["salary"]["bins"]) == 211


def test_parse_salary_min_k_pua_and_units():
    # 0xE031..0xE03A: 15-20K -> 15.0
    assert app_module.parse_salary_min_k("\ue032\ue036-\ue033\ue031K") == 15.0
    # 0xE600..0xE609: 15-30万/年 -> 12.5
    assert app_module.parse_salary_min_k("\ue601\ue605-\ue603\ue600万/年") == pytest.approx(12.5)
    # 混合 千 与 万
    assert app_module.parse_salary_min_k("8千-1.2万·14薪") == 8.0
    # 元/天 -> *22/1000
    assert app_module.parse_salary_min_k("600元/天") == pytest.approx(13.2)
    # 元/月
    assert app_module.parse_salary_min_k("8000-10000元/月") == 8.0
    assert app_module.parse_salary_min_k("面议") is None


def test_v1_adapter_bulk_threshold_and_no_engagement(monkeypatch, tmp_path):
    db = _make_v1_db(tmp_path / "v1.db", bulk_rows=55)
    monkeypatch.setattr(app_module, "DB_PATH", db)
    monkeypatch.setattr(app_module, "DB_SOURCE", "env")

    with TestClient(app_module.app) as client:
        ov = client.get("/api/overview").json()

    assert ov["total"] == 59
    assert ov["max_ts"] == "2026-08-15T10:00:00"
    assert ov["week_anchor_date"] == "2026-08-15"
    # 窗口 08-09..08-15 剔除 08-11T12:00 的 55 条批量簇及 08-01 的 OldCo，只剩 08-14 与 08-15
    assert ov["week"] == [{"d": "2026-08-14", "c": 1}, {"d": "2026-08-15", "c": 1}]
    funnel = ov["funnel"]
    assert funnel["effective_applied"] == 3
    assert funnel["unique_companies"] == 2  # alpha (去重合并) + oldco
    assert funnel["skipped_excluded"] == 1
    assert funnel["bulk_excluded"] == 55
    assert funnel["bulk_minutes"] == ["2026-08-11T12:00"]
    assert funnel["has_engagement_data"] is False


# ---------------------------------------------------------------------------
# 3. 动态全渠道 /api/trend 与边界参数校验
# ---------------------------------------------------------------------------
def test_trend_dynamic_sources_and_validation(monkeypatch, tmp_path):
    db = _make_v2_db(tmp_path / "v2.db", bulk_rows=5)  # <200，不触发 bulk
    monkeypatch.setattr(app_module, "DB_PATH", db)
    monkeypatch.setattr(app_module, "DB_SOURCE", "env")

    with TestClient(app_module.app) as client:
        assert client.get("/api/trend", params={"days": 0}).status_code == 422
        assert client.get("/api/trend", params={"days": 366}).status_code == 422

        r = client.get("/api/trend", params={"days": 30})
        assert r.status_code == 200
        data = r.json()
        assert set(data["sources"]) == {"boss", "direct_mail", "51job", "liepin"}
        assert data["sources"][0] == "boss"  # 按总量降序
        day_map = {d["d"]: d for d in data["days"]}
        assert "boss" in day_map["2026-10-12"]
        assert "j51" in day_map["2026-10-12"]
        assert day_map["2026-10-12"]["by_source"]["direct_mail"] == 1
        assert day_map["2026-10-14"]["j51"] == 1


# ---------------------------------------------------------------------------
# 4. /api/detail 分页校验、大小写不敏感、hide_skipped=1
# ---------------------------------------------------------------------------
def test_detail_validation_case_insensitive_and_hide_skipped(monkeypatch, tmp_path):
    db = _make_v2_db(tmp_path / "v2.db", bulk_rows=0)
    monkeypatch.setattr(app_module, "DB_PATH", db)
    monkeypatch.setattr(app_module, "DB_SOURCE", "env")

    with TestClient(app_module.app) as client:
        assert client.get("/api/detail", params={"page": 0}).status_code == 422
        assert client.get("/api/detail", params={"page_size": 0}).status_code == 422
        assert client.get("/api/detail", params={"page_size": 201}).status_code == 422

        # 超出页码返回 200 + 空列表
        oor = client.get("/api/detail", params={"page": 999, "page_size": 10})
        assert oor.status_code == 200
        assert oor.json()["items"] == []
        assert oor.json()["page"] == 999
        assert oor.json()["total_pages"] == 1

        # 默认 hide_skipped=False（保持向后兼容）
        all_rows = client.get("/api/detail").json()
        assert all_rows["total"] == 6

        # hide_skipped=1 时过滤 SKIPPED
        no_skip = client.get("/api/detail", params={"hide_skipped": 1}).json()
        assert no_skip["total"] == 5
        assert all(it["status"] != "skipped" for it in no_skip["items"])

        # 指定 status=skipped 时即使 hide_skipped=1 也能查到 skipped
        only_skip = client.get("/api/detail", params={"status": "SKIPPED", "hide_skipped": 1}).json()
        assert only_skip["total"] == 1
        assert only_skip["items"][0]["status"] == "skipped"

        # source 大小写不敏感
        dm = client.get("/api/detail", params={"source": "DIRECT_MAIL"}).json()
        assert dm["total"] == 1
        assert dm["items"][0]["company"] == "ACME AI"


# ---------------------------------------------------------------------------
# 5. /api/companies 公司去重聚合
# ---------------------------------------------------------------------------
def test_companies_dedup_and_filters(monkeypatch, tmp_path):
    db = _make_v2_db(tmp_path / "v2.db", bulk_rows=205)
    monkeypatch.setattr(app_module, "DB_PATH", db)
    monkeypatch.setattr(app_module, "DB_SOURCE", "env")

    with TestClient(app_module.app) as client:
        assert client.get("/api/companies", params={"page": 0}).status_code == 422
        assert client.get("/api/companies", params={"page_size": 201}).status_code == 422

        oor = client.get("/api/companies", params={"page": 99})
        assert oor.status_code == 200
        assert oor.json()["items"] == []

        res = client.get("/api/companies").json()
        # 默认剔除 skipped 和 bulk，保留 acme ai(2), beta tech(1), gamma labs(1), fail corp(1)
        assert res["total_companies"] == 4
        assert res["total_records"] == 5
        top = res["items"][0]
        assert top["company_norm"] == "acme ai"
        assert top["applied_count"] == 2
        assert top["total_count"] == 2
        assert top["read_count"] == 2
        assert top["replied_count"] == 1
        assert top["interview_count"] == 0
        assert set(top["sources"]) == {"boss", "direct_mail"}
        assert set(top["cities"]) == {"深圳", "上海"}
        assert len(top["sample_jobs"]) == 2

        # include_skipped=1 包含 Skip Corp
        with_skip = client.get("/api/companies", params={"include_skipped": 1}).json()
        assert with_skip["total_companies"] == 5

        # include_bulk=1 包含 BulkCo_0..19
        with_bulk = client.get("/api/companies", params={"include_bulk": 1}).json()
        assert with_bulk["total_companies"] == 24

        # 关键词过滤
        kw = client.get("/api/companies", params={"kw": "Beta"}).json()
        assert kw["total_companies"] == 1
        assert kw["items"][0]["company_norm"] == "beta tech"


# ---------------------------------------------------------------------------
# 6. 前端静态资源安全检查 & 空心环图结构校验
# ---------------------------------------------------------------------------
def test_static_frontend_has_no_innerhtml_and_detail_defaults():
    for fname in ("js/charts.js", "index.html", "trend.html", "detail.html"):
        text = (STATIC_DIR / fname).read_text(encoding="utf-8")
        assert not re.search(r"\.innerHTML\b", text), f"{fname} 不应使用 .innerHTML"
        assert 'onclick="' not in text, f"{fname} 不应使用内联 onclick"

    detail_html = (STATIC_DIR / "detail.html").read_text(encoding="utf-8")
    assert 'id="fShowSkipped"' in detail_html
    assert "hide_skipped" in detail_html
    # 不应再硬编码 boss / 51job 下拉选项
    assert "<option>boss</option>" not in detail_html
    assert "<option>51job</option>" not in detail_html

    trend_html = (STATIC_DIR / "trend.html").read_text(encoding="utf-8")
    assert "by_source" in trend_html
    assert "d.sources" in trend_html

    charts_js = (STATIC_DIR / "js/charts.js").read_text(encoding="utf-8")
    assert "R = 72" in charts_js
    assert "rIn = 46" in charts_js
    assert '"stroke-width": ringWidth' in charts_js


def test_charts_js_donut_renders_hollow_annulus_with_node(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    harness = tmp_path / "test_charts.js"
    charts_src = (STATIC_DIR / "js/charts.js").read_text(encoding="utf-8")
    harness.write_text(
        charts_src
        + """
class MockNode {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.style = {};
    this.children = [];
    this.textContent = "";
    this.className = "";
    this.title = "";
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  appendChild(c) { this.children.push(c); return c; }
  append(...cs) { this.children.push(...cs); }
  replaceChildren(...cs) { this.children = [...cs]; }
}
global.document = {
  createElementNS: (_ns, tag) => new MockNode(tag),
  createElement: tag => new MockNode(tag),
  createTextNode: txt => ({ text: String(txt) }),
};

const el1 = new MockNode("div");
donut(el1, [{ label: "<img src=x onerror=alert(1)>", value: 1200 }, { label: "skipped", value: 300 }]);
const svg1 = el1.children[0];
const paths1 = svg1.children.filter(c => c.tag === "path");
if (paths1.length !== 2) throw new Error("expected 2 annular paths");
if (!paths1[0].attrs.d.includes("A 72 72") || !paths1[0].attrs.d.includes("A 46 46")) {
  throw new Error("expected annular R=72 rIn=46 arcs: " + paths1[0].attrs.d);
}
const totalText1 = svg1.children.find(c => c.attrs.class === "donut-total");
if (totalText1.textContent !== (1500).toLocaleString()) throw new Error("bad total: " + totalText1.textContent);

const el2 = new MockNode("div");
donut(el2, [{ label: "applied", value: 5 }]);
const svg2 = el2.children[0];
const circles2 = svg2.children.filter(c => c.tag === "circle");
if (circles2.length !== 1 || circles2[0].attrs.fill !== "none" || circles2[0].attrs["stroke-width"] !== "26") {
  throw new Error("expected single 100% hollow circle");
}

const el3 = new MockNode("div");
donut(el3, [{ label: "applied", value: 0 }]);
const svg3 = el3.children[0];
const circles3 = svg3.children.filter(c => c.tag === "circle");
if (circles3.length !== 1 || circles3[0].attrs.stroke !== "#242c36") {
  throw new Error("expected empty muted ring");
}
console.log("CHARTS_OK");
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node, str(harness)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "CHARTS_OK" in proc.stdout
