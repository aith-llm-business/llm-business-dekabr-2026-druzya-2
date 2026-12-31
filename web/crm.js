"use strict";
// The CRM panel only sends the exact version-bound, server-generated preview.
let activeCRM = null;
function crmAfterSave(text){activeCRM?.afterSave(text)}
function crmRefreshControls(){activeCRM?.sync()}
function crmActivate(){activeCRM?.activate()}
function crmIsWriting(){return Boolean(activeCRM?.isWriting())}
function mountCRM(){
 activeCRM=null; const panel=$("crm-integration"); if(!panel)return;
 const current=report, field=$("crm-draft"), controls=$("crm-send-controls"), mode=config?.crm?.mode||"off";
 let savedText=field.value, preview=null, busy=false, writing=false, rows=[], loaded=false;
 const displayDealName=name=>String(name||"").replace(/\s*\(учебная\)\s*$/iu,"");
 const recordLink=(type,id,label)=>{if(!config?.crm?.base_url||!['Note','Task'].includes(type)||!/^[A-Za-z0-9_-]{1,80}$/u.test(id||""))return null;const a=document.createElement("a");a.className="text-button";a.href=config.crm.base_url.replace(/\/$/u,"")+`/#${type}/view/${encodeURIComponent(id)}`;a.target="_blank";a.rel="noopener noreferrer";a.textContent=label;return a};
 const alive=()=>panel.isConnected&&report===current;
 panel.className="crm-integration";
 panel.innerHTML=`<div class="crm-heading"><div><h3>${mode==="demo"?"Учебная CRM":"EspoCRM"}</h3><p class="meta">${mode==="demo"?"Локальные учебные карточки · данные не покидают Вектор.":mode==="espo"?"Протокол встречи и задачи, связанные с выбранной сделкой.":"Внешняя запись недоступна."}</p></div><span class="crm-mode ${esc(mode)}">${mode==="demo"?"Демо":mode==="espo"?"API":"Отключено"}</span></div><div id="crm-body"></div>`;
 controls.innerHTML=`<div id="crm-send-box"><p id="crm-message" class="meta" role="status"></p><button class="secondary" id="crm-preview-retry" type="button" hidden>Повторить подготовку пакета</button><div class="crm-send-row"><span class="meta">Письмо клиенту не отправляется.</span><button class="primary" id="crm-send" type="button" disabled>Записать в CRM</button></div></div><div id="crm-receipts"></div>`;
 const body=panel.querySelector("#crm-body"), message=controls.querySelector("#crm-message"), receipts=controls.querySelector("#crm-receipts");
 const say=(value,error=false)=>{if(alive()){message.textContent=value;message.classList.toggle("error",error)}};
 if(mode==="off"||!account?.subscribed){body.textContent=!account?.subscribed?"Для отправки нужна активная подписка.":config?.crm?.reason||"Внешняя запись недоступна.";controls.hidden=true;return}
 body.innerHTML=`<div class="crm-select-row"><label for="crm-deal">Сделка<select id="crm-deal" aria-label="Сделка" disabled><option value="">Загружаю сделки…</option></select></label><button type="button" class="secondary crm-deals-retry" id="crm-load" hidden>Повторить загрузку</button></div>`;
 const deal=panel.querySelector("#crm-deal"), load=panel.querySelector("#crm-load"), retryPreview=controls.querySelector("#crm-preview-retry"), send=controls.querySelector("#crm-send");
 const sync=()=>{if(!alive())return;const dirty=field.value!==savedText;
   load.disabled=busy;deal.disabled=busy||!loaded||saveBusy;retryPreview.disabled=busy||!loaded||!deal.value||dirty||saveBusy||hasUnsavedTaskDates();
   send.disabled=busy||!deal.value||!preview||preview.version!==current.version||Boolean(preview.existing)||Boolean(preview.task_blocker)||dirty||saveBusy||hasUnsavedTaskDates();
   syncDraftTaskControls();updateDraftButton();
 };
 const clear=()=>{preview=null;retryPreview.hidden=true;sync()};
 const params=()=>({review_token:current.review_token,version:current.version,deal_id:deal.value});
 function drawHistory(){
  if(!alive())return;
  const relevant=rows.filter(x=>x.meeting_id===current.review_token||(mode==="demo"&&x.mode==="demo"&&x.deal_id===deal.value));
  receipts.replaceChildren();
  if(!relevant.length)return;
  const h=document.createElement("h4");h.textContent="Журнал записей";receipts.append(h);
  for(const row of relevant){
   const item=document.createElement("div");item.className="crm-receipt";
   const info=document.createElement("div");const name=document.createElement("strong");name.textContent=displayDealName(row.deal_name);
   const meta=document.createElement("p");meta.className="meta";meta.textContent=new Date(row.at*1000).toLocaleString("ru-RU")+" · "+(row.mode==="demo"?"Учебная CRM":"EspoCRM")+" · "+(row.status==="saved"?(row.mode==="espo"?"Протокол в Stream записан":"Протокол записан"):row.status==="unknown"?"Результат протокола неизвестен":"Запрос начат / результат неизвестен")+(row.external_id?" · ID "+row.external_id:"");
   info.append(name,meta);
   if(row.mode==="espo"&&row.status==="saved"){const note=recordLink("Note",row.external_id,"Открыть протокол Stream в CRM ↗");if(note)info.append(note)}
   if(row.tasks?.length){
     const count=row.tasks.filter(t=>t.status==="saved").length;
     const taskResults=document.createElement("details"), taskSummary=document.createElement("summary");taskResults.className="task-results";taskSummary.textContent=`Задачи: ${count} из ${row.tasks.length} созданы`;taskResults.append(taskSummary);info.append(taskResults);
     for(const t of row.tasks){
       const entry=document.createElement("div");entry.className="task-receipt";
       const title=document.createElement("strong");title.textContent=t.title;
       const status=document.createElement("span");status.className="meta";
       status.textContent=({saved:"Создана",unknown:"Результат неизвестен — проверить CRM",rejected:"CRM отклонила задачу — проверить права и поля",not_attempted:"Не отправлена",queued:"Ожидает / не отправлена",pending:"Запрос начат / результат неизвестен"}[t.status]||t.status)+(t.http_status?" · HTTP "+t.http_status:"")+(t.retry_count?" · повтор использован":"")+(t.external_id?" · ID "+t.external_id:"");
       entry.append(title,status);if(row.mode==="espo"&&t.status==="saved"){const link=recordLink("Task",t.external_id,"Открыть задачу ↗");if(link)entry.append(link)}taskResults.append(entry);
     }
   }
   item.append(info);
   if(row.mode==="espo"&&row.meeting_id===current.review_token&&row.status==="saved"&&row.tasks?.some(t=>t.status==="rejected"&&!t.retry_count)){
     const retry=document.createElement("button");retry.type="button";retry.className="secondary";retry.textContent="Посмотреть отклонённые задачи";item.append(retry);
     retry.onclick=async()=>{if(busy)return;busy=true;sync();retry.disabled=true;try{
       const result=await api("/api/crm/retry/preview",{operation:row.id});if(!alive())return;
       item.querySelector(".retry-preview")?.remove();const previewBox=document.createElement("div");previewBox.className="retry-preview";
       const p=document.createElement("p");p.className="meta";p.textContent="Будут отправлены только явно отклонённые задачи. Протокол и успешные/неопределённые задачи не повторятся.";previewBox.append(p);
       for(const t of result.tasks){const q=document.createElement("p");q.textContent=t.title+" · "+t.owner;previewBox.append(q)}
       if(result.task_blocker){const e=document.createElement("p");e.className="error";e.textContent=result.task_blocker;previewBox.append(e)}
       const confirm=document.createElement("button");confirm.type="button";confirm.className="primary";confirm.textContent="Повторить только эти задачи";confirm.disabled=Boolean(result.task_blocker);previewBox.append(confirm);item.append(previewBox);
       confirm.onclick=async()=>{if(busy||saveBusy||hasUnsavedTaskDates()||result.task_blocker)return;busy=true;writing=true;confirm.disabled=true;sync();try{const saved=await api("/api/crm/retry/send",{operation:row.id,fingerprint:result.fingerprint,confirmed:true});const count=saved.tasks.filter(t=>t.status==="saved").length;say(`Задачи: ${count} из ${saved.tasks.length} созданы. Протокол не дублирован.`,count!==saved.tasks.length);await refresh()}catch(e){say(e.message,true);await refresh()}finally{busy=false;writing=false;sync()}};
     }catch(e){say(e.message,true)}finally{busy=false;retry.disabled=false;sync()}};
   }
   if(row.mode==="demo"&&row.status==="saved"){
    const open=document.createElement("button");open.type="button";open.className="secondary";open.textContent="Открыть запись";
    open.onclick=async()=>{if(item.querySelector("pre")){item.querySelector("pre").remove();open.textContent="Открыть запись";return}open.disabled=true;try{const note=await api("/api/crm/note",{operation:row.id});if(!alive())return;const pre=document.createElement("pre");pre.textContent=note.demo_text;item.append(pre);open.textContent="Свернуть"}catch(e){say(e.message,true)}finally{open.disabled=false}};
    item.append(open);
   }else if(row.mode==="espo"&&row.status!=="saved"){
    const p=document.createElement("p");p.className="meta";p.textContent="Проверьте Stream сделки по ID операции "+row.id+". Повторная запись протокола заблокирована.";item.append(p);
    if(row.status==="unknown"&&row.meeting_id===current.review_token&&row.tasks?.every(t=>t.status==="not_attempted")){
     const toggle=document.createElement("button");toggle.type="button";toggle.className="secondary";toggle.textContent="Восстановить подтверждение";item.append(toggle);
     toggle.onclick=()=>{
      if(item.querySelector(".recovery-preview"))return;
      const box=document.createElement("div");box.className="retry-preview recovery-preview";const hint=document.createElement("p");hint.className="meta";hint.textContent="Если протокол уже появился в Stream, скопируйте ссылку на него или ID записи. Вектор проверит совпадение и отправит только задачи, которые ещё не отправлялись.";
      const input=document.createElement("input");input.type="text";input.placeholder="Ссылка на протокол или ID Note";input.setAttribute("aria-label","Ссылка на существующий протокол CRM");input.maxLength=400;
      const check=document.createElement("button");check.type="button";check.className="secondary";check.textContent="Проверить запись";const resultBox=document.createElement("div");box.append(hint,input,check,resultBox);item.append(box);toggle.hidden=true;
      input.addEventListener("input",()=>resultBox.replaceChildren());
      check.onclick=async()=>{
       if(busy||saveBusy||hasUnsavedTaskDates())return;const raw=input.value.trim(), match=raw.match(/#Note\/view\/([A-Za-z0-9_-]{1,80})$/u);const noteId=match?match[1]:raw;
       resultBox.replaceChildren();if(!/^[A-Za-z0-9_-]{1,80}$/u.test(noteId)){say("Укажите действительный ID записи Note.",true);return}
       busy=true;check.disabled=true;input.disabled=true;sync();say("Проверяю существующий протокол…");
       try{
        const result=await api("/api/crm/recovery/preview",{operation:row.id,note_id:noteId});if(!alive())return;
        const ok=document.createElement("p");ok.className="meta";ok.textContent="Протокол найден и совпадает с отправленным. Новая запись Stream не создаётся.";resultBox.append(ok);
        if(result.current_version!==result.version){const warning=document.createElement("p");warning.className="error";warning.textContent="После отправки протокола встреча была изменена. Ниже — исходный пакет задач с прежними сроками. Более поздние правки не отправятся. Подтвердите только если это подходит.";resultBox.append(warning)}
        for(const t of result.tasks){const task=document.createElement("p");task.textContent=t.title+(t.date_end?` · срок: ${t.date_end}`:" · без даты");resultBox.append(task)}
        const confirm=document.createElement("button");confirm.type="button";confirm.className="primary";confirm.textContent=result.tasks.length?`Восстановить и отправить задачи (${result.tasks.length})`:"Подтвердить сохранённый протокол";confirm.disabled=Boolean(result.task_blocker);resultBox.append(confirm);
        if(result.task_blocker){const err=document.createElement("p");err.className="error";err.textContent=result.task_blocker;resultBox.append(err)}
        confirm.onclick=async()=>{if(busy||saveBusy||hasUnsavedTaskDates()||result.task_blocker)return;busy=true;writing=true;confirm.disabled=true;input.disabled=true;check.disabled=true;sync();try{const saved=await api("/api/crm/recovery/send",{operation:row.id,note_id:noteId,fingerprint:result.fingerprint,confirmed:true});const count=saved.tasks.filter(t=>t.status==="saved").length;say(`Протокол подтверждён. Задачи: ${count} из ${saved.tasks.length} созданы.`,count!==saved.tasks.length);await refresh()}catch(e){say(e.message,true);await refresh()}finally{busy=false;writing=false;sync()}};
        say("Протокол подтверждён. Проверьте список оставшихся задач.")
       }catch(e){say(e.message,true)}finally{busy=false;check.disabled=false;input.disabled=false;sync()}
      }
     }
    }
   }
   receipts.append(item);
  }
 }
 async function refresh(){try{const history=await api("/api/crm/history");if(alive()){rows=history;drawHistory()}}catch(e){say(e.message,true)}}
 activeCRM={sync,activate:loadDeals,isWriting:()=>writing,afterSave(text){if(!alive())return;savedText=text;clear();if(field.value===savedText){say("Правки сохранены.");if(deal.value)loadPreview(true)}else say("Есть несохранённые изменения CRM.")}};
 field.addEventListener("input",()=>{clear();say("Сохраните правки черновика перед записью.")});
 deal.addEventListener("change",()=>{clear();drawHistory();if(deal.value)loadPreview();else say("Выберите сделку.")});
 async function loadDeals(){if(!alive()||busy||loaded)return;busy=true;clear();load.hidden=true;deal.replaceChildren(new Option("Загружаю сделки…",""));sync();say("Загружаю сделки…");try{const d=await api("/api/crm/deals");if(!alive())return;deal.replaceChildren(new Option("Выберите сделку",""));for(const item of d.deals)deal.add(new Option(displayDealName(item.name),item.id));loaded=true;say(d.deals.length?"Выберите сделку.":"Нет доступных сделок.");drawHistory()}catch(e){if(alive()){deal.replaceChildren(new Option("Не удалось загрузить сделки",""));load.hidden=false;say(e.message,true)}}finally{busy=false;sync()}}
 load.addEventListener("click",loadDeals);
 async function loadPreview(fromSave=false){if(!alive()||busy||!loaded||!deal.value||saveBusy&&!fromSave)return;if(hasUnsavedTaskDates()){say("Сохраните сроки задач перед записью.");return}if(field.value!==savedText){say("Сохраните правки черновика перед записью.");return}const request=params();busy=true;clear();sync();say("Подготавливаю запись…");try{const result=await api("/api/crm/preview",request);if(!alive()||current.version!==request.version||field.value!==savedText)return;const expected=activeDraftEditor?.streamText();
 const taskView=tasks=>JSON.stringify((tasks||[]).map(t=>[t.id,t.item_id,t.title,t.kind,t.owner,t.due,t.date_end,t.description]));
 if(expected!==result.text||taskView(activeDraftEditor?.tasks())!==taskView(result.tasks))throw Error("Протокол или задачи изменились. Откройте сохранённую проверку заново.");
 preview={...request,fingerprint:result.fingerprint,existing:result.existing,task_blocker:result.task_blocker};
 const tasks=result.tasks||[];
 send.textContent=tasks.length?`Записать протокол и задачи (${tasks.length})`:"Записать протокол";
 say(result.existing?(result.existing.status==="unknown"?"Подтверждение протокола потеряно. Если запись есть в Stream, восстановите подтверждение в журнале ниже.":"Протокол уже отправлялся. Отклонённые задачи можно повторить отдельно в журнале."):result.task_blocker||"Готово к записи в выбранную сделку.",Boolean(result.existing||result.task_blocker))
 }catch(e){say(e.message,true);if(alive())retryPreview.hidden=false}finally{busy=false;sync();if(alive()&&current.version!==request.version&&field.value===savedText&&deal.value)loadPreview(true)}}
 retryPreview.addEventListener("click",()=>loadPreview());
 send.addEventListener("click",async()=>{if(busy||!deal.value||!preview||preview.version!==current.version||preview.existing||preview.task_blocker||field.value!==savedText||saveBusy||hasUnsavedTaskDates())return;const request=preview;busy=true;writing=true;sync();say("Записываю итоги встречи…");try{const result=await api("/api/crm/send",{review_token:request.review_token,version:request.version,deal_id:request.deal_id,fingerprint:request.fingerprint,confirmed:true});if(!alive())return;clear();const tasks=result.tasks||[], count=tasks.filter(t=>t.status==="saved").length, incomplete=count!==tasks.length;
 say(result.status==="saved"?(result.version!==request.version?"В этой сделке уже сохранена предыдущая версия встречи. Новые записи не созданы.":tasks.length?`Протокол сохранён${mode==="espo"?" в Stream":""}. Задачи: ${count} из ${tasks.length} созданы.${incomplete?" Проверьте журнал: явно отклонённые задачи доступны для отдельного повтора.":""}`:"Протокол сохранён."):"CRM не подтвердила протокол. Задачи не отправлены. Проверьте карточку; повторная запись заблокирована.",result.status!=="saved"||incomplete);await refresh()}catch(e){say(e.message+" Проверьте журнал перед повтором.",true);await refresh()}finally{busy=false;writing=false;sync()}});
 refresh();loadDeals();sync();
}
