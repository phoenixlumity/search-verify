# search-verify — 给 AI 联网搜索加一道“防幻觉刹车”

> 让 AI 别再把搜索引擎的**二手摘要**直接当成**事实真相**。

---

## 它解决什么痛点？

用 AI 联网查资料时，最常见的“一本正经胡说八道”往往来自这 3 个坑：

1. **把搜索摘要当原文**：搜索引擎返回的几行摘要经常被截断、改写，甚至把去年和今年的内容拼在一起，AI 看完摘要就直接下结论。
2. **张冠李戴**：网页标题看着像，点进去其实是另一年、另一个版本，或者根本是登录墙/人机验证页，AI 却没核对就直接引用。
3. **关键数字靠心算**：遇到统计频数、组合分母、真题选项对比时，AI 容易算错或漏掉细微差别。

**`search-verify` 的做法很简单：**
在 AI 准备引用搜索结果之前，强制它先走一遍“**抓一手原网页 → 核对页面身份 → 逐字/归一化比对原文 → 确定性算术校验**”流程；拿不到一手原文，就老实标注“仅摘要未核实”，绝不硬编。

---

## 适用场景

* **日常检索（`quick` 模式）**：技术文档、新闻事实、一般知识查证，拿不到原文时如实标明证据等级。
* **高风险核查（`full` 模式）**：考试真题与选项、法律条文、医疗/财务数据、核心统计指标、直接引语，强制抓取一手源并比对原文片段。

---

## 一键部署到本地

**环境要求**：Python 3.9+（纯标准库实现，**零第三方依赖**，无需 `pip install`）。

```bash
# 1. 克隆仓库
git clone https://github.com/phoenixlumity/search-verify.git
cd search-verify

# 2. 预演检查（可选，只预览不修改任何文件）
python install.py --workspace /path/to/your-project --with-rule GEMINI.md --dry-run

# 3. 一键安装 Skill + 自动把触发规则追加到工作区的 GEMINI.md（或 AGENTS.md）
python install.py --workspace /path/to/your-project --with-rule GEMINI.md
```

* 需要同步到用户全局目录时，追加 `--global` 参数即可。
* **安全保障**：不执行整目录删除，只复制白名单内的 Skill 文件；目标目录已存在时默认拦截提示，需显式 `--force` 才更新；规则以追加方式幂等写入，不覆盖原有配置。

---

## 包含什么？

```text
search-verify/
├── install.py                        # 跨平台安全一键部署脚本
├── SKILL.md                          # AI Agent 核验工作流与五条红线
├── rules/
│   └── trigger-rule.md               # 轻量触发规则片段（配合 GEMINI.md / AGENTS.md 使用）
├── references/
│   └── source-tiers-and-traps.md     # 信源分级标准（T1-T3）与常见污染陷阱
├── scripts/
│   ├── fetch_and_extract.py          # 一手网页抓取、重定向追踪与登录墙/验证码识别
│   ├── verify_evidence.py            # 原文片段比对（quote）与算术校验（math-check）
│   └── sync_skill.ps1                # Windows PowerShell 辅助同步脚本
└── cases/
    └── regression_cases.json         # 内置回归测试用例
```

---

## 命令行单独使用

```bash
# 抓取一手网页纯文本与元数据
python scripts/fetch_and_extract.py --url "https://example.com/article" --out-text "extracted.txt"

# 比对关键原文片段（返回命中级别与上下文窗口）
python scripts/verify_evidence.py quote --text-file "extracted.txt" --claim "待核验的原文"

# 运行内置回归测试（5 个典型防幻觉用例）
python scripts/verify_evidence.py --run-cases cases/regression_cases.json
```

---

## 开源协议

[MIT License](./LICENSE)
