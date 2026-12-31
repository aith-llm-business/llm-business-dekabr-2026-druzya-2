const {chromium}=require(process.env.PLAYWRIGHT_MODULE||"playwright");
const assert=require("node:assert/strict");
const {spawn}=require("node:child_process");
const readline=require("node:readline");
const bridge=spawn(process.env.TEST_PYTHON||"python",["-B","-X","utf8","-m","mvp_tests.ui_wsgi_bridge"],{stdio:["pipe","pipe","inherit"]});
const lines=readline.createInterface({input:bridge.stdout,crlfDelay:Infinity})[Symbol.asyncIterator]();
let chain=Promise.resolve();
function wsgi(req){const work=chain.then(async()=>{bridge.stdin.write(JSON.stringify(req)+"\n");const next=await lines.next();assert.equal(next.done,false);const out=JSON.parse(next.value);if(out.error)throw Error(out.error);return out});chain=work.catch(()=>{});return work}
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true,args:["--disable-gpu","--no-sandbox"]});
 try{
 const page=await browser.newPage({viewport:{width:1280,height:940}});
 const errors=[];page.on("pageerror",e=>errors.push(e.message));
 // Only the isolated demo CRM. A suffix is deliberately added to verify display normalization.
 const requestLog=[];
 page.on("request",r=>{if(r.method()==="POST"&&r.url().includes("/api/"))requestLog.push(r.url().split("/api/")[1])});
 await page.route("**/*",async route=>{
   const r=route.request(), out=await wsgi({url:r.url(),method:r.method(),headers:await r.allHeaders(),body:(r.postDataBuffer()||Buffer.alloc(0)).toString("base64")});
   let body=Buffer.from(out.body,"base64");
   if(r.url().endsWith("/api/crm/deals")){const data=JSON.parse(body);for(const d of data.deals)d.name+=" (учебная)";body=Buffer.from(JSON.stringify(data))}
   delete out.headers["Content-Length"];delete out.headers["content-length"];
   await route.fulfill({status:out.status,headers:out.headers,body});
 });
 await page.goto("http://vektor.test/");
 await page.locator("#analyze").waitFor({state:"visible"});
 const text="Менеджер: Подтверждаю скидку 8%.\nМенеджер: Предоставим скидку 15%.\nМенеджер: Предоставим бесплатный пилот на 40 календарных дней.\nМенеджер: Направлю коммерческое предложение и описание тарифа до 12 января 2027.";
 await page.locator("#transcript").fill(text);
 await page.locator("#analyze").click();
 await page.locator("#review-screen").waitFor({state:"visible"});
 await page.locator("#confirm-all").click();
 for(const item of await page.locator("[data-item]").all()){
   if(await item.getAttribute("data-state")!=="pending")continue;
   const id=await item.getAttribute("data-item");
   await page.locator('[data-select="'+id+'"]').click();
   if(await item.getAttribute("data-conflict")==="true")await item.locator('[data-review-action="revise"]').click();
   else await item.locator('[data-review-action="clarify"]').click();
 }
 await page.locator("#to-draft").click();
 await page.locator("#draft-button").click();
 await page.locator("#tab-crm").click();
 await page.locator("#crm-deal").locator("option").nth(1).waitFor({state:"attached"});
 assert.equal(await page.locator("#crm-stream").count(),1);
 assert.equal(await page.locator("#crm-preview-box").count(),0);
 assert.equal(await page.locator("#crm-task-preview").count(),0);
 assert.equal(await page.locator("#crm-send").isDisabled(),true);
 assert.equal((await page.locator("#crm-deal").innerText()).includes("(учебная)"),false);
 const inputs=page.locator("#draft-task-plan input[type=date]");
 assert.equal(await inputs.count(),3);
 const taskId=await inputs.first().getAttribute("data-task-item");
 const email=await page.locator("#email-draft").inputValue();
 await inputs.first().fill("2027-01-15");
 await page.waitForFunction(()=>document.querySelector(".task-date-status")?.textContent.includes("Сроки сохранены."));
 assert.match(await page.locator("#crm-stream").textContent(),/2027-01-15/);
 assert.equal(await page.locator("#email-draft").inputValue(),email);
 await page.locator("#crm-deal").selectOption({index:1});
 await page.waitForFunction(()=>!document.querySelector("#crm-send").disabled);
 // Update date with selected deal; the preview must refresh without another duplicate surface.
 const versionFirst=requestLog.filter(x=>x==="crm/preview").length;
 await page.locator('[data-task-item="'+taskId+'"]').fill("2027-01-16");
 await page.waitForFunction(()=>document.querySelector(".task-date-status")?.textContent.includes("Сроки сохранены.")&&!document.querySelector("#crm-send").disabled);
 assert.ok(requestLog.filter(x=>x==="crm/preview").length>versionFirst);
 assert.match(await page.locator("#crm-stream").textContent(),/2027-01-16/);
 // Manual supplement is distinct; send disabled until persistent save.
 await page.locator(".stream-supplement summary").click();
 await page.locator("#crm-draft").fill("Уточнить бюджет после праздников.");
 assert.equal(await page.locator("#crm-send").isDisabled(),true);
 await page.locator("#save-draft").click();
 await page.waitForFunction(()=>!document.querySelector("#crm-send").disabled);
 // No actual send (even in demo); test the new-meeting path from drafts, preserving current data.
 await page.screenshot({path:process.env.SCREEN_DESKTOP,fullPage:true});
 await page.setViewportSize({width:390,height:844});
 await page.screenshot({path:process.env.SCREEN_MOBILE,fullPage:true});
 assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+2));
 await page.locator("#new-draft").click();
 await page.waitForFunction(()=>document.querySelector(".workspace").dataset.stage==="input");
 assert.equal(await page.locator("#transcript").inputValue(),"");
 assert.equal(await page.locator("#assistant-panel").isVisible(),false);
 await page.locator('[data-page="history"]').click();
 await page.locator("[data-open]").first().click();
 await page.locator("#tab-crm").click();
 assert.equal(await page.locator('[data-task-item="'+taskId+'"]').inputValue(),"2027-01-16");
 assert.equal(await page.locator("#crm-draft").inputValue(),"Уточнить бюджет после праздников.");
 assert.equal(await page.locator("#email-draft").inputValue(),email);
 // A second new meeting launched directly from verification, with partial decisions automatically saved.
 await page.locator("#new-draft").click();
 await page.locator("#transcript").fill("Менеджер: Подтверждаю скидку 8%.\nМенеджер: Предоставим скидку 15%.");
 await page.locator("#analyze").click();
 await page.locator("#confirm-all").click();
 await page.locator("#new-review").click();
 await page.waitForFunction(()=>document.querySelector(".workspace").dataset.stage==="input");
 assert.equal(await page.locator("#transcript").inputValue(),"");
 await page.locator('[data-page="history"]').click();
 await page.locator("[data-open]").first().click();
 await page.locator("#review-screen").waitFor({state:"visible"});
 assert.equal(await page.locator('[data-item="M01"]').getAttribute("data-state"),"confirm");
 assert.equal(requestLog.includes("crm/send"),false);
 assert.deepEqual(errors,[]);
 console.log("PASS: unified Stream/tasks, dates before/after deal, persisted draft and manual supplement, mobile width, new check from two screens, no CRM send, no JS errors.");
 }finally{await browser.close();bridge.stdin.end()}
})().catch(err=>{console.error(err);bridge.kill();process.exit(1)});
