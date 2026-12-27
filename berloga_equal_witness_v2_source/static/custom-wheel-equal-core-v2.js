/* Pure list and probability logic shared with the regression tests. */
(function(root){
  'use strict';
  function parseList(raw){
    if(typeof raw!=='string')throw Error('Вставь список текстом.');
    const names=[],seen=new Set();
    for(const line of raw.split(/\r\n?|\n/)){
      const name=line.trim().normalize('NFC');
      if(!name)continue;
      if([...name].length>100)throw Error('Один пункт — не длиннее 100 символов.');
      const key=nameKey(name);if(!seen.has(key)){seen.add(key);names.push(name);}
    }
    return{names};
  }
  const nameKey=name=>name.normalize('NFC').toLocaleLowerCase('ru-RU');
  function summarize(names){
    const grouped=new Map();
    for(const name of names){const key=nameKey(name),item=grouped.get(key);if(item)item.count++;else grouped.set(key,{name,key,count:1});}
    return Array.from(grouped.values(),item=>({...item,chance:100*item.count/names.length})).sort((a,b)=>b.count-a.count);
  }
  function randomIndex(count,next){
    if(!Number.isInteger(count)||count<1||count>4294967296)throw Error('Некорректное число секторов.');
    const read=next||(()=>root.crypto.getRandomValues(new Uint32Array(1))[0]);
    const limit=Math.floor(4294967296/count)*count;
    let value;
    do{value=read();if(!Number.isInteger(value)||value<0||value>4294967295)throw Error('Источник случайности недоступен.');}while(value>=limit);
    return value%count;
  }
  function rotationPlan(index,count,current,reverse,turns){
    const tau=2*Math.PI,target=-(index+.5)*tau/count,mod=((current%tau)+tau)%tau;
    const delta=reverse?-(((mod-target)%tau+tau)%tau):(((target-mod)%tau+tau)%tau);
    return current+(reverse?-1:1)*tau*turns+delta;
  }
  function shuffle(names,next){
    const result=names.slice();let values=new Uint32Array(256),offset=values.length;
    const read=next||(()=>{if(offset===values.length){root.crypto.getRandomValues(values);offset=0;}return values[offset++];});
    for(let i=result.length-1;i>0;i--){const j=randomIndex(i+1,read);[result[i],result[j]]=[result[j],result[i]];}
    return result;
  }
  const api={parseList,randomIndex,rotationPlan,summarize,nameKey,shuffle};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  else root.BerlogaCustomCore=api;
})(globalThis);
