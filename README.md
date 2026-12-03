# 卫戍协议 Agent

完整玩家接口、统一策略测评、原游戏页面回放。复刻引擎固定在 `v0.4.1`（`3af8a386d5d6c1a2d7c74d7e288ac575b69b7ffa`）。测评和预览默认使用盟约 `act2autochess`，设置 `ARK_GAME_VERSION=act3autochess@V3_1` 可使用规程·序列Ⅰ。测评结论仅适用于所选赛季的复刻规则。代码与问题跟踪见 [LittleDrinks/arknights](https://github.com/LittleDrinks/arknights) 和 [#1](https://github.com/LittleDrinks/arknights/issues/1)。

```text
arknights/
  adapter/       玩家能看什么、能做什么、能查什么
  evaluate/      创建对局、运行策略、记录轨迹、统一结果
  replay/        核对保存的操作、录制战斗、原页面展示
  collect/       真人联机采集、片段标注和示范集导出
game/            固定且干净的上游 submodule
experiments/     策略和实验入口
tests/          公开接口及故障回归
results/         对局、日志、模型、资料与回放；忽略提交
runtime/         依赖、环境、素材和缓存；忽略提交
```

## 开始使用

需要 Python 3.10+、Node 22+。新测评框架和示例启发式不需要 PyTorch。

```bash
git clone --recurse-submodules https://github.com/LittleDrinks/arknights.git
cd arknights
npm ci --ignore-scripts
python3 -m pip install -e .
ark check
ark vendor                 # 为网页生成外部 runtime/web/vendor，不改 game
ark evaluate experiments/heuristic.py --suite smoke --plan
ark evaluate experiments/heuristic.py --suite smoke
```

也可以在仓库根目录用 `python3 -m arknights` 代替 `ark`。示例是简单的接口基线，不是强策略；真实败局也是正常完成，不能当作框架故障。

`smoke` 是 seed17、原版伙伴、合作终极模拟的一局；`abyss-dev` 是开发 seed1–16 × 原版/混合伙伴，共32局。`--seeds 1:4` 是包含两端的范围；支持 `--mode solo`、`--partners original mixed weak`、`--workers`、`--timeout`。100001–100064继续封存。每次执行创建新 run，不覆盖或冒称精确续跑。

命令返回 `results/runs/<run-id>` 和汇总。失败/超时计为技术失败，正常败局单列；团队和学习席个人结果分开。全部计划项保留在分母中。同一个种子的不同伙伴配置不自动视为独立随机样本。

## 写一个策略

唯一入口是同步 `play(game)`；使用字典观测和参数化动作：

```python
def play(game):
    state = game.observe()
    while not state['terminal']:
        if not state['can_act']:
            state = game.wait()
            continue
        action = choose_action(state)  # 你的启发式或模型
        reply = game.act(action)
        state = reply['state']
```

完整示例见 [experiments/heuristic.py](experiments/heuristic.py)。它读取开局信息、查说明、选策略、购买、布阵、装备、领奖并准备；不使用自动布阵或装备控制器。

- `observe()`：返回 `phase/round/terminal/can_act/own/public/actions`、接口版本、固定规则和赛季。`own.deployment` 提供当前部署场地的公开地面/高台坐标，跟随地形变化。`actions` 是参数域和约束说明，并非承诺所有参数组合合法的扁平候选表。
- `act(action)`：例如 `{'type':'move','uid':42,'to':{'area':'board','row':9,'col':3},'dir':'RIGHT'}`。返回 `accepted/result/state`。原生协议字段名保持一致，也接受完整 `t`；可附 `revision` 拒绝过期动作。游戏最终校验，拒绝也原样记录。
- `wait()`：显式推进虚拟时间。开局、策略、机变和休整都可以由策略自己决策；作战分段推进，保留观察/暂停能力。等待可能使游戏原生倒计时到期，相应自动行为会被记录。
- `lookup({'kind':'bonds','id':'lateranoShip'})`：返回带赛季和来源的公开说明，支持 `chess/items/bonds/bands/garrisons/bosses` 与文本查询。干员条目包含 `bonds/garrisonIds` 标识列表，可继续查询对应盟约与特质。默认不返回黑板、隐藏数值表或未来随机结果。查资料和 observe 不推进游戏时间。

购物、冻结、升级、售出、部署/换位/朝向、装备/替换、道具、奖励、选择、准备与游戏允许的观察控制均可调用。`confirm` 对应本局情报确认；`band` 选择策略。受控席是真实玩家席，不会自动帮你完成开局。局前持有/自选配置通过 `Session` 的初始参数提供，技能/模组配置遵守上游允许的阶段。客户端战斗结果上报不提供给策略。

策略是受信任的研究代码，子进程用于故障隔离及资源收尾，不是安全沙箱。框架隐藏命令、进程和文件管理；训练算法可直接使用 `from arknights.adapter import Session` 创建对局。当前独立策略及 RL 实验放在 `experiments/`；原有训练实现保存在 `arknights/evaluate/_legacy/`。

## 看结果和回放

`ark preview` 默认启动原版联机和已保存回放，打开 **http://127.0.0.1:38181/**，服务器使用 VS Code 转发 **38181**。输入代号后选择「同盟模拟」建房，把同盟密钥或 `/?room=密钥` 链接发给朋友；其他玩家准备后房主开始。无需先进入采集页面；建房默认采集，同房间所有真人自动纳入记录。

`/healthz` 的 `version` 字段显示当前预览赛季。`ark preview` 和 `ark collect serve` 只复用赛季匹配的服务。切换赛季前，等现有房间结束，再重启预览。

公网部署先运行 `npm run build:web`（先完成 `ark vendor`），再启动预览。打包输出位于忽略提交的 `runtime/web/client*`：入口及渲染库提前加载，内容带版本号的脚本可长期缓存，网页入口每次检查更新。更新网页源码后须重新打包；服务启动会校验构建和源文件，拒绝使用过期产物。未打包时保留源码预览。SSH 反向代理无需更改。对局记录页 `/collect` 的每个真人席位均提供「原生回放」直达链接，操作明细和标注单独展开。

测评调度器默认关闭。需要测评队列时，单独启动 `node arknights/replay/server.mjs --evaluations --port 38181`，再打开 `/evaluations`；不能在已有服务占用同一端口时重复启动。队列会执行已提交测评及准备回放，请按实验计划启用。

需要排队运行时执行 `ark evaluate experiments/sol/agent.py --seeds 1:8 --queue --label sol-dev`，也可以在面板提交。普通 `ark evaluate` 直接执行，并自动出现在面板中。队列按提交顺序运行，代码在排队期间改变会拒绝执行，避免错用策略版本。

每局保留 requests、原始协议、stderr、终局和结果；运行保存完整配置、代码/规则身份、逐局状态、汇总和文件校验。`summary.json` 中的 `games[].id` 是 episode ID。

```bash
ark replay <run-id> --episode <episode-id>
ark preview
```

回放会核对原产物，重新执行保存的操作并逐响应比较，再录制真实战斗、追加到回放索引，返回 `http://127.0.0.1:38181/?replay=...`。这是保存操作的重放，不是重新运行模型推理。端口38181在服务器保持运行，使用VS Code端口转发。首次部署需要网页依赖和角色素材；服务器已有素材留在 `runtime/web`。清理后的精选回放清单位于服务器 `results/retained/README.md`。

资料和规则分别固定版本。回放索引逐条记录规则提交和赛季，顶层仅保留所有条目共有的规则或赛季。预览打开旧规则回放时会提示规则差异，仍可查看已保存的轨迹。复刻数据和玩法以所选赛季的构建为准。

## 历史实验与检查

`6ab2468` 是旧版盟约实验的规则提交。历史实现及说明保存在 `arknights/evaluate/_legacy/`，VS Code 默认隐藏。源代码按原 SHA 保留，精选数据集中在 `results/retained/`。执行 `legacy prepare` 和 `legacy ppo` 前，在独立目录检出对应的历史主仓库版本，将该目录中的 `game/` 固定到 `6ab2468`，并准备对应的历史依赖和结果。

```bash
python3 -m arknights legacy prepare
python3 -m arknights legacy ppo -- --help
```

当前版本的回归检查命令如下。

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.test.mjs
```

公开代码不包含服务器的数据、模型、素材或依赖。新检出的项目使用当前测评和回放入口。游戏更新时同步更新 Adapter 实现及契约测试。

## 默认房间采集

正常打开游戏，创建房间或用密钥/邀请链接加入即可。每个新房间自动创建一个采集批次，同一房间再次开局按 `matchNo` 分别保存；支持原项目的1–4个玩家席位，包括2人+2 AI、3人+1 AI、4人或单人带AI。所有真人自动纳入，刷新/重连仍归原身份和席位，无许可页、无单独登记步骤。仅支持原版房间。

为保存真实战斗录像，采集局使用原版服务器战斗与 RealScheduler。AI、托管、计时器操作与人工操作分别标注。每席已见状态、全部请求、接受/拒绝/未知回执、重连事件、服务器执行核验和战斗录像分别落盘。团队胜负与个人存活、淘汰、贡献分开记录。

文件位于 ignored `results/collections/<collection-id>/`：

- `manifest.json`：房间、每局配置、席位、状态和结果。
- `players.jsonl`：各真人席位的请求、状态、回执与连接事件，按顺序哈希校验。
- `verification.jsonl`：原生服务器处理、AI/托管/计时器操作及结果。
- `battles/`：真实战斗录像；作战中逐帧落盘，正常完成后合成单份JSON。中断时保留已记录帧，重启恢复为 partial。
- `annotations.jsonl`、`datasets/`：追加式标注及不可变导出版本。

所有胜局、败局、退出、未完成和技术失败轨迹均保留，无自动清理或按胜率筛选。战斗录像采样为每 3 个模拟 tick 一帧，动作和网络状态完整记录。连接凭证在落盘前脱敏，包括 TURN 用户名和凭证。标注页和原生回放通过解码后的时间线读取增量状态。训练导出按可见字段筛选，原始记录单独保留。

从游戏标题页的「对局记录」，或直接打开 `/collect`，查看本浏览器参与的房间；房主可查看全部真人席位，朋友可查看自己的席位。可以回放操作/真实战斗、标注事件区间和导出已确认人工操作。无需重新执行对局。访问密钥保存在浏览器本地；清除浏览器存储会失去访问权限，服务器原始数据仍保留。不要共享组织者密钥。

`ark collect export <collection-id> --profile all-human` 可在服务器离线导出；`human-reviewed` 只导出已标注精彩/可用的片段。失败/中断局不会冒充完整通关，未收到探针确认的请求仍保留在原始日志，但不会自动当作已确认示范。自动测评/训练队列仍默认关闭。

联机采集验收使用独立测试主机，默认顺序覆盖1人+3AI、2人+2AI、3人+1AI、4人，验证开局、每席落盘、拒绝操作、刷新重连、首轮结算、标注、导出和原生录像播放：

```sh
ARK_MULTIPLAYER_URL=http://127.0.0.1:48191 ARK_CHROME=/path/to/chrome node --test tests/multiplayer-browser.test.mjs
```

验收中的浏览器操作是自动化测试数据，不是专家示范或训练通关证据。
