const NEGATED_EDIT_RE = /(?:不要|不|勿|请勿)\s*(?:修改|改动|编辑|改代码|写文件|删除|提交|新增|实现|修复|重构)|(?:do\s+not|don't|without|no)\s+(?:edit|modify|change|write|commit|delete|implement|refactor|create)(?:ing|s)?/gi;
const READ_ONLY_MARKER_RE = /只读|仅查看|仅分析|只查看|只分析|read[- ]?only|inspect\s+only|analysis\s+only|review\s+only|(?:不要|不|勿|请勿)\s*(?:修改|改动|编辑|改代码|写文件)|(?:do\s+not|don't|without)\s+(?:edit|modify|change|write)(?:ing)?|no\s+(?:edits|changes|file\s+changes)/i;
const MUTATION_INTENT_RE = /修复|实现|新增|重构|修改|改动|编辑|删除|提交|创建|\b(?:fix|implement|refactor|modify|edit|create|delete|patch|rewrite|update)\b/i;

export function isReadOnlyAnalysisRequest(text: string | undefined | null): boolean {
  if (!text || !text.trim()) return false;
  if (!READ_ONLY_MARKER_RE.test(text)) return false;
  const cleaned = text.replace(NEGATED_EDIT_RE, " ");
  return !MUTATION_INTENT_RE.test(cleaned);
}
