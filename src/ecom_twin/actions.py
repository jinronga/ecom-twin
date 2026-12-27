"""写操作类型（ActionHandler）。

每种写操作实现同一组方法，执行器只依赖这组方法（DESIGN.md 6.1 Writer / 7.1）：
- prepare：由代码读取当前值、计算证据和后果（不依赖模型）
- check_limits：该操作特有的硬上限
- snapshot / drifted：执行前快照与漂移校验
- apply / verify / rollback
"""

from __future__ import annotations

import re
from typing import Any, Protocol

from .config import Limits
from .models import ExecMethod, Proposal
from .numbers import price_sku


class ActionHandler(Protocol):
    action: str
    method: ExecMethod

    def prepare(self, proposal: Proposal) -> None: ...
    def check_limits(self, proposal: Proposal, limits: Limits) -> list[str]: ...
    def snapshot(self, proposal: Proposal) -> dict[str, Any]: ...
    def drifted(self, proposal: Proposal, snapshot: dict[str, Any]) -> list[str]: ...
    def apply(self, proposal: Proposal) -> tuple[dict[str, Any], Any]: ...
    def verify(self, proposal: Proposal, response: Any) -> bool: ...
    def rollback(self, proposal: Proposal, snapshot: dict[str, Any]) -> dict[str, Any] | None: ...


def _number(value: Any) -> float | None:
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


class TiktokPublishViaMiaoshou:
    """经妙手把采集箱商品发布到 TikTok 店铺。

    target = {
        "detail_ids": [...],                       # 妙手 TikTok 采集箱详情 ID
        "pricing_params": {...},                   # 定价参数（来自用户规则）
        "skus": [{"detail_id", "sku", "source_price", "shipping", "other_cost"}],
    }
    """

    action = "miaoshou.tiktok.publish"
    method = ExecMethod.API

    def __init__(self, client: Any, staging: Any = None, compliance: Any = None):
        self.client = client
        self.staging = staging          # StagingService：发布卡片里列出暂存区改动
        self.compliance = compliance    # ComplianceChecker：发布前再查一次最终标题

    def _read(self, proposal: Proposal) -> dict[str, Any]:
        """读取每个商品在目标店铺的标题，以及是否已认领到该店铺。"""
        shop_id = int(proposal.shop_id)
        titles, unclaimed, prices, currencies = {}, [], {}, {}
        for detail_id in proposal.target["detail_ids"]:
            data = self.client.tiktok_shop_item_info(int(detail_id), shop_id) or {}
            info = data.get("shopCollectItemInfo") or {}
            titles[str(detail_id)] = info.get("title", "")
            prices[str(detail_id)] = {str(k): _number((v or {}).get("price")) for k, v in (info.get("skuMap") or {}).items()}
            if info.get("currency"):
                currencies[str(detail_id)] = str(info["currency"]).upper()
            claimed = data.get("claimToShopIds")
            if claimed is not None and shop_id not in [int(c) for c in claimed]:
                unclaimed.append(str(detail_id))
        return {"titles": titles, "unclaimed": unclaimed, "prices": prices, "currencies": currencies}

    @staticmethod
    def _sku_key(row: dict[str, Any], box: dict[str, float | None]) -> str | None:
        """提案里的 SKU 对应采集箱里的哪一个：名字一样，或者带着「商品ID-」前缀。对不上返回 None，不猜。"""
        name, detail_id = str(row.get("sku", "")), str(row.get("detail_id", ""))
        return next((k for k in (name, name.removeprefix(f"{detail_id}-")) if k in box), None)

    def _compare_prices(self, proposal: Proposal, priced: list[dict], current: dict[str, Any]) -> list[str]:
        """妙手发布用的是采集箱里的价格，不是试算价。逐个对一遍，把采集箱价写进明细；对不上的列出来，不让发布。"""
        problems, matched = [], set()
        currency = str(proposal.target.get("pricing_params", {}).get("currency", "USD")).upper()
        for row, item in zip(proposal.target.get("skus", []), priced):
            detail_id = str(row.get("detail_id", ""))
            box = current["prices"].get(detail_id, {})
            key = self._sku_key(row, box)
            item["listing_price"] = box.get(key) if key else None
            if "error" in item:
                continue
            if key is None or item["listing_price"] is None:
                problems.append(f"SKU {item['sku']} 在采集箱里读不到售价，sku 要和采集箱里的名字一致")
                continue
            matched.add((detail_id, key))
            if abs(item["listing_price"] - item["price"]) >= 0.005 and proposal.version == 1:
                problems.append(f"SKU {item['sku']} 采集箱现价 {item['listing_price']:.2f}，和试算价 {item['price']:.2f} 不一致，"
                                "先用 staging_edit_listing 改好采集箱的售价")
        for detail_id, box in current["prices"].items():
            problems += [f"商品 {detail_id} 的 SKU「{k}」会一起上架，但提案里没有给它定价：补上它的定价，不要的话请负责人先在妙手里删掉" for k in box if (detail_id, k) not in matched]
        problems += [f"商品 {d} 在采集箱里的币种是 {c}，提案按 {currency} 算的" for d, c in current["currencies"].items() if c != currency]
        return problems

    def prepare(self, proposal: Proposal) -> None:
        params = proposal.target.get("pricing_params", {})
        priced = [price_sku(sku, params) for sku in proposal.target.get("skus", [])]
        ok = [p for p in priced if "error" not in p]
        margins = [p["margin_rate"] for p in ok]
        prices = [p["price"] for p in ok]
        currency = params.get("currency", "USD")

        current = self._read(proposal)
        proposal.current = {"titles": current["titles"], "prices": current["prices"], "currencies": current["currencies"]}
        price_problems = self._compare_prices(proposal, priced, current)
        proposal.evidence = {
            "商品数": len(proposal.target["detail_ids"]),
            "SKU 数": len(ok),
            "定价参数": params,
            "定价明细": priced,
            "_价格问题": price_problems,
        }
        if proposal.version > 1:
            proposal.evidence["改价"] = "批准后先把采集箱的售价改成上面的试算价，读回确认一致再发布"
        if current["unclaimed"]:
            proposal.evidence["未认领到该店铺的商品"] = current["unclaimed"]
        if self.staging is not None:
            from .staging import describe_change
            changes = self.staging.changes_for_publish([str(d) for d in proposal.target["detail_ids"]])
            proposal.evidence["暂存区改动"] = [describe_change(c) for c in changes] or ["无（直接发布采集箱现有内容）"]
            self.staging.store.mark_staging_included([c["id"] for c in changes], proposal.id)
        if self.compliance is not None:
            platform = proposal.platform
            found = [(d, v) for d, title in current["titles"].items()
                     for v in self.compliance.check(title, platform, "标题")]
            proposal.evidence["合规检查"] = [f"商品 {d} {v}" for d, v in found] or ["通过"]
            proposal.evidence["_合规禁止项"] = [f"商品 {d} {v}" for d, v in found if v.level == "block"]
        proposal.consequences = {
            "花费": "上架本身不产生平台费用；按售价成交后扣佣金",
            "售价区间": f"{min(prices):.2f}~{max(prices):.2f} {currency}" if prices else "无",
            "最低毛利率": min(margins) if margins else None,
            "定价失败的 SKU": [p["sku"] for p in priced if "error" in p],
            "能否撤销": "可在 TikTok 后台下架；下架前产生的曝光和订单无法撤回",
            "不批准": "商品留在妙手采集箱，不上架",
        }
        proposal.risk = "中"

    def shadow_objects(self, proposal: Proposal) -> dict[str, str]:
        return {str(d): "上架" for d in proposal.target.get("detail_ids", [])}

    # 「修改后批准」能改的字段：定价参数（改完由代码重算售价和毛利）
    EDITABLE = {"毛利率": "target_margin_rate", "目标毛利率": "target_margin_rate", "佣金率": "commission_rate",
                "汇率": "exchange_rate", "其他比例成本": "extra_rate", "尾数": "rounding"}

    def apply_edits(self, proposal: Proposal, edits: dict[str, str]) -> None:
        params = dict(proposal.target.get("pricing_params", {}))
        for key, raw in edits.items():
            field_name = self.EDITABLE.get(key, key if key in self.EDITABLE.values() else None)
            if field_name is None:
                raise ValueError(f"不能修改「{key}」，可改：{'、'.join(self.EDITABLE)}")
            if field_name == "rounding":
                if raw not in ("0.99", "0.95", "int", "none"):
                    raise ValueError("尾数只能是 0.99 / 0.95 / int / none")
                params[field_name] = raw
            else:
                value = float(raw.rstrip("%")) / (100 if raw.endswith("%") else 1)
                if field_name.endswith("_rate") and not 0 <= value < 1:
                    raise ValueError(f"{key} 应在 0~1 之间（或写成百分数）")
                params[field_name] = value
        proposal.target = {**proposal.target, "pricing_params": params}

    def check_limits(self, proposal: Proposal, limits: Limits) -> list[str]:
        violations = list(proposal.evidence.get("_合规禁止项", [])) + list(proposal.evidence.get("_价格问题", []))
        for d in proposal.evidence.get("未认领到该店铺的商品", []):
            violations.append(f"商品 {d} 还没认领到店铺 {proposal.shop_key}，先用 staging_claim_to_shop")
        n = len(proposal.target["detail_ids"])
        if n > limits.max_publish_items_per_proposal:
            violations.append(f"商品数 {n} 超过单个提案上限 {limits.max_publish_items_per_proposal}")
        for item in proposal.evidence.get("定价明细", []):
            if "error" in item:
                violations.append(f"SKU {item['sku']} 定价失败：{item['error']}")
            elif item["margin_rate"] < limits.min_margin_rate:
                violations.append(
                    f"SKU {item['sku']} 毛利率 {item['margin_rate']:.2%} 低于下限 {limits.min_margin_rate:.0%}"
                )
        return violations

    def snapshot(self, proposal: Proposal) -> dict[str, Any]:
        current = self._read(proposal)
        return {k: current[k] for k in ("titles", "prices", "currencies")}

    def drifted(self, proposal: Proposal, snapshot: dict[str, Any]) -> list[str]:
        """审批人看过以后采集箱又变了就停下：标题、SKU、售价、币种任何一样不同都不发。"""
        found = [f"商品 {d} 标题已变化" for d, title in snapshot.get("titles", {}).items()
                 if proposal.current.get("titles", {}).get(d) != title]
        for d, box in snapshot.get("prices", {}).items():
            before = proposal.current.get("prices", {}).get(d)
            if not box or before is None:
                found.append(f"商品 {d} 的售价读不到，或者是旧版本提交的提案，没有核对过售价")
                continue
            for key in sorted(set(before) | set(box)):
                if before.get(key) != box.get(key) or box.get(key) is None:
                    found.append(f"商品 {d} 的 SKU「{key}」采集箱售价从 {before.get(key) or '没有'} 变成 {box.get(key) or '没有'}")
        if snapshot.get("currencies", {}) != proposal.current.get("currencies", {}):
            found.append("采集箱的币种已变化")
        return found

    def _write_prices(self, proposal: Proposal) -> None:
        """审批人改过价：先把采集箱改成他批准的价格，再读回来核对。改不成就不发布。"""
        wanted: dict[str, dict[str, float]] = {}
        for row, item in zip(proposal.target.get("skus", []), proposal.evidence.get("定价明细", [])):
            detail_id = str(row.get("detail_id", ""))
            key = self._sku_key(row, proposal.current.get("prices", {}).get(detail_id, {}))
            if key and abs((item.get("listing_price") or 0) - item["price"]) >= 0.005:
                wanted.setdefault(detail_id, {})[key] = item["price"]
        if not wanted:
            return
        if self.staging is None:
            raise ValueError("没有采集箱写入能力，改不了售价，没有发布")
        for detail_id, prices in wanted.items():
            self.staging.edit_listing(proposal.task_id, int(detail_id), proposal.shop_key, sku_prices=prices)
        now = self._read(proposal)["prices"]
        wrong = [f"{d} {k}" for d, prices in wanted.items() for k, v in prices.items() if now.get(d, {}).get(k) != v]
        if wrong:
            raise ValueError(f"采集箱的售价没改成功（{'、'.join(wrong)}），没有发布")

    def apply(self, proposal: Proposal) -> tuple[dict[str, Any], Any]:
        if proposal.version > 1:
            self._write_prices(proposal)
        request = {"detail_ids": proposal.target["detail_ids"], "shop_ids": [int(proposal.shop_id)]}
        response = self.client.tiktok_publish([int(d) for d in request["detail_ids"]], request["shop_ids"])
        return request, response

    def verify(self, proposal: Proposal, response: Any) -> bool:
        # 发布是妙手侧的异步任务：这里只确认接口受理成功（apply 未抛错即受理）。
        # 「已发布」的回读确认由 followups.py 在执行后定时轮询完成（confirm）。
        return True

    def rollback(self, proposal: Proposal, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        return None  # 妙手没有撤销发布的接口，需人工在 TikTok 后台下架

    # ---- 执行后跟进 ----
    followup_kinds = ("confirm_publish",)

    def confirm(self, proposal: Proposal, max_pages: int = 5, page_size: int = 50) -> tuple[bool, str]:
        """回读确认：在妙手 TikTok 采集箱「已发布」列表里找到全部商品才算上架成功。"""
        wanted = {str(d) for d in proposal.target["detail_ids"]}
        found: set[str] = set()
        for page in range(1, max_pages + 1):
            data = self.client.tiktok_search_collect_box(status="published", page=page, size=page_size)
            # 妙手当前返回 ``detailList``；保留其它常见包装名以兼容历史版本。
            rows = data if isinstance(data, list) else next(
                (data[k] for k in ("detailList", "list", "records", "data", "items")
                 if isinstance(data, dict) and isinstance(data.get(k), list)), [])
            found |= {str(r.get("collectBoxDetailId")) for r in rows} & wanted
            if found == wanted or len(rows) < page_size:
                break
        missing = sorted(wanted - found)
        return (not missing, "全部已发布" if not missing else f"尚未在已发布列表中：{', '.join(missing)}")


class BrowserFlow:
    """在内部平台（海外仓、OA 审批等）上回放一串浏览器操作。

    agent 只负责把流程写成 steps 并提交提案；真正点击、提交由执行器在审批通过后执行。
    卖货店铺后台不在此列（DESIGN.md 13.1）。

    target = {
        "title": "提交 3 个 SKU 的入库预报",
        "start_url": "/inbound/new",                  # 相对平台 base_url 或完整 URL
        "steps": [{"op": "fill", "label": "SKU", "value": "A-01"}, ..., {"op": "click", "text": "提交", "submit": true}],
        "expect_text": "提交成功",                    # 执行后页面必须出现这段文字才算成功
    }
    """

    action = "browser.flow"
    method = ExecMethod.API

    def __init__(self, settings: Any, browser_factory: Any, evidence_root: Any):
        self.settings = settings
        self.browser_factory = browser_factory  # (PlatformSettings) -> PlatformBrowser
        self.evidence_root = evidence_root

    def _platform(self, proposal: Proposal):
        from .platform_browser import PlatformError
        prefix, _, key = proposal.shop_key.partition(":")
        platform = self.settings.platforms.get(key) if prefix == "platform" else None
        if platform is None:
            raise PlatformError(f"{proposal.shop_key} 不是已配置的内部平台（格式 platform:<key>）")
        return platform

    def prepare(self, proposal: Proposal) -> None:
        from .platform_browser import describe_step
        platform = self._platform(proposal)
        steps = proposal.target.get("steps", [])
        proposal.evidence = {
            "平台": f"{platform.name}（{platform.base_url}）",
            "流程": proposal.target.get("title", ""),
            "起始页面": proposal.target.get("start_url", ""),
            "操作步骤": [f"{i}. {describe_step(s)}" for i, s in enumerate(steps, 1)],
            "完成标志": f"页面出现「{proposal.target.get('expect_text', '')}」",
        }
        submits = sum(1 for s in steps if s.get("submit"))
        proposal.consequences = {
            "会做什么": f"在 {platform.name} 上按顺序执行 {len(steps)} 步，其中 {submits} 步是提交",
            "花费": "浏览器操作本身不产生费用；流程内容（如入库、采购）的费用以平台为准",
            "能否撤销": platform.revert_hint,
            "不批准": "不在平台上做任何操作",
            "留痕": "执行器会在提交前、执行后各截一张图",
        }
        proposal.risk = platform.risk

    def check_limits(self, proposal: Proposal, limits: Limits) -> list[str]:
        from .platform_browser import PlatformError, check_url, validate_steps
        try:
            platform = self._platform(proposal)
        except PlatformError as e:
            return [str(e)]
        problems = validate_steps(platform, proposal.target.get("steps", []))
        try:
            check_url(platform, proposal.target.get("start_url") or platform.base_url)
        except PlatformError as e:
            problems.append(f"起始页面：{e}")
        if not proposal.target.get("expect_text"):
            problems.append("缺少 expect_text：执行后要靠它确认流程真的成功")
        if not any(s.get("submit") for s in proposal.target.get("steps", [])):
            problems.append("没有标记哪一步是提交（submit: true），审批人无法判断哪一步会生效")
        return problems

    def snapshot(self, proposal: Proposal) -> dict[str, Any]:
        from .platform_browser import PlatformLoginRequired
        browser = self.browser_factory(self._platform(proposal))
        try:
            page = browser.open_page(proposal.target.get("start_url") or browser.platform.base_url)
            return {"logged_in": True, "title": page.title}
        except PlatformLoginRequired as e:
            return {"logged_in": False, "error": str(e)}

    def drifted(self, proposal: Proposal, snapshot: dict[str, Any]) -> list[str]:
        return [] if snapshot.get("logged_in") else [snapshot.get("error", "平台登录已失效")]

    def apply(self, proposal: Proposal) -> tuple[dict[str, Any], Any]:
        from .adapters.base import AdapterError, ErrorCategory
        from .platform_browser import PlatformError
        platform = self._platform(proposal)
        browser = self.browser_factory(platform)
        try:
            response = browser.run_steps(proposal.target.get("start_url") or platform.base_url,
                                         proposal.target["steps"], self.evidence_root / proposal.id)
        except PlatformError as e:
            raise AdapterError(ErrorCategory.INVALID, "browserFlowFailed", str(e)) from e
        except Exception as e:  # noqa: BLE001 —— 页面元素找不到、超时等统一按执行失败处理
            raise AdapterError(ErrorCategory.UPSTREAM, "browserFlowError", f"{type(e).__name__}: {e}") from e
        return {"steps": proposal.target["steps"]}, response

    def verify(self, proposal: Proposal, response: Any) -> bool:
        return proposal.target.get("expect_text", "\0") in (response or {}).get("final_text", "")

    def shadow_objects(self, proposal: Proposal) -> dict[str, str]:
        return {proposal.target.get("title") or proposal.id: "提交"}

    def apply_edits(self, proposal: Proposal, edits: dict[str, str]) -> None:
        """「修改后批准」：只能改填写 / 选择步骤的值，格式「第3步=120」。"""
        steps = [dict(s) for s in proposal.target.get("steps", [])]
        for key, value in edits.items():
            m = re.fullmatch(r"第(\d+)步", key)
            if not m or not 1 <= int(m.group(1)) <= len(steps):
                raise ValueError(f"「{key}」无效，格式是「第N步=新值」，共 {len(steps)} 步")
            step = steps[int(m.group(1)) - 1]
            if step.get("op") not in ("fill", "select"):
                raise ValueError(f"{key}是「{step.get('op')}」操作，只能修改填写或选择步骤的值")
            step["value"] = value
        proposal.target = {**proposal.target, "steps": steps}

    def rollback(self, proposal: Proposal, snapshot: dict[str, Any]) -> dict[str, Any] | None:
        return None  # 浏览器流程无法自动撤回，按 revert_hint 人工处理
