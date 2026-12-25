# swarm-it

> [English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/B1lli/swarm-it/actions/workflows/ci.yml/badge.svg)](https://github.com/B1lli/swarm-it/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero%20stdlib%20only-brightgreen.svg)]()

**免费开源 (MIT) · 纯 Python 3.9+ 标准库 · 零第三方依赖**

**急的时候压短墙钟时间，有余量的时候把临期额度吃干榨净。**

`swarm-it` 是一个**零第三方依赖、本机负载安全、默认隐私脱敏**的开源 Agent Skill 与 CLI 工具，专为并发调度手头的 AI 智能体而生——开箱默认支持**“御三家” CLI（Claude Code / Codex CLI / Gemini CLI & Antigravity）**及任意自定义 API/订阅池，**有什么用什么，零私有远端依赖假设**。

### 10 秒即装即用

```bash
git clone https://github.com/B1lli/swarm-it.git && cd swarm-it
# 按需复制进你的 Agent（macOS / Linux）：
mkdir -p ~/.claude/skills        && cp -R skills/swarm-it ~/.claude/skills/        # Claude Code
mkdir -p ~/.codex/skills         && cp -R skills/swarm-it ~/.codex/skills/         # Codex CLI
mkdir -p ~/.gemini/config/skills && cp -R skills/swarm-it ~/.gemini/config/skills/ # Antigravity / Gemini CLI
# 立刻开跑（零安装、零 __pycache__）：
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py doctor
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/swarm-it/scripts/swarm_it.py quickstart --tasks examples/sample_tasks.json --mode speed --format md
```

### 可复现 A/B 真实 Eval 读数（0-Token · 全量 22 场景 `eval_sim`）

全部读数由确定性虚拟场景实测产出，一键开源复现、绝不注水：

| 对照臂 | 断言通过率 | 可采纳 / 否决 | 相对 `swarm-it` V3 |
| :--- | :---: | :---: | :--- |
| **`with_swarm_it`（V3）** | **`100.0%`** | **`True`（0 否决）** | Speed `0.886` / Quota `0.909` / 0 本机过载 |
| `with_swarm_it`（`v1.0.0`） | `99.2%` | `False`（`VETOED`） | V1 旧版基线 |
| `naive_serial` | `93.2%` | `False` | V3：**`2.16x` 墙钟提速 + `1.09x` ROI**（`16/17` 胜；基线 `S06` 磁盘过载 `36m`） |
| `naive_uncontrolled_parallel` | `90.2%` | `False` | V3：**`1.15x` ROI**（`0` 过载 vs 对方 **`29m` CPU / `12m` 磁盘过载**） |
| `naive_fifo_concurrent` | `89.4%` | `False` | V3：**`1.14x` ROI**（`0` 过载 vs 对方 `29m` CPU / `12m` 磁盘过载） |

> **~1 秒本地一键复现**（零 API Token）：
> `PYTHONDONTWRITEBYTECODE=1 python3 -B evals/run_eval.py sim` · `evals/run_eval.py meta`（**10/10** 变异体全击杀）。
> 对比 `naive_uncontrolled_parallel` 的原始 M01 速度比 `0.70x` 系对方绕过 CPU/磁盘安全底线所致（计分卡保留 `EFFECT_FLOOR_BREACH` 如实披露）。

### 自我消融实证（`v3.0.1` · `SKILL.md`：`9.8 KB → 3.2 KB → 1.76 KB`）

基于 `evals/live_mini/`（5 包、`n=2`、无工具隔离实测）：

| 变体 | 体积 | `LM05` 纯 Skill 输入税 | 5 包总费用 | 实测结论 |
| :--- | ---: | ---: | ---: | :--- |
| 旧版 `SKILL.md` | `9.8 KB` | `+3,116 tok` | `$0.060` | 冗长清单诱发 `LM01` 幻觉假通过 |
| `v3.0.0` 精简版 | `3.2 KB` | `+1,153 tok`（`-63%`） | `$0.042` | 消除长 Prompt 幻觉（双轮 `44/44`） |
| `Ultra-Lean`（`B4`；`v3.0.1` 为 `1.76 KB`） | `1.55 KB` | **`+501 tok`（`-84%`）** | **`$0.035`** | **比无 Skill 裸跑总费用低 `39%`**（发行版较 `9.8 KB` 瘦 `82%`） |
| 无 Skill 裸跑 | `0 B` | `+0 tok` | `$0.057` | 多烧 **`2.5x` 冗余思考 Token**（`8,938` vs `3,584`），R1 跌至 `19/22` |

### V3 核心新能力（`v3.0.1`）

- **2D 正交 `(compute, disk)` 负载探测**：磁盘爆红不再被误判为 CPU 过载（`capacity`、`doctor`）。
- **目的 × 多维资源统一内核**：支持 `deadline_sprint`、`expiring_harvest`、**`attention_first`**（保护人类注意力/耐心的“说人话”模式）、`budget_strict`、`specialty_conserve`（特种稀缺配额 `pre_spend_rehearsal` 预演门）与 `auto`。可直接体验 [`examples/sample_multimodal_tasks.json`](examples/sample_multimodal_tasks.json)！
- **独立 CAS 代际围栏 Swarm Governor**：无 TTL 防脑裂、`dispatch_unknown` 三重屏障、统一 30m/50m 监控。
- **Stage -1 目标对齐与反 Goodhart**：`goal_contract.v1`、`GR01`–`GR12`、只读 L1 锚点抓取。
- **顺手体验套件**：`doctor`、`plan --dry-run`（爆炸半径预演卡）、`explain`、`verify-scope`（0-token `git diff` 越权核查）、`report --card`。

想接入 Cursor / Windsurf / Aider / Roo Code / Kimi？欢迎提交 [Adapter 需求模板](.github/ISSUE_TEMPLATE/adapter_request.md) 或 PR！

它把**两种诉求都做成第一公民模式**：

- **Mode A — `speed`（极速赶工 / Endless Quota）**：*“我额度充裕，我就是急、没时间了。”* 以**最短墙钟时间（Minimum Makespan）**为目标，按关键路径 + LPT 满血编排，支持 `--endless-quota`（无需准备 `census.json`），30 秒先点起 Wave-0，同时严守本机 CPU/RAM/磁盘、写集防撞与质量门红线。
- **Mode B — `quota`（临期吃满 / 物尽其用）**：*“订阅额度快重置了，不想白白浪费。”* 叠加重置倒计时、EV/WSJF 收益排序、峰谷避峰、**30m/50m 防 Prompt Cache 过期动态区间监控（`pace`）**、碎窗零风险高复利捡漏（`suggest-fillers`）与回本战报（`report`）。

---

## 架构流程

```mermaid
flowchart LR
    T["tasks.json"] --> QS["quickstart (&lt;0.5s)<br/>Wave-0 先锋 (<=40% 余量)"]
    QS -->|"轨道 A：立刻开跑"| W0["1-4 个零冲突高收益任务"]
    QS -->|"轨道 B：并行全盘精算"| CAP["capacity (&lt;200ms)<br/>CPU / 内存 / Swap / 磁盘 / 吃核进程"]
    QS --> PROF["profile<br/>P25/P50/P75/P90 与长尾比"]
    QS --> CEN["census (按需)<br/>Codex / Claude / Gemini / API"]
    W0 -->|"--running-tasks"| PLAN["plan (6 门并行引擎)<br/>--mode speed | --mode quota"]
    CAP --> PLAN
    PROF --> PLAN
    CEN --> PLAN
    PLAN -->|"P0-BURST / P1-WAVE / P2-FILLER / HOLD"| RUN["并发执行"]
    RUN --> PACE["pace (30m / 50m)<br/>零 Token 巡检 + 缓存保活"]
    PACE -->|"UNDER_BURNING"| FIL["suggest-fillers<br/>碎窗零风险高复利捡漏"]
    FIL --> PLAN
    RUN --> REP["report<br/>挽救临期额度 + ROI 战报"]
    REP -->|"--append-ledger (脱敏)"| PROF
```

---

## 四大核心支柱

1. **极速点火 · 最短墙钟时间**
   - `quickstart` **<0.5s** 完成本机探测与先锋筛选，**30 秒内先启动 Wave-0**，避免“分析 5 分钟、任务 0 启动”。
   - `plan --mode speed --endless-quota` 按**关键路径下游 P90 + LPT** 压短总交付时间，无额度账本也能直接开冲。
   - `profile` 自动剔除挂机间隙并区分 **Fast / Tail 双道**，长任务不堵死短任务。

2. **安全稳定 · 绝不卡死本机或撞文件**
   - `capacity` **<200ms** 实时读取 macOS/Linux 物理核数、有效负载（`0.6*load1 + 0.4*load5`）、可用 RAM、Swap、磁盘余量（**18 GB 硬底线**）及单进程吃满 CPU（`>= 150%`）。
   - 预留 **20% CPU + 15% RAM + 18 GB 磁盘**；本机 `high`/`critical` 时自动建议溢流至远端池。
   - **6 道并行硬门**：① 目标与红线（`NO_RESET_FOREVER`、不碰 holdout/密钥），② `gates_mounted` 硬门前置，③ 写集/读后写/验证锁/人工审阅并发冲突（含 `--running-tasks` 锁住 Wave-0），④ DAG 与环检测，⑤ `p90 + queue_wait_p90 <= fit_limit`，⑥ 本机余量、档位完整性（`T1/T2` 不降档、`T4` 不浪费旗舰）及峰谷避峰（`quota` 模式）。
   - 429 退避统一建议 **`0.8x`**（连续 10 次成功恢复），拒绝腰斩式 `0.5x`。

3. **物尽其用 · 全球通用“有什么用什么”**
   - 默认直接盘点本地 **Claude Code / Codex CLI / Gemini CLI & Antigravity** 以及任意 `--pools-json` 自定义池，**不预设任何私有队列或桌面工具**。
   - **动态区间监控与缓存保活（`pace`）**：建议用**零 Token 定时脚本**每 **30 分钟**（临近重置或速率漂移）或 **50 分钟**（稳态巡检）跑一次 `census + pace`，仅在偏离目标（`UNDER_BURNING_RAMP_UP` / `OVER_BURNING_THROTTLE` / `POOL_STALLED_REBALANCE` / `RESET_DETECTED`）或缓存保活点唤醒动态监控 Session。
     > **防 Prompt Cache 丢失提示**：尽量**不要设成 60 分钟一次**！不少服务商的 Prompt Cache TTL 在 1 小时附近，卡在 60m 巡检很容易刚好触发缓存过期重建。
   - **储备额度切道提示（`fallback_hints`）**：任一 CLI 池触及/逼近储备线（`usable_pct <= 15%`）时输出轻量提示（零子进程、不默认打包桌面通道），提醒可按需分流。
   - **碎窗高复利捡漏（`suggest-fillers`）**：只读扫描目录结构（测试缺口、大文件、文档缺口、整数 TODO/FIXME 计数，绝不输出代码正文或密钥），生成零合并风险、随停随收的 `P2-FILLER` 任务并可直接喂给 `plan`；若无高价值候选，明确建议**“宁可留白，不造代码垃圾山”**。

4. **可复盘 · 越用越准**
   - `report` 统计挽救临期额度（Saved from Expiry）、完成率 vs 浪费率、EV 兑现率以及真实 vs 预测 P50/P90 校准误差。
   - `--append-ledger` 把脱敏后的纯数值真实耗时追加回历史账本（自动哈希去重），直接喂回 `profile --custom-jsonl`，越跑越准。

---

## CLI 速查表（12 个子命令 · 纯标准库）

统一建议使用 `PYTHONDONTWRITEBYTECODE=1 python3 -B`，保持仓内 `0` 个 `__pycache__`。

| 子命令 | 功能 | 常用参数 |
| :--- | :--- | :--- |
| `capacity` | 正交 2D（`compute` × `disk`）本机余量与并发上限（`<200ms`） | `--disk-floor-gb 18`, `--format md\|json\|both` |
| `doctor` | 环境、CLI、授权存在性、防休眠与 XDG 目录体检（`<300ms`） | `--format md\|json\|both` |
| `quickstart` | Stage-0 Wave-0 点火（`<0.5s`）+ 可选 Stage -1 锚点抓取 | `--tasks`, `--mode speed\|quota`, `--harvest off\|fast` |
| `census` | 多池额度/重置盘点 + 储备切道提示 `fallback_hints` | `--pools-json`, `--reserve-pct 10`, `--skip-local`, `--remote-cli` |
| `profile` | 历史耗时分布建模（剔除挂机间隙） | `--sources codex,claude,antigravity`, `--custom-jsonl` |
| `plan` | 6 门编排 + 统一 `q/head` 资源内核 + `GR01`–`GR12` | `--mode speed\|quota`, `--resource-profile`, `--resource`, `--dry-run`, `--goal-contract` |
| `explain` | 零泄露输出单任务统一资源调度理由 | `--tasks`, `--task-id`, `--profile`, `--resource` |
| `verify-scope` | 0-token `git diff` 核查是否越权修改 `write_scope` 外文件 | `--repo`, `--write-scope`, `--max-diff-lines`, `--strict` |
| `suggest-fillers` | 碎窗零风险高复利捡漏生成器 | `--repo .`, `--window-min 25`, `--tier flagship\|standard\|lean` |
| `pace` | 燃速监控 + `60m->50m` 防缓存悬崖钳制 + 滞后/空烧检测 | `--prev-census`, `--curr-census`, `--allow-cache-cliff`, `--delivery-ratio` |
| `report` | 冲刺回本战报、`output_contract` 防假完成、加锁账本与 `--card` | `--outcomes`, `--append-ledger`, `--artifacts-dir`, `--card` |
| `governor` | 纯 CAS 代际围栏 Swarm 总管控制面（无 TTL 防脑裂） | `decide\|init\|apply\|status\|handoff`, `--run-dir`, `--wait 0..3000` |

---

## 快速上手

```bash
git clone https://github.com/B1lli/swarm-it.git
cd swarm-it
S="skills/swarm-it/scripts/swarm_it.py"

# 1) 极速赶工 / 无限额度模式（无需 census.json！）
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" quickstart --tasks examples/sample_tasks.json --mode speed --format md
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" plan --tasks examples/sample_tasks.json --mode speed --endless-quota --auto-capacity --format md

# 2) 临期额度吃满模式
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" census --skip-local --pools-json examples/sample_pools.json --format json --out-json /tmp/census.json
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" plan --tasks examples/sample_tasks.json --mode quota --census /tmp/census.json --auto-capacity --format md
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" suggest-fillers --repo . --window-min 25 --tier flagship --format md
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" pace --prev-census /tmp/census.json --curr-census /tmp/census.json --elapsed-min 30 --format md
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" report --outcomes examples/sample_outcomes.jsonl --before-census /tmp/census.json --format md

# 3) 非代码 / 多模态示例（充裕文本 + 稀缺视频 + 人类注意力保护）
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" plan --tasks examples/sample_multimodal_tasks.json \
  --endless-quota --resource-profile attention_first \
  --resource agent_quota:text=90/100,unlimited=true \
  --resource specialty_tokens:video=20/100,floor=10,kind=consumable,unit=sec \
  --resource human_attention=12/30,kind=cognitive_budget,unit=min \
  --resource human_patience=6/15,kind=cognitive_budget,unit=min --format md
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" explain --tasks examples/sample_multimodal_tasks.json \
  --task-id render-hero-video --profile attention_first \
  --resource agent_quota:text=90/100,unlimited=true \
  --resource specialty_tokens:video=20/100,floor=10,kind=consumable,unit=sec \
  --resource human_attention=12/30,kind=cognitive_budget,unit=min \
  --resource human_patience=6/15,kind=cognitive_budget,unit=min --format json
```

### 可选步骤：远端 / 自定义资源盘点

仅当你自己维护了兼容 `<cli> quota status` JSON 输出的外部队列/节点工具时，才通过环境变量按需接入：

```bash
export SWARM_IT_REMOTE_CLI="/path/to/your-queue-cli"
PYTHONDONTWRITEBYTECODE=1 python3 -B "$S" census --pools-json pools.json
```

未设置时，`census` 会静默跳过该步骤，零报错、零多余警告。

---

## 跨平台一键安装为 Agent Skill

```bash
git clone https://github.com/B1lli/swarm-it.git /tmp/swarm-it

# Antigravity
mkdir -p ~/.gemini/config/skills && cp -R /tmp/swarm-it/skills/swarm-it ~/.gemini/config/skills/

# Claude Code
mkdir -p ~/.claude/skills && cp -R /tmp/swarm-it/skills/swarm-it ~/.claude/skills/

# Codex CLI
mkdir -p ~/.codex/skills && cp -R /tmp/swarm-it/skills/swarm-it ~/.codex/skills/

# Gemini CLI
mkdir -p ~/.gemini/skills && cp -R /tmp/swarm-it/skills/swarm-it ~/.gemini/skills/

# OpenClaw
mkdir -p ~/.openclaw/skills && cp -R /tmp/swarm-it/skills/swarm-it ~/.openclaw/skills/

rm -rf /tmp/swarm-it
```

---

## 安全与脱敏承诺

- **零第三方依赖**：纯 Python 3.9+ 标准库；CI 自动执行 `tests/test_public_sanitization.py` 硬拦截个人路径、内部代号、私有词汇与密钥。
- **只读扫描**：`profile` 与 `suggest-fillers` 绝不输出 Prompt、源码正文、密钥或本机绝对路径；自动跳过 `.env`、`*.pem`、`*.key`、`*secret*`、`holdout/`。
- **安全红线**：`NO_RESET_FOREVER`、默认 `authorized_paid: false`、过时 `reset_at` 自动标 `stale`、磁盘 `18 GB` 硬底线。

## 本地测试

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```

## 开源协议

[MIT](LICENSE) © 2026 B1lli
