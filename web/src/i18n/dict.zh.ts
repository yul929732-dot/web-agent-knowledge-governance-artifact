/**
 * 中文文案。值是现有界面的原文，逐字复制，不做任何润色。
 * 例外：按论文口径纠正的 5 条事实错误单独标注 paper-fix，交付时列出。
 */
export const zh = {
  "app.title": "GuideKeeper 本地研究 Console",

  "nav.run.label": "运行",
  "nav.run.hint": "执行与证据",
  "nav.pair.label": "配对",
  "nav.pair.hint": "双条件对照",
  "nav.policy.label": "策略",
  // paper-fix 1：原文「八种动作」
  "nav.policy.hint": "五动作三状态",
  "nav.knowledge.label": "知识",
  "nav.knowledge.hint": "版本与指针",
  "nav.review.label": "复核",
  // paper-fix 5：原文「决定与收据」
  "nav.review.hint": "决定与验证记录",
  "nav.aria": "视图",

  "topbar.sample": "示例数据",
  "topbar.sampleTitle": "后端未连接，当前展示的是与真实 schema 同形的示例数据",
  "topbar.material": "材质",
  "topbar.replay": "重播轨迹",
  "lang.aria": "语言",

  "run.taskUnavailable": "任务名未公开",
  "run.partialRead": "已读部分",
  "run.derivedFromEvents": "由事件派生",
  "run.cursorResetOne": "游标失效，已从头重读 {n} 次",
  "run.cursorResetMany": "游标失效，已从头重读 {n} 次",
  "run.noEvents": "还没有事件",
  "run.reading": "正在读取事件流",
  "run.emptyBody":
    "运行由研究侧 WorkArena CLI 冻结 ActiveSelection 后产生。Console 只读，不发起运行。",
  "run.streamInterrupted": "读取中断，已保留已读事件并自动重试",
  "run.retryNow": "立即重试",
  "stream.readFailed": "读取失败",
  "client.requestFailed": "接口请求失败",
  "governance.readFailed": "治理记录读取失败",

  "diagnosis.sub": "四问分开问：缺证据的一问不越过下一问",

  "diag.availability": "可用性",
  "diag.exposure": "暴露",
  "diag.conformance": "行为一致性",
  "diag.causal": "因果效应",
  "diag.available.present": "已具备",
  "diag.available.absent": "未具备",
  "diag.note.unpublished": "episode 未发布，选择集不可读",
  "diag.note.selection": "运行前是否进入选择集",
  "diag.note.noExposure": "没有逐请求暴露记录",
  "diag.note.mixed": "逐请求汇总，混合值",
  "diag.note.summary": "逐请求记录的汇总值",
  "diag.note.notMeasured": "后端不度量，schema 固定 unknown",
  "diag.note.isolation": "隔离性未验证时只能是 unknown",

  "inspector.empty":
    "选一行轨迹看它的原始记录。左侧是事件，右侧是派生出来的四问。",
  "inspector.raw": "原始记录",
  "inspector.note":
    "conformance 与 causal_effect 由 episode 给出，后端不度量行为一致性，界面不做推断。",
  "inspector.stepAlt": "step {id} 截图",

  "trace.kind.step": "步骤",
  "trace.kind.request": "请求",
  "trace.kind.response": "响应",
  "trace.kind.query": "查询",
  "trace.kind.check": "判定",
  "trace.notMeasured": "未测量",
  "trace.search": "搜索轨迹",
  "trace.errorsOnly": "仅看错误",
  "trace.running": "运行中",
  "trace.receiving": "接收中",
  "trace.treeAria": "轨迹，上下键移动，左右键折叠展开",
  "trace.expand": "展开 {label}",
  "trace.collapse": "折叠 {label}",
  "trace.failed": "失败",
  "trace.hidden": "{n} 个 span 已折叠或被筛选",
  "trace.lane.steps": "步骤",
  "trace.lane.model": "模型",
  "trace.lane.tools": "工具",
  "trace.windowAria": "时间窗，左右键平移，加减缩放，0 复位",
  "trace.windowValue": "{start} 到 {end}",
  "trace.zoomTitle":
    "拖动放大到某一段，双击复位；键盘 ← → 平移，+ - 缩放，0 复位",
  "trace.reset": "复位",

  "states.loading": "正在读取事件流",
  "states.empty.title": "还没有运行记录",
  "states.empty.body":
    "运行由研究侧 WorkArena CLI 冻结 ActiveSelection 后产生，Console 只读，不发起运行。",
  "states.reload": "重新读取",
  "states.error.title": "读取失败",
  "states.error.note": "已有内容时保留已读数据并自动重试",
  "states.budget.calls": "调用次数或墙钟时间",
  "states.budget.bytes": "请求字节预算",
  "states.budget.after": "：{n} 次调用后终止",
  "states.budget.reason":
    "终止原因 {cause}。reward 以后端冻结值为准，界面不替它补结论",
  "states.insufficient":
    "这一轮没有暴露证据。四问缺一即不推断，行为一致性与因果效应保持 unknown，不给结论，也不画增益。",
  "states.gallery.title": "五种边界状态",
  "states.gallery.body":
    "全部取自后端真实语义：空集合、partial 游标、http_error、budget_exceeded、证据缺失。没有一种是假想状态。",
  "states.gallery.empty": "空态",
  "states.gallery.loading": "加载中",
  "states.gallery.error": "请求失败",
  "states.gallery.budget": "预算耗尽",
  "states.gallery.insufficient": "证据不足",
  "states.gallery.errorMessage": "http_error 502：上游返回了不可重试的错误。",

  "pair.title": "配对回放",
  "pair.bodyShort": "同一任务实例、同一知识版本，只改暴露条件。",
  "pair.emptyTitle": "还没有可描述的配对",
  "pair.emptyBody":
    "配对由研究侧导入，Console 只读。没有配对就没有对照，也就不做任何因果推断。",
  "pair.bodyLong":
    "同一任务实例、同一知识版本，只改暴露条件。这是全站唯一可以并置比较的单元，其余差异都不能归因。",
  "pair.notEligible": "这一对不具备描述资格，不并置数值",
  "pair.sameReward": "本轮没有拉开差异：两次运行 reward 相同。",
  "pair.diffReward": "两次运行 reward 不同（{a} 对 {b}）。",
  "pair.reasonsOnly": "这一对不具备描述资格时只展示 reasons，不并置数值。",
  "pair.isolationNote":
    "隔离性标注为 {iso} 时，差异不能归因于知识；因果效应保持 {effect}。",
  "pair.partial":
    "当前运行仍在接收事件；配对数值来自导入时的冻结结果，不随事件流变化",

  "policy.title": "治理策略",
  // paper-fix 2：原文「八选一。前五种推进一个处置，后三种是未完成态」
  "policy.body":
    "recommendation 是八选一：五个动作、三个状态。五个动作推进候选，三个状态不是结论。",
  "policy.meaning": "含义",
  "policy.outcome": "后果",
  // paper-fix 5：原文「passed 收据」
  "policy.tail":
    "启用需要 passed 验证记录。人工决定是 initialize / reject / activate / retire / rollback，没有 approve 这一项。",
  "policy.keep.gloss": "保留，低风险且模型仍需要这条指导",
  "policy.keep.outcome": "留在 Guidance",
  "policy.revise.gloss": "修订，局部不匹配，改文本但保留登记的任务范围",
  "policy.revise.outcome": "生成新版本",
  // paper-fix 3：原文「加守卫，语言层保留，改由守卫兜底」
  "policy.guard.gloss": "守卫化，把指令绑定到确定性谓词",
  "policy.guard.outcome": "代码内规则接管",
  // paper-fix 4：原文「委派，从守卫移回语言层」
  "policy.delegate.gloss": "委派，低风险、模型充分、通过隔离对照",
  "policy.delegate.outcome": "模型接管",
  "policy.retire.gloss": "退役，在声明范围内失效",
  "policy.retire.outcome": "生命周期转为 retired",
  "policy.watch.gloss": "观察，需要更多证据",
  "policy.watch.outcome": "配置不变",
  "policy.residual.gloss": "残留，独立原因成立",
  "policy.residual.outcome": "配置不变",
  "policy.interaction.gloss": "待交互，交互仍未解决",
  "policy.interaction.outcome": "配置不变",

  "knowledge.title": "知识版本链",
  "knowledge.bodyShort":
    "左边是沿革，右边是 ActiveSelection 现在指向的那一版。",
  "knowledge.emptyLoading": "正在读取版本链",
  "knowledge.emptyTitle": "还没有可定位的知识版本",
  "knowledge.emptyBody":
    "版本链读取 /knowledge/{oku}/versions。OKU 由当前运行冻结的 knowledge-snapshot.json 或候选草稿定位；两者都不存在时保持空态，不套示例数据。",
  "knowledge.bodyLong":
    "左边是沿革，右边是 ActiveSelection 现在指向的那一版。指针能移动，颜色不能。",
  "knowledge.count": "{n} 个版本",
  "knowledge.active": "生效中",
  "knowledge.latest": "最新登记，未生效",
  "knowledge.appendOnly":
    "版本只增不改。回滚是移动指针，不是删除；登记是延长链条，不是生效。",
  "knowledge.beforeRollback": "回滚前",
  "knowledge.noActive":
    "/active 尚未返回生效指针：这个 OKU 还没有 initialize 决定，右侧展示的是最新登记版本。",

  "review.title": "人工复核",
  "review.bodyShort":
    "五个动作是 initialize / reject / activate / retire / rollback，没有 approve。",
  "review.emptyLoading": "正在读取复核记录",
  "review.emptyTitle": "还没有人工复核记录",
  // paper-fix 5：原文「passed 收据」
  "review.emptyBody":
    "复核只在存在候选与决定时产生。启用研究候选需要 passed 验证记录；没有记录时这里保持空态，不写示例结论。",
  "review.bodyLong":
    "五个动作里没有 approve。所有结论都读自决定记录与候选状态，界面不替人下判断。",
  "review.pending": "待复核",
  "review.needs": "需要满足",
  "review.unmet": "{n} 项未达成",
  "review.rationales": "候选草稿给出的理由（{n} 条）",
  "review.reasonLabel": "决定理由",
  "review.noDecision": "还没有决定，候选停留在待复核。",
  "review.candidateLabel": "候选",
  "review.pendingCount": "{n} 条待处理 / 共 {total} 条",
  "review.req.activation": "启用验证记录",
  "review.req.evidence": "证据来源",
  "review.req.isolation": "因果隔离",
  "review.req.eligible": "描述资格",
  "review.req.none": "无候选",
  "review.req.nonePair": "无配对",
  "review.req.noteActivate":
    "activate 要求 validation_status=passed 且带 validation_id",
  "review.req.noteEvidence": "pair_reference_only 只是引用配对，不等于研究证据",
  "review.req.noteIsolation": "隔离性未验证时不能归因",
  "review.req.noteEligible": "eligible_for_description=false 时不并置数值",
  "review.verdict.initialize": "初始化",
  "review.verdict.reject": "驳回",
  "review.verdict.activate": "启用",
  "review.verdict.retire": "退役",
  "review.verdict.rollback": "回滚",
} as const;

export type Key = keyof typeof zh;
