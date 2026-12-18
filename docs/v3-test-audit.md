# 微信 Agent V3 现有测试审查

[测试方案](v3-testing.md) · [可合并项](#六组参数化候选) · [退出条件](#哪些随旧实现退出) · [逐文件去向](#逐文件去向) · 基线 `c0af6fb` · 2026-12-18

**结论。** 先缩短非必要等待、拆共享夹具，再按风险合并。没有发现可按函数体重复直接删除的整条测试。两条气泡检查已合并，旧版用例从 1,448 项变为 1,446 项。另有六组可参数化，12 个函数可收成 6 个，保留原有 16 个可单独运行的场景。V3 按用户效果重新建测试，旧功能退役时同时退出仅依赖旧实现的检查。

## 审查范围

| 口径 | 结果 |
|---|---|
| Git 跟踪的 `tests/` | 95 个 `test_*.py` 和 1 个共享辅助文件 [console_fixtures.py](../tests/console_fixtures.py) |
| 测试函数 | 898 个。其中 754 个普通函数，144 个带参数的函数展开为 694 项 |
| 实际收集 | 1,448 个唯一 pytest 节点。与 85 个 V3 验收目标分别计数 |
| 相同代码检查 | 898 个函数体中，忽略注释、位置、函数名后相同的为 0 对。151 个参数化声明内无完全相同的重复参数行 |
| 文件耦合 | 30 个测试文件从 21 个测试文件导入对象，49 处导入形成 47 对有方向的文件依赖 |
| 其他验证 | [CI](../.github/workflows/ci.yml) 在 Python 3.11 下安装 dev 依赖，执行隐私扫描和 pytest。`evals` 下有 6 个 JSONL 数据文件，共 25 行，训练、开发和保留集不计入 pytest 项数，保留集不拿来调提示词 |

**方法。** 从 Git 文件清单与 `pytest --collect-only` 双向核对。用 Python AST 提取函数、参数化、直接跨文件导入，比较函数体与辅助函数。以相似调用和断言筛出候选，再核对输入、权限、失败点、时钟与实际副作用。没有单凭名称、相似度或缺少显式 `assert` 判定用例无效。`pytest.raises`、校验辅助函数和线程内断言也能发现错误。

## 实际耗时与可验证的提速

macOS、Python 3.11.16、pytest 9.2.0，使用 `git archive` 导出的独立目录和临时用户目录，禁止对外网络，保留本机回环。关闭第三方 pytest 插件自动加载和缓存，按相同顺序串行运行。下表为 pytest 报告的整轮时间，未计安装依赖。下表是提交前在临时副本中的分组实验。三项等待调整后来已用于仓库测试，服务和 CI 保持原状。

| 环境 | 原测试 | 仅调整测试等待 | 两边逐节点结果 |
|---|---|---|---|
| 基础环境，三轮 | 30.68、30.82、30.62 秒 | 22.23、22.50、22.31 秒 | 每轮 1,425 通过、23 跳过，节点与状态一致 |
| 加入 Pillow、中文字体、FFmpeg 和 Playwright + 本机 Chrome，单轮 | 50.20 秒 | 39.23 秒 | 两边 1,446 通过、2 跳过，节点与状态一致 |

基础环境中位数从 **30.68 秒到 22.31 秒**，节省 8.37 秒，约 27.3%。扩展环境只有一次对照，单列观察值。这里测的是测试套件耗时。微信实际回复速度与 V3 运行表现需按[业务指标](v3-testing.md#怎样证明效果至少持平)另测。

| 临时改动，可按相同设置复现 | 影响范围 | 基础环境三轮中位数 | 保留的保护 |
|---|---|---|---|
| 临时 HTTP 服务的 `serve_forever` 显式传入 0.02 秒轮询周期 | [本地控制台](../tests/test_local_console.py#L58)、[投递](../tests/test_delivery.py#L147)、[转发](../tests/test_forward_media.py#L198)、[网关](../tests/test_gateway_compat.py#L53)、[媒体](../tests/test_media_jobs.py#L155)、[嵌套转发](../tests/test_nested_forward.py#L182)、[语音](../tests/test_voice_session.py#L427)，共 8 处服务启动 | 其中 10 个实际执行且受影响的节点合计 5.22 → 0.34 秒 | 每个测试仍建独立服务和临时端口，真实认证、读写与关闭均在 |
| 给[昵称识别](../tests/test_heartflow_engine.py#L572)单例传 0.05 秒空 @ 等待，其余沿用原值 | 只改测试工厂的一个入参 | 2.51 → 0.62 秒 | 仍验证装饰昵称、空 @ 信号和 Planner 调用。[真实等待下限规则](../tests/test_heartflow_engine.py#L552)独立保留 |
| 给[模型连接测试](../tests/test_model_connection.py#L21)注入局部单调时钟，退避只推进逻辑时间 | 重连、到达次数上限、兼容 Provider、短截止时间。只替换 Provider 模块的时钟引用 | 整个文件 2.00 → 0.11 秒 | 另断言 0.3、0.9 秒退避序列和不可重试时零等待。保留[真实重试耗时](../tests/test_release_comparison.py#L237)与[真实慢链接截止](../tests/test_link_deadline.py#L114) |

**跳过项。** 基础环境缺 Pillow 跳过 7 项，缺 Playwright 跳过 14 项。临时目录补齐缓存依赖后，最初指定的 Chromium 构建与本地缓存不匹配，改用测试已支持的 `CONSOLE_BROWSER=chrome` 完成回归。剩下的 [Windows TLS 加载](../tests/test_local_console.py#L185)和[控制管道](../tests/test_local_console.py#L197)仅限 Windows。浏览器窄屏模拟不能代替真实手机和 Windows 原生微信联调。

## 两条已并入原场景的检查

| 旧版独立节点 | 断言移到哪里 | 为什么仍能发现问题 |
|---|---|---|
| `test_fixture_texts_meet_bubble_thresholds` | [两段与三段](../tests/test_bubble_split.py#L141)检查两个长样本，另在[五个结构化样本](../tests/test_bubble_split.py#L200)每行先检查长度 | 防止样本过短，导致“不拆分”意外通过。失败直接定位到具体样本 |
| `test_split_is_deterministic` | [三段文本结果](../tests/test_bubble_split.py#L148)保存首次结果，继续检查两次输出一致 | 同时验证准确的输出和重复稳定性，不能只保留长度或一次结果 |

已在另一份干净副本验证，`test_bubble_split.py` 从 14 函数、22 项变成 12 函数、20 项，20 项全部通过。把一行结构化样本故意缩成一个字符，长度检查报错。再让相同输入第二次返回不同内容，稳定性检查报错。还原后 20 项再次通过。合并后再次注入这两种错误，均被正确发现。对比工作树合并前后收集的全部节点，仅上表两项退出。节约时间主要来自缩短测试等待。

**合并后的全量检查。** 2026-12-18 在同一台 Mac 收集到旧项目 1,446 项、V3 974 项。V3 中 453 项来自有参数标识的单独场景。合计 2,417 项通过、3 项 Windows 专属检查跳过，耗时 72.14 秒。上次全量为 80.57 秒。两次运行之间 V3 也增加了检查，纯等待调整的效果以上面的同一基线对照为准。

## 六组参数化候选

建议每组一条参数化函数，每个参数行保留可单独筛选的 ID。表内是旧版整理建议，实际实现时优先服务 V3。若对应旧功能即将退役，可直接将其行为写成新系统案例，无需先改一遍旧代码。

| 现有函数起始行 | 预计节点数 | 共享准备，保留差异 |
|---|---:|---|
| [并发新问题 690](../tests/test_session_runtime.py#L690)、[其他人插话 730](../tests/test_session_runtime.py#L730) | 2 → 2 | 共用双线程和阻塞模型。前者断言新问题稍后独立完成，后者核对第一轮看不到另一人的问题，二者都要有两次独立处理 |
| [空 @ 后文字 158](../tests/test_planner_empty_at_and_banter.py#L158)、[随后图片 189](../tests/test_planner_empty_at_and_banter.py#L189) | 2 → 2 | 共用等待登记和合并流程。分别核对原文字与图片输入，只有一次回复，不额外判断参与。缺原图另测 |
| [路径不合法 445](../tests/test_sandbox_tool.py#L445)、[后缀不允许 482](../tests/test_sandbox_tool.py#L482) | 2 → 2 | 用同一沙盒成功响应，逐行断言拒绝文件、无外发、无虚假成功。[没有生成图片 513](../tests/test_sandbox_tool.py#L513)是缺失而非拒绝，单独保留 |
| [搜索后摘要异常 308](../tests/test_web_search_failure.py#L308)、[摘要为空 341](../tests/test_web_search_failure.py#L341) | 2 → 2 | 共享单次成功搜索。异常行检查敏感信息、来源与次数，空结果行检查模型只调用一次。保留已取到搜索结果这一事实 |
| [预算太短 48](../tests/test_link_deadline.py#L48)、[下载超时 61](../tests/test_link_deadline.py#L61) | 6 → 6 | 三类站点 × 两个时点。共同断言正文保留与隐私。预算不足时下载 0 次，已开始才超时时下载 1 次。各自核对实际传入的超时 |
| [非管理员私聊 267](../tests/test_admin_evolution_commands.py#L267)、[管理员群聊 281](../tests/test_admin_evolution_commands.py#L281) | 2 → 2 | 两个不同拒绝原因，保留各自的 5 个旧说法与零写入、零调用检查。只适用于仍维护旧版时，RSI 暂停期间不优先重写 |

**参数化的收益是减少重复准备和断言。** 前五组属于活跃能力，共 10 个函数、14 项。旧分支维护结束后第六组归历史对照。不能将不同成员、不同授权状态或不同提交点压成单个混合断言。

## 先解除测试文件之间的依赖

- [会话工厂与消息构造](../tests/test_session_hooks.py)被 7 个其他测试文件直接导入。把通用工厂、提交故障和假模型放入 `tests/support/runtime.py`。领域测试仅创建必要端口，不为一个纯规则起完整 Agent。
- [群聊与昵称工厂](../tests/test_self_nick_suffix_mention.py)、[搜索模拟](../tests/test_web_search_failure.py)和[轨迹安装](../tests/test_diagnostics.py)各被 4 个其他文件导入。分为消息工厂、HTTP 假响应、轨迹收集器，避免删除业务用例同时带走公共依赖。
- 完全同体的 [WAV 构造 A](../tests/test_voice_honesty.py#L52) 与 [WAV 构造 B](../tests/test_voice_session.py#L21) 可以共用。两处[出站计数 A](../tests/test_planner_empty_at_and_banter.py#L149)和[出站计数 B](../tests/test_self_nick_suffix_mention.py#L147)也可共用。新夹具按会话和运行查询，避免被其他会话的待发项误导。
- [阶段二工具工厂](../tests/test_phase2_tools.py)同时供日报、调度、游戏使用。先断开这三条依赖。拆开 [提醒与群报混合测试](../tests/test_phase2_tools.py#L391)时，把两组原子性断言分别并入日程和群报的 SQLite 测试。

## 哪些随旧实现退出

| 旧检查 | V3 去向和退出条件 |
|---|---|
| [5 个群报斜杠组合](../tests/test_group_report.py#L42)、[多个时间别名](../tests/test_group_history.py#L38) | 移除命令拼法、旧轮次表零写入以及“本周 = 滚动七天”的预期。[现有计算](../wechat_agent/storage/group_history.py#L15)确实混用这两者。替代用 U14、U15、R01–R04 证明独立时间窗、完整统计、图片和上下文一致 |
| [旧模式与环境默认值](../tests/test_heartflow_engine.py#L90)、[旧分支顺序](../tests/test_heartflow_engine.py#L190)、[旧提示块缺失](../tests/test_heartflow_engine.py#L497) | 同步退出双模式实现细节，保留默认主动程度、参数限幅、过期不回、空 @、冷却和其他人指向的行为 |
| [恰好八个工具](../tests/test_prompt_and_skill_lint.py#L92)、[目录行数](../tests/test_prompt_and_skill_lint.py#L72)、[关键词首轮预挂载](../tests/test_raw_silver_and_skills.py#L429) | 保留 V2 的完整 lint。新系统独立验证工具最小授权、角色纯度、实际 token 上限、目录末尾可发现、撤权和禁止管理动作。旧数字与文件路径不做 V3 兼容约束 |
| [精确 SQL 次数与注册数量](../tests/test_feature_boundaries.py#L58)、[提示词必须含固定词](../tests/test_voice_honesty.py#L138) | 改成禁用能力不可发现也不可执行、有界查询开销、语音不可用时输出和历史均无虚假成功。保留策略归属，允许改措辞 |
| [旧协议往返](../tests/test_gateway_compat.py#L35)、[旧数据迁移兼冻结工具](../tests/test_prompt_and_skill_lint.py#L187)、[旧领取恢复](../tests/test_delivery.py#L125) | 不照抄旧路径或旧数据库。分成 V3 设备契约、管理接收人固定、执行拒绝和一次性导入演练。保留未知投递不重发 |
| [旧控制台工作进程](../tests/test_local_console.py#L330)、[恰好八个标签](../tests/test_online_browser.py#L129) | 退出旧轮询和标签个数。保留相同管理能力、设备撤销、草稿冲突、320/390/1280 宽度以及真实写入验证 |
| 旧 RSI 专项四文件共 42 项，另有 [rsi_eval](../tests/test_rsi_eval.py) 7 项 | 旧自动提案、诊断和自动合并路径不搬入默认 V3 套件。保留 P01–P03 的暂停和只读历史。单独迁出[停群并发](../tests/test_rsi_eval.py#L230)、[观察器异常](../tests/test_rsi_eval.py#L435)、脱敏、遗忘、分群、评测数据隔离与重试水位。禁止把 49 项一键删除 |
| [游戏状态](../tests/test_optional_game_state.py)与[阶段二工具](../tests/test_phase2_tools.py#L154) | 游戏玩法移入可选 Skill 套件。默认保留未启用时不加载、不泄露旧进度。[撤权之后不能写金句](../tests/test_optional_game_state.py#L79)迁往通用写授权测试 |

## 看似重复但要分别证明

- [语音不可用](../tests/test_voice_confirmation.py#L30)为 4 种受阻状态 × 3 类错误宣称。[另一组](../tests/test_voice_honesty.py#L145)还查实际历史、工具可见性、输出条数与多种不实措辞。可共用结果校验器。合并前保留静音、未配置、全局关闭、单会话关闭、文字伴随以及历史一致性。合成失败、明确未发、结果不明和迟到成功必须独立。
- [同一人追问](../tests/test_session_runtime.py#L649)可共享线程夹具。主请求遇到模型失败、Planner 静默、出站去重和事务回滚会释放不同资源，分别保留后续请求未丢失、原状态未残留和有效输出数。
- [服务端领取](../tests/test_delivery.py)、[设备日志](../tests/test_delivery_journal.py)和[整轮统计](../tests/test_release_comparison.py)分别验证发送前、设备重启后、指标聚合后的事实。删掉一层无法从其他两层推断。并发停群、迟到回执、批次部分成功和旧令牌回写同理。
- [普通图片追问](../tests/test_image_dependencies.py)、[服务端嵌套转发](../tests/test_nested_forward.py)、[Windows 端原图定位](../tests/test_windows_forward_reader.py)的输入不同。原件身份、所属会话、层级与位置、等待、文件校验都要保留。
- [摘要跨全天](../tests/test_group_report_model.py#L83)查首尾是否进入输入，[全量统计](../tests/test_group_report_data.py#L37)查 1,701 条镜像去重与样本上限。两者都无法证明中间各日期有覆盖。新增 R01 偏斜样本和 R04 迟到触发去填补缺口。

## 逐文件去向

以下为完整清单。文件名均省略 `test_` 和 `.py`。每个文件按主要职责出现一次，验收编号表示后续归属，尚未证明新版已覆盖。数字为本次审查的原始基线。混合文件按行为拆分，不按文件名整批删除。

### 接入、运行时与模型

19 个文件，159 个测试函数，207 条收集项。

| 文件 | 函数 / 项 | 验收关联 | 主要处理 |
|---|---:|---|---|
| [agent_loop](../tests/test_agent_loop.py) | 7 / 7 | A03/A04 | 拆出调用预算、协议适配与工具失败时的部分结果 |
| [billing](../tests/test_billing.py) | 8 / 8 | C17/A04 | 核对预算并发、跨月、调用不明和语音费用 |
| [bubble_split](../tests/test_bubble_split.py) | 14 / 22 | W05/W07 | 并入两条独立样本检查，保留微信文本、拆分次序与整轮一致性 |
| [coalescer](../tests/test_coalescer.py) | 5 / 5 | A01/W05 | 提取合并窗口与等待者规则，显式时钟 |
| [config_profiles](../tests/test_config_profiles.py) | 5 / 8 | C17/O01 | 保留配置隔离、密钥不回显、工具读取正确配置 |
| [feature_boundaries](../tests/test_feature_boundaries.py) | 10 / 14 | C04/C15/C18 | 以即时撤权和禁用效果替换 SQL 列名与固定次数 |
| [heartflow_contract](../tests/test_heartflow_contract.py) | 3 / 3 | W05/O01 | 保留结构决策、防身份伪造与群主动限流 |
| [heartflow_engine](../tests/test_heartflow_engine.py) | 26 / 26 | W05/A01 | 删除旧模式耦合，保留冷却、并发、补录和 @ 边界 |
| [ingress_normalizer](../tests/test_ingress_normalizer.py) | 3 / 3 | W05 | 名称、引用、群内别名随心跳更新，跨群隔离 |
| [model_connection](../tests/test_model_connection.py) | 7 / 8 | A04 | 局部假时钟测退避，保留不同 Provider 与一次真实计时 |
| [natural_permissions](../tests/test_natural_permissions.py) | 4 / 4 | C14–C18/T02 | 拆分管理权限、本人任务、配额和接话规则 |
| [planner_empty_at_and_banter](../tests/test_planner_empty_at_and_banter.py) | 8 / 8 | W05/A01 | 参数化文字与图片，区分空 @、追问、明确问其他人 |
| [prompt_and_skill_lint](../tests/test_prompt_and_skill_lint.py) | 7 / 7 | A03/C18 | 旧分支 lint 原样保留，新测角色纯度、目录预算、授权与执行阻断 |
| [raw_silver_and_skills](../tests/test_raw_silver_and_skills.py) | 12 / 12 | A03/M02/W01 | 拆历史证据、补录、角色、挂载、热更和并发 |
| [self_nick_suffix_mention](../tests/test_self_nick_suffix_mention.py) | 6 / 6 | W05 | 统一昵称样本，保留前缀冲突和改名验证 |
| [session_hooks](../tests/test_session_hooks.py) | 10 / 15 | A02/O01 | 提取会话工厂，验证观察失败、顺序、锁释放与回滚 |
| [session_runtime](../tests/test_session_runtime.py) | 14 / 14 | A01/W05 | 参数化不同意图与不同成员，保留四种首轮失败 |
| [turn_settlement](../tests/test_turn_settlement.py) | 8 / 12 | A02/T04/O02 | 验证跟随请求恢复、文件回收、提交失败与孤儿任务 |
| [wechat_text](../tests/test_wechat_text.py) | 2 / 25 | W05 | 保留 25 项纯格式样本，防止文本误改 |

### 日程、记忆与群报

12 个文件，82 个测试函数，143 条收集项。

| 文件 | 函数 / 项 | 验收关联 | 主要处理 |
|---|---:|---|---|
| [calendar_reminders](../tests/test_calendar_reminders.py) | 5 / 31 | U23–U25/T01–T03 | 迁移日历正反例，补改期、跳过、版本冲突和零模型触发 |
| [daily_digest](../tests/test_daily_digest.py) | 6 / 18 | T04/T08/R04 | 保留双重核验，改为本期运行与分项恢复 |
| [group_history](../tests/test_group_history.py) | 6 / 12 | U04/U10/U14/U16 | 同范围统计与取材，移除旧周期别名预期 |
| [group_report](../tests/test_group_report.py) | 9 / 18 | U15/R02/R03 | 去掉斜杠矩阵，保留原生图片、失败文字与文件回收 |
| [group_report_data](../tests/test_group_report_data.py) | 4 / 4 | R01/R04 | 保留镜像去重和全量计数，补冻结水位 |
| [group_report_model](../tests/test_group_report_model.py) | 7 / 14 | R01/R02 | 核验引语、错误结构、脱敏和缺口，补稀疏日期 |
| [hippocampus_consolidator](../tests/test_hippocampus_consolidator.py) | 14 / 14 | M02/M04/T10 | 保留遗忘并发、来源、增量水位和整理不阻塞 |
| [history_window](../tests/test_history_window.py) | 7 / 7 | U26/M03 | 账号隔离、时间边界、短词与同名，旧行映射进导入测试 |
| [persona_isolation](../tests/test_persona_isolation.py) | 4 / 4 | M02/C01 | 同角色跨群、同群换角色、模板纯度和记忆隔离 |
| [phase2_tools](../tests/test_phase2_tools.py) | 9 / 9 | U10–U13/P04/T03 | 剥离混合工具，金句、表情、外网限制、游戏和调度分归对应能力 |
| [scheduler_workers](../tests/test_scheduler_workers.py) | 5 / 6 | T03/T04/T08 | 保留慢任务下到点提醒、取消、组间公平与安全停机 |
| [scope_memory](../tests/test_scope_memory.py) | 6 / 6 | U02/U05–U09/M02 | 保留重置与遗忘差异、主体范围与派生材料失效 |

### 链接、媒体与工具

22 个文件，278 个测试函数，483 条收集项。

| 文件 | 函数 / 项 | 验收关联 | 主要处理 |
|---|---:|---|---|
| [auto_vision_and_url_images](../tests/test_auto_vision_and_url_images.py) | 24 / 24 | W03/W07 | 拆解析器、审核、转码、链接复用、合并发送与清理 |
| [forward_media](../tests/test_forward_media.py) | 9 / 20 | W01/W02 | 保留原消息绑定与错误凭证隔离，抽共用媒体材料 |
| [group_reliability](../tests/test_group_reliability.py) | 6 / 13 | W03/W05/U20 | 按搜索、昵称、分享与下载次序拆到对应模块 |
| [image_dependencies](../tests/test_image_dependencies.py) | 18 / 20 | W01 | 保留仅依赖者等待、逆序补图、重启与文件替换 |
| [issue62_duplicate_url_explicit_mention](../tests/test_issue62_duplicate_url_explicit_mention.py) | 4 / 4 | U19/W03 | 并入链接场景，区分主动提问和自动分享去重 |
| [issue69_visitor_wall_card_fallback](../tests/test_issue69_visitor_wall_card_fallback.py) | 16 / 32 | U18/U19/W03 | 登录限制和正文判断参数化，保留卡片来源不可伪造 |
| [link_deadline](../tests/test_link_deadline.py) | 10 / 17 | W03/A04 | 两种超时 × 三站点，另保留真实墙钟上限 |
| [link_jobs](../tests/test_link_jobs.py) | 11 / 25 | W03/T04 | 改为运行接力与提交前复查，保留断点、取消、来源身份 |
| [link_read_limits](../tests/test_link_read_limits.py) | 6 / 18 | C17/W03 | 保留主动读取和自动转发分开生效，旧写入器退出 |
| [link_review](../tests/test_link_review.py) | 17 / 46 | W03 | 保留分类、缓存撤权、真实缩略图与视频帧审核 |
| [link_video_limits](../tests/test_link_video_limits.py) | 8 / 22 | C17/W03 | 保留体积与时长上限、热修改、转码及缓存失效 |
| [media_jobs](../tests/test_media_jobs.py) | 6 / 6 | W01/O03 | 保留事务后启动、配额、文件清理、不阻塞写入 |
| [nested_forward](../tests/test_nested_forward.py) | 13 / 21 | W02 | 保留深度、稀疏上传、原始序号、归档与单轮限额区别 |
| [public_share](../tests/test_public_share.py) | 5 / 15 | U19/W03 | 保留地址限制、错误页面身份、预算与日志隐私 |
| [sandbox_cjk_fonts](../tests/test_sandbox_cjk_fonts.py) | 13 / 23 | R03 | 以正确中文字形和缺字失败替换具体提示词断言 |
| [sandbox_outputs](../tests/test_sandbox_outputs.py) | 8 / 13 | R03/W07 | 保留文件范围、部分产物、无效输入和不伪称送达 |
| [sandbox_tool](../tests/test_sandbox_tool.py) | 19 / 20 | R03/A04 | 合并路径与后缀拒绝，保留缺产物、跨群和超时 |
| [share_cache](../tests/test_share_cache.py) | 15 / 19 | W03 | 保留共享读取、作用域、失效、原件与投递文件分离 |
| [share_reader](../tests/test_share_reader.py) | 22 / 47 | U18/U19/W03 | 保留引用优先、身份、登录限制、商品与分集 |
| [share_review_decisions](../tests/test_share_review_decisions.py) | 7 / 28 | W03/O01 | 保留严格结构、异常输入、缓存、私密轨迹与跳过原因 |
| [web_search_failure](../tests/test_web_search_failure.py) | 12 / 15 | U20/A04 | 共用已搜索的输入，分开断言异常、空摘要与超时 |
| [windows_forward_reader](../tests/test_windows_forward_reader.py) | 29 / 35 | W01/W02 | 保留设备端定位、失焦、窗口、局部导出、字节及摘要校验 |

### 微信交付、语音与角色

13 个文件，142 个测试函数，242 条收集项。

| 文件 | 函数 / 项 | 验收关联 | 主要处理 |
|---|---:|---|---|
| [cache_retention](../tests/test_cache_retention.py) | 7 / 14 | W08 | 只清理确认过期的缓存，验证原件、占用、重定向和硬链接 |
| [dashscope_voice](../tests/test_dashscope_voice.py) | 3 / 4 | W04 | 保留 ASR、TTS 协议和授权音色样本，使用模拟服务 |
| [delivery](../tests/test_delivery.py) | 19 / 40 | W06/W07/T09 | 领取次数、过期与提交不明是核心回归，旧消息格式移至导入 |
| [delivery_journal](../tests/test_delivery_journal.py) | 10 / 19 | W06/W07/O02 | 本地凭证、重启、损坏和桌面不可用独立保留 |
| [group_text_input](../tests/test_group_text_input.py) | 4 / 13 | W06/W07 | 保留输入核对、提交前后和未确认时不重复操作 |
| [persistent_bindings](../tests/test_persistent_bindings.py) | 9 / 11 | C01/O02 | 保留绑定隔离、安全换音色与回退，旧镜像格式仅验导入 |
| [persona_copy](../tests/test_persona_copy.py) | 1 / 1 | C01/M02 | 保留公共逻辑无角色专属文案，按新目录调整扫描范围 |
| [semantic_stickers](../tests/test_semantic_stickers.py) | 17 / 17 | U21/U22/C07/C08 | 分开检索、去重、角色管理、主动发言、撤权和状态结算 |
| [sticker_delivery_lifecycle](../tests/test_sticker_delivery_lifecycle.py) | 13 / 17 | U22/W07 | 保留失败释放、待查预留、迟到回执与多项部分成功 |
| [voice_auto_probe](../tests/test_voice_auto_probe.py) | 14 / 18 | W04/W06 | 保留音频设备恢复、会话变化与可能已提交不重试 |
| [voice_confirmation](../tests/test_voice_confirmation.py) | 13 / 33 | W04/W07 | 共同验证无法发送、合成、迟到回执和群停用 |
| [voice_honesty](../tests/test_voice_honesty.py) | 5 / 8 | W04/W07 | 合并语音断言工具，保留历史与输出一致，去掉固定措辞依赖 |
| [voice_session](../tests/test_voice_session.py) | 27 / 47 | U27/W04 | 分开转写、语音意图、角色、设备和真实 HTTP 往返 |

### 控制台、诊断与发布

23 个文件，184 个测试函数，311 条收集项。

| 文件 | 函数 / 项 | 验收关联 | 主要处理 |
|---|---:|---|---|
| [adapter_handoff](../tests/test_adapter_handoff.py) | 14 / 34 | W06/O02 | 保留双发送者排斥、试运行、切回、失联和撤销 |
| [admin_notify_and_deploy](../tests/test_admin_notify_and_deploy.py) | 3 / 3 | C05/O01 | 保留管理员接收人固定、缺失拒绝和隐私扫描 |
| [console_bridge](../tests/test_console_bridge.py) | 6 / 13 | O01 | 保留私有桥接、上传和身份验证，真实连接单列 |
| [console_diagnostics](../tests/test_console_diagnostics.py) | 7 / 7 | C05/O01 | 保留只读查询、可见范围与不泄露正文 |
| [console_hosting](../tests/test_console_hosting.py) | 6 / 12 | C05/O01 | 保留单一运行时、监听隔离和控制台故障不拖垮服务 |
| [console_tls](../tests/test_console_tls.py) | 3 / 9 | O01 | 保留真实证书与明文拒绝，测试证书临时生成 |
| [diagnostics](../tests/test_diagnostics.py) | 14 / 14 | C05/O01/W07 | 保留轨迹缺失、合并、迟到和部分成功，抽出观察夹具 |
| [feature_usage](../tests/test_feature_usage.py) | 5 / 5 | C05/O01 | 转向匿名用途统计，排除未提交、禁用与重复数据 |
| [gateway_compat](../tests/test_gateway_compat.py) | 1 / 1 | C03/W06/O01 | 按 V3 协议重写端到端授权、接收、提交和固定管理员目标 |
| [local_console](../tests/test_local_console.py) | 28 / 31 | C01–C18/O01 | 拆旧控制台、导入、浏览器与 Windows，保留变更冲突和预览隔离 |
| [mac_console](../tests/test_mac_console.py) | 3 / 4 | O01 | 保留 Mac 本地入口、票据和关闭连接 |
| [online_access](../tests/test_online_access.py) | 8 / 8 | O01 | 保留单次登录、过期、撤销与会话隔离 |
| [online_browser](../tests/test_online_browser.py) | 8 / 11 | C01–C18/O01 | 保留桌面与窄屏真实浏览器关键操作，取消标签数量要求 |
| [online_http](../tests/test_online_http.py) | 7 / 7 | O01 | 保留登录边界、上传、来源、会话过期与资源控制 |
| [online_policies](../tests/test_online_policies.py) | 10 / 29 | C06/C14–C18 | 保留授权精度、并发修改、原子回滚与预算即时生效 |
| [online_roles](../tests/test_online_roles.py) | 5 / 8 | C01/M02 | 场景化人设、模拟隔离与安全来源 |
| [online_voices](../tests/test_online_voices.py) | 4 / 9 | C01/C06 | 保留授权样本、音色绑定、未验证目标和可逆变更 |
| [release_comparison](../tests/test_release_comparison.py) | 9 / 9 | C05/O01/W07 | 保留版本效果比较、未定价与不明分类、真实重试计量 |
| [release_host](../tests/test_release_host.py) | 9 / 12 | W06/O02 | 保留签名包、切换中断、确认失败与回退 |
| [release_linux](../tests/test_release_linux.py) | 12 / 21 | O02 | 保留候选过期、忙时延后、版本归属与音色配置验证 |
| [release_package](../tests/test_release_package.py) | 5 / 20 | W06/O02 | 保留签名与篡改矩阵，拒绝伪造回退 |
| [release_stage](../tests/test_release_stage.py) | 5 / 23 | O02 | 保留可信来源、精确版本、构建隔离与失败阻断 |
| [release_switch](../tests/test_release_switch.py) | 12 / 21 | O02/O04 | 保留恢复中断、回退不回拨消息、维护窗口与语音文件 |

### 暂停、可选及混合文件

6 个文件，53 个测试函数，62 条收集项。

| 文件 | 函数 / 项 | 验收关联 | 主要处理 |
|---|---:|---|---|
| [admin_evolution_commands](../tests/test_admin_evolution_commands.py) | 13 / 13 | P01–P03/A03 | 旧指令移出，保留不挂载、无外发与只读历史 |
| [evolution_bot_turn_audit](../tests/test_evolution_bot_turn_audit.py) | 20 / 20 | P02/M02/T10 | 暂停诊断，提取来源脱敏、分群、增量与遗忘 |
| [evolution_diagnosis](../tests/test_evolution_diagnosis.py) | 8 / 8 | P01–P03/C05 | 诊断生成退出，双发观测和隐私转入运行状态 |
| [evolution_gates](../tests/test_evolution_gates.py) | 1 / 1 | P03/O02 | 自动合并策略不激活，保留独立发布授权与可追溯性 |
| [optional_game_state](../tests/test_optional_game_state.py) | 4 / 13 | P04/C15 | 玩法可选，撤权写金句保护独立保留 |
| [rsi_eval](../tests/test_rsi_eval.py) | 7 / 7 | P01–P03/C04/A02 | 退出旧自进化发布，迁出停群竞争、观察失败与评测隔离 |
