"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const { chromium } = require("../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8793";
  const output = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output");
  fs.mkdirSync(output, {recursive: true});
  assert.match(base,/^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({channel:"msedge",headless:true});
  const page = await browser.newPage({viewport:{width:1440,height:1000}});
  page.setDefaultTimeout(15000);
  const errors=[],passed=[];
  page.on("pageerror", e=>errors.push(e.message));
  page.on("response", async response=>{
    if(response.status()>=400 && response.url().startsWith(base+"/"))
      console.error("HTTP",response.status(),response.url(),await response.text().catch(()=>""));
  });
  page.on("console", m=>{if(m.type()==="error"&&/Content Security Policy/.test(m.text()))errors.push(m.text());});
  const check=name=>{passed.push(name);console.log("PASS",name);};
  const frame=()=>page.frameLocator("#workspace");
  const open=async(id,selector)=>{
    await page.goto(base+"/#plugin:"+id);
    await frame().locator(selector).first().waitFor();
  };
  const toast=text=>frame().locator(".toast").filter({hasText:text}).last().waitFor();
  try {
    await page.goto(base+"/#overview");
    await page.locator("#task-timeline .timeline-row").first().waitFor();
    assert.match(await page.locator("#task-timeline").innerText(),/米游社签到/);
    const timelineAt = Date.now()/1000;
    await page.route("**/api/timeline",route=>route.fulfill({json:{at:timelineAt,overdue:1,errors:[],items:[
      {key:"demo",title:"演示漏跑任务",planned_at:timelineAt-7200,state:"overdue",label:"逾期未运行"},
      {key:"retry",title:"演示重试任务",planned_at:timelineAt+1000,state:"retry",label:"等待重试"},
    ]}}));
    await page.waitForFunction(()=>document.querySelector("#task-timeline")?.textContent.includes("演示漏跑任务"));
    await page.locator(".toast").filter({hasText:"演示漏跑任务 已超过计划时间"}).waitFor();
    await page.waitForTimeout(5500);
    assert.equal(await page.locator(".toast").filter({hasText:"演示漏跑任务 已超过计划时间"}).count(),1);
    await page.unroute("**/api/timeline");
    check("timeline real optional providers, overdue feedback and no repeated toast");

    await open("genshin-notes","#settings");
    assert.equal(await frame().locator('[name="auto"]').isChecked(),false);
    assert.equal(await frame().locator('[name="email"]').isChecked(),false);
    await frame().getByRole("button",{name:"刷新",exact:true}).click();
    await toast("已提交便笺刷新");
    await frame().locator("#notes").filter({hasText:"180 / 200"}).waitFor();
    assert.match(await frame().locator("#notes").innerText(),/演示主号/);
    await frame().locator('[name="before_minutes"]').fill("45");
    await frame().getByRole("button",{name:"保存设置",exact:true}).click();
    await toast("设置已保存");
    await page.reload();
    await frame().locator('[name="before_minutes"]').waitFor();
    await page.waitForFunction(()=>document.querySelector("#workspace")?.contentDocument?.querySelector('[name="before_minutes"]')?.value==="45");
    check("resin manual read, default-off switches, progress and settings persistence");

    await open("feed-subscriptions","#add");
    await frame().locator("#add").click();
    await frame().locator('[name="name"]').fill("未保存");
    await frame().locator("#cancel").click();
    await frame().locator('#discard button[value="cancel"]').click();
    assert.equal(await frame().locator("#editor").getAttribute("open"),"");
    await frame().locator("#cancel").click();
    await frame().locator('#discard button[value="confirm"]').click();
    await frame().locator("#add").click();
    await frame().locator('[name="name"]').fill("原神资讯");
    await frame().locator('[name="url"]').fill("https://example.com/feed.xml");
    await frame().locator('[name="words"]').fill("原神\n公告");
    await frame().locator('#edit-form button[type="submit"]').click();
    await toast("订阅已保存");
    await frame().locator("#feeds article").filter({hasText:"原神资讯"}).waitFor();
    await frame().getByRole("button",{name:"同步",exact:true}).click();
    await toast("已提交同步");
    await frame().locator("#feeds").filter({hasText:"最近检查：20"}).waitFor();
    assert.match(await frame().locator("#entries").innerText(),/暂无匹配/);
    await frame().getByRole("button",{name:"同步",exact:true}).click();
    await frame().locator("#entries a").first().waitFor();
    assert.match(await frame().locator("#entries").innerText(),/原神公告 2/);
    await frame().getByRole("button",{name:"编辑",exact:true}).click();
    await frame().locator('[name="name"]').fill("修改后的订阅");
    await frame().locator('#edit-form button[type="submit"]').click();
    await toast("订阅已保存");
    await frame().locator("#feeds").filter({hasText:"修改后的订阅"}).waitFor();
    check("feed add/edit/dirty cancel, baseline, title filters, dedupe and sync feedback");

    await frame().locator("#import").click();
    await frame().locator('#import-form [name="format"]').selectOption("urls");
    await frame().locator('#import-form [name="urls"]').fill("https://example.org/second.xml\nhttps://example.org/second.xml");
    await frame().locator('#import-form button[type="submit"]').click();
    await toast("已导入 1 个，跳过 1 个重复地址");
    await frame().locator("#feeds article").filter({hasText:"example.org/second.xml"}).waitFor();
    await frame().locator("#export").click();
    const download = page.waitForEvent("download");
    await frame().locator('#export-form button[type="submit"]').click();
    assert.equal((await download).suggestedFilename(), "taskdock-feeds.opml");
    await frame().locator("#feeds article").filter({hasText:"example.org/second.xml"})
      .getByRole("button", {name:"删除", exact:true}).click();
    await frame().locator('#remove-dialog button[value="confirm"]').click();
    await frame().locator("#feeds article").filter({hasText:"example.org/second.xml"}).waitFor({state:"detached"});
    check("batch URL import deduplicates and downloads OPML");

    await open("webpage-monitor","#add");
    await frame().locator("#add").click();
    await frame().locator('[name="name"]').fill("公告区域差异");
    await frame().locator('[name="url"]').fill("https://example.com/news");
    await frame().locator('[name="mode"]').selectOption("css");
    await frame().locator('[name="selector"]').fill("#news");
    await frame().locator('[name="ignore"]').fill(".clock");
    await frame().locator('[name="save_text"]').check();
    await frame().locator('#edit-form button[type="submit"]').click();
    await toast("监控已保存");
    await frame().getByRole("button",{name:"编辑",exact:true}).click();
    assert.equal(await frame().locator('[name="ignore"]').inputValue(), ".clock");
    await frame().locator("#cancel-edit").click();
    await frame().getByRole("button",{name:"检查",exact:true}).click();
    await toast("检查完成");
    await frame().getByRole("button",{name:"检查",exact:true}).click();
    await frame().locator("#history").filter({hasText:"变更前："}).waitFor();
    assert.match(await frame().locator("#history").innerText(),/变更后：/);
    check("web region text snapshot and old/new difference after manual checks");

    for(const theme of ["light","dark"]) {
      await page.emulateMedia({colorScheme:theme});
      for(const width of [1440,760,390]) {
        await page.setViewportSize({width,height:1000});
        for(const [id,selector] of [["genshin-notes","#notes"],["feed-subscriptions","#feeds"],["webpage-monitor","#monitors"]]) {
          await open(id,selector);
          assert.equal(await frame().locator("html").evaluate(el=>el.scrollWidth<=innerWidth+1),true,id+" overflow");
          assert.equal(await page.locator("html").evaluate(el=>el.scrollWidth<=innerWidth+1),true,"shell overflow");
          await page.screenshot({path:path.join(output,`1235-${id}-${theme}-${width}.png`),fullPage:true});
        }
      }
    }
    check("18 layouts: light/dark at 1440, 760 and 390px, no horizontal overflow");
    await page.setViewportSize({width:1440,height:1000});
    await open("feed-subscriptions","#feeds article");
    await frame().getByRole("button",{name:"删除",exact:true}).click();
    await frame().locator('#remove-dialog button[value="confirm"]').click();
    await toast("订阅已删除");
    await frame().locator("#feeds article").waitFor({state:"detached"});
    assert.equal(await frame().locator("#feeds article").count(),0);
    check("feed delete confirmation, data removal and completion feedback");
    assert.deepEqual(errors,[]);
    fs.writeFileSync(path.join(output,"1235-result.json"),JSON.stringify({passed,errors},null,2));
  } catch(error) {
    await page.screenshot({path:path.join(output,"1235-failure.png"),fullPage:true});
    console.error("PAGE",await frame().locator("body").innerText().catch(()=>"unavailable"));
    throw error;
  } finally {await browser.close();}
}
main().catch(error=>{console.error(error);process.exitCode=1;});
