(() => {
  const root=document.getElementById('assistant'); if(!root) return;
  const form=document.getElementById('chatForm'), input=document.getElementById('chatInput');
  const box=document.getElementById('chatBox'), send=document.getElementById('sendBtn');
  const notice=document.getElementById('assistantNotice');
  const t=window.KSMi18n.t, key='ksm.assistant.'+root.dataset.user;
  const welcome=document.getElementById('assistantWelcome')?.cloneNode(true);
  let history=[],busy=false;
  function store(){try{sessionStorage.setItem(key,JSON.stringify(history.slice(-12)));}catch(_) {}}
  function add(role,text){
    document.getElementById('assistantWelcome')?.remove();
    const article=document.createElement('article');article.className='assistant-message '+role;
    const label=document.createElement('strong');label.textContent=role==='user'?t('Вы'):t('Помощник');
    const body=document.createElement('div');if(role==='assistant')window.KSMFormat.render(body,text);else body.textContent=text;article.append(label,body);box.append(article);box.scrollTop=box.scrollHeight;
  }
  try{const saved=JSON.parse(sessionStorage.getItem(key)||'[]');if(Array.isArray(saved))history=saved.filter(x=>x&&['user','assistant'].includes(x.role)&&typeof x.text==='string').slice(-12);history.forEach(x=>add(x.role,x.text));}catch(_){}
  function safeLink(item){const a=document.createElement('a');a.textContent=item.title||item.label||'';if(typeof item.url==='string'&&/^\/(?!\/)/.test(item.url))a.href=item.url;return a;}
  function renderContext(data){
    document.getElementById('assistantContextHint').hidden=true;
    const facts=document.getElementById('assistantFacts');facts.replaceChildren(...(data.facts||[]).map(f=>{const a=safeLink(f),b=document.createElement('b'),label=document.createElement('span');label.textContent=f.label;b.textContent=String(f.value??'—');a.replaceChildren(label,b);return a;}));
    const sources=document.getElementById('assistantSources');sources.replaceChildren(...(data.sources||[]).map(s=>{const p=document.createElement('p'),b=document.createElement('strong'),span=document.createElement('span');b.textContent=s.title;span.textContent=s.value;p.append(b,span);return p;}));
    const actions=document.getElementById('assistantActions');actions.replaceChildren(...(data.actions||[]).map(safeLink));
    document.getElementById('assistantMode').textContent=data.mode==='ai_gemini'?t('Ответ Gemini'):t('Локальный разбор');
  }
  async function submit(text){
    if(busy||!text.trim())return;busy=true;send.disabled=true;input.disabled=true;notice.hidden=true;
    add('user',text);const prior=history.slice(-8);history.push({role:'user',text});store();
    const waiting=document.createElement('p');waiting.className='assistant-waiting';waiting.textContent=t('Проверяю данные…');box.append(waiting);box.scrollTop=box.scrollHeight;
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),35000);
    try{
      const response=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:text,history:prior}),signal:controller.signal});
      if(response.redirected)throw new Error(t('Войдите в приложение заново.'));
      const data=await response.json();if(!response.ok)throw new Error(data.error||t('Не удалось получить ответ.'));
      add('assistant',data.reply);history.push({role:'assistant',text:data.reply,mode:data.mode});history=history.slice(-12);store();input.value='';
      if(data.tool_draft)root.dispatchEvent(new CustomEvent('assistant-draft',{detail:data.tool_draft}));
      renderContext(data);if(data.notice){notice.textContent=data.notice;notice.hidden=false;}
    }catch(error){notice.textContent=error.name==='AbortError'?t('Ответ задерживается. Вопрос сохранён — попробуйте ещё раз.'):error.message;notice.hidden=false;input.value=text;}
    finally{clearTimeout(timer);waiting.remove();busy=false;send.disabled=false;input.disabled=false;input.focus({preventScroll:true});}
  }
  form.addEventListener('submit',e=>{e.preventDefault();submit(input.value.trim());});
  input.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();form.requestSubmit();}});
  root.addEventListener('click',event=>{const button=event.target.closest('[data-assistant-prompt]');if(button)submit(button.dataset.assistantPrompt);});
  document.getElementById('clearChat').addEventListener('click',()=>{if(busy)return;history=[];store();box.replaceChildren(...(welcome?[welcome.cloneNode(true)]:[]));document.getElementById('assistantContextHint').hidden=false;document.getElementById('assistantFacts').replaceChildren();document.getElementById('assistantSources').replaceChildren();document.getElementById('assistantActions').replaceChildren();notice.hidden=true;input.focus();});
})();
