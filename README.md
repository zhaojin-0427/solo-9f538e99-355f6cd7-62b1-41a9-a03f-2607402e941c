# ColorLab · 双工位 RGB→CMYK 查色台

两个印前工位同时查色：一张 **64 MiB 本地全色表**（2²⁴ 个 RGB 槽 × 4 字节 `[C,M,Y,K]`），
由两个**常驻 Linux 工位进程**各持一条服务路径（A/B）。Flask 提供查色网页：批量输入 RGB、
逐色返回 CMYK；批次可在半途暂停，暂停期间可把读法从「整表读入内存（原读法）」切换为
「4 KiB 分页 pread（省内存读法）」，放行后原批继续；网页可随时切回原读法，**切换/回退全程
PID 不变、合法查色全部成功**。

## 一键启动（Docker Compose，推荐）

```bash
# 数据（64 MiB 色表 + 20 批样例）已在 ./data；缺失时 table-init 服务会自动生成
docker compose up -d --build
# 打开 http://localhost:8080
#   web         Flask 查色页/API  :8080
#   station-a   工位 A 常驻进程    容器内 :8000（宿主 18011 调试）
#   station-b   工位 B 常驻进程    容器内 :8000（宿主 18012 调试）

# 完整自动化实测（挂起→切换→20 批×2 路→放行→回退→PSS/逐色核对）
python3 scripts/acceptance.py --web http://localhost:8080

# Compose 路径下的 strace 核实（镜像内含 strace，已授权 SYS_PTRACE）
bash scripts/strace_compose_verify.sh

docker compose logs -f web station-a station-b
docker compose down
```

## 无 Docker 守护进程的沙箱内原生复现（本仓库实测所用方式）

```bash
bash scripts/setup_host.sh     # 仅在最小 Debian 沙箱需要：本地解压 strace、装 Flask 到 .localpylibs
bash scripts/run_local.sh     # 生成数据 → strace 启动两路常驻进程 → acceptance → strace 分析
node scripts/ui_smoke.mjs      # 可选：jsdom 真实 DOM 驱动页面（需先起栈，见脚本头）
```

`run_local.sh` 以与 Compose 完全相同的进程拓扑运行：Flask `:8080` → 工位 A `:8011` / B `:8012`，
两个工位进程**从启动起就挂在 strace 下**，证据落在 `results/strace-{a,b}.trace.log`，
分析结果在 `results/strace_analysis.json`，验收数据在 `results/acceptance_report.json` 与
`results/pss_series.csv`。

可选回归（需先起栈）：`node scripts/ui_smoke.mjs`（jsdom 真实 DOM 驱动页面）、
`python3 scripts/race_stress.py`（切换读法与并发查询的竞态压测）。

## 数据与样例

- `data/color_table.bin` — 恰好 67,108,864 字节（64 MiB）的裸表；
  偏移 `((r<<16)|(g<<8)|b)*4` 处 4 字节即 CMYK（8-bit，确定性换算，见
  `src/colorlab/common.py:cmyk`）。sha256 记录于 `data/manifest.json`。
- `data/samples/batch_00.json … batch_19.json` — 20 批，每批 4096 色。
  每页分配一个锚点色：第 `p` 个 4 KiB 页的锚点放入第 `p % 20` 批，因此 20 批的并集
  **覆盖全部 16384 个 4 KiB 页**；其余槽位为确定性伪随机色，并在第 0 批混入 8 个标准色。
- `data/samples/suspended_batch.json` — 8192 色「挂起原批」，提交参数 `pause_at=0.5`。
- `data/samples/coverage_plan.json` — 16384 个页→锚点 RGB 的完整计划。

重新生成：`PYTHONPATH=src python3 -m colorlab.tablegen --force`（或 `bash scripts/gen_data.sh`）。

## 两种读法

| | `full` 原读法 | `paged` 省内存读法 |
|---|---|---|
| 启动/切换动作 | 64 次 `pread64` × 1 MiB 把整表读入私有 `bytearray` | 只 `open` 表，不分配表缓冲 |
| 查色系统调用 | 0（内存切片） | 每色 1 次 `pread64` 读其所在 4 KiB 页 |
| 单工位表内存 | ~64 MiB 私有（两路合计 ~128 MiB） | 仅瞬时 4 KiB 页缓冲 + 计数集合 |
| 切换方式 | `Engine.set_mode` 先构建新 reader 再原子替换；进程/PID 不变，旧 reader 立即释放 | 同左 |

## HTTP API（浏览器只与 Flask `:8080` 同源通信）

- `GET /` 查色页；`GET /api/config` 样例清单；`GET /api/samples/<id>` 样例颜色
- `GET /api/stations` 两路健康/PID/模式/PSS/读表计数聚合（含 `web` 自身 PID/PSS）；`GET /api/process` 网页服务自身 PID/PSS
- `POST /api/mode` `{"mode":"full|paged","targets":["A","B"]}`
- `POST /api/batches` `{"targets":["A","B"],"colors":[[r,g,b],...],"pause_at":0.5}`（单批上限 200 000 色）
- `GET /api/jobs/<key>/<jid>`、`POST .../pause|resume`、`DELETE ...`
- **结果取数（20 万色大批次的内存安全流程）**：
  - `GET /api/jobs/<key>/<jid>/results` —— **原结果 API，响应格式不变**
    （`{job_id,name,total,status,rows:[[r,g,b,c,m,y,k],...]}`）；实现改为从紧凑
    `bytearray(total*7)` 分块流式序列化，不再 `Job.rows()` 物化 20 万组 Python 列表。
  - `GET /api/jobs/<key>/<jid>/row?n=<1 起行号>`（另有路径别名 `/rows/<n>`、
    `/results/<n>`，以及 `?row=/line=/index=`）—— 按行号取任一色，返回
    `{row_no,values:[r,g,b,c,m,y,k],rgb,cmyk,...}`；越界/非整数返回 400。
  - `GET /api/jobs/<key>/<jid>/csv` —— 整批 CSV **流式下载**，表头/行序/逐色值与
    旧页面下载完全一致（首行 `r,g,b,c,m,y,k`，其后每行 `r,g,b,c,m,y,k`，`\n` 分隔、
    无多余尾换行）；支持 `Range: bytes=...`（206 + `Content-Range`）以便慢端断点续收；
    下载端中途断连只终止该输出线程，任务结果与工位不受影响，可再次完整下载。
  - 以上 `row/csv/results` 在 Flask 侧均为 64 KiB 分块**流式代理**（`web_server.py`
    `stream_job_artifact`），网页进程不缓存整批响应；工位原生 API（`:8011/:8012` 或
    容器 `:8000`）提供同名 `/api/jobs/<jid>/row|csv|results...` 路由。

页面任务卡对已完成批次提供「按行号核对」输入框（回车或点按钮查任意行，含末行）与
「下载整批 CSV」按钮（直连流式 CSV URL，浏览器落盘）；≤8192 色的小批仍自动渲染
整表，大批不自动拉全量结果、不渲染 20 万行 DOM。

工位原生 API（`:8011/:8012` 或容器 `:8000`）见 `src/colorlab/station_server.py`。

## 20 万色循环 batch_00 场景的自动化验证

```bash
# 原生同拓扑起栈（无 strace，供 PSS 门限测量；Compose 路径等价）
bash scripts/start_native.sh            # web :8080 → A :8011 / B :8012（full）
# 另一终端：循环 batch_00 至 200000 条 → 只发工位 A → 行号核对 → 半途断收 →
# 末行可查 + 同工位查完 batch_01 → 慢端收齐整批 CSV（含 Range 续传）→ 旧 API 格式 →
# PID 不变 → web+A 合计 PSS 增量门限 16 MiB
python3 scripts/verify_large_batch.py --web http://127.0.0.1:8080 \
    --results results/large-final
node scripts/ui_rowcheck_smoke.mjs        # jsdom 驱动任务卡行号核对/CSV 接线
```

末次实测（2026-12-09，原生栈 PID web=6439/A=6437/B=6438）：`verify_large_batch.py`
**30/30 PASS**；CSV 4,585,689 字节与独立参考逐字节一致、200001 行（表头+200000）
经 mmap 神谕逐色 0 不一致；半途收一半（2,292,844 B）断连后末行 `#200000` 仍正确，
同工位 batch_01（4096）全部正确；Range 两段拼回与整批字节相同；旧 `/results`
200k 信封/键序/逐值不变；全流程 PID 恒定；**web+A 合计 PSS 峰值相对「算完未取」
基线仅 +123 KB（0.12 MiB）**，远低于 16 MiB 门限（首轮流 +172 KB / 0.17 MiB）。
对照微基准：旧物化路径（`Job.rows()`+整包 `json.dumps`）Python 分配峰值 **34.7 MiB**
（即题述工位约 +31 MiB 的来源），新流式路径峰值 **0.14 MiB**。同期旧验收
`scripts/acceptance.py` 仍 **85/85**、`ui_smoke.mjs` PASS、`race_stress.py`
288+96 次切换重叠查询 0 失败。

## 目录

```
docker-compose.yml          # web + station-a + station-b + table-init
Dockerfile.web/Dockerfile.station
requirements-web.txt
src/colorlab/
  common.py                 # 表几何、CMYK 映射、样例/锚点计划
  tablegen.py               # 64MiB 表 + 20 批样例生成器
  station_server.py         # 常驻工位：双读法、可暂停作业、PSS/计数、HTTP API
  web_server.py             # Flask 页面与代理
  webui/templates/index.html, webui/static/{app.js,styles.css}
scripts/
  acceptance.py             # 端到端验收 + PSS 采样 + 独立对表（原双工位场景 85 项）
  verify_large_batch.py     # 20 万色循环 batch_00 取结果修复验收（行号/流式CSV/断收续传/PSS≤16MiB）
  start_native.sh           # 无 Docker 时以 Compose 同拓扑原生起 web+A+B（供 verify_large_batch）
  ui_rowcheck_smoke.mjs     # jsdom 驱动任务卡按行号核对 + CSV 流式接线冒烟
  race_stress.py            # 切换读法 × 并发查询竞态压测
  analyze_strace.py        # strace 日志覆盖度/调用数分析（含分裂行配对）
  run_local.sh              # 沙箱原生全流程（strace + acceptance + 分析）
  setup_host.sh             # 沙箱工具引导
  strace_compose_verify.sh  # Compose 路径 strace 核实
  ui_smoke.mjs              # jsdom 真实 DOM 页面冒烟
data/                       # 64MiB 表 + 样例（生成物，已随工作区提供）
results/                    # 实测日志/JSON/CSV/分析产物（large-final/ 为本次 20 万批验收证据）
REPORT.md                   # 实现、实测数据与待补项（中文报告；文末 §8 为 20 万批取结果修复）
```

完整实测结论见 **[`REPORT.md`](REPORT.md)**。
