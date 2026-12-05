#!/usr/bin/env python3
"""W6 过磅计价场景的可执行验证脚本（走真实 HTTP 路由）。

用法（在 backend/ 目录）：
    .venv/bin/python scripts/w6_scenario.py                 # 使用 runtime/w6-scenario.sqlite3
    WORKBENCH_DB=/tmp/w6.db .venv/bin/python scripts/w6_scenario.py

脚本会装载标准 W6 场景并打印仓管逐行结果、供应商付款页与下一步动作，
最后演示「核实 100 元差额 → 抵扣同供应商 W8 应付」。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("WORKBENCH_DB", str(BACKEND_DIR / "runtime" / "w6-scenario.sqlite3"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def main() -> int:
    client = TestClient(app)
    base = "/api/feed_purchase/weighing"

    def post(path: str, payload: dict | None = None) -> dict:
        resp = client.post(f"{base}{path}", json=payload or {})
        resp.raise_for_status()
        return resp.json()

    def get(path: str) -> dict:
        resp = client.get(f"{base}{path}")
        resp.raise_for_status()
        return resp.json()

    print("== 1. 装载 W6 标准场景（含首批文件/重复上传/700扣款/300kg更正/W8/W9） ==")
    demo = post("/demo/w6", {"reset": True})
    if not demo.get("ok"):
        print("场景装载失败：", demo.get("message"))
        return 1
    ids = demo["ids"]
    print(json.dumps(ids, ensure_ascii=False, indent=2))

    print("\n== 2. 供应商付款页（W6 供应商） ==")
    page = get(f"/supplier-page?supplier={demo['supplier']}")
    print("汇总：", json.dumps(page["totals"], ensure_ascii=False))
    for item in page["guidance"]:
        print(f"  [{item['actor']}] {item['action']}")

    credit_no = ids["w6_credit_no"]
    w8 = ids["w8_next_payable"]
    w9 = ids["w9_other_payable"]

    print("\n== 3. 成本/财务凭过磅凭据与原付款号核实 100 元差额 ==")
    print("  ", post(f"/credits/{credit_no}/verify",
                    {"reviewer": "成本核算-李会计/财务-周敏"})["message"])

    print("\n== 4. 尝试把 100 元抵扣给其他供应商 W9（必须被拒绝） ==")
    cross = post(f"/credits/{credit_no}/offset", {"target_payable_no": w9})
    print("   ok =", cross.get("ok"), "|", cross.get("message"))
    assert cross["ok"] is False and "禁止跨供应商" in cross["message"]

    print("\n== 5. 双方确认后抵扣同供应商下一张应付 W8 ==")
    off = post(f"/credits/{credit_no}/offset", {"target_payable_no": w8})
    off_no = off["offset"]["offset_no"]
    print("  ", off["message"])
    print("  ", post(f"/offsets/{off_no}/confirm", {"party": "supplier"})["message"])
    done = post(f"/offsets/{off_no}/confirm", {"party": "finance"})
    print("  ", done["message"])

    print("\n== 6. 最终付款页汇总 ==")
    final = get(f"/supplier-page?supplier={demo['supplier']}")
    print(json.dumps(final["totals"], ensure_ascii=False, indent=2))
    print("W8 应付状态：",
          [(p["payable_no"], p["status"], p["offset_amount"],
            round(p["reported_amount"] - p["paid_amount"] - p["offset_amount"], 2))
           for p in final["payables"] if p["payable_no"] == w8])
    print("\n场景验证完成。数据库：", os.environ["WORKBENCH_DB"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
