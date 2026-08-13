# jmeter-loadtest

用 JMeter 做 API 壓測的流程工具包：**壓測前準備 → 執行紀律 → 壓測後判讀**。

內容全部來自真實專案的實測與踩坑，不是教科書轉述。每一條「不要這樣做」，
都附上當時量到的數字與造成的後果。

它同時是兩種東西：

- **Claude Code skill** —— 放在 `~/.claude/skills/jmeter-loadtest/` 就能被 Claude Code 使用
- **獨立框架** —— 三份手冊可直接讀，四支工具只依賴 Python 標準庫，不需要 JMeter GUI

## 為什麼需要這個

壓測最貴的成本不是執行時間，是**得到錯誤結論後去修錯的地方**。

實際發生過的四類誤判，當時全部沒有紅燈：

| 誤判 | 實際原因 | 後果 |
|---|---|---|
| 「系統在 25 VU 就崩潰」 | 測試帳號累積了 1,299 筆歷史資料（真實使用者是 3 筆） | 三輪結論作廢 |
| 「100 VU 只有 1 支端點超標」 | 每階只施壓 3 分鐘，系統未進入穩態 | 容量被高估 2.4 倍 |
| 「這支端點負載很重」 | 變數抽取失敗落到預設值 `0`，查詢變成查全表 | 負載高估 25 倍 |
| 「100 VU 下負載正常」 | 思考時間放在 Thread Group 層，延遲了每一支請求 | 實際負載不到預期的 1/10 |

這份工具包的目的就是讓這四類問題在**跑之前**或**解讀之前**被抓出來。

## 環境需求

分兩部分：**跑壓測需要 Java 與 JMeter**（非 Python），**分析工具只需要 Python**。

| 元件 | 版本 | 必要性 | 用途 |
|---|---|---|---|
| Java (JRE/JDK) | 8 以上 | 跑壓測時必要 | JMeter 是 Java 程式，沒有它無法執行 |
| Apache JMeter | 5.6.3（建議） | 跑壓測時必要 | 產生負載與 `.jtl` |
| Python | 3.9 以上 | 分析時必要 | `tools/` 四支工具 |
| 第三方 Python 套件 | 無 | — | 四支工具只用標準庫，`requirements.txt` 是空的 |

驗證環境（實際輸出過的版本：Python 3.12.10、OpenJDK 1.8.0_482 Temurin、JMeter 5.6.3）：

```bash
java -version          # 要有輸出，否則 JMeter 起不來
python --version        # 3.9+
```

### 安裝 JMeter

JMeter 是**免安裝**的，解壓縮即可用，不需要管理員權限。

```bash
# 1) Java（若 java -version 沒有輸出才需要）
#    Windows：winget install EclipseAdoptium.Temurin.17.JRE
#    macOS  ：brew install temurin
#    Linux  ：sudo apt install default-jre

# 2) JMeter：下載 binary 壓縮檔並解開
#    https://jmeter.apache.org/download_jmeter.cgi  →  apache-jmeter-5.6.3.zip
#    解到一個「路徑不含空白與中文」的位置，例如 C:\Tools\apache-jmeter-5.6.3

# 3) 驗證
"C:\Tools\apache-jmeter-5.6.3\bin\jmeter.bat" --version      # Windows
~/apache-jmeter-5.6.3/bin/jmeter --version                    # macOS / Linux
```

⚠ **解壓路徑不要含空白或中文** —— JMeter 的啟動腳本對含空白的路徑處理不佳，
症狀是啟動時報找不到類別，很難聯想到路徑問題。

⚠ **正式跑一律用非 GUI 模式**（`-n`）。GUI 模式本身就會成為瓶頸，
用它跑出來的數字不能當結論。GUI 只用來編輯 jmx 或除錯。

### JMeter 版本為什麼建議 5.6.3

`tools/` 讀的是 jtl 的欄位名（`elapsed`、`Latency`、`Connect`、`bytes`、`allThreads`、
`URL`、`responseMessage`）。這些欄位在 5.x 系列穩定，故 5.4～5.6 應該都可用，
但只在 **5.6.3** 實測過。若換版本後工具解析不到欄位，先檢查
`jmeter.save.saveservice.*` 設定是否把某些欄位關掉了 —— 特別是 `url` 與 `latency`，
關掉它們會讓「數據有效性」的判斷失去依據。

### 分析工具的安裝

沒有安裝步驟，`git clone` 之後直接執行。

```bash
git clone https://github.com/NoahGitHubAccount/loadtest.git
cd loadtest
pip install -r requirements.txt      # 空依賴，可略過
python tools/jtl_summary.py --help
```

## 目錄

```
docs/
  00_壓測前準備_三頁速讀.md   ★ 先讀這份：一頁一主題（腳本擬定／模型預估／筆電準備）
  00_壓測前準備_三頁速讀.docx   同上的 Word 版，可直接列印給人看
  01_壓測前準備.md    查閱型詳版：訂門檻、腳本擬定、模型預估、資料準備、筆電準備、執行紀律
  02_壓測後判讀.md    JMeter HTML 報告怎麼看：哪一頁、哪張圖、形狀代表什麼
  03_踩坑清單.md      30 條實測教訓，按「會造成什麼後果」分類
tools/
  jmx_lint.py            跑之前體檢腳本，抓出會讓數據失真的設定
  check_client_health.py  跑完先驗數據有效性：發起端是不是自己成了瓶頸
  jtl_summary.py         逐交易 P50/P95/P99、達標判定、失敗三分類、慢樣本時間分佈
  analyse_ladder.py      階梯拐點、單調性檢查、末階逐交易
SKILL.md                Claude Code skill 入口
requirements.txt        空依賴（四支工具只用標準庫）；真正的需求是 Java 與 JMeter
```

**兩份前準備文件的差別**：`00_` 是給人讀的三頁速讀，一次讀完就能開工；
`01_` 是查閱型詳版，遇到具體問題時翻它（例如「思考時間到底該掛哪裡」
「一次性資料要準備幾份」）。內容不衝突，`00_` 是 `01_` 的濃縮。

## 快速上手

四支工具都只依賴 Python 標準庫（3.9+），輸入是 JMeter 的 `.jtl` 或 `.jmx`。

```bash
# ① 跑之前：體檢腳本
python tools/jmx_lint.py plan.jmx

# ② 跑（非 GUI 模式，屬性用 -J 覆寫）
jmeter -n -t plan.jmx -JVU=30 -JDURATION=600 -l run/result.jtl -e -o run/report

# ③ 跑完先驗有效性 —— 這一步不能跳
python tools/check_client_health.py run/

# ④ 看逐交易達標判定
python tools/jtl_summary.py run/result.jtl --p95 1500 --p99 3000

# ⑤ 階梯測試看拐點
python tools/analyse_ladder.py run/result.jtl --step-sec 300 --vus 25,40,55,75,100
```

### 工具實際輸出的樣子

`analyse_ladder.py` 會直接告訴你安全容量在哪，並在數據不可用時擋下來：

```
   階    累計VU       樣本   req/s     P50      P95      P99      max     逾門檻     失敗  判定
   1      25    9,938    33.1   56 ms   246 ms   367 ms    1.8 s       0      0  通過
   4      75   27,790    92.6   82 ms   521 ms   880 ms    2.0 s       0      0  通過
   5     100   32,000   106.7   78 ms   878 ms    4.3 s   19.9 s     488      0  ★超標 P99

拐點判定
  拐點在 **100 VU**（超出：P99）
  安全容量 **75 VU**（該階 P95 521 ms、P99 880 ms、失敗 0 筆）
```

換一輪有問題的數據，它會攔住你：

```
單調性檢查
  ★ 75 VU 的 P99（5.2 s）比 100 VU（1.5 s）還差 —— 非單調
    75 VU 涵蓋第 9～11 分，逾門檻 303 筆 → 用 jtl_summary.py --since 9 --until 12 看分佈

拐點判定
  排除 1 個非單調階（75 VU）後，其餘各階均達標。
  ⚠ **不可據此宣告容量上限** —— 被排除的階正好在中段，
     它究竟是瞬時事件還是真的拐點尚未釐清。
```

## 三個核心觀念

**1. 先驗有效性，再談效能。**
一個沒經過有效性驗證的 P95，比沒有數字更危險 —— 它會讓人去修錯的地方。
`check_client_health.py` 用 jtl 裡 `Connect ⊆ Latency ⊆ elapsed` 的包含關係，
判斷劣化是來自伺服器還是你的筆電。

**2. 拐點比單一數字有意義。**
「P95 是 800 ms」無法回答「還能再撐多少人」。階梯加壓找到拐點，
才知道安全容量與餘裕。修復效果也要用**拐點位移**證明 —— 單一數字的改善可能只是環境波動。

**3. 結論要標明證據等級。**
【事實】直接觀察到且可重放（附來源與取得時間）／
【推論】由事實推導但未直接觀察（要能說出哪個前提不成立就會翻盤）／
【臆測】沒有事實支撐（可指引下一步，但不可作為結論）。

把推論當事實回報，會讓開發去改正常的功能。

## 授權

MIT
