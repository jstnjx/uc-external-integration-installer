/* Shared primitives for the original dark installer interface. */
(() => {
  const node=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;};
  window.InstallerUI={
    modal(title,subtitle='',size='normal'){
      const d=node('dialog',null,'dialog integration-setup-dialog p1-dialog ui-dialog'+(size==='wide'?' ui-dialog-wide':''));
      d.setAttribute('aria-label',title);
      const head=node('div',null,'dialog-head'),heading=node('div',null,'ui-dialog-heading');
      heading.append(node('h2',title,'dialog-title'));
      if(subtitle)heading.append(node('p',subtitle,'dialog-detail'));
      head.append(heading);
      const body=node('div',null,'dialog-body'),foot=node('div',null,'dialog-foot'),close=node('button','Close','btn btn-line');
      close.type='button';close.onclick=()=>d.close();
      foot.append(close);d.append(head,body,foot);document.body.append(d);
      d.addEventListener('close',()=>d.remove(),{once:true});
      d.addEventListener('cancel',e=>{if(close.disabled)e.preventDefault();});
      d.showModal();
      return {d,body,foot,close};
    },
    disclose(title,parent,open=false){
      const section=node('details',null,'feature-disclosure');section.open=open;
      section.append(node('summary',title));const body=node('div',null,'feature-disclosure-body');section.append(body);parent.append(section);return body;
    }
  };
})();
