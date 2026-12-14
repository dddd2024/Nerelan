import {test,expect,open,settle,disableMotion} from "./fixtures";
test("Evidence links lead to the reason and keyboard tabs lead back",async({appPage:p,isMobile})=>{
 test.setTimeout(90000);
 const requests:string[]=[];
 p.on("request",request=>{if(!["GET","HEAD","OPTIONS"].includes(request.method()))requests.push(request.method())});
 const tab=(suffix:string)=>p.locator("#"+(isMobile?"mobile-":"")+"tab-"+suffix);
 const story=p.locator(".work-thread");
 for(const [id,rows,state,category,proof,detail] of [
   ["codex-quota-blocked",4,"外部阻塞","执行器","rate_limit_exceeded","上游配额耗尽"],
   ["rework-required",3,"需要返工","审计","REJECTED","缺少来源"],
   ["frontend-v1",3,"运行中","本地检查","vitest","运行中"],
 ] as const){
   await open(p,"/tasks/task-"+id);await settle(p);await disableMotion(p);
   await expect(story.locator(".work-decision h2")).toHaveText(state);
   await expect(story).not.toContainText("上次独立审查已通过");
   await expect(story).not.toContainText("修改已完成");
   await expect(p.getByTestId("task-publication-action")).toHaveCount(0);
   const disclosure=story.locator(".work-log>button");
   await disclosure.press("Space");
   await expect(p.locator('[data-testid="timeline"] > li')).toHaveCount(rows);
   await disclosure.press("Enter");
   await story.getByRole("button",{name:"查看证据"}).press("Enter");
   const proofPane=p.getByTestId("evidence-panel");
   await expect(proofPane).toBeVisible();
   await expect(tab("evidence")).toBeFocused();
   const receipt=proofPane.getByRole("button",{name:new RegExp(category)});
   await expect(receipt).toBeVisible();
   await expect(receipt).toHaveAttribute("aria-expanded","false");
   if(id==="codex-quota-blocked"){
     await expect(proofPane).toContainText("1 失败");
   }
   await receipt.press("Enter");
   await expect(receipt).toHaveAttribute("aria-expanded","true");
   await expect(proofPane).toContainText(proof);
   await expect(proofPane).toContainText(detail);
   await tab("evidence").press("ArrowRight");
   await expect(p.getByTestId("permissions-panel")).toBeVisible();
   await expect(tab("authority")).toBeFocused();
   if(isMobile)await p.keyboard.press("Home");
   else {
      await p.keyboard.press("Escape");
      await expect(p.locator("#workspace-opener")).toBeFocused();
   }
   await expect(story).toBeVisible();
 }
 expect(requests).toEqual([]);
});
