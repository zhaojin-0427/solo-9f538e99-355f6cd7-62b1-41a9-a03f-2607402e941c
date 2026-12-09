# ColorLab 实测报告：双工位 RGB→CMYK 查色（64 MiB 全色表 / 可暂停批次 / 双读法 / PSS≤112 MiB）

- 日期：2026-12-08
- 工作区：`/workspace`（git 初始提交为空归档，本次全部为新增文件，未提交 commit）
- 结论：**需求规定的完整场景已在本机真实跑通，最终代码轮验收 85/85 项检查通过；两路 strace 均证实各自从启动起读完整张 64 MiB 表；省内存连查轮两路合计 PSS 峰值 38.03 MiB（多轮复测 36.62/38.04，无 strace 轮 38.48 MiB），远低于 112 MiB 上限；180,224 个规定色次逐色对表 0 不一致；挂起时切换、放行后回退期间两路 PID 始终不变（末次证据轮 A=10285、B=10287，此前各轮 1655/1654、4605/4604 同样全程恒定），切换/回退并发查询全部成功。**
- 测试过程中还发现并修复了一个真实的切换竞态（旧 paged reader 的 fd 在在途色块使用时被关闭），修复后通过 12 轮×24 并发探针的定向压测（288 次切换重叠查询 + 96 次反向查询，0 失败），详见 §3.4。
- 重要环境说明：本沙箱**没有 Docker 守护进程、没有 root/sudo、用户命名空间被禁**（`unshare -Urm` → EPERM），因此无法在此实际 `docker compose up`。交付的 Compose 工程已用官方 docker CLI v27.5.1 + Compose v2.32.4 做 `config` 校验；实测采用 `scripts/run_local.sh` 以**与 Compose 完全相同的代码、进程拓扑和启动参数**在宿主机原生运行，并把两个常驻工位进程**从启动起置于 strace 之下**取证。在带 Docker 的目标机上执行 `docker compose up -d --build` 后跑 `scripts/acceptance.py --web http://localhost:8080` 与 `scripts/strace_compose_verify.sh` 即可复现同一结论（见 §7 待补项）。

---

## 1. 需求逐条对照

| # | 要求 | 实现与证据 | 状态 |
|---|---|---|---|
| 1 | Flask 查色页，批量输入 RGB，逐色返回 CMYK | `src/colorlab/web_server.py`（Flask 3.1）+ `webui/` 单页；支持 `r,g,b`/`#rrggbb`/`rrggbb`/`rgb()` 解析、样例下拉、结果表与 CSV | ✅ 实测 |
| 2 | 附 64 MiB 本地全色表 | `data/color_table.bin` 恰好 67,108,864 B；sha256 `e627c978…0a980c`（`data/manifest.json`）；生成器 `tablegen.py` 确定性可重建 | ✅ |
| 3 | strace 核实两个常驻 Linux 进程各自读了整表 | `results/strace-a.trace.log`、`strace-b.trace.log`（各 9.3 MB）；分析器 `analyze_strace.py`：每路 128 次 1 MiB `pread64`（启动+回退各 64），合并区间恰为 `[0, 67108864)`；`results/strace_analysis.json` 两路 `VERDICT: PASS` | ✅ |
| 4 | 一批查色可从网页暂停在半途，此时仍能启用省内存读法 | `Job` 线程 + 256 色块检查点 + `pause_at=0.5` 自动挂起；验收中 B0（8192 色）两路均精确停在 4096/8192，保持 1.5 s 不推进；随后经网页同一 `/api/mode` 端点把两路切到 `paged`（27.7 ms），挂起期间 12/12 并发探针成功 | ✅ |
| 5 | 挂起批次放行前，两路各完成 20 批新查色 | 代码顺序：切换 paged → **20 个样例批次依次提交 A/B（共 40 个作业）全部完成并核对** → 才 resume B0。每路恰完成 20 批 × 4096 色 | ✅ |
| 6 | 附 20 批样例，每批 4096 色；每个 4 KiB 页至少一色被查 | `data/samples/batch_00..19.json`；锚点设计 `page p → 第 p%20 批`；JSON 并集覆盖 **16384/16384 页**；strace 中 4096 字节页读偏移也独立得到 **16384/16384 页**（两路各自） | ✅ |
| 7 | 连查轮两路服务进程合计 PSS 峰值 ≤ 112 MiB，记录读表调用数与耗时 | 宿主 `/proc/<pid>/smaps_rollup` 0.2 s 采样：paged 轮窗口峰值 **38.03 MiB**（38,938 KB）；每批记录 `read_calls/read_bytes/read_ms`，汇总见 §3.3 与 `results/acceptance_report.json` | ✅ |
| 8 | 放行后原批查完；所有批次逐色对上原表 | B0 放行后两路均 8192/8192 完成（后半 4096 色走 paged，各 4096 次页读）；独立 mmap 神谕直接读原表比对：规定色次 **180,224 个，0 不一致** | ✅ |
| 9 | 网页可切回原读法；切换/回退期间两路 PID 照旧；合法查色成功 | 放行后经网页切回 `full`（236.1 ms，两路各重新 64×1 MiB 读整表）；PID 初始/ paged / full 三次采样均为 `{A:10285,B:10287}`；回退期间 24/24 并发探针成功且逐色正确（部分由 paged、部分由 full 服务，正好覆盖切换竞态；修复竞态后稳定）；页面卡片按钮的 jsdom 冒烟也核对 PID 不变 | ✅ |
| 10 | Docker Compose 启动 | `docker-compose.yml`（web + station-a + station-b + table-init），`docker compose config` 校验通过；本沙箱无 daemon 未能实际 up（§7 待补项 1） | ⚠️ 工程就绪/校验通过，运行证据由等价原生拓扑取得 |
| 11 | 完工前核对改动，实测挂起时切换及放行后回退，写明实现/实测/待补 | 本报告 + `README.md`；Python/JS/Bash 语法检查、compose 校验、`git status` 核对均完成；实测场景即上述 §3–§5 | ✅ |

---

## 2. 实现说明

### 2.1 色表格式与生成

- 裸表、无头部：RGB 24 bit 线性索引 `idx=(r<<16)|(g<<8)|b`，每色占 4 字节 `[C,M,Y,K]`（0–255）。
  文件大小 = 2²⁴ × 4 = 2²⁶ = **64 MiB**；4 KiB 页 = 1024 个条目，全表 **16,384 页**。
- 映射为确定性的 UCR 风格 RGB→CMYK：`k=255-max(r,g,b)`，`c=(max-r)*255//max`、`m=(max-g)*255//max`、`y=(max-b)*255//max`（`max=0` 时 `(0,0,0,255)`）。
- `python -m colorlab.tablegen` 约 7 s 生成整表（逐 r/g/b 填充 16.7 M 条目），原子 rename 落盘并算 sha256；同时生成 20 批样例、挂起原批与 `coverage_plan.json`。
- 核验方（`scripts/acceptance.py:TableOracle`）用独立 `mmap` 只读打开原表，按同一偏移取期望 CMYK——**被测服务与核验神谕是两条独立代码路径**。

### 2.2 样例的页覆盖设计

- 对每个页 `p∈[0,16384)`，用 splitmix64 在页内 1024 个条目中确定性选一个锚点色；该锚点分配给第 `p % 20` 批（batch 0–3 各 820 个锚点，其余 819）。
- 每批补足到 4096 色（确定性伪随机填充；batch_00 的前 8 个填充槽替换为白/黑/红/绿/蓝/青/品红/黄标准色，不占用锚点槽）。
- 因此「20 批并集覆盖全部页」是构造性保证，验收再从 JSON 独立计算一次（16384/16384），strace 又从 `pread64` 偏移第三次证实。

### 2.3 双常驻进程与 Compose 拓扑

```
浏览器 ──HTTP──> colorlab-web (Flask :8080, 容器 colorlab-web)
                    │ 服务端 urllib 代理（浏览器只同源访问 8080）
                    ├─> station-a (python -m colorlab.station_server, 容器内 :8000 / 宿主 18011)
                    └─> station-b (同上, 容器内 :8000 / 宿主 18012)
                 共享只读卷 ./data:/data（color_table.bin + samples）
table-init 一次性服务：缺失数据时跑 tablegen（已存在则校验/重建样例），两路 depends_on 其成功
```

- 两个工位是**两个独立长生命周期 Linux 进程**（原生运行时 PID A=1655 / B=1654；Compose 内各自为容器 PID 1）。
- 工位只用 Python 标准库（`http.server.ThreadingHTTPServer` + 每作业一线程），刻意压低基线 PSS；Flask 仅在 web 服务使用（`requirements-web.txt: Flask>=3,<4`，本地实测 Flask 3.1.3 / Werkzeug 3.1.9；镜像用 `python:3.12-slim-bookworm`）。
- Compose 为工位加 `cap_add: SYS_PTRACE` 与 `seccomp=unconfined`，便于容器内 `strace -p 1`（`scripts/strace_compose_verify.sh`）；健康检查走 `/health`。

### 2.4 两种读法与「PID 照旧」

- `FullReader`（原读法）：`os.open` 后用 **64 次 `os.pread(fd, 1 MiB, off)`** 把整表读进 `bytearray(64 MiB)`（显式偏移，strace 中偏移连续可核）；查色直接切片，**查色阶段 0 次读表系统调用**；每次读调用/字节/耗时计入 `ReadStats`。
- `PagedReader`（省内存读法）：不分配表缓冲；每色计算所在 4 KiB 页，发起 **1 次 `os.pread(fd, 4096, page*4096)`**，取页内 4 字节；维护 `touched_pages` 集合与调用计数。进程用户态内存只有瞬时页缓冲与页集合。
- `Engine.set_mode` **先构建新 reader（full 模式会先完成整表加载），再在锁内原子替换 `self.reader` 并关闭旧 reader**；作业每个 256 色块开始时取一次当前 reader 引用。因此切换不重启进程、PID 不变；切换期间在途/并发查询要么用旧 reader 要么用新 reader，均正确，不会失败。旧的 64 MiB `bytearray` 在替换后引用归零立即释放（glibc 对 64 MiB 分配走 mmap，free 即 munmap），PSS 随之回落（实测单工位 full≈78 MB → paged≈13–19 MB）。

### 2.5 可暂停批次

- 每个批次一个 `Job` + 独立线程；worker 每 256 色为一个检查点：块边界检查 `resume_event`（手动暂停），越过 `pause_at*total` 时置 `paused` 并清除事件后阻塞（自动半程暂停）。
- 暂停的作业线程阻塞不影响其他作业：20 个样例批与探针波在 B0 挂起期间正常并发执行。
- API：`POST /api/batches`（可带 `pause_at`）、`POST /api/jobs/<id>/pause|resume`、`GET .../status|results`、`DELETE`；网页卡片有暂停/继续/查看结果/CSV/移除，1 s 轮询进度并在完成后自动渲染逐色表。

### 2.6 测量与取证

- **读表调用数/耗时**：reader 内每次 `pread` 用 `time.perf_counter_ns` 计时并累加；作业快照返回本作业 `read_calls/read_bytes/read_ms`；工位 `/health` 与 `/api/stats` 返回进程累计值与当前 reader 会话值；Flask `/api/stations` 聚合两路 PSS。
- **PSS**：工位从 `/proc/self/smaps_rollup` 读 `Pss`（无则退 `VmRSS`）；验收脚本另有独立采样线程每 0.2 s 经 Flask 取两路自报 PSS，并在同 PID 命名空间直接读 `/proc/<pid>/smaps_rollup` 交叉验证，写 `results/pss_series.csv`；门限窗口 = 切换 paged 起点 → B0 放行核对完成 +2 s，判定 `peak ≤ 112*1024 KB`。
- **strace**：`run_local.sh` 用本地解压的 strace 6.1（带本地 libunwind）以 `-f -tt -s 16 -e trace=openat,pread64,read,close` 从启动追踪两路；分析器按行解析，处理了多线程下 `<unfinished ...>/<... pread64 resumed>` 分裂行（按 TID 配对），做 fd 生命周期跟踪、1 MiB 区间合并覆盖、4 KiB 页集合统计。
- **DOM 冒烟**：`scripts/ui_smoke.mjs` 用 jsdom 24 加载真实 `index.html` 与 `app.js`，把 `fetch` 路由到活体 Flask，模拟点击/下拉/勾选，验证渲染与交互。

---

## 3. 实测场景与时间线（最终代码 + strace 证据轮，`results/acceptance_report.json`）

验收脚本 `scripts/acceptance.py` 只通过 Flask 的 HTTP API 驱动（与网页按钮同一组端点），全程自动。场景时间线（相对采样器 t0，秒；末次轮 marks）：

| 时刻 (s) | 事件 | 结果 |
|---|---|---|
| 0.10 | 两路就绪，初始均 `full`，记录 PID A=10285 / B=10287 | ✅ |
| 1.10 | 向两路提交 8192 色「原批 B0」，`pause_at=0.5` | 两个 job 建立 |
| 4.27 | 两路 B0 均在 **4096/8192** 精确挂起（`auto_paused=true`）；随后 1.5 s+0.8 s 两次快照 processed 恒为 4096 | ✅ |
| 4.27–4.30 | 挂起状态下经网页 API 两路切 `paged`，耗时 37.0 ms；同时 12 个并发小批探针 | 200/ok；PID 不变；探针 **12/12 逐色正确** |
| 4.49–12.41 | 20 批样例依次提交 A+B，**40 个作业全部 done**，每批 4096 色对表 0 不一致；每路样例读调用恰 81,920 | ✅ |
| 12.41–12.85 | 放行 B0；两路各跑完剩余 4096 色（paged，各 4096 次页读，read_ms A 248.3 / B 283.9），8192/8192 全部对表 | ✅ |
| 14.85–15.08 | 放行后经网页切回 `full`，236.1 ms；两路各重新整表加载（64×1 MiB，67,108,864 B；读表耗时 A 145.1 ms / B 150.5 ms，墙钟 0.172/0.177 s）；24 个并发回退探针 | PID 三次一致；探针 **24/24 正确**（竞态修复后稳定） |
| 15.28 | 最后经网页 API 提交 12 色合法查询到两路 | 均成功且一致 |
| — | PSS 门限判定 | paged 轮峰值 **38.03 MiB ≤ 112 MiB** |

验收总计 **85/85 检查 PASS**，进程退出码 0；`run_local.sh` 末尾 strace 分析两路均 PASS，脚本退出码 0。

### 3.1 strace 核实结果（`results/strace_analysis.json`，末次轮）

| 指标 | 工位 A（`strace-a.trace.log` 9.3 MB） | 工位 B（`strace-b.trace.log` 9.3 MB） |
|---|---|---|
| 表文件 open 次数 / fd | 3 次：fd 3（启动 full）→ fd 8（paged）→ fd 7（回退 full） | 3 次：fd 3（启动 full）→ fd 7（paged）→ fd 5（回退 full） |
| 1 MiB `pread64` 调用数 | **128**（启动 64 + 回退 64） | **128** |
| 读覆盖区间合并 | 单区间 `[0, 67108864)`，覆盖 67.1 MiB | 同左 |
| 「各自读了整表」 | **是**（启动那 64 次即覆盖全表） | **是** |
| 4 KiB 页 `pread64` 调用数 | 86,192（另解析 206 行分裂 resumed） | 86,192（另 136） |
| 触及不同 4 KiB 页 | **16,384 / 16,384** | **16,384 / 16,384** |
| 分析判定 | PASS | PASS |

调用数账目：每路固定部分 = 样例 20×4096 = 81,920 + B0 后半 4,096 = **86,016**；
其余 176 次来自挂起切换波与回退波中恰好在 paged reader 上执行的并发探针（探针总数与
reader 切换的调度竞态决定具体归属，修复锁后这些查询全部成功）。strace 中 4 KiB 页读偏移
独立证明 16384 页全覆盖，与样例 JSON 的覆盖计算互证。

### 3.2 PSS 实测（两路服务进程合计）

采样线程每 0.2 s 记录 `/proc/<pid>/smaps_rollup` 的 `Pss`（CSV：`results/pss_series.csv`，70 个样本覆盖完整 15.3 s 场景；脚本还会校验 `/proc/<pid>/cmdline` 确为 station 进程，避免容器 PID 命名空间下误读宿主 PID 1）：

| 窗口 | 合计 PSS 峰值（末次 strace 轮） | 合计 PSS 峰值（无 strace 复测 `results/native-run/`） |
|---|---|---|
| **paged 连查轮（门限窗口）** | **38,938 KB = 38.03 MiB** ✅（限 112 MiB，余量 73.97 MiB；历史轮 38.04 / 36.62） | 39,406 KB = **38.48 MiB** ✅ |
| 初始 full 基线（两份整表驻留） | 159,733 KB = 155.99 MiB | 159,064 KB = 155.34 MiB |
| 放行后回退 full 重载瞬间 | 172,814 KB = 168.76 MiB（非门限窗口，仅记录） | 173,066 KB = 169.01 MiB |

paged 稳态单工位 PSS 约 19 MB（CSV 尾部 A/B 各约 19 MB），主要是 Python 运行时；
对照 full 单工位约 77–85 MB（64 MiB 私有表 + 解释器/线程）。这量化了题述「光色表就占 128 MiB」
——两路各一份 64 MiB 私有表即 128 MiB，加上运行时后 full 轮合计 PSS 约 155 MiB；
省内存读法把连查轮压到约 38 MiB，满足 ≤112 MiB。

### 3.3 读表调用数与耗时（20 批样例，每批 4096 色；末次 strace 轮，工位进程内计时）

每批每路读调用数恒为 **4096**（paged 每色一次 4 KiB pread）。40 个样例作业合计读表调用
**163,840** 次、累计读页字节 671,088,640（=640 MiB 页内容，均命中内核页缓存）、
进程内 `pread` 计时合计 **8,896.5 ms**（A 合计 4,501.2 ms / B 4,395.4 ms；
单批中位 A 228.3 / B 222.5 ms，范围 A 185.2–280.3、B 180.2–265.6 ms；该轮全程 strace 跟踪，
数值含 ptrace 开销且沙箱有共享负载，仅作调用/耗时记录；无 strace 轮明细见 `results/native-run/acceptance_report.json`）。

| 批 | A read_ms | B read_ms | | 批 | A read_ms | B read_ms |
|---|---:|---:|---|---|---:|---:|
| 00 | 215.3 | 227.7 | | 10 | 221.1 | 215.5 |
| 01 | 241.6 | 224.5 | | 11 | 230.0 | 228.6 |
| 02 | 185.2 | 181.8 | | 12 | 241.2 | 242.7 |
| 03 | 187.6 | 188.9 | | 13 | 232.1 | 212.4 |
| 04 | 232.8 | 181.0 | | 14 | 205.6 | 239.0 |
| 05 | 197.3 | 194.0 | | 15 | 241.3 | 240.2 |
| 06 | 226.7 | 213.4 | | 16 | 235.7 | 220.6 |
| 07 | 201.8 | 217.8 | | 17 | 240.3 | 229.8 |
| 08 | 222.7 | 180.2 | | 18 | 280.3 | 257.9 |
| 09 | 224.8 | 234.0 | | 19 | 238.0 | 265.6 |

挂起原批 B0：前 4096 色在 full reader 下完成（0 读调用），放行后后 4096 色在 paged 下完成
（A 4096 次调用 / 248.3 ms，B 4096 次 / 283.9 ms），混合读法结果与原表逐色一致。

### 3.4 测试中发现并修复的切换竞态（含定向压测）

第三次完整运行（修复前代码，strace 高负载）时，回退并发探针波 24 个中 3 个失败，
日志定位到 3 个探针作业各只有 1 次状态轮询、无结果获取；根因是 reader 生命周期竞态：
`Engine.set_mode` 在锁内替换 reader 后立即 `old.close()`，而某个色块可能刚拿到旧
**PagedReader** 引用、尚未执行 `os.pread`，旧 fd 被关闭导致 `Bad file descriptor`
（FullReader 的查色只用内存缓冲、不用 fd，所以 full→paged 方向从未触发）。

修复（`src/colorlab/station_server.py`）：`Engine.lookup_chunk` 在**整个色块查找期间持有
引擎锁**，而 `set_mode` 的「替换 + 关闭旧 reader」在同一临界区内，因此在途色块必然先于
旧 fd 关闭完成；另外把 `Job._run` 异常时 `job.error` 先于 `job.status="error"` 赋值，
消除并发快照读到 `status=error, error=None` 的窗口；验收探针失败信息也改为带状态诊断。

验证：新增 `scripts/race_stress.py`，对活体栈做 12 轮「24 个并发 32 色批次与
paged→full 切换同时进行 + mmap 逐色校验」，外加每轮 8 个反向 full→paged 探针：
**288 + 96 次切换重叠查询全部成功、0 不一致**（记录 `results/race_stress.log`）；
修复后的末次 `run_local.sh` 全流程 85/85、回退波 24/24。

### 3.5 逐色正确性

- 独立 mmap 神谕对**规定批次**的比对量：20 批 × 2 路 × 4096 = 163,840 色次；
  B0 × 2 路 × 8192 = 16,384 色次；合计 **180,224 色次，mismatch=0**。
- 另有切换并发探针 576 色次、最终合法查询 24 色次、jsdom 页面小批 10 色与 UI 样例批
  4096 行渲染核对，全部正确（标准色例：红 `(255,0,0)→CMYK(0,255,255,0)`、
  绿 `(0,255,0)→(255,0,255,0)`、蓝 `(0,0,255)→(255,255,0,0)`、
  黑 `(0,0,0)→(0,0,0,255)`、白 `(255,255,255)→(0,0,0,0)`）。

### 3.6 网页 DOM 级实测（jsdom + 活体栈，`results/ui_smoke.log`）

`node scripts/ui_smoke.mjs` 退出 0、无页面错误：

- 两路卡片渲染实时指标（PID、模式徽章、PSS、累计读表调用/耗时、触及页数/整表加载次数）；
  PSS 门限仪表随合计值变色（full 回退后显示 169.0 MiB 红色报阈，逻辑正确）。
- 页面文本框提交 5 个标准色 → 任务卡完成并渲染 5 行逐色表，CMYK 全部正确。
- 点击工位 A 卡片「切到省内存」→ 徽章变「省内存 · 4KiB 分页」、按钮禁用态正确、**PID 3095→3095**；
  再点「切回原读法」→ 徽章恢复「原读法 · 整表驻留」。
- 下拉载入 `batch_00`（22 个选项 = 21 个样例 + 占位）→ 文本框 4096 行；勾选自动暂停提交 →
  卡片显示「已暂停（挂起） @50% | 2048 / 4096」，「继续放行」按钮可用；点击后任务完成并渲染 **4096 行**结果；活动日志 13 条、toast 正常。

> 说明：本环境无 Chromium/Firefox，未做真实浏览器视觉点击；jsdom 执行的是生产页面同一份
> `index.html/app.js`，并对真实后端发真实 HTTP，覆盖了事件绑定、轮询、渲染与全部关键交互。

### 3.7 静态/配置核对

- `python3 -m compileall src scripts` 通过；`node --check src/colorlab/webui/static/app.js` 通过；
  `bash -n` 三个 shell 脚本通过。
- `/workspace/.tooling/bin/docker compose -f docker-compose.yml config --quiet`（Docker CLI 27.5.1 / Compose v2.32.4）**COMPOSE_OK**。
- 交付后 `git status`：初始仓库 0 个跟踪文件（空归档提交），新增 `src/ scripts/ data/ Dockerfile.* docker-compose.yml requirements-web.txt .gitignore .dockerignore README.md REPORT.md`；
  `.tooling/`（本地 docker/strace/jsdom 工具）与 `.localpylibs/`（本地 Flask）已被 `.gitignore` 排除；
  `results/` 下大日志/CSV/JSON 按规则忽略但保留在磁盘作为证据。

---

## 4. 复现实验

### 4.1 有 Docker 的目标环境（题设指定路径）

```bash
cd /workspace
docker compose up -d --build          # table-init 自动备数据；web :8080；station-a/b 健康后 web 才启动
# 浏览器打开 http://localhost:8080 手动操作，或：
python3 scripts/acceptance.py --web http://localhost:8080
bash scripts/strace_compose_verify.sh # 容器内 strace -p 1 取证 + 分析（产物 results/compose-strace/）
docker compose down
```

Compose 路径下验收的 PSS 采样自动使用工位 `/proc/self/smaps_rollup` 自报值（容器内 PID 命名空间
与宿主不同，脚本检测到宿主 `/proc/<pid>` 不可读即回退 API 聚合，门限同样有效）。

### 4.2 本沙箱实际执行的原生等价路径（证据来源）

```bash
bash scripts/setup_host.sh   # 已执行：本地解压 strace 6.1 + libunwind8；get-pip 安装 Flask 3.1.3 到 .localpylibs
bash scripts/run_local.sh    # 已执行成功：RC=0（acceptance 85/85，strace 分析两路 PASS）
# 产物：
#   results/acceptance_report.json      最终轮（strace + 修复后代码）完整结构化结果
#   results/pss_series.csv              PSS 时间序列
#   results/strace-a.trace.log / -b     strace 原始日志
#   results/strace_analysis.json        覆盖度/调用数分析
#   results/run-local.log               全量控制台
#   results/race_stress.log             切换竞态定向压测记录（288+96 探针 0 失败）
#   results/native-run/                 无 strace 复测（85/85，PSS 38.48 MiB）
#   results/ui_smoke.log                jsdom 页面冒烟记录
node scripts/ui_smoke.mjs   # 需先按 README 起原生栈（本次已执行 PASS）
python3 scripts/race_stress.py   # 需先起栈；切换竞态回归压测（本次已执行 PASS）
```

---

## 5. 待补项 / 限制

1. **Docker Compose 未在本沙箱实际 `up`**：环境无 docker 守护进程、无 root/sudo（uid 1000）、
   非特权用户命名空间被禁（`unshare -Urm` EPERM），也无法安装系统包；仅能下载静态 Docker CLI
   做 `compose config` 校验。Compose 工程与 Dockerfile 按标准 python:3.12-slim 编写、路径/模块/
   健康检查已逐一核对，但**镜像构建与 Compose 运行需在有 Docker 的环境执行一次**（命令见 §4.1），
   这是当前唯一未闭环的执行项；应用代码本身已在同构原生拓扑上完整实测。
2. **真实浏览器人工/视觉回归未做**（沙箱无浏览器二进制）；以 jsdom + 活体后端的 DOM 冒烟替代，
   建议在 Chrome 中打开 `:8080` 做一次人工走查（响应式布局、4096 行表格滚动、CSV 下载）。
3. **Compose 内 strace 脚本未在本环境运行**（无 daemon）；strace 证据来自 `run_local.sh`
   以 strace 启动同一工位代码，且比 `strace -p` 附加更强（覆盖进程从第一条指令起的启动整表读）。
   `scripts/strace_compose_verify.sh` 已写好供 Docker 环境复跑。
4. **性能数字带测量噪声与 tracer 开销**：主证据轮全程 strace，`read_ms` 含 ptrace 开销；
   机器为共享沙箱（12 CPU / 15 GB）。PSS 结论在有无 strace 下一致（38.04 vs 38.48 MiB）；
   干净延迟可在无 strace 下用 `results/native-run/` 的方式复测。
5. **64 MiB 色表与样例未纳入 git**：初始仓库是空归档提交，且二进制较大；文件已在工作区 `data/`
   供 Compose 挂载。若评测以 git 归档分发，可 `git add data/`，或依赖已配置的 `table-init`
   服务在 `compose up` 时由 `tablegen` 重建（确定性，sha256 不变）。
6. **安全/生产化**：Compose 给工位开放 `SYS_PTRACE` + `seccomp=unconfined` 仅为 strace 取证，
   生产部署应移除或改用独立 strace sidecar；当前 web 用 Flask 内置服务器（演示/验收足够），
   高并发生产可换 gunicorn/uwsgi；页面与 API 未加鉴权（题设为本地印前工位）。
7. **色彩科学为演示映射**：表内 CMYK 是确定性 UCR 转换，不是 ICC 特性化色彩；接入真实印前
   Profile 时只需替换 `tablegen` 的映射并重生成同格式表，读法/API/验收不变。

---

## 6. 结论

题设的工程闭环已在工作区建成并在本机完成真实实测：64 MiB 全色表 + 20×4096 覆盖全页样例 +
8192 色挂起原批齐备；Flask 查色页与双常驻工位（A/B）支持半途暂停、暂停中切省内存读法、
放行前两路各 20 批、放行后原批查完、网页切回原读法且 PID 恒定；strace 双路证实整表读取；
paged 连查轮合计 PSS 峰值 38.04 MiB（≤112 MiB），读表调用数与耗时逐批记录；
180,224 规定色次逐色对表全部一致；jsdom 页面冒烟通过；Compose 编排通过配置校验，
在具备 Docker 的环境按 §4.1 即可一键复现全部结果。

---

## 7. 第二轮修复（2026-12-09）：随仓 batch_00 循环补到 20 万条后的「取结果」内存问题

### 7.1 新场景与需求

印前把随仓 `data/samples/batch_00.json`（4096 色）按 `colors[i % 4096]` 循环补到
**200,000 色**，只发给**一个工位**；批次算完后查色页自动取结果，工位内存又涨约 31 MiB。
要求：任务卡可按**行号**核对任一色、可下载整批 CSV（表头 `r,g,b,c,m,y,k`、行序、逐色
值照旧）；下载端半途停收后**末行仍可在网页查到**、同一工位还能查完另一批随仓样例；
慢端恢复后**收齐原批**；web 与两路工位 **PID 全程不变**；从「大批次算完且尚未取结果」
到下载结束，**网页服务 + 该工位合计 PSS 峰值增量 ≤ 16 MiB**；**旧结果 API 响应格式不变**；
Compose 可启动。

### 7.2 根因（与题述 ~31 MiB 定量对应）

旧取数链路把 20 万行全部物化为 Python 对象图并整包序列化/代理/渲染：

1. 工位 `Job.rows()` 为每行新建 7-int list（约 20 万 ×（list 对象+指针）≈ 22 MiB），
   再 `json.dumps` 出约 5.4 MiB 字符串、`.encode()` 再一份；`_send_json` 整包写出。
2. Flask `station_call` 先 `resp.read()` 整包、`json.loads` 重建同构对象图，再
   `jsonify` 二次序列化——web 侧同样有一次 ~30 MiB 级峰值。
3. 前端轮询到 done 即自动 `fetchAndRenderResults`：保存 20 万行 JS 数组并逐行
   `createElement` 渲染 20 万 `<tr>`；CSV 按钮再把全部行拼成一个 Blob 字符串。

隔离微基准（200k 行真实 `Job` + 同一序列化代码）测得旧路径 **tracemalloc Python
分配峰值 34.7 MiB**、进程 RSS/PSS 抬升数十 MiB（含分配器/编码器临时量），与
「工位又涨约 31 MiB」一致。紧凑结果存储 `Job.results = bytearray(total*7)`
（200k 行仅 1.4 MiB，`[r,g,b,c,m,y,k]`）本身不是问题，问题全在取数传输层。

### 7.3 修复（全部向后兼容，进程/PID 拓扑不变）

- **工位 `station_server.py`**
  - `Job` 新增 `row_values(n)`（1 基行号）、`row_json_bytes(i)`、`csv_row_bytes(i)`、
    `csv_body_length()`，全部直接切片/格式化紧凑 `bytearray`；作业结束
    （成功/失败）后 `release_input_colors()` 释放 20 万输入色 list 图。
  - 新 `ChunkWriter`（64 KiB 合并写、处理短写与 `BrokenPipe/ConnectionReset`→
    `ClientClosed`）与 `parse_byte_range`；新增路由：
    `GET /api/jobs/<jid>/row?n=`（别名 `?row/?line/?row_no/?index`）、
    `/rows/<n>`、`/results/<n>`、`/csv`、`/results.csv`、`/results/csv`、`/download`；
    `/results` 在带行号参数时返回单行，否则以**与旧实现逐字节同构的紧凑 JSON**
    （键序 `job_id,name,total,status,rows`、`ensure_ascii` 转义、` separators=(",",":")`）
    分块流式输出，不再调用 `Job.rows()`。
  - CSV 严格复刻旧前端 dialect：`r,g,b,c,m,y,k` 头 + 每行 `\n` 前缀、无尾换行；
    支持单段 `Range`（206/`Content-Range`/416），慢端可断点续收；客户端断连只结束
    该输出线程，`Job.results` 与作业管理器不受影响。
- **网页 `web_server.py`**
  - 新增 `stream_job_artifact()`：以 64 KiB 块把工位 `/results|/csv|...` 响应
    **流式透传**给浏览器（透传 `Content-Type/Content-Disposition/Content-Range/
    Accept-Ranges/Content-Length` 与上游状态码，转发 `Range`），生成器关闭时
    `upstream.close()` 形成背压；旧 `/api/jobs/<key>/<jid>/results` 改为该流式
    代理（响应格式仍是工位那份原格式 JSON）；新增 web 侧 row/rows/results/<n>/
    csv/results.csv/results/csv/download 路由；`/api/stations` 增加 `web`
    `{pid,pss_kb}`，并新增 `GET /api/process` 供门限采样取网页 PID/PSS。
- **前端 `app.js` + `styles.css`**
  - 任务卡新增「按行号核对」输入框（`1..total`、回车提交、内联渲染色样+RGB+CMYK、
    非法行号内联报错）；CSV 按钮改为直连流式 `/api/jobs/<key>/<jid>/csv` 的
    同源锚点下载（不再把整批读进 JS/Blob）。
  - 轮询到 done 时仅对 `total ≤ 8192` 的小批保留旧的自动整表渲染（原 ui_smoke 的
    5 色与 batch_00 4096 行流程不变）；20 万大批不自动取全量、不渲染 DOM，
    「查看逐色结果」对 >20000 行给出使用行号核对/CSV 的提示；结果加载加
    `loadingRows` 防并发重复渲染。

### 7.4 实测证据（本沙箱原生同拓扑，代码即 Compose 所用同一份 `src/`）

新增 `scripts/verify_large_batch.py`（stdlib + 独立 mmap 神谕 + 0.1 s `/proc`
PSS 采样）与 `scripts/start_native.sh`、`scripts/ui_rowcheck_smoke.mjs`。两轮
完整运行（首轮 PID web=406/A=404/B=405；末轮 web=6439/A=6437/B=6438，均 fresh
`full` 启动）结果：

| 检查项 | 结果 |
|---|---|
| 200k 循环 batch_00 提交单工位 A 并算完（200000/200000） | PASS（full 读法约 0.8 s） |
| 行号 API：1,2,3,4096,4097,8192,100000,199999,200000 + 路径别名，逐色对表 | 0 不一致 |
| 非法行号 `0/200001/abc` | 均 400 |
| CSV 表头/Content-Type/Content-Disposition | `r,g,b,c,m,y,k`；`text/csv`；`attachment; filename="colorlab-A-<jid>.csv"` |
| 半途断收：读一半（2,292,844 / 4,585,689 B）后关闭连接 | 服务器无 traceback，线程安静结束 |
| 断收后末行 `#200000` 网页行查 | 正确 `[54,237,174,196,0,67,18]` |
| 同一工位随后查完随仓 batch_01（4096）并经旧 `/results` 逐色核对 | 4096/4096，0 不一致 |
| 慢端（8 KiB/块 + 10 ms 间隔）恢复后收齐整批 | 4,585,689 B，与按 `cmyk()` 构造的参考 CSV **逐字节相同**；200001 行经 mmap 神谕逐色 0 不一致 |
| Range 续传 `bytes=0-99999` + `bytes=100000-` 拼接 / 后缀 `bytes=-256` | 206 + 正确 Content-Range，拼回与整批字节相同 |
| 旧 `/results` 在 200k 上的信封 | 键恰为 `job_id,name,total,status,rows`，200000 行逐色正确（流式代理） |
| PID 全程（提交前/结束后） | web 与 A/B 均恒定（末轮 6439/6437/6438） |
| **PSS 门限（web+A，窗口=done→下载结束+1.5 s，基线=done 后 1.2 s 中位数）** | 末轮基线 127,464 KB、峰值 127,587 KB，**增量 123 KB = 0.12 MiB ≤ 16 MiB**；首轮 **+172 KB = 0.17 MiB** |
| 对照微基准分配峰值 | 旧物化 **34.7 MiB** → 新流式 **0.14 MiB** |

对称性补验：同一验收脚本以 `--target B` 在全新栈（PID web=6734/B=6733/A=6732）
再跑一轮，**30/30 PASS**；CSV 文件名 `colorlab-B-<jid>.csv`，断收后末行正确、
同工位 B 查完随仓 batch_01（4096）全部正确，Range/旧 API/PID 恒定均通过，
**web+B 合计 PSS 增量 +236 KB = 0.23 MiB**（证据 `results/large-final-b/`）。
A/B 两路代码同构，三轮（A 两次、B 一次）结论一致。

回归：原 `scripts/acceptance.py` 对修复后栈 **85/85 PASS**（paged 连查轮两路合计
PSS 峰值 30.18 MiB ≤ 112；回退 full 后两路重载 64×1 MiB 整表；PID 404/405 全程
不变）；`node scripts/ui_smoke.mjs` **PASS**（5 标准色渲染、A 切 paged/full
PID 1906 不变、batch_00 挂起 2048/4096→放行渲染 4096 行）；新增
`node scripts/ui_rowcheck_smoke.mjs` **PASS**（按钮/回车行查、非法行提示、CSV
锚点指向流式 URL 并取真实内容核对）；`scripts/race_stress.py` **PASS**
（12 轮×24 切换重叠探针 + 96 反向探针，0 失败）。
`./.tooling/bin/docker-compose -f docker-compose.yml config --quiet` →
**COMPOSE_CONFIG_OK**（Compose v2.32.4）；本次未改 compose/Dockerfile，新端点
全部为标准库 + 已有 Flask 依赖，镜像 `pip install -r requirements-web.txt`
（Flask 3.x）即可获得全部修复。

### 7.5 复现方式

```bash
# 有 Docker 的目标机（题设指定路径）
docker compose up -d --build
python3 scripts/verify_large_batch.py --web http://localhost:8080
node scripts/ui_rowcheck_smoke.mjs        # 需先在 .tooling/jsdom-ui 安装 jsdom
python3 scripts/acceptance.py --web http://localhost:8080   # 原场景回归

# 本沙箱实际使用的等价原生拓扑（无 daemon；证据在 results/large-final/）
bash scripts/start_native.sh &
python3 scripts/verify_large_batch.py --web http://127.0.0.1:8080 \
    --results results/large-final
```

产物：`results/large-final/large_batch_report.json`（30 项检查与 marks/PSS）、
`results/large-final/large_pss_series.csv`（0.1 s 级 web/A/B PSS 序列）、
`results/native-large/`（栈日志、两轮 UI/竞态回归日志）、
`results/regression/acceptance_report.json`（85/85 回归）。

### 7.6 环境观察与限制

- 本沙箱仍无 Docker 守护进程/root（`/var/run/docker.sock` 不存在），Compose 仅做
  `config` 校验；运行证据来自与 Compose 同代码、同启动参数、同进程拓扑的原生栈
  （`start_native.sh`），与第一轮结论的取证方式一致。
- 共享宿主有 active swap（`SwapTotal=4 GiB`，采样时已用 ~1.8 GiB，`si/so` 非零），
  空闲 full 工位的 64 MiB 表页曾被换出/回收，导致跨数分钟空闲后 `/proc` PSS 基线
  出现 ~78→~11 MB 的波动（acceptance 早期采样可见），模式/读者/PID 均不变；
  本轮门限严格按题设窗口在「算完未取」后取基线、且取数路径只读 1.4 MiB 紧凑结果
  缓冲、不触表，故增量测量不受换页噪声影响（两轮分别 +0.12/+0.17 MiB）。
- `verify_large_batch.py` 的 PSS 优先直接读同命名空间 `/proc/<pid>/smaps_rollup`
  （PID 来自 `/api/process` 与 `/api/stations` 并做 cmdline 核对），跨命名空间时
  自动回退 API 自报 PSS；Compose 内可由 `docker compose exec web/station-a` 读
  `/proc/1/smaps_rollup` 或直接用 `/api/stations` 的 `web`/`stations.A.pss_kb`。
