const NEGATED_EDIT_RE = /(?:不要|勿|请勿)\s*(?:修改|改动|编辑|改代码|写文件|删除|提交|新增|实现|修复|重构)|(?:do\s+not|don't|without)\s+(?:edit|modify|change|write|commit|delete|implement|refactor|create)(?:ing|s)?/gi;
const READ_ONLY_MARKER_RE = /只读\s*(?:查看|检查|分析|梳理|排查|审查|审计|浏览|阅读|调研|了解|评估|说明|解释)|仅\s*(?:查看|检查|分析|梳理|排查|审查|审计|浏览|阅读|调研|了解|评估|说明|解释)|只\s*(?:查看|检查|分析|梳理|排查|审查|审计)|^\s*(?:read[- ]?only|inspect\s+only|analysis\s+only|review\s+only)\b/i;
const MUTATION_INTENT_RE = /修复|修掉|实现|新增|重构|修改|改动|编辑|删除|提交|创建|添加|增加|加上|更新|调整|优化|完善|补充|移除|去掉|替换|改成|改为|重命名|移动|合并|\b(?:fix|implement|refactor|modify|edit|create|delete|patch|rewrite|update|add|change|write|remove|rename|move|replace|revert|support|make|allow|enable|disable|migrate|upgrade|bump|extract|wire|ensure)\b/i;

export function isReadOnlyAnalysisRequest(text: string | undefined | null): boolean {
  if (!text || !text.trim()) return false;
  if (!READ_ONLY_MARKER_RE.test(text)) return false;
  const cleaned = text.replace(NEGATED_EDIT_RE, " ");
  return !MUTATION_INTENT_RE.test(cleaned);
}
