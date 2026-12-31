"use strict";
const $ = id => document.getElementById(id);
const esc = x => String(x ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = (x,d=1) => typeof x === "number" && Number.isFinite(x) ? x.toLocaleString("ru-RU",{maximumFractionDigits:d}) : "—";
const fmtMoney = x => typeof x === "number" ? "$"+num(x,6) : "не определено";
const statusClass = s => ({"соответствует":"match","противоречит":"conflict","требует согласования":"approval","недостаточно данных":"unknown"}[s] || "");
const kinds = {commitment:"Договорённость",proposal:"Предложение",question:"Вопрос",organizational:"Организационный пункт"};
let config, report, knowledge=[], evalData, running=false, timer, countStarted=0, demoIndex=0;
let stage="input", account=null, saveBusy=false;
const initialGuide=$("empty").innerHTML;
function setStage(next,scroll=true){
 if(next!=="input"&&!report)return;
 if(next==="draft"&&$("to-draft")?.disabled)return;
 stage=next;
 document.querySelector(".workspace").dataset.stage=next;
 if(next==="input"){document.querySelector(".guide").scrollTop=0;if(report){$("empty").innerHTML=initialGuide;$("empty").hidden=false}}
 document.querySelectorAll("[data-stage].workflow-step").forEach(b=>{
   const active=b.dataset.stage===next;
   if(active)b.setAttribute("aria-current","step");else b.removeAttribute("aria-current");
   b.disabled=b.dataset.stage!=="input"&&(!report||(b.dataset.stage==="draft"&&$("to-draft")?.disabled));
 });
 if(typeof assistantSync==="function")assistantSync();
 if(scroll)document.querySelector(".page-heading").scrollIntoView({block:"start"});
}
document.querySelectorAll(".workflow-step").forEach(b=>b.addEventListener("click",()=>setStage(b.dataset.stage)));
async function api(url, body) {
  const opts = body === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json",...(account?.csrf?{"X-CSRF-Token":account.csrf}:{})},body:JSON.stringify(body)};
  const r=await fetch(url,opts); let d;
  try{d=await r.json()}catch{throw Error("Сервер вернул некорректный ответ.")}
  if(r.status===401&&url!=="/api/login"){location.reload();throw Error("Войдите снова.")}
  if(!r.ok) throw Error(d.error || "Ошибка запроса.");
  return d;
}
function setMessage(msg, error=false){$("input-message").textContent=msg;$("input-message").classList.toggle("error",error)}
function mode(){return document.querySelector("input[name=mode]:checked").value}
function defaultMode(){const preferred=config?.live_available&&config?.allow_custom_live?"live":"local";document.querySelector(`input[name=mode][value="${preferred}"]`).checked=true}
function updateInput(){const locked=running||!account?.subscribed;const t=$("transcript").value;$("char-count").textContent=t.length.toLocaleString("ru-RU")+" / 12 000";for(const id of ["transcript","file","clear","show-demo"])$(id).disabled=locked;document.querySelectorAll("input[name=mode]").forEach(x=>x.disabled=locked||(x.value==="live"&&!config?.live_available));$("analyze").disabled=locked||!config||!t.trim()||(mode()==="live"&&!config.live_available)}
function invalidateReport(){if(!report)return;report=null;activeDraftEditor=null;$("results").hidden=true;$("results").replaceChildren();$("empty").hidden=false;$("empty").innerHTML='<div class="empty-icon">✓</div><h2>Повторная проверка</h2><p>Текст или режим изменился. Запустите новый анализ.</p>';setStage("input",false);renderTrace()}
function loadExample(id){const e=config.examples.find(x=>x.id===id);if(e){invalidateReport();$("transcript").value=e.transcript;$("filename").textContent="Перетащите расшифровку сюда";updateInput();setMessage("Загружен пример: "+e.title)}}
function nav(page){for(const el of document.querySelectorAll(".page"))el.hidden=el.id!==page;for(const b of document.querySelectorAll(".nav")){b.classList.toggle("active",b.dataset.page===page);b.setAttribute("aria-pressed", String(b.dataset.page===page));if(b.dataset.page===page)$("breadcrumb").textContent=b.textContent.trim().replace(/^[▤▧◉↳]\s*/,"")}
  if(page==="history")loadHistory();
  if(page==="knowledge"&&!knowledge.length)loadKnowledge();
  if(page==="evaluation"&&!evalData)loadEvaluation();
  if(page==="trace")renderTrace();
  if(typeof assistantSync==="function")assistantSync();
}
document.querySelectorAll(".nav").forEach(b=>b.addEventListener("click",()=>nav(b.dataset.page)));
$("transcript").addEventListener("input",()=>{invalidateReport();$("filename").textContent="Перетащите расшифровку сюда";updateInput()});
document.querySelectorAll("input[name=mode]").forEach(x=>x.addEventListener("change",()=>{invalidateReport();updateInput()}));
$("clear").addEventListener("click",()=>{invalidateReport();$("transcript").value="";$("filename").textContent="Перетащите расшифровку сюда";updateInput();setMessage("")});
$("analyze").addEventListener("click",async()=>{
  if(!account?.subscribed)return;
  running=true;report=null;setStage("input",false);updateInput();$("results").hidden=true;$("empty").hidden=false;$("empty").innerHTML='<div class="spinner"></div><h2>Анализ встречи</h2><p>Извлечение, поиск и проверка. В режиме LLM возможна более длительная обработка.</p>';
  countStarted=Date.now();const tick=()=>setMessage("Выполняется проверка · "+Math.floor((Date.now()-countStarted)/1000)+" с");tick();timer=setInterval(tick,1000);
  try{report=await api("/api/analyze",{text:$("transcript").value,mode:mode(),synthetic:true});renderResults();setStage("review");setMessage("Проверка завершена · "+num(report.duration_ms/1000,2)+" с"+(report.complete?"":" · есть ошибки"),!report.complete);renderTrace()}
  catch(err){$("empty").innerHTML='<div class="empty-icon">!</div><h2>Проверка не выполнена</h2><p>'+esc(err.message)+'</p>';setMessage(err.message,true)}
  finally{clearInterval(timer);running=false;updateInput();updateDraftButton()}
});
const metric=(label,value,cls="")=>'<div class="metric '+cls+'"><b>'+esc(value)+'</b><small>'+esc(label)+'</small></div>';
let draftBusy=false, draftRevision=0, draftHistory=[], activeItem=null, reviewFilter="all";
let reviewSnapshot="", activeDraftEditor=null, startingNew=false;
const reviewCards=()=>Array.from(document.querySelectorAll("#results [data-item]"));
const stateNames={pending:"Ожидает решения",confirm:"Подтверждено",override:"Подтверждено вручную",clarify:"На уточнении",revise:"К корректировке",reject:"Вне письма"};
const reasonChoices=["Ошибка автоматической проверки","Дополнительное документальное основание","Утверждённое уполномоченным лицом исключение"];
const cardState=c=>c.querySelector(".decision").value;
function renderResults(){
 const r=report, items=r.items, n=s=>items.filter(x=>x.status===s).length;
 draftRevision++;draftHistory=[];activeDraftEditor=null;
 const warnings=r.warnings.map(w=>'<div class="alert '+(!r.complete?"error":"")+'">'+esc(w)+'</div>').join("");
 const canUseLLM=Boolean(config?.live_available && r.draft_llm_allowed);
 const safe=x=>(r.extraction_complete??r.complete)&&x.confirmable;
 const technical=items.filter(x=>x.processing_state==="failed");
 const contextual=items.filter(x=>x.verification==="request_context");
 const standard=items.filter(safe), risky=items.filter(x=>!safe(x)&&x.verification!=="request_context"&&x.processing_state!=="failed");
 const reviewTotal=standard.length+risky.length;
 const severity=x=>({"противоречит":0,"требует согласования":1,"недостаточно данных":2}[x.status]??3);
 const ordered=[...risky.sort((a,b)=>severity(a)-severity(b)),...standard,...technical,...contextual];
 activeItem=ordered[0]?.id??null;reviewFilter="all";
 $("results").innerHTML=`<div id="review-screen"><div class="review-header panel"><div class="result-header"><div><h2>Верификация встречи</h2><p class="meta">Ответственный за встречу: <strong>${esc(r.meeting_manager||"Менеджер встречи")}</strong></p><p class="meta">${reviewTotal} на проверке${contextual.length?` · ${contextual.length} дополнительных`:""}${technical.length?` · ${technical.length} без завершённой автопроверки`:""} · ${r.mode==="live"?"LLM + RAG":"локальный режим"} · ${num(r.duration_ms/1000,2)} с</p></div><button class="secondary" id="show-input">Расшифровка</button></div><div class="metrics status-metrics">${metric("Соответствует",n("соответствует"),"good")}${metric("Противоречит",n("противоречит"),n("противоречит")?"bad":"")}${metric("Требует согласования",n("требует согласования"),n("требует согласования")?"warn":"")}${metric("Недостаточно данных",n("недостаточно данных"))}${metric("Организационные",items.filter(x=>x.kind==="organizational").length)}</div>${warnings}</div><div class="review-progress sticky-progress"><div><strong id="review-count"></strong><span id="review-remaining"></span></div><progress id="review-progress" max="${Math.max(reviewTotal,1)}" value="0" aria-label="Прогресс ручной проверки"></progress></div>
 <div class="review-layout"><aside class="panel queue-panel"><div class="queue-heading"><h2>Пункты встречи</h2><b class="count-pill">${items.length}</b></div><div class="queue-controls"><label class="sr-only" for="review-filter">Фильтр пунктов</label><select id="review-filter"><option value="all">Все пункты</option><option value="pending">Ожидают решения</option><option value="risk">Требуют внимания</option><option value="done">Рассмотренные</option><option value="context">Дополнительные запросы</option></select><button type="button" class="review-bulk" id="confirm-all" hidden></button><p class="review-note" id="bulk-hint" hidden>Только безопасные пункты</p></div><div id="review-queue" class="review-queue" aria-label="Список пунктов"></div></aside><div class="detail-pane" id="detail-pane">${ordered.map(x=>itemCard(x,safe(x))).join("")}<div class="panel detail-empty" id="detail-empty" hidden><h3>Нет пунктов в этой категории</h3><p>Выберите другой фильтр.</p></div></div></div>
 <div class="review-footer panel"><div><strong id="review-summary"></strong><p id="review-hint" class="meta"></p></div><div class="review-actions"><button class="secondary" id="save-review" type="button">Сохранить проверку</button><button class="primary" id="to-draft" disabled>Перейти к черновикам <span>→</span></button></div><p class="meta" id="save-review-message" role="status"></p></div><div class="next-meeting-footer"><button class="secondary" id="new-review" type="button">+ Новая проверка</button><p class="meta new-meeting-message" role="status"></p></div></div>
 <div id="draft-screen" class="draft-screen"><div class="panel draft-intro"><div class="result-header"><div><h2>Итоги для клиента</h2><p class="meta">Проверьте письмо, протокол и задачи; синхронизация CRM выполняется одним пакетом.</p></div><button class="secondary" id="back-review">← К проверке</button></div><div id="draft-scope" class="draft-scope" role="status"></div><div id="draft-risk-summary"></div><div class="draft-generate">${canUseLLM?`<label class="email-mode"><input id="email-llm" type="checkbox" ${r.mode==="live"?"checked":""}><span><b>Оформить с помощью LLM</b><small>Один запрос. Только проверенные факты.</small></span></label>`:`<p class="meta">Письмо по шаблону · без API</p>`}<button class="primary" id="draft-button" disabled>Сформировать черновики</button></div><div id="draft-message" class="message" role="status"></div></div><div id="draft-output"></div><div class="next-meeting-footer"><button class="secondary" id="new-draft" type="button">+ Новая проверка</button><p class="meta new-meeting-message" role="status"></p></div></div>`;
 $("empty").hidden=true;$("results").hidden=false;
 for(const c of reviewCards()){
   const amended=r.items.find(x=>x.id===c.dataset.item)?.amendment;
   if(amended){
     const block=document.createElement('div');block.className='source-quote amendment-box';
     block.innerHTML=`<span class="meta">Уточнение менеджера · ${esc(amended.material_title)}</span><p class="quote">${esc(amended.condition)}</p><details><summary>Фрагмент материала и исходный вердикт</summary><blockquote>${esc(amended.excerpt)}</blockquote><p class="meta">До уточнения: ${esc(amended.original.status||'организационный пункт')}</p></details><button type="button" class="text-button" data-amend-revert="${esc(c.dataset.item)}">Отменить уточнение</button>`;
     c.querySelector('.source-quote').after(block);
   }
   const dependencies=r.items.find(x=>x.id===c.dataset.item)?.related_amendments||[];
   if(dependencies.length){
     const block=document.createElement('div');block.className='next-step';
     block.innerHTML=`<b>Связанное условие изменилось</b>${dependencies.map(d=>`<p>${esc(d.item_id+' · '+d.condition)} <small>(${esc(d.material_title)})</small></p>`).join('')}<p>Проверьте, актуальна ли эта реплика. Можно уточнить её по материалу, исключить или принять обоснованное решение вручную.</p>`;
     c.querySelector('.source-quote').after(block);
   }
   c.querySelectorAll("[data-review-action]").forEach(b=>b.addEventListener("click",()=>handleReviewAction(c,b.dataset.reviewAction)));
   c.querySelectorAll("[data-reason]").forEach(b=>b.addEventListener("click",()=>setDecision(c,"override",b.dataset.reason)));
   const custom=c.querySelector(".custom-reason");
   if(custom){custom.addEventListener("input",()=>{c.querySelector(".save-reason").disabled=custom.value.trim().length<10});c.querySelector(".save-reason").addEventListener("click",()=>{if(custom.value.trim().length>=10)setDecision(c,"override",custom.value.trim())})}
   c.querySelectorAll(".review-field").forEach(e=>e.addEventListener("input",()=>{invalidateDraft();updateDraftButton()}));
   c.querySelector(".include-task")?.addEventListener("change",()=>{updateReview(c);invalidateDraft();updateDraftButton()});
   updateReview(c);
 }
 $("confirm-all").addEventListener("click",()=>{for(const c of bulkEligible())setDecision(c,"confirm",null,false);invalidateDraft();updateDraftButton();advanceReview()});
 $("review-filter").addEventListener("change",e=>{reviewFilter=e.target.value;renderQueue()});
 $("show-input").addEventListener("click",()=>setStage("input"));
 $("to-draft").addEventListener("click",()=>setStage("draft"));
 $("back-review").addEventListener("click",()=>setStage("review"));
 $("email-llm")?.addEventListener("change",()=>{invalidateDraft();updateDraftButton()});
 $("draft-button").addEventListener("click",makeDraft);
 $("save-review").addEventListener("click",saveReview);
 for(const id of ["new-review","new-draft"])$(id).addEventListener("click",newMeeting);
 reviewSnapshot=JSON.stringify(collectDecisions());
 updateDraftButton();renderQueue();
}
function itemCard(x,safe){
 const evidence=x.evidence.map(e=>'<div class="evidence"><button type="button" class="text-button source-link" data-assistant-rule="'+esc(e.id)+'">'+esc(e.id)+' · '+esc(e.title||e.document||"")+'</button><p>'+esc(e.quote||e.text||"")+'</p><small>'+esc(e.source||"")+'</small></div>').join("");
 const selected=x.retrieval.selected.map(e=>esc(e.id)).join(", ")||"нет";
 const failed=x.processing_state==="failed";
 const manual=["commitment","organizational"].includes(x.kind)&&!safe;
 const approval=manual&&x.status==="требует согласования";
 const conflict=x.status==="противоречит";
 const request=x.verification==="request_context";
 const detail=[(["question","proposal"].includes(x.kind)&&x.speaker)?`Инициатор: ${esc(x.speaker)}`:"",(x.owner?`Исполнитель в реплике: ${esc(x.owner)}`:""),x.due?`Срок: ${esc(x.due)}`:""].filter(Boolean).join(" · ");
 const related=x.related_item_id?`<p class="meta">Связан с пунктом ${esc(x.related_item_id)}</p>`:x.context_item_ids?.length?`<p class="meta">Связанные запросы: ${x.context_item_ids.map(esc).join(", ")}</p>`:"";
 const discussion=x.discussion_context?.length?`<details class="source-details"><summary>Контекст обсуждения (${x.discussion_context.length})</summary>${x.discussion_context.map(c=>`<div class="evidence"><span class="meta">${esc(c.speaker||"Участник")} · строка ${esc(c.line)} · ${esc(c.utterance_id)}</span><p>«${esc(c.quote)}»</p></div>`).join("")}<p class="meta">Эти запросы связаны с итоговой репликой и не являются отдельными подтверждёнными условиями.</p></details>`:"";
 return `<article class="panel item" data-item="${esc(x.id)}" data-safe="${safe}" data-technical="${failed}" data-context="${request}" data-conflict="${conflict}" hidden><div class="item-top"><span class="item-id">${esc(x.id)} · ${esc(request?"Запрос клиента":kinds[x.kind]||x.kind)}</span><span class="badge ${statusClass(x.status)}">${esc(failed?"Автопроверка не завершена":x.status||(request?"Контекст":"Организационная задача"))}</span></div><div class="source-quote"><span class="meta">Исходная реплика · ${esc(x.speaker||"говорящий не указан")} · строка ${esc(x.line)}</span><p class="quote">«${esc(x.quote)}»</p></div><p class="meta source-meta">${detail}</p>${related}${discussion}<div class="verdict-detail"><h3>Результат проверки</h3><p class="explanation">${esc(x.explanation)}</p>${safe?"":`<div class="next-step ${conflict?"risk-step":""}"><b>Рекомендуемое действие</b><p>${esc(x.next_step)}</p></div>`}</div><details class="source-details" ${!safe&&x.evidence.length?"open":""}><summary>Основания и источники (${x.evidence.length})</summary>${evidence||(request?'<p class="meta">Нормативная проверка не требовалась.</p>':'<p class="meta">Подтверждённых оснований нет.</p>')}<p class="meta">Реплика ${esc(x.utterance_id)} · отобранные правила: ${selected}</p></details>
 <div class="review-main"><input class="decision" type="hidden" value="pending"><input class="override-reason" type="hidden" value=""><div class="decision-summary"><span class="review-status" aria-live="polite">Ожидает решения</span><button type="button" class="text-button change-decision" data-review-action="pending" hidden>Изменить решение</button></div><p class="chosen-reason meta" hidden></p>
 <div class="action-choices">${conflict?'<button type="button" class="decision-action decision-revise" data-review-action="revise">В письмо: скорректировать</button>':safe?'<button type="button" class="decision-action decision-confirm" data-review-action="confirm">Подтвердить</button>':approval?'<button type="button" class="decision-action decision-approval" data-review-action="approved">Согласование получено</button>':""}<button type="button" class="decision-action" data-review-action="clarify">На уточнение</button><button type="button" class="decision-action decision-reject" data-review-action="reject">Не включать</button>${manual?'<button type="button" class="text-button manual-link" data-review-action="manual">Подтвердить вручную с основанием</button>':""}</div>${conflict?'<p class="review-note">При корректировке письмо покажет ограничение и предложит допустимый вариант, не обещая исходное условие. Если не включить его в письмо, риск останется в CRM.</p>':""}
 ${manual?`<div class="override-box manual-reasons" hidden><strong>Почему подтверждаете вручную?</strong><p class="meta">Это ваше решение. Вердикт системы останется неизменным.</p>${reasonChoices.map(reason=>`<button type="button" class="reason-choice" data-reason="${esc(reason)}">${esc(reason)}</button>`).join("")}<label>Другое основание<textarea class="custom-reason" maxlength="500" placeholder="Не менее 10 символов"></textarea></label><div class="review-actions"><button type="button" class="secondary save-reason" disabled>Подтвердить вручную</button><button type="button" class="text-button" data-review-action="cancel-manual">Отмена</button></div></div>`:""}</div>
 ${x.task_options?.length?`<div class="task-suggestion" hidden><div class="task-suggestion-head"><strong>Связанная задача CRM</strong><span class="task-kind"></span></div><label class="task-choice"><input class="include-task" type="checkbox" checked><span class="task-title"></span></label><p class="meta task-context"></p><input class="task-due" type="hidden" value=""></div>`:""}
 <details class="review-details"><summary>Срок договорённости и заметка</summary><div class="review-grid"><input class="owner" type="hidden" value="${esc(x.owner||"")}"><label>Срок договорённости<input class="review-field due" type="text" maxlength="100" value="${esc(x.due||"")}" placeholder="Не указан"></label><label class="wide">Внутренняя заметка<textarea class="review-field note" maxlength="500" placeholder="Например, ссылка на согласование. Не попадёт в письмо."></textarea></label></div><p class="review-note">Ответственный за все задачи — менеджер встречи. Срок договорённости сохраняется в итогах. Срок выполнения задачи можно назначить в черновиках, на вкладке «Запись CRM». Чтобы уточнить условие по письму или документу, откройте материалы встречи.</p></details></article>`;
}
function handleReviewAction(card,action){
 if(action==="manual"||action==="cancel-manual") {card.querySelector(".manual-reasons").hidden=action!=="manual";return}
 if(action==="approved"){setDecision(card,"override","Менеджер подтвердил получение необходимого согласования");return}
 setDecision(card,action);
}
function setDecision(card,state,reason=null,refresh=true){
 card.querySelector(".decision").value=state;
 card.querySelector(".override-reason").value=reason||"";
 const panel=card.querySelector(".manual-reasons");if(panel)panel.hidden=true;
 updateReview(card);
 if(refresh){invalidateDraft();updateDraftButton();if(state==="pending")renderQueue();else advanceReview()}
}
const taskKinds={execution:"Исполнение",approval:"Согласование",correction:"Корректировка",clarification:"Уточнение"};
function taskForCard(card, provisional=false){
 const x=report?.items.find(i=>i.id===card.dataset.item), state=cardState(card), options=x?.task_options||[];
 if(state==="pending"&&provisional)return options.find(o=>x.status&&x.status!=="соответствует"&&o.states.includes("clarify"))||options[0];
 return options.find(o=>o.states.includes(state));
}
function updateReview(card){
 const state=cardState(card), summary=card.querySelector(".review-status"), selected=state!=="pending";
 card.dataset.state=state;summary.textContent=state==="pending"&&card.dataset.technical==="true"?"Не включён как подтверждённый":state==="pending"&&card.dataset.context==="true"?"Не включён в черновик":stateNames[state];summary.className="review-status state-"+state;
 card.querySelector(".change-decision").hidden=!selected;card.querySelector(".action-choices").hidden=selected;
 const note=card.querySelector(".chosen-reason");note.hidden=state!=="override";note.textContent=state==="override"?"Основание: "+card.querySelector(".override-reason").value:"";
 const task=taskForCard(card,true), container=card.querySelector(".task-suggestion");
 if(container){
   container.hidden=!task;
   const check=container.querySelector(".include-task");
   check.disabled=!task||!account?.subscribed;
   if(task){
     container.querySelector(".task-title").textContent=task.title;
     container.querySelector(".task-kind").textContent=taskKinds[task.kind];
     container.querySelector(".task-context").textContent=state==="pending"?"Будет включена при соответствующем решении.":task.action+" Можно исключить только задачу, не меняя решение.";
   }
 }
}
function bulkEligible(){return reviewCards().filter(c=>c.dataset.safe==="true"&&cardState(c)==="pending")}
function queueCards(){
 return reviewCards().filter(c=>reviewFilter==="all"||
   (reviewFilter==="pending"&&cardState(c)==="pending"&&c.dataset.context!=="true"&&c.dataset.technical!=="true")||
   (reviewFilter==="risk"&&c.dataset.safe!=="true"&&c.dataset.context!=="true")||
   (reviewFilter==="done"&&cardState(c)!=="pending")||
   (reviewFilter==="context"&&c.dataset.context==="true"));
}
function renderQueue(){
 const list=$("review-queue");if(!list||!report)return;
 const visible=queueCards();
 if(!visible.some(c=>c.dataset.item===activeItem))activeItem=visible[0]?.dataset.item??null;
 for(const c of reviewCards())c.hidden=c.dataset.item!==activeItem;
 $("detail-empty").hidden=Boolean(activeItem);
 list.innerHTML=visible.map(c=>{
   const x=report.items.find(i=>i.id===c.dataset.item), s=cardState(c), contextual=c.dataset.context==="true";
   const tag=c.dataset.technical==="true"?"Не проверен":x.status||(contextual?"Контекст":"Организационный пункт");
   return `<button type="button" class="queue-row${s!=="pending"?" reviewed":""}${c.dataset.item===activeItem?" selected":""}" data-select="${esc(x.id)}" aria-pressed="${c.dataset.item===activeItem}"><span class="queue-row-top"><span class="queue-kind">${esc(x.id)} · ${esc(contextual?"Запрос":kinds[x.kind]||x.kind)}</span><span class="queue-state ${s}">${esc(s==="pending"?(contextual?"Дополнительно":c.dataset.technical==="true"?"Не проверен":"Ожидает"):stateNames[s])}</span></span><span class="queue-quote">${esc(x.amendment?.condition||x.quote)}</span><span class="badge ${statusClass(x.status)}">${esc(tag)}</span></button>`;
 }).join("")||'<p class="meta queue-empty">Нет пунктов</p>';
 list.querySelectorAll("[data-select]").forEach(b=>b.addEventListener("click",()=>{activeItem=b.dataset.select;renderQueue();$("detail-pane").scrollIntoView({block:"nearest"})}));
}
function advanceReview(){
 const candidates=queueCards().filter(c=>c.dataset.context!=="true"&&c.dataset.technical!=="true"&&cardState(c)==="pending");
 const all=reviewCards(), current=all.findIndex(c=>c.dataset.item===activeItem);
 const next=candidates.find(c=>all.indexOf(c)>current)||candidates[0];
 if(next)activeItem=next.dataset.item;
 renderQueue();
}
function invalidateDraft(){draftRevision++;activeDraftEditor=null;const e=$("draft-output");if(e&&e.innerHTML){e.replaceChildren();$("draft-message").textContent="Решения изменились. Сформируйте черновики заново."}else if(draftBusy&&$("draft-message"))$("draft-message").textContent="Решения изменились. Ответ предыдущего запроса не будет использован."}
function updateDraftButton(){
 const b=$("draft-button");if(!b||!report)return;const cards=reviewCards(), n=s=>cards.filter(c=>cardState(c)===s).length;
 const required=cards.filter(c=>c.dataset.context!=="true"&&c.dataset.technical!=="true"), pending=required.filter(c=>cardState(c)==="pending").length;
 const contextPending=cards.filter(c=>(c.dataset.context==="true"||c.dataset.technical==="true")&&cardState(c)==="pending").length;
 const confirmed=n("confirm")+n("override"), clarify=n("clarify"), revise=n("revise"), rejected=n("reject"), safe=bulkEligible().length;
 const taskCount=cards.filter(c=>taskForCard(c)&&c.querySelector(".include-task")?.checked).length;
 const conflicts=cards.filter(c=>c.dataset.conflict==="true"), conflictPending=conflicts.filter(c=>cardState(c)==="pending").length;
 $("review-count").textContent=`Проверено ${required.length-pending} из ${required.length}`;$("review-remaining").textContent=pending?`Осталось ${pending}`:"Все основные пункты рассмотрены";$("review-progress").value=required.length-pending;
 $("confirm-all").hidden=safe===0;$("confirm-all").textContent=`Подтвердить готовые (${safe})`;$("bulk-hint").hidden=safe===0;
 $("review-summary").textContent=`Подтверждено: ${confirmed} · корректировки: ${revise} · уточнения: ${clarify} · предложения задач CRM: ${taskCount}`;
 $("review-hint").textContent=conflictPending?`Рассмотрите противоречия (${conflictPending}), прежде чем перейти к письму.`:pending?`Ещё ${pending} ожидают решения и не попадут в письмо.`:"Основные пункты рассмотрены. Можно готовить письмо.";
 $("draft-scope").innerHTML=`<div class="scope-stat"><b>${confirmed}</b><span>Подтверждено</span></div><div class="scope-stat risk"><b>${revise}</b><span>Корректировки</span></div><div class="scope-stat warn"><b>${clarify}</b><span>На уточнении</span></div><div class="scope-stat"><b>${pending+contextPending+rejected}</b><span>Не включено</span></div>`;
 $("draft-scope").insertAdjacentHTML("beforeend",`<div class="scope-stat task-stat"><b>${taskCount}</b><span>Предложения задач</span></div>`);
 $("draft-risk-summary").innerHTML=conflicts.length?`<div class="risk-summary"><strong>Противоречия остаются в отчёте</strong>${conflicts.map(c=>{const x=report.items.find(i=>i.id===c.dataset.item);return `<div><span>${esc(x.quote)}</span><span class="badge ${cardState(c)==="revise"?"conflict":""}">${esc(stateNames[cardState(c)])}</span></div>`}).join("")}<p>В письме корректировки обозначены отдельно; не включённые риски сохранены во внутренней записи.</p></div>`:"";
 const blocked=Boolean(conflictPending||confirmed+clarify+revise===0);
 $("to-draft").disabled=blocked;b.disabled=draftBusy||saveBusy||blocked||!account?.subscribed;
 $("save-review").disabled=saveBusy||draftBusy||!account?.subscribed;
 for(const id of ["new-review","new-draft"])if($(id))$(id).disabled=startingNew||running||saveBusy||draftBusy||crmIsWriting();
 document.querySelector('.workflow-step[data-stage="draft"]').disabled=blocked;
}
function collectDecisions(){return reviewCards().map(card=>({id:card.dataset.item,decision:cardState(card),owner:card.querySelector(".owner").value,due:card.querySelector(".due").value,note:card.querySelector(".note").value,override_reason:cardState(card)==="override"?card.querySelector(".override-reason").value:null,include_task:card.querySelector(".include-task")?.checked??true,task_due:card.querySelector(".task-due")?.value||null}))}
async function saveReview(){
 if(!report||saveBusy||draftBusy||crmIsWriting()||!account?.subscribed)return false;
 const current=report, message=$("save-review-message"), decisions=collectDecisions();
 saveBusy=true;updateDraftButton();
 try{const d=await api("/api/review/save",{review_token:current.review_token,version:current.version,decisions});
 if(report!==current)return false;current.version=d.version;reviewSnapshot=JSON.stringify(decisions);message.textContent="Решения сохранены в истории.";return true}
 catch(e){message.textContent=e.message;return false}finally{saveBusy=false;updateDraftButton()}
}
async function newMeeting(){
 if(startingNew||running||draftBusy||saveBusy||crmIsWriting())return;
 const msg=$(stage==="draft"?"new-draft":"new-review")?.parentElement.querySelector(".new-meeting-message");
 const say=(text,error=false)=>{if(msg){msg.textContent=text;msg.classList.toggle("error",error)}};
 if(typeof assistantBusy!=="undefined"&&assistantBusy){say("Дождитесь завершения ответа или загрузки материала.",true);return}
 startingNew=true;updateDraftButton();
 try{
   const current=report;say("Сохраняю текущую проверку…");
   if(activeDraftEditor?.alive()&&hasUnsavedTaskDates()&&!await activeDraftEditor.saveDates()){say("Не удалось сохранить сроки. Проверьте их в записи CRM.",true);return}
   if(activeDraftEditor?.alive()&&activeDraftEditor.dirty()&&!await activeDraftEditor.save()){say("Не удалось сохранить правки черновика. Проверьте сообщение об ошибке.",true);return}
   if(account?.subscribed&&reviewSnapshot!==JSON.stringify(collectDecisions())&&!await saveReview()){say("Не удалось сохранить решения. Повторите сохранение.",true);return}
   if(report!==current||reviewSnapshot!==JSON.stringify(collectDecisions())||activeDraftEditor?.alive()&&activeDraftEditor.dirty()){say("Есть новые несохранённые изменения. Повторите переход.",true);return}
   report=null;activeDraftEditor=null;draftRevision++;draftHistory=[];activeItem=null;reviewFilter="all";reviewSnapshot="";
   if(typeof closeAssistant==="function")closeAssistant();
   $("results").replaceChildren();$("results").hidden=true;$("empty").innerHTML=initialGuide;$("empty").hidden=false;
   $("transcript").value="";$("file").value="";$("filename").textContent="Перетащите расшифровку сюда";$("show-demo").textContent="Загрузить пример";
   defaultMode();nav("meeting");setStage("input");updateInput();setMessage("Предыдущая проверка сохранена в истории.");renderTrace();$("transcript").focus({preventScroll:true});
 }finally{startingNew=false;updateDraftButton()}
}
async function makeDraft(){
 if(draftBusy||saveBusy||!report||!account?.subscribed)return;
 const current=report,rev=draftRevision,msg=$("draft-message"),target=$("draft-output");draftBusy=true;updateDraftButton();msg.textContent="Подготавливаю черновики…";target.replaceChildren();
 const decisions=collectDecisions();
 const email_mode=$("email-llm")?.checked?"llm":"template";
 try{const d=await api("/api/drafts",{review_token:current.review_token,version:current.version,decisions,email_mode});
 if(report===current){current.version=d.version;reviewSnapshot=JSON.stringify(decisions);draftHistory.push(d.email_generation);renderTrace()}
 if(report!==current||rev!==draftRevision)return;
 const gen=d.email_generation||{mode:"template"};
 const generation=gen.mode==="llm"?"Письмо: LLM · защищённая компоновка.":gen.mode==="fallback"?"Письмо по шаблону. "+(gen.reason||"LLM недоступна."):"Письмо по шаблону · без API.";
 msg.textContent=generation+" "+d.notice+(d.journal_saved?"":" Журнал не сохранён.");
 renderDraftEditor(d,target,msg);
 }catch(err){if(report===current&&rev===draftRevision)msg.textContent=err.message}finally{draftBusy=false;updateDraftButton()}
}
function hasUnsavedTaskDates(){return $("draft-task-plan")?.dataset.dirty==="true"}
function syncDraftTaskControls(){
 const plan=$("draft-task-plan");if(!plan)return;
 const locked=saveBusy||crmIsWriting()||!account?.subscribed;
 plan.querySelectorAll("input[type=date],.task-date-retry").forEach(el=>el.disabled=locked);if($("save-draft"))$("save-draft").disabled=locked;
}
function renderDraftEditor(d,target,msg,edits=null){
 target.innerHTML=`<div class="panel composer"><div class="composer-header"><div class="draft-tabs" role="tablist" aria-label="Тип черновика"><button type="button" role="tab" id="tab-email" aria-selected="true" aria-controls="email-pane" data-editor="email">Письмо клиенту</button><button type="button" role="tab" id="tab-crm" aria-selected="false" aria-controls="crm-pane" data-editor="crm">Запись CRM</button></div><span class="edit-indicator" id="edit-indicator">Сохранённый черновик</span><button class="secondary save-draft" id="save-draft" type="button">Сохранить правки</button></div><div role="tabpanel" id="email-pane" aria-labelledby="tab-email"><label class="subject-label" for="email-subject">Тема</label><input id="email-subject" class="email-subject" type="text" maxlength="200"><textarea class="draft-text email-body" id="email-draft" aria-label="Текст письма" spellcheck="true"></textarea><div class="composer-actions"><span class="meta">Письмо не отправлено</span><div class="review-actions"><button class="secondary" data-download="email">Скачать TXT</button><button class="primary" data-copy="email">Копировать письмо</button></div></div></div><div role="tabpanel" id="crm-pane" aria-labelledby="tab-crm" hidden><div id="crm-integration"></div><section class="stream-section"><div class="stream-heading"><h3>Протокол встречи · Stream</h3><div class="review-actions"><button class="secondary" data-download="crm">Скачать TXT</button><button class="secondary" data-copy="crm">Копировать</button></div></div><pre id="crm-stream" class="stream-text"></pre><details class="stream-supplement"><summary>Дополнение менеджера</summary><label for="crm-draft">Дополнительный текст для Stream</label><textarea class="draft-text crm-body" id="crm-draft" aria-label="Дополнение менеджера" maxlength="18000" placeholder="Добавить комментарий к протоколу…"></textarea></details></section><div id="draft-task-plan" class="draft-task-plan"></div><div id="crm-send-controls"></div></div></div>`;
 const [first,...rest]=d.email.split("\n");$("email-subject").value=first.replace(/^Тема:\s*/,"");$("email-draft").value=rest.join("\n").trim();
 if(edits){$("email-subject").value=edits.subject;$("email-draft").value=edits.email;$("edit-indicator").textContent="Ручные правки сохранены";$("edit-indicator").classList.add("edited")}
 const plan=$("draft-task-plan"), draftReport=report, crmField=$("crm-draft"), saveButton=$("save-draft");
 const content=d.crm_content||{protocol:d.crm.replace("ИТОГИ ВСТРЕЧИ — черновик для CRM","ИТОГИ ВСТРЕЧИ — Вектор"),supplement:edits?.crm&&edits.crm!==d.crm?edits.crm:""};
 $("crm-stream").textContent=content.protocol;crmField.value=content.supplement||"";
 if(crmField.value)crmField.closest("details").open=true;
 let crmBaseline=crmField.value, pendingDates={};
 let editorSnapshot=JSON.stringify([$("email-subject").value,$("email-draft").value,crmField.value]);
 const streamText=()=>$("crm-stream").textContent+(crmField.value?"\n\nДополнение менеджера (ручная редакция):\n"+crmField.value:"");
 const applyContent=(next)=>{$("crm-stream").textContent=next.protocol;crmBaseline=next.supplement||""};
 const editorDirty=()=>editorSnapshot!==JSON.stringify([$("email-subject").value,$("email-draft").value,crmField.value]);
 const planAlive=()=>plan.isConnected&&report===draftReport;
 const syncDates=()=>{if(planAlive())syncDraftTaskControls()};
 function drawTaskPlan(tasks){
   if(!planAlive())return;
   plan.replaceChildren();plan.dataset.dirty=String(Object.keys(pendingDates).length>0);
   const header=document.createElement("div");header.className="draft-task-heading";
   const heading=document.createElement("h3");heading.textContent=`Задачи CRM (${tasks.length})`;header.append(heading);
   const hint=document.createElement("p");hint.className="meta";hint.textContent=tasks.length?"Назначьте сроки исполнения. Изменения сохраняются автоматически; в CRM они попадут только после подтверждения пакета.":"Нет связанных задач по принятым решениям.";header.append(hint);plan.append(header);
   if(tasks.length){const owner=document.createElement("p");owner.className="meta task-plan-owner";owner.textContent="Ответственный: "+(tasks[0].owner||"Менеджер встречи");plan.append(owner)}
   for(const task of tasks){
     const row=document.createElement("div");row.className="crm-task-preview-card draft-task-row";
     const info=document.createElement("div");info.className="draft-task-info";const title=document.createElement("strong");title.textContent=task.title;info.append(title);
     const detail=document.createElement("div");detail.className="draft-task-meta";const kind=document.createElement("span");kind.className="task-kind";kind.textContent=taskKinds[task.kind]||task.kind;detail.append(kind);
     if(task.due){const source=document.createElement("span");source.className="meta";source.textContent="Исходный срок: "+task.due;detail.append(source)}info.append(detail);
     const label=document.createElement("label");label.className="task-due-field";label.textContent="Срок выполнения";
     const input=document.createElement("input");input.type="date";input.min="1900-01-01";input.max="9999-12-31";input.value=task.date_end||"";input.dataset.taskItem=task.item_id;input.setAttribute("aria-label","Срок выполнения: "+task.title);
     input.addEventListener("change",()=>{pendingDates[task.item_id]=input.value||null;plan.dataset.dirty="true";crmRefreshControls();if(!input.validity.valid){showDateStatus("Укажите корректную календарную дату.",true);return}saveTaskDates()});label.append(input);row.append(info,label);
     const details=document.createElement("details"), summary=document.createElement("summary"), desc=document.createElement("p");
     details.className="draft-task-description";summary.textContent="Основание и описание";desc.textContent=task.description;desc.className="task-description";details.append(summary,desc);row.append(details);plan.append(row);
   }
   if(tasks.length){const status=document.createElement("p");status.className="meta task-date-status";status.setAttribute("role","status");plan.append(status);const retry=document.createElement("button");retry.type="button";retry.className="secondary task-date-retry";retry.hidden=true;retry.textContent="Повторить сохранение сроков";retry.onclick=saveTaskDates;plan.append(retry)}
   syncDates();
 }
 function showDateStatus(text,error=false){if(!planAlive())return;const status=plan.querySelector(".task-date-status"),retry=plan.querySelector(".task-date-retry");if(status){status.textContent=text;status.classList.toggle("error",error)}if(retry)retry.hidden=!error||!hasUnsavedTaskDates()}
 async function saveTaskDates(){
   if(saveBusy||crmIsWriting()||!planAlive()||!account?.subscribed||!Object.keys(pendingDates).length)return false;
   if(Array.from(plan.querySelectorAll("input[type=date]")).some(el=>!el.validity.valid)){showDateStatus("Укажите корректную календарную дату.",true);return false}
   const dates={...pendingDates};saveBusy=true;syncDates();updateDraftButton();crmRefreshControls();showDateStatus("Сохраняю сроки…");
   try{
     const result=await api("/api/draft/task-dates",{review_token:draftReport.review_token,version:draftReport.version,dates});
     if(report!==draftReport)return false;
     draftReport.version=result.version;
     for(const [id,value] of Object.entries(result.dates)){const card=reviewCards().find(c=>c.dataset.item===id),hidden=card?.querySelector(".task-due");if(hidden)hidden.value=value||""}
     if(!planAlive())return false;
     const baseline=JSON.parse(reviewSnapshot||"[]");for(const item of baseline)if(Object.hasOwn(result.dates,item.id))item.task_due=result.dates[item.id]||null;reviewSnapshot=JSON.stringify(baseline);
     pendingDates={};const dirtyText=crmField.value!==crmBaseline;
     applyContent(result.crm_content);if(!dirtyText)crmField.value=crmBaseline;
     const savedEditor=JSON.parse(editorSnapshot);savedEditor[2]=crmBaseline;editorSnapshot=JSON.stringify(savedEditor);
     d.tasks=result.tasks;drawTaskPlan(result.tasks);crmAfterSave(crmBaseline);
     showDateStatus("Сроки сохранены."+(dirtyText?" Несохранённые правки текста не затронуты.":""));return true;
   }catch(e){if(planAlive())showDateStatus(e.message,true);return false}finally{saveBusy=false;syncDates();updateDraftButton();crmRefreshControls()}
 }
 drawTaskPlan(d.tasks||[]);
 async function saveEditor(){
   if(saveBusy||crmIsWriting()||!planAlive()||!account?.subscribed)return false;
   const current=report, crmText=crmField.value, subject=$("email-subject").value,email=$("email-draft").value;
   const canonical=$("crm-stream").textContent.replace("ИТОГИ ВСТРЕЧИ — Вектор","ИТОГИ ВСТРЕЧИ — черновик для CRM");
   saveBusy=true;syncDates();updateDraftButton();crmRefreshControls();
   try{const saved=await api("/api/draft/save",{review_token:current.review_token,version:current.version,subject,email,crm:crmText||canonical});
   if(report!==current||!planAlive())return false;current.version=saved.version;applyContent(saved.crm_content);
   editorSnapshot=JSON.stringify([subject,email,crmBaseline]);if(crmField.value===crmText)crmField.value=crmBaseline;
   $("edit-indicator").textContent=editorDirty()?"Изменено вручную · проверьте текст":"Правки сохранены";crmAfterSave(crmBaseline);
   msg.textContent="Ручные правки сохранены в истории.";return true
   }catch(e){msg.textContent=e.message;return false}finally{saveBusy=false;syncDates();updateDraftButton();crmRefreshControls()}
 }
 saveButton.addEventListener("click", saveEditor);
 activeDraftEditor={alive:planAlive,dirty:editorDirty,save:saveEditor,saveDates:saveTaskDates,streamText,tasks:()=>d.tasks||[]};
 const getText=kind=>kind==="email"?`Тема: ${$("email-subject").value}\n\n${$("email-draft").value}`:streamText();
 function choose(kind){for(const k of ["email","crm"]){$("tab-"+k).setAttribute("aria-selected",String(k===kind));$("tab-"+k).tabIndex=k===kind?0:-1;$(k+"-pane").hidden=k!==kind}if(kind==="crm")crmActivate()}
 for(const b of target.querySelectorAll("[data-editor]")){b.addEventListener("click",()=>choose(b.dataset.editor));b.addEventListener("keydown",e=>{if(["ArrowLeft","ArrowRight"].includes(e.key)){e.preventDefault();const k=b.dataset.editor==="email"?"crm":"email";choose(k);$("tab-"+k).focus()}})}
 choose("email");
 mountCRM();
 ["email-subject","email-draft","crm-draft"].forEach(id=>$(id).addEventListener("input",()=>{$("edit-indicator").textContent="Изменено вручную · проверьте текст";$("edit-indicator").classList.add("edited")}));
 target.querySelectorAll("[data-copy]").forEach(b=>b.addEventListener("click",async()=>{try{await navigator.clipboard.writeText(getText(b.dataset.copy));b.textContent="Скопировано"}catch{msg.textContent="Выделите текст и скопируйте вручную."}}));
 target.querySelectorAll("[data-download]").forEach(b=>b.addEventListener("click",()=>{const blob=new Blob([getText(b.dataset.download)],{type:"text/plain;charset=utf-8"}), url=URL.createObjectURL(blob), a=document.createElement("a");a.href=url;a.download=b.dataset.download+"-draft.txt";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}));
}

async function loadKnowledge(){try{knowledge=await api("/api/knowledge");renderKnowledge()}catch(e){$("knowledge-list").textContent=e.message}}
function plural(n,one,few,many){return n%100>=11&&n%100<=14?many:n%10===1?one:n%10>=2&&n%10<=4?few:many}
function renderKnowledge(){
 const q=$("knowledge-search").value.trim().toLowerCase();
 const filtered=knowledge.filter(e=>[e.id,e.document,e.title,e.text,e.source].some(x=>String(x).toLowerCase().includes(q)));
 const groups=new Map();for(const e of filtered){if(!groups.has(e.source))groups.set(e.source,[]);groups.get(e.source).push(e)}
 $("knowledge-list").innerHTML='<p class="meta">'+(q?'Найдено: '+filtered.length+' из '+knowledge.length+' правил':groups.size+' '+plural(groups.size,'документ','документа','документов')+' · '+filtered.length+' '+plural(filtered.length,'правило','правила','правил'))+'</p>'+
 Array.from(groups,([source,rows])=>'<details class="knowledge-document"'+(q?" open":"")+'><summary><span class="doc-summary"><strong>'+esc(rows[0].document)+'</strong><small>'+esc(rows.length)+' '+plural(rows.length,'правило','правила','правил')+'</small></span></summary><div class="knowledge-rules">'+rows.map(e=>'<details class="knowledge-rule"><summary>'+esc(e.id)+' · '+esc(e.title)+'</summary><p>'+esc(e.text)+'</p><p class="meta">Источник: '+esc(source)+'</p></details>').join("")+'</div></details>').join("")+(filtered.length?"":"<p>Совпадений нет. Попробуйте другой запрос.</p>");
}
$("knowledge-search").addEventListener("input",renderKnowledge);
async function loadEvaluation(){try{evalData=await api("/api/evaluation");const d=evalData;let html='<div class="panel"><h2>Чекпоинт 2 · качество retrieval</h2><p class="meta">'+esc(d.checkpoint2.scope)+' · Recall@5</p>'+d.checkpoint2.methods.map(m=>'<div class="bar-row"><span>'+esc(m.name)+'</span><progress max="100" value="'+Number(m.recall)+'"></progress><b>'+num(m.recall)+'%</b></div>').join("")+'<p class="meta">Точность отказа без контекста: '+d.checkpoint2.no_context_accuracy+'%</p></div><div class="panel"><h2>Чекпоинт 3 · выбор LLM</h2><p class="meta">'+esc(d.checkpoint3.model)+' · '+esc(d.checkpoint3.scope)+'</p><div class="metrics">'+metric("Формат и цитаты",d.checkpoint3.passed+"/"+d.checkpoint3.total)+metric("p50",num(d.checkpoint3.p50_s,2)+" с")+metric("1 000 успешных проверок",fmtMoney(d.checkpoint3.monthly_1000_usd))+'</div><p class="meta">Не качество итогового решения и не стоимость 1 000 встреч.</p></div><div class="panel"><h2>MVP · сквозная оценка</h2>';
 if(d.mvp){html+='<p class="meta">'+esc(d.mvp.scope||"Синтетический golden set")+'</p>';for(const [name,run] of Object.entries(d.mvp.runs||{})){html+='<h3>'+esc(name)+'</h3><div class="metrics">'+Object.entries(run.metrics||{}).map(([k,v])=>metric(k,typeof v==="number"?num(v,3):String(v))).join("")+'</div>';if(run.errors?.length)html+='<details><summary>Ошибки ('+run.errors.length+')</summary>'+run.errors.map(x=>'<p class="explanation">'+esc(typeof x==="string"?x:JSON.stringify(x))+'</p>').join("")+'</details>'}}else html+='<p class="alert">Отчёт нового прогона ещё не сформирован.</p>';
 html+='<h3>Живой smoke test</h3><p class="meta">'+esc(d.live?(d.live.passed?"Успешно":"Не завершён. "+(d.live.warnings?.[0]||d.live.error_type||"Проверьте журнал")):"Отдельный прогон не сохранён.")+'</p></div>';
 if(d.assistant){const a=d.assistant;html+='<div class="panel"><h2>Ассистент · оценка источников</h2><p class="meta">'+esc(a.scope)+'</p><div class="metrics">'+metric("Вопросы",a.cases)+metric("Полное покрытие",a.full_matches+"/"+a.scored)+metric("Macro Recall",num(a.macro_recall*100,1)+"%")+metric("p50 поиска",num(a.p50_ms,1)+" мс")+'</div><p class="meta">Вызовов API: '+a.api_calls+'. '+a.unscored+' случая не оцениваются по recall. Семантическое качество ответов и точность отказов этим прогоном не измерены.</p>'+(a.results?.some(x=>x.missing?.length)?'<details><summary>Не найденные ожидаемые источники</summary>'+a.results.filter(x=>x.missing?.length).map(x=>'<p class="explanation">'+esc(x.q+" — "+x.missing.join(", "))+'</p>').join("")+'</details>':"")+'</div>'}
 $("evaluation-content").innerHTML=html;calculate()
 }catch(e){$("evaluation-content").textContent=e.message}}
function renderAnalysisTrace(){if(!report){$("trace-content").innerHTML='<p>Нет завершённого анализа. Запустите проверку встречи.</p>';return}const r=report,u=r.usage;$("trace-content").innerHTML='<h2>Запуск '+esc(r.run_id.slice(0,8))+'</h2><p class="trace-code">'+esc(r.run_id)+' · '+esc(r.created_at)+' · '+(r.journal_saved?"метаданные записаны":"журнал не сохранён")+'</p><div class="metrics">'+metric("Длительность",num(r.duration_ms/1000,2)+" с")+metric("Вызовы API",u.call_count)+metric("Известная стоимость",fmtMoney(u.known_cost_usd))+metric("Зарезервировано",fmtMoney(u.reserved_usd))+'</div><p class="meta">Расходы: '+fmtMoney(u.cost_usd)+' · неоценённых вызовов: '+u.missing_cost_calls+' · оценочных: '+u.estimated_cost_calls+' · лимит запуска: '+fmtMoney(u.run_limit_usd)+'</p><div class="table-wrap"><table><thead><tr><th>Этап</th><th>Пункт</th><th>Статус</th><th>мс</th><th>Детали</th></tr></thead><tbody>'+r.trace.map(t=>'<tr><td>'+esc(t.stage)+'</td><td>'+esc(t.item_id||"—")+'</td><td>'+esc(t.status)+'</td><td>'+num(t.duration_ms,2)+'</td><td>'+esc(t.note||"")+'</td></tr>').join("")+'</tbody></table></div><h3>Вызовы шлюза</h3><p class="meta">'+esc(u.model||"LLM не вызвана")+'</p>'+(u.calls.length?'<details><summary>Метаданные API ('+u.calls.length+')</summary>'+u.calls.map(c=>'<p class="trace-code">'+esc(JSON.stringify(c))+'</p>').join("")+'</details>':'<p class="meta">Нет внешних вызовов.</p>')}
function renderTrace(){renderAnalysisTrace();if(!report||!draftHistory.length)return;const el=$("trace-content");el.insertAdjacentHTML("beforeend","<h3>Формирование письма</h3>"+draftHistory.filter(Boolean).map(g=>'<p class="meta">'+esc(g.mode==="llm"?"LLM":g.mode==="fallback"?"Резервный шаблон":"Шаблон")+" · вызовов: "+num(g.usage.call_count)+" · стоимость: "+fmtMoney(g.usage.cost_usd)+" · резерв: "+fmtMoney(g.usage.reserved_usd)+" · "+num(g.duration_ms/1000,2)+" с"+(g.reason?" · "+esc(g.reason):"")+"</p>").join(""))}
function calculate(){const get=id=>Math.max(0,Number($(id).value)||0), savings=get("meetings")*(get("manual")-get("assisted"))/60, net=savings*get("hourly")-get("monthly"), initial=get("initial");$("economics-result").innerHTML=metric("Часы / месяц",num(savings,1))+metric("Чистый эффект / месяц",num(net,0)+" ₽")+metric("Окупаемость",net>0?num(initial/net,1)+" мес.":"не достигается")+metric("ROI за 12 мес.",initial+12*get("monthly")>0?num((12*net-initial)/(initial+12*get("monthly"))*100,1)+"%":"—")}
document.querySelectorAll(".economics input").forEach(x=>x.addEventListener("input",calculate));
async function loadHistory(){
 const target=$("history-list");target.textContent="Загрузка…";
 try{
 const rows=await api("/api/history");$("history-count").textContent=rows.length+" / 50";
 target.innerHTML=rows.map(row=>'<div class="history-row"><div><strong>Проверка от '+esc(new Date(row.created*1000).toLocaleString("ru-RU"))+'</strong><p class="meta">'+esc(row.mode==="live"?"LLM + RAG":"Локальный")+' · '+row.items+' пунктов · '+(row.has_draft?"Черновики готовы":"Отчёт сохранён")+'</p></div><div class="history-actions"><button class="secondary" data-open="'+esc(row.id)+'">Открыть</button><button class="text-button delete-history" data-delete="'+esc(row.id)+'">Удалить</button></div></div>').join("")||'<div class="history-empty">Пока нет сохранённых встреч.</div>';
 for(const b of target.querySelectorAll("[data-open]"))b.addEventListener("click",()=>openHistory(b.dataset.open));
 for(const b of target.querySelectorAll("[data-delete]"))b.addEventListener("click",async()=>{
 if(running||draftBusy||saveBusy)return;
 if(!confirm("Удалить эту проверку вместе с решениями, черновиками, материалами и диалогом? Записи, уже отправленные в CRM, останутся."))return;
 b.disabled=true;
 try{await api("/api/history/delete",{review_token:b.dataset.delete});if(report?.review_token===b.dataset.delete){invalidateReport();$("transcript").value="";updateInput()}loadHistory()}catch(e){target.textContent=e.message}
 });
 }catch(e){target.textContent=e.message}
}
async function openHistory(id, record=null){
 if(running||draftBusy||saveBusy)return;
 running=true;
 try{
 const saved=record||await api("/api/history/open",{review_token:id});
 $("transcript").value=saved.transcript;$("filename").textContent="Из истории";
 report={...saved.report,review_token:saved.review_token,version:saved.version};
 for(const radio of document.querySelectorAll("input[name=mode]"))radio.checked=radio.value===report.mode;
 renderResults();
 for(const d of saved.decisions){const c=reviewCards().find(c=>c.dataset.item===d.id);if(!c)continue;for(const k of ["owner","due","note"])c.querySelector("."+k).value=d[k]||"";setDecision(c,d.decision,d.override_reason,false);const t=c.querySelector(".include-task");if(t)t.checked=d.include_task!==false;const due=c.querySelector(".task-due");if(due)due.value=d.task_due||"";updateReview(c)}
 reviewSnapshot=JSON.stringify(collectDecisions());updateDraftButton();renderQueue();
 if(saved.draft){renderDraftEditor(saved.draft,$("draft-output"),$("draft-message"),saved.edits);$("draft-message").textContent="Восстановлен сохранённый черновик.";draftHistory=[saved.draft.email_generation]}
 if(!account.subscribed){for(const b of $("results").querySelectorAll("[data-review-action],[data-reason],.review-field,.include-task,.save-reason,.custom-reason,#confirm-all,#email-llm"))b.disabled=true;for(const id of ["email-subject","email-draft","crm-draft"])if($(id))$(id).readOnly=true}
 nav("meeting");setStage(saved.draft&&!$("to-draft").disabled?"draft":"review");setMessage("Встреча восстановлена из истории.");renderTrace();
 }catch(e){$("history-list").textContent=e.message}finally{running=false;updateInput();updateDraftButton()}
}
$("refresh-history").addEventListener("click",loadHistory);
$("login-form").addEventListener("submit",async e=>{
 e.preventDefault();$("login-button").disabled=true;$("login-message").textContent="Проверяем…";
 try{await api("/api/login",{username:$("login-name").value,password:$("login-password").value});$("login-password").value="";location.reload()}
 catch(err){$("login-password").value="";$("login-message").textContent=err.message;$("login-button").disabled=false}
});
$("logout").addEventListener("click",async()=>{try{await api("/api/logout",{});location.reload()}catch(e){setMessage(e.message,true)}});
(async()=>{
 try{account=await api("/api/session");
 if(!account.authenticated){$("auth-screen").hidden=false;$("login-name").focus();return}
 $("app-sidebar").hidden=false;$("app-main").hidden=false;
$("account-name").textContent=account.guest?"Демо-режим":account.display_name||account.username;$("account-plan").textContent=account.guest?"Без входа":account.subscribed?"Подписка активна":"Без подписки";$("account-plan").classList.toggle("active-plan",account.subscribed&&!account.guest);$("logout").hidden=Boolean(account.guest);$("evaluation-notice").hidden=!account.evaluation_account;
 if(account.guest)$("history-retention").textContent="До 50 встреч · доступ в текущем браузере до 8 часов";
 $("subscription-banner").hidden=account.subscribed;
 config=await api("/api/config");
 $("live-note").textContent=config.live_available?(config.allow_custom_live?"Gemma · гибридный поиск и реранкинг":"Gemma · только встроенные примеры · лимит расходов"):"API не настроен или лимит исчерпан";defaultMode();updateInput();
 }catch(e){$("auth-screen").hidden=false;$("login-message").textContent=e.message}
})();
