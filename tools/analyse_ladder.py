# -*- coding: utf-8 -*-
r"""階梯加壓分析 —— 找拐點，並檢查每一階的數據是否可用。

比手算多做三件事：
  1. **拐點判定**：第一個超出門檻的階，就是容量上限所在
  2. **單調性檢查**：後面的階若比前面「更快」，該階必有瞬時事件混入 —— 實測遇過
     75 VU 量到 P95 5.1 s 而 100 VU 只有 1.8 s，兩階都不可採用
  3. **末階逐交易**：容量判定要看的是頂點那一階的逐支表現，不是全期間平均

⚠ 階段參數必須從命令列傳入，不要寫死。實測踩過：階梯設計由 5/10/25/50/100
  改成 25/40/55/75/100 之後，分析腳本仍用舊對照表，把 75 VU 標成 50 VU。

用法：
    python analyse_ladder.py <jtl> --step-sec 300 --vus 25,40,55,75,100
    python analyse_ladder.py <jtl> --step-sec 180 --vus 10,25,40,60,100 --p95 1500 --p99 3000
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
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
    return f"{ms / 1000:.1f} s" if ms >= 1000 else f"{ms} ms"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("jtl")
    ap.add_argument("--step-sec", type=int, required=True, help="每階時長（秒）")
    ap.add_argument("--vus", required=True,
                    help="各階的累計 VU，逗號分隔，例：25,40,55,75,100")
    ap.add_argument("--p95", type=int, default=1500)
    ap.add_argument("--p99", type=int, default=3000)
    ap.add_argument("--slow", type=int, default=3000)
    a = ap.parse_args()

    p = Path(a.jtl)
    if p.is_dir():
        p = p / "result.jtl"
    if not p.exists():
        print(f"[X] 找不到 {p}", file=sys.stderr)
        return 2
    vus = [int(x) for x in a.vus.split(",")]

    rows = []
    with p.open(encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            if not r.get("timeStamp") or not r.get("elapsed") or not r.get("label"):
                continue
            if is_controller(r):
                continue
            rows.append(r)
    if not rows:
        print("[X] 無有效樣本", file=sys.stderr)
        return 2

    t0 = min(int(r["timeStamp"]) for r in rows)
    for r in rows:
        sec = (int(r["timeStamp"]) - t0) / 1000
        r["_step"] = min(int(sec // a.step_sec), len(vus) - 1)
        r["_min"] = sec / 60

    span = max(r["_min"] for r in rows)
    expect = a.step_sec * len(vus) / 60
    print(f"樣本 {len(rows):,} 筆　跨度 {span:.1f} 分（依設定應為 {expect:.0f} 分）"
          f"　階數 {len(vus)}　每階 {a.step_sec} 秒")
    if abs(span - expect) > expect * 0.15:
        print("  ⚠ 實際跨度與設定差異超過 15 % —— 確認 --step-sec 與 --vus 是否與 jmx 一致，"
              "否則階段切分會錯位")
    print(f"門檻：P95 < {fmt_ms(a.p95)}　P99 < {fmt_ms(a.p99)}\n")

    # ── 逐階總覽 ──
    print("=" * 92)
    print(f"{'階':>4}{'累計VU':>8}{'樣本':>9}{'req/s':>8}{'P50':>8}{'P95':>9}{'P99':>9}"
          f"{'max':>9}{'逾門檻':>8}{'失敗':>7}  判定")
    print("-" * 92)
    stats = []
    for i, vu in enumerate(vus):
        v = [r for r in rows if r["_step"] == i]
        if not v:
            print(f"{i+1:>4}{vu:>8}{'—':>9}")
            stats.append(None)
            continue
        el = [int(r["elapsed"]) for r in v]
        nf = sum(1 for r in v if r.get("success") != "true")
        p95, p99 = pct(el, 95), pct(el, 99)
        slow = sum(1 for x in el if x > a.slow)
        bad = []
        if p95 >= a.p95:
            bad.append("P95")
        if p99 >= a.p99:
            bad.append("P99")
        stats.append({"vu": vu, "p95": p95, "p99": p99, "n": len(v),
                      "slow": slow, "fail": nf, "bad": bad,
                      "mins": sorted({int(r["_min"]) for r in v})})
        print(f"{i+1:>4}{vu:>8}{len(v):>9,}{len(v)/a.step_sec:>8.1f}{fmt_ms(pct(el,50)):>8}"
              f"{fmt_ms(p95):>9}{fmt_ms(p99):>9}{fmt_ms(max(el)):>9}{slow:>8,}{nf:>7,}  "
              f"{'★超標 ' + '/'.join(bad) if bad else '通過'}")

    ok = [s for s in stats if s]

    # ── 單調性檢查（放在拐點判定之前：非單調的階不該用來定拐點）──
    print("\n" + "=" * 92)
    print("單調性檢查　（併發升高而延遲反而下降 ⇒ 該階混入瞬時事件，數據不可採用）")
    print("-" * 92)
    anomaly = []
    for prev, cur in zip(ok, ok[1:]):
        # 非單調要同時看 P95 與 P99 —— 實測有一輪的異常只表現在 P99
        #（75 VU 的 P99 為 5.2 s，100 VU 只有 1.5 s），只檢查 P95 會整個漏掉。
        # 判準：低併發階「已超標」，且其百分位比高併發階差 30 % 以上。
        inv = []
        if prev["p95"] > cur["p95"] * 1.3:
            inv.append(("P95", prev["p95"], cur["p95"]))
        if prev["p99"] > cur["p99"] * 1.3:
            inv.append(("P99", prev["p99"], cur["p99"]))
        if inv and prev["bad"]:
            anomaly.append(prev)
            for tag, pv, cv in inv:
                print(f"  ★ {prev['vu']} VU 的 {tag}（{fmt_ms(pv)}）比 "
                      f"{cur['vu']} VU（{fmt_ms(cv)}）還差 —— 非單調")
    if anomaly:
        print("\n  處理方式：查該階逾門檻樣本的分鐘分佈。若集中在少數幾分鐘，"
              "屬瞬時事件（資料庫週期作業／GC），\n"
              "  該階作廢重跑；不要拿它做容量判定，也不要據此說「負載越高反而越快」。")
        for s in anomaly:
            print(f"    {s['vu']} VU 涵蓋第 {s['mins'][0]}～{s['mins'][-1]} 分，"
                  f"逾門檻 {s['slow']:,} 筆 → 用 jtl_summary.py --since {s['mins'][0]} "
                  f"--until {s['mins'][-1] + 1} 看分佈")
    else:
        print("  各階單調（延遲隨併發遞增），無瞬時事件跡象")

    # ── 拐點 ──
    print("\n" + "=" * 92)
    print("拐點判定")
    print("-" * 92)
    knee = next((s for s in ok if s["bad"] and s not in anomaly), None)
    last_ok = None
    for s in ok:
        if s["bad"] and s not in anomaly:
            break
        if s not in anomaly:
            last_ok = s
    if knee:
        print(f"  拐點在 **{knee['vu']} VU**（超出：{'/'.join(knee['bad'])}）")
        if last_ok:
            print(f"  安全容量 **{last_ok['vu']} VU**（該階 P95 {fmt_ms(last_ok['p95'])}、"
                  f"P99 {fmt_ms(last_ok['p99'])}、失敗 {last_ok['fail']:,} 筆）")
        if knee is ok[0]:
            print("  ⚠ 最低階就出現拐點 —— 這種情況應**中止**階梯而非跑完："
                  "繼續加壓只會得到已知的「更慢」，還會耗掉一次性測試資料")
    elif anomaly:
        print(f"  排除 {len(anomaly)} 個非單調階（{'、'.join(str(s['vu']) + ' VU' for s in anomaly)}）"
              f"後，其餘各階均達標。")
        print("  ⚠ **不可據此宣告容量上限** —— 被排除的階正好在中段，"
              "它究竟是瞬時事件還是真的拐點尚未釐清。\n"
              "     處理方式：重跑該階（拉長單階時長），或取得伺服器端同時段的統計來對照。")
    else:
        print(f"  全部 {len(ok)} 階均達標，未觸及拐點 —— 容量上限高於 {ok[-1]['vu']} VU，"
              "可再往上加壓")
    print("  ※ 修復後跑相同階梯，比較拐點推移多少 —— **拐點位移才是修復效果的證據**，"
          "單一數字的改善可能只是環境波動")

    # ── 末階逐交易（容量判定的依據）──
    top = ok[-1]
    print("\n" + "=" * 92)
    print(f"末階（{top['vu']} VU）逐交易 —— 容量判定看這張表")
    print("-" * 92)
    print(f"{'交易':<40}{'樣本':>8}{'P95':>10}{'P99':>10}  判定")
    agg = defaultdict(list)
    ffail = defaultdict(int)
    for r in rows:
        if r["_step"] == len(vus) - 1:
            agg[r["label"]].append(int(r["elapsed"]))
            if r.get("success") != "true":
                ffail[r["label"]] += 1
    for k in sorted(agg):
        v = agg[k]
        if len(v) < 20:            # 樣本太少的百分位沒有意義
            continue
        p95, p99 = pct(v, 95), pct(v, 99)
        bad = [x for x, c in (("P95", p95 >= a.p95), ("P99", p99 >= a.p99)) if c]
        print(f"{k[:38]:<40}{len(v):>8,}{fmt_ms(p95):>10}{fmt_ms(p99):>10}  "
              f"{'★超標 ' + '/'.join(bad) if bad else '通過'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
