(()=>{
 'use strict';
 function boot(){
 let last=null;
 const bar=document.createElement('section');bar.className='fair-info';
 bar.style.cssText='padding:14px 18px;margin:12px 0 20px;border:1px solid #e6ca8d66;border-radius:14px;background:#1a303d;color:#dcece3;font:13px/1.6 system-ui';
 const title=document.createElement('strong');title.textContent='Проверяемые роллы · один участник — один шанс';
 const text=document.createElement('div');text.textContent='Список регистрируется HelperBerloga в @bearlogaroll. Раунд определяется автоматически от времени Telegram (+15 секунд). Наблюдатель работает на этом же сервере. Вести официальный ролл может авторизованный организатор; проверять результат — любой зритель.';
 const link=document.createElement('a');link.textContent='Публичные фиксации, отмены и результаты';link.href='/fair-v2';link.target='_blank';link.rel='noopener';link.style.color='#ffe2a8';
 bar.append(title,text,link);document.querySelector('.workspace-header,.public-header')?.after(bar);
 function display(fair){
  if(!fair)return;last=fair;
  for(const id of ['customResultMeta','wheelStatus']){
   const target=document.getElementById(id);if(!target)continue;
   target.parentElement.querySelector('.fair-proof-link')?.remove();
   const a=document.createElement('a');a.className='fair-proof-link';a.href=fair.url;a.target='_blank';a.rel='noopener';a.textContent='🔎 Проверить ролл #'+fair.id+' · скачать данные';a.style.cssText='display:block;margin:10px 0;color:#ffe2a8;font-size:13px';target.after(a);
  }
 }
 function visual(fair){if(!fair?.event_id)return;fetchOriginal('/api/equal/'+fair.event_id+'/visual-done',{method:'POST',credentials:'same-origin',headers:{'X-Requested-With':'BerlogaStudio'}}).catch(()=>{})}
 document.addEventListener('berloga-fair-result',e=>{display(e.detail);visual(e.detail)});
 const fetchOriginal=window.fetch;
 window.fetch=async(...args)=>{
  const response=await fetchOriginal(...args);
  const path=typeof args[0]==='string'?args[0]:args[0]?.url||'';
  if(response.ok&&/\/api\/(roll|draws\/\d+\/(reroll|confirmation\/start|elimination\/step\/(start|complete)))(?:\?|$)/.test(path)){
   try{
    const data=await response.clone().json(),prior=last;
    if(/elimination\/step\/complete/.test(path)&&prior?.kind==='elimination')visual(prior);
    if(data.fair)display({...data.fair,draw_id:data.state?.draw?.id});
    const confirmation=path.match(/draws\/(\d+)\/confirmation\/start/);
    if(confirmation&&last&&String(last.draw_id)===confirmation[1])visual(last);
   }catch{}
  }
  return response;
 };
 // Extra motion curves affect only the rotation, never the committed chosen index.
 if(typeof wheelMotionStyles!=='undefined'){
  const styles=[
   ['comet','КОМЕТА',false,4,[[0,.1],[.12,3.8],[.44,2.7],[.7,1.1],[.88,.18],[1,.0001]]],
   ['pendulum','ПУЛЬС',false,2,[[0,.2],[.16,2],[.32,.5],[.47,2.6],[.63,.8],[.77,1.8],[.92,.1],[1,.0001]]],
   ['glacier','ЛЕДЯНОЙ ФИНИШ',false,0,[[0,.15],[.1,2.5],[.3,1.7],[.55,.65],[.72,.22],[.9,.05],[1,.0001]]],
   ['boomerang','ОБРАТНАЯ КОМЕТА',true,4,[[0,.2],[.18,3.5],[.5,2.5],[.72,.8],[.9,.08],[1,.0001]]],
   ['double-turbo','ДВОЙНОЕ ТУРБО',false,6,[[0,.4],[.08,4],[.29,3.1],[.44,.2],[.56,3.7],[.72,2.3],[.9,.12],[1,.0001]]],
   ['orbit','ОРБИТА',true,3,[[0,.1],[.2,1.9],[.4,2.8],[.65,1.4],[.82,.35],[.94,.07],[1,.0001]]],
   ['silk','ШЁЛКОВАЯ ОСТАНОВКА',false,1,[[0,.2],[.16,2.2],[.35,2.2],[.55,1.4],[.75,.5],[.9,.12],[1,.0001]]],
   ['northern','СЕВЕРНОЕ СИЯНИЕ',false,3,[[0,.1],[.14,2.4],[.3,.7],[.46,2.8],[.62,1.1],[.75,2],[.9,.16],[1,.0001]]]
  ];
  for(const [id,title,reverse,extraTurns,speed] of styles)wheelMotionStyles.push({id,title,reverse,extraTurns,speed,phases:[[0,title,'Набираем ход…'],[.6,'ФИНАЛЬНЫЙ УЧАСТОК','Колесо замедляется…'],[.9,'ПОСЛЕДНИЕ СЕКТОРА','Результат определён проверяемым алгоритмом.']]});
 }
 }
 if(document.readyState==='complete')boot();else document.addEventListener('DOMContentLoaded',boot,{once:true});
})();
