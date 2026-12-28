<div align="center">

<img src="assets/logo.svg" alt="Compaction Guard" width="88" height="88" />

# Compaction Guard

[English](README.md) | **简体中文**

### 别再对着「3 分钟不出第一个字、压缩完就失忆」的长对话干瞪眼了。

**专为 Antigravity 长对话打造的零依赖上下文守护 & 固定版本无损接力插件。**

[![Release](https://img.shields.io/github/v/release/Riho-He/antigravity-compaction-guard?style=flat-square&color=2A5E76)](https://github.com/Riho-He/antigravity-compaction-guard/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Riho-He/antigravity-compaction-guard/ci.yml?style=flat-square&label=CI)](https://github.com/Riho-He/antigravity-compaction-guard/actions)
[![Stars](https://img.shields.io/github/stars/Riho-He/antigravity-compaction-guard?style=flat-square&color=f59e0b)](https://github.com/Riho-He/antigravity-compaction-guard/stargazers)
![Python](https://img.shields.io/badge/python-3.9%2B%20%E7%BA%AF%E6%A0%87%E5%87%86%E5%BA%93-0ea5e9?style=flat-square)
![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-475569?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-3b82f6?style=flat-square)

[10 秒安装](#安装指南) · [60 秒自测出图](#60-秒用自己的真实日志验货纯只读--一键出分享卡) · [真机日志实证](#全是真机日志硬核数据不是拍脑袋的演示) · [命令与配置参考](docs/REFERENCE.md)

</div>

---

<p align="center">
  <img src="assets/hero-ttft-comparison.svg" alt="Compaction Guard 真实长对话首字延迟悬崖与收益对比图" width="100%" />
</p>

### 一眼看清真实收益（3,034 轮真实长会话 · 8.35 亿输入 Tokens）

| **`196.8 s` → `8.8 s`** | **`狂省 ~2.9 小时`** | **`340` → `0` 次失忆重读** | **`1.73 ms` P99 · `98.25%` 零打扰** |
| :---: | :---: | :---: | :---: |
| 告别 3 分钟+ 冷缓存首字假死，一键回到 `0–100k` 极速响应区 | 10 条 500k+ 真实会话覆盖耗时 **−16.4%**（`1,047.6m → 875.4m`） | 替代 21 次内置压缩（72s 卡顿 + 平均每次重读 16.2 个文件），精准固化上下文 | 纯 Python 标准库、`1.10 ms` P50 钩子开销、零第三方依赖、零云端上传 |

---

## 安装指南

**环境要求**：Antigravity Desktop（已在 `2.37.0` 全流程实测）、macOS、Linux 或 Windows、Python `3.9+`（纯标准库，无需 `pip install`）。

### 方式一：发一句话给 Antigravity 自动安装（最快）

```text
帮我把 https://github.com/Riho-He/antigravity-compaction-guard 克隆安装到 ~/.gemini/config/plugins/compaction-guard，并运行 python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/guard.py --self-check 验证。
```

### 方式二：终端一行命令安装

**macOS / Linux：**

```sh
git clone --depth 1 https://github.com/Riho-He/antigravity-compaction-guard.git ~/.gemini/config/plugins/compaction-guard && python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/guard.py --self-check
```

**Windows（PowerShell）：**

```powershell
git clone --depth 1 https://github.com/Riho-He/antigravity-compaction-guard.git "$HOME\.gemini\config\plugins\compaction-guard"; python -B "$HOME\.gemini\config\plugins\compaction-guard\scripts\guard.py" --self-check
```

随后在 Antigravity 中打开 **Customizations → Installed**，启用 **Compaction Guard** 并开启新对话即可。如果只想先在单个项目中试用，可将同一目录安装到 `<workspace>/.agents/plugins/compaction-guard`。5 分钟桌面端验活记录见 [docs/LIVE_HOST_VERIFICATION.md](docs/LIVE_HOST_VERIFICATION.md)（[Antigravity 插件文档](https://antigravity.google/docs/plugins) · [Hook 规范](https://antigravity.google/docs/build-plugins)）。

<details>
<summary><strong>进阶：从 Release ZIP / 本地源码原子安装与校验（CI 自动验证）</strong></summary>

升级前请关闭 Antigravity、备份 `~/.antigravity-anchors`，先执行下文的“保留历史卸载”，再安装新版本（脚本默认拒绝覆盖已有目录，并校验 `plugin.json` 版本为 `1.6.0`）。在解压后的 `v1.6.0.zip` 或本地仓库目录执行（或设置 `RELEASE_DIR` 为其绝对路径）：

```sh
(
  set -eu
  src=${RELEASE_DIR:-"$PWD"}
  plugin="$HOME/.gemini/config/plugins/compaction-guard"
  python3 -B -c 'import json,sys; from pathlib import Path; m=json.loads(Path(sys.argv[1]).read_text()); sys.exit(0 if (m.get("name"),m.get("version"))==("compaction-guard","1.6.0") else "Expected Compaction Guard 1.6.0")' "$src/plugin.json"
  if [ -e "$plugin" ] || [ -L "$plugin" ]; then echo "Install destination already exists" >&2; exit 1; fi
  mkdir -p "$HOME/.gemini/config/plugins"
  stage=$(mktemp -d "$HOME/.gemini/config/plugins/.compaction-guard-install.XXXXXXXX")
  trap 'if [ -d "$stage" ]; then rm -r -- "$stage"; fi' EXIT
  cp -R "$src/assets" "$src/scripts" "$src/skills" "$src/rules" "$src/tests" "$src/tools" "$src/docs" "$src/.github" "$stage/"
  cp "$src/plugin.json" "$src/hooks.json" "$src/README.md" "$src/README.zh-CN.md" "$src/LICENSE" "$src/SECURITY.md" "$src/CHANGELOG.md" "$src/.gitignore" "$stage/"
  python3 -B -c 'import os,sys; os.rename(sys.argv[1],sys.argv[2])' "$stage" "$plugin"
)
```

运行内置自检（成功时返回 `"version": "1.6.0"` 且 `"ok": true`）：

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -W default "$HOME/.gemini/config/plugins/compaction-guard/scripts/guard.py" --self-check
```

</details>

---

## 每个重度 Antigravity 用户都会踩的坑

| 没装 Compaction Guard | 装了 Compaction Guard |
| --- | --- |
| 对话不知不觉涨过 **300k–400k tokens** —— **首字延迟（TTFT）P90 直接拉长到 81 秒**（比低水位慢 **3.4 倍**），发完消息只能干等。 | **98.25% 的轮次完全静默零打扰**（进程内 Hook 耗时中位数仅 **`1.10 ms`**），上下文健康时几乎感觉不到它的存在。 |
| 离开电脑超过 **30 分钟**回来继续聊，缓存命中率中位数直接掉成 **`0.0%`** —— `200k+` 冷重放首字 P90 飙到 **`196.77 秒`（干等超过 3.2 分钟才吐第一个字）**。 | 在 **`260k` 水位** / **`300k` 悬崖**拐点前精准提醒（还可按需开启 `30 分钟` 空闲缓存与切换模型预警），把昂贵的冷 Prefill 扼杀在摇篮里。 |
| 硬扛到触发内置压缩，先卡死 **72 秒**，上下文被砍到 `39k`，接下来 25 轮里 Agent 被迫**把看过的文件再重读 16 遍**，既费钱又丢细节。 | 一句 **`/handoff`** 立刻生成 **SHA-256 固定版本的五段式交接笔记**（存放在仓库外），秒开干净继承会话——点进去直接以 `0–100k` 满血速度（首字 P50 **`8.83 s`**）无缝接着干。 |
| 随手写的 `HANDOFF.md` 污染 Git 仓库、容易漏出密钥、旧会话一改就把交接内容覆盖坏，网络抖动一下还会建出一堆重复会话。 | **数据库级崩溃安全**：私有 `0700`/`0600` 目录（`~/.antigravity-anchors`）、内置密钥脱敏、快照不可篡改、已激活目标防覆盖保护、手动新会话默认绝对干净。 |

---

## 全是真机日志硬核数据（不是拍脑袋的演示）

以下数据结合了自带只读脚本 [`scripts/benchmark_my_logs.py`](scripts/benchmark_my_logs.py) 与宿主原生步级 TTFT 遥测，覆盖完全相同的 **10 条真实 500k+ Antigravity 长会话（共 3,034 轮、8.35 亿输入 tokens、21 次内置压缩）**：

### 1. 上下文膨胀带来的首字（TTFT）与响应断崖

| 上下文区间 | 轮数 | 缓存命中率 | 原生首字 TTFT P50 | 原生首字 TTFT P90 | 单轮耗时 P50 / P90 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `0–100k` | 376 | 85.8% | **8.83 s** | **23.63 s** | 12.0 s / 35.0 s |
| `100–200k` | 680 | 91.5% | 9.68 s | 56.80 s | 15.0 s / 72.3 s |
| `200–260k` | 394 | 94.8% | 11.81 s | 53.11 s | 18.0 s / 66.8 s |
| `260–300k` | 230 | 95.7% | 11.41 s | 46.36 s | 19.0 s / 58.0 s |
| `300–400k` | **632** | 96.1% | **12.74 s** | **65.31 s** | **20.0 s / 88.8 s** |
| `400k+` | **722** | 95.0% | **13.83 s** | **81.08 s** | **22.0 s / 116.3 s** |

- **首字等待（TTFT）是长对话变卡的头号元凶**：`400k+` 原生首字 P90 飙升至 **`81.08 s`**（`0–100k` 的 **3.4 倍**），单单等第一个字就吃掉了整轮等待时间的 **60%–75%**。
- **大上下文撞上冷缓存简直是灾难**：`200k+` 遇冷缓存（`<20%` 命中，`n=60`）时，**首字 P50 暴涨 2.6 倍（`12.55 s → 33.21 s`），首字 P90 飙到 `196.77 s`（干等超过 3.2 分钟不出第一个字）**；其中 `300–400k` 区间冷缓存首字中位数高达 **`56.69 s`**（热缓存 `12.61 s` 的 **4.5 倍**）。
- **大样本一致印证**：在全量 379 条历史会话（**13,443** 步原生 TTFT 样本）中曲线完全一致（`0–100k` P50 `7.61 s` / P90 `31.22 s` → `400k+` P50 `13.13 s` / P90 `76.30 s`；`200k+` 冷缓存首字 P90 **`193.02 s`**）。

### 2. 30 分钟 KV-Cache 断崖与内置压缩“失忆症”

| 空闲间隔 | 样本数 | 命中率中位数 | 冷重放率（`<20%` 命中） |
| --- | ---: | ---: | ---: |
| `0–1 分钟` | 2,103 | 98.6% | 0.4% (9/2,103) |
| `1–5 分钟` | 679 | 98.2% | 3.8% (26/679) |
| `5–15 分钟` | 108 | 98.6% | 22.2% (24/108) |
| `15–30 分钟` | 30 | 98.2% | 16.7% (5/30) |
| `30 分钟以上` | 53 | **0.0%** | **62.3% (33/53)** |

- 活跃期（`30 分钟`内）缓存命中率中位数稳在 **`98.2%–98.6%`**；一旦空闲超过 **30 分钟**，中位数直接归 **`0.0%`**，**`62.3%`**（`33/53`）触发全量冷重放。
- **21 次内置压缩**中，停顿中位数 **`72.0 s`**、上下文暴跌至 **`39,249` tokens**，Agent 在压缩后 25 轮内被迫**重读已看过的文件高达 `340` 次（平均每次压缩重读 `16.2` 次）**；仅 `read_file` 一项就制造了 **`68.8%`** 的工具输出膨胀（`run_command` 15.7%、搜索类工具 5.9%，前三合计 **90.4%**）。

### 3. 用插件前 vs 用插件后（10 条会话、3,034 轮严格回放）

使用严格反事实模型回放上述 10 条会话（`idle-relay` 对比 `keep`，强制计入交接后首轮冷重放、笔记起草与重读开销）：

| 指标维度 | 用插件前（`keep` 基线） | 用插件后（`idle-relay` 回放） | 实际效果 |
| --- | ---: | ---: | --- |
| 原生首字等待（TTFT 实测） | `400k+` P90 `81.08 s` · `200k+` 冷缓存 P90 `196.77 s` | 交接回 `0–100k` 极速区（P50 `8.83 s` / P90 `23.63 s`） | 彻底绕开 300k+ 长尾与 3 分钟级冷重放假死 |
| 覆盖工具间隔 + 准备耗时 | 1,047.6 分钟 | 875.4 分钟 | **−16.4%**（**省约 172.3 分钟 ≈ 2.9 小时**） |
| 有效 Token 成本（@25% 缓存价 `eff25`） | 基线 | 基准档（90% 命中）：**−19.7%**（`+52.3M`） | 激进档（98% 命中）：净省 **`+87.3M`** |
| 有效 Token 成本（@10% 缓存价 `eff10`） | 基线 | 激进档（98% 命中）：**−16.8%**（`+34.6M`） | 基准档（90% 命中）：`+3.2%`（`−4.7M`）\* |
| 回本轮次（`eff10`） | — | **9 / 10 会话**在会话内回本 | 中位 **第 4 轮**（基准）/ **第 3 轮**（激进） |
| 内置压缩中断与失忆 | 21 次卡顿（中位 `72 s`）、**340 次**文件重读 | 结构化五段式固定版本交接 | 保留精确文件路径、失败项与下一步，告别失忆重读 |
| Hook 运行开销与打扰率 | — | P50 **`1.10 ms`** / P99 **`1.73 ms`** | **98.25%** 轮次零打扰（触发 `53 / 3,034`） |

> \* **不注水的透明口径**：首字断崖、`30 分钟+` 缓存归零、`72 s` 压缩卡顿与 `340` 次压缩后重读均来自真实 3,034 轮历史日志直接观测；“用插件后”的降幅来自 `benchmark_my_logs.py` 的反事实回放估算，并非服务商账单或受控 A/B 实验。低缓存价（`@10%`）下基准档出现 `+3.2%`，仅因该档位人为把交接后命中率压低到 `90%`（低于该批会话真实 `98.2%–98.6%` 的活跃命中率）；在贴近实测的 `98%` 档位下同样净省 **16.8%**（`+34.6M eff10`），而保守档（`70%` 命中）或极短会话可能无法回本。运行 `python3 -B scripts/benchmark_my_logs.py example --matrix-json` 可看内置 6 轮三档敏感性矩阵，或者**直接用下文命令 60 秒生成你自己的脱敏实测报告卡**。

---

## 60 秒用自己的真实日志验货（纯只读 + 一键出分享卡）

别只听我们说——装好插件后，**直接复制下面这段 Prompt 发给 Antigravity**，即可在纯只读、不触碰任何对话正文的前提下，用你自己的历史长会话跑出「用插件前 vs 用插件后」实测报告，并自动导出**隐私安全、可直接发帖分享的 Markdown / SVG 成绩单**（零对话正文、零本机路径、零模型名、零会话 ID）。

> **欢迎晒出你的实测卡！** 把脱敏后的 Markdown 对比表或 SVG 卡片发到本仓库的 **GitHub Discussions / Issues**，一起对比不同工作流下的收益并校准默认阈值。

```text
我刚刚安装了本地插件 ~/.gemini/config/plugins/compaction-guard/。
请用插件自带的纯只读脚本 ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py，帮我用我自己过往的真实长会话做一次「用插件前 vs 用插件后」的实测评估，并严格遵守隐私边界（只输出聚合统计指标，不要读取或打印任何对话正文、源码、密钥或业务数据）。

请按以下 3 步执行：

1. 先只读列出我本机压缩次数最多、上下文最长的 Top 12 会话元数据清单（仅展示排名、压缩次数、峰值上下文、轮数、日期和 ID），运行：
   python3 ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py list --top 12
   列出来后先停下来让我确认要测哪几条（例如我回复“测前 5 条”或指定 ID）。

2. 等我确认授权具体会话 ID 后，仅针对我指定的 ID 运行完整回放并生成脱敏分享报告卡：
   python3 ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py analyze --cids <我授权的ID列表> --card-md /tmp/compaction-guard-card.md --card-svg /tmp/compaction-guard-card.svg

3. 根据跑出的真实数据，给我输出一份简洁的【用插件前 vs 用插件后】对比表，并结合我的数据判断默认的 260k / 70k / 30m TTL 参数需不需要针对我的习惯微调。
```

也可以直接在终端手动执行 `scripts/benchmark_my_logs.py`：

```sh
# 1. 只读列出本机压缩最多 / 上下文最长的 Top 12 会话元数据
python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py list --top 12

# 2. 对指定会话 ID 运行回放并导出隐私安全的 Markdown + SVG 分享卡片
python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py analyze --cids <ID1> <ID2> --card-md benchmark-card.md --card-svg benchmark-card.svg

# 3. 无需本地日志，直接查看内置 6 轮敏感性矩阵
python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py example --matrix-json
```

---

## 日常使用

在 Antigravity 对话中可直接使用以下命令与流程：

| 命令 / 场景 | 作用 |
| --- | --- |
| `/handoff` | 生成五段式交接笔记、固化 SHA-256 快照，并创建一个 **idle（空闲）** 继承会话及可点击跳转链接（零自动模型调用）。 |
| `/handoff save` | 仅在本地保存或更新私有交接笔记，不创建新会话。 |
| `/handoff resume` | 列出当前工作区的历史交接任务，供你选择并恢复指定版本。 |
| 源会话补充刷新 | 目标会话尚未启动时就地更新；若目标会话已活跃，则保留其已交付版本，并把新补充内容存为独立的 `followup_digest`。 |

> 自动续跑模式（`--mode continue`）默认关闭，需在策略中显式开启并由用户授权，开启后会向宿主配置的模型发送指令与摘要引用（会产生正常模型用量）。
>
> **Agent 调用优先使用文件参数：** AI Agent 执行 `/handoff` 时，`skills/handoff/SKILL.md` 会要求先通过结构化写文件工具（如 `write_file`）将五段式交接草稿和续跑指令写入临时 UTF-8 文件（例如 `<artifactDir>/scratch/`），再在命令中仅传入 `--anchor-file`、`--continue-prompt-file` 或 `anchor.py write --file` 路径，避免把自然语言塞进 shell heredoc 或 inline `--continue-prompt` 字符串而误触发宿主静态命令安全扫描器。直接 `stdin` 与 `--continue-prompt` 仍保留用于手动终端调用。

<details>
<summary><strong>本地离线体验（无需调用模型）</strong></summary>

下面这段命令会在临时目录里写入一条合成交接笔记、提取摘要并从无关目录读回验证，结束后自动清理临时目录：

```sh
(
  set -eu
  umask 077
  anchor="$HOME/.gemini/config/plugins/compaction-guard/scripts/anchor.py"
  demo=$(mktemp -d "${TMPDIR:-/tmp}/compaction-guard-demo.XXXXXXXX")
  trap 'rm -r -- "$demo"' EXIT
  mkdir "$demo/work" "$demo/other"
  python3 -B "$anchor" write --workspace "$demo/work" --task quick-start > "$demo/receipt.json" <<'NOTE'
## 1. Goal and constraints
Verify recovery of a synthetic handoff.
## 2. Changed files and symbols
No project files changed.
## 3. Open failures and checks
The successor must read this exact revision.
## 4. Rejected approaches
Reading the latest task head would lose the revision guarantee.
## 5. Next steps and active files
Report the marker violet-cedar.
NOTE
  digest=$(python3 -B -c 'import json,sys; r=json.load(sys.stdin); assert r["ok"] and r["revision"]==1; print(r["digest"])' < "$demo/receipt.json")
  cd "$demo/other"
  python3 -B "$anchor" read-ref "$digest" --workspace "$demo/work" > "$demo/recovered.json"
  python3 -B -c 'import json,sys; r=json.load(sys.stdin); assert r["ok"] and r["digest"]==sys.argv[1] and "violet-cedar" in r["body"]; print("Recovered revision", r["revision"], r["digest"])' "$digest" < "$demo/recovered.json"
)
```

</details>

---

## 按基础设施标准打磨，而非玩具脚本

- **SHA-256 固定版本交接（`/handoff`）**：每次交接固化一份五段式精简笔记（目标与约束、已改文件与符号、未解失败与检查、已否决方案、下一步与活跃文件），继承会话按精确快照摘要读取——旧会话后续怎么改，都**绝不会**篡改新会话已经拿到的版本。
- **活跃目标防覆盖 & 崩溃安全接力**：调用本地 `ConversationService` 前先持久化派发意图，哪怕宿主在创建中途断连或响应丢失，重试也能精准对账恢复、绝不建出一堆重复会话；刷新等待中的目标就地更新，刷新已活跃目标则锁定原已交付版本不变，把补充内容拆成独立 `followup_digest` 交付。
- **手动新会话绝对干净 & 有界重试**：你自己新建的无关对话绝不会被错误注入历史交接；已绑定的继承会话最多重提 3 次（间隔 ≥ 60 秒），且仅在命令以退出码 `0` 验证输出后才记为已确认。
- **纯标准库零依赖、隐私铁壁**：Python 3.9+ 纯标准库（0 第三方包，无需 `pip install`），数据存放在仓库外 `~/.antigravity-anchors`（`0700` 目录 / `0600` 文件），内置常见密钥自动脱敏、策略损坏自动熔断、零云端遥测。

**最适合**：跨多轮、跨会话的深度开发、排障或研究任务，追求快首字与无损上下文接力。**不必安装**：随手问两句就结束的短对话，或禁止本地留存任务摘要的环境。底层私有存储依赖 POSIX 目录描述符与文件锁（支持 `macOS` / `Linux`，原生 Windows 支持已规划至 `v1.6.0`）。

---

## 架构与投递保障

```mermaid
flowchart LR
    T[对话日志 Transcript] --> H[PreInvocation Hook]
    H --> P[策略评估与去重]
    P -->|触发提醒| A[Agent 起草五段式笔记]
    A --> S[私有版本快照与持久化操作记录]
    S -->|创建或对账| C[本地 ConversationService]
    C --> B[绑定继承会话与精确摘要]
    B --> R[继承会话读取对应版本]
```

```mermaid
stateDiagram-v2
    [*] --> Saved
    Saved --> Dispatching: 先持久化派发意图
    Dispatching --> Bound: 确认目标会话
    Dispatching --> Unknown: 响应丢失
    Unknown --> Bound: 按原操作对账恢复
    Unknown --> Unknown: 结果仍不明确
    Bound --> Offered: 会话启动或下次调用推送
    Offered --> Offered: 有界重试（最多3次/间隔≥60s）
    Offered --> Read: 匹配读取并确认
```

- **纯决策核心 + 轻量 I/O 外壳**：校验、SHA-256 摘要、版本冲突和幂等状态机集中在 `scripts/relay_core.py`（受 AST 导入白名单门禁保护）；锁管理与本地回环 RPC 由接力适配层负责。
- **稳定会话快路径**：默认策略且日志未变化的稳定会话走 `PreInvocation` 懒入口快路径（进程内中位耗时 `1.10 ms`；32 MiB 合成日志完整子进程暖调用在 Python 3.14 上约 `28 ms`、Python 3.9 上约 `69 ms`）；一旦出现新日志、待读绑定、自定义策略或到期维护，自动切回完整处理器。
- **精确投递与确认**：推送的读取命令自带插件脚本绝对路径和源工作区参数，在任意工作目录均可执行；仅当命令验证绑定并正常输出（退出码 `0`）时才记录确认。完整命令与错误码定义见 [docs/REFERENCE.md](docs/REFERENCE.md)。

---

## 配置与隐私

私有数据默认保存在 `~/.antigravity-anchors`（POSIX 下目录权限 `0700`、文件权限 `0600`；Windows 下依托 NTFS 用户私有目录，配合重解析点拒绝与 `msvcrt` 文件锁）。如需调整阈值或开关，可在 `~/.antigravity-anchors/policy.json` 中覆盖常用项：

| 配置项 | 默认值 | 说明 |
| --- | ---: | --- |
| `t_max` | `260000` | 一级上下文水位提醒阈值（输入 + 缓存读取 tokens）。 |
| `t_cliff` | `300000` | 二级延迟悬崖升级告警阈值。 |
| `max_ckpts` | `3` | 首次连续检查点提醒阈值。 |
| `enable_idle_ttl_alert` | `false` | 按需开启空闲缓存失效提醒（配合 `ttl_sec` = `1800s` 与 `t_ttl_ctx` = `150000`）。 |
| `enable_model_switch_alert` | `false` | 按需开启切换模型/推理档位提醒（配合 `t_model_ctx` = `120000`）。 |
| `auto_relay` | `true` | 允许在用户授权范围内自动执行 idle 交接。 |
| `auto_continue` | `false` | 允许在用户授权范围内自动续跑。 |

当 `policy.json` 不存在时自动使用默认值；若配置文件损坏、含重复键、存在符号链接、权限过宽或显式指定的 `COMPACTION_GUARD_POLICY_FILE` 缺失，插件会给出明确诊断并自动熔断关闭自动接力，直到配置修复。旧配置项 `binding_gc_max_age_days` 已退役，绑定与回执不再按龄过期。

完整配置项、错误码及安全隐私边界详见：[docs/REFERENCE.md](docs/REFERENCE.md) · [SECURITY.md](SECURITY.md)。

---

## 卸载

<details>
<summary><strong>卸载插件（可选保留或彻底清除历史数据）</strong></summary>

**仅卸载插件、保留历史笔记**（请先在 Antigravity 中禁用插件；脚本会拒绝符号链接或无法识别的目录）：

```sh
python3 -B - <<'PY'
import json, shutil
from pathlib import Path
home = Path.home()
plugin = home / ".gemini/config/plugins/compaction-guard"
if any(p.is_symlink() for p in (plugin, plugin.parent, plugin.parent.parent, home / ".gemini")):
    raise SystemExit("Linked install path: inspect the target manually.")
if plugin.exists():
    if json.loads((plugin / "plugin.json").read_text()).get("name") != "compaction-guard":
        raise SystemExit("Unrecognized install: nothing removed.")
    shutil.rmtree(plugin)
PY
```

**同时彻底删除私有历史数据**（请先完成上述插件卸载并备份重要笔记；脚本在核对属主和目录结构后删除 `~/.antigravity-anchors`）：

```sh
python3 -B - <<'PY'
import os, re, shutil
from pathlib import Path
if os.environ.get("COMPACTION_GUARD_ANCHOR_ROOT") or os.environ.get("COMPACTION_GUARD_STATE_DIR"):
    raise SystemExit("Custom storage configured: inspect its dedicated plugin directory manually.")
store = Path.home() / ".antigravity-anchors"
if store.is_symlink():
    raise SystemExit("Linked store: inspect the target manually.")
if store.exists():
    known = {".bindings", ".relays", ".state", ".state-v4", ".operations", ".snapshots", ".locks",
             ".observations", ".maintenance.lock", "policy.json", ".DS_Store"}
    if store.stat().st_uid != os.getuid() or any(
        p.name not in known and not re.fullmatch(r"[\w.-]+-[0-9a-f]{12}", p.name)
        for p in store.iterdir()
    ):
        raise SystemExit("Unrecognized owner or entries: nothing removed.")
    shutil.rmtree(store)
PY
```

</details>

---

## 开发与验证

在仓库根目录执行：

```sh
# 校验自动生成的 CLI 与配置参考文档
python3 -B -W default tools/generate_reference.py --check

# 运行全量测试（含真实回环 HTTP、Windows 后端单测与洁净室安装/卸载验证）
COMPACTION_GUARD_REQUIRE_HTTP=1 python3 -B -W default -m unittest discover -s tests -v

# 构建确定性发布 ZIP（目标路径须在源码树外）
python3 -B tools/build_release.py ../v1.6.0.zip
```

- **高强度自动化测试**：全量单元测试与 `8/8` 自检零 Warning 通过；CI 矩阵覆盖 `ubuntu-24.04` / `macos-latest` / `windows-latest` × Python `3.9` / `3.11` / `3.13`（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）。
- **真实桌面端验活**：已在 **Antigravity Desktop `2.37.0`**（`macOS 27.2 arm64`）完成全部 5 项实测，记录见 [docs/LIVE_HOST_VERIFICATION.md](docs/LIVE_HOST_VERIFICATION.md)、[docs/MARKETPLACE_SUBMISSION.md](docs/MARKETPLACE_SUBMISSION.md) 与 [CHANGELOG.md](CHANGELOG.md)。

---

## 开源许可

[MIT License](LICENSE) — Copyright (c) 2026 Yingpeng He.
