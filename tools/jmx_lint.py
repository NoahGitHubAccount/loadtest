# -*- coding: utf-8 -*-
r"""jmx 體檢 —— 在跑之前抓出「會讓數據失真但斷言仍全綠」的設定。

為什麼需要：壓測腳本的缺陷不會讓測試失敗，只會讓數字錯。
本工具檢查的每一項都是實測踩過、且**當時沒有任何紅燈**的問題。

檢查項（★＝曾造成整輪數據作廢）：
  ★ 1  Thread Group 層的 timer         → 延遲群組內每一支請求，負載可能只有預期的 1/10
  ★ 2  抽取器的危險預設值               → 抽取失敗會偽裝成有效負載（曾致負載高估 25 倍）
    3  match_numbers=-1 併用預設值      → 該設定下預設值不生效
    4  ConstantThroughputTimer 的模式    → 預設是 per-thread，N 個 VU 會變 N 倍吞吐
    5  缺 User-Agent 標頭              → 可能被 WAF 以 403 裸 HTML 擋掉
    6  sampler 名稱與參數化路徑不一致     → 報告顯示的端點不是實際打的端點
    7  斷言層數不足                     → 只驗狀態碼會把「HTTP 200 但業務失敗」算成成功
    8  重量級監聽器留在計畫裡             → 發起端自己成為瓶頸
    9  CSV 用絕對路徑                   → 換機器就壞

用法：
    python jmx_lint.py <jmx 路徑>
    python jmx_lint.py <jmx> --quiet     # 只印問題，不印通過項
"""
from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

TIMERS = ("UniformRandomTimer", "ConstantTimer", "GaussianRandomTimer",
          "PoissonRandomTimer", "ConstantThroughputTimer", "PreciseThroughputTimer",
          "SyncTimer", "BSFTimer", "JSR223Timer")
EXTRACTORS = ("JSONPostProcessor", "RegexExtractor", "BoundaryExtractor",
              "XPath2Extractor")
HEAVY_LISTENERS = ("ViewResultsFullVisualizer", "TableVisualizer", "TreeVisualizer",
                   "ResultSaver", "AssertionVisualizer", "GraphVisualizer",
                   "StatVisualizer", "SummaryReport")
#: 這些預設值被代入 URL 後，後端常視為「有效值」或「無過濾條件」而回全表第一頁
DANGEROUS_DEFAULTS = ("", "0", "1", "null", "NULL", "none")

findings: list[tuple[str, str, str]] = []      # (等級 FAIL/WARN/INFO, 標題, 說明)


def add(level: str, title: str, detail: str) -> None:
    findings.append((level, title, detail))


def sprop(el: ET.Element, name: str) -> str | None:
    for tag in ("stringProp", "boolProp", "intProp", "longProp"):
        n = el.find(f"./{tag}[@name='{name}']")
        if n is not None:
            return (n.text or "").strip()
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("jmx")
    ap.add_argument("--quiet", action="store_true", help="只印問題")
    a = ap.parse_args()
    p = Path(a.jmx)
    if not p.exists():
        print(f"[X] 找不到 {p}", file=sys.stderr)
        return 2
    raw = p.read_text(encoding="utf-8", errors="replace")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        print(f"[X] jmx 不是合法 XML：{e}", file=sys.stderr)
        return 2

    # 建立父節點對照與「元素 → 其後緊跟的 hashTree」對照。
    # jmx 的結構慣例：<元素/> 後面緊跟一個 <hashTree> 裝它的子節點。
    parent = {c: par for par in root.iter() for c in par}
    owner: dict[ET.Element, ET.Element] = {}       # hashTree → 它所屬的元素
    for par in root.iter():
        kids = list(par)
        for i, c in enumerate(kids):
            if c.tag == "hashTree" and i > 0:
                owner[c] = kids[i - 1]

    def container_of(el: ET.Element) -> ET.Element | None:
        """回傳這個元素掛在哪個元素底下（ThreadGroup／Sampler／Controller）。"""
        par = parent.get(el)
        return owner.get(par) if par is not None and par.tag == "hashTree" else None

    samplers = [e for e in root.iter() if e.tag == "HTTPSamplerProxy"]
    groups = [e for e in root.iter() if e.tag in ("ThreadGroup", "SetupThreadGroup",
                                                  "PostThreadGroup")]
    print(f"jmx：{p.name}　Thread Group {len(groups)} 個　HTTP Sampler {len(samplers)} 支\n")

    # ── 1. Thread Group 層的 timer（★ 最嚴重）──
    gl = []
    for el in root.iter():
        if el.tag in TIMERS and el.tag != "ConstantThroughputTimer":
            c = container_of(el)
            if c is not None and c.tag.endswith("ThreadGroup"):
                gl.append((el.get("testname") or el.tag, c.get("testname") or c.tag))
    if gl:
        add("FAIL", "Thread Group 層的 timer",
            f"{len(gl)} 個：" + "；".join(f"「{t}」在群組「{g}」" for t, g in gl[:4])
            + "\n         JMeter 的 timer 作用於同層及子層的**每一支 sampler**，不是每個迭代一次。"
              "\n         實測：8.5 秒的 timer 放群組層，使每個 VU 約 9.5 秒才發出一支請求，"
              "\n         100 VU 的實際負載不到預期的十分之一，而報告上的 VU 數看起來完全正常。"
              "\n         改法：把思考時間掛在「停留之後才發生的那一支 sampler」底下。")
    elif not a.quiet:
        add("OK", "Thread Group 層的 timer", "無 —— 思考時間未套用到全群組")

    # ── 2. 抽取器的危險預設值（★）──
    risky = []
    for el in root.iter():
        if el.tag in EXTRACTORS:
            dv = sprop(el, f"{el.tag}.defaultValues") or sprop(el, "JSONPostProcessor.defaultValues")
            if dv is None:
                for n in el.iter():
                    if n.get("name", "").endswith("defaultValues"):
                        dv = (n.text or "").strip()
                        break
            if dv is not None and dv in DANGEROUS_DEFAULTS:
                risky.append((el.get("testname") or el.tag, dv or "(空)"))
    if risky:
        add("FAIL", "抽取器的預設值會偽裝成有效負載",
            f"{len(risky)} 個：" + "；".join(f"「{n}」預設 `{v}`" for n, v in risky[:4])
            + "\n         抽取失敗時代入這種值，後端可能當成有效值或「無過濾條件」。"
              "\n         實測：某查詢因預設值 `0` 而回全站 15,356 筆的第一頁（68 KB），"
              "\n         負載高估約 25 倍，且大小斷言與狀態碼斷言全部通過。"
              "\n         改法：用 `__NO_XXX__` 這類不可能存在的值，失敗時回 0 筆而被下限斷言擋下。")
    elif not a.quiet:
        add("OK", "抽取器預設值", "皆非危險值")

    # ── 3. match_numbers=-1 併用 defaultValues ──
    bad_match = [el.get("testname") or el.tag for el in root.iter()
                 if el.tag in EXTRACTORS
                 and (sprop(el, f"{el.tag}.match_numbers") == "-1"
                      or sprop(el, "JSONPostProcessor.match_numbers") == "-1")]
    if bad_match:
        add("WARN", "match_numbers=-1 時預設值不生效",
            "、".join(bad_match[:4]) + "　→ 取全部匹配時抽不到就是空，defaultValues 不會套用。"
            "若靠預設值擋錯誤，要改成 1")

    # ── 4. ConstantThroughputTimer 的計算模式 ──
    for el in root.iter():
        if el.tag == "ConstantThroughputTimer":
            mode = sprop(el, "calcMode")
            nm = el.get("testname") or el.tag
            # 0=this thread only、1=all active threads、2=all active threads in current thread group…
            if mode in (None, "0"):
                add("WARN", "ConstantThroughputTimer 是 per-thread 模式",
                    f"「{nm}」calcMode={mode or '未設'}（this thread only）"
                    "　→ N 個 VU 會得到 N 倍吞吐。要全域控制請改 all active threads")
            elif not a.quiet:
                add("OK", "ConstantThroughputTimer", f"「{nm}」calcMode={mode}（全域模式）")

    # ── 5. User-Agent ──
    if not re.search(r"User-Agent", raw, re.I):
        add("WARN", "未設定 User-Agent",
            "無 Header Manager 帶 UA。實測：無 UA 與 Python-urllib 被 WAF 擋成 403 裸 HTML，"
            "\n         症狀看起來像沒有權限。建議在 Test Plan 層加 HeaderManager 帶瀏覽器 UA")
    elif not a.quiet:
        add("OK", "User-Agent", "已設定")

    # ── 6. sampler 名稱與參數化路徑不一致 ──
    liars = []
    for s in samplers:
        name = s.get("testname") or ""
        path = sprop(s, "HTTPSampler.path") or ""
        if "${__P(" in path:
            # 路徑是屬性切換的，名稱若寫死具體端點就會說謊
            m = re.search(r"\$\{__P\(([A-Za-z_]+),", path)
            prop = m.group(1) if m else "?"
            # 名稱裡出現看似端點的片段（含 / 的字串）且未提及該屬性名
            if re.search(r"[A-Za-z]+/[A-Za-z]", name) and prop not in name:
                liars.append((name, prop))
    if liars:
        add("WARN", "sampler 名稱寫死端點，但路徑是參數化的",
            "；".join(f"「{n}」（路徑由 {pr} 決定）" for n, pr in liars[:4])
            + "\n         JMeter HTML 報告只顯示名稱 → 報告上的端點會與實際打的不同。"
              "\n         實測差點把錯的端點寫進交付報告。改法：名稱改為「用途（端點見 屬性名）」。"
              "\n         驗證實際打了什麼，一律看 jtl 的 URL 欄位。")

    # ── 7. 斷言層數 ──
    thin = []
    for s in samplers:
        par = parent.get(s)
        kids = list(par) if par is not None else []
        idx = kids.index(s) if s in kids else -1
        sub = kids[idx + 1] if 0 <= idx + 1 < len(kids) and kids[idx + 1].tag == "hashTree" else None
        tags = [e.tag for e in sub.iter()] if sub is not None else []
        has_code = any("ResponseAssertion" in t for t in tags)
        has_body = any(t in ("JSONPathAssertion", "JSR223Assertion", "XPath2Assertion")
                       for t in tags) or tags.count("ResponseAssertion") > 1
        has_size = any("SizeAssertion" in t for t in tags)
        if sum((has_code, has_body, has_size)) < 2:
            thin.append(s.get("testname") or "?")
    if thin:
        add("WARN", f"斷言層數不足的 sampler（{len(thin)} 支）",
            "、".join(x[:26] for x in thin[:5]) + ("…" if len(thin) > 5 else "")
            + "\n         建議三層都有：①狀態碼 ②內容關鍵欄位／不含 errorCode ③大小下限。"
              "\n         只驗狀態碼會把「HTTP 200 但業務失敗」算成成功（實測常見）。")
    elif not a.quiet:
        add("OK", "斷言層數", "各 sampler 至少兩層")

    # ── 8. 重量級監聽器 ──
    hl = [e.get("testname") or e.tag for e in root.iter()
          if any(h in e.tag or h in (e.get("guiclass") or "") for h in HEAVY_LISTENERS)
          and e.get("enabled", "true") == "true"]
    if hl:
        add("WARN", "重量級監聽器仍啟用",
            "、".join(hl[:4]) + "　→ 會把回應存進記憶體，非 GUI 跑大量請求時發起端會先撐不住。"
            "跑正式輪次前停用")
    elif not a.quiet:
        add("OK", "監聽器", "無重量級監聽器啟用")

    # ── 9. CSV 絕對路徑 ──
    abs_csv = []
    for el in root.iter():
        if el.tag == "CSVDataSet":
            fn = sprop(el, "filename") or ""
            if re.match(r"^([A-Za-z]:[\\/]|/)", fn):
                abs_csv.append(fn)
    if abs_csv:
        add("WARN", "CSVDataSet 用絕對路徑",
            "、".join(abs_csv[:3]) + "　→ 換機器或搬目錄就會壞。改用相對於 jmx 的路徑")
    elif not a.quiet:
        add("OK", "CSVDataSet 路徑", "皆為相對路徑")

    # ── 輸出 ──
    order = {"FAIL": 0, "WARN": 1, "INFO": 2, "OK": 3}
    for lv, title, detail in sorted(findings, key=lambda f: order.get(f[0], 9)):
        mark = {"FAIL": "★FAIL", "WARN": " WARN", "INFO": " INFO", "OK": "   OK"}[lv]
        print(f"[{mark}] {title}")
        print(f"         {detail}\n")
    nf = sum(1 for f in findings if f[0] == "FAIL")
    nw = sum(1 for f in findings if f[0] == "WARN")
    print("=" * 78)
    if nf:
        print(f"{nf} 項嚴重、{nw} 項警告 —— **先修 FAIL 再跑**，否則量到的數字不能用。")
    elif nw:
        print(f"無嚴重問題、{nw} 項警告 —— 可以跑，但警告項會影響數據解讀，建議一併處理。")
    else:
        print("未發現本工具涵蓋的問題。仍請做煙霧測試與負向驗證（故意讓斷言失敗一次）。")
    return 1 if nf else 0


if __name__ == "__main__":
    raise SystemExit(main())
