# -*- coding: utf-8 -*-
r"""jtl 逐交易摘要與達標判定 —— 一輪跑完最先看的東西。

比 JMeter HTML 報告多做四件事：
  1. **達標判定**：直接標出哪幾支超出門檻，不用自己比對 Statistics 表
  2. **失敗歸因分三類**：5xx（伺服器）／連線層例外（發起端或腳本）／斷言失敗（HTTP 200
     但內容錯）—— 混成一個「錯誤率」會指向錯的方向
  3. **逾門檻樣本的分鐘分佈**：均勻＝穩態劣化；集中在某幾分鐘＝瞬時事件，該段不可用
  4. **payload 中位**：修復前後對照的核心指標。回應大小沒變而延遲變了，
     就能排除「資料量」這個成因

用法：
    python jtl_summary.py <jtl>
    python jtl_summary.py <jtl> --p95 1500 --p99 3000 --err 0.5
    python jtl_summary.py <jtl> --since 20 --until 25     # 只看第 20～25 分鐘（例：階梯末階）
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CONTROLLER_MARK = "Number of samples in transaction"

def is_controller(r: dict) -> bool:
    """判斷是否為 Transaction Controller 的合成樣本（要排除，否則重複計數）。

    兩個判據取聯集：
      responseMessage 帶 "Number of samples in transaction"（有子樣本時才有）
      URL 欄位為空或 "null" —— 真實 HTTP sampler 一定有 URL，這是更可靠的主判據。
    實測：只靠前者會漏掉一批 payload 0 B／elapsed 0 ms 的列，污染百分位。
    """
    if CONTROLLER_MARK in (r.get("responseMessage") or ""):
        return True
    return (r.get("URL") or "").strip() in ("", "null")



def pct(v: list[int], p: float) -> int:
    v = sorted(v)
    return v[min(int(len(v) * p / 100), len(v) - 1)] if v else 0


def fmt_ms(ms: int) -> str:
    """≥ 1,000 ms 換成秒 —— 讓人不必自己數位數。"""
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms} ms"


def fmt_b(b: int) -> str:
    return f"{b / 1024:.1f} KB" if b >= 1024 else f"{b} B"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("jtl")
    ap.add_argument("--p95", type=int, default=1500, help="P95 門檻 ms（預設 1500）")
    ap.add_argument("--p99", type=int, default=3000, help="P99 門檻 ms（預設 3000）")
    ap.add_argument("--err", type=float, default=0.5, help="錯誤率門檻 %%（預設 0.5）")
    ap.add_argument("--since", type=float, default=None, help="只計第 N 分鐘之後的樣本")
    ap.add_argument("--until", type=float, default=None, help="只計第 N 分鐘之前的樣本")
    ap.add_argument("--slow", type=int, default=3000, help="「慢樣本」門檻 ms（預設 3000）")
    a = ap.parse_args()

    p = Path(a.jtl)
    if p.is_dir():
        p = p / "result.jtl"
    if not p.exists():
        print(f"[X] 找不到 {p}", file=sys.stderr)
        return 2

    rows = []
    with p.open(encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            if not r.get("timeStamp") or not r.get("elapsed") or not r.get("label"):
                continue
            if is_controller(r):
                continue
            rows.append(r)
    if not rows:
        print("[X] 無有效樣本（jtl 空、或全為交易控制器合成樣本）", file=sys.stderr)
        return 2

    t0 = min(int(r["timeStamp"]) for r in rows)
    for r in rows:
        r["_min"] = (int(r["timeStamp"]) - t0) / 60000.0
    full_span = max(r["_min"] for r in rows)      # 過濾前的總跨度，供區間標示用
    if a.since is not None:
        rows = [r for r in rows if r["_min"] >= a.since]
    if a.until is not None:
        rows = [r for r in rows if r["_min"] < a.until]
    if not rows:
        print("[X] 指定時間區間內無樣本", file=sys.stderr)
        return 2

    span = max(r["_min"] for r in rows) - min(r["_min"] for r in rows)
    vus = [int(r.get("allThreads") or 0) for r in rows]
    win = ""
    if a.since is not None or a.until is not None:
        win = f"　（區間 第 {a.since or 0:.0f}～{a.until if a.until is not None else full_span:.0f} 分）"
    print(f"樣本 {len(rows):,} 筆　跨度 {span:.1f} 分　峰值 {max(vus)} VU{win}")
    print(f"門檻：P95 < {fmt_ms(a.p95)}　P99 < {fmt_ms(a.p99)}　錯誤率 < {a.err} %\n")

    # ── 逐交易 ──
    el, by, fail = defaultdict(list), defaultdict(list), Counter()
    for r in rows:
        k = r["label"]
        el[k].append(int(r["elapsed"]))
        by[k].append(int(r.get("bytes") or 0))
        if r.get("success") != "true":
            fail[k] += 1

    print("=" * 96)
    print(f"{'交易':<38}{'樣本':>7}{'失敗':>6}{'P50':>9}{'P95':>9}{'P99':>9}"
          f"{'payload':>11}  判定")
    print("-" * 96)
    ng = []
    for k in sorted(el):
        v = el[k]
        p50, p95, p99 = pct(v, 50), pct(v, 95), pct(v, 99)
        er = 100 * fail[k] / len(v)
        bad = []
        if p95 >= a.p95:
            bad.append("P95")
        if p99 >= a.p99:
            bad.append("P99")
        if er >= a.err:
            bad.append("錯誤率")
        if bad:
            ng.append((k, p95, p99, er, bad))
        med_b = sorted(by[k])[len(by[k]) // 2]
        print(f"{k[:36]:<38}{len(v):>7,}{fail[k]:>6}{fmt_ms(p50):>9}{fmt_ms(p95):>9}"
              f"{fmt_ms(p99):>9}{fmt_b(med_b):>11}  "
              f"{'★超標 ' + '/'.join(bad) if bad else '通過'}")

    allel = [int(r["elapsed"]) for r in rows]
    nf = sum(fail.values())
    print("-" * 96)
    print(f"{'全體':<38}{len(rows):>7,}{nf:>6}{fmt_ms(pct(allel,50)):>9}"
          f"{fmt_ms(pct(allel,95)):>9}{fmt_ms(pct(allel,99)):>9}"
          f"{'':>11}  錯誤率 {100*nf/len(rows):.2f} %")
    print(f"\n判定：{len(el) - len(ng)}／{len(el)} 支交易達標"
          + (f"　未達標：{', '.join(k for k, *_ in ng)}" if ng else "　全數通過"))

    # ── 慢樣本的時間分佈：穩態劣化 vs 瞬時事件 ──
    slow = Counter(int(r["_min"]) for r in rows if int(r["elapsed"]) > a.slow)
    if slow:
        tot = sum(slow.values())
        peak = max(slow.values())
        print("\n" + "=" * 96)
        print(f"逾 {fmt_ms(a.slow)} 樣本的分鐘分佈（合計 {tot:,} 筆，占 {100*tot/len(rows):.2f} %）")
        print("-" * 96)
        for m in sorted(slow):
            print(f"  第 {m:>3} 分　{slow[m]:>6,} 筆  {'█' * min(int(slow[m] / peak * 50), 50)}")
        # 集中度：最大一分鐘占了多少
        conc = 100 * peak / tot
        span_min = max(1, len(slow))
        print(f"\n  集中度：最忙的一分鐘占 {conc:.0f} %，分佈於 {span_min} 個分鐘")
        if conc >= 50:
            print("  → 【推論】偏向**瞬時事件**（如資料庫週期作業、GC）；"
                  "該時段的百分位不宜用於容量判定")
        else:
            print("  → 【推論】偏向**穩態劣化**（負載造成）；可用於容量判定")

    # ── 失敗歸因三分類 ──
    if nf:
        print("\n" + "=" * 96)
        print("失敗歸因（三類要分開看，混成一個錯誤率會指向錯的方向）")
        print("-" * 96)
        kinds = Counter()
        script_urls = Counter()
        for r in rows:
            if r.get("success") == "true":
                continue
            rc = r.get("responseCode") or ""
            fm = r.get("failureMessage") or ""
            if "URISyntax" in rc or "URISyntax" in fm:
                kinds["【腳本】URL 含未展開的 ${變數}"] += 1
                script_urls[(r["label"], (r.get("URL") or "")[:120])] += 1
            elif rc.startswith("Non"):
                kinds[f"【發起端/網路】{rc.split(':')[-1].strip().split('.')[-1][:40]}"] += 1
            elif rc.startswith("5"):
                kinds[f"【伺服器】HTTP {rc}"] += 1
            elif fm:
                kinds[f"【內容】斷言失敗：{fm[:56]}"] += 1
            else:
                kinds[f"【其他】HTTP {rc}"] += 1
        for k, n in kinds.most_common():
            print(f"  {n:>6,} 筆　{k}")
        if script_urls:
            print("\n  未展開變數的實際 URL（前 3 種）—— 通常是前一支請求失敗導致抽取不到：")
            for (lab, u), n in script_urls.most_common(3):
                print(f"    {n:>5} 筆　{lab[:34]}")
                print(f"          {u}")
    return 1 if ng else 0


if __name__ == "__main__":
    raise SystemExit(main())
