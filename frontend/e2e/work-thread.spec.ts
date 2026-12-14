import {test,expect,open,settle,disableMotion} from "./fixtures";
test("Only read controls, disclosure and keyboard navigation on #114",async({appPage:p,isMobile})=>{
 test.setTimeout(90000);
 const requests: string[] = [];
 p.on("request",request=>{if(!["GET","HEAD","OPTIONS"].includes(request.method()))requests.push(request.method())});
 await open(p,"/tasks/task-pr114-provider-free");await settle(p);await disableMotion(p);
 const story = p.locator(".work-thread");
 const disclosure = story.locator(".work-log > button");
 const tab=(suffix:string)=>p.locator("#"+(isMobile?"mobile-":"")+"tab-"+suffix);
 const overflow=async()=>expect(await story.evaluate(el=>el.scrollWidth<=el.clientWidth&&document.body.scrollWidth<=window.innerWidth)).toBe(true);
 await expect(p.getByTestId("task-publication-action")).toHaveCount(0);
 await expect(disclosure).toHaveAttribute("aria-expanded","false");
 await expect(p.getByTestId("changes-panel")).not.toBeVisible();
 await expect(story).not.toContainText("上次独立审查已通过");
 await expect(story).not.toContainText("当前提交已通过");
 await disclosure.press("Enter");
 await expect(disclosure).toHaveAttribute("aria-expanded","true");
 await expect(p.locator('[data-testid="timeline"] > li')).toHaveCount(11);
 await p.getByTestId("activity-density-brief").press("Enter");
 await expect(p.locator('[data-testid="timeline"] > li')).toHaveCount(2);
 await disclosure.press("Enter");await disclosure.press("Enter");
 await expect(p.locator('[data-testid="timeline"] > li')).toHaveCount(11);
 await p.getByTestId("activity-density-detail").press("Enter");
 await expect(p.getByTestId("event-source-a8")).toHaveText("PUSHED · a8 · 2026-08-04T14:36:00Z");
 await p.getByRole("button",{name:/完整事件日志/}).press("Enter");
 await expect(p.getByRole("region",{name:/完整事件日志/}).locator("li")).toHaveCount(11);
 await disclosure.press("Enter");
 for(const idx of [0,1]){
  const entry=story.locator(".work-files details").nth(idx);
  await entry.locator("summary").press("Enter");
  await expect(entry.getByTestId("diff-viewer")).toBeVisible();await overflow();
  await entry.locator("summary").press("Enter");
  await expect(entry.getByTestId("diff-viewer")).not.toBeVisible();
 }
 await story.getByRole("button",{name:"查看证据"}).click();
 await expect(p.getByTestId("evidence-panel")).toBeVisible();
 await expect(tab("evidence")).toBeFocused();
 await p.getByTestId("evidence-panel").getByRole("button",{name:/审计/}).click();
 await expect(p.getByText("ACCEPTED a1b2c3d",{exact:true})).toBeVisible();
 await expect(p.getByTestId("evidence-panel")).toContainText("4 通过");
 await tab("evidence").press("End");
 await expect(tab("authority")).toBeFocused();
 await expect(p.getByTestId("permissions-panel")).toBeVisible();
 if(isMobile)await p.keyboard.press("Home");
 else{
    await p.keyboard.press("Escape");
    await expect(p.locator("#workspace-opener")).toBeFocused();
    await expect(p.getByTestId("permissions-panel")).not.toBeVisible();
    await p.locator("#workspace-opener").press("Enter");
    await expect(p.getByTestId("permissions-panel")).toBeVisible();
    await p.keyboard.press("Escape");
 }
 await story.getByRole("button",{name:"查看改动"}).press("Enter");
 await expect(tab("changes")).toBeFocused();
 await expect(p.getByTestId("changes-panel")).toBeVisible();
 await p.getByTestId(/^changes-file-/).first().click();
 await expect(p.getByTestId("changes-panel").getByTestId("diff-viewer")).toBeVisible();
 expect(requests).toEqual([]);
});
