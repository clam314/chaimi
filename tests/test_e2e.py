from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import AIModel, Settings
from app.main import create_app


async def run_all_tests() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg = Settings(
            data_dir=Path(tmpdir),
            setup_code="SETUP246",
            assistant_api_token="test_assistant_tok",
            family_members=["Alice", "Bob"],
            couple_aliases=["Alice", "Bob", "老婆", "老公"],
            ai_models=[],
        )
        cfg.ensure_dirs()
        app = create_app(cfg)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Static frontend & icon serving
            r_home = await client.get("/")
            assert r_home.status_code == 200 and "家里小账本" in r_home.text
            r_icon = await client.get("/apple-touch-icon.png")
            assert r_icon.status_code == 200 and r_icon.content[:4] == b"\x89PNG"

            # 2. 首次设置管理员 -> 给另一位成员发链接 -> 对方自己设密码 -> 之后用名字和密码登录
            first = {"name": "Bob", "password": "bob-secret-1"}
            r_bad = await client.post("/api/v1/auth/setup", json={"code": "WRONG000", **first})
            assert r_bad.status_code == 403
            r_bob = await client.post("/api/v1/auth/setup", json={"code": "SETUP246", **first})
            assert r_bob.status_code == 200 and "httponly" in r_bob.headers["set-cookie"].lower()
            bob_hdr = {"Authorization": f"Bearer {r_bob.cookies['jz_token']}"}
            client.cookies.clear()

            alice_id = next(
                u["id"] for u in (await client.get("/api/v1/meta", headers=bob_hdr)).json()["users"] if u["name"] == "Alice"
            )
            r_link = await client.post("/api/v1/members/invites", headers=bob_hdr, json={"user_id": alice_id})
            await client.post(
                "/api/v1/auth/invite/accept", json={"token": r_link.json()["token"], "password": "alice-secret-1"}
            )
            client.cookies.clear()
            r_alice = await client.post("/api/v1/auth/login", json={"name": "alice", "password": "alice-secret-1"})
            assert r_alice.status_code == 200
            alice_hdr = {"Authorization": f"Bearer {r_alice.cookies['jz_token']}"}
            client.cookies.clear()
            assistant_hdr = {"Authorization": "Bearer test_assistant_tok"}

            # 3. 成员手动快记 + request_id 幂等防重 + 删改恢复
            r_man1 = await client.post(
                "/api/v1/expenses",
                headers=bob_hdr,
                json={
                    "request_id": "req_001",
                    "amount_yuan": 41.5,
                    "category_name": "日常吃喝",
                    "occurred_at": "2026-12-26 12:20:00",
                },
            )
            assert r_man1.status_code == 201
            man_id = r_man1.json()["expense"]["id"]

            r_man_dup = await client.post(
                "/api/v1/expenses",
                headers=bob_hdr,
                json={
                    "request_id": "req_001",
                    "amount_yuan": 41.5,
                    "category_name": "日常吃喝",
                },
            )
            assert r_man_dup.json()["expense"]["id"] == man_id

            # 4. 外部助理在家语音直接批量入账
            r_assistant_add = await client.post(
                "/api/v1/expenses",
                headers=assistant_hdr,
                json={
                    "items": [
                        {
                            "amount_yuan": 66.2,
                            "category_name": "车与交通",
                            "note": "汽车充电",
                            "user_name": "Alice",
                            "occurred_at": "2026-12-26 10:00:00",
                        },
                        {
                            "amount_yuan": 620.0,
                            "category_name": "孩子",
                            "note": "托育餐费",
                            "user_name": "Bob",
                            "occurred_at": "2026-12-26 10:05:00",
                        },
                    ]
                },
            )
            assert r_assistant_add.status_code == 201 and r_assistant_add.json()["count"] == 2

            # 5. 没配 AI 模型、只接了外部助理：原图安全落盘等助理来取，同图二传自动跳过，助理识别后完结
            fake_img = b"\xff\xd8\xff\xe0fake_jpeg_screenshot_1"
            r_up = await client.post(
                "/api/v1/inbox",
                headers=bob_hdr,
                files=[
                    ("files", ("bill1.jpg", fake_img, "image/jpeg")),
                    ("files", ("bill2.jpg", b"\xff\xd8\xff\xe0fake_jpeg_screenshot_2", "image/jpeg")),
                ],
                data={"sync": "1"},
            )
            assert r_up.status_code == 200
            up_body = r_up.json()
            assert up_body["status"] == "pending"
            stuck_job_id = up_body["job_id"]

            # 同一张图重复上传直接拦截跳过
            r_up_dup = await client.post(
                "/api/v1/inbox",
                headers=bob_hdr,
                files=[("files", ("bill1_copy.jpg", fake_img, "image/jpeg"))],
            )
            assert r_up_dup.json()["status"] == "duplicate_file_skipped"

            # 助理拉取待识别任务并回填（测试全套过滤、重叠行去重、手记撞车、陌生码、大额转账、物业小额停车规则）
            r_pend = await client.get("/api/v1/inbox/pending", headers=assistant_hdr)
            assert len(r_pend.json()["pending_jobs"]) == 1

            r_complete = await client.post(
                f"/api/v1/inbox/{stuck_job_id}/complete",
                headers=assistant_hdr,
                json={
                    "items": [
                        # (a) 退款：应被直接丢弃
                        {
                            "occurred_at": "2026-12-26 11:00:00",
                            "amount_yuan": 88.0,
                            "tx_type": "refund",
                            "merchant": "淘宝退款",
                            "note": "",
                            "category_name": "服饰美妆",
                            "confidence": "high",
                        },
                        # (b) 家庭成员内部互转（给 Alice 转账）：应被直接丢弃
                        {
                            "occurred_at": "2026-12-26 11:05:00",
                            "amount_yuan": 1000.0,
                            "tx_type": "transfer",
                            "merchant": "转账给Alice",
                            "note": "",
                            "category_name": "居家百货",
                            "confidence": "low",
                        },
                        # (c) 与 Bob 中午手记 ¥41.5 同日同金额撞车：应挂起 pending_confirm，不重复计入总额！
                        {
                            "occurred_at": "2026-12-26 12:18:00",
                            "amount_yuan": 41.5,
                            "tx_type": "expense",
                            "merchant": "美团外卖",
                            "note": "猪脚饭",
                            "category_name": "日常吃喝",
                            "confidence": "high",
                        },
                        # (d) 连续截图重叠行测试：两张图里同一分钟同金额同商户 -> 只进 1 条；不同时段同金额 -> 正常进第 2 条！
                        {
                            "file_index": 0,
                            "occurred_at": "2026-12-26 14:32:00",
                            "amount_yuan": 19.6,
                            "tx_type": "expense",
                            "merchant": "麦当劳城东广场...",
                            "note": "工作餐",
                            "category_name": "日常吃喝",
                            "confidence": "high",
                        },
                        {
                            "file_index": 1,
                            "occurred_at": "2026-12-26 14:32:15",
                            "amount_yuan": 19.6,
                            "tx_type": "expense",
                            "merchant": "麦当劳",
                            "note": "",
                            "category_name": "日常吃喝",
                            "confidence": "high",
                        },
                        {
                            "occurred_at": "2026-12-26 19:45:00",
                            "amount_yuan": 19.6,
                            "tx_type": "expense",
                            "merchant": "麦当劳",
                            "note": "晚餐",
                            "category_name": "日常吃喝",
                            "confidence": "high",
                        },
                        # (e) 商场物业公司 12 元 -> 命中内置规则自动归为 车与交通(停车费)！
                        {
                            "occurred_at": "2026-12-26 15:10:00",
                            "amount_yuan": 12.0,
                            "tx_type": "expense",
                            "merchant": "示例广场物业管理有限公司",
                            "note": "",
                            "category_name": "固定账单",
                            "confidence": "low",
                        },
                        # (f) 陌生小额个人收款码 (*强) 26 元 -> 直接入账 active，但 needs_review=True
                        {
                            "occurred_at": "2026-12-26 16:00:00",
                            "amount_yuan": 26.0,
                            "tx_type": "expense",
                            "merchant": "二维码收款-向(*强)付款",
                            "note": "",
                            "category_name": "日常吃喝",
                            "confidence": "low",
                            "low_confidence_reason": "陌生个人收款码",
                        },
                        # (g) 大额陌生私人转账 500 元 -> 暂挂起 pending_confirm，不计入总额
                        {
                            "occurred_at": "2026-12-26 17:00:00",
                            "amount_yuan": 500.0,
                            "tx_type": "transfer",
                            "merchant": "转账给王某",
                            "note": "",
                            "category_name": "孝亲人情",
                            "confidence": "low",
                        },
                    ]
                },
            )
            comp = r_complete.json()
            assert comp["skipped_non_expense"] == 2
            assert comp["skipped_overlap"] == 1
            assert comp["inserted_count"] == 6

            # 检查总额：应包含 手记41.5 + 充电66.2 + 托育620 + 麦当劳19.6*2 + 停车12 + (*强)26 = 804.9
            # (撞车的41.5与大额未知转账500均处于 pending_confirm，未虚高总额！)
            st = (await client.get("/api/v1/stats/monthly?month=2026-12", headers=alice_hdr)).json()
            assert abs(st["total_yuan"] - 804.9) < 0.01, f"Unexpected total: {st['total_yuan']}"

            # 检查示例广场物业 12 元已被记忆规则纠偏为 车与交通 + 停车费
            exps = (await client.get("/api/v1/expenses?keyword=示例广场", headers=alice_hdr)).json()["expenses"]
            assert len(exps) == 1
            assert exps[0]["category_name"] == "车与交通" and exps[0]["note"] == "停车费"
            assert exps[0]["needs_review"] is False

            # 6. 核对队列裁决测试：合并撞车账单、记住 (*强) 规则、忽略私人转账
            rq = (await client.get("/api/v1/review-queue?recent_days=2", headers=assistant_hdr)).json()
            assert rq["count"] == 3

            for item in rq["items"]:
                if item["duplicate_of_id"]:
                    # 合并到原手记账单：原手记账单自动获得“美团外卖 / 猪脚饭”备注，总额不变
                    res = await client.post(
                        f"/api/v1/expenses/{item['id']}/resolve",
                        headers=assistant_hdr,
                        json={"action": "merge_into_existing"},
                    )
                    assert res.status_code == 200
                elif "*强" in item["merchant"]:
                    res = await client.post(
                        f"/api/v1/expenses/{item['id']}/resolve",
                        headers=assistant_hdr,
                        json={
                            "action": "update",
                            "category_name": "日常吃喝",
                            "note": "买菜",
                            "save_merchant_rule": True,
                            "rule_pattern": "(*强)",
                        },
                    )
                    assert res.status_code == 200 and res.json()["saved_merchant_rule_id"] is not None
                elif "王某" in item["merchant"]:
                    res = await client.post(
                        f"/api/v1/expenses/{item['id']}/resolve",
                        headers=assistant_hdr,
                        json={"action": "discard"},
                    )
                    assert res.status_code == 200

            rq_after = (await client.get("/api/v1/review-queue", headers=assistant_hdr)).json()
            assert rq_after["count"] == 0

            # 验证原手记账单已被补全备注“猪脚饭”，且总金额不变
            man_updated = (await client.get("/api/v1/expenses?keyword=猪脚饭", headers=bob_hdr)).json()["expenses"]
            assert len(man_updated) == 1 and man_updated[0]["id"] == man_id

            # 7. 测试主模型报错时自动切换到备用模型，且记住的 (*强) 直接免审入账
            cfg.ai_models = [
                AIModel("主模型", "gemini", "model-a", "http://primary.test", "fake_key"),
                AIModel("备用模型", "openai", "model-b", "http://backup.test/v1", "fake_key"),
            ]

            async def fail_primary(*args, **kwargs):
                raise RuntimeError("Simulated connection timeout")

            async def ok_backup(*args, **kwargs):
                return {
                    "items": [
                        {
                            "occurred_at": "2026-12-26 18:10:00",
                            "amount_yuan": 31.5,
                            "tx_type": "expense",
                            "merchant": "二维码收款-向(*强)付款",
                            "note": "",
                            "raw_excerpt": "向(*强)付款 31.50",
                            "category_name": "居家百货",
                            "confidence": "low",
                            "low_confidence_reason": "陌生个人收款码",
                        }
                    ]
                }

            with patch("app.ai._call_gemini", side_effect=fail_primary), patch(
                "app.ai._call_openai_compatible", side_effect=ok_backup
            ):
                r_fb = await client.post(
                    "/api/v1/inbox",
                    headers=alice_hdr,
                    json={"text": "向(*强)付款 31.5", "sync": True},
                )
                fb_body = r_fb.json()
                assert fb_body["status"] == "done" and fb_body["provider"] == "model-b"
                # 因为 (*强) 已被写入记忆表，不仅自动归入“日常吃喝/买菜”，而且 flagged_review == 0！
                assert fb_body["flagged_review"] == 0

            # 8. CSV 导出与完整备份（仅管理员可用，普通成员和助理密钥拿不到）
            assert (await client.get("/api/v1/export/csv", headers=alice_hdr)).status_code == 403
            r_csv = await client.get("/api/v1/export/csv", headers=bob_hdr)
            assert r_csv.status_code == 200 and "猪脚饭" in r_csv.text
            assert (await client.get("/api/v1/admin/backup", headers=assistant_hdr)).status_code == 403
            r_bak = await client.get("/api/v1/admin/backup", headers=bob_hdr)
            with zipfile.ZipFile(io.BytesIO(r_bak.content)) as z:
                assert z.testzip() is None and z.read("jizhang.db")[:16] == b"SQLite format 3\x00"
                assert fake_img in [z.read(n) for n in z.namelist() if n.startswith("uploads/")]

    print("ALL E2E TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_all_tests())
