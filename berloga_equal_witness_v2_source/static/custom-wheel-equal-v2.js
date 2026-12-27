(function(){
  'use strict';
  const core=window.BerlogaCustomCore,storageKey='berloga.custom-wheel.v1';
  const input=$('customList'),canvas=$('customCanvas'),ctx=canvas.getContext('2d');
  const dialog=$('customResultDialog');
  let names=[],rotation=0,busy=false,history=[],storageAvailable=true,paintedNames=null,editTimer,focusBefore;
  let groups=[],oddsPage=0,paintBusy=false,paintVersion=0,faceReady=Promise.resolve();
  const chanceText=value=>value>0&&value<.000001?'<0,000001%':value.toLocaleString('ru-RU',{maximumFractionDigits:6})+'%';
  function renderOdds(){
    const query=$('customOddsSearch').value.trim().toLocaleLowerCase('ru-RU');
    const filtered=query?groups.filter(x=>x.key.includes(query)):groups;
    const pages=Math.max(1,Math.ceil(filtered.length/100));oddsPage=Math.max(0,Math.min(oddsPage,pages-1));
    const host=$('customOddsRows'),fragment=document.createDocumentFragment();host.replaceChildren();
    for(const item of filtered.slice(oddsPage*100,oddsPage*100+100)){
      const row=document.createElement('tr');
      for(const value of [item.name,item.count.toLocaleString('ru-RU'),chanceText(item.chance)]){const cell=document.createElement('td');cell.textContent=value;row.append(cell);}
      fragment.append(row);
    }
    host.append(fragment);$('customOddsEmpty').hidden=filtered.length>0;
    $('customOddsSummary').textContent=`Участников: ${groups.length.toLocaleString('ru-RU')} · Секторов: ${names.length.toLocaleString('ru-RU')}`;
    $('customOddsPage').textContent=`Страница ${oddsPage+1} из ${pages}`;
    $('customOddsPrev').disabled=oddsPage===0;$('customOddsNext').disabled=oddsPage>=pages-1;
  }
  function updateOdds(){groups=core.summarize(names);oddsPage=0;renderOdds();}
  function save(){
    try{localStorage.setItem(storageKey,JSON.stringify({raw:input.value,duration:Number($('customDuration').value),remove:$('customRemove').checked,history}));}
    catch{storageAvailable=false;}
    $('customStorage').textContent=storageAvailable?'Список и результаты сохраняются в этом браузере.':'Сохранение в этом браузере недоступно. Скопируй список перед закрытием.';
  }
  function renderHistory(){
    const host=$('customHistory');host.replaceChildren();
    for(const item of history){
      const row=document.createElement('li'),text=document.createElement('strong'),meta=document.createElement('span');
      text.textContent=item.name;meta.textContent=new Date(item.at).toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'})+' · из '+item.count;
      row.append(text,meta);host.append(row);
    }
    $('customHistoryEmpty').hidden=history.length>0;
    $('customClearHistory').disabled=busy||!history.length;
  }
  function lock(value){
    busy=value;for(const e of [input,$('customDuration'),$('customRemove'),$('customClear'),$('customExample')])e.disabled=value;
    $('customSpin').disabled=value||paintBusy||!names.length;
    $('customShuffle').disabled=value||names.length<2;
    window.dispatchEvent(new CustomEvent('berloga-wheel-busy',{detail:value}));
    $('customStage').classList.toggle('is-spinning',value);
    $('customStage').setAttribute('aria-busy',String(value));
    renderHistory();
  }
  function paint(){
    if(names!==paintedNames){
      paintedNames=names;const pool=names,version=++paintVersion;
      paintBusy=true;$('customSpin').disabled=true;
      faceReady=(async()=>{
        const face=document.createElement('canvas');face.width=face.height=1200;
        const fc=face.getContext('2d'),center=600,r=572,count=Math.max(pool.length,1),slice=2*Math.PI/count;
        fc.save();fc.translate(center,center);
        for(let i=0;i<count;i++){
          if(i&&i%1000===0){await new Promise(resolve=>requestAnimationFrame(resolve));if(version!==paintVersion)return;}
          const start=-Math.PI/2+i*slice,end=start+slice;
          fc.beginPath();fc.moveTo(0,0);fc.arc(0,0,r,start,end);fc.closePath();
          fc.fillStyle=pool.length?palette[i%palette.length]:'#263348';fc.fill();
          if(count<=2500){fc.strokeStyle='#1c173050';fc.lineWidth=count>100?.65:1.5;fc.stroke();}
          if(pool.length&&count<=250){fc.save();fc.clip();drawRadialName(fc,pool[i],start+slice/2,r,slice*r*.65,count);fc.restore();}
        }
        fc.beginPath();fc.arc(0,0,r,0,Math.PI*2);fc.strokeStyle='#ffdfa8';fc.lineWidth=10;fc.stroke();
        if(!pool.length){fc.fillStyle='#c8c0da';fc.font='600 35px Segoe UI';fc.textAlign='center';fc.fillText('ДОБАВЬ СВОЙ СПИСОК',0,120);}
        fc.restore();if(version!==paintVersion)return;
        ctx.clearRect(0,0,1200,1200);ctx.drawImage(face,0,0);
      })().catch(()=>{$('customListError').textContent='Браузеру не хватило ресурсов для отрисовки. Сократи список.';names=[];updateOdds();}).finally(()=>{
        if(version===paintVersion){paintBusy=false;$('customSpin').disabled=busy||!names.length;}
      });
    }
    canvas.style.transform=`rotate(${rotation}rad)`;
  }
  function updateList({reset=true,persist=true}={}){
    clearTimeout(editTimer);
    try{
      const parsed=core.parseList(input.value);names=parsed.names;
      $('customListError').textContent='';
      $('customListHint').textContent=names.length>250?'Каждая строка — отдельный сектор. Все ники и их шансы показаны ниже.':'Каждая строка — отдельный сектор. Повторы увеличивают шанс ника.';
      $('customCount').textContent=names.length;
      $('customChance').textContent=names.length?chanceText(100/names.length):'—';updateOdds();
      if(reset){rotation=0;$('customLastResult').hidden=true;$('customStatus').textContent=names.length?'Всё готово. Можно крутить.':'Вставь список: один пункт на строку.';}
      paint();$('customSpin').disabled=busy||paintBusy||!names.length;
      $('customShuffle').disabled=busy||names.length<2;
      if(persist)save();
      return true;
    }catch(error){
      names=[];rotation=0;paint();updateOdds();$('customCount').textContent='0';$('customChance').textContent='—';
      $('customSpin').disabled=true;$('customListError').textContent=error.message;$('customLastResult').hidden=true;
      $('customShuffle').disabled=true;
      $('customStatus').textContent='Исправь список, чтобы запустить колесо.';
      return false;
    }
  }
  function closeResult(){if(dialog.open)dialog.close();}
  let priorBodyOverflow='';
  function exitWideView(){
    $('main').classList.remove('custom-focus');document.body.style.overflow=priorBodyOverflow;
    $('customFullscreen').querySelector('span').textContent='На весь экран';
  }
  async function fullscreenCustom(){
    if($('main').classList.contains('custom-focus')){exitWideView();return;}
    if(document.fullscreenElement){await document.exitFullscreen?.();return;}
    try{
      if(!$('main').requestFullscreen)throw Error('Fullscreen unavailable');
      await $('main').requestFullscreen();
    }catch{
      // Embedded browsers can deny the native API; the same controls still expand within the window.
      priorBodyOverflow=document.body.style.overflow;document.body.style.overflow='hidden';
      $('main').classList.add('custom-focus');$('customFullscreen').querySelector('span').textContent='Свернуть';
    }
  }
  function showResult(winner,count,tickets){
    $('customWinner').textContent=winner;$('customResultMeta').textContent=`Секторов ника: ${tickets} из ${count} · Шанс: ${chanceText(100*tickets/count)}`;
    $('customResultAgain').disabled=!names.length;
    focusBefore=document.activeElement;
    dialog.showModal();$('customResultAgain').focus();
  }
  async function spinCustom(){
    if(busy)return;
    closeResult();
    if(!updateList({reset:false})||!names.length)return;
    const seconds=Number($('customDuration').value);
    if(!Number.isInteger(seconds)||seconds<3||seconds>60){$('customStatus').textContent='Длительность — целое число от 3 до 60 секунд.';$('customDuration').focus();return;}
    input.value=names.join('\n');
    const pool=names.slice(),remove=$('customRemove').checked;
    let chosen,fairProof;
    lock(true);$('customStatus').textContent='Регистрируем список в Telegram. Ждём будущий выпуск drand: не раньше +15 секунд от регистрации…';
    try{
      const response=await fetch('/api/equal/custom',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Requested-With':'BerlogaStudio'},body:JSON.stringify({names:pool,remove,duration:seconds,request_id:crypto.randomUUID()})});
      const data=await response.json();if(!response.ok)throw Error(data.detail||(response.status===401?'Для официального ролла войди в студию.':'Не удалось провести проверяемый ролл'));
      chosen=data.chosen;fairProof=data.fair;
      if(!Number.isInteger(chosen)||chosen<0||chosen>=pool.length)throw Error('Неверный результат сервера');
    }catch(error){lock(false);$('customStatus').textContent=error.message;return;}
    lock(true);$('customLastResult').hidden=true;$('customStatus').textContent='Колесо крутится…';
    try{
      await faceReady;
      const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches;
      const style=chooseWheelMotion(),startRotation=rotation;
      const end=core.rotationPlan(chosen,pool.length,rotation,style.reverse,8+style.extraTurns);
      const curve=createMotionCurve(seconds,style),duration=reduced?350:seconds*1000,start=performance.now();
      await new Promise(resolve=>{function frame(now){
        const progress=Math.min(1,(now-start)/duration);
        rotation=reduced?end:startRotation+(end-startRotation)*curve(progress);
        paint();if(progress<1)requestAnimationFrame(frame);else resolve();
      }requestAnimationFrame(frame);});
      rotation=end;paint();
      const winner=pool[chosen];
      const winnerKey=core.nameKey(winner),tickets=pool.filter(x=>core.nameKey(x)===winnerKey).length;
      history.unshift({name:winner,count:pool.length,tickets,at:Date.now(),fair:fairProof});history=history.slice(0,20);
      $('customLastWinner').textContent=winner;$('customLastResult').hidden=false;
      $('customStatus').textContent=remove?(pool.length===1?'Список закончился. Добавь новые пункты для следующего ролла.':'Победитель выбран. Перед следующим роллом он будет убран из колеса.'):'Победитель выбран. Можно крутить ещё раз.';
      // Preserve the stopped wheel for review; apply the reduced pool at the next spin or edit.
      if(remove){
        names=pool.filter((_,i)=>i!==chosen);input.value=names.join('\n');updateOdds();
        $('customCount').textContent=names.length;$('customChance').textContent=names.length?chanceText(100/names.length):'—';
      }
      save();renderHistory();
      if(activeTab==='custom'){showResult(winner,pool.length,tickets);burstConfetti();}
      else toast('Своё колесо завершило ролл. Результат сохранён во вкладке.');
      document.dispatchEvent(new CustomEvent('berloga-fair-result',{detail:fairProof}));
    }catch(error){$('customStatus').textContent='Не удалось завершить ролл. Попробуй ещё раз.';}
    finally{lock(false);}
  }
  $('customOddsSearch').addEventListener('input',()=>{oddsPage=0;renderOdds();});
  $('customOddsPrev').addEventListener('click',()=>{oddsPage--;renderOdds();});
  $('customOddsNext').addEventListener('click',()=>{oddsPage++;renderOdds();});
  input.addEventListener('input',()=>{clearTimeout(editTimer);editTimer=setTimeout(()=>updateList(),180);});
  $('customDuration').addEventListener('change',save);$('customRemove').addEventListener('change',save);
  $('customSpin').addEventListener('click',spinCustom);
  $('customShuffle').addEventListener('click',()=>{
    if(busy||!updateList({reset:false}))return;
    input.value=core.shuffle(names).join('\n');updateList();
    $('customStatus').textContent='Секторы перемешаны. Повторы и шансы сохранены.';
  });
  $('customExample').addEventListener('click',()=>{if(input.value.trim()&&!confirm('Заменить текущий список примером?'))return;input.value='Медведь 🐻\nКит 🐳\nДракон 🐉\nЛиса 🦊\nПанда 🐼\nЕнот 🦝';updateList();});
  $('customClear').addEventListener('click',()=>{if(!input.value.trim()||confirm('Очистить список своего колеса?')){input.value='';updateList();input.focus();}});
  $('customClearHistory').addEventListener('click',()=>{if(confirm('Очистить последние результаты своего колеса?')){history=[];save();renderHistory();}});
  $('customResultClose').addEventListener('click',closeResult);
  $('customResultAgain').addEventListener('click',spinCustom);
  $('customFullscreen').addEventListener('click',fullscreenCustom);
  document.addEventListener('fullscreenchange',()=>{$('customFullscreen').querySelector('span').textContent=document.fullscreenElement?'Свернуть':'На весь экран';});
  dialog.addEventListener('close',()=>{if(focusBefore?.isConnected)focusBefore.focus();});
  document.addEventListener('keydown',e=>{
    if(activeTab!=='custom'||e.defaultPrevented||dialog.open)return;
    if(e.code==='Escape'&&$('main').classList.contains('custom-focus')){e.preventDefault();exitWideView();return;}
    if(['INPUT','TEXTAREA','SELECT','BUTTON'].includes(document.activeElement?.tagName))return;
    if(e.code==='Space'){e.preventDefault();spinCustom();}
    if(e.code==='KeyF'){e.preventDefault();fullscreenCustom();}
  });
  try{
    const data=JSON.parse(localStorage.getItem(storageKey)||'null');
    if(data&&typeof data.raw==='string'){
      core.parseList(data.raw);input.value=data.raw;
      if(Number.isInteger(data.duration)&&data.duration>=3&&data.duration<=60)$('customDuration').value=data.duration;
      $('customRemove').checked=data.remove===true;
      if(Array.isArray(data.history))history=data.history.filter(x=>x&&typeof x.name==='string'&&[...x.name].length<=100&&Number.isInteger(x.count)&&x.count>=1&&x.count<=4294967296&&Number.isFinite(x.at)&&x.at>0).slice(0,20);
    }
  }catch{storageAvailable=false;}
  window.BerlogaWheel={
    isBusy:()=>busy,
    raw:()=>input.value,
    importList:raw=>{if(busy)throw Error('Дождись остановки колеса.');core.parseList(raw);input.value=raw;updateList();}
  };
  updateList();renderHistory();
})();
