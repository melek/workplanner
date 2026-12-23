// Worksheet markdown preview toggle. Inline this file into a worksheet page (bin/worksheet.py does this).
// Adds a "Preview" button to the sticky <header>. In preview, every textarea[data-md] is hidden and shown
// rendered as markdown instead. The scroll position is kept: the source line at the top of the viewport
// stays at the top after switching, in both directions (measured with a hidden mirror of the textarea).
(()=>{
const esc=s=>s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
function inline(t){
  const keep=[];const hold=h=>'\u0000'+(keep.push(h)-1)+'\u0000';
  t=t.replace(/\\\|/g,'|');
  t=t.replace(/`([^`]+)`/g,(m,c)=>hold('<code>'+esc(c)+'</code>'));
  t=t.replace(/\[((?:[^\[\]]|\[[^\]]*\])*)\]\(([^)\s]+)\)/g,(m,a,u)=>hold('<a href="'+esc(u)+'" target="_blank" rel="noopener">'+inline(a)+'</a>'));
  t=esc(t);
  t=t.replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>').replace(/(^|[^*\w])\*([^*\s][^*]*?)\*(?=[^*\w]|$)/g,'$1<i>$2</i>');
  return t.replace(/\u0000(\d+)\u0000/g,(m,i)=>keep[+i]);
}
function render(src){
  const L=src.split('\n');let h='';let i=0;
  const listRe=/^(\s*)([*-]|\d+\.)\s+(.*)$/;
  while(i<L.length){
    const l=L[i];
    if(!l.trim()){i++;continue}
    if(/^```/.test(l)){const s=i;const b=[];i++;while(i<L.length&&!/^```/.test(L[i]))b.push(L[i++]);i++;
      h+='<pre data-line="'+s+'"><code>'+esc(b.join('\n'))+'</code></pre>';continue}
    const hm=l.match(/^(#{1,6})\s+(.*)$/);
    if(hm){h+='<h'+hm[1].length+' data-line="'+i+'">'+inline(hm[2])+'</h'+hm[1].length+'>';i++;continue}
    if(/^\s*\|/.test(l)){let t='<table data-line="'+i+'">';let first=true;
      while(i<L.length&&/^\s*\|/.test(L[i])){const row=L[i];
        if(/^\s*\|[\s|:-]+\|\s*$/.test(row)){i++;continue}
        const cells=row.trim().replace(/^\||\|$/g,'').split(/(?<!\\)\|/).map(c=>inline(c.trim()));
        const tag=first?'th':'td';t+='<tr data-line="'+i+'">'+cells.map(c=>'<'+tag+'>'+c+'</'+tag+'>').join('')+'</tr>';first=false;i++}
      h+=t+'</table>';continue}
    if(listRe.test(l)){
      const stack=[];let out='';
      while(i<L.length){const r=L[i];const m=r.match(listRe);
        if(m){const ind=m[1].length;const typ=/\d/.test(m[2])?'ol':'ul';
          while(stack.length&&ind<stack[stack.length-1].ind){out+='</li></'+stack.pop().typ+'>'}
          if(!stack.length||ind>stack[stack.length-1].ind){stack.push({ind,typ});out+='<'+typ+(typ==='ol'?' start="'+parseInt(m[2])+'"':'')+'>'}else out+='</li>';
          out+='<li data-line="'+i+'">'+inline(m[3]);i++;continue}
        if(!r.trim()){const n=L.slice(i+1).find(x=>x.trim());if(n!==undefined&&(listRe.test(n)||/^\s{2,}\S/.test(n))){i++;continue}break}
        if(/^\s{2,}\S/.test(r)&&stack.length){out+='<p data-line="'+i+'">'+inline(r.trim())+'</p>';i++;continue}
        break}
      while(stack.length)out+='</li></'+stack.pop().typ+'>';
      h+=out;continue}
    const s=i;const p=[];while(i<L.length&&L[i].trim()&&!/^(#{1,6}\s|```|\s*\||\s*([*-]|\d+\.)\s)/.test(L[i]))p.push(L[i++]);
    h+='<p data-line="'+s+'">'+inline(p.join(' '))+'</p>';
  }
  return h;
}
const st=document.createElement('style');
st.textContent=`.md-preview{border:1px solid var(--line);border-radius:6px;padding:4px 14px;background:var(--card);line-height:1.5}
.md-preview table{border-collapse:collapse;margin:8px 0;font-size:14px}.md-preview td,.md-preview th{border:1px solid var(--line);padding:4px 8px;vertical-align:top;text-align:left}
.md-preview pre{background:var(--bg);padding:8px;border-radius:6px;overflow:auto;font-size:12px}.md-preview h2{font-size:18px}.md-preview h3{font-size:16px}
body.md-on textarea[data-md]{display:none}body:not(.md-on) .md-preview{display:none}
button#pv.on{background:var(--accent);color:#fff}`;
document.head.appendChild(st);
const tas=()=>[...document.querySelectorAll('textarea[data-md]')];
const prev=ta=>{let d=ta.nextElementSibling;if(!d||!d.classList.contains('md-preview')){d=document.createElement('div');d.className='md-preview';ta.after(d)}return d};
const topY=()=>{const hd=document.querySelector('header');return (hd?hd.getBoundingClientRect().bottom:0)+8};
function lineTops(ta){ // mirror: y offset of each source line inside the textarea
  const cs=getComputedStyle(ta);const m=document.createElement('div');
  ['boxSizing','width','paddingTop','paddingRight','paddingBottom','paddingLeft','borderTopWidth','borderRightWidth','borderBottomWidth','borderLeftWidth','borderStyle','fontFamily','fontSize','fontWeight','lineHeight','letterSpacing','tabSize'].forEach(k=>m.style[k]=cs[k]);
  Object.assign(m.style,{position:'absolute',visibility:'hidden',top:'0',left:'-9999px',whiteSpace:'pre-wrap',overflowWrap:'break-word',wordWrap:'break-word',height:'auto'});
  const spans=ta.value.split('\n').map(t=>{const s=document.createElement('span');s.textContent=t+'\n';m.appendChild(s);return s});
  document.body.appendChild(m);const tops=spans.map(s=>s.offsetTop);m.remove();return tops;
}
function anchor(on){ // what sits at the top of the viewport now
  const y=topY();
  if(!on){for(const ta of tas()){const r=ta.getBoundingClientRect();if(r.top<=y&&r.bottom>y){
      const tops=lineTops(ta);const off=y-r.top;let ln=0;for(let k=0;k<tops.length;k++){if(tops[k]<=off)ln=k;else break}
      return {ta,line:ln,delta:off-tops[ln]}}}}
  else{for(const ta of tas()){const d=prev(ta);const r=d.getBoundingClientRect();if(r.top<=y&&r.bottom>y){
      let best=null;d.querySelectorAll('[data-line]').forEach(e=>{const t=e.getBoundingClientRect().top;if(t<=y&&(!best||+e.dataset.line>=+best.dataset.line))best=e});
      return {ta,line:best?+best.dataset.line:0,delta:best?y-best.getBoundingClientRect().top:0}}}}
  const el=document.elementFromPoint(window.innerWidth/2,y);const sec=el&&el.closest('section,.card,main>*');
  return sec?{el:sec,top:sec.getBoundingClientRect().top}:null;
}
function restore(a,on){
  if(!a)return;const y=topY();
  if(a.el){window.scrollBy(0,a.el.getBoundingClientRect().top-a.top);return}
  if(on){const d=prev(a.ta);let best=null;d.querySelectorAll('[data-line]').forEach(e=>{if(+e.dataset.line<=a.line&&(!best||+e.dataset.line>=+best.dataset.line))best=e});
    const t=best||d;window.scrollBy(0,t.getBoundingClientRect().top-y+(best&&+best.dataset.line===a.line?Math.min(a.delta,t.offsetHeight):0))}
  else{const tops=lineTops(a.ta);window.scrollBy(0,a.ta.getBoundingClientRect().top+(tops[a.line]||0)-y+Math.min(a.delta,20))}
}
const grow=t=>{const y=window.scrollY;t.style.height='auto';t.style.height=(t.scrollHeight+2)+'px';if(window.scrollY!==y)window.scrollTo(0,y)};
let on=false;
function setMode(v,keep=true){
  const a=keep?anchor(on):null;on=v;
  if(on)tas().forEach(ta=>{prev(ta).innerHTML=render(ta.value)});
  document.body.classList.toggle('md-on',on);
  if(!on)tas().forEach(grow);
  const b=document.getElementById('pv');if(b){b.classList.toggle('on',on);b.textContent=on?'Edit':'Preview'}
  try{localStorage.setItem('ws-preview:'+location.pathname,on?'1':'')}catch(e){}
  if(keep)restore(a,on);
}
const hd=document.querySelector('header');
if(hd&&!document.getElementById('pv')){const b=document.createElement('button');b.id='pv';b.textContent='Preview';b.title='Swap between editing and the rendered view (keeps your place)';
  const c=document.getElementById('cfc');(c?c.parentNode:hd).insertBefore(b,c||null);if(c)c.before(document.createTextNode(' '))}
document.getElementById('pv').onclick=()=>setMode(!on);
let want=false;try{want=!!localStorage.getItem('ws-preview:'+location.pathname)}catch(e){}
if(want){setTimeout(()=>setMode(true,false),400);setTimeout(()=>{if(on)setMode(true,false)},1200)}
})();
