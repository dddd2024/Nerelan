export interface RuntimeMessage {
  label: string;
  nextStep: string;
}

// Status values: control_store.GOAL_STATES, run_store.TASK_STATUS_ORDER and
// run_read_model.BACKEND_STATUS_TO_FRONTEND_STATE.
const STATUSES: Record<string, [string, string]> = {
  DRAFT: ["草稿", "请完善目标并提交计划。"],
  PLANNED: ["等待启动", "请检查计划并批准执行。"],
  APPROVED: ["等待启动", "请在有效的授权窗口内启动目标。"],
  RUNNING: ["正在执行", "可查看执行记录，等待本次执行结束。"],
  COMPLETED: ["执行完成，待审查", "请查看验证证据并等待独立审查。"],
  BLOCKED: ["需要处理阻塞", "请查看阻塞原因，处理后再继续。"],
  INVALIDATED: ["已失效", "请核对目标和授权后重新制定计划。"],
  SUPERSEDED: ["来源 Issue 已关闭", "目标已经停止调度，执行记录仍可查看。"],
  QUEUED: ["排队中", "等待系统安排执行，无需重复提交。"],
  NOT_DISPATCHED: ["未派发", "请查看关联目标和执行记录。"],
  PREPARING_WORKSPACE: ["正在准备工作区", "请等待工作区准备完成。"],
  RUNNING_FIXTURE: ["正在执行样例", "可查看样例记录；实际任务仍需真实执行和验证。"],
  VALIDATING: ["验证中", "请等待检查结果并查看验证证据。"],
  READY_FOR_REVIEW: ["等待审查", "请查看改动和验证证据并安排独立审查。"],
  READY_FOR_REVIEW_FIXTURE: ["样例执行完成", "请使用真实执行器运行任务并验证结果。"],
  INTERRUPTED: ["执行已中断", "请查看执行记录并确认是否可以恢复。"],
  QUOTA_WAIT: ["等待额度恢复", "请检查账户额度，恢复后再继续。"],
  FAILED: ["执行失败", "请查看失败原因，处理后再重试。"],
  CANCELLED: ["已取消", "如需继续，请确认范围后重新创建任务。"],
  READY_FOR_HUMAN: ["等待人工审查", "请查看改动和验证证据并安排独立审查。"],
  BLOCKED_EXTERNAL: ["外部阻塞", "请检查外部服务和阻塞原因后再继续。"],
  REWORK_REQUIRED: ["需要返工", "请根据验证或审查意见修改后重新检查。"],
  FAILED_TERMINAL: ["终态失败", "请查看失败记录，确认修复方案后再创建执行。"],
  WAITING_FOR_OWNER: ["等待 Owner", "请查看待处理事项并由负责人确认下一步。"],
  // Structured activity/validation statuses from run_read_model._status_for_event.
  ACTIVE: ["活动中", "可查看最新活动记录。"],
  WAITING: ["等待中", "请查看等待原因并确认前置条件。"],
  PASS: ["检查通过", "可查看检查证据并继续后续审查。"],
  FAIL: ["检查未通过", "请查看检查结果并修复问题后重新验证。"],
  UNKNOWN: ["状态未知", "请查看执行记录并核对实际状态。"],
};

// Failure classifications from executor/protocol, routing, review and execution
// modules; window stop reasons from control_store. Dynamic detail stays in title.
const FAILURES: Record<string, [string, string]> = {
  review_not_independent: ["审查缺少独立性", "请配置与实施者独立的审查者后再试。"],
  usage_budget_reached: ["已达到用量预算", "请核对用量并由负责人调整预算后再继续。"],
  usage_reservation_overrun: ["实际用量超出预留", "请核对本次用量并调整后续预留或预算。"],
  usage_unknown_budget_reached: ["未知用量已达预算上限", "请补齐用量证据并核对预算后再继续。"],
  usage_unknown: ["用量未知", "请检查用量记录，确认消耗后再继续派发。"],
  receipt_persistence_failed: ["执行凭据保存失败", "请检查本地存储并核对已有执行记录后再继续。"],
  once_expired: ["本次允许运行的时间已到", "请先查看任务进度，系统不会自动重试。"],
  window_expired: ["允许运行的时间已到", "请先查看进度，需要继续时请负责人重新授权。"],
  renew_until_reached: ["已到自动续期的截止时间", "请由负责人重新确认是否继续运行。"],
  owner_stopped: ["负责人已停止自动运行", "可以到“任务”查看已有结果。继续前需由负责人重新确认。"],
  owner_revoked: ["负责人已撤销授权", "请由负责人重新确认授权后再继续。"],
  executor_dispatch_failed: ["执行器派发失败", "请检查执行器配置和执行记录后重试。"],
  MODEL_UNAVAILABLE: ["模型不可用", "请检查模型权限或选择其他可用模型。"],
  "MODEL_UNAVAILABLE:model_is_not_supported": ["当前账号不支持这个模型", "请选择其他助手或账号支持的模型。"],
  "MODEL_UNAVAILABLE:model_not_supported": ["当前账号不支持这个模型", "请选择其他助手或账号支持的模型。"],
  "MODEL_UNAVAILABLE:model_not_found": ["找不到所选模型", "请换个助手，或选择账号支持的模型。"],
  codex_managed_login_unavailable: ["Codex 还没登录", "请打开 Codex 登录，或换个已登录的助手。"],
  claude_code_managed_login_unavailable: ["Claude Code 还没登录", "请打开 Claude Code 登录，或换个已登录的助手。"],
  desktop_stopped: ["你已停止这次任务", "返回原需求查看是否有可继续的改动。"],
  desktop_interrupted: ["上次运行意外中断", "返回原需求查看是否有可继续的改动。"],
  assistant_login_required: ["助手还没登录", "请先登录，或换一个已登录的助手。"],
  assistant_model_rejected: ["当前账号用不了这个模型", "请换个助手，或选择账号支持的模型。"],
  assistant_binding_unavailable: ["之前选的助手用不了", "请重新选择可用的助手。"],
  "binding_resolution_failed:executor_not_operational": ["助手暂时无法启动", "请检查安装和登录状态，或换个助手。"],
  MODEL_REFUSED: ["模型拒绝执行", "请检查任务范围和拒绝原因，必要时调整任务。"],
  policy_refusal: ["模型因策略拒绝执行", "请核对任务范围与拒绝原因后调整请求。"],
  api_error_429: ["上游模型限流（429）", "免费模型较容易触发限流。已快速结束等待，请直接切换其他可用模型重试，或稍后再试。"],
  quota_exhausted: ["账户额度已耗尽", "请检查账户额度，恢复后再继续。"],
  quota_paused: ["已因额度暂停", "无需重复提交。"],
  dispatch_quota_wait: ["上次额度检查未通过", "无需重复提交。"],
  dispatch_goal_ended: ["原计划已结束", "可查看已有记录。"],
  dispatch_goal_blocked: ["目标受阻", "请先查看关联目标。"],
  dispatch_window_inactive: ["执行窗口不可用", "请查看关联目标。"],
  quota_checkpoint_failed: ["额度检查点失败", "请核对额度和执行记录后再恢复。"],
  provider_quota_limit: ["上游容量受限（429）", "免费模型或当前通道暂时拥堵。建议切换其他可用模型重试，或稍后再试。"],
  provider_overloaded: ["服务方繁忙", "请稍后重试或选择其他可用服务。"],
  timeout: ["执行超时", "请查看执行记录，确认已有结果后再决定是否重试。"],
  planner_failed: ["规划步骤失败", "请查看执行记录；单模型简单任务建议使用「单 Agent」模式直接执行。"],
  "planner_failed:opencode_timeout": ["规划步骤超时（OpenCode 无响应或限流等待过久）", "常见原因是上游免费模型触发 429 限流或长时间无输出。请切换其他可用模型，或使用「单 Agent」模式重试。"],
  "planner_failed:opencode_stalled": ["规划步骤长时间无输出，已自动停止", "请检查模型可用性或切换其他模型后重试。"],
  lease_gone_during_rate_limit_wait: ["等待上游限流（429）恢复时已超时结束", "该模型（尤其是免费模型）当前受限流影响。请直接切换其他可用模型重试，无需长时间等待。"],
  executor_nonzero: ["执行器异常退出", "请查看执行记录中的退出原因并处理后重试。"],
  malformed_executor_output: ["执行器输出格式无效", "请检查执行记录和执行器配置后重试。"],
  deterministic_validation_failure: ["确定性检查未通过", "请查看检查结果并修复问题后重新验证。"],
  patch_hygiene_failed: ["补丁格式检查未通过", "请修复补丁格式问题后重新检查。"],
  no_runnable_model: ["没有可运行的模型", "请检查模型配置、额度和任务所需能力。"],
  no_willing_model: ["没有模型愿意执行", "请查看拒绝原因并调整任务范围。"],
  pinned_model_unavailable: ["指定模型不可用", "请检查指定模型的权限、额度和配置。"],
  cli_unavailable: ["执行工具不可用", "请检查本地执行工具是否已安装并可用。"],
  executor_unavailable: ["执行工具未安装", "这个模型需要的执行工具（如 OpenCode、Codex 或 Claude Code）在本机没有找到，安装后重启 Nerelan。"],
  auth_provider_route_failure: ["助手未能验证账号", "请检查登录状态和连接设置，或换个助手。"],
  network_provider_failure: ["服务连接失败", "请检查网络和服务连接后重试。"],
  model_provider_unavailable: ["模型服务不可用", "请检查服务配置或选择其他可用模型。"],
  cleanup_unconfirmed: ["无法确认执行器已退出", "请核对本地进程和执行记录，确认结束后再重试。"],
  executor_error: ["执行器出错", "请查看执行记录并检查本地执行环境。"],
  coordinator_execution_error: ["调度执行出错", "请查看调度记录并核对任务的实际执行状态。"],
  "binding_resolution_failed:paid_subscription_gateway": ["付费订阅不能经网关派发", "Claude、Codex/GPT、反重力订阅只能由官方工具执行。系统会改用其他模型；没有可用模型时，请启用官方工具或其他来源。"],
  paid_subscription_gateway: ["付费订阅不能经网关派发", "请改用官方工具，或选择其他来源的模型。"],
  binding_resolution_failed: ["连接配置无法解析", "请检查任务绑定的连接和模型配置。"],
  invalid_plan_handoff: ["计划交接无效", "请查看规划结果并重新生成有效的计划。"],
  missing_plan_handoff: ["缺少计划交接", "请检查规划记录并补齐计划结果。"],
  invalid_review_handoff: ["审查交接无效", "请检查审查记录并补齐有效的审查结果。"],
  planner_product_mutation: ["规划者修改了产品文件", "请核对越界改动并恢复正确的规划范围。"],
  reviewer_product_mutation: ["审查者修改了产品文件", "请核对越界改动并重新安排只读独立审查。"],
  no_coder_product_diff: ["实施者未产生改动", "请检查任务要求和执行记录后再安排实施。"],
  ambiguous_external_operation: ["外部操作结果不确定", "请核对外部实际状态，确认后再继续。"],
  head_moved: ["代码版本已变化", "请核对最新版本并重新验证和审查。"],
  coder_snapshot_missing: ["缺少实施快照", "请检查实施证据并补齐快照后再继续。"],
  coder_snapshot_mismatch: ["实施快照不一致", "请核对改动和快照后重新验证。"],
  resume_context_invalid: ["恢复上下文无效", "请核对恢复记录和任务状态后再继续。"],
  orphaned_preparation: ["工作区准备被中断", "请检查工作区和执行记录后再恢复。"],
  policy_worktree_violation: ["工作区不符合授权范围", "请检查工作区路径与任务授权范围。"],
  stream_budget_exhausted_before_dispatch: ["派发前预算已耗尽", "请核对预算后再派发任务。"],
  stream_budget_usage_unknown_before_dispatch: ["派发前用量未知", "请补齐用量记录并核对预算后再派发。"],
  stream_budget_abort_confirmed: ["已因流式预算停止", "请核对执行结果和用量后调整预算。"],
  stream_budget_abort_unknown: ["预算停止结果不确定", "请先核对进程状态和用量，确认后再继续。"],
  server_session_error: ["执行会话出错", "请检查会话记录和服务连接后再继续。"],
  server_transport_failed: ["执行会话连接失败", "请检查本地执行服务及连接状态。"],
  server_transport_internal_failure: ["执行会话传输出错", "请查看执行记录并检查本地执行服务。"],
  model_review_rejected: ["独立审查未通过", "请按审查意见修改后重新验证和审查。"],
  model_review_invalid_output: ["审查结果格式无效", "请检查审查记录并重新生成有效的审查结果。"],
  model_review_connection_unsupported: ["连接不支持审查", "请选择支持独立审查的连接。"],
  model_review_sandbox_unsupported: ["审查沙箱不受支持", "请配置支持只读审查的执行环境。"],
  model_review_evidence_required: ["缺少审查证据", "请补齐当前版本的独立审查证据。"],
  model_review_evidence_invalid: ["审查证据无效", "请核对当前版本并重新进行独立审查。"],
  model_review_workspace_unavailable: ["审查工作区不可用", "请检查保留的工作区后重新安排审查。"],
  model_review_workspace_unverifiable: ["审查工作区无法核验", "请核对工作区来源和版本后重新安排审查。"],
  model_review_diff_unavailable: ["审查改动不可用", "请检查保留的改动证据后重新安排审查。"],
  model_review_input_mutation: ["审查输入被修改", "请核对冻结的审查输入并重新安排审查。"],
  model_review_input_changed: ["审查输入已变化", "请基于当前版本重新生成审查输入。"],
  model_review_artifact_input_required: ["缺少审查产物输入", "请补齐实施产物后再安排审查。"],
  model_review_terminal_task_requires_new_execution: ["审查需要新的执行", "请为已结束的审查任务创建新执行。"],
  model_review_runtime_inside_product: ["审查运行目录不符合要求", "请将审查运行目录配置在产品目录之外。"],
  model_review_checkpoint_invalid: ["审查检查点无效", "请核对审查记录并补齐有效检查点。"],
  validation_failed: ["验证失败", "请查看验证记录并修复问题后重试。"],
  execution_failed: ["执行失败", "请查看执行记录并处理失败原因后重试。"],
  failed: ["执行失败", "请查看执行记录并处理失败原因后重试。"],
  blocked: ["执行受阻", "请查看阻塞原因并处理后继续。"],
  unapproved: ["尚未获得批准", "请由负责人核对任务范围并批准后再继续。"],
  role_failed: ["角色执行失败", "请查看对应角色的执行记录后再安排执行。"],
  opencode_nonzero: ["执行器异常退出", "请查看执行记录中的退出原因并处理后重试。"],
  executor_stalled: ["Agent 长时间没有任何输出，已被停止", "最常见的原因是模型被限流（429）后一直在等。可以换一个模型重试，或稍后再试。"],
  opencode_stalled: ["Agent 长时间没有任何输出，已被停止", "最常见的原因是模型被限流（429）后一直在等。可以换一个模型重试，或稍后再试。"],
  opencode_timeout: ["执行超过时间上限", "这个模型可能太慢或卡住了。可以换一个更快的模型重试。"],
  executor_terminated: ["Agent 被系统中断（关机或关闭了窗口）", "系统会用同一个模型接着上次的进度重试；没有自动重试时，可以重新启动。"],
  functional_check_failed: ["功能检查没有通过", "请查看检查输出。如果失败的是已知会偶发失败的测试，可以直接重试。"],
  task_unsuccessful: ["有任务没有成功", "请打开对应目标，查看页面顶部的停止原因。"],
  worktree_preparation_failed: ["工作区准备失败", "请检查磁盘空间和仓库状态后重试。"],
};

// Both native executors use codex_executor._e for these classifications.
for (const executor of ["codex", "claude_code"]) {
  for (const [suffix, message] of Object.entries({
    timeout: FAILURES.timeout,
    usage_limit: FAILURES.quota_exhausted,
    turn_failed: FAILURES.executor_error,
    process_failed: FAILURES.executor_nonzero,
    process_start_failed: ["执行器启动失败", "请检查本地执行环境后重试。"],
    tool_launch_failed: ["执行工具启动失败", "请检查本地工具和沙箱环境后重试。"],
    no_product_changes: ["没有产生预期的文件修改", "请检查任务要求和执行记录后再安排实施。"],
    stream_read_failed: FAILURES.network_provider_failure,
    stdin_write_failed: FAILURES.executor_error,
    stderr_limit_exceeded: ["执行器错误输出过多", "请查看执行记录中的首个错误并修复。"],
  } satisfies Record<string, [string, string]>)) {
    FAILURES[`${executor}_${suffix}`] = message;
  }
}

export function runtimeMessage(code: string): RuntimeMessage {
  const lookup = (key: string) => Object.hasOwn(STATUSES, key) ? STATUSES[key]
    : Object.hasOwn(FAILURES, key) ? FAILURES[key] : undefined;
  const cause = code.replace(/^worktree_preparation_failed:/, "");
  const pair = cause.split(":", 2).join(":");
  const entry = lookup(cause) ?? lookup(pair) ?? lookup(code) ?? lookup(code.split(":", 1)[0]);
  return entry ? { label: entry[0], nextStep: entry[1] } : { label: code, nextStep: "" };
}

/** Why the host refuses to dispatch a binding (subscription_gateway.block_cause). */
export function dispatchBlockLabel(cause: string): string {
  const [kind, name] = cause.split(":", 2);
  const reason: Record<string, string> = {
    provider: `这是付费订阅账号（${name}）`,
    group_member: `这个组里有付费订阅账号（${name}）`,
    group_membership_unknown: "这个组的成员没有申报，可能用到付费订阅账号",
    auto_membership_unknown: "自动组的成员由网关决定，可能用到付费订阅账号",
    model_family: `没有写明来源，网关可能用付费订阅账号提供 ${name} 模型`,
    model_unknown: "没有写明模型，网关可能用付费订阅账号",
    settings_unreadable: "模型路由设置读不出来，无法确认来源",
  };
  return `不派发：${reason[kind] ?? "可能用到付费订阅账号"}。付费订阅只能由官方工具执行。`;
}

/** Replace the host's exclusion code in English evidence text. */
export function explainPaidGateway(text: string): string {
  return text.replaceAll("paid_subscription_gateway", "付费订阅不能经网关派发");
}

export function runtimeExplanation(code: string): string {
  const { label, nextStep } = runtimeMessage(code);
  return nextStep ? `${label}：${nextStep}` : code;
}

export function runtimeTitle(code: string): string {
  const { nextStep } = runtimeMessage(code);
  return nextStep ? `${code}\n${nextStep}` : code;
}
