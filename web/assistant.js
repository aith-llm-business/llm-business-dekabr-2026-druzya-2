"use strict";
let assistantScope, assistantEpoch=0, assistantBusy=false, assistantState=null, assistantPending=null;
const assistantPanel=$("assistant-panel");
const materialLabels={client_email:"Письмо клиента",colleague_email:"Письмо коллеги",approval:"Материал согласования",proposal:"Коммерческое предложение",contract:"Проект договора",technical:"Технический документ",other:"Другой материал"};
function assistantNotice(text,error=false){$("assistant-status").textContent=text;$("assistant-status").classList.toggle("error",error)}
function assistantControls(){
 const writable=Boolean(account?.subscribed)&&!assistantBusy, live=Boolean(config?.assistant_live);
 $("assistant-mode").querySelector('[value="live"]').disabled=!live;
 if(!live)$("assistant-mode").value="local";
 $("assistant-mode").disabled=assistantBusy;$("assistant-question").disabled=!writable;$("assistant-send").disabled=!writable;
 for(const id of ["assistant-material-type","assistant-file","assistant-material-title","assistant-material-text","assistant-material-save"])$(id).disabled=!writable;
 $("assistant-clear").disabled=assistantBusy||!assistantState?.messages?.length;
 for(const b of $("assistant-material-list").querySelectorAll("button[data-remove]"))b.disabled=assistantBusy;
}
function assistantSync(){
 const meetingVisible=!$("meeting").hidden&&stage!=="input"&&Boolean(report?.review_token);
 $("meeting-assistant-tools").hidden=!meetingVisible;
 if(meetingVisible)for(const item of $("results").querySelectorAll("[data-item]")){
  const block=item.querySelector(".verdict-detail");if(!block||block.querySelector("[data-ask-item]"))continue;
  const button=document.createElement("button");button.type="button";button.className="text-button source-link";button.dataset.askItem=item.dataset.item;button.textContent="Спросить по пункту";block.append(button);
 }
 if(!assistantPanel.hidden && (assistantScope===null?$("knowledge").hidden:!meetingVisible||report.review_token!==assistantScope))closeAssistant();
}
function assistantTab(tab){
 if(tab==="materials"&&assistantScope===null)tab="chat";
 for(const [key,id] of [["chat","assistant-chat"],["materials","assistant-materials"]]){$(id).hidden=key!==tab;$("assistant-tab-"+key).setAttribute("aria-selected",String(key===tab))}
 $("assistant-source").hidden=true;
}
function renderAssistant(){
 const state=assistantState||{messages:[],materials:[]};
 const stack=$("assistant-messages");
 const pending=assistantPending?.scope===assistantScope?assistantPending:null;
 $("assistant-material-count").textContent=state.materials.length?`(${state.materials.length})`:"";
 if(!state.messages.length&&!pending){
  const questions=assistantScope===null?["Какую скидку можно предоставить самостоятельно?","Какие условия бесплатного пилота?"]: ["Какие договорённости требуют внимания?","Что изменилось по загруженным материалам?","Какие задачи нужно выполнить после встречи?"];
  stack.innerHTML='<div class="assistant-empty"><strong>Спросите о '+(assistantScope===null?'корпоративных правилах':'встрече')+'</strong><p class="meta">'+(assistantScope===null?'Ответы опираются на правила базы знаний.':'Используются расшифровка, сохранённые решения и материалы. Несохранённые правки в карточках не учитываются.')+'</p><div class="assistant-suggestions">'+questions.map(q=>`<button class="secondary" type="button" data-question="${esc(q)}">${esc(q)}</button>`).join("")+'</div></div>';
  stack.querySelectorAll("[data-question]").forEach(b=>b.addEventListener("click",()=>{$("assistant-question").value=b.dataset.question;$("assistant-question").focus()}));
 }else{
  stack.innerHTML=state.messages.map((turn,ti)=>{
   const r=turn.answer, status=r.status, usage=r.usage||{}, sourceLabel=id=>{const s=(r.sources||[]).find(x=>x.id===id);return s?.kind==="material"?s.title:id}, sourceButtons=(refs)=>refs.map(e=>`<button class="assistant-citation" type="button" data-turn="${ti}" data-source="${esc(e.id)}" data-quote="${esc(e.quote||"")}">${esc(sourceLabel(e.id))}</button>`).join("");
   const explanation=status==="search"?"Найденные фрагменты. Локальный поиск не формирует выводы.":status==="unavailable"?"LLM не вернула проверяемый ответ. Ниже — материалы для ручной проверки.":status==="insufficient"?((r.claims||[]).length?"Частичный ответ по источникам":"Недостаточно данных для ответа."):"Ответ по найденным источникам · требуется проверка";
   const displayClaim=t=>t.replace(/\bDOC-(\d+)\b/g,(match,n)=>{const s=r.sources?.[Number(n)-1];return s?.kind==="material"?"«"+s.title.slice(s.title.indexOf(": ")+2)+"»":match});
   const claims=(r.claims||[]).map(c=>`<div class="assistant-claim"><p>${esc(displayClaim(c.text))}</p><div class="assistant-citations">${sourceButtons(c.evidence)}</div></div>`).join("");
   const sources=(r.sources||[]).map(s=>`<button class="assistant-source-item" type="button" data-turn="${ti}" data-source="${esc(s.id)}"><b>${s.kind==="material"?esc(s.title):esc(s.id)+" · "+esc(s.title)}</b><small>${esc(s.kind_label)} · ${esc(s.locator)}</small></button>`).join("");
   const stale=turn.meeting_version!=null&&state.version!==turn.meeting_version;
   return `<div class="assistant-turn"><div class="assistant-user">${esc(turn.question)}</div><div class="assistant-answer"><div class="assistant-answer-heading">${esc(explanation)}</div>${stale?'<p class="assistant-warning">Ответ относится к предыдущей версии сохранённых решений.</p>':""}${r.error?`<p class="assistant-warning">${esc(r.error)}</p>`:""}${r.retrieval?.reason&&!r.error?'<p class="assistant-warning">Часть поиска выполнена резервным способом. Проверьте источники ответа.</p>':""}${claims}${(r.sources||[]).some(s=>s.kind==="material")?'<p class="assistant-warning">Материалы встречи не доказывают полномочия или подлинность согласования. Решение остаётся за менеджером.</p>':""}${sources?`<details class="assistant-source-list" ${status==="search"||status==="unavailable"?"open":""}><summary>Источники (${r.sources.length})</summary>${sources}</details>`:'<p class="meta">Подходящих фрагментов нет.</p>'}<p class="assistant-answer-meta">${esc(r.mode==="llm"?"LLM + RAG":"Локальный поиск")} · ${num(r.duration_ms/1000,2)} с · ${num(usage.call_count||0)} вызовов API · ${fmtMoney(usage.cost_usd)}${r.journal_saved===false?' · журнал не сохранён':''}</p></div></div>`;
  }).join("");
  stack.querySelectorAll("[data-source]").forEach(b=>b.addEventListener("click",()=>{const r=state.messages[Number(b.dataset.turn)]?.answer;const s=r?.sources?.find(x=>x.id===b.dataset.source);if(s)showAssistantSource(s,b.dataset.quote,b)}));
 }
 if(pending){
  const text=pending.mode==="live"?"Подбираю источники и проверяю ответ":"Ищу подходящие фрагменты";
  stack.insertAdjacentHTML("beforeend",`<div class="assistant-turn assistant-turn-pending"><div class="assistant-user">${esc(pending.question)}</div><div class="assistant-loading" role="status" aria-live="polite"><div class="assistant-loading-mark" aria-hidden="true"><span></span><span></span><span></span></div><div><strong>${esc(text)}…</strong><small>Запрос отправлен · ожидаем результат</small></div></div></div>`);
 }
 const list=$("assistant-material-list");
 list.innerHTML=state.materials.map(m=>`<div class="assistant-material-row"><button type="button" class="assistant-source-item" data-material="${esc(m.id)}"><b>${esc(m.title)}</b><small>${esc(materialLabels[m.kind]||m.kind)} · ${m.text.length.toLocaleString("ru-RU")} символов</small></button><button class="text-button" type="button" data-remove="${esc(m.id)}" aria-label="Удалить ${esc(m.title)}">Удалить</button></div>`).join("")||'<p class="meta">Материалы ещё не добавлены.</p>';
 for(const b of list.querySelectorAll("[data-material]"))b.addEventListener("click",()=>{const m=state.materials.find(x=>x.id===b.dataset.material);if(m)showAssistantSource({id:m.id,kind:"material",title:m.title,kind_label:materialLabels[m.kind],locator:"Извлечённый текст целиком",text:m.text},"",b)});
 for(const b of list.querySelectorAll("[data-remove]"))b.addEventListener("click",()=>removeMaterial(b.dataset.remove));
 assistantControls();stack.scrollTop=stack.scrollHeight;
}
let sourceReturnFocus;
function showAssistantSource(source,quote="",origin=null){
 sourceReturnFocus=origin;$("assistant-source-title").textContent=source.title||"Источник";
 $("assistant-source-content").innerHTML=`<p class="meta">${esc(source.kind_label||"")} · ${esc(source.locator||"")}</p>${quote?`<blockquote>${esc(quote)}</blockquote>`:""}<h4>${quote?"Фрагмент целиком":"Текст источника"}</h4><pre>${esc(source.text)}</pre>`;
 const material=source.kind==='material'&&assistantState?.materials.find(m=>source.id===m.id||source.id?.startsWith('A-'+m.id+'-'));
 if(material&&report?.review_token===assistantScope&&account?.subscribed){
   const form=document.createElement('form');form.className='amendment-form';
   form.innerHTML=`<h4>Применить уточнение к встрече</h4><p class="meta">Уточнённое условие будет перепроверено. Исходная реплика сохранится, а решение по этому пункту и черновики нужно будет обновить.</p><label>Пункт<select name="item" required>${report.items.map(i=>`<option value="${esc(i.id)}" ${i.id===activeItem?'selected':''}>${esc(i.id+' · '+(i.amendment?.condition||i.quote).slice(0,100))}</option>`).join('')}</select></label><label>Дословный фрагмент материала<textarea name="excerpt" required maxlength="1200" rows="3" placeholder="Скопируйте точный фрагмент из текста выше">${esc(quote||'')}</textarea></label><label>Уточнённое условие<textarea name="condition" required minlength="5" maxlength="1200" rows="3" placeholder="Сформулируйте условие с учётом материала"></textarea></label><button type="submit" class="primary">Перепроверить и применить</button><p class="meta" role="status"></p>`;
   form.addEventListener('submit',async e=>{e.preventDefault();const f=new FormData(form);await changeCondition({item_id:f.get('item'),material_id:material.id,excerpt:f.get('excerpt'),condition:f.get('condition'),synthetic:true},form.querySelector('[role=status]'),form.querySelector('button'),false,form)});
   const reveal=document.createElement('button');reveal.type='button';reveal.className='secondary';reveal.textContent='Применить уточнение';form.hidden=true;
   const content=$('assistant-source-content'), pre=content.querySelector('pre');content.insertBefore(reveal,pre);content.insertBefore(form,pre);
   reveal.addEventListener('click',()=>{form.hidden=!form.hidden;reveal.textContent=form.hidden?'Применить уточнение':'Скрыть форму';if(!form.hidden)form.querySelector('select').focus()});
 }
 $("assistant-source").hidden=false;$("assistant-source-close").focus();
}
async function changeCondition(fields,status,button,revert=false,form=null){
 if(!report||assistantBusy||running||saveBusy||draftBusy||crmIsWriting()||!account?.subscribed)return;
 const current=report;assistantBusy=true;$('results').inert=true;assistantControls();if(button)button.disabled=true;
 const say=(t)=>{if(status)status.textContent=t;else setMessage(t,true)};
 try{
   if(reviewSnapshot!==JSON.stringify(collectDecisions())&&!await saveReview()){say('Не удалось сохранить остальные решения.');return}
   if(report!==current)return;
   if(!revert&&form){
     const key=JSON.stringify([current.version,fields.item_id,fields.condition]);
     if(form.dataset.relatedKey!==key){
       const result=await api('/api/assistant/amend/related',{review_token:current.review_token,version:current.version,item_id:fields.item_id,condition:fields.condition});
       form.querySelector('.related-candidates')?.remove();
       if(result.items.length){
         const block=document.createElement('fieldset');block.className='related-candidates';
         block.innerHTML='<legend>Связанные пункты для пересмотра</legend><p class="meta">Выбранные решения будут сброшены; исходные реплики останутся неизменными.</p>'+result.items.map(i=>`<label><input type="checkbox" name="related" value="${esc(i.id)}" checked> ${esc(i.id+' · '+i.quote)}</label>`).join('');
         button.before(block);form.dataset.relatedKey=key;button.textContent='Применить уточнение и пересмотр';say('Выберите связанные пункты и подтвердите применение.');return;
       }
       form.dataset.relatedKey=key;
     }
     fields.related_ids=[...form.querySelectorAll('[name=related]:checked')].map(x=>x.value);
   }
   if(!confirm('Прежние реплики сохранятся. Решения по выбранным пунктам и черновики будут сброшены. Продолжить?'))return;
   say(revert?'Возвращаю исходное условие…':'Перепроверяю уточнение по регламентам…');
   const saved=await api(revert?'/api/assistant/amend/revert':'/api/assistant/amend',{review_token:current.review_token,version:current.version,...fields});
   if(report!==current)return;
   closeAssistant();await openHistory(saved.review_token,saved);activeItem=fields.item_id;renderQueue();
   const msg=$('save-review-message');if(msg)msg.textContent=revert?'Исходное условие восстановлено.':`Уточнение применено. Проверьте обновлённый пункт${fields.related_ids?.length?' и связанные: '+fields.related_ids.join(', '):''}.`;
 }catch(e){say(e.message)}finally{assistantBusy=false;$('results').inert=false;if(button)button.disabled=false;assistantControls()}
}
$('results').addEventListener('click',e=>{const b=e.target.closest('[data-amend-revert]');if(b)changeCondition({item_id:b.dataset.amendRevert},$('save-review-message'),b,true)});
$("assistant-source-close").addEventListener("click",()=>{$("assistant-source").hidden=true;sourceReturnFocus?.focus()});
async function refreshAssistant(scope,epoch){
 const data=await api("/api/assistant/state",{review_token:scope});
 if(epoch===assistantEpoch&&assistantScope===scope){assistantState=data;renderAssistant()}
}
function closeAssistant(){assistantEpoch++;assistantPanel.hidden=true;$("assistant-source").hidden=true;document.body.classList.remove("assistant-open");assistantScope=undefined;assistantState=null;$("assistant-messages").replaceChildren();$("assistant-material-list").replaceChildren();$("assistant-question").value="";$("assistant-material-form").reset()}
async function openAssistant(scope,tab="chat"){
 if(!account?.authenticated||scope===undefined)return;
 const changed=scope!==assistantScope||assistantPanel.hidden;
 if(changed){assistantEpoch++;assistantScope=scope;assistantState=null;$("assistant-question").value="";$("assistant-material-form").reset();$("assistant-mode").value=config?.assistant_live?"live":"local";}
 const epoch=assistantEpoch;
 assistantPanel.hidden=false;document.body.classList.add("assistant-open");$("assistant-context").textContent=scope===null?"Корпоративная база знаний":"Текущая сохранённая встреча";
 $("assistant-tab-materials").hidden=scope===null;assistantTab(tab);assistantNotice("");renderAssistant();
 try{await refreshAssistant(scope,epoch)}catch(e){if(epoch===assistantEpoch)assistantNotice(e.message,true)}
 if(epoch===assistantEpoch&&tab==="chat"&&!assistantBusy&&account?.subscribed)$("assistant-question").focus();
}
$("meeting-assistant").addEventListener("click",()=>openAssistant(report?.review_token));
$("meeting-materials").addEventListener("click",()=>openAssistant(report?.review_token,"materials"));
$("knowledge-assistant").addEventListener("click",()=>openAssistant(null));
$("assistant-close").addEventListener("click",()=>{const focus=assistantScope===null?$("knowledge-assistant"):$("meeting-assistant");closeAssistant();focus.focus()});
$("assistant-tab-chat").addEventListener("click",()=>assistantTab("chat"));
$("assistant-tab-materials").addEventListener("click",()=>assistantTab("materials"));
$("assistant-mode").addEventListener("change",assistantControls);
document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!assistantPanel.hidden){if(!$("assistant-source").hidden)$("assistant-source-close").click();else $("assistant-close").click()}});
$("results").addEventListener("click",async e=>{
 const item=e.target.closest("[data-ask-item]");if(item&&report){await openAssistant(report.review_token);if(!assistantPanel.hidden){$("assistant-question").value=`Почему система дала такой вердикт по ${item.dataset.askItem}? Какое действие требуется?`;$("assistant-question").focus()}return}
 const trigger=e.target.closest("[data-assistant-rule]");if(!trigger||!report)return;
 await openAssistant(report.review_token);
 try{if(!knowledge.length)knowledge=await api("/api/knowledge");const s=knowledge.find(k=>k.id===trigger.dataset.assistantRule);if(s&&!assistantPanel.hidden)showAssistantSource({title:s.id+" · "+s.title,kind_label:"Регламент",locator:s.document+" · "+s.source,text:s.text},"",trigger)}catch(err){assistantNotice(err.message,true)}
});
 $("assistant-form").addEventListener("submit",async e=>{
 e.preventDefault();if(assistantBusy||!account?.subscribed||assistantScope===undefined)return;
 const question=$("assistant-question").value.trim();if(!question)return;
 const scope=assistantScope,pending={scope,question,mode:$("assistant-mode").value};
 assistantPending=pending;assistantBusy=true;$("assistant-question").value="";assistantNotice("");renderAssistant();
 let error=null;
 try{await api("/api/assistant/ask",{review_token:scope,question,mode:pending.mode,synthetic:true})}
 catch(err){error=err}
 finally{
  assistantPending=null;
  let refreshError=null;
  if(assistantScope===scope&&!assistantPanel.hidden){
   try{await refreshAssistant(scope,assistantEpoch)}
   catch(err){refreshError=err}
  }
  assistantBusy=false;
  if(assistantScope===scope&&!assistantPanel.hidden){
   renderAssistant();
   if(error){$("assistant-question").value=question;assistantNotice(error.message+" Вопрос можно отправить повторно.",true)}
   else if(refreshError)assistantNotice("Ответ сохранён, но диалог не загрузился. Откройте его ещё раз.",true);
   else assistantNotice("");
   if(!$("assistant-chat").hidden&&!$("assistant-question").disabled)$("assistant-question").focus();
  }else{assistantControls();}
 }
});
$("assistant-clear").addEventListener("click",async()=>{
 if(assistantBusy||assistantScope===undefined||!confirm("Очистить историю вопросов в этом контексте? Материалы встречи останутся."))return;
 const scope=assistantScope,epoch=assistantEpoch;assistantBusy=true;assistantControls();
 try{await api("/api/assistant/clear",{review_token:scope});await refreshAssistant(scope,epoch);if(epoch===assistantEpoch)assistantNotice("Диалог очищен.")}catch(e){if(epoch===assistantEpoch)assistantNotice(e.message,true)}finally{assistantBusy=false;assistantControls()}
});
$("assistant-file").addEventListener("change",async e=>{
 const file=e.target.files[0];e.target.value="";if(!file||assistantBusy||!assistantScope||!account?.subscribed)return;
 const ext=file.name.split(".").pop().toLowerCase();if(!["pdf","docx","txt","md"].includes(ext)||file.size>2097152){assistantNotice("Выберите PDF, DOCX, TXT или MD до 2 МБ.",true);return}
 const scope=assistantScope,epoch=assistantEpoch;assistantBusy=true;assistantControls();assistantNotice("Читаю файл…");
 try{const bytes=new Uint8Array(await file.arrayBuffer());let binary="";for(let i=0;i<bytes.length;i+=16384)binary+=String.fromCharCode(...bytes.subarray(i,i+16384));const d=await api("/api/assistant/attachments/import",{review_token:scope,ext,content:btoa(binary),synthetic:true});if(epoch!==assistantEpoch)return;$("assistant-material-title").value=file.name.slice(0,140);$("assistant-material-text").value=d.text;assistantNotice("Проверьте извлечённый текст и добавьте материал к встрече.")}
 catch(err){if(epoch===assistantEpoch)assistantNotice(err.message,true)}finally{assistantBusy=false;assistantControls()}
});
$("assistant-material-form").addEventListener("submit",async e=>{
 e.preventDefault();if(assistantBusy||!assistantScope||!account?.subscribed)return;
 const scope=assistantScope,epoch=assistantEpoch;assistantBusy=true;assistantControls();assistantNotice("Сохраняю материал…");
 try{const r=await api("/api/assistant/attachments/add",{review_token:scope,title:$("assistant-material-title").value,kind:$("assistant-material-type").value,text:$("assistant-material-text").value,synthetic:true});if(epoch!==assistantEpoch)return;$("assistant-material-form").reset();await refreshAssistant(scope,epoch);assistantNotice(r.duplicate?"Такой текст уже добавлен.":"Материал добавлен. Можно задать вопрос по нему.")}
 catch(err){if(epoch===assistantEpoch)assistantNotice(err.message,true)}finally{assistantBusy=false;assistantControls()}
});
async function removeMaterial(id){
 if(assistantBusy||!assistantScope||!confirm("Удалить этот материал? Диалог встречи будет очищен, поскольку ответы могли содержать его цитаты."))return;
 const scope=assistantScope,epoch=assistantEpoch;assistantBusy=true;assistantControls();
 try{await api("/api/assistant/attachments/delete",{review_token:scope,material_id:id});await refreshAssistant(scope,epoch);if(epoch===assistantEpoch){$("assistant-source").hidden=true;assistantNotice("Материал и ответы диалога удалены.")}}catch(e){if(epoch===assistantEpoch)assistantNotice(e.message,true)}finally{assistantBusy=false;assistantControls()}
}
assistantSync();
