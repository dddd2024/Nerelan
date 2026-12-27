import { createServer } from "node:http";
import { test, expect } from "@playwright/test";
import { tryPage } from "../nerelan-offline-trial.mjs";
import { openPreview } from "../trusted-client.mjs";

test("opens the saved document in a separate offline window without the app connection", async ({ browser, page }) => {
  // navigator.onLine differs between Linux Chromium and desktop Edge. Check
  // real effects against a reachable local server, including top-level loads.
  let hits = 0;
  const server = createServer((req, res) => {
    if (req.url === "/check") hits++;
    res.writeHead(200, { "Access-Control-Allow-Origin": "*", "Content-Type": "text/plain" });
    res.end("control");
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("test server unavailable");
  const url = `http://127.0.0.1:${address.port}/check`;
  try {
    await page.goto(url);
    expect(hits).toBe(1);
    const preview = await openPreview(browser, '<!doctype html><html><body><button onclick="this.innerText=42">试用</button></body></html>', page.viewportSize());
    try {
      expect(preview.context()).not.toBe(page.context());
      expect(await preview.evaluate(() => [window.opener, window.origin])).toEqual([null, "null"]);
      await preview.getByRole("button", { name: "试用" }).click();
      await expect(preview.getByRole("button", { name: "42" })).toBeVisible();
      expect(await preview.evaluate(async target => {
        try { await fetch(target); return true; }
        catch { return false; }
      }, url)).toBe(false);
      await expect(preview.goto(url, { timeout: 5000 })).rejects.toThrow();
      expect(hits).toBe(1);
    } finally {
      await preview.context().close();
    }
  } finally {
    server.close();
  }
});

test("compares a requested result to the visible output and flags a page error", async ({ browser }) => {
  const request = '输入“abc”，点“转换”，应看到“ABC”。';
  const html = '<body><input><button onclick="document.querySelector(\'output\').textContent=document.querySelector(\'input\').value.toUpperCase()">转换</button><output></output></body>';
  const good = await tryPage(browser, html, request);
  expect(good.map((r: { state: string }) => r.state)).toEqual(["passed", "passed", "untested"]);
  const wrong = await tryPage(browser, html.replace("toUpperCase", "toLowerCase"), request);
  expect(wrong[1].state).toBe("failed");
  const absent = await tryPage(browser, "<body>页面可以打开</body>", request);
  expect(absent[1].state).toBe("untested");
  const broken = await tryPage(browser, "<body>故障<script>throw Error('broken page')</script></body>", request);
  expect(broken[0].state).toBe("failed");
});

test("uses working same-line controls before checking the newline boundary", async ({ browser }) => {
  const html = `<body><textarea></textarea><button>开始检查</button>
    <ol aria-label="检查结果"></ol><p role="status"></p>
    <script>document.querySelector('button').onclick=()=>{
      const lines=document.querySelector('textarea').value.split('\\n');
      const list=document.querySelector('ol');
      list.replaceChildren();
      for (const text of lines) {
        if (!/AI 助手|以下是/.test(text)) continue;
        const el=document.createElement('li');el.textContent='对话残留 '+text;list.append(el);
      }
      document.querySelector('p').textContent=list.children.length?'有结果':'未检出';
    }</script></body>`;
  const request = "按行检查对话残留";
  const run = async (doc: string) => (await tryPage(browser, doc, request)).find(
    (r: { name: string }) => r.name === "分行文字")?.state;
  expect(await run(html)).toBe("failed");
  expect(await run(html.replace("AI 助手|以下是", "作为一个 AI 助手|当然可以，以下是"))).toBe("passed");
  expect(await run(html.replace("AI 助手|以下是", "never"))).toBe("untested");
});

test("checks visible output and counts each requested example only once", async ({ browser }) => {
  const example = '输入“abc”，点“转换”，应看到“ABC”';
  const html = '<body><span hidden>ABC</span><input><button onclick="document.querySelector(\'output\').textContent=\'ABC\'">转换</button><output></output></body>';
  const rows = await tryPage(browser, html, example + "\n" + example);
  expect(rows.map((row: { state: string }) => row.state)).toEqual(["passed", "passed", "untested"]);
  const wrong = html.replace("='ABC'", "='BAD'");
  expect((await tryPage(browser, wrong, example))[1].state).toBe("failed");
  expect((await tryPage(browser, html.replace(" hidden", ""), example))[1].state).toBe("untested");
});

test("handles reversed results and counts without assuming a non-priority finding", async ({ browser }) => {
  const html = `<body><textarea></textarea><button>开始检查</button><button>全部</button><button>只看优先</button>
    <p id="totals"></p><ol aria-label="检查结果"></ol><p role="status"></p>
    <script>document.querySelector('button').onclick=()=>{
      const list=document.querySelector('ol');
      list.replaceChildren();
      let dialogue=0, blanks=0;
      for(const line of document.querySelector('textarea').value.split('\\n')) {
        const phrase=line.match(/作为一个 AI 助手|当然可以，以下是/);
        if(!phrase && !line.includes('待补充')) continue;
        if(phrase) dialogue++; else blanks++;
        const li=document.createElement('li');
        li.textContent=(phrase?'对话残留 ':'未填占位符 ')+line;list.prepend(li);
      }
      document.getElementById('totals').textContent='未填占位符：'+blanks+'，对话残留：'+dialogue+'，优先复核：'+(dialogue+blanks);
      document.querySelector('p[role=status]').textContent=list.children.length?'有结果':'未检出';
    }</script></body>`;
  const request = "检查对话残留、未填占位符，支持只看优先和优先复核总数。";
  const results = async (doc: string) => Object.fromEntries((await tryPage(browser, doc, request))
    .map((row: { name: string; state: string }) => [row.name, row.state]));
  expect(await results(html)).toMatchObject({ 识别对话残留: "passed", 分行文字: "passed",
    切换优先和全部: "untested", 优先项计数: "passed" });
  expect((await results(html.replace("dialogue+blanks", "99"))).优先项计数).toBe("failed");
});

function delayedTextReview({
  busy = false, splitOnly = false, transientEmpty = false, prefilled = false,
  alwaysEmpty = false, noOp = false, noSurface = false, earlyIdle = false, conflictingStatus = false,
} = {}) {
  const sayings = ["作为一个 AI 助手", "当然可以，以下是"];
  const items = prefilled ? sayings.map(s => "<li>对话残留 " + s + "</li>").join("") : "";
  const script = [
    "const sayings = " + JSON.stringify(sayings) + ";",
    "const list = document.querySelector('ol');",
    "const status = document.querySelector('p');",
    "let submitted = 0;",
    "document.querySelector('button').onclick = () => {",
    "  const input = document.querySelector('textarea').value;",
    "  const first = submitted++ === 0;",
    "  if (" + noOp + ") return;",
    "  if (" + busy + ") list.setAttribute('aria-busy', 'true');",
    "  if (" + transientEmpty + " && !first) {",
    "    list.replaceChildren(); status.textContent = '未检出';",
    "    if (" + earlyIdle + ") setTimeout(() => list.setAttribute('aria-busy', 'false'), 50);",
    "  }",
    "  const show = () => {",
    "    const matches = " + alwaysEmpty + " ? [] : " + transientEmpty +
      " && !first ? sayings : sayings.filter(s => input.split('\\n').some(line => line.includes(s)));",
    "    list.replaceChildren(...matches.map(s => {",
    "      const li = document.createElement('li'); li.textContent = '对话残留 ' + s; return li;",
    "    }));",
    "    status.textContent = matches.length && !" + conflictingStatus + " ? '有结果' : '未检出';",
    "    if (" + busy + ") list.setAttribute('aria-busy', 'false');",
    "  };",
    "  if (" + splitOnly + " && first) show(); else setTimeout(show, " + (earlyIdle ? 550 : 250) + ");",
    "};",
  ].join("\n");
  return "<body><textarea></textarea><button>开始检查</button>" +
    "<ol" + (noSurface ? "" : ' aria-label="检查结果"') + ">" + items + "</ol>" +
    "<p" + (noSurface ? "" : ' role="status"') + ">" + (prefilled ? "有结果" : "未检出") + "</p>" +
    "<script>" + script + "</script></body>";
}

test("waits for asynchronous same-line and split-line evidence", async ({ browser }) => {
  for (const options of [{ busy: true }, { splitOnly: true }, {}]) {
    const result = await tryPage(browser, delayedTextReview(options), "按行检查对话残留");
    expect(result.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(["passed", "passed"]);
  }
});

test("does not pass on a transient empty result, real empty result or stalled control", async ({ browser }) => {
  const run = (o: Parameters<typeof delayedTextReview>[0]) =>
    tryPage(browser, delayedTextReview(o), "按行检查对话残留");
  const wrong = await run({ splitOnly: true, transientEmpty: true });
  expect(wrong[1].state).toBe("passed");
  expect(wrong[2]).toMatchObject({ state: "failed", detail: expect.stringContaining("没能确认分行检查已更新") });
  const prematureIdle = await run({ busy: true, transientEmpty: true, earlyIdle: true });
  expect(prematureIdle[1].state).toBe("passed");
  expect(prematureIdle[2]).toMatchObject({ state: "failed", detail: expect.stringContaining("实际误报了 2 条") });
  const empty = await run({ busy: true, alwaysEmpty: true });
  expect(empty[1]).toMatchObject({ state: "failed", detail: "没有准确标出两处对话用语。" });
  const inconsistent = await run({ busy: true, conflictingStatus: true });
  expect(inconsistent[1].state).toBe("failed");
  expect(inconsistent[2].state).toBe("untested");
  const stalled = await run({ noOp: true });
  expect(stalled[1]).toMatchObject({ state: "failed", detail: expect.stringContaining("没能确认") });
  const unobservable = await run({ noOp: true, noSurface: true });
  expect(unobservable.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(["untested", "untested"]);
});

test("credits an identical visible result only after an observable completion", async ({ browser }) => {
  const run = (busy: boolean) =>
    tryPage(browser, delayedTextReview({ busy, prefilled: true }), "按行检查对话残留");
  const confirmed = await run(true);
  expect(confirmed.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(["passed", "passed"]);
  const unconfirmed = await run(false);
  expect(unconfirmed[1]).toMatchObject({ state: "failed", detail: expect.stringContaining("没能确认") });
  expect(unconfirmed[2].state).toBe("untested");
});

function preparingTextReview(stalled: boolean) {
  return `<body><textarea></textarea><button>开始检查</button>
    <ol aria-label="检查结果"></ol><p role="status"></p>
    <script>
      const field = document.querySelector('textarea');
      const button = document.querySelector('button');
      const list = document.querySelector('ol');
      field.oninput = () => {
        list.setAttribute('aria-busy', 'true');
        button.disabled = true;
        if (${stalled}) return;
        setTimeout(() => {
          list.setAttribute('aria-busy', 'false');
          button.disabled = false;
        }, 500);
      };
      button.onclick = () => {
        list.replaceChildren();
        for (const text of field.value.split('\\n')) {
          if (!/作为一个 AI 助手|当然可以，以下是/.test(text)) continue;
          const row = document.createElement('li');
          row.textContent = '对话残留 ' + text;
          list.append(row);
        }
        document.querySelector('p').textContent = list.children.length ? '有结果' : '未检出';
      };
    </script></body>`;
}

test("input preparation can settle before each synchronous check", async ({ browser }) => {
  const result = await tryPage(browser, preparingTextReview(false), "按行检查对话残留");
  expect(result.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(["passed", "passed"]);
});

test("input preparation that never enables the check stays untested", async ({ browser }) => {
  const result = await tryPage(browser, preparingTextReview(true), "按行检查对话残留");
  expect(result.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(["untested", "untested"]);
});

function statusOnlyPreparation(noOp: boolean) {
  return `<body><textarea></textarea><button>开始检查</button>
    <ol aria-label="检查结果"></ol><p role="status"></p>
    <script>
      const field = document.querySelector('textarea');
      const button = document.querySelector('button');
      const list = document.querySelector('ol');
      const message = document.querySelector('p');
      function render() {
        list.replaceChildren();
        for (const line of field.value.split('\\n')) {
          if (!/作为一个 AI 助手|当然可以，以下是/.test(line)) continue;
          const row = document.createElement('li');
          row.textContent = '对话残留 ' + line;
          list.append(row);
        }
        message.textContent = list.children.length ? '有结果' : '未检出';
      }
      field.oninput = () => {
        button.disabled = true;
        message.textContent = '正在处理';
        setTimeout(() => {
          if (${noOp}) render();
          else message.textContent = '准备就绪';
          button.disabled = false;
        }, 500);
      };
      button.onclick = () => { if (!${noOp}) render(); };
    </script></body>`;
}

test("status-only preparation cannot credit a no-op click", async ({ browser }) => {
  const result = await tryPage(browser, statusOnlyPreparation(true), "按行检查对话残留");
  expect(result[1]).toMatchObject({ state: "failed", detail: expect.stringContaining("没能确认") });
  expect(result[2].state).toBe("untested");
});

test("status-only preparation allows genuine post-click changes", async ({ browser }) => {
  const result = await tryPage(browser, statusOnlyPreparation(false), "按行检查对话残留");
  expect(result.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(["passed", "passed"]);
});

for (const initial of ["尚未开始", "尚未检查"]) {
  for (const noOp of [false, true]) {
    test(`initial status ${initial} with ${noOp ? "no-op" : "working"} Start`, async ({ browser }) => {
      const html = delayedTextReview({ noOp }).replace('role="status">未检出', 'role="status">' + initial);
      expect(html).toContain('role="status">' + initial);
      const result = await tryPage(browser, html, "按行检查对话残留");
      expect(result.slice(1, 3).map((r: { state: string }) => r.state)).toEqual(
        noOp ? ["failed", "untested"] : ["passed", "passed"],
      );
      if (noOp) expect(result[1].detail).toContain("没能确认");
    });
  }
}
