const zone=$("drop");
let importing=false;
async function importMeeting(file){
 if(!account?.subscribed||!file||running||importing)return;
 const ext=file.name.split(".").pop().toLowerCase();
 if(!["pdf","docx","txt","md","srt","vtt"].includes(ext)||file.size>2097152)return setMessage("Выберите PDF, TXT, DOCX, MD, SRT или VTT до 2 МБ.",true);

 importing=true;running=true;updateInput();setMessage("Читаем файл…");
 try{
 const bytes=new Uint8Array(await file.arrayBuffer());let binary="";
 for(let i=0;i<bytes.length;i+=16384)binary+=String.fromCharCode(...bytes.subarray(i,i+16384));
 const d=await api("/api/import",{ext,content:btoa(binary),synthetic:true});
 invalidateReport();$("transcript").value=d.text;$("filename").textContent=file.name;
 setMessage("Файл прочитан. Проверьте текст перед анализом.");
 }catch(e){setMessage(e.message+" Предыдущий текст сохранён.",true);}
 finally{running=false;importing=false;updateInput()}
}
$("file").onchange=e=>{const f=e.target.files[0];e.target.value="";importMeeting(f)};
zone.ondragover=e=>{e.preventDefault();zone.classList.add("over")};
zone.ondragleave=()=>zone.classList.remove("over");
zone.ondrop=e=>{e.preventDefault();zone.classList.remove("over");if(e.dataTransfer.files.length===1)importMeeting(e.dataTransfer.files[0]);else setMessage("Выберите один файл.",true)};
$("show-demo").onclick=()=>{if(!account?.subscribed||!config||running||!config.examples.length)return;const e=config.examples[demoIndex%config.examples.length];demoIndex++;loadExample(e.id);$("show-demo").textContent="Следующий пример";$("transcript").focus()};
