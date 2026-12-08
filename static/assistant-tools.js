(() => {
  const root=document.getElementById('assistant'), box=document.getElementById('assistantDrafts');
  if(!root||!box)return;
  const t=window.KSMi18n.t, notice=document.getElementById('assistantToolNotice');
  const kinds={purchase:'Черновик закупки',threshold:'Изменение порога',receipt:'Приход товара',expense:'Расход товара',photos:'Проверка недостающих фото',sync:'Обновление заказов'};
  let busy=false;
  function elem(tag,text){const node=document.createElement(tag);if(text!==undefined)node.textContent=String(text);return node;}
  function link(title,url){const node=elem('a',title);if(typeof url==='string'&&/^\/(?![\/\\])/.test(url))node.href=url;return node;}
  async function api(path,body){
    const token=document.querySelector('meta[name="csrf-token"]')?.content;
    const response=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':token||''},body:JSON.stringify(body)}:{});
    if(response.redirected)throw new Error(t('Войдите в приложение заново.'));
    let data;try{data=await response.json();}catch(_){throw new Error(t('Не удалось выполнить действие.'));}
    if(!response.ok)throw new Error(data.error||t('Не удалось выполнить действие.'));
    return data;
  }
  function table(headers,rows){const wrap=elem('div'),table=elem('table');wrap.className='assistant-table-wrap';table.className='table';const head=elem('tr');headers.forEach(h=>head.append(elem('th',t(h))));table.append(head);rows.forEach(values=>{const tr=elem('tr');values.forEach(v=>tr.append(elem('td',v??'—')));table.append(tr);});wrap.append(table);return wrap;}
  async function history(){try{const data=await api('/api/assistant/history');const area=document.getElementById('assistantToolHistory');area.replaceChildren(table(['Действие','Статус','Дата'],data.events.map(x=>[x.kind,x.event,new Intl.DateTimeFormat(window.KSMi18n.locale,{dateStyle:'short',timeStyle:'short'}).format(new Date(x.at))])));}catch(error){notice.textContent=error.message;}}
  function render(draft,fresh=true){
    document.getElementById('assistant-draft-'+draft.id)?.remove();
    for(const old of box.querySelectorAll('.assistant-draft[data-status="done"]'))old.open=false;
    const card=elem('details');card.className='assistant-draft';card.id='assistant-draft-'+draft.id;card.dataset.status=draft.status;card.open=fresh||draft.status==='pending';
    if(fresh||draft.status==='pending')root.querySelector('.assistant-toolbox').open=true;
    card.append(elem('summary',t(kinds[draft.kind]||'Действие помощника')+' · '+draft.status_label));
    const p=draft.payload;
    if(draft.kind==='purchase'){
      card.append(table(['SKU','Товар','Доступно','Ожидается','Порог остатка','Количество'],p.items.map(x=>[x.sku,x.name,x.available,x.incoming,x.threshold,x.qty])));
      card.append(elem('p',t('Карточек с неподтверждённым складом исключено:')+' '+p.unconfirmed));
      if(p.unconfirmed)card.append(link(t('Подтвердить физический остаток'),'/management/products'));
      if(!p.items.length)card.append(elem('p',t('Список закупки пуст. Проверьте подтверждённые остатки и пороги.')));
      card.append(link(t('Скачать CSV'),'/api/assistant/drafts/'+draft.id+'/export.csv'));
    }else if(draft.kind==='threshold'||draft.kind==='receipt'||draft.kind==='expense'){
      card.append(elem('p',p.name+' · SKU '+p.sku));
      card.append(table(['Было','Станет'],[[p.before,p.after]]));
      if(draft.kind==='expense')card.append(elem('p',p.reason));
      if(draft.kind==='receipt'){
        card.append(table(['Количество','Закупочная цена'],p.lines.map(x=>[x.qty,x.unit_cost+' ₸'])));
        card.append(elem('p',t('Стоимость принимаемой поставки:')+' '+p.total_cost+' ₸'));
      }
    }else if(draft.kind==='photos')card.append(elem('p',t('Подтверждённых товаров в очереди:')+' '+p.eligible));
    else card.append(elem('p',t('Будет запрошено обновление заказов через API. Паузы Kaspi сохраняются.')));
    if(draft.result){card.append(elem('p',draft.result.message));if(draft.result.url)card.append(link(t('Посмотреть результат'),draft.result.url));}
    if(draft.status==='pending'){
      card.append(elem('p',t('Предпросмотр действует до:')+' '+new Intl.DateTimeFormat(window.KSMi18n.locale,{dateStyle:'short',timeStyle:'short'}).format(new Date(draft.expires_at))));
      const confirm=elem('button',t(draft.kind==='purchase'?'Сохранить черновик':'Подтвердить действие'));confirm.type='button';confirm.className='btn btn-primary';
      const cancel=elem('button',t('Отменить'));cancel.type='button';cancel.className='btn btn-outline-secondary';
      for(const [button,action] of [[confirm,'confirm'],[cancel,'cancel']])button.addEventListener('click',async()=>{
        if(busy)return;busy=true;confirm.disabled=cancel.disabled=true;notice.textContent='';
        try{const result=await api('/api/assistant/drafts/'+draft.id+'/'+action,action==='confirm'?{confirm:true}:{});render(result.draft);}
        catch(error){notice.textContent=error.message;confirm.disabled=cancel.disabled=false;}
        finally{busy=false;}
      });
      card.append(confirm,cancel);
    }
    box.prepend(card);history();
  }
  root.addEventListener('click',async event=>{
    const button=event.target.closest('[data-prepare-tool]');if(!button||busy)return;
    busy=true;button.disabled=true;notice.textContent='';
    const kind=button.dataset.prepareTool,params={};
    if(kind==='threshold'||kind==='receipt'||kind==='expense')params.sku=document.getElementById('assistantSku').value.trim();
    if(kind==='threshold')params.value=document.getElementById('assistantThreshold').value;
    if(kind==='receipt')params.qty=document.getElementById('assistantReceiptQty').value;
    if(kind==='expense'){params.qty=document.getElementById('assistantExpenseQty').value;params.reason=document.getElementById('assistantExpenseReason').value;}
    try{const result=await api('/api/assistant/prepare',{kind,params});render(result.draft);}
    catch(error){notice.textContent=error.message;}
    finally{busy=false;button.disabled=false;}
  });
  root.addEventListener('assistant-draft',event=>render(event.detail));
  const insights=document.getElementById('assistantInsights');
  async function insight(button,path,body,renderResult){
    if(busy)return;busy=true;button.disabled=true;notice.textContent='';
    try{const data=await api(path,body);insights.replaceChildren();renderResult(data);}
    catch(error){notice.textContent=error.message;}finally{busy=false;button.disabled=false;}
  }
  document.getElementById('assistantPriceQuote').addEventListener('click',event=>{
    const body={sku:document.getElementById('assistantSku').value.trim()};
    root.querySelectorAll('[data-cost]').forEach(input=>body[input.dataset.cost]=input.value);
    insight(event.currentTarget,'/api/assistant/price-quote',body,({quote:q})=>{
      insights.append(elem('h3',t('Предложение цены')+' · '+q.sku));
      insights.append(table(['Затраты','Безубыточность','Предложение цены'],[[q.fixed_cost+' ₸',q.break_even+' ₸',q.suggested_price+' ₸']]));
      insights.append(elem('p',q.notice));
    });
  });
  document.getElementById('assistantDaily').addEventListener('click',event=>insight(event.currentTarget,'/api/assistant/daily',null,({summary:s})=>{
    insights.append(elem('h3',t('Ежедневная сводка')+' · '+s.day+' · '+s.timezone));
    insights.append(table(['Заказы созданы','Позиций','Сумма заказов'],[[s.orders_created.count,s.orders_created.lines,s.orders_created.amount+' ₸']]));
    insights.append(elem('p',t('Подтверждённый склад')+': '+s.confirmed_local_products+'; '+t('Без подтверждения')+': '+s.unconfirmed_local_products));
    insights.append(table(['Источник','Статус','Последнее успешное обновление'],Object.entries(s.channels).map(([k,v])=>[k,t(v.state),v.last_success_at])));
    insights.append(elem('p',s.notice));
  }));
  document.getElementById('assistantCatalogAudit').addEventListener('click',event=>insight(event.currentTarget,'/api/assistant/catalog-audit',null,({audit:a})=>{
    insights.append(elem('h3',t('Сверка источников')));
    insights.append(table(['Локальные карточки','SKU в XML','Вне XML','Без SKU'],[[a.local_cards,a.catalog_offers,a.local_outside_catalog,a.local_without_sku]]));
    insights.append(elem('p','XML: '+(a.catalog_source_date||'—')));
    insights.append(elem('p',a.explanation));
    insights.append(table(['Фото в кеше','Нет фото','Внешние фото без проверки'],[[a.photos.cached||0,a.photos.missing||0,a.photos.external_unverified||0]]));
  }));
  history();
  api('/api/assistant/drafts').then(data=>data.drafts.slice().reverse().forEach(draft=>render(draft,false))).catch(error=>{notice.textContent=error.message;});
})();
