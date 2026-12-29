const NEGATED_EDIT_RE = /(?:不要|勿|请勿)\s*(?:修改|改动|编辑|改代码|写文件|删除|提交|新增|实现|修复|重构)|(?:do\s+not|don't|without)\s+(?:edit|modify|change|write|commit|delete|implement|refactor|create)(?:ing|s)?/gi;
const READ_ONLY_MARKER_RE = /只读\s*(?:查看|检查|分析|梳理|排查|审查|审计|浏览|阅读|调研|了解|评估|说明|解释|盘点|总结)|仅\s*(?:查看|检查|分析|梳理|排查|审查|审计|浏览|阅读|调研|了解|评估|说明|解释|盘点|总结)|只\s*(?:查看|检查|分析|梳理|排查|审查|审计|盘点|总结)|^\s*(?:分析|评估|梳理|排查|盘点|总结|解释|说明|介绍|汇报|回顾|对比|解读|查看|检查)|给出.{0,12}(?:重点|建议|方案|思路|方向|结论|总结|报告|清单)|给点?.{0,8}(?:建议|重点|方案|思路)|下一步.{0,8}(?:重点|做什么|怎么走|建议|方向)|(?:有什么问题|有哪些风险|怎么设计|是如何设计|是怎么设计)|^\s*(?:read[- ]?only|inspect\s+only|analysis\s+only|review\s+only)\b/i;
const MUTATION_INTENT_RE = /修复|修掉|修好|修一下|就修|实现|实施|部署|执行|发布|上线|安装|配置|运行|跑一下|生成|开发|改造|新增|重构|修改|改一下|改好|改动|编辑|删除|删掉|提交|创建|添加|增加|加上|加个|更新|调整|优化|完善|补充|补上|补齐|补全|移除|去掉|替换|改成|改为|重命名|移动|合并|重写|编写|写个|写进|升级|迁移|清理|拆分|落地|解决|重做|处理一下|\b(?:fix|implement|refactor|modify|edit|create|delete|patch|rewrite|update|add|change|write|remove|rename|move|replace|revert|support|make|allow|enable|disable|migrate|upgrade|bump|extract|wire|ensure|deploy|execute|publish|release|install|configure|run|generate|build)\b/i;

export function isReadOnlyAnalysisRequest(text: string | undefined | null): boolean {
  if (!text || !text.trim()) return false;
  if (!READ_ONLY_MARKER_RE.test(text)) return false;
  const cleaned = text.replace(NEGATED_EDIT_RE, " ");
  return !MUTATION_INTENT_RE.test(cleaned);
}
