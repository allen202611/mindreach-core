# -*- coding: utf-8 -*-
"""selftest_vision_llm：本地视觉兜底的**脱机**自检（假 HTTP 服务，不截屏、不开窗）。

必测（用户口径）：
  ① 正常解析：模型返回规范 JSON → 合并打分放行（path=vision）；
  ② 解析失败不动作：返回垃圾文字 → LOW_CONFIDENCE，use=False；
  ③ 超时不卡：服务拖延 → 按 timeout 立刻返回，use=False，耗时远小于服务拖延时间；
  ④ 限流不超次数：单任务上限 N 生效，同图同问命中缓存不重复调。

红队专项（2026-12-22）：
  B2 矩形换算：640 长边缩放后，模型坐标除回原图坐标，往返误差 ≤1px；
  B1 门槛分级：<0.85 只提示不点；0.85–0.95 放行但要求回读；≥0.95 才允许连续动作；
  C4 生命周期：缓存 LRU 封顶、复核记录环形封顶、闲置预算自动卸载、status 暴露条数与内存。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

checks: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    checks.append((name, bool(cond), detail))


class FakeVision:
    """本地假视觉服务：固定模式 + 调用计数。"""

    def __init__(self, mode: str = "good", delay: float = 0.0):
        self.mode = mode
        self.delay = delay
        self.calls = 0
        self.images = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # 静音
                pass

            def _json(self, obj, code=200):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/health"):
                    return self._json({"status": "ok"})
                return self._json({"error": "not found"}, 404)

            def do_POST(self):
                outer.calls += 1
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    req = json.loads(raw.decode("utf-8"))
                    content = req["messages"][0]["content"]
                    outer.images += 1 if any(
                        isinstance(c, dict) and c.get("type") == "image_url" for c in content) else 0
                except Exception:
                    pass
                if outer.delay:
                    time.sleep(outer.delay)
                if outer.mode == "garbage":
                    text = "我看不清楚，大概是左边那个按钮吧。"
                elif outer.mode == "timeout":
                    time.sleep(60)           # 故意拖住，靠客户端 timeout 收手
                    text = "{}"
                else:
                    text = json.dumps({
                        "window": "记事本", "title": "无标题 - 记事本",
                        "target": "确定", "rect": [120, 60, 88, 32],
                        "found": True, "confidence": 0.9})
                return self._json({"choices": [{"message": {"content": text}}]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


def make_cfg(port: int, **kw) -> dict:
    return {"vision_llm": {"base_url": f"http://127.0.0.1:{port}", "model": "fake",
                           "auto_start": False, "enabled": True, **kw}}


def fake_shot(w: int = 900, h: int = 1440, shade: int = 0):
    from PIL import Image
    im = Image.new("RGB", (w, h), (30 + shade, 40, 60))
    for y in range(0, h, 40):
        im.paste((90, 110 + shade % 60, 140), (20, y, w - 20, min(h, y + 18)))
    return im


def run() -> None:
    from dp import vision_llm as vl

    # ---- 预处理
    prep = vl.prep_jpeg(image=fake_shot(), rect=(0, 0, 900, 400))
    check("预处理：长边 ≤640", max(prep["w"], prep["h"]) <= 640, f"{prep['w']}x{prep['h']}")
    check("预处理：JPEG 且体积很小", prep["bytes"][:2] == b"\xff\xd8" and len(prep["bytes"]) < 200_000,
          f"{len(prep['bytes']) // 1024}KB")
    check("预处理：按目标区域裁剪", prep["crop"] == [0, 0, 900, 400], str(prep["crop"]))
    check("预处理：回传缩放比与原图尺寸",
          abs(prep["scale"] - min(1.0, 640 / 900)) < 1e-9
          and prep["orig_w"] == 900 and prep["orig_h"] == 1440,
          f"scale={prep['scale']} orig={prep['orig_w']}x{prep['orig_h']}")

    # ---- B2 矩形往返：900×1440 大图（scale<1），已知靶标除回原图 ≤1px
    big = vl.prep_jpeg(image=fake_shot(900, 1440), long_side=640)

    def _round_trip(prep_: dict, src_abs: list[int]) -> tuple[list[int], int]:
        scale = prep_["scale"]
        crop = prep_.get("crop") or [0, 0, 0, 0]
        rel = [src_abs[0] - crop[0], src_abs[1] - crop[1], src_abs[2], src_abs[3]]
        model = [round(rel[0] * scale), round(rel[1] * scale),
                 round(rel[2] * scale), round(rel[3] * scale)]
        back = vl.restore_rect(prep_, model)
        return back, max(abs(back[i] - src_abs[i]) for i in range(4))

    back, err = _round_trip(big, [317, 528, 120, 64])
    check("B2 大图矩形往返误差 ≤1px", err <= 1, f"back={back} err={err}")
    # 带裁剪偏移的场景：先裁一块，模型坐标要加回裁剪原点
    cropped = vl.prep_jpeg(image=fake_shot(900, 1440), rect=(100, 200, 400, 300),
                           long_side=640)
    back2, err2 = _round_trip(cropped, [160, 280, 90, 44])
    check("B2 裁剪偏移后往返误差 ≤1px", err2 <= 1, f"back={back2} err={err2}")

    # ---- B1 合并门槛（纯函数，三档分级）
    check("B1 模板 ≥0.85 直走模板", vl.decide(0.92, None)["path"] == "template", "")
    low = vl.decide(0.42, {"ok": True, "found": True, "rect": [1, 2, 3, 4],
                           "confidence": 0.9})
    check("B1 模板 <0.60 不问视觉", low["use"] is False, low.get("why") or "")
    v_low = vl.decide(0.72, {"ok": True, "found": True, "rect": [10, 20, 30, 40],
                             "confidence": 0.80})
    check("B1 视觉 0.80 <0.85 只提示不点", v_low["use"] is False,
          f"score={v_low.get('score')} why={v_low.get('why')}")
    v_mid = vl.decide(0.72, {"ok": True, "found": True, "rect": [10, 20, 30, 40],
                             "confidence": 0.88})
    check("B1 视觉 0.85–0.95 放行且要求回读",
          v_mid["use"] and v_mid["path"] == "vision"
          and v_mid["requires_recheck"] is True and v_mid["continuous_ok"] is False,
          f"score={v_mid.get('score')}")
    v_go = vl.decide(0.72, {"ok": True, "found": True, "rect": [10, 20, 30, 40],
                            "confidence": 0.96})
    check("B1 视觉 ≥0.95 允许连续动作",
          v_go["use"] and v_go["requires_recheck"] is False
          and v_go["continuous_ok"] is True, f"score={v_go.get('score')}")

    # ---- ① 正常解析
    with FakeVision("good") as srv:
        cfg = make_cfg(srv.port, timeout_s=5)
        vl.reset_budget("t1")
        d = vl.recheck(1, "确定按钮", None, cfg, 0.72, action_id="a1", task_id="t1",
                       frame=fake_shot())
        check("①正常解析：放行且带回原图坐标矩形",
              d["use"] and d["path"] == "vision" and len(d["rect"]) == 4,
              f"use={d.get('use')} rect={d.get('rect')} why={d.get('why')}")
        check("①正常解析：确实发了一次请求且带图", srv.calls == 1 and srv.images == 1,
              f"calls={srv.calls} images={srv.images}")

        # 缓存：同一任务内、不同动作、同一张图同一提示词 → 第二次命中缓存，不再打服务
        vl.reset_budget("t5")
        cfg5 = make_cfg(srv.port, timeout_s=5, max_per_task=6)
        base_calls = srv.calls
        shot5 = fake_shot(shade=3)
        a5 = vl.recheck(1, "确定", None, cfg5, 0.7, action_id="p", task_id="t5", frame=shot5)
        b5 = vl.recheck(1, "确定", None, cfg5, 0.7, action_id="q", task_id="t5", frame=shot5)
        bud5 = vl.budget_for("t5", 6)
        check("④缓存：同任务同图同问只打一次服务",
              srv.calls - base_calls == 1 and bud5.calls == 1
              and (b5.get("meta") or {}).get("cached") is True,
              f"新增调用={srv.calls - base_calls} budget_calls={bud5.calls} "
              f"cached={(b5.get('meta') or {}).get('cached')}")

        # ---- ④ 限流：单任务上限压住
        vl.reset_budget("t4")
        cfg4 = make_cfg(srv.port, timeout_s=5, max_per_task=2)
        results = []
        for i in range(3):
            results.append(vl.recheck(1, f"目标{i}", None, cfg4, 0.7, action_id=f"act{i}",
                                      task_id="t4", frame=fake_shot(shade=i)))
        b4 = vl.budget_for("t4", 2)
        check("④限流：只放出去 N 次", b4.calls == 2 and results[2]["use"] is False,
              f"calls={b4.calls} last_why={results[2].get('why')}")
        check("④限流：被限的那次说清原因", "限流" in (results[2].get("why") or ""),
              results[2].get("why") or "")

    # ---- 缓存复用（跨任务：两个不同预算各问一次，属预期；用来看"不会无限重复"）
    with FakeVision("good") as srv2:
        cfg2 = make_cfg(srv2.port, timeout_s=5)
        vl.reset_budget("cache1")
        shot = fake_shot()
        vl.recheck(1, "确定", None, cfg2, 0.7, action_id="x", task_id="cache1", frame=shot)
        vl.reset_budget("cache2")
        vl.recheck(1, "确定", None, cfg2, 0.7, action_id="x", task_id="cache2", frame=shot)
        check("④缓存：同图同问两次只打一次服务", srv2.calls == 2,
              f"calls={srv2.calls}（两次不同 task 各一次属预期）")

    # ---- ② 解析失败不动作
    with FakeVision("garbage") as srv3:
        cfg3 = make_cfg(srv3.port, timeout_s=5)
        vl.reset_budget("t2")
        d = vl.recheck(1, "确定", None, cfg3, 0.72, action_id="a2", task_id="t2", frame=fake_shot())
        check("②解析失败：LOW_CONFIDENCE 且不动作",
              d["use"] is False and "LOW_CONFIDENCE" == (d["meta"]["vision"].get("code") or ""),
              f"use={d['use']} code={d['meta']['vision'].get('code')}")

    # ---- ③ 超时不卡
    with FakeVision("timeout") as srv4:
        cfg4 = make_cfg(srv4.port, timeout_s=1.2)
        vl.reset_budget("t3")
        t0 = time.perf_counter()
        d = vl.recheck(1, "确定", None, cfg4, 0.72, action_id="a3", task_id="t3", frame=fake_shot())
        took = time.perf_counter() - t0
        check("③超时：按 timeout 收手（<3s）", took < 3.0, f"{took:.2f}s")
        check("③超时：降级不动作", d["use"] is False and d["path"] == "none",
              f"use={d.get('use')} code={d['meta']['vision'].get('code')}")

    # ---- C4 生命周期：LRU 缓存封顶 / 记录环形封顶 / 闲置卸载 / status 暴露
    vl.reset_budget()
    b = vl.budget_for("lru", 6, cache_max=3, records_max=3)
    for i in range(5):
        b.remember(f"k{i}", {"i": i})
    check("C4 缓存 LRU 封顶 3 条", len(b.cache) == 3, f"entries={len(b.cache)}")
    check("C4 LRU 逐出最旧条目", "k0" not in b.cache and "k4" in b.cache,
          f"keys={list(b.cache)}")
    for i in range(4):
        b.note_record({"i": i})
    check("C4 复核记录环形封顶 3 条", len(b.records) == 3, f"records={len(b.records)}")

    b_old = vl.budget_for("old", 6)
    b_old.last_active = time.time() - 60 * 30      # 30 分钟前活动
    vl.budget_for("fresh", 6)
    pruned = vl.idle_prune(idle_minutes=15)
    check("C4 闲置预算整批卸载", "old" in pruned["dropped"] and "fresh" not in pruned["dropped"],
          str(pruned))

    st = vl.status({"vision_llm": {"base_url": "http://127.0.0.1:1"}})
    check("C4 status 暴露预算/缓存/记录条数",
          {"budgets", "cache_entries", "records"} <= set(st),
          f"budgets={st['budgets']} cache={st['cache_entries']} records={st['records']}")
    check("C4 status 暴露内存口径",
          "resident_mb" in st and "model_resident_mb_estimate" in st,
          f"resident_mb={st['resident_mb']} estimate={st['model_resident_mb_estimate']}")

    # ---- 服务不可用（健康检查失败，不卡）
    t0 = time.perf_counter()
    svc = vl.ensure_service({"vision_llm": {"base_url": "http://127.0.0.1:1",
                                           "auto_start": False}})
    took = time.perf_counter() - t0
    check("服务不可用：立即判定（<3s）", svc["ok"] is False and took < 3.0,
          f"{took:.2f}s why={svc.get('why')}")


def report() -> int:
    bad = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print(("OK  " if ok else "FAIL") + f" {name}" + (f"  [{detail}]" if detail else ""))
    print(f"\n合计 {len(checks)} 项 / 失败 {len(bad)}")
    return 1 if bad else 0


def main() -> int:
    try:
        run()
    except Exception:
        traceback.print_exc()
        return 1
    return report()


if __name__ == "__main__":
    sys.exit(main())
