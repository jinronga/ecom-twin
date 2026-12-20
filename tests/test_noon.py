"""Noon 商品库只使用隔离的 SQLite 和模拟 CSV。"""
import csv
import io
import json
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

from ecom_twin.console import ConsoleApp, ROLE_REVIEWER, allowed
from ecom_twin.mcp_server import ToolServer, tool_names
from ecom_twin.memory import MemoryStore
from ecom_twin.noon import COLUMNS, REQUIRED, import_csv

ROOT = Path(__file__).resolve().parents[1]
TODAY = date.today().isoformat()
BASE = dict(采样日期=TODAY, 来源="授权测试", 站点="SA", SKU="001", 品名="测试刷", 类目="汽车",
            关键词="Brush, فرشاة", 币种="SAR", 本币售价=80, 评分=4.6, 评价数=30, 类目排名=8,
            近期销量标签原文="10+", 采购价人民币=12, 重量kg=.35, 本币兑美元=.265, 人民币兑美元=.14,
            头程美元=1.5, 出库费美元=2.5, 其他成本美元=1, 佣金率=.12, 需求分=80, 竞争分=40, 评分依据="模拟")


def report(*rows, columns=COLUMNS):
    out = io.StringIO()
    writer = csv.DictWriter(out, columns)
    writer.writeheader()
    writer.writerows(rows)
    return "\ufeff" + out.getvalue()


@pytest.fixture
def console(env, tmp_path):
    shutil.copy(ROOT / "memory/selection-middle-east.md", tmp_path)
    return ConsoleApp(env.app.store, MemoryStore(env.app.store, tmp_path), tmp_path / "settings.toml")


def test_template_and_preview(console):
    assert (ROOT / "docs/noon/noon-template.csv").read_text(encoding="utf-8-sig").strip().split(",") == COLUMNS
    body = {"csv": report(BASE)}
    for action in ("preview", "import"):
        assert not allowed(ROLE_REVIEWER, "POST", "/api/noon/" + action)
        assert console.route("GET", "/api/noon", {}, {})[1]["total"] == 0
        assert console.route("POST", "/api/noon/" + action, {}, body)[1]["added"] == 1
    assert console.route("POST", "/api/noon/import", {}, body)[1]["unchanged"] == 1
    result = console.route("GET", "/api/noon", {"region": "SA", "keyword": "brush"}, {})[1]
    item, = result["items"]
    assert result["passed"] == 1 and item["assessment"]["score"] > 0
    assert item["assessment"]["margin"]["price"] == 21.2
    assert item["assessment"]["margin"]["landed_cost"] == 6.68
    assert item["data"]["预估销量"] is None and item["data"]["近期销量标签原文"] == "10+"
    assert item["data"]["SKU"] == "001"


@pytest.mark.parametrize("change", [dict(币种="AED"), dict(站点="DE"), dict(来源=""), dict(佣金率=12),
    dict(评分="nan"), dict(评价数=1.1), dict(预估销量=100), dict(评分依据=""), dict(采样日期="2099-01-02"),
    dict(头程美元=-2), dict(本币兑美元=0), dict(重量kg="inf"), dict(本币售价=0)])
def test_invalid_row_keeps_batch_out(console, change):
    with pytest.raises(ValueError, match="第 3 行"):
        import_csv(console.store, report(BASE, dict(BASE, SKU="x") | change), preview=False)
    assert console.route("GET", "/api/noon", {}, {})[1]["total"] == 0


def test_history_partition_and_conflict(console):
    old = dict(BASE, 采样日期=(date.today() - timedelta(days=12)).isoformat(), 本币售价=90, 评价数=12, 类目排名=16)
    ae = dict(BASE, 站点="AE", 币种="AED", 本币售价=60)
    import_csv(console.store, report(BASE, old, ae, dict(old, 来源="其他")), preview=False)
    with pytest.raises(ValueError, match="冲突"):
        import_csv(console.store, report(dict(BASE, SKU="new"), dict(BASE, 本币售价=100)), preview=False)
    with pytest.raises(ValueError, match="重复"):
        import_csv(console.store, report(BASE, BASE), preview=False)
    result = console.route("GET", "/api/noon", {"sort": "gain"}, {})[1]
    assert (result["total"], result["skus"], result["rising"], result["passed"]) == (2, 1, 1, 1)
    a, b = result["items"]
    assert (a["price_change"], a["review_change"], a["rank_gain"]) == (-10, 18, 8)
    assert b["price_change"] is None and b["stale"]
    hist = console.route("GET", "/api/noon", {"sku":"001", "source":"授权测试"}, {})[1]["history"]
    assert [x["本币售价"] for x in hist] == [80, 90]
    assert console.route("GET", "/api/noon", {"region":"AE"}, {})[1]["items"][0]["price_change"] is None


def test_noon_read_tool_and_lead(console, env):
    import_csv(console.store, report({k:BASE[k] for k in REQUIRED}, columns=REQUIRED), preview=False)
    mcp = ToolServer(env.app, console.memory, env.miaoshou, env.task.id)
    assert "noon_market" in tool_names()
    text, error = mcp.call("noon_market", {"region": "SA", "sku": "001"})
    assert not error
    item, = json.loads(text)["items"]
    assert "margin" not in item["assessment"] and "佣金率" in item["assessment"]["missing_fields"]
    assert not allowed(ROLE_REVIEWER, "POST", "/api/noon/lead")
    key = dict(region="SA", sku="001", source="授权测试", date=TODAY)
    with pytest.raises(ValueError, match="刷新"):
        console.route("POST", "/api/noon/lead", {}, dict(key,date="2000-01-01"))
    result = console.route("POST", "/api/noon/lead", {}, key)[1]
    assert console.route("POST", "/api/noon/lead", {}, key)[1]["existing"]
    lead, = console.store.list_leads()
    snap = console.store.get_research_snapshot(lead["snapshot_id"])
    assert lead["id"] == result["lead"] and snap["data"]["noon_market"]["items"] == [item["data"]]


def test_no_silent_truncation_or_fabricated_score(console):
    rows = [dict(BASE, SKU=str(i), 需求分="") for i in range(201)]
    assert import_csv(console.store, report(*rows), preview=False)["added"] == 201
    last = console.route("GET", "/api/noon", {"page": "7", "sort": "score"}, {})[1]
    assert not last["more"] and len(last["items"]) == 21
    assert last["items"][0]["assessment"]["score"] is None


def test_observation_age_cannot_be_reset_by_lead_creation(console, env):
    day = (date.today() - timedelta(days=15)).isoformat()
    import_csv(console.store, report(dict(BASE, 采样日期=day)), preview=False)
    key = dict(region="SA", sku="001", source="授权测试", date=day)
    sid = console.route("POST", "/api/noon/lead", {}, key)[1]["snapshot"]
    mcp = ToolServer(env.app, console.memory, env.miaoshou, env.task.id)
    msg, error = mcp.call("selection_score", dict(region="SA", platform="noon", snapshot_id=sid, candidates=[{}]))
    assert error and "已过期" in msg
    msg, error = mcp.call("selection_score", dict(region="SA", platform="tiktok", snapshot_id=sid, candidates=[{}]))
    assert error and "仅可用于平台 noon" in msg


def test_import_http_permissions_without_listening(console):
    from ecom_twin.console import make_handler

    handler = make_handler(console, "test-owner", "test-reviewer")

    class Request:
        def __init__(self, raw):
            self.raw = raw
            self.response = bytearray()

        def makefile(self, *args):
            return io.BytesIO(self.raw)

        def sendall(self, buf):
            self.response.extend(buf)

    def send(token, csv_text):
        data = json.dumps({"csv": csv_text}).encode()
        req = Request((f"POST /api/noon/import HTTP/1.0\r\nX-Console-Token: {token}\r\n"
                       f"Content-Length: {len(data)}\r\n\r\n").encode() + data)
        handler(req, ("localhost", 0), None)
        header, body = req.response.split(b"\r\n\r\n", 1)
        return int(header.split()[1]), json.loads(body)

    assert send("unknown", report(BASE))[0] == 401
    assert send("test-reviewer", report(BASE))[0] == 403
    assert send("test-owner", report(dict(BASE, 币种="AED")))[0] == 400
    status, result = send("test-owner", report(BASE))
    assert status == 200 and result["added"] == 1
