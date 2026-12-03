(() => {
  function inline(parent, value) {
    // Never interpret HTML or URLs returned by a model.
    const pattern = /(\*\*([^*\n]+)\*\*|__([^_\n]+)__|`([^`\n]+)`|\*([^*\n]+)\*)/g;
    let cursor = 0;
    for (const match of value.matchAll(pattern)) {
      parent.append(document.createTextNode(value.slice(cursor, match.index)));
      const node = document.createElement(match[2] || match[3] ? 'strong' : match[4] ? 'code' : 'em');
      node.textContent = match[2] || match[3] || match[4] || match[5];
      parent.append(node);
      cursor = match.index + match[0].length;
    }
    parent.append(document.createTextNode(value.slice(cursor)));
  }
  function cells(line) {return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(x=>x.trim());}
  function render(parent, text) {
    const lines = String(text).slice(0, 12000).replace(/\r\n?/g, '\n').split('\n');
    parent.replaceChildren();
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) {i++; continue;}
      if (/^\s*```/.test(line)) {
        const pre = document.createElement('pre'), code = document.createElement('code'), block = [];
        i++;
        while (i < lines.length && !/^\s*```/.test(lines[i])) block.push(lines[i++]);
        i++;code.textContent=block.join('\n');pre.append(code);parent.append(pre);continue;
      }
      if (line.includes('|') && i+1<lines.length && /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[i+1])) {
        const wrap=document.createElement('div'), table=document.createElement('table'), head=document.createElement('thead'), body=document.createElement('tbody');
        wrap.className='assistant-table-wrap';wrap.tabIndex=0;
        const row=(values,container,tag)=>{const tr=document.createElement('tr');values.forEach(v=>{const cell=document.createElement(tag);inline(cell,v);tr.append(cell);});container.append(tr);};
        row(cells(line),head,'th');i+=2;
        while(i<lines.length&&lines[i].includes('|')&&lines[i].trim())row(cells(lines[i++]),body,'td');
        table.append(head,body);wrap.append(table);parent.append(wrap);continue;
      }
      const heading=line.match(/^\s*#{1,6}\s+(.+)$/);
      if(heading){const h=document.createElement('h3');inline(h,heading[1]);parent.append(h);i++;continue;}
      const item=line.match(/^\s*(?:([-*•])|\d+[.)])\s+(.+)$/);
      if(item){
        const ordered=!item[1],list=document.createElement(ordered?'ol':'ul');
        if(ordered)list.start=Number(line.trim().match(/^\d+/)[0]);
        while(i<lines.length){const next=lines[i].match(/^\s*(?:([-*•])|\d+[.)])\s+(.+)$/);if(!next||(!next[1])!==ordered)break;const li=document.createElement('li');inline(li,next[2]);list.append(li);i++;}
        parent.append(list);continue;
      }
      const p=document.createElement(/^\s*>\s?/.test(line)?'blockquote':'p');
      inline(p,line.replace(/^\s*>\s?/,''));parent.append(p);i++;
    }
  }
  window.KSMFormat={render};
})();
