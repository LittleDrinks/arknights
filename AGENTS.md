# AGENTS.md

新开会话先读本文件、`@prompts/shared/AGENTS.research.md` 与 `@README.md`。

## 1. 项目目标与边界
- **研究目标**：构建基于开源复刻引擎 `game/`（`sganggs/Stronghold-Protocol`）的《明日方舟》卫戍协议（Stronghold Protocol）RL/规划 Agent，先在单人低难度（`Solo NORMAL / HARD`）打通稳定 RL 通关与策略学习，再进阶至 `ABYSS` 与多人合作，最终通过兼容 **MaaFramework** 的统一 Adapter 接入官方客户端完成端到端测试。
- **路径与只读边界**：
  - `game/` 为上游只读 submodule，允许按版本升级指针，不得在 `game/` 内私自修改游戏规则并冒充上游版本。
  - `arknights/evaluate/_legacy/` 与 `results/archive/`、`results/retained/` 历史归档默认只读，不修改历史证据。
  - 封存测试集 `100001–100064` 继续封存，未获明确批准不得开启。
  - 命令输出与回复中严禁出现 API key、密码或 token。
- **Adapter 兼容性约束**：
  - 所有策略必须只通过 `arknights/adapter` 的公开 `play(game)` 接口（`observe / act / wait / lookup`）交互，禁止读取引擎内部 RNG、未来商店序列、其他席位私有状态或隐藏黑板数值。
  - 观测与动作契约须保持对 **MaaFramework** 实机后端的前向兼容，避免引入无法从官服实机画面可靠获取的私有特征。

## 2. 本项目角色模型与无超时调度
通用五角色分工、常驻标签页解耦运行、无超时原生长阻塞等待、同任务复用与 `codex archive` 归档见 `@prompts/shared/AGENTS.research.md` 与全局 `$herdr` 技能。本项目固定配置：
- `herdr` 会话统一使用 `herdr --session arknights`（或当前继承会话），长耗时任务与子会话在后台标签页运行：`herdr tab create --label <name> --cwd "$PWD" --env DISPLAY=none --no-focus`。
- 角色规范存放在 `prompts/shared/{analyst,planner,implementer,reviewer,writer}.md`（软链至 `/root/workspace/central/oh-my-herdr/prompts/research`，同级可新建项目私有 `prompts/*.md`），通过 heredoc 投递并省去 `--timeout` 长阻塞等待：
  - `analyst`：`codex -m gpt-6.2-sol -c model_reasoning_effort=high`
  - `planner`：`codex -m gpt-6.2-astra -c model_reasoning_effort=xhigh`
  - `implementer`：`codex -m gpt-6.2-sol -c model_reasoning_effort=high`
  - `reviewer`：`codex -m gpt-6.2-astra -c model_reasoning_effort=xhigh`
  - `writer`：`agy --model gemini-4-neon-high`

## 3. 测试与验收约束
- **契约与回归**：凡涉及 `game/` 版本升级、依赖升级或 `arknights/{adapter,evaluate,replay,collect}` 改动，必须完成：
  - `ark check`（或 `python3 -m arknights check`）
  - `python3 -m unittest discover -s tests -p 'test_*.py'`
  - `node --test tests/*.test.mjs`
  - 如涉及前端/渲染器构建，执行 `ark vendor` 与 `npm run build:web` 验证无过期产物。
- **算法与实验验收**：
  - RL 与启发式评测一律以完整真实通关率为核心指标，保留失败/超时在分母中，团队胜负与学习席个人存活分开统计。
  - 不把训练集拟合准确率、叠层数或平均存活轮数等同于通关能力。

## 4. 目录与运行环境
- `arknights/`：`adapter/`（公开玩家接口与 Node 后端）、`evaluate/`（批量测评与队列面板）、`replay/`（动作重放、真实战斗录制与原页面预览）、`collect/`（真人联机采集、标注与示范导出）。
- `game/`：上游 `sganggs/Stronghold-Protocol` submodule。
- `experiments/`：启发式与 RL 训练/策略入口（`heuristic.py`、`sol/`、`rl/`）。
- `tests/`：Python/Node 契约测试、回放与浏览器回归测试。
- `prompts/`：`prompts/shared` 软链至 `/root/workspace/central/oh-my-herdr/prompts/research`，同级放项目私有 `*.md`；`.central` 软链至 `/root/workspace/central`；`.env` 软链至 `/root/workspace/central/yicloud-runner/.env`（均已 gitignore）。
- `runtime/`：忽略提交的 `node_modules`、`venvs/`、`web/` 与缓存；`results/`：忽略提交的运行产物、回放、采集与保留集。

## 5. 常用命令
```bash
# 子会话投递与无超时原生长阻塞等待
prompt=$(cat <<'EOF'
先读 AGENTS.md 与 prompts/shared/implementer.md。
<任务目标、涉及文件与背景>
EOF
)
herdr --session arknights agent prompt <agent-name> "$prompt" --wait

# 仓库基础检查与测试
python3 -m arknights check
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.test.mjs

# 网页依赖与渲染器构建
python3 -m arknights vendor
npm run build:web

# 冒烟测评
python3 -m arknights evaluate experiments/heuristic.py --suite smoke
```
