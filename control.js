// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Auteur : Cyril Mazouer, pour le compte de BOBI SAS
// Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

// Player broadcast — control fragment. Registered on window.MXLPlugins["player"].
// mount(el, vmid, ctx) is called by the Medias shell after control.html is injected.
window.MXLPlugins = window.MXLPlugins || {};
window.MXLPlugins["player"] = {
  mount(el, vmid, ctx){
    const toast = (ctx && ctx.toast) || (()=>{});
    const inst  = (ctx && ctx.instance) || {};

    /* i18n (catalogue plugin.player.*). Clé non résolue → on garde le français du 2e argument :
     * `window.t` rend la clé brute quand elle manque, l'écrire afficherait son nom. */
    const T = (k, repli) => {
      const v = window.t ? window.t(k) : k;
      return (v && v !== k) ? v : (repli !== undefined ? repli : k);
    };
    // Fragment statique : textes + attributs, traduits AVANT le premier rendu.
    if (window.t) {
      el.querySelectorAll('[data-i18n]').forEach(n => { n.textContent = T(n.dataset.i18n, n.textContent); });
      el.querySelectorAll('[data-i18n-title]').forEach(n => { n.title = T(n.dataset.i18nTitle, n.title); });
      // `-html` : le texte porte un <br> — on remplace le BALISAGE, jamais du texte utilisateur.
      el.querySelectorAll('[data-i18n-html]').forEach(n => { n.innerHTML = T(n.dataset.i18nHtml, n.innerHTML); });
      el.querySelectorAll('[data-i18n-ph]').forEach(n => { n.placeholder = T(n.dataset.i18nPh, n.placeholder); });
    }

    const api = (path, body) => fetch(`/api/containers/${vmid}/plugin${path}`, {
      method: body===undefined ? 'GET' : 'POST',
      headers: {'Content-Type':'application/json'},
      body: body===undefined ? undefined : JSON.stringify(body||{})
    });

    const $  = s => el.querySelector(s);
    const $$ = s => Array.from(el.querySelectorAll(s));

    // Bannière projet
    const projBanner   = $('.plb-project-banner');
    const noProjBanner = $('.plb-noproject-banner');
    if (inst.project) {
      if (projBanner) { projBanner.style.display = ''; projBanner.querySelector('.plb-project-name').textContent = inst.project.name; }
    } else {
      if (noProjBanner) noProjBanner.style.display = '';
    }
    const status = $('.plb-status');

    // ── état local ──────────────────────────────────────────────────────
    let S = {};                       // dernier /state
    let outFps = 25;                  // fps de sortie (pour les frames du TC)
    let dragging = false;
    let plSel = -1;                   // index sélectionné dans la playlist (≠ courant)
    let audio = { mute:[], solo:[], gain:[] };
    const A_CH = 8;

    // Interpolation TC entre polls
    let _tcBase=0, _tcBaseTime=0, _tcDur=0, _tcPlaying=false, _tcSpeed=1, _tcRaf=null;
    function _tcTick(){
      _tcRaf = null;
      const posEl=$('.plb-tc-pos'), durEl=$('.plb-tc-dur'), remEl=$('.plb-tc-rem');
      if(!posEl){ return; }
      const elapsed = _tcPlaying ? (performance.now()-_tcBaseTime)/1000*_tcSpeed : 0;
      const pos = _tcDur>0 ? Math.min(_tcBase+elapsed, _tcDur) : _tcBase+elapsed;

      // TC
      posEl.textContent = tc(pos);
      durEl.textContent = _tcDur>0 ? tc(_tcDur) : '--:--:--:--';
      if(_tcDur>0){
        const rem=Math.max(0,_tcDur-pos);
        remEl.textContent=tc(rem);
        remEl.classList.toggle('tail-amber', rem<=10 && rem>3 && _tcPlaying);
        remEl.classList.toggle('tail-red',   rem<=3 && _tcPlaying);
      }

      // Timeline
      if(!dragging && _tcDur>0){
        const r=Math.min(100, pos/_tcDur*100);
        const prog=$('.plb-progress'), head=$('.plb-playhead');
        if(prog) prog.style.width=r+'%';
        if(head) head.style.left=r+'%';
      }

      if(_tcPlaying) _tcRaf = requestAnimationFrame(_tcTick);
    }

    function fmtSize(b){ return b>=1048576 ? (b/1048576).toFixed(1)+' Mo' : Math.max(1,Math.round(b/1024))+' Ko'; }
    function pad(n,w=2){ return String(Math.floor(n)).padStart(w,'0'); }
    function tc(sec){
      sec = Math.max(0, sec||0);
      const h=Math.floor(sec/3600), m=Math.floor(sec%3600/60), s=Math.floor(sec%60);
      let ff=Math.round((sec-Math.floor(sec))*outFps); if(ff>=outFps) ff=outFps-1;
      return `${pad(h)}:${pad(m)}:${pad(s)}:${pad(ff)}`;
    }

    // ── BIBLIOTHÈQUE (en bas) : seul endroit où l'on choisit un média ──────
    // Onglets : volume média (récursif, filtrable), serveur réseau (navigation par dossier, copie
    // locale au chargement), récents, adresse libre. La fiche technique (durée, format, pistes)
    // arrive par lots de /media_info : le volume compte des centaines de fichiers, on ne sonde que
    // ce qui est affiché.
    const LIB_MAX = 300;                       // lignes rendues au plus (affiner par le filtre)
    // Onglet « Médias » = la BASE DES MÉDIAS de l'orchestrateur (/api/media/assets), pas le disque :
    // on y parcourt les médias sans savoir où ils sont ; `local_path` dit s'il y a une copie que CE
    // player voit (son nœud, le dossier de son projet). Les autres onglets restent des fichiers.
    let lib = { tab:'local', files:[], recent:[], info:{}, net:{path:'', dirs:[], files:[]}, q:'',
                assets:[], byPath:{}, regOk:true, bins:[], bin:null, filters:[], any:false, sf:null };
    // Fiche technique de la base → forme des fiches du player (fmtFmt / fmtAudio).
    function techInfo(t){ if(!t) return null; const v=t.video||{};
      return {duration:t.duration||0, width:v.width||0, height:v.height||0, fps:v.fps||0, scan:v.scan||'',
              vcodec:v.codec||'', audio:(t.audio||[]).map(a=>({channels:a.channels||0, codec:a.codec||''}))}; }
    function assetThumb(a){ return `/api/media/assets/${encodeURIComponent(a.id)}/thumb${a.thumb&&a.thumb.v?'?v='+encodeURIComponent(a.thumb.v):''}`; }
    let _libProbe = false;
    function fmtDur(s){ if(!(s>0)) return '—'; s=Math.round(s); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
      return (h? h+':'+String(m).padStart(2,'0') : m)+':'+String(x).padStart(2,'0'); }
    function fmtFmt(i){ if(!i) return ''; if(!i.width) return i.audio&&i.audio.length ? T('plugin.player.lib_audio_only','audio seul') : '';
      const r = i.fps ? (i.scan==='i' ? Math.round(i.fps*2)+'i' : (Math.round(i.fps*100)/100)+'p') : '';
      return `${i.height||i.width}${r ? ' '+r : ''} ${String(i.vcodec||'').toUpperCase()}`.trim(); }
    function fmtAudio(i){ if(!i) return ''; const a=i.audio||[]; if(!a.length) return '—';
      const mono=a.every(x=>x.channels===1), same=a.every(x=>x.channels===a[0].channels);
      if(mono) return a.length===1 ? 'mono' : `${a.length} × mono`;
      if(same && a[0].channels===2) return a.length===1 ? T('plugin.player.lib_stereo','stéréo') : `${a.length} × ${T('plugin.player.lib_stereo','stéréo')}`;
      return a.map(x=>x.channels+' can.').join(' + '); }
    function libRows(){
      const q=lib.q;
      if(lib.tab==='net'){
        const base = lib.net.path ? lib.net.path+'/' : '';
        const rows = [];
        if(lib.net.path) rows.push({dir:'..', name:'..'});
        lib.net.dirs.filter(n=>!q||n.toLowerCase().includes(q)).forEach(n=>rows.push({dir:n, name:n}));
        lib.net.files.filter(f=>!q||f.name.toLowerCase().includes(q)).forEach(f=>{
          const aid=(lib.net.imported||{})[base+f.name], a=aid && lib.assets.find(x=>x.id===aid);
          rows.push({path:'ext:'+base+f.name, name:f.name, size:f.size, net:true, inBase:aid||null, asset:null, baseAsset:a||null});
        });
        return rows;
      }
      if(lib.tab==='local'){
        return lib.assets.filter(a=>!q || a.name.toLowerCase().includes(q) || JSON.stringify(a.meta||{}).toLowerCase().includes(q))
          .map(a=>({asset:a, aid:a.id, name:a.name, path:a.local_path||'', info:techInfo(a.tech), recording:a.growing}));
      }
      const src = lib.recent.map(p=>lib.files.find(f=>f.path===p) || {path:p, gone:!p.startsWith('http')});
      return src.filter(f=>!q || f.path.toLowerCase().includes(q)).map(f=>{
        const a=lib.byPath[f.path];
        return a ? {...f, asset:a, aid:a.id, name:a.name, info:techInfo(a.tech)} : {...f, name:baseName(f.path)};
      });
    }
    function libRender(){
      const rows=libRows(), tb=$('.plb-lib-table tbody');
      const shown=rows.slice(0, LIB_MAX);
      $('.plb-lib-count').textContent = rows.length>LIB_MAX
        ? T('plugin.player.lib_count_more','{n} sur {t} — affinez le filtre').replace('{n}',LIB_MAX).replace('{t}',rows.length)
        : T('plugin.player.lib_count','{n} éléments').replace('{n}',rows.length);
      if(!shown.length){
        const msg = lib.tab==='recent' ? T('plugin.player.lib_no_recent','Aucun média chargé récemment.')
          : lib.tab==='local' && !lib.regOk ? T('plugin.player.lib_reg_ko','Base des médias inaccessible.')
          : lib.tab==='local' && !lib.q ? T('plugin.player.lib_reg_empty','Aucun média dans la base. On en importe depuis l\'onglet Serveur réseau, ou dans Réglages → Médias → Base des médias.')
          : lib.q ? T('plugin.player.lib_no_match','Rien ne correspond au filtre.')
          : T('plugin.player.lib_empty','Aucun média ici.');
        tb.innerHTML=`<tr><td colspan="6" class="plb-lib-empty">${esc(msg)}</td></tr>`; return;
      }
      const cur=S.file||'', cp=S.ext_copy||{};
      tb.innerHTML = shown.map((r,k)=>{
        if(r.dir!=null) return `<tr class="plb-lib-dir" data-dir="${esc(r.dir)}"><td class="plb-lib-c-name" colspan="6">
            <span class="plb-lib-ico" aria-hidden="true">${r.dir==='..'?'⬆':'📁'}</span> ${esc(r.name)}</td></tr>`;
        const i = r.info || lib.info[r.path];
        const a = r.asset;
        const folder = r.net || a ? '' : r.path.includes('/') ? r.path.slice(0, r.path.lastIndexOf('/')) : '';
        let badge='';
        if(r.recording) badge=`<span class="plb-lib-badge rec">${esc(T('plugin.player.lib_recording','en cours'))}</span>`;
        if(r.gone) badge=`<span class="plb-lib-badge">${esc(T('plugin.player.lib_gone','introuvable'))}</span>`;
        if(r.inBase) badge=`<span class="plb-lib-badge ok">${esc(T('plugin.player.lib_in_base','dans la base'))}</span>`;
        if(r.net && cp.state==='copie' && cp.src && r.path.endsWith('/'+cp.src.split('/').pop()) && cp.total)
          badge=`<span class="plb-lib-badge">${esc(T('plugin.player.lib_copying','copie {p} %').replace('{p}',Math.floor(100*cp.done/cp.total)))}</span>`;
        const thumb = a ? (i && i.width ? `<img class="plb-lib-thumb" loading="lazy" alt="" src="${assetThumb(a)}">` : `<span class="plb-lib-thumb"></span>`)
          : (!r.net && !r.gone && !/^https?:/.test(r.path) && (!i || i.width))
          ? `<img class="plb-lib-thumb" loading="lazy" alt="" src="${thumbUrl(r.path, r.thumb)}">`
          : `<span class="plb-lib-thumb"></span>`;
        // Copie locale : présente pour CE player / ailleurs (nœuds) / hors ligne.
        const where = !a ? (r.size ? fmtSize(r.size) : '')
          : r.path ? `<span class="plb-lib-loc ok">${esc(T('plugin.player.lib_loc_here','ici'))}</span>`
          : (a.available_nodes||[]).length ? `<span class="plb-lib-loc">${esc(T('plugin.player.lib_loc_on','sur {n}').replace('{n}', a.available_nodes.join(', ')))}</span>`
          : `<span class="plb-lib-loc off">${esc(a.on_share ? T('plugin.player.lib_loc_share','sur un partage') : T('plugin.player.lib_loc_offline','hors ligne'))}</span>`;
        const canLoad = !!r.path;
        return `<tr class="plb-lib-row${r.path && r.path===cur?' is-loaded':''}${canLoad?'':' is-remote'}" draggable="${canLoad}" data-k="${k}" data-path="${esc(r.path)}" data-aid="${esc(r.aid||'')}">
          <td class="plb-lib-c-name">${thumb}<span class="plb-lib-nm"><span title="${esc(r.path)}">${esc(r.name)}</span>${badge}
            ${folder?`<small>${esc(folder)}</small>`:''}</span></td>
          <td class="plb-lib-mono">${r.recording ? esc(T('plugin.player.lib_growing','croissant')) : i ? fmtDur(i.duration) : '…'}</td>
          <td class="plb-lib-mono">${i ? esc(fmtFmt(i)) : ''}</td>
          <td class="plb-lib-mono">${i ? esc(fmtAudio(i)) : ''}</td>
          <td class="plb-lib-mono">${where}</td>
          <td><span class="plb-lib-acts">${a && lib.tab==='local' && lib.bin && !(lib.bins.find(b=>b.id===lib.bin)||{}).smart ? `<button type="button" class="btn" data-act="unbin" title="${esc(T('plugin.player.bin_remove','Retirer du bin'))}">−</button>` : ''}${a ? `<button type="button" class="btn" data-act="info">${esc(T('plugin.player.info_btn','Infos…'))}</button>` : ''}<button type="button" class="btn" data-act="load"${canLoad?'':' disabled title="'+esc(T('plugin.player.lib_no_local','Pas de copie sur ce nœud'))+'"'}>${esc(T('plugin.player.load','Charger'))}</button><button type="button" class="btn" data-act="add"${canLoad?'':' disabled'}>${esc(T('plugin.player.lib_add','+ Playlist'))}</button></span></td>
        </tr>`;
      }).join('');
      libProbe(shown);
    }
    async function libProbe(shown){
      if(_libProbe || lib.tab==='net') return;
      const want = shown.filter(r=>r.path && !r.asset && !r.info && !lib.info[r.path] && !r.gone && !r.recording && !/^https?:/.test(r.path))
                        .slice(0, 16).map(r=>r.path);
      if(!want.length) return;
      _libProbe = true;
      try{
        const d = await (await api('/media_info',{files:want})).json();
        Object.assign(lib.info, d.info||{});
        want.forEach(p=>{ if(!lib.info[p]) lib.info[p]={duration:0, audio:[]}; });   // illisible : ne pas redemander en boucle
      }catch(e){ _libProbe=false; return; }
      _libProbe = false;
      libRender();
    }
    async function loadFiles(){
      try{
        const d = await (await api('/library')).json();
        lib.files = d.files||[]; lib.recent = d.recent||[];
        lib.files.forEach(f=>{ if(f.info) lib.info[f.path]=f.info; });
        $('.plb-lib-tab[data-tab="net"]').hidden = !d.network;
      }catch(e){ /* volume non monté / plugin down */ }
      await loadAssets();
      libRender();
      loadBins();
    }
    function libQuery(){
      const conds = lib.filters.filter(f=>f.field && f.op).map(f=>({field:f.field, op:f.op, value:f.value}));
      return {q: lib.q || '', [lib.any ? 'any' : 'all']: conds};
    }
    // La bibliothèque de la base : le BIN sélectionné (réévalué côté serveur), ou toute la base,
    // filtrés par le texte libre et les conditions. `byPath` (copies que ce player voit) est tenu
    // sur TOUTE la base : la vue Média et les récents en ont besoin quel que soit le filtre.
    async function loadAssets(){
      const post = (url, body)=>fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
      try{
        const q = libQuery();
        const r = lib.bin ? await post(`/api/media/bins/${lib.bin}/assets`, {vmid, query:q})
                          : await post('/api/media/search', {vmid, query:q});
        if(!r.ok){ const d=await r.json().catch(()=>({})); if(d.error) toast(d.error,'error'); throw new Error('HTTP '+r.status); }
        lib.assets = (await r.json()).assets||[]; lib.regOk = true;
        const all = (lib.bin || q.q || (q.all||q.any||[]).length)
          ? ((await (await fetch(`/api/media/assets?vmid=${vmid}`)).json()).assets||[]) : lib.assets;
        lib.byPath = {}; all.forEach(a=>{ if(a.local_path) lib.byPath[a.local_path]=a; });
      }catch(e){ lib.regOk = false; }
    }
    // ── Bins ──
    async function loadBins(){
      try{ lib.bins = ((await (await fetch('/api/media/bins')).json()).bins)||[]; }catch(e){ lib.bins=[]; }
      renderBins();
    }
    function renderBins(){
      const box=$('.plb-bins-list');
      const kids=pid=>lib.bins.filter(b=>(b.parent_id||null)===pid);
      const item=(b, depth)=>`<button type="button" class="plb-bin${lib.bin===b.id?' on':''}${depth?' plb-bin-sub':''}" data-bin="${b.id}" data-smart="${b.smart?1:''}" title="${esc(b.name)}">
          <span aria-hidden="true">${b.smart?'⚡':'▤'}</span><span>${esc(b.name)}</span><span class="n">${b.count==null?'':b.count}</span>
          <span class="del" data-del="${b.id}" role="button" aria-label="${esc(T('plugin.player.flt_clear','Effacer'))}">×</span></button>`
          + kids(b.id).map(k=>item(k, depth+1)).join('');
      box.innerHTML = `<button type="button" class="plb-bin${lib.bin===null?' on':''}" data-bin=""><span aria-hidden="true">◎</span><span>${esc(T('plugin.player.bin_all','Tous les médias'))}</span></button>`
        + kids(null).map(b=>item(b,0)).join('');
    }
    // Petit champ de saisie à la place d'un bouton (pas de prompt() natif) : Entrée valide, Échap annule.
    function askName(btn, ph){
      return new Promise(res=>{
        const inp=document.createElement('input'); inp.placeholder=ph; inp.className='plb-ask';
        btn.hidden=true; btn.after(inp); inp.focus();
        const done=v=>{ inp.remove(); btn.hidden=false; res(v); };
        inp.onkeydown=e=>{ if(e.key==='Enter') done(inp.value.trim()||null); else if(e.key==='Escape') done(null); };
        inp.onblur=()=>done(inp.value.trim()||null);
      });
    }
    $('.plb-bins-list').onclick=async e=>{
      const del=e.target.closest('[data-del]');
      if(del){
        e.stopPropagation();
        const b=lib.bins.find(x=>x.id===+del.dataset.del); if(!b) return;
        const okc = window.mxlConfirm ? await window.mxlConfirm({message:T('plugin.player.bin_del_confirm','Supprimer le bin « {n} » ? Les médias qu\'il contient ne sont pas supprimés.').replace('{n}', b.name)}) : false;
        if(!okc || !await regCall('DELETE', '/api/media/bins/'+b.id)) return;
        if(lib.bin===b.id) lib.bin=null;
        await loadBins(); await loadAssets(); libRender(); return;
      }
      const it=e.target.closest('.plb-bin'); if(!it) return;
      lib.bin = it.dataset.bin ? +it.dataset.bin : null;
      renderBins(); await loadAssets(); libRender(); armBinTimer();
    };
    $('.plb-bin-new').onclick=async e=>{
      const name=await askName(e.currentTarget, T('plugin.player.bin_new_name','Nom du nouveau bin')); if(!name) return;
      const cur=lib.bins.find(b=>b.id===lib.bin);
      if(await regCall('POST','/api/media/bins',{name, parent_id: cur && !cur.smart ? cur.id : null})) loadBins();
    };
    // Glisser un média sur un bin MANUEL : il y est rangé.
    const binsBox=$('.plb-bins-list');
    binsBox.addEventListener('dragover', e=>{
      const it=e.target.closest('.plb-bin'); if(!it || !it.dataset.bin || !e.dataTransfer.types.includes('application/x-bobi-asset')) return;
      e.preventDefault(); binsBox.querySelectorAll('.is-drop').forEach(x=>x.classList.remove('is-drop')); it.classList.add('is-drop');
    });
    binsBox.addEventListener('dragleave', e=>{ const it=e.target.closest('.plb-bin'); if(it && !it.contains(e.relatedTarget)) it.classList.remove('is-drop'); });
    binsBox.addEventListener('drop', async e=>{
      const it=e.target.closest('.plb-bin'); binsBox.querySelectorAll('.is-drop').forEach(x=>x.classList.remove('is-drop'));
      const aid=e.dataTransfer.getData('application/x-bobi-asset'); if(!it || !it.dataset.bin || !aid) return;
      e.preventDefault();
      if(it.dataset.smart){ toast(T('plugin.player.bin_smart_drop','Bin intelligent : son contenu vient de sa recherche'),'warning'); return; }
      const b=lib.bins.find(x=>x.id===+it.dataset.bin);
      if(await regCall('POST', `/api/media/bins/${it.dataset.bin}/items`, {asset_ids:[aid]})){
        toast(T('plugin.player.bin_added','{n} média(s) rangé(s) dans « {b} »').replace('{n}',1).replace('{b}', b?b.name:''),'info');
        loadBins();
      }
    });
    // Un bin INTELLIGENT affiché se réévalue toutes les 10 s : « créés dans la dernière heure » suit l'heure.
    let _binTimer=null;
    function armBinTimer(){
      clearInterval(_binTimer); _binTimer=null;
      const b=lib.bins.find(x=>x.id===lib.bin);
      if(b && b.smart) _binTimer=setInterval(async ()=>{ if(lib.tab!=='local') return; await loadAssets(); libRender(); }, 10000);
    }
    // ── Filtres : n'importe quel champ de la base ──
    const SF_DEF = {created_at:'date', updated_at:'date'};
    async function loadSearchFields(){
      if(lib.sf) return lib.sf;
      try{ lib.sf = await (await fetch('/api/media/search_fields')).json(); }catch(e){ lib.sf = {fields:[], nodes:[], projects:[]}; }
      return lib.sf;
    }
    function fieldLabel(f){ return f.custom ? (f.label||f.key) : T('plugin.player.sf.'+f.key, f.key); }
    function valueInput(f, c){
      const v=c.value;
      if(['empty','not_empty','is_true','is_false'].includes(c.op)) return '';
      if(c.op==='within' || c.op==='not_within'){
        const o=(v && typeof v==='object') ? v : {n:1, unit:'hours'};
        return `<input class="v" type="number" min="0" step="1" data-part="n" value="${esc(o.n)}"><select data-part="unit">${['minutes','hours','days'].map(u=>`<option value="${u}"${o.unit===u?' selected':''}>${esc(T('plugin.player.unit.'+u,u))}</option>`).join('')}</select>`;
      }
      if(f.type==='node') return `<select data-part="v">${(lib.sf.nodes||[]).map(n=>`<option value="${n.id}"${+v===n.id?' selected':''}>${esc(n.name)}</option>`).join('')}</select>`;
      if(f.type==='project') return `<select data-part="v">${(lib.sf.projects||[]).map(n=>`<option value="${n.id}"${+v===n.id?' selected':''}>${esc(n.name)}</option>`).join('')}</select>`;
      if(f.type==='enum' && (f.options||[]).length) return `<select data-part="v">${f.options.map(o=>`<option${o===v?' selected':''}>${esc(o)}</option>`).join('')}</select>`;
      const ty = f.type==='number' ? 'number' : f.type==='date' ? 'date' : 'text';
      return `<input class="v" type="${ty}" data-part="v" value="${esc(v==null?'':v)}">`;
    }
    function renderFilters(){
      const box=$('.plb-flt-rows'), fl=lib.sf.fields||[];
      if(!lib.filters.length){ box.innerHTML=`<span class="plb-flt-none">${esc(T('plugin.player.flt_none','Ajoutez une condition pour filtrer.'))}</span>`; return; }
      box.innerHTML = lib.filters.map((c,k)=>{
        const f=fl.find(x=>x.key===c.field)||fl[0];
        return `<div class="plb-flt-row" data-k="${k}">
          <select data-part="field">${fl.map(x=>`<option value="${esc(x.key)}"${x.key===f.key?' selected':''}>${esc(fieldLabel(x))}</option>`).join('')}</select>
          <select data-part="op">${f.ops.map(o=>`<option value="${o}"${o===c.op?' selected':''}>${esc(T('plugin.player.op.'+o,o))}</option>`).join('')}</select>
          ${valueInput(f, c)}
          <button type="button" class="btn x" data-part="del" aria-label="${esc(T('plugin.player.flt_clear','Effacer'))}">×</button></div>`;
      }).join('');
    }
    let _fltT=null;
    function filtersChanged(){ clearTimeout(_fltT); _fltT=setTimeout(async ()=>{ await loadAssets(); libRender(); }, 350);
      $('.plb-lib-filters-btn').classList.toggle('on', lib.filters.length>0); }
    $('.plb-lib-filters-btn').onclick=async e=>{
      const box=$('.plb-lib-filters'); box.hidden=!box.hidden; e.currentTarget.setAttribute('aria-expanded', !box.hidden);
      if(!box.hidden){ await loadSearchFields(); renderFilters(); }
    };
    $('.plb-flt-add').onclick=async ()=>{
      await loadSearchFields();
      const f=(lib.sf.fields||[]).find(x=>x.key==='created_at') || (lib.sf.fields||[])[0]; if(!f) return;
      lib.filters.push({field:f.key, op:f.ops[0], value: f.ops[0]==='within' ? {n:1, unit:'hours'} : ''});
      renderFilters(); filtersChanged();
    };
    $('.plb-flt-rows').addEventListener('change', e=>{
      const row=e.target.closest('.plb-flt-row'); if(!row) return;
      const c=lib.filters[+row.dataset.k], part=e.target.dataset.part, fl=lib.sf.fields||[];
      if(part==='field'){ const f=fl.find(x=>x.key===e.target.value); c.field=f.key; c.op=f.ops[0]; c.value= c.op==='within'?{n:1,unit:'hours'}:''; renderFilters(); }
      else if(part==='op'){ c.op=e.target.value; if((c.op==='within'||c.op==='not_within') && typeof c.value!=='object') c.value={n:1,unit:'hours'};
        else if(!(c.op==='within'||c.op==='not_within') && typeof c.value==='object') c.value=''; renderFilters(); }
      else if(part==='n' || part==='unit'){ c.value=Object.assign({n:1,unit:'hours'}, c.value||{}, {[part]: part==='n' ? +e.target.value : e.target.value}); }
      else if(part==='v'){ c.value=e.target.value; }
      filtersChanged();
    });
    $('.plb-flt-rows').addEventListener('input', e=>{
      if(e.target.dataset.part!=='v' || e.target.tagName!=='INPUT') return;
      const row=e.target.closest('.plb-flt-row'); lib.filters[+row.dataset.k].value=e.target.value; filtersChanged();
    });
    $('.plb-flt-rows').addEventListener('click', e=>{
      if(e.target.dataset.part!=='del') return;
      const row=e.target.closest('.plb-flt-row'); lib.filters.splice(+row.dataset.k,1); renderFilters(); filtersChanged();
    });
    $('.plb-flt-any').onchange=e=>{ lib.any=e.target.checked; filtersChanged(); };
    $('.plb-flt-clear').onclick=()=>{ lib.filters=[]; lib.any=false; $('.plb-flt-any').checked=false; renderFilters(); filtersChanged(); };
    $('.plb-flt-save').onclick=async e=>{
      if(!lib.filters.length && !lib.q){ toast(T('plugin.player.flt_none','Ajoutez une condition pour filtrer.'),'warning'); return; }
      const name=await askName(e.currentTarget, T('plugin.player.flt_save_name','Nom du bin intelligent')); if(!name) return;
      const r=await regCall('POST','/api/media/bins',{name, query: libQuery()});
      if(!r) return;
      lib.filters=[]; lib.q=''; $('.plb-lib-search').value=''; lib.bin=r.id;
      $('.plb-lib-filters').hidden=true; filtersChanged(); await loadBins(); armBinTimer();
    };
    async function loadNet(path){
      try{
        const d = await (await api('/browse?path=' + encodeURIComponent(path||''))).json();
        if(d.error){ toast(d.error,'error'); return; }
        lib.net = {path:d.path||'', dirs:d.dirs||[], files:d.files||[], imported:{}};
      }catch(e){ return; }
      try{
        const base = lib.net.path ? lib.net.path+'/' : '';
        const r = await fetch('/api/media/share_status', {method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({vmid, paths: lib.net.files.map(f=>base+f.name)})});
        if(r.ok) lib.net.imported = (await r.json()).imported || {};
      }catch(e){}
      const cr=$('.plb-lib-crumbs');
      cr.textContent = T('plugin.player.net_label','Serveur réseau') + ' / ' + (lib.net.path || '');
      libRender();
    }
    function libTab(t){
      lib.tab=t;
      $$('.plb-lib-tab').forEach(b=>{ const on=b.dataset.tab===t; b.classList.toggle('on',on); b.setAttribute('aria-selected',on); });
      $('.plb-lib-url').hidden = t!=='url';
      $('.plb-lib-crumbs').hidden = t!=='net';
      $('.plb-lib-scroll').hidden = t==='url';
      $('.plb-lib-search').hidden = t==='url';
      $('.plb-lib-count').hidden = t==='url';
      $('.plb-lib-c-where').textContent = t==='local' ? T('plugin.player.lib_col_where','Copie locale') : T('plugin.player.lib_col_size','Taille');
      $('.plb-lib-body').classList.toggle('no-bins', t!=='local');
      $('.plb-lib-filters-btn').hidden = t!=='local';
      if(t!=='local') $('.plb-lib-filters').hidden = true;
      if(t==='net' && !lib.net.dirs.length && !lib.net.files.length) loadNet(lib.net.path);
      else libRender();
    }
    $$('.plb-lib-tab').forEach(b=> b.onclick=()=>libTab(b.dataset.tab));
    let _qT=null;
    $('.plb-lib-search').oninput = e=>{ lib.q=e.target.value.trim().toLowerCase();
      if(lib.tab==='local'){ clearTimeout(_qT); _qT=setTimeout(async ()=>{ await loadAssets(); libRender(); }, 300); }
      else libRender(); };
    $('.plb-lib-refresh').onclick = ()=>{ lib.tab==='net' ? loadNet(lib.net.path) : loadFiles(); };
    const libBody=$('.plb-lib-table tbody');
    libBody.onclick = e=>{
      const d=e.target.closest('.plb-lib-dir');
      if(d){ const n=d.dataset.dir; loadNet(n==='..' ? lib.net.path.split('/').slice(0,-1).join('/') : (lib.net.path?lib.net.path+'/':'')+n); return; }
      const b=e.target.closest('[data-act]'), tr=e.target.closest('.plb-lib-row'); if(!b||!tr) return;
      if(b.dataset.act==='load') load(tr.dataset.path, true);
      else if(b.dataset.act==='info') openInfo(tr.dataset.aid);
      else if(b.dataset.act==='unbin'){ regCall('POST', `/api/media/bins/${lib.bin}/items`, {asset_ids:[tr.dataset.aid], on:false})
        .then(async r=>{ if(r){ await loadAssets(); libRender(); loadBins(); } }); }
      else addToPlaylist(tr.dataset.path);
    };
    libBody.ondblclick = e=>{ const tr=e.target.closest('.plb-lib-row'); if(tr && tr.dataset.path) load(tr.dataset.path, true); };
    libBody.addEventListener('dragstart', e=>{
      const tr=e.target.closest('.plb-lib-row'); if(!tr) return;
      if(tr.dataset.path) e.dataTransfer.setData('application/x-bobi-media', tr.dataset.path);
      if(tr.dataset.aid) e.dataTransfer.setData('application/x-bobi-asset', tr.dataset.aid);
      e.dataTransfer.setData('text/plain', tr.dataset.path || tr.dataset.aid);
      e.dataTransfer.effectAllowed='copy';
    });
    // Dépôt sur la playlist : ajout en fin de liste.
    const plPanel=$('.plb-playlist-panel');
    plPanel.addEventListener('dragover', e=>{ if(e.dataTransfer.types.includes('application/x-bobi-media')){ e.preventDefault(); plPanel.classList.add('is-drop'); } });
    plPanel.addEventListener('dragleave', e=>{ if(!plPanel.contains(e.relatedTarget)) plPanel.classList.remove('is-drop'); });
    plPanel.addEventListener('drop', e=>{
      const f=e.dataTransfer.getData('application/x-bobi-media'); plPanel.classList.remove('is-drop');
      if(f){ e.preventDefault(); addToPlaylist(f); _viewUser='playlist'; setView('playlist'); }
    });
    // ── Panneau Média | Playlist ───────────────────────────────────────────
    // Vue automatique : Playlist quand on joue depuis la playlist (pl_index ≥ 0), Média sinon. Le
    // choix de l'exploitant (clic sur le sélecteur) tient jusqu'au prochain changement de mode réel.
    const plPanelEl=$('.plb-playlist-panel');
    let _viewUser=null, _viewAuto=null;
    function setView(v){
      plPanelEl.dataset.view=v;
      $$('.plb-view-btn').forEach(b=>{ const on=b.dataset.view===v; b.classList.toggle('on',on); b.setAttribute('aria-selected',on); });
    }
    $$('.plb-view-btn').forEach(b=> b.onclick=()=>{ _viewUser=b.dataset.view; setView(_viewUser); });
    function syncView(){
      const auto = (S.pl_index!=null && S.pl_index>=0) ? 'playlist' : 'media';
      if(auto!==_viewAuto){ _viewAuto=auto; _viewUser=null; }
      setView(_viewUser || auto);
      const n=(S.playlist||[]).length; $('.plb-view-n').textContent = n ? '('+n+')' : '';
    }
    $('.plb-mv-add').onclick=()=>{ if(S.file) addToPlaylist(S.file); };
    $('.plb-mv-thumbbtn').onclick=e=>{ if(e.currentTarget.dataset.aid) openInfo(e.currentTarget.dataset.aid); };
    // ── Vignettes : la RÉFÉRENCE est stockée sur le volume (`.thumbs/`) ; `v` casse le cache ──
    function thumbUrl(f, v){ return `/api/containers/${vmid}/plugin/thumb?file=${encodeURIComponent(f)}${v?'&v='+encodeURIComponent(v):''}`; }
    const thDlg=$('.plb-thumb-dlg');
    let _th={file:'', t:0, dur:0, timer:null};
    function thPreview(){
      clearTimeout(_th.timer);
      _th.timer=setTimeout(()=>{ thDlg.querySelector('.plb-th-img').src=`/api/containers/${vmid}/plugin/thumb?file=${encodeURIComponent(_th.file)}&t=${_th.t.toFixed(3)}&w=480`; }, 180);
      thDlg.querySelector('.plb-th-tc').textContent = tc(_th.t);
      thDlg.querySelector('.plb-th-range').value = _th.t;
    }
    // Vignette d'un média de la BASE : l'aperçu passe par ce player (il faut une copie qu'il voit),
    // l'image retenue est calculée et stockée par l'orchestrateur.
    function openThumb(a){
      const f=a.local_path || ''; const i=techInfo(a.tech)||{};
      if(!f){ toast(T('plugin.player.thumb_no_local','Choix de l\'image : il faut une copie du média sur ce nœud'),'warning'); return; }
      _th.aid=a.id; _th.file=f; _th.dur=Math.max(0, i.duration||0); _th.t=Math.min(_th.dur, (a.thumb&&a.thumb.t)||1);
      thDlg.querySelector('.plb-th-name').textContent=a.name;
      const rg=thDlg.querySelector('.plb-th-range'); rg.max=_th.dur||1; rg.step=1/(outFps||25);
      thDlg.querySelector('.plb-th-cur').src=assetThumb(a);
      thDlg.querySelector('.plb-th-player').hidden = S.file!==f;
      thPreview();
      if(!thDlg.open) thDlg.showModal();
    }
    thDlg.querySelector('.plb-th-range').oninput=e=>{ _th.t=parseFloat(e.target.value)||0; thPreview(); };
    thDlg.querySelectorAll('[data-step]').forEach(b=> b.onclick=()=>{
      _th.t=Math.max(0, Math.min(_th.dur, _th.t + parseFloat(b.dataset.step)/(b.dataset.unit==='f' ? (outFps||25) : 1))); thPreview(); });
    thDlg.querySelector('.plb-th-player').onclick=()=>{ _th.t=Math.max(0, S.position||0); thPreview(); };
    async function thSave(body){
      const r=await regCall('POST', `/api/media/assets/${encodeURIComponent(_th.aid)}/thumb`, body);
      if(!r) return;
      await loadAssets(); _ldSig=''; renderLoaded(); libRender(); thDlg.close();
      if(infoDlg.open) openInfo(_th.aid, 'thumb');
      toast(T('plugin.player.thumb_saved','Vignette enregistrée'),'info');
    }
    // Appel à la base des médias (orchestrateur) ; erreur → toast, renvoie null.
    async function regCall(method, url, body){
      try{
        const r=await fetch(url, {method, headers:{'Content-Type':'application/json'}, body: body===undefined?undefined:JSON.stringify(body)});
        const d=await r.json().catch(()=>({}));
        if(!r.ok || d.ok===false){ toast(d.error || (r.status===403 ? T('plugin.player.reg_forbidden','Droit « gestion des médias » requis') : 'HTTP '+r.status),'error'); return null; }
        return d;
      }catch(e){ toast(e.message,'error'); return null; }
    }
    // ── Fenêtre « Infos » d'un média de la base ─────────────────────────────
    const infoDlg=$('.plb-info-dlg');
    let _info=null;
    function infoTab(t){
      infoDlg.querySelectorAll('.plb-if-tab').forEach(b=>{ const on=b.dataset.t===t; b.classList.toggle('on',on); b.setAttribute('aria-selected',on); });
      infoDlg.querySelectorAll('.plb-if-pane').forEach(p=>{ p.hidden = p.dataset.t!==t; });
    }
    infoDlg.querySelectorAll('.plb-if-tab').forEach(b=> b.onclick=()=>infoTab(b.dataset.t));
    infoDlg.querySelector('.plb-if-close').onclick=()=>infoDlg.close();
    infoDlg.addEventListener('click', ev=>{ if(ev.target===infoDlg) infoDlg.close(); });
    function fieldInput(f, v){
      const id='plb-if-'+f.key, val=v==null?'':v;
      if(f.type==='longtext') return `<textarea id="${id}" data-k="${esc(f.key)}" rows="3">${esc(val)}</textarea>`;
      if(f.type==='bool') return `<input type="checkbox" id="${id}" data-k="${esc(f.key)}" data-bool="1"${v?' checked':''}>`;
      if(f.type==='enum') return `<select id="${id}" data-k="${esc(f.key)}"><option value=""></option>${(f.options||[]).map(o=>`<option${o===val?' selected':''}>${esc(o)}</option>`).join('')}</select>`;
      const ty = f.type==='number' ? 'number' : f.type==='date' ? 'date' : 'text';
      return `<input type="${ty}" id="${id}" data-k="${esc(f.key)}" value="${esc(val)}">`;
    }
    // ── Fiche technique lisible ──
    const CODECS={h264:'H.264', hevc:'H.265', dnxhd:'DNxHD/HR', prores:'ProRes', mpeg2video:'MPEG-2', ffv1:'FFV1',
                  aac:'AAC', mp3:'MP3', opus:'Opus', flac:'FLAC', ac3:'AC-3', eac3:'E-AC-3', mp2:'MPEG-1 L2'};
    function codecName(c){ c=String(c||''); const m=c.match(/^pcm_([su])(\d+)/); if(m) return 'PCM '+m[2]+' '+T('plugin.player.if_bits','bits');
      if(/^pcm_f(32|64)/.test(c)) return 'PCM float'; return CODECS[c] || c.toUpperCase(); }
    function chName(n){ return n===1 ? 'mono' : n===2 ? T('plugin.player.lib_stereo','stéréo') : n===6 ? '5.1' : n+' '+T('plugin.player.if_ch','canaux'); }
    // Pistes identiques regroupées : « 16 pistes mono · PCM 24 bits · 48 kHz » plutôt que 16 fois
    // la même chose. Une ligne par groupe, dans l'ordre des pistes (n° de la première).
    function audioGroups(au){
      if(!au.length) return '—';
      const g=[];
      au.forEach((x,k)=>{ const key=[x.channels,x.codec,x.rate].join('|'); const last=g[g.length-1];
        if(last && last.key===key) last.n++; else g.push({key, n:1, first:k+1, x}); });
      const fmt=x=>[codecName(x.codec), x.rate ? (x.rate/1000)+' kHz' : ''].filter(Boolean);
      if(g.length===1){ const {n,x}=g[0];
        return [[(n>1 ? n+' '+T('plugin.player.if_tracks','pistes') : '1 '+T('plugin.player.if_track','piste'))+' '+chName(x.channels||0), ...fmt(x)].join(' · ')]; }
      return g.map(({n,first,x})=>{
        const head = n>1 ? T('plugin.player.if_tracks_n','Pistes {a}–{b}').replace('{a}',first).replace('{b}',first+n-1)
                         : T('plugin.player.if_track_n','Piste {a}').replace('{a}',first);
        return head+' : '+[chName(x.channels||0), ...fmt(x)].join(' · ');
      });
    }
    function fmtVideo(v){
      const rate = v.fps ? (v.scan==='i' ? Math.round(v.fps*2)+'i' : (Math.round(v.fps*100)/100)+'p') : '';
      return [`${v.width}×${v.height}`, rate, codecName(v.codec)].filter(Boolean).join(' · '); }
    function fmtColor(v){
      const pf=String(v.pix_fmt||''), m=pf.match(/(4[24][024])p?(\d+)?/);
      const samp = m ? `${m[1][0]}:${m[1][1]}:${m[1][2]} ${m[2]||8} ${T('plugin.player.if_bits','bits')}` : pf;
      const cs=[v.primaries, v.transfer, v.matrix].filter(Boolean), uniq=[...new Set(cs)];
      const space = uniq.length===1 ? uniq[0].toUpperCase().replace(/^BT(\d)/,'BT.$1') : cs.join(' / ');
      return [samp, space].filter(Boolean).join(' · ') || '—'; }
    async function openInfo(aid, tab){
      let a;
      try{ const r=await fetch('/api/media/assets/'+encodeURIComponent(aid)); if(!r.ok) throw new Error('HTTP '+r.status); a=await r.json(); }
      catch(e){ toast(e.message,'error'); return; }
      const la=lib.assets.find(x=>x.id===aid); a.local_path = la ? la.local_path : null;
      _info=a;
      const t=a.tech||{}, v=t.video||{}, m=a.meta||{};
      infoDlg.querySelector('.plb-if-name').textContent = m.title || a.name;
      const im=infoDlg.querySelector('.plb-if-thumb');
      if(v.width){ im.src=assetThumb(a); im.hidden=false; } else im.hidden=true;
      // Infos
      const rows=[[T('plugin.player.if_file','Fichier'), a.name], [T('plugin.player.lib_col_dur','Durée'), fmtDur(t.duration)]];
      if(v.width) rows.push([T('plugin.player.mv_video','Vidéo'), fmtVideo(v)], [T('plugin.player.if_color','Couleur'), fmtColor(v)]);
      rows.push([T('plugin.player.lib_col_audio','Audio'), audioGroups(t.audio||[])]);
      if(t.timecode) rows.push([T('plugin.player.if_tc','TC de départ'), t.timecode]);
      rows.push([T('plugin.player.if_container','Conteneur'), t.container||'—'], [T('plugin.player.lib_col_size','Taille'), a.size?fmtSize(a.size):'—'],
                [T('plugin.player.if_origin','Origine'), a.origin||'—'], [T('plugin.player.if_added','Entré dans la base'), (a.created_at||'').replace('T',' ')],
                [T('plugin.player.if_id','Identifiant'), a.id]);
      // Une valeur en LISTE = une ligne par élément (groupes de pistes audio).
      infoDlg.querySelector('.plb-if-pane[data-t="info"] dl').innerHTML = rows.map(([k,v2])=>
        `<dt>${esc(k)}</dt><dd>${Array.isArray(v2) ? v2.map(x=>`<div>${esc(x)}</div>`).join('') : esc(v2)}</dd>`).join('');
      // Métadonnées
      const base=[{key:'title',label:T('plugin.player.if_title','Titre'),type:'text'},{key:'description',label:T('plugin.player.if_desc','Description'),type:'longtext'},
                  {key:'keywords',label:T('plugin.player.if_kw','Mots-clés'),type:'text'}];
      infoDlg.querySelector('.plb-if-form').innerHTML = [...base, ...(a.fields||[])].map(f=>
        `<label for="plb-if-${esc(f.key)}">${esc(f.label)}</label>${fieldInput(f, m[f.key])}`).join('');
      // Emplacements
      const cps=a.copies||[];
      infoDlg.querySelector('.plb-if-copies').innerHTML = cps.length ? cps.map(c=>{
        const st = c.state==='present' ? (c.growing ? T('plugin.player.if_growing','en écriture') : T('plugin.player.if_present','présente'))
                 : c.state==='missing' ? T('plugin.player.if_missing','absente') : c.state;
        const act = c.location==='share' ? ''
          : c.state==='present' ? `<button type="button" class="btn" data-del-copy="${esc(c.node_id)}" data-path="${esc(c.path)}">${esc(T('plugin.player.if_del_copy','Supprimer cette copie'))}</button>`
          : `<button type="button" class="btn" data-forget="${esc(c.node_id)}" data-path="${esc(c.path)}">${esc(T('plugin.player.if_forget','Oublier'))}</button>`;
        return `<tr class="${c.state!=='present'?'is-off':''}"><td>${esc(c.location==='share'?T('plugin.player.if_share','Partage'):T('plugin.player.if_node','Nœud'))}</td>
          <td>${esc(c.node)}</td><td class="mono">${esc(c.path)}</td><td>${esc(st)}${c.fingerprint_ok===false?' · ⚠ '+esc(T('plugin.player.if_fp_ko','contenu différent')):''}</td><td>${act}</td></tr>`;
      }).join('') : `<tr><td colspan="5">${esc(T('plugin.player.if_no_copy','Aucune copie connue.'))}</td></tr>`;
      infoDlg.querySelector('.plb-if-thumbbtn').disabled = !a.local_path || !v.width;
      infoDlg.querySelector('.plb-if-thumbnote').textContent = !v.width ? T('plugin.player.if_no_video','Média sans vidéo.')
        : a.local_path ? (a.thumb&&a.thumb.custom ? T('plugin.player.if_thumb_custom','Image choisie à {t}.').replace('{t}', tc(a.thumb.t||0)) : T('plugin.player.if_thumb_auto','Image automatique.'))
        : T('plugin.player.thumb_no_local','Choix de l\'image : il faut une copie du média sur ce nœud');
      const ti=infoDlg.querySelector('.plb-if-thumbbig'); if(v.width){ ti.src=assetThumb(a); ti.hidden=false; } else ti.hidden=true;
      infoTab(tab||'info');
      if(!infoDlg.open) infoDlg.showModal();
    }
    infoDlg.querySelector('.plb-if-save').onclick=async ()=>{
      if(!_info) return;
      const meta={};
      infoDlg.querySelectorAll('.plb-if-form [data-k]').forEach(el=>{ meta[el.dataset.k] = el.dataset.bool ? el.checked : el.value; });
      const r=await regCall('PATCH', '/api/media/assets/'+encodeURIComponent(_info.id), {meta});
      if(!r) return;
      toast(T('plugin.player.if_saved','Métadonnées enregistrées'),'info');
      await loadAssets(); _ldSig=''; renderLoaded(); libRender(); openInfo(_info.id, 'meta');
    };
    infoDlg.querySelector('.plb-if-thumbbtn').onclick=()=>{ if(_info) openThumb(_info); };
    infoDlg.querySelector('.plb-if-thumbreset').onclick=async ()=>{
      if(!_info) return; _th.aid=_info.id; await thSave({reset:true});
    };
    infoDlg.querySelector('.plb-if-copies').onclick=async ev=>{
      const d=ev.target.closest('[data-del-copy]'), f=ev.target.closest('[data-forget]');
      if(!_info || (!d && !f)) return;
      if(d){
        const okc = window.mxlConfirm ? await window.mxlConfirm({danger:true, message:T('plugin.player.if_del_copy_confirm','Supprimer cette copie du disque ? Le média et ses métadonnées restent dans la base.')}) : false;
        if(!okc) return;
        if(!await regCall('DELETE', '/api/media/assets/'+encodeURIComponent(_info.id), {node_id:+d.dataset.delCopy, path:d.dataset.path})) return;
      } else if(!await regCall('POST', '/api/media/assets/'+encodeURIComponent(_info.id)+'/forget', {node_id:+f.dataset.forget, path:f.dataset.path})) return;
      await loadAssets(); libRender(); openInfo(_info.id, 'where');
    };
    infoDlg.querySelector('.plb-if-delall').onclick=async ()=>{
      if(!_info) return;
      const n=(_info.copies||[]).filter(c=>c.state==='present' && c.location!=='share').length;
      const okc = window.mxlConfirm ? await window.mxlConfirm({danger:true, message:T('plugin.player.if_del_all_confirm','Supprimer le média « {m} » : ses {n} copie(s) sur les nœuds, ses métadonnées et sa vignette ? Les copies sur un partage réseau ne sont pas touchées.').replace('{m}', _info.name).replace('{n}', n)}) : false;
      if(!okc) return;
      if(!await regCall('DELETE', '/api/media/assets/'+encodeURIComponent(_info.id))) return;
      infoDlg.close(); await loadAssets(); _ldSig=''; renderLoaded(); libRender();
      toast(T('plugin.player.if_deleted','Média supprimé'),'info');
    };
    thDlg.querySelector('.plb-th-save').onclick=()=>thSave({t:_th.t});
    thDlg.querySelector('.plb-th-reset').onclick=()=>thSave({reset:true});
    thDlg.querySelector('.plb-th-cancel').onclick=()=>thDlg.close();
    thDlg.addEventListener('click', ev=>{ if(ev.target===thDlg) thDlg.close(); });
    // Vue Média : fiche du média chargé.
    let _ldSig='';
    function renderLoaded(){
      syncView();
      const f=S.file||'', asset=lib.byPath[f];
      const i=(asset && techInfo(asset.tech)) || lib.info[f] || (lib.files.find(x=>x.path===f)||{}).info;
      const lf=lib.files.find(x=>x.path===f);
      const sig=f+'|'+(i?1:0)+'|'+(lf?lf.thumb||1:0)+'|'+(asset?asset.id+(asset.thumb&&asset.thumb.v)+asset.updated_at:''); if(sig===_ldSig) return; _ldSig=sig;
      $('.plb-mv-name').textContent = f ? (asset ? ((asset.meta||{}).title || asset.name) : baseName(f)) : T('plugin.player.lib_nothing','Aucun média chargé');
      $('.plb-mv-path').textContent = f && f.includes('/') ? f : '';
      $('.plb-mv-empty').hidden = !!f;
      $('.plb-mv-add').hidden = !f;
      const facts=[];
      if(i){
        facts.push([T('plugin.player.lib_col_dur','Durée'), fmtDur(i.duration)]);
        if(i.width) facts.push([T('plugin.player.mv_video','Vidéo'),
          `${i.width}×${i.height} · ${fmtFmt(i)}`]);
        facts.push([T('plugin.player.lib_col_audio','Audio'), fmtAudio(i)]);
      }
      if(lf && lf.size) facts.push([T('plugin.player.lib_col_size','Taille'), fmtSize(lf.size)]);
      $('.plb-mv-facts').innerHTML = facts.map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('');
      const im=$('.plb-mv-thumb');
      const thumbOk = f && !/^https?:/.test(f) && (!i || i.width);
      if(thumbOk){ im.src = asset ? assetThumb(asset) : thumbUrl(f, lf && lf.thumb); im.hidden=false; } else im.hidden=true;
      const ib=$('.plb-mv-thumbbtn'); ib.hidden = !asset; ib.dataset.aid = asset ? asset.id : '';
      if(f && !i && !asset && !/^https?:/.test(f)) api('/media_info',{files:[f]}).then(r=>r.json()).then(d=>{ Object.assign(lib.info,d.info||{}); _ldSig=''; renderLoaded(); }).catch(()=>{});
    }

    // ── timeline ────────────────────────────────────────────────────────
    const tl = $('.plb-timeline');
    function tlRatio(ev){
      const r=tl.getBoundingClientRect();
      return Math.min(1, Math.max(0, (ev.clientX-r.left)/r.width));
    }
    const tlTc = $('.plb-tl-tc');
    function showTlTc(ev){
      const dur=S.duration||0; if(!tlTc||dur<=0){ if(tlTc) tlTc.hidden=true; return; }
      const ratio=tlRatio(ev), t=ratio*dur;
      tlTc.hidden=false;
      tlTc.style.left=(ratio*100)+'%';
      tlTc.textContent=tc(t).slice(0,11);
    }
    tl.addEventListener('pointermove', ev=>{ if(!dragging) showTlTc(ev); });
    tl.addEventListener('pointerleave', ()=>{ if(tlTc) tlTc.hidden=true; });
    tl.addEventListener('pointerdown', ev=>{
      const dur=S.duration||0; if(dur<=0) return;
      dragging=true; tl.setPointerCapture(ev.pointerId);
      const upd=e=>{ const ratio=tlRatio(e), t=ratio*dur;
                     $('.plb-progress').style.width=(ratio*100)+'%';
                     $('.plb-playhead').style.left=(ratio*100)+'%';
                     if(tlTc){ tlTc.hidden=false; tlTc.style.left=(ratio*100)+'%'; tlTc.textContent=tc(t).slice(0,11); } };
      upd(ev);
      const move=e=>upd(e);
      const up=async e=>{
        dragging=false; tl.releasePointerCapture(ev.pointerId);
        tl.removeEventListener('pointermove',move); tl.removeEventListener('pointerup',up);
        if(tlTc) tlTc.hidden=true;
        await api('/seek',{seconds:tlRatio(e)*dur}); setTimeout(refresh,400);
      };
      tl.addEventListener('pointermove',move); tl.addEventListener('pointerup',up);
    });

    // ── VU-mètres (construits une fois) ─────────────────────────────────
    function buildMeters(){
      const host=$('.plb-meters'); host.innerHTML='';
      for(let c=0;c<A_CH;c++){
        const m=document.createElement('div'); m.className='plb-meter';
        m.innerHTML=`<div class="plb-meter-bar" title="Molette = gain"><div class="plb-meter-fill"></div><div class="plb-meter-peak"></div></div>
          <span class="plb-meter-ch">${c+1}</span>
          <button type="button" class="plb-meter-src" title="${T('plugin.player.route_tip','Canal source envoyé sur cette sortie')}">—</button>
          <div class="plb-meter-btns"><button data-k="m" title="${T('plugin.player.mute_tip','Mute : coupe cette sortie à l\'antenne')}">M</button><button data-k="s" title="${T('plugin.player.solo_tip','Solo : écouter cette sortie dans le monitoring (l\'antenne n\'est pas touchée)')}">S</button></div>`;
        const bar=m.querySelector('.plb-meter-bar');
        bar.addEventListener('wheel', ev=>{ ev.preventDefault();
          audio.gain[c]=Math.max(0,Math.min(4,(audio.gain[c]??1)+(ev.deltaY<0?0.1:-0.1)));
          m.querySelector('.plb-meter-ch').textContent=Math.abs((audio.gain[c]||1)-1)<0.05?(c+1):((audio.gain[c]||1).toFixed(1)+'×');
          pushAudio();
        }, {passive:false});
        // Routage : l'étiquette dit ce que reçoit la sortie ; un clic ouvre la matrice sur sa ligne.
        m.querySelector('.plb-meter-src').onclick=()=>openRouting(c);
        m.querySelector('[data-k="m"]').onclick=()=>{ audio.mute[c]=!audio.mute[c]; pushAudio(); renderAudioBtns(); };
        m.querySelector('[data-k="s"]').onclick=()=>{ audio.solo[c]=!audio.solo[c]; pushAudio(); renderAudioBtns(); if(rtDlg.open) drawRouting(); };
        host.appendChild(m);
      }
    }
    // Le /state du rafraîchissement (toutes les 100 ms en lecture) RÉÉCRIVAIT `audio` avant que le
    // clic parte (envoi différé de 150 ms) : le bouton revenait, l'envoi portait l'ancienne valeur,
    // et M/S « ne marchaient qu'une fois sur deux » (signalé le 2026-10-11). L'état local fait foi
    // tant qu'un envoi est en attente et une seconde après.
    let _audioT=null, _audioDirty=0;
    function pushAudio(){ _audioDirty=Date.now(); clearTimeout(_audioT);
      _audioT=setTimeout(()=>{ _audioDirty=Date.now(); api('/audio',audio); },150); }
    function renderAudioBtns(){
      $$('.plb-meter').forEach((m,c)=>{
        m.querySelector('[data-k="m"]').classList.toggle('on', !!audio.mute[c]);
        m.querySelector('[data-k="s"]').classList.toggle('on', !!audio.solo[c]);
      });
    }
    // Options des sélecteurs = canaux SOURCE du clip chargé (P1… pour une piste mono, P2.1… pour
    // une piste multicanal). Un canal routé absent du clip reste affiché « (absent) » : il sortira
    // en silence ici, mais le routage est conservé pour le clip suivant qui le porte.
    // Étiquette sous chaque vu-mètre = canal source reçu, lisible sans rien ouvrir : en couleur
    // d'accent quand ce n'est pas le routage par défaut (sortie n ← canal n), barrée quand la
    // sortie est muette (coupée, ou canal absent du clip). La matrice (pop-up) sert à modifier.
    let _srcSig='', _sources=[], _route=[], _mon=[1,2], _monOk=false;
    function srcLabel(i){ const x=_sources.find(x=>x.index===i); return x?x.label:String(i); }
    function renderRoute(sources, route){
      sources=sources||[]; route=route||[];
      const mon=(S.audio&&S.audio.monitor)||[1,2], monOk=!!S.monitor_output;
      const sig=JSON.stringify([sources.map(x=>x.label), route, mon, monOk]);
      if(sig===_srcSig) return; _srcSig=sig;
      _sources=sources; _route=route.slice(); _mon=mon.slice(); _monOk=monOk;
      $$('.plb-meter').forEach((m,c)=>{
        const b=m.querySelector('.plb-meter-src'); if(!b) return;
        const cur=route[c]??(c+1), off=cur===0, absent=cur>sources.length;
        b.textContent = off ? '—' : srcLabel(cur);
        b.classList.toggle('is-off', off || absent);
        b.classList.toggle('is-moved', !off && !absent && cur!==c+1);
        b.title = off ? T('plugin.player.route_off','Sortie coupée')
                : absent ? srcLabel(cur)+' '+T('plugin.player.route_absent','(absent)')
                : T('plugin.player.route_tip','Canal source envoyé sur cette sortie');
      });
      if(rtDlg.open) drawRouting();
    }
    // ── Matrice de routage : une ligne par sortie, une colonne par canal source du clip ──
    const rtDlg=$('.plb-route-dlg');
    let _rtFocus=-1;
    function drawRouting(){
      const n=Math.max(_sources.length, ..._route.filter(x=>x>0), ...(_monOk?_mon.filter(x=>x>0):[]));
      const cols=[]; for(let i=1;i<=n;i++) cols.push(i);
      let h='<thead><tr><th></th>'+cols.map(i=>`<th class="${i>_sources.length?'is-absent':''}">${srcLabel(i)}</th>`).join('')+'</tr></thead><tbody>';
      for(let o=0;o<A_CH;o++){
        const cur=_route[o]??(o+1);
        h+=`<tr class="${o%2?'pair-end':''}${o===_rtFocus?' is-focus':''}"><th>${T('plugin.player.route_out','sortie')} ${o+1}</th>`+
          cols.map(i=>`<td><button type="button" class="plb-rt-cell${cur===i?' on':''}" data-o="${o}" data-s="${i}"
            aria-pressed="${cur===i}" aria-label="${T('plugin.player.route_out','sortie')} ${o+1} ← ${srcLabel(i)}"></button></td>`).join('')+'</tr>';
      }
      // Sortie MONITORING (écoute, 2 canaux) : mêmes colonnes, sans effet sur l'antenne. Un S allumé
      // sous les vu-mètres prend la main sur ces deux lignes : elles passent en retrait.
      const soloOn=(audio.solo||[]).some(Boolean);
      if(_monOk){
        const lr=[T('plugin.player.route_mon_l','monitoring G'), T('plugin.player.route_mon_r','monitoring D')];
        for(let m=0;m<2;m++){
          const cur=_mon[m]??(m+1);
          h+=`<tr class="plb-rt-mon${m===0?' first':''}${soloOn?' is-overridden':''}"><th>${lr[m]}</th>`+
            cols.map(i=>`<td><button type="button" class="plb-rt-cell${cur===i?' on':''}" data-m="${m}" data-s="${i}"
              aria-pressed="${cur===i}" aria-label="${lr[m]} ← ${srcLabel(i)}"></button></td>`).join('')+'</tr>';
        }
      }
      const t=rtDlg.querySelector('.plb-rt-grid'); t.innerHTML=h+'</tbody>';
      const sn=rtDlg.querySelector('.plb-rt-solo');
      if(sn){ const on=(audio.solo||[]).map((x,i)=>x?i+1:0).filter(Boolean);
        sn.hidden = !(_monOk && on.length);
        sn.textContent = T('plugin.player.route_solo_note','Écoute prise par le solo (sortie {o}) : les lignes monitoring reprennent la main quand aucun S n\'est allumé.').replace('{o}', on.join(', ')); }
      rtDlg.querySelector('.plb-rt-empty').hidden = _sources.length>0;
    }
    async function setRoute(route){
      _route=route.slice(); drawRouting();
      await api('/audio_route',{route}); _srcSig=''; refresh();
    }
    function openRouting(focus){
      _rtFocus = (typeof focus==='number') ? focus : -1;
      drawRouting();
      rtDlg.querySelector('.plb-rt-title-file').textContent = S.file ? ' · '+S.file.split('/').pop() : '';
      if(!rtDlg.open) rtDlg.showModal();
      const f=rtDlg.querySelector(_rtFocus>=0 ? `.plb-rt-cell[data-o="${_rtFocus}"]` : '.plb-rt-cell');
      if(f) f.focus();
    }
    rtDlg.querySelector('.plb-rt-grid').onclick=ev=>{
      const b=ev.target.closest('.plb-rt-cell'); if(!b) return;
      if(b.dataset.m!=null){                    // ligne monitoring
        const m=+b.dataset.m, src=+b.dataset.s, mon=_mon.slice();
        mon[m] = (mon[m]===src) ? 0 : src;
        _mon=mon; drawRouting();
        api('/audio_route',{monitor:mon}).then(()=>{ _srcSig=''; refresh(); });
        return;
      }
      const o=+b.dataset.o, src=+b.dataset.s, r=[];
      for(let c=0;c<A_CH;c++) r.push(_route[c]??(c+1));
      r[o] = (r[o]===src) ? 0 : src;           // re-clic sur le point posé = couper la sortie
      setRoute(r);
    };
    rtDlg.querySelector('.plb-rt-identity').onclick=()=>{ const r=[]; for(let c=0;c<A_CH;c++) r.push(c+1); setRoute(r); };
    rtDlg.querySelector('.plb-rt-mute').onclick=()=>setRoute(new Array(A_CH).fill(0));
    rtDlg.querySelector('.plb-rt-close').onclick=()=>rtDlg.close();
    rtDlg.addEventListener('click', ev=>{ if(ev.target===rtDlg) rtDlg.close(); });   // clic hors cadre
    $('.plb-route-btn').onclick=()=>openRouting();
    function renderLevels(levels){
      $$('.plb-meter').forEach((m,c)=>{
        const v=Math.min(1,(levels&&levels[c])||0);
        const fill=m.querySelector('.plb-meter-fill'); fill.style.transform='scaleY('+v+')';
        const peak=m.querySelector('.plb-meter-peak');
        const prev=parseFloat(peak.dataset.p||'0'); const np=v>prev?v:prev*0.92;
        peak.dataset.p=np; peak.style.bottom=(np*100)+'%';
      });
    }

    // ── playlist (table à colonnes configurables) ───────────────────────
    // Colonnes optionnelles (les colonnes #, Clip, Statut, action restent toujours visibles).
    const PL_COLS = [
      {key:'in',     label:T('plugin.player.col_in',     'TC Début')},
      {key:'out',    label:T('plugin.player.col_out',    'TC Fin')},
      {key:'dur',    label:T('plugin.player.col_dur',    'Durée')},
      {key:'airin',  label:T('plugin.player.col_airin',  'Antenne Déb.')},
      {key:'airout', label:T('plugin.player.col_airout', 'Antenne Fin')},
      {key:'loop',   label:T('plugin.player.col_loop',   'Loop')},
      {key:'pause',  label:T('plugin.player.col_pause',  'Pause fin')},
    ];
    const COLS_KEY='plb-pl-cols';
    const COLS_DEF={in:true,out:true,dur:true,airin:false,airout:false,loop:true,pause:false};
    function colsVis(){
      let v={}; try{ v=JSON.parse(localStorage.getItem(COLS_KEY)||'{}'); }catch(_){}
      return Object.assign({}, COLS_DEF, v);
    }
    function setCol(k,on){ const v=colsVis(); v[k]=on; localStorage.setItem(COLS_KEY,JSON.stringify(v)); renderPlaylist(); }
    let plEditing=false;   // empêche le refresh de réécraser une cellule en cours d'édition

    function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
    function baseName(p){ const s=String(p||''); const i=s.lastIndexOf('/'); return i>=0?s.slice(i+1):s; }
    // TC <-> secondes (accepte SS, SS.s, MM:SS, HH:MM:SS, HH:MM:SS:FF)
    function parseTc(str){
      str=String(str||'').trim(); if(!str) return null;
      const p=str.split(':').map(x=>x.trim());
      let sec=null;
      if(p.length===1) sec=parseFloat(p[0]);
      else if(p.length===2) sec=(+p[0])*60+parseFloat(p[1]);
      else if(p.length===3) sec=(+p[0])*3600+(+p[1])*60+parseFloat(p[2]);
      else if(p.length===4) sec=(+p[0])*3600+(+p[1])*60+(+p[2])+(parseFloat(p[3])||0)/outFps;
      return (sec==null||isNaN(sec))?null:Math.max(0,sec);
    }
    function effDur(it){
      const d=it.duration||0;
      const o=(it.out!=null)?it.out:d, i=it.in||0;
      const e=o-i; return (e>0)?e:d;
    }
    // modèle "propre" envoyé au backend (sans la durée, recalculée côté script)
    function plModel(){ return (S.playlist||[]).map(it=>({file:it.file,in:it.in,out:it.out,loop:!!it.loop,pause:!!it.pause})); }
    async function savePlaylist(arr){ await api('/playlist',{files:arr}); setTimeout(refresh,200); }

    function renderColsPop(){
      const pop=$('.plb-cols-pop'); const v=colsVis();
      pop.innerHTML=PL_COLS.map(c=>`<label><input type="checkbox" data-col="${c.key}" ${v[c.key]?'checked':''}> ${c.label}</label>`).join('');
      pop.querySelectorAll('input').forEach(inp=> inp.onchange=()=>setCol(inp.dataset.col, inp.checked));
    }

    function renderPlaylist(){
      if(plEditing) return;
      const tbl=$('.plb-pl-table'), thead=tbl.querySelector('thead'), tbody=tbl.querySelector('tbody');
      const pl=S.playlist||[]; const cur=S.pl_index; const v=colsVis();
      $('.plb-pl-empty').hidden = !!pl.length; tbl.hidden = !pl.length;
      // en-tête
      let th='<tr><th>#</th><th>' + T('plugin.player.col_clip','Clip') + '</th>';
      PL_COLS.forEach(c=>{ if(v[c.key]) th+=`<th>${c.label}</th>`; });
      th+='<th>' + T('plugin.player.col_state','État') + '</th><th></th></tr>';
      thead.innerHTML=th;
      // corps
      let air=0; tbody.innerHTML='';
      pl.forEach((it,i)=>{
        const tr=document.createElement('tr');
        if(i===cur) tr.classList.add('current'); if(i===plSel) tr.classList.add('sel');
        const isNext = cur>=0 && pl.length>1 && i===((cur+1)%pl.length);
        const e=effDur(it), airin=air, airout=air+e; air=airout;
        let cells=`<td class="plb-col-idx">${i+1}</td>`+
          `<td class="plb-col-name"><span class="plb-nm" title="${esc(it.file)}">${esc(baseName(it.file))}</span></td>`;
        PL_COLS.forEach(c=>{ if(!v[c.key]) return;
          if(c.key==='in')   cells+=`<td class="plb-col-tc"><span class="plb-tc-cell" data-edit="in">${it.in!=null?tc(it.in).slice(0,8):'—'}</span></td>`;
          else if(c.key==='out') cells+=`<td class="plb-col-tc"><span class="plb-tc-cell" data-edit="out">${it.out!=null?tc(it.out).slice(0,8):'—'}</span></td>`;
          else if(c.key==='dur') cells+=`<td class="plb-col-tc ${it.duration?'':'muted'}">${it.duration?tc(e).slice(0,8):'…'}</td>`;
          else if(c.key==='airin')  cells+=`<td class="plb-col-tc muted">${tc(airin).slice(0,8)}</td>`;
          else if(c.key==='airout') cells+=`<td class="plb-col-tc muted">${tc(airout).slice(0,8)}</td>`;
          else if(c.key==='loop')  cells+=`<td class="plb-col-loop"><input type="checkbox" ${it.loop?'checked':''}></td>`;
          else if(c.key==='pause') cells+=`<td class="plb-col-pause"><input type="checkbox" title="${T('plugin.player.freeze_tip','Pause sur dernière image en fin de clip')}" ${it.pause?'checked':''}></td>`;
        });
        let tag=''; if(i===cur) tag='<span class="plb-pl-tag pgm">PGM</span>';
        else if(isNext && S.pl_auto) tag='<span class="plb-pl-tag pvw">NEXT</span>';
        cells+=`<td>${tag}</td><td><button class="plb-pl-del" title="${T('plugin.player.remove_tip','Retirer')}">✕</button></td>`;
        tr.innerHTML=cells;
        tr.onclick=()=>{ plSel=i; tbody.querySelectorAll('tr').forEach(r=>r.classList.remove('sel')); tr.classList.add('sel'); };
        tr.ondblclick=()=>loadClip(i,false);
        // édition In/Out (TC)
        tr.querySelectorAll('.plb-tc-cell').forEach(cell=>{
          cell.onclick=(ev)=>{ ev.stopPropagation(); editTc(cell, i, cell.dataset.edit); };
        });
        const lp=tr.querySelector('.plb-col-loop input');
        if(lp) lp.onchange=(ev)=>{ ev.stopPropagation(); const a=plModel(); a[i].loop=lp.checked; savePlaylist(a); };
        const pa=tr.querySelector('.plb-col-pause input');
        if(pa) pa.onchange=(ev)=>{ ev.stopPropagation(); const a=plModel(); a[i].pause=pa.checked; savePlaylist(a); };
        const del=tr.querySelector('.plb-pl-del');
        if(del) del.onclick=(ev)=>{ ev.stopPropagation(); const a=plModel(); a.splice(i,1); if(plSel>=a.length) plSel=-1; savePlaylist(a); };
        tbody.appendChild(tr);
      });
    }
    function editTc(cell, i, field){
      plEditing=true;
      const cur=S.playlist[i][field];
      const inp=document.createElement('input'); inp.className='plb-tc-edit';
      inp.value = cur!=null ? tc(cur).slice(0,8) : '';
      inp.placeholder='HH:MM:SS';
      cell.replaceWith(inp); inp.focus(); inp.select();
      const commit=(save)=>{
        plEditing=false;
        if(save){ const a=plModel(); a[i][field]= inp.value.trim()? parseTc(inp.value) : null;
          // cohérence : out > in
          if(a[i].in!=null && a[i].out!=null && a[i].out<=a[i].in){ toast(T('plugin.player.tc_order','TC Fin doit être > TC Début'),'warning'); }
          else savePlaylist(a); return;
        }
        renderPlaylist();
      };
      inp.onkeydown=(e)=>{ if(e.key==='Enter') commit(true); else if(e.key==='Escape') commit(false); };
      inp.onblur=()=>commit(true);
    }
    async function addToPlaylist(f){
      if(!f){ toast('Indiquez un fichier','warning'); return; }
      if(f.startsWith('ext:') && lib.regOk){
        const lp=await importShare(f);
        if(lp) return addToPlaylist(lp);
        return;
      }
      if(f.startsWith('ext:')){            // repli sans base des médias : copie par le player
        const r = await (await api('/pl_add',{file:f})).json().catch(()=>({}));
        if(r && r.ok===false){ toast(r.error||'Erreur','error'); return; }
        toast(T('plugin.player.net_copy_then_add','Copie locale en cours, ajout à la playlist à la fin'),'info'); return;
      }
      const a=plModel(); a.push({file:f,in:null,out:null,loop:false,pause:false});
      await api('/playlist',{files:a}); toast(T('plugin.player.added','Ajouté : ')+baseName(f),'info'); setTimeout(refresh,250);
    }
    // play=false => charge le clip calé sur sa 1re image, en pause (cue) ; double-clic.
    // play=true  => mise à l'antenne (lecture) ; bouton TAKE.
    async function loadClip(i, play){
      if(i==null||i<0){ toast(T('plugin.player.pick_clip','Sélectionnez un clip'),'warning'); return; }
      await api('/plgoto',{index:i, play:!!play}); setTimeout(refresh,400);
    }

    // ── actions ─────────────────────────────────────────────────────────
    // cue=true : chargé calé sur sa 1re image, en pause (geste de la bibliothèque).
    // ── Serveur réseau → BASE DES MÉDIAS : l'orchestrateur vérifie le fichier à la source (un
    // fichier illisible n'est pas copié), le copie sur le nœud de ce player, l'enregistre (la source
    // reste suivie comme copie « partage »). Renvoie le chemin local, ou null (erreur affichée).
    let _impBusy=false;
    async function importShare(f){
      if(_impBusy){ toast(T('plugin.player.imp_busy','Un import est déjà en cours'),'warning'); return null; }
      _impBusy=true;
      try{
        const st=await regCall('POST','/api/media/import_share',{vmid, path:f.slice(4)});
        if(!st) return null;
        toast(T('plugin.player.imp_start','Import dans la base : vérification puis copie de {n}…').replace('{n}', baseName(f)),'info');
        for(;;){
          await new Promise(r=>setTimeout(r,1500));
          const j=await (await fetch('/api/media/scan')).json().catch(()=>({}));
          if(j.running) continue;
          if(j.error){ toast(j.error,'error'); return null; }
          await loadAssets(); libRender();
          return (j.result||{}).local_path || null;
        }
      } finally { _impBusy=false; }
    }
    async function load(f, cue){
      if(!f){ toast(T('plugin.player.lib_pick','Indiquez un fichier'),'warning'); return; }
      if(f.startsWith('ext:') && lib.regOk){
        const lp=await importShare(f);
        if(lp) return load(lp, cue);
        return;
      }
      if(f.startsWith('ext:')){            // repli sans base des médias : copie par le player
        const r = await (await api('/file',{file:f, cue:!!cue})).json().catch(()=>({}));
        if(r && r.ok===false){ toast(r.error||'Erreur','error'); return; }
        toast(T('plugin.player.net_copy_then_play','Copie locale en cours, lecture à la fin'),'info'); setTimeout(refresh,500); return;
      }
      await api('/file',{file:f, cue:!!cue});
      toast((cue ? T('plugin.player.cued_prefix','Chargé : ') : T('plugin.player.playing_prefix','Lecture : '))+baseName(f),'info');
      setTimeout(()=>{ refresh(); loadFiles(); },500);   // récents à jour
    }

    $('.plb-load').onclick = ()=> load($('.plb-file').value.trim(), true);
    $('.plb-add').onclick  = ()=> addToPlaylist($('.plb-file').value.trim());
    $('.plb-file').onkeydown = e=>{ if(e.key==='Enter') load($('.plb-file').value.trim(), true); };

    $('.plb-play').onclick  = async ()=>{ await api('/play',{});  refresh(); };
    $('.plb-pause').onclick = async ()=>{ await api('/pause',{}); refresh(); };
    $('.plb-cue').onclick   = async ()=>{ await api('/cue',{});   toast('Cue','info'); setTimeout(refresh,400); };
    $('.plb-start').onclick = async ()=>{ await api('/seek',{seconds:0}); setTimeout(refresh,400); };
    // Fichier en cours d'enregistrement : sa « fin » n'est qu'une fin provisoire — y aller, c'est
    // rejoindre le direct (quelques secondes derrière ce qui est écrit), pas se poser sur le bord.
    $('.plb-end').onclick   = async ()=>{
      if(S.recording_source){ await api('/chase_live',{}); }
      else { await api('/seek',{seconds:Math.max(0,(S.duration||0)-0.1)}); }
      setTimeout(refresh,400); };
    $('.plb-live').onclick  = async ()=>{ await api('/chase_live',{}); setTimeout(refresh,400); };
    $('.plb-stepf').onclick = async ()=>{ await api('/step',{frames:1});  setTimeout(refresh,400); };
    $('.plb-stepb').onclick = async ()=>{ await api('/step',{frames:-1}); setTimeout(refresh,400); };
    $('.plb-loop').onchange = async (e)=>{ await api('/loop',{loop:e.target.checked}); };

    $('.plb-in').onclick    = async ()=>{ await api('/in',{});  toast('Mark In','info'); setTimeout(refresh,300); };
    $('.plb-out').onclick   = async ()=>{ await api('/out',{}); toast('Mark Out','info'); setTimeout(refresh,300); };
    $('.plb-clear').onclick = async ()=>{ await api('/clearmarks',{}); setTimeout(refresh,300); };
    $('.plb-rangeloop').onchange = async (e)=>{ await api('/rangeloop',{on:e.target.checked}); };

    $$('.plb-sp').forEach(b=> b.onclick=async ()=>{ await api('/speed',{speed:parseFloat(b.dataset.sp)}); setTimeout(refresh,400); });
    $('.plb-end-action').onchange = async (e)=>{ await api('/endaction',{mode:e.target.value}); };

    $('.plb-prev').onclick = async ()=>{ await api('/plprev',{play:!!S.playing}); setTimeout(refresh,400); };
    $('.plb-next').onclick = async ()=>{ await api('/plnext',{play:!!S.playing}); setTimeout(refresh,400); };
    $('.plb-take').onclick = ()=> loadClip(plSel, true);   // TAKE : mise à l'antenne (lecture)
    $('.plb-pl-auto').onchange = async (e)=>{ await api('/plopts',{auto:e.target.checked}); };
    $('.plb-pl-loop').onchange = async (e)=>{ await api('/plopts',{loop:e.target.checked}); };

    // sélecteur de colonnes
    renderColsPop();
    const colsBtn=$('.plb-cols-btn'), colsPop=$('.plb-cols-pop');
    colsBtn.onclick=(e)=>{ e.stopPropagation(); colsPop.hidden=!colsPop.hidden; listsPop.hidden=true; };

    // export / import de playlists (dossier MEDIA_ROOT/Playlist côté container)
    const listsBtn=$('.plb-loadlist-btn'), listsPop=$('.plb-lists-pop');
    $('.plb-savelist').onclick = async ()=>{
      const name=(window.prompt(T('plugin.player.pl_name_prompt','Nom de la playlist à enregistrer :'),'')||'').trim();
      if(!name) return;
      const r=await (await api('/savelist',{name})).json();
      if(r&&r.ok) toast(T('plugin.player.pl_saved','Playlist enregistrée : ')+r.name,'info');
      else toast(T('plugin.player.pl_save_fail','Échec enregistrement : ')+((r&&r.error)||'?'),'error');
    };
    async function openLists(){
      listsPop.hidden=false; colsPop.hidden=true;
      listsPop.innerHTML='<div class="plb-list-empty">Chargement…</div>';
      let data; try{ data=await (await api('/lists')).json(); }catch(e){ data=null; }
      const lists=(data&&data.lists)||[];
      if(!lists.length){ listsPop.innerHTML=('<div class="plb-list-empty">' + T('plugin.player.no_playlist','Aucune playlist enregistrée.') + '</div>'); return; }
      listsPop.innerHTML='';
      lists.forEach(l=>{
        const row=document.createElement('div'); row.className='plb-list-row';
        row.innerHTML=`<span class="plb-list-name" title="${esc(l.name)}">${esc(l.name)}</span><span class="plb-list-n">${l.items} clip${l.items>1?'s':''}</span>`;
        row.onclick=async ()=>{ listsPop.hidden=true;
          const r=await (await api('/loadlist',{name:l.name})).json();
          if(r&&r.ok){ plSel=-1; toast(T('plugin.player.pl_loaded','Playlist chargée : ')+l.name+' ('+r.count+' clips)','info'); setTimeout(refresh,300); }
          else toast(T('plugin.player.pl_load_fail','Échec chargement : ')+((r&&r.error)||'?'),'error');
        };
        listsPop.appendChild(row);
      });
    }
    listsBtn.onclick=(e)=>{ e.stopPropagation(); if(listsPop.hidden) openLists(); else listsPop.hidden=true; };

    this._onDocClick=(e)=>{
      if(!colsPop.hidden && !colsPop.contains(e.target) && e.target!==colsBtn) colsPop.hidden=true;
      if(!listsPop.hidden && !listsPop.contains(e.target) && e.target!==listsBtn) listsPop.hidden=true;
    };
    document.addEventListener('click', this._onDocClick);

    // Aperçu : route le moniteur global WebRTC sur la sortie de ce player.
    function monitorThis(){
      const hn=inst.hostname||''; if(!hn){ toast('Hostname inconnu','warning'); return; }
      // Sortie MONITORING (2 canaux réglés dans la matrice) si l'élément la publie ; sinon l'antenne.
      if(window.MXLMonitor){ window.MXLMonitor.send(hn,hn,hn+(S.monitor_output?'_monitor':'_audio')); }
      else toast('Moniteur indisponible','warning');
    }
    $('.plb-monitor').onclick = ()=>{ monitorThis(); if(window.MXLMonitor&&window.MXLMonitor.toggle) window.MXLMonitor.toggle(); };

    // ── Monitor dédié — s'affiche dans la zone aperçu existante ─
    const previewPh = $('.plb-preview-ph');
    const dedPanel  = $('.plb-ded-panel');
    const dedLog    = $('.plb-ded-log');
    const dedIframe = $('.plb-ded-iframe');
    const dedCrWrap = $('.plb-ded-create-wrap');

    function dedOpen()  { previewPh.style.display='none'; dedPanel.style.display=''; }
    function dedClose() {
      dedPanel.style.display='none'; dedIframe.src='';
      previewPh.style.display='';
      $('.plb-ded-btn').textContent=T('plugin.player.ded_monitor','Monitor dédié');
    }

    function dedShowStream(embedUrl){
      dedCrWrap.style.display = 'none';
      dedLog.style.display    = 'none';
      dedIframe.src           = embedUrl;
      dedIframe.style.display = '';
      $('.plb-ded-btn').textContent = T('plugin.player.monitor_ok','Monitor dédié ✓');
    }
    function dedShowCreate(){
      dedCrWrap.style.display = '';
      dedLog.style.display    = 'none';
      dedIframe.style.display = 'none';
    }

    async function openDedicated(){
      if(dedPanel.style.display !== 'none'){ dedClose(); return; }
      dedOpen(); dedShowCreate();
      try {
        const d = await fetch(`/api/player/${vmid}/dedicated_monitor`).then(r=>r.json());
        if(d.exists && d.embed_url) dedShowStream(d.embed_url);
      } catch {}
    }

    async function createDedicated(){
      const createBtn = $('.plb-ded-create');
      createBtn.disabled = true;
      dedLog.textContent = ''; dedLog.style.display = '';
      dedCrWrap.querySelector('p').style.display = 'none';
      try {
        const resp = await fetch(`/api/player/${vmid}/dedicated_monitor`, {method:'POST'});
        const reader = resp.body.getReader(); const dec = new TextDecoder();
        let embedUrl = null;
        while(true){
          const {done, value} = await reader.read(); if(done) break;
          const chunk = dec.decode(value);
          dedLog.textContent += chunk; dedLog.scrollTop = dedLog.scrollHeight;
        }
        const s = await fetch(`/api/player/${vmid}/dedicated_monitor`).then(r=>r.json());
        if(s.embed_url) setTimeout(()=>{ dedShowStream(s.embed_url); }, 600);
        else { createBtn.disabled=false; dedCrWrap.querySelector('p').style.display=''; }
      } catch(e){
        dedLog.textContent += (T('plugin.player.error_nl','\n❌ Erreur : ') + e.message); createBtn.disabled=false;
      }
    }

    $('.plb-ded-btn').onclick    = openDedicated;
    $('.plb-ded-create').onclick = createDedicated;

    // ── raccourcis clavier (quand le panneau a le focus) ────────────────
    function onKey(e){
      if(!el.contains(document.activeElement) && document.activeElement!==document.body) {}
      if(['INPUT','SELECT','TEXTAREA'].includes((e.target.tagName||''))) return;
      const k=e.key;
      if(k===' '){ e.preventDefault(); (S.playing?api('/pause',{}):api('/play',{})).then(refresh); }
      else if(k==='ArrowRight'){ e.preventDefault(); api('/step',{frames:1}).then(()=>setTimeout(refresh,300)); }
      else if(k==='ArrowLeft'){ e.preventDefault(); api('/step',{frames:-1}).then(()=>setTimeout(refresh,300)); }
      else if(k==='j'||k==='J'){ api('/speed',{speed:0.5}).then(()=>setTimeout(refresh,300)); }
      else if(k==='k'||k==='K'){ api('/pause',{}).then(refresh); }
      else if(k==='l'||k==='L'){ api('/speed',{speed:2}).then(()=>setTimeout(refresh,300)); }
      else if(k==='i'||k==='I'){ api('/in',{}).then(()=>setTimeout(refresh,300)); }
      else if(k==='o'||k==='O'){ api('/out',{}).then(()=>setTimeout(refresh,300)); }
      else if(k==='Home'){ api('/seek',{seconds:0}).then(()=>setTimeout(refresh,300)); }
      else if(k==='End'){ api('/seek',{seconds:Math.max(0,(S.duration||0)-0.1)}).then(()=>setTimeout(refresh,300)); }
    }
    this._onKey = onKey;
    el.addEventListener('keydown', onKey);

    // ── refresh /state → UI ─────────────────────────────────────────────
    async function refresh(){
      let s; try{ s = await (await api('/state')).json(); }
      catch(e){ status.textContent=T('plugin.player.state_na','état indisponible'); return; }
      S = s; outFps = (s.output&&s.output.fps)||25;
      const dur=s.duration||0, pos=s.position||0;

      // état / clip (badge + couleur du TC via data-st sur l'écran)
      // Le badge d'état passe par le catalogue, comme la ligne d'état sous le lecteur : les deux
      // affichaient le même mot, l'un traduit et l'autre non (signalé en recette le 2026-08-24).
      const st=$('.plb-state'); let stk='stop', stl=T('plugin.player.st_stopped','arrêt');
      if(s.eof){ stk='eof'; stl=T('plugin.player.st_eof','fin'); }
      else if(s.playing){ stk='play'; stl=T('plugin.player.st_playing','lecture'); }
      else if(s.paused){ stk='pause'; stl=T('plugin.player.st_paused','pause'); }
      st.dataset.st=stk; st.textContent=stl;
      $('.plb-screen').dataset.st=stk;
      $('.plb-clip').textContent = s.file || '—';
      $('.plb-clip').title = s.file || '';

      // timecode — mis à jour en interpolation rAF entre les polls
      _tcBase = pos; _tcBaseTime = performance.now(); _tcDur = dur; _tcPlaying = !!s.playing; _tcSpeed = s.speed||1;
      if(!_tcRaf) _tcRaf = requestAnimationFrame(_tcTick);
      const rem = dur>0 ? Math.max(0,dur-pos) : 0;
      const remEl=$('.plb-tc-rem'); remEl.textContent = dur>0 ? tc(rem) : '--:--:--:--';
      remEl.classList.toggle('tail-amber', dur>0 && rem<=10 && rem>3 && s.playing);
      remEl.classList.toggle('tail-red',   dur>0 && rem<=3 && s.playing);

      // badges
      $('.plb-b-fps').textContent = (s.fps||0)+' fps';
      $('.plb-b-src').textContent = s.source&&s.source.width ? `${s.source.width}×${s.source.height}` : 'src ?';
      $('.plb-b-speed').textContent = (s.speed||1)+'×';
      const gapEl=$('.plb-b-gap');
      if(s.video_max_gap_ms){ gapEl.hidden=false; gapEl.textContent='gap '+s.video_max_gap_ms+'ms'; } else gapEl.hidden=true;
      // copie réseau en cours / faite / en échec
      const cp = s.ext_copy || {}, cpEl = $('.plb-net-copy');
      if(cpEl){
        if(cp.state === 'copie' && cp.total) cpEl.textContent = T('plugin.player.net_copying','Copie : {p} % de {n}')
          .replace('{p}', Math.floor(100 * cp.done / cp.total)).replace('{n}', (cp.src||'').split('/').pop());
        else if(cp.state === 'erreur') cpEl.textContent = '⚠ ' + (cp.error || '');
        else cpEl.textContent = '';
      }
      renderLoaded();
      if(lib.tab==='net' && (s.ext_copy||{}).state==='copie') libRender();
      const recEl=$('.plb-b-rec');
      recEl.hidden = !s.recording_source;
      $('.plb-live').hidden = !s.recording_source;
      if(s.recording_source){
        recEl.classList.toggle('plb-b-rec-stalled', !!s.growing_stalled);
        recEl.textContent = s.growing_stalled ? T('plugin.player.rec_stalled','● REC — plus de données')
          : (s.behind_live_s!=null ? T('plugin.player.rec_behind','● REC −{s} s').replace('{s}', Number(s.behind_live_s).toFixed(1)) : '● REC');
        recEl.title = T('plugin.player.rec_tip','Fichier en cours d\'enregistrement : retard sur ce qui est déjà écrit');
      }
      const warnEl=$('.plb-warn');
      if(s.format_warning){ warnEl.textContent='⚠ '+s.format_warning; warnEl.hidden=false; } else { warnEl.hidden=true; }

      // timeline — progress/playhead interpolés par rAF ; marqueurs mis à jour au poll
      if(!dragging){
        if(!_tcPlaying){ // en pause/arrêt le rAF ne tourne pas, on met à jour directement
          const r = dur>0 ? Math.min(100,pos/dur*100) : 0;
          $('.plb-progress').style.width=r+'%'; $('.plb-playhead').style.left=r+'%';
        }
        const inM=$('.plb-mark-in'), outM=$('.plb-mark-out'), rng=$('.plb-range');
        if(dur>0 && s.in_point!=null){ inM.hidden=false; inM.dataset.l='IN'; inM.style.left=(s.in_point/dur*100)+'%'; } else inM.hidden=true;
        if(dur>0 && s.out_point!=null){ outM.hidden=false; outM.dataset.l='OUT'; outM.style.left=(s.out_point/dur*100)+'%'; } else outM.hidden=true;
        if(dur>0 && s.in_point!=null && s.out_point!=null){
          rng.style.display='block'; rng.style.left=(s.in_point/dur*100)+'%'; rng.style.width=((s.out_point-s.in_point)/dur*100)+'%';
        } else rng.style.display='none';
      }
      const mi = s.in_point!=null?tc(s.in_point).slice(0,8):'—', mo=s.out_point!=null?tc(s.out_point).slice(0,8):'—';
      $('.plb-marks-info').textContent = `In ${mi} · Out ${mo}`;
      $('.plb-rangeloop').checked = !!s.range_loop;

      // transport / vitesse / loop
      $('.plb-play').classList.toggle('on', !!s.playing);
      $('.plb-pause').classList.toggle('on', !!s.paused && !s.playing);
      $('.plb-loop').checked = !!s.loop;
      $$('.plb-sp').forEach(b=> b.classList.toggle('on', Math.abs(parseFloat(b.dataset.sp)-(s.speed||1))<1e-3));
      // Ne pas réécrire un menu OUVERT : le rafraîchissement périodique y remettait la valeur et
      // le navigateur repositionnait la liste native (apparue à gauche de l'écran, 2026-10-11).
      { const ea=$('.plb-end-action'), v=s.end_action||'freeze';
        if(document.activeElement!==ea && ea.value!==v) ea.value=v; }

      // playlist
      $('.plb-pl-auto').checked=!!s.pl_auto; $('.plb-pl-loop').checked=!!s.pl_loop;
      if(plSel<0 && s.pl_index>=0) plSel=s.pl_index;
      renderPlaylist();

      // audio
      if(s.audio){
        if(Date.now()-_audioDirty > 1000)
          audio={ mute:(s.audio.mute||[]).slice(), solo:(s.audio.solo||[]).slice(), gain:(s.audio.gain||[]).slice() };
        renderAudioBtns(); renderRoute(s.audio_sources, s.audio.route); }
      renderLevels(s.levels);

      const _etat = s.playing ? T('plugin.player.st_playing','lecture')
                  : (s.paused ? T('plugin.player.st_paused','pause') : T('plugin.player.st_stopped','arrêt'));
      status.textContent = T('plugin.player.status_line', '{etat} · {fps} fps · sortie {sortie} · racine {racine} · v{version}')
        .replace('{etat}', _etat)
        .replace('{fps}', s.fps || 0)
        .replace('{sortie}', s.output ? `${s.output.width}×${s.output.height}@${s.output.fps}` : '?')
        .replace('{racine}', s.media_root)
        .replace('{version}', s.plugin_version);

      // cadence adaptative : rapide en lecture, lent au repos
      schedule(s.playing ? 100 : 1200);
    }

    let _timer=null;
    function schedule(ms){ clearTimeout(_timer); _timer=setTimeout(()=>refresh(), ms); }
    // boucle VU plus fluide que le /state (interpole l'affichage des niveaux)
    let _vu=setInterval(()=>{ if(S.levels) renderLevels(S.levels); }, 120);
    this._vu=_vu;

    buildMeters();
    loadFiles();
    refresh();
    this._cleanup = ()=>{ clearTimeout(_timer); clearInterval(_vu); clearInterval(_binTimer);
      if(_tcRaf){ cancelAnimationFrame(_tcRaf); _tcRaf=null; }
      el.removeEventListener('keydown', onKey);
      if(this._onDocClick) document.removeEventListener('click', this._onDocClick); };
  },
  unmount(){
    try{ this._cleanup && this._cleanup(); }catch(_){}
  }
};
