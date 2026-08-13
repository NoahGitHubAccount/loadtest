# -*- coding: utf-8 -*-
r"""測試端健康檢查 —— 判斷某輪壓測的數據是否被「發起端」自己拖累。

為什麼需要：壓測是用一台電腦去打伺服器，併發拉高時**發起端可能先撐不住**
（執行緒、socket、暫時埠、CPU、記憶體）。這時圖表上的劣化其實是自己造成的，
把它當成伺服器的容量上限就會做出錯誤結論。

實測案例：某輪 960 VU 產生 6,246 筆連線層例外、數據作廢；
而它的頻寬尖峰只有 15.3 Mbps —— 遠未觸及頻寬上限，是執行緒／socket 層面崩潰。

判斷依據是 jtl 裡三個時間欄位的關係（**Connect ⊆ Latency ⊆ elapsed**）：

    Connect            建立 TCP／TLS 連線的時間
    Latency            從送出請求到收到**第一個位元組**（＝伺服器思考時間）
    elapsed            整筆請求總耗時
    elapsed − Latency  下載回應內容的時間（＝頻寬／解析成本）

用法：
    python check_client_health.py <jtl 檔或含 result.jtl 的目錄>
    python check_client_health.py <目錄> --all          # 目錄下每個子目錄各檢一輪

門檻可用旗標覆寫，預設值來自實測校準（見各常數註解）。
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

#: 門檻取自實測：作廢那輪的連線層例外率為 20.2 %，正常輪次為 0～0.2 %。
CONN_ERR_FAIL, CONN_ERR_WARN = 1.0, 0.05      # 連線層例外佔比 %
CONNECT_SLOW_MS = 5000                        # 「異常慢的連線建立」門檻
DL_FAIL, DL_WARN = 60, 30                     # 下載時間佔 elapsed 的中位百分比
DRIFT_FAIL, DRIFT_WARN = 3.0, 1.5             # 最輕交易「末段/首段」P50 倍數

#: JMeter 的 Transaction Controller 會產生合成樣本，其 responseMessage 帶此字串。
#: 混入會重複計數（一筆交易被算兩次），故一律排除。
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



def q(a: list[int], p: float) -> int:
    a = sorted(a)
    return a[min(len(a) - 1, int(len(a) * p))] if a else 0


def load(jtl: Path) -> list[dict]:
    rows = []
    with jtl.open(encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            # jtl 末行常因強制中止或產報告競態而缺欄位，DictReader 會給 None → 跳過
            if not r.get("timeStamp") or not r.get("elapsed") or not r.get("label"):
                continue
            if is_controller(r):
                continue
            try:
                rows.append({"ts": int(r["timeStamp"]), "el": int(r["elapsed"]),
                             "la": int(r.get("Latency") or 0), "co": int(r.get("Connect") or 0),
                             "by": int(r.get("bytes") or 0), "lb": r["label"],
                             "code": r.get("responseCode") or "",
                             "ok": r.get("success") == "true",
                             "vu": int(r.get("allThreads") or 0)})
            except (KeyError, ValueError, TypeError):
                continue
    return rows


def check(target: Path) -> int:
    jtl = target if target.is_file() else target / "result.jtl"
    if not jtl.exists():
        print(f"[略過] {target.name}：找不到 {jtl.name}")
        return 0
    rows = load(jtl)
    if not rows:
        print(f"[略過] {target.name}：無有效樣本")
        return 0

    t0, t1 = min(r["ts"] for r in rows), max(r["ts"] for r in rows)
    dur = max((t1 - t0) / 1000, 1)
    findings: list[tuple[str, str, str]] = []       # (等級, 訊號, 說明)
    small = len(rows) < 100        # 樣本太少時比例不可靠，只提示不判定

    # ── 訊號 1：連線層例外 —— 但**必須先分類**。
    # `Non HTTP response code:` 底下混了三種完全不同的成因，混算會誤判：
    #   socket/連線類  → 真的是發起端資源或網路（本訊號要抓的）
    #   URISyntax 類   → 腳本變數沒取到值，URL 帶著未展開的 ${...}（腳本 bug，非資源問題）
    #   其他           → 個別列出
    # 實測：某輪 73 筆全是 URISyntaxException，若歸給「socket 耗盡」
    # 會把一個腳本瑕疵誤判成測試機不夠力。
    exc = [r["code"].split(":")[-1].strip().split(".")[-1]
           for r in rows if r["code"].startswith("Non")]
    client_kw = ("Socket", "Connect", "Bind", "NoHttpResponse", "ConnectionClosed",
                 "SSLHandshake", "SSLException", "UnknownHost", "IOException", "Reset")
    script_kw = ("URISyntax", "IllegalArgument", "MalformedURL")
    n_client = sum(1 for e in exc if any(k in e for k in client_kw))
    n_script = sum(1 for e in exc if any(k in e for k in script_kw))
    n_other = len(exc) - n_client - n_script
    pc = 100 * n_client / len(rows)
    lv = "INFO" if (small and n_client) else (
        "FAIL" if pc >= CONN_ERR_FAIL else ("WARN" if pc > CONN_ERR_WARN else "OK"))
    findings.append((lv, "連線層例外（socket 類）", f"{n_client:,} 筆（{pc:.2f} %）"
                     + ("　← 發起端 socket／執行緒／暫時埠耗盡" if lv in ("FAIL", "WARN") else "")
                     + ("　樣本不足 100 筆，僅供參考" if small and n_client else "")))
    if n_script or n_other:
        findings.append(("OK", "└ 非資源類例外",
                         f"腳本變數未展開 {n_script:,} 筆／其他 {n_other:,} 筆"
                         "　（屬腳本或伺服器問題，不計入測試端健康）"))

    # ── 訊號 2：Connect —— **不能看絕對值**。跨網際網路做一次 TLS 握手本來就要
    # 100～400 ms，8 VU 的 P95 落在 383 ms 只是「這批樣本剛好含握手」，
    # 不是連線池耗盡（誤判過）。要看的是兩件事：
    #   (a) 多高比例的請求需要重新建連線 → keepalive 是否被有效複用
    #   (b) 有沒有「異常慢的連線建立」（≥ 5 s）→ 連線根本建不起來，才是資源問題
    co = [r["co"] for r in rows]
    nz = [c for c in co if c > 0]
    nz_ratio = 100 * len(nz) / len(co)
    slow = sum(1 for c in co if c >= CONNECT_SLOW_MS)
    slow_pc = 100 * slow / len(co)
    lv = "FAIL" if slow_pc >= 1 else ("WARN" if (slow or nz_ratio > 30) else "OK")
    if small and lv == "FAIL":
        lv = "INFO"
    findings.append((lv, "Connect 建立連線",
                     f"需重連 {nz_ratio:.1f} %（其中 P95 {q(nz, .95) if nz else 0:,} ms）"
                     f"／異常慢 ≥{CONNECT_SLOW_MS // 1000} s：{slow:,} 筆"
                     + ("　← 連線建立受阻，發起端或網路資源不足"
                        if lv in ("FAIL", "WARN", "INFO") else "　keepalive 複用正常")))

    # ── 訊號 3：下載時間佔比 —— 偏高代表頻寬或發起端解析成本，而非伺服器慢
    okr = [r for r in rows if r["ok"] and r["el"] > 0]
    if okr:
        el50, la50 = q([r["el"] for r in okr], .5), q([r["la"] for r in okr], .5)
        dl50 = max(el50 - la50, 0)
        share = 100 * dl50 / el50 if el50 else 0
        lv = "FAIL" if share >= DL_FAIL else ("WARN" if share > DL_WARN else "OK")
        findings.append((lv, "下載時間佔比",
                         f"中位 {share:.1f} %（下載 {dl50:,} ms／總 {el50:,} ms）"
                         + ("　← 頻寬或解析成本主導" if lv != "OK" else "　時間主要花在伺服器")))

    # ── 訊號 4：最輕交易的漂移 —— 發起端若在劣化，連最輕的請求也會一起變慢
    med = {lb: q([r["el"] for r in rows if r["lb"] == lb and r["ok"]], .5)
           for lb in {r["lb"] for r in rows}}
    med = {k: v for k, v in med.items() if v > 0}
    if med:
        light = min(med, key=med.get)
        seg = defaultdict(list)
        for r in rows:
            if r["lb"] == light and r["ok"]:
                seg[int((r["ts"] - t0) / (dur * 1000 / 4))].append(r["el"])
        head, tail = seg.get(0, []), seg.get(3, [])
        # 併發若在期間內明顯上升（階梯測試），最輕交易變慢是**負載本身造成**，
        # 這個訊號不適用 —— 否則每一輪階梯測試都會被誤判為「發起端劣化」（誤判過兩輪）。
        vu_head = q([r["vu"] for r in rows if (r["ts"] - t0) < dur * 250], .5)
        vu_tail = q([r["vu"] for r in rows if (r["ts"] - t0) >= dur * 750], .5)
        rising = vu_tail > vu_head * 1.2
        if head and tail and not rising:
            h, t = q(head, .5), q(tail, .5)
            ratio = t / max(h, 1)
            # 漂移本身不足以指向發起端 —— **伺服器飽和時所有交易也會一起變慢**。
            # 要看漂移落在哪一段：Latency（等伺服器）主導＝伺服器端；
            # Connect／下載主導＝發起端或網路。實測有一輪因某支 90 % 卡在 30 s 逾時，
            # 最輕交易連帶變慢，一開始被誤判為發起端問題。
            seg_la = defaultdict(list)
            for r in rows:
                if r["lb"] == light and r["ok"]:
                    seg_la[int((r["ts"] - t0) / (dur * 1000 / 4))].append(r["la"])
            d_el = t - h
            d_la = q(seg_la.get(3, []), .5) - q(seg_la.get(0, []), .5)
            server_led = d_el > 0 and d_la >= 0.8 * d_el
            if ratio <= DRIFT_WARN or small:
                lv, note = ("INFO" if small else "OK"), "　發起端穩定"
            elif server_led:
                lv = "OK"
                note = (f"　← 漂移中 {100 * d_la / max(d_el, 1):.0f} % 來自 Latency"
                        "（等伺服器），屬伺服器飽和")
            else:
                lv = "FAIL" if ratio >= DRIFT_FAIL else "WARN"
                note = "　← 漂移不在 Latency，指向發起端或網路"
            findings.append((lv, f"最輕交易漂移（{light[:20]}）",
                             f"首段 {h:,} ms → 末段 {t:,} ms（{ratio:.1f} 倍）" + note))
        elif rising:
            findings.append(("OK", "最輕交易漂移",
                             f"不適用：併發由 {vu_head} 升至 {vu_tail} VU（階梯測試），"
                             "最輕交易變慢屬負載造成"))

    # ── 訊號 5：頻寬 —— 供參考。實測正常輪次尖峰僅 5～15 Mbps，離上限很遠
    per = defaultdict(int)
    for r in rows:
        per[r["ts"] // 1000] += r["by"]
    tot = sum(r["by"] for r in rows)
    findings.append(("OK", "頻寬",
                     f"平均 {tot * 8 / dur / 1e6:.1f} Mbps／"
                     f"尖峰 {max(per.values()) * 8 / 1e6:.1f} Mbps"))

    worst = "FAIL" if any(f[0] == "FAIL" for f in findings) else (
        "WARN" if any(f[0] == "WARN" for f in findings) else "OK")
    if small:
        worst = "WARN" if worst == "FAIL" else worst      # 樣本不足不下「不可信」的重判
    print(f"=== {target.name}")
    print(f"    期程 {dur / 60:.1f} 分　峰值 {max(r['vu'] for r in rows)} VU　"
          f"請求 {len(rows):,} 筆")
    for lv, name, detail in findings:
        print(f"    [{lv:<4}] {name:<24}{detail}")
    verdict = {"OK": "數據有效 —— 劣化來自伺服器端",
               "WARN": "數據可用但需註明 —— 發起端有輕微影響",
               "FAIL": "數據不可信 —— 發起端自身成為瓶頸，勿據此判斷伺服器容量"}[worst]
    print(f"    → {verdict}\n")
    return 1 if worst == "FAIL" else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("target", help="jtl 檔，或含 result.jtl 的執行目錄")
    ap.add_argument("--all", action="store_true",
                    help="把 target 視為母目錄，逐一檢查其下每個子目錄")
    a = ap.parse_args()
    p = Path(a.target)
    if not p.exists():
        print(f"[X] 找不到 {p}", file=sys.stderr)
        return 2
    if a.all:
        bad = 0
        for d in sorted(x for x in p.iterdir() if x.is_dir() and not x.name.startswith("_")):
            bad += check(d)
        return 1 if bad else 0
    return check(p)


if __name__ == "__main__":
    raise SystemExit(main())
