# search-verify — 给 AI 联网搜索加一道“防幻觉刹车”

> 让 AI 别再把搜索引擎的**二手摘要**直接当成**事实真相**。

---

## 它解决什么痛点？

用 AI 联网查资料时，最常见的“一本正经胡说八道”往往来自这 3 个坑：

1. **把搜索摘要当原文**：搜索引擎返回的几行摘要经常被截断、改写，甚至把旧版本/往年数据和现行信息拼在一起，AI 看完摘要就直接下结论。
2. **张冠李戴与信源失衡**：网页标题看着像，点进去其实是另一个版本或登录墙/人机验证页；或者只认“广义官方”、忽略了高认可度权威平台（如 MDN、主流通讯社、顶级学术库）的独立公信力。
3. **关键数字靠心算**：遇到分项加总、占比、同比/环比增速或技术参数比对时，AI 容易算错或混淆单位/口径。

**`search-verify` 的做法很简单：**
在 AI 准备引用搜索结果之前，强制它走一遍“**拆解断言 → 抓目标原网页 → 核对页面身份 → 逐字/归一化比对原文 → 确定性算术校验 → 双维度信源评级**”流程；拿不到可靠正文，就老实标注“仅摘要未核实”，绝不硬编。

---

## 双维度信源评估（Provenance × Authority）

不再使用单一“官方优先”阶梯，而是从两个正交维度独立打分：

- **一手溯源度（`P1–P3`）**：`P1` 原始一手源（公告/法规/源码/财报/论文原文） / `P2` 有明确溯源的二次整理 / `P3` 无溯源聚合摘要（严禁单独采信）。
- **网站认可度与权威性（`A1–A4`）**：`A1` 顶级权威与高认可度平台（官方权威机构，以及 MDN、主流通讯社、顶级学术库、带可靠引注的权威百科等高公信力网站均归入 `A1`） / `A2` 较强专业认可度来源 / `A3` 一般第三方来源 / `A4` 低可信内容农场。

---

## 适用场景

* **日常检索（`quick` 模式）**：常规技术概念、背景资料、一般新闻事实，拿不到可靠正文时如实标明 `仅摘要未核实`。
* **高风险/高要求核查（`full` 模式）**：法律/监管条文、医疗/财务数据、核心统计指标、关键技术/安全规范、逐字直接引语，强制抓取目标页面、比对原文片段，并执行**独立交叉信息检索与二次确认**。

---

## 全局自动触发门禁（`search-verify-guard` 插件）

仅靠 Prompt/Rule 软约束时，Agent 在复杂任务中容易忘记调用 `search-verify`。本仓库内置了基于 Antigravity Lifecycle Hooks 的全局插件 `plugin/search-verify-guard/`，实现**无论检索是否由用户主动要求，只要调用 `search_web` 即 100% 自动触发**：

* **`PostToolUse` 记账**：捕获每一次 `search_web` 调用、抓取脚本执行及文档写入记录。
* **`PreInvocation` 即时强提醒**：在检索返回后的首次模型推理前，自动注入高优先级 `systemMessage`（单次防抖，不刷屏）。
* **`Stop` 漏标门禁（档位 A）**：模型准备结束回复时自动校验最终回复与本轮写入文档；若调用过检索却未附带 `[P1–P3·A1–A4]` 双维度证据标签（且未声明“本次检索结果未采用”），自动打回一次要求补全（通过 `continuationActive` 杜绝死循环）。
* **全局防记忆幻觉 Rule**：插件自带 `rules/AGENTS.md`，禁止模型跳过检索凭训练记忆直接输出论文、法规、统计数据或软件参数。

---

## 一键部署到本地

**环境要求**：Python 3.9+（纯标准库实现，**零第三方依赖**，无需 `pip install`）。

```bash
# 1. 克隆仓库
git clone https://github.com/phoenixlumity/search-verify.git
cd search-verify

# 2. 预演检查（可选，只预览不修改任何文件）
python install.py --workspace /path/to/your-project --with-rule GEMINI.md --global --with-guard --dry-run

# 3. 一键安装 Skill + 触发规则 + 全局自动触发 Hook 插件（search-verify-guard）
python install.py --workspace /path/to/your-project --with-rule GEMINI.md --global --with-guard
```

* `--global` 同步 Skill 到 `~/.gemini/config/skills/search-verify`；`--with-guard` 安装全局 Hook 插件到 `~/.gemini/config/plugins/search-verify-guard`（自动写入当前 Python 解释器路径，新开对话生效）。
* **安全保障**：不执行整目录删除，只复制白名单内的文件；目标目录已存在时默认拦截提示，需显式 `--force` 才更新；规则以追加方式幂等写入，不覆盖原有配置。

---

## 包含什么？

```text
search-verify/
├── install.py                                    # 跨平台安全一键部署脚本（支持 --with-guard）
├── SKILL.md                                      # AI Agent 通用核验工作流与五条红线
├── plugin/
│   └── search-verify-guard/                      # 全局自动触发 Hook 插件（PostToolUse/PreInvocation/Stop）
│       ├── plugin.json
│       ├── hooks.json
│       ├── rules/AGENTS.md                       # 全局防记忆幻觉与检索自动核验硬规范
│       └── scripts/search_verify_guard.py        # 生命周期门禁脚本
├── rules/
│   └── trigger-rule.md                           # 触发规则片段（配合 GEMINI.md / AGENTS.md 使用）
├── references/
│   └── source-tiers-and-traps.md                 # 双维度信源评分（P1-P3 × A1-A4）与常见污染陷阱
├── scripts/
│   ├── fetch_and_extract.py                      # 网页抓取、重定向追踪与登录墙/验证码识别
│   ├── verify_evidence.py                        # 原文片段比对（quote）、交叉核验与算术校验
│   ├── test_guard_hook.py                        # search-verify-guard 生命周期 Hook 回归测试
│   └── sync_skill.ps1                            # Windows PowerShell 辅助同步脚本
└── cases/
    └── regression_cases.json                     # 内置通用检索回归测试用例
```

---

## 命令行单独使用

```bash
# 抓取目标网页纯文本与元数据
python scripts/fetch_and_extract.py --url "https://example.com/article" --out-text "extracted.txt"

# 比对关键原文片段（返回命中级别与上下文窗口）
python scripts/verify_evidence.py quote --source-file "extracted.txt" --claim "待核验的原文"

# 双源交叉比对（验证两份独立正文是否同时支持同一断言）
python scripts/verify_evidence.py cross-check --source-a "source_a.txt" --source-b "source_b.txt" --claim "待核验的原文"

# 运行内置回归测试（9 个通用防幻觉与交叉核验用例）
python scripts/verify_evidence.py --run-cases cases/regression_cases.json
```

---

## 开源协议

[MIT License](./LICENSE)
