// Runs on the trusted host. Only the document and synthetic inputs enter the offline page.
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { openPreview } from './trusted-client.mjs';

const item = (state, name, detail) => ({ state, name, detail });
const missed = (name, detail) => item('untested', name, detail);

export async function tryPage(browser, html, request) {
  const results = [];
  let page;
  try {
    page = await openPreview(browser, html, { width: 1280, height: 800 }, false);
    page.setDefaultTimeout(1800);
    // Playwright's own service-worker blocker reads navigator.serviceWorker
    // before any page script. Opaque origins already forbid that access.
    const pageFailed = async () => (await page.pageErrors()).some(error =>
      !(error.name === 'SecurityError' && error.message.includes("'serviceWorker'")
        && error.message.includes('sandboxed') && error.stack?.includes('at <anonymous>') && !error.stack.includes('preview.nerelan.invalid')));
    const body = page.locator('body');
    if (await pageFailed() || !await body.isVisible()) {
      return [item('failed', '打开网页', '打开时发生错误，或没有可见的页面。')];
    }
    results.push(item('passed', '打开网页', '已在断网窗口中打开这次制作的网页。'));
    const field = page.locator('textarea:visible, input:not([type]):visible, input[type=text]:visible, input[type=number]:visible');
    const button = name => page.getByRole('button', { name, exact: true });
    const check = async (name, run, passed, failed) => {
      try {
        const ok = await run();
        results.push(ok == null ? missed(name, '没找到能核对的结果，请打开试用确认。')
          : item(ok ? 'passed' : 'failed', name, ok ? passed : typeof failed === 'function' ? failed() : failed));
      } catch {
        results.push(missed(name, '没能完成这项操作，请手动试一下。'));
      }
    };

    // Plain examples from the approved request, never scripts or selectors from the app.
    const examples = request.matchAll(/输入[“「]([^”」\n]{1,120})[”」]，?点(?:击)?[“「]([^”」\n]{1,30})[”」]，?应(?:看到|显示)[“「]([^”」\n]{1,80})[”」]/gu);
    const seen = new Set();
    for (const [, value, action, expected] of examples) {
      const key = JSON.stringify([value, action, expected]);
      if (seen.has(key)) continue;
      seen.add(key);
      if (seen.size > 4) {
        results.push(missed('其余例子', '每次最多自动核对 4 个例子。'));
        break;
      }
      await check('需求中的例子 ' + seen.size, async () => {
        if (await field.count() !== 1 || await button(action).count() !== 1) return null;
        await field.fill(value);
        const target = page.getByText(expected, { exact: true }).filter({ visible: true }).first();
        if (await target.isVisible()) return null;
        await button(action).click();
        return target.waitFor({ state: 'visible' }).then(() => true, () => false);
      }, '点“' + action + '”后看到了“' + expected + '”。', '点“' + action + '”后没有看到“' + expected + '”。');
    }

    if (/对话残留/.test(request)) {
      const start = button('开始检查');
      if (await field.count() === 1 && await start.count() === 1) {
        await tryTextReview(page, field, start, check, request);
      } else {
        results.push(missed('正文检查', '没找到唯一的正文输入框和“开始检查”按钮。'));
      }
    }
    if (await pageFailed()) results.push(item('failed', '运行过程', '操作时网页发生错误。'));
    results.push(results.length === 1
      ? missed('需求中的功能', '没有可自动核对的例子。请打开网页试用。')
      : missed('使用体验', '只试了列出的例子。操作是否顺手、其他输入的效果还需你确认。'));
    return results;
  } catch {
    return [missed('打开网页', '试用窗口未能完成加载，请重试。')];
  } finally {
    await page?.context().close().catch(() => {});
  }
}

// A text review tool should find real matches without joining independent lines.
// Use visible controls and results, never implementation names or version numbers.
async function tryTextReview(page, field, start, check, request) {
  const button = name => page.getByRole('button', { name, exact: true });
  const resultList = page.getByRole('list', { name: '检查结果' });
  const list = resultList.getByRole('listitem');
  const findings = list.filter({ hasText: '对话残留' });
  const blanks = list.filter({ hasText: '未填占位符' });
  const all = button('全部');
  const run = async text => {
    await field.fill(text);
    await start.click();
  };
  if (await all.count() === 1 && await all.isEnabled()) await all.click();
  const phrases = ['作为一个 AI 助手', '当然可以，以下是'];
  const sample = '我在使用 AI 助手。\n' + phrases[0] + '，我能帮你。\n问卷有【待补充】份。\n综上所述，需复查。';
  const noResults = async () => /未检出|没有发现|未发现/.test(await page.getByRole('status').innerText());
  const status = page.getByRole('status');
  const pending = resultList.and(page.locator('[aria-busy="true"]'));
  const read = async () => {
    const [rows, statuses, busy] = await Promise.all([
      list.allInnerTexts(), status.allInnerTexts(), pending.count(),
    ]);
    const text = statuses.length === 1 ? statuses[0] : '';
    // An initial prompt permits Start but cannot confirm a completed check.
    const preparing = /正在检查|检查中|正在处理|处理中/.test(text);
    return { rows, busy: !!busy, empty: /未检出|没有发现|未发现/.test(text),
      preparing, waiting: preparing || /尚未(?:开始|检查)/.test(text) };
  };
  const observable = state => state.busy || state.waiting || state.empty || !!state.rows.length;
  const chatRows = state => state.rows.filter(line => line.includes('对话残留'));
  const matches = state => {
    const lines = chatRows(state);
    return !state.empty && lines.length === 2 && phrases.every(phrase => lines.some(line => line.includes(phrase)));
  };
  const observe = async text => {
    await field.fill(text);
    // Input validation can temporarily disable Start. Only activity after
    // the click can establish that this check completed.
    const clickDeadline = performance.now() + 1800;
    let before = await read();
    for (;;) {
      const remaining = clickDeadline - performance.now();
      if (remaining <= 0) return { state: before, ready: false, seen: false };
      if (before.busy || before.preparing) {
        await delay(Math.min(50, remaining));
        before = await read();
        continue;
      }
      // Playwright may wait for an enabled, unobstructed button. Discard
      // any results that appeared during that wait as pre-click activity.
      await start.click({ trial: true, timeout: remaining });
      before = await read();
      if (!before.busy && !before.preparing) break;
    }
    const beforeRows = JSON.stringify(before.rows);
    const timeout = clickDeadline - performance.now();
    if (timeout <= 0) return { state: before, ready: false, seen: false };
    await start.click({ timeout });
    const deadline = performance.now() + 1800;
    let previous = JSON.stringify(before);
    let stableSince = performance.now();
    let sawBusy = false;
    let seen = observable(before);
    for (;;) {
      const state = await read();
      const now = performance.now();
      const key = JSON.stringify(state);
      if (key !== previous) {
        previous = key;
        stableSince = now;
      }
      sawBusy ||= state.busy;
      seen ||= observable(state);
      const completed = sawBusy && !state.busy;
      const fresh = completed || JSON.stringify(state.rows) !== beforeRows
        || (!state.rows.length && state.empty && !before.empty);
      const ready = fresh && !state.busy && !state.waiting && now - stableSince >= 150;
      // A busy-to-idle transition makes identical output observable, but it does
      // not shorten the window: another asynchronous result can still follow.
      if (now >= deadline) return { state, ready, seen };
      await delay(Math.min(50, deadline - now));
    }
  };
  let detected = false;
  let falseHits = 0;
  let positiveIncomplete = false;
  let splitIncomplete = false;
  await check('识别对话残留', async () => {
    const { state, ready, seen } = await observe(phrases.join('\n'));
    if (!ready) {
      positiveIncomplete = seen;
      return positiveIncomplete ? false : null;
    }
    detected = matches(state);
    return detected || (state.rows.length || state.empty ? false : null);
  }, '同一行里的两种对话用语都找到了。', () => positiveIncomplete
    ? '在试用时间内没能确认这次检查已更新结果。' : '没有准确标出两处对话用语。');
  await check('分行文字', async () => {
    if (!detected) return null;
    const { state, ready, seen } = await observe(phrases.map(s => s.replace(/[ ，]/, '\n')).join('\n'));
    falseHits = chatRows(state).length;
    if (!ready) {
      splitIncomplete = seen;
      return splitIncomplete ? false : null;
    }
    if (falseHits) return false;
    return !state.rows.length && state.empty ? true : null;
  }, '把两句分别拆到不同行后，没有误报。', () => splitIncomplete
    ? '在试用时间内没能确认分行检查已更新结果。'
    : '把“作为一个”和“AI 助手”等拆到两行后，应为 0 条，实际误报了 ' + falseHits + ' 条。');
  if (/占位符/.test(request) && /定位|选中/.test(request)) await check('查找占位符并定位原文', async () => {
    await run(sample);
    if (!await list.count()) return await noResults() ? false : null;
    if (await blanks.count() !== 1 || !/第\s*3\s*行/.test(await blanks.innerText())) return false;
    await blanks.getByRole('button').click();
    return field.evaluate((el, text) => el.value === text && el.value.slice(el.selectionStart, el.selectionEnd) === '【待补充】', sample);
  }, '点第 3 行的提示能选中“【待补充】”，原文保持不变。', '没能定位到第 3 行的占位符，或原文已改变。');
  if (/只看优先|优先复核/.test(request)) {
    await check('切换优先和全部', async () => {
      if (!await all.count() || !await button('只看优先').count()) return null;
      await run(sample);
      await all.click();
      const before = await list.count();
      if (!detected || before <= 2 || await findings.count() !== 1 || await blanks.count() !== 1) return null;
      await button('只看优先').click();
      const filtered = await list.count() === 2 && await findings.count() === 1 && await blanks.count() === 1;
      await all.click();
      return filtered && await list.count() === before;
    }, '只显示 2 条优先项，切回全部后恢复。', '筛选结果或切回全部后的条数不对。');
  }
  if (/优先复核总数|优先复核.{0,20}统计/.test(request)) {
    await check('优先项计数', async () => {
      const countsMatch = async (dialogue, placeholders) => {
        const text = await page.locator('body').innerText();
        const values = [/优先复核\s*[：:]\s*(\d+)/, /对话残留\s*[：:]\s*(\d+)/, /未填占位符\s*[：:]\s*(\d+)/]
          .map(pattern => pattern.exec(text)?.[1]);
        if (values.includes(undefined)) return null;
        const [total, chat, blank] = values.map(Number);
        return total === dialogue + placeholders && chat === dialogue && blank === placeholders;
      };
      await run(sample);
      if (!detected || await findings.count() !== 1 || await blanks.count() !== 1) return null;
      const initial = await countsMatch(1, 1);
      if (initial !== true) return initial;
      await run('我在使用 AI 助手。');
      return countsMatch(0, 0);
    }, '两类各 1 条，共 2 条。换成普通句子后，三处计数都归零。', '分类或总数不符，或换成普通句子后仍有旧数字。');
  }
  if (/TXT|Markdown|打开文件/i.test(request) || await button('打开文件').count() === 1) {
    await check('打开文本文件', async () => {
      if (!await button('打开文件').count()) return null;
      for (const ext of ['txt', 'md']) {
        await field.fill('待替换');
        const [picker] = await Promise.all([page.waitForEvent('filechooser'), button('打开文件').click()]);
        await picker.setFiles({ name: '试读.' + ext, mimeType: 'text/plain', buffer: Buffer.from(sample) });
        await page.waitForFunction(text => document.querySelector('textarea')?.value === text, sample);
        await start.click();
        if (await findings.count() !== 1 || await field.inputValue() !== sample) return false;
      }
      return true;
    }, '用临时生成的 TXT 和 Markdown 文件都能读入并检查。', '文件读入后，原文或检查结果不符。');
  }
  if (/清空/.test(request) || await button('清空').count() === 1) await check('清空正文和结果', async () => {
    await run(sample);
    if (!await list.count() || await button('清空').count() !== 1) return null;
    await button('清空').click();
    return await field.inputValue() === '' && !await list.count();
  }, '清空后文字和旧结果都消失了。', '清空后还有文字或旧结果。');
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { chromium } = await import('playwright-core');
  const browser = await chromium.launch({ headless: true, timeout: 12000,
    args: ['--disable-gpu', '--disable-background-networking'], ...(process.platform === 'win32' ? { channel: 'msedge' } : {}) });
  try {
    let input = '';
    process.stdin.setEncoding('utf8');
    for await (const chunk of process.stdin) input += chunk;
    const { html, request } = JSON.parse(input);
    process.stdout.write(JSON.stringify(await tryPage(browser, html, request)));
  } finally {
    await browser.close();
  }
}
