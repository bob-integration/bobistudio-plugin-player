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
    // Sortie d'un groupe de lecture : dit QUE le groupe pilote ce player (Play, Cue, chargements), et où le
    // piloter. Sans groupe (ou orchestrateur d'avant les groupes, 404), rien ne s'affiche.
    fetch(`/api/playout_groups/member/${vmid}`).then(r => r.ok ? r.json() : null).then(d => {
      const g = d && d.group, b = $('.plb-group-banner');
      if (!g || !b) return;
      $('.plb-group-text').textContent = T('plugin.player.group_banner', 'Sortie {l} du groupe de lecture « {n} » : le groupe la charge et la lance — pilotez-la depuis le groupe.')
        .replace('{l}', g.letter).replace('{n}', g.name);
      b.hidden = false;
    }).catch(() => {});
    // Canal d'une LECTURE SYNCHRONE (app/sync_groups.py) : un geste de transport ici fait SORTIR ce player de
    // la lecture commune (il est repris en main, et le groupe le signale) — l'exploitant doit le savoir avant.
    fetch(`/api/sync_groups/member/${vmid}`).then(r => r.ok ? r.json() : null).then(d => {
      const g = d && d.group, b = $('.plb-group-banner');
      if (!g || !b) return;
      $('.plb-group-text').textContent = T('plugin.player.sync_banner', 'Canal {l} de la lecture synchrone « {n} » : un geste de transport ici le fait sortir de la lecture commune — pilotez-le depuis le groupe.')
        .replace('{l}', g.letter).replace('{n}', g.name);
      const a = $('.plb-group-link'); if (a) a.href = '/medias#syncplay';
      b.hidden = false;
    }).catch(() => {});

    // ── état local ──────────────────────────────────────────────────────
    let S = {};                       // dernier /state
    let outFps = 25;                  // fps de sortie (pour les frames du TC)
    let dragging = false;
    let plSel = -1;                   // index sélectionné dans la playlist (≠ courant) = la RÉFÉRENCE
    let plMulti = new Set();          // sélection multiple (Maj OU Ctrl/⌘ : règle commune des éditeurs)
    let audio = { mute:[], solo:[], gain:[] };
    const A_CH = 8;

    // Écritures du DOM seulement quand la valeur CHANGE : réécrire un texte identique remplace
    // quand même son nœud et invalide la mise en page. Le /state toutes les 100 ms et le rAF à 60 Hz
    // repeignaient ainsi la page entière en continu ; sur iPad le fil principal saturait (75 %) et
    // plus aucun toucher ne passait, le défilement si (mesuré 2026-10-19).
    function setText(n, v){ if(n && n.textContent!==v) n.textContent=v; }
    function setStyle(n, k, v){ if(n && n.style[k]!==v) n.style[k]=v; }
    function setHidden(n, v){ v=!!v; if(n && n.hidden!==v) n.hidden=v; }   // réécrire l'attribut, même identique, restyle
    // Progression et tête de lecture : au dixième de pour-cent, en transform (pas de mise en page).
    function setProgress(r){
      r=Math.round(r*10)/10;
      setStyle($('.plb-progress'), 'transform', 'scaleX('+(r/100)+')');
      setStyle($('.plb-playhead'), 'left', r+'%');
    }

    // Horloge d'affichage UNIQUE : timecode, timeline et vu-mètres sont écrits dans la même image,
    // UI_TICK_MS au plus. C'est le NOMBRE d'images qui coûte, pas leur contenu : une seule image de
    // cette page coûte une repeinture complète (le confinement CSS n'y change rien, mesuré). Le rAF à
    // 60 Hz du TC plus les vu-mètres (minuterie à part + transition CSS) en produisaient en continu ;
    // les deux coupés, l'onglet tombe de 77 % à 7 % de fil occupé (Chromium, CPU ×4, 2026-10-19).
    // Au poll, le /state ne fait que mettre à jour les bases ; il n'écrit plus ni TC ni niveaux.
    const UI_TICK_MS = 80;
    let _tcBase=0, _tcBaseTime=0, _tcDur=0, _tcPlaying=false, _tcSpeed=1, _tcRaf=null, _uiT=null;
    function _uiLoop(){
      _uiT = setTimeout(()=>{ _tcRaf = requestAnimationFrame(()=>{ _tcRaf=null; _tcTick(); _uiLoop(); }); }, UI_TICK_MS);
    }
    function _tcTick(){
      if(S.levels) renderLevels(S.levels);
      const posEl=$('.plb-tc-pos'), durEl=$('.plb-tc-dur'), remEl=$('.plb-tc-rem');
      if(!posEl){ return; }
      const elapsed = _tcPlaying ? (performance.now()-_tcBaseTime)/1000*_tcSpeed : 0;
      const pos = _tcDur>0 ? Math.min(_tcBase+elapsed, _tcDur) : _tcBase+elapsed;

      // TC
      setText(posEl, tc(pos));
      setText(durEl, _tcDur>0 ? tc(_tcDur) : '--:--:--:--');
      if(_tcDur>0){
        const rem=PlayerTC.remaining(_tcDur, pos, outFps);
        setText(remEl, tc(rem));
        remEl.classList.toggle('tail-amber', rem<=10 && rem>3 && _tcPlaying);
        remEl.classList.toggle('tail-red',   rem<=3 && _tcPlaying);
      } else setText(remEl, '--:--:--:--');

      // Timeline
      if(!dragging && _tcDur>0){
        setProgress(Math.min(100, pos/_tcDur*100));
      }
    }

    function fmtSize(b){ return b>=1048576 ? (b/1048576).toFixed(1)+' Mo' : Math.max(1,Math.round(b/1024))+' Ko'; }
    function pad(n,w=2){ return String(Math.floor(n)).padStart(w,'0'); }
    function tc(sec){
      sec = Math.max(0, sec||0);
      const h=Math.floor(sec/3600), m=Math.floor(sec%3600/60), s=Math.floor(sec%60);
      let ff=Math.round((sec-Math.floor(sec))*outFps); if(ff>=outFps) ff=outFps-1;
      return `${pad(h)}:${pad(m)}:${pad(s)}:${pad(ff)}`;
    }

    // ── BIBLIOTHÈQUE : composant commun (static/js/media_library.js) ──────────────────────
    // Base des médias, bins, recherche, serveurs réseau, fiche « Infos » : tout vient du composant,
    // le même que dans Images fixes, Recorder et Gestionnaire. Le player n'y ajoute que ses actions
    // (Charger, + Playlist), l'onglet Récents et l'aperçu rapide d'une image (choix de vignette).
    let _recent=[], _files=[], _finfo={};
    function techInfo(t){ if(!t) return null; const v=t.video||{};
      return {duration:t.duration||0, width:v.width||0, height:v.height||0, fps:v.fps||0, scan:v.scan||'',
              vcodec:v.codec||'', audio:(t.audio||[]).map(a=>({channels:a.channels||0, codec:a.codec||''}))}; }
    // ★ CLIP PAS AU FORMAT DE LA SORTIE (résolution, cadence, balayage) : le player le convertit à la
    // volée, au processeur, sans garantie — une cadence non multiple est répétée de façon irrégulière,
    // un entrelacé n'est jamais désentrelacé, un 4K / AV1 peut décrocher (image figée, son abandonné ;
    // recette du 2026-10-20). Signalé dans la playlist, au chargement et dans la bibliothèque. Rien
    // n'est refusé : on prévient.
    function outFormat(){ const o=S.output||{}, r=Array.isArray(o.rate) && o.rate[1] ? o.rate[0]/o.rate[1] : (+o.fps||0);
      return {w:+o.width||0, h:+o.height||0, fps:r, il:String(o.scan||'').startsWith('interlaced')}; }
    const fmtRate = f => String(Math.round(f*100)/100);
    // ★ `outFormat().fps` compte les TRAMES. Cette étiquette-ci affichait donc « 1920×1080 25i »
    // là où tout le reste du produit dit « 1080i50 » pour le MÊME signal — un autre nombre, pas
    // seulement une autre typographie, et elle part dans cinq phrases vues par l'exploitant
    // (menu de transcodage, « Pas au format de la sortie », avertissement de playlist).
    // Une seule façon de parler depuis le 2026-12-09 : cf. static/video_formats.js.
    const outLabel = o => window.videoFormatLabel(window.videoFormatFromFrameRate(o));
    function formatGaps(i){
      const o=outFormat(); if(!i || !i.width || !o.w) return [];
      const g=[];
      if(i.width!==o.w || i.height!==o.h)
        g.push(T('plugin.player.fmt_gap_res','{s} au lieu de {o}').replace('{s}', i.width+'×'+i.height).replace('{o}', o.w+'×'+o.h));
      // `fps` = cadence d'IMAGES des deux côtés. Un 1080i50 (25 images) sur une sortie 1080p50 a la
      // même cadence de champs : seul le BALAYAGE diffère, et c'est lui qu'on signale.
      const il = i.scan==='i', scanGap = !!i.scan && il!==o.il;
      // Comparaison en CHAMPS : le ×2 vient de la source unique (static/video_formats.js), il n'est
      // pas réécrit ici — quatre copies de cette règle traînaient dans le produit avant le 09/12.
      const champs = f => Number(window.videoFormatFromFrameRate(f).fps) || 0;
      const sameFields = scanGap && Math.abs(champs({fps:i.fps, scan:i.scan}) - champs(o)) < 0.01;
      if(i.fps>0 && o.fps>0 && Math.abs(i.fps-o.fps)>0.01 && !sameFields)
        g.push(T('plugin.player.fmt_gap_fps','{s} i/s au lieu de {o}').replace('{s}', fmtRate(i.fps)).replace('{o}', fmtRate(o.fps)));
      if(scanGap)
        g.push(il ? T('plugin.player.fmt_gap_il','entrelacé, sortie progressive') : T('plugin.player.fmt_gap_p','progressif, sortie entrelacée'));
      return g;
    }
    // VERSIONS (0.41.8) : un média peut avoir des versions transcodées (même fiche). Le player lit
    // celle qui est au format de sa sortie (choix fait dans le conteneur, cf. _best_version) ; la
    // liste des médias en donne le format (`version_video`) pour le dire AVANT de charger.
    const vInfo = v => v ? {width:v.width||0, height:v.height||0, fps:v.fps||0, scan:v.scan||''} : null;
    function bestVersion(a){
      if(!a) return {key:null, gaps:[]};
      const g=formatGaps(techInfo(a.tech)); if(!g.length) return {key:'original', gaps:[]};
      for(const [k,v] of Object.entries(a.version_video||{})) if(!formatGaps(vInfo(v)).length) return {key:k, gaps:[]};
      return {key:null, gaps:g};
    }
    const verLabel = k => !k || k==='original' ? T('plugin.player.ver_original','original') : T('plugin.player.ver_copy','version {k}').replace('{k}', k);
    // Clé de version d'une sortie au format du player : « hd1080p50 », « hd1080i50 », « uhd2160p2997 »…
    function outVersionKey(){ const o=outFormat();
      const cls = o.h>1080 ? 'uhd' : o.h>=720 ? 'hd' : 'sd';
      const r = Number(window.videoFormatFromFrameRate(o).fps) || 0;   // CHAMPS, source unique
      return (cls + o.h + (o.il ? 'i' : 'p') + fmtRate(r).replace('.', '')).slice(0, 16); }
    // ★ VOCABULAIRE MACHINE, pas une étiquette d'écran : c'est la cadence telle que le TRANSCODEUR
    // l'attend (« 50p », « 50i » qui compte les CHAMPS, « 29.97p »), avec la lettre en SUFFIXE.
    // Ne pas l'afficher : le libellé lisible est `outLabel` (« 1080i50 »). Les deux se ressemblent
    // assez pour qu'on les ait confondus — d'où le nom.
    function outCadenceTranscodeur(){ const o=window.videoFormatFromFrameRate(outFormat());
      return fmtRate(o.fps) + (o.scan === 'i' ? 'i' : 'p'); }
    // Format de diffusion : XDCAM HD422 (MPEG-2 50 Mb/s, le plus léger à décoder) quand la taille
    // le permet, ProRes 422 sinon (taille libre, entrelacé possible).
    function outPreset(){ const o=outFormat();
      return ((o.w===1920 && o.h===1080) || (o.w===1280 && o.h===720 && !o.il)) ? 'xdcam_hd422' : 'prores_422'; }
    async function transcodeForOutput(a){
      const o=outFormat(), key=outVersionKey(), name=(a.meta||{}).title || a.name;
      const ok = window.mxlConfirm && await window.mxlConfirm({title:T('plugin.player.tc_title','Transcoder au format du player'),
        message:T('plugin.player.tc_msg','Créer la version « {k} » de « {n} » : {o}, {p}, à partir de l\'original. Le média garde sa fiche ; le player lira cette version automatiquement dès qu\'elle sera prête.')
          .replace('{k}', key).replace('{n}', name).replace('{o}', outLabel(o)).replace('{p}', outPreset()==='xdcam_hd422' ? 'XDCAM HD422' : 'ProRes 422'),
        confirmLabel:T('plugin.player.tc_ok','Transcoder'), cancelLabel:T('plugin.player.fmt_confirm_cancel','Annuler')});
      if(!ok) return;
      try{
        const r=await fetch('/api/transcode-farm/jobs',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({source:{kind:'asset', asset_id:a.id, version:'original'}, type:'video',
                               params:{preset:outPreset(), width:o.w, height:o.h, cadence:outCadenceTranscodeur(), version:key}})});
        const d=await r.json().catch(()=>({}));
        if(!r.ok || d.ok===false){ toast(d.error || ('HTTP '+r.status),'error'); return; }
        toast(T('plugin.player.tc_started','Transcodage lancé (job n° {j}) : la version « {k} » apparaîtra dans la fiche du média quand elle sera prête.').replace('{j}', d.id).replace('{k}', key),'info');
      }catch(e){ toast(String(e.message||e),'error'); }
    }
    function fmtDur(s){ if(!(s>0)) return '—'; s=Math.round(s); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
      return (h? h+':'+String(m).padStart(2,'0') : m)+':'+String(x).padStart(2,'0'); }
    function fmtFmt(i){ if(!i) return ''; if(!i.width) return i.audio&&i.audio.length ? T('plugin.player.lib_audio_only','audio seul') : '';
      const r = window.videoRateToken(window.videoFormatFromFrameRate(i));
      return `${i.height||i.width}${r} ${String(i.vcodec||'').toUpperCase()}`.trim(); }
    function fmtAudio(i){ if(!i) return ''; const a=i.audio||[]; if(!a.length) return '—';
      const mono=a.every(x=>x.channels===1), same=a.every(x=>x.channels===a[0].channels);
      if(mono) return a.length===1 ? 'mono' : `${a.length} × mono`;
      if(same && a[0].channels===2) return a.length===1 ? T('plugin.player.lib_stereo','stéréo') : `${a.length} × ${T('plugin.player.lib_stereo','stéréo')}`;
      return a.map(x=>x.channels+' can.').join(' + '); }
    async function loadFiles(){
      try{ const d=await (await api('/library')).json(); _files=d.files||[]; _recent=d.recent||[];
        _files.forEach(f=>{ if(f.info) _finfo[f.path]=f.info; }); }catch(e){ /* volume non monté */ }
    }
    // Entrée de playlist / média glissé : l'IDENTITÉ (base des médias) d'abord, le chemin en indice.
    const assetTitle = a => a ? ((a.meta||{}).title || a.name || null) : null;
    // NOM AFFICHÉ d'une entrée (playlist, « Suivant : », chargé) : celui de la FICHE du média (base des
    // médias), jamais le nom de fichier — qui porte le code du média (`<nom>__<code>.<ext>`, règle du
    // 2026-10-12) ; à défaut de fiche, le nom de fichier SANS ce code. Le chemin complet reste en infobulle.
    // Sans le code du média ; la clé de VERSION dite entre parenthèses (`clip__a1b2c3_h264.mp4` →
    // « clip.mp4 (h264) »). Même règle que app/media_naming.py.
    const mediaName = n => String(n || '').replace(/__(?:[0-9a-f]{8}|[0-9a-f]{6})(?:(_[va]\d{1,3}|_proxy)|_([a-z][a-z0-9]{0,15}))?(\.[^./]{1,8})?$/,
      (m0, t, v, x) => (t || '') + (x || '') + (v ? ' (' + v + ')' : ''));
    const assetOfEntry = e => e ? ((e.asset && (ml.assets()||[]).find(x=>x.id===e.asset)) || (e.file ? ml.byPath(e.file) : null) || null) : null;
    const entryName = e => { if(!e) return ''; const a=assetOfEntry(e);
      return assetTitle(a) || e.title || mediaName(baseName(e.file)) || e.asset || ''; };
    // Homonymes (plusieurs médias du même nom) : le projet — à défaut nœud · dossier — en petit à côté,
    // comme dans la bibliothèque (`homonyms` / `name_hint` rendus par la recherche, classe .ml-hom).
    const infoOfEntry = e => { if(!e) return null; const a=assetOfEntry(e); return (a && techInfo(a.tech)) || _finfo[e.file] || null; };
    // Écarts de format de ce que le player LIRA pour cette entrée (une version au format efface l'avertissement).
    function entryGaps(e){ const a=assetOfEntry(e); if(a) return bestVersion(a).gaps; return formatGaps(infoOfEntry(e)); }
    function fmtTag(e){
      const a=assetOfEntry(e), bv=a ? bestVersion(a) : null;
      if(bv && bv.key && bv.key!=='original')
        return ` <span class="plb-pl-ver" title="${esc(T('plugin.player.ver_tip','Copie transcodée de l\'original, au format de la sortie : c\'est elle que le player lit.'))}">↳ ${esc(verLabel(bv.key))}</span>`;
      const g=entryGaps(e); if(!g.length) return '';
      const tip=T('plugin.player.fmt_gap_tip','Pas au format de la sortie ({o}) : converti à la volée, sans garantie de fluidité.').replace('{o}', outLabel(outFormat()));
      return ` <span class="plb-pl-fmt" title="${esc(tip)}">⚠ ${esc(g.join(' · '))}</span>`;
    }
    const homHint = e => { const a=assetOfEntry(e);
      return (a && a.homonyms > 0 && a.name_hint)
        ? ` <span class="ml-hom" title="${esc(T('plugin.player.hom_tip','Plusieurs médias portent ce nom'))}">${esc(a.name_hint)}</span>` : ''; };
    const isPlA = a => !!(a && a.tech && a.tech.kind==='playlist');
    function entryOf(m){ const a=m.asset||null;
      return {file:m.path||'', asset:a ? a.id : null, title:assetTitle(a)}; }
    function entryFromPath(f){ const a=ml.byPath(f); return {file:f, asset:a ? a.id : null, title:assetTitle(a)}; }
    const ml = window.MediaLibrary.mount($('.plb-lib-host'), {
      vmid, T, toast, kinds:['video','audio','playlist'], view:'table',
      // « + Playlist » n'exige pas de copie ici : l'entrée désigne le média, la ligne de playlist
      // dit s'il faut le rapatrier (et la console le rapatrie, cf. autoFetch).
      actions:[{id:'load', label:T('plugin.player.load','Charger'), primary:true},
               {id:'add', label:T('plugin.player.lib_add','+ Playlist'), needsLocal:false, multi:true},
               // Une PLAYLIST de la base (2026-11-07) : la charger dans le player (double-clic, glisser).
               {id:'load_pl', label:T('plugin.player.load_pl_act','Charger la playlist'), primary:true, needsLocal:false, kinds:['playlist']}],
      onAction:(id, m)=>{ if(id==='load_pl') loadBasePl(m.asset.id); else if(id==='load') dropOne(entryOf(m)); else addEntries([entryOf(m)]); },
      current:()=>S.file||'',
      flag:a=>{ if(isPlA(a)) return null;
        const bv=bestVersion(a);
        if(bv.gaps.length) return {label:'⚠ '+T('plugin.player.fmt_flag','format ≠ sortie'), title:bv.gaps.join(' · ')};
        if(bv.key && bv.key!=='original') return {ok:true, label:'✓ '+verLabel(bv.key), title:T('plugin.player.ver_tip','Copie transcodée de l\'original, au format de la sortie : c\'est elle que le player lit.')};
        return null; },
      rowMenu:r=>{ const a=r && r.asset; if(!a || !(techInfo(a.tech)||{}).width || !bestVersion(a).gaps.length) return [];
        return [{label:T('plugin.player.tc_menu','Transcoder au format du player ({o})…').replace('{o}', outLabel(outFormat())), run:()=>transcodeForOutput(a)}]; },
      extraTabs:[{id:'recent', label:T('plugin.player.lib_tab_recent','Récents'), rows: async ()=>{
        await loadFiles();
        return _recent.map(p=>{ const f=_files.find(x=>x.path===p); return f ? {path:p, size:f.size} : {path:p, gone:!/^https?:/.test(p)}; }); }}],
      framePreview:(p, t, w)=>`/api/containers/${vmid}/plugin/thumb?file=${encodeURIComponent(p)}&t=${t.toFixed(3)}&w=${w}`,
      position:()=>S.position||0,
      onChanged:()=>{ _ldSig=''; renderLoaded(); },
      hint:T('plugin.player.lib_hint2','Double-clic ou glisser sur le player : charger, calé sur la première image — en lecture, le média devient le suivant, l\'antenne n\'est pas coupée. Plusieurs médias sélectionnés puis glissés : ajoutés à la playlist.'),
    });
    // ── GLISSER sur le player = CHARGER (règle d'antenne côté conteneur, /drop). Plusieurs médias
    // sélectionnés et glissés ensemble = les ajouter à la playlist : le seul cas « playlist ».
    const dropZone=$('.plb-grid');
    const isMediaDrag = e => ['application/x-bobi-media','application/x-bobi-asset'].some(t=>e.dataTransfer.types.includes(t));
    dropZone.addEventListener('dragover', e=>{ if(isMediaDrag(e)){ e.preventDefault(); e.dataTransfer.dropEffect='copy'; dropZone.classList.add('is-drop'); } });
    dropZone.addEventListener('dragleave', e=>{ if(!dropZone.contains(e.relatedTarget)) dropZone.classList.remove('is-drop'); });
    dropZone.addEventListener('drop', e=>{
      dropZone.classList.remove('is-drop');
      if(!isMediaDrag(e)) return;
      e.preventDefault();
      const dt=e.dataTransfer, f=dt.getData('application/x-bobi-media'), aid=dt.getData('application/x-bobi-asset');
      const list = k => { try{ const l=JSON.parse(dt.getData(k)||'[]'); return Array.isArray(l) ? l : []; }catch(_){ return []; } };
      // Sélection emportée par le composant : identités (`x-bobi-assets`) d'abord, chemins sinon.
      const all0=ml.assets()||[], plOf=id=>isPlA(all0.find(x=>x.id===id));
      const ids0=list('application/x-bobi-assets');
      if(ids0.length===1 && plOf(ids0[0])) return loadBasePl(ids0[0]);
      const ids=ids0.filter(id=>!plOf(id)), paths=list('application/x-bobi-media-list');
      if(ids.length>1 || (!ids.length && paths.length>1)){
        const all=ml.assets()||[];
        addEntries(ids.length>1 ? ids.map(id=>{ const a=all.find(x=>x.id===id)||null; return {file:(a&&a.local_path)||'', asset:id, title:assetTitle(a)}; })
                                : paths.map(entryFromPath));
        _viewUser='playlist'; setView('playlist'); return;
      }
      const a = aid ? ((ml.assets()||[]).find(x=>x.id===aid) || null) : ml.byPath(f);
      dropOne({file:f||'', asset:aid || (a ? a.id : null), title:assetTitle(a)});
    });
    // Rapatriement d'un média sans copie sur ce nœud (copie VÉRIFIÉE par la base des médias), en
    // tâche SUIVIE côté orchestrateur : `onProg(j)` reçoit {state, done_bytes, total_bytes, eta_s}
    // au plus une fois par seconde ; l'interrogation s'arrête à la fin et au démontage.
    const sleep = ms => new Promise(r=>setTimeout(r, ms));
    let _gone=false;
    async function fetchAsset(aid, onProg, version){
      const r=await fetch('/api/media/fetch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(version ? {vmid, asset_id:aid, version} : {vmid, asset_id:aid})});
      const d=await r.json().catch(()=>({}));
      if(!r.ok || d.ok===false) return {ok:false, busy:r.status===409, error:d.error||('HTTP '+r.status)};
      if(d.state==='done') return {ok:true, path:d.path};
      if(!d.job){                         // orchestrateur antérieur : emplacement unique de la base
        for(;;){ await sleep(1500); if(_gone) return {ok:false, gone:true};
          const j=await (await fetch('/api/media/scan')).json().catch(()=>({}));
          if(j.running) continue;
          return j.error ? {ok:false, error:j.error} : {ok:true, path:(j.result||{}).local_path}; }
      }
      if(onProg) onProg(d);
      for(let lost=0;;){ await sleep(1000); if(_gone) return {ok:false, gone:true};
        let rr, j;
        try{ rr=await fetch('/api/media/fetch/'+encodeURIComponent(d.job)); j=await rr.json().catch(()=>({})); }
        catch(_){ if(++lost>30) return {ok:false, error:T('plugin.player.fetch_lost','suivi du rapatriement perdu')}; continue; }
        if(rr.status===404) return {ok:false, error:j.error||T('plugin.player.fetch_lost','suivi du rapatriement perdu')};
        if(!rr.ok){ if(++lost>30) return {ok:false, error:j.error||('HTTP '+rr.status)}; continue; }
        lost=0; if(onProg) onProg(j);
        if(j.state==='done') return {ok:true, path:j.path};
        if(j.state==='failed') return {ok:false, error:j.error||T('plugin.player.offline','hors ligne')};
      }
    }
    // Libellé d'avancement : barre fine + « 43 % · 1:20 restantes », « vérification… » ensuite.
    function fetchLabel(p){
      if(p && p.state==='verifying') return esc(T('plugin.player.fetch_verifying','vérification…'));
      if(!p || p.state!=='copying' || !p.total_bytes) return esc(T('plugin.player.fetching','rapatriement…'));
      const pc=Math.max(0, Math.min(100, Math.floor(100*p.done_bytes/p.total_bytes)));
      const txt = p.eta_s!=null ? T('plugin.player.fetch_eta','{p} % · {t} restantes').replace('{p}', pc).replace('{t}', fmtDur(Math.max(1, p.eta_s)))
                                : T('plugin.player.fetch_pct','{p} %').replace('{p}', pc);
      return `<span class="plb-fetch-bar"><i style="width:${pc}%"></i></span>${esc(txt)}`;
    }
    // Glisser / « Charger » : le conteneur décide (en lecture → le suivant ; sinon chargé au cue).
    async function dropOne(e, retried){
      if(!e || !(e.file||e.asset)){ toast(T('plugin.player.lib_pick','Indiquez un fichier'),'warning'); return; }
      const name = entryName(e);
      const gaps = retried ? [] : entryGaps(e);
      if(gaps.length && window.mxlConfirm){
        const ok = await window.mxlConfirm({title:T('plugin.player.fmt_confirm_t','Format différent de la sortie'),
          message:T('plugin.player.fmt_confirm','« {n} » n\'est pas au format de ce player ({o}) : {g}. Il sera converti à la volée, sans garantie de fluidité : images répétées ou saccadées, et son abandonné si la conversion ne suit pas.')
            .replace('{n}', name).replace('{o}', outLabel(outFormat())).replace('{g}', gaps.join(' · ')),
          confirmLabel:T('plugin.player.fmt_confirm_ok','Charger quand même'), cancelLabel:T('plugin.player.fmt_confirm_cancel','Annuler')});
        if(!ok) return;
      }
      // The version at the output's format may be on another node while another version is here:
      // the player read the local one, converted on the fly (640×360 H.264, 2026-12-06). Choice:
      // copy the right version here (the player then re-reads its volume and takes it), or read the
      // local one. Nothing here at all: the right version is the one copied.
      let body=e;
      const a=e.asset && !retried ? assetOfEntry(e) : null, bv=a ? bestVersion(a) : null;
      if(bv && bv.key && Array.isArray(a.local_versions) && !a.local_versions.includes(bv.key)){
        const the=k=>k==='original' ? T('plugin.player.ver_the_original','l\'original') : T('plugin.player.ver_the_copy','la version {k}').replace('{k}', k);
        const here=a.local_versions, vl=the(bv.key);
        let copy=true;
        if(here.length && window.mxlConfirm){
          const hv=here.includes('original') ? 'original' : here[0];
          const gaps=formatGaps(hv==='original' ? techInfo(a.tech) : vInfo((a.version_video||{})[hv]));
          const c=await window.mxlConfirm({title:T('plugin.player.ver_choice_t','Version au format sur un autre nœud'),
            message:T('plugin.player.ver_choice','« {n} » : {v}, au format de la sortie, est sur {nodes}. Ce nœud a {h}{g} : la lire impose une conversion à la volée, sans garantie de fluidité.')
              .replace('{n}', name).replace('{v}', vl).replace('{nodes}', ((a.version_nodes||{})[bv.key]||[]).join(', ') || '?')
              .replace('{h}', the(hv)).replace('{g}', gaps.length ? ' (' + gaps.join(' · ') + ')' : ''),
            confirmLabel:T('plugin.player.ver_choice_copy','Copier {v}').replace('{v}', vl),
            altLabel:T('plugin.player.ver_choice_local','Lire la copie locale'),
            cancelLabel:T('plugin.player.fmt_confirm_cancel','Annuler')});
          if(!c) return;
          copy = c===true;
        }
        if(copy){
          toast(T('plugin.player.fetching_ver','« {n} » : copie de {v} sur ce nœud (copie vérifiée)…').replace('{n}', name).replace('{v}', vl),'info');
          const f=await fetchAsset(e.asset, null, bv.key);
          if(f.gone) return;
          if(!f.ok){ toast(f.error || T('plugin.player.offline','hors ligne'),'error'); return; }
          body={...e, rescan:true};
        }
      }
      const r=await api('/drop', body); const d=await r.json().catch(()=>({}));
      if(r.status===409 && d.missing && e.asset && !retried){
        toast(T('plugin.player.fetching_toast','« {n} » n\'est pas sur ce nœud : rapatriement (copie vérifiée)…').replace('{n}', name),'info');
        const f=await fetchAsset(e.asset);
        if(f.ok){ await sleep(1200); return dropOne(e, true); }
        toast(f.error || T('plugin.player.offline','hors ligne'),'error'); return;
      }
      if(!r.ok || d.ok===false){ toast(d.error||'Erreur','error'); return; }
      toast(d.mode==='next' ? T('plugin.player.drop_next','En lecture : « {n} » sera le suivant (l\'antenne n\'est pas coupée)').replace('{n}', name)
                            : T('plugin.player.cued_prefix','Chargé : ')+name, 'info');
      setTimeout(()=>{ refresh(); loadFiles(); },400);
    }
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
    $('.plb-mv-add').onclick=()=>{ if(S.file) addEntries([{file:S.file, asset:S.asset||null, title:S.title||null}]); };
    // « Infos… » ouvre la fiche du média chargé : son chemin et le champ de chargement par chemin ou
    // adresse (qui n'occupent plus la zone principale), et la fiche complète de la base si le média y est.
    $('.plb-mv-thumbbtn').onclick=e=>{ const p=$('.plb-mv-infos'); p.hidden=!p.hidden; e.currentTarget.setAttribute('aria-expanded', String(!p.hidden)); };
    $('.plb-mv-fiche').onclick=e=>{ if(e.currentTarget.dataset.aid) ml.openInfo(e.currentTarget.dataset.aid); };
    // Vignette d'un fichier HORS base (récents, adresse) : celle du volume, calculée par le player.
    function thumbUrl(f, v){ return `/api/containers/${vmid}/plugin/thumb?file=${encodeURIComponent(f)}${v?'&v='+encodeURIComponent(v):''}`; }
    // Vue Média : fiche du média chargé.
    let _ldSig='';
    function renderLoaded(){
      syncView();
      const f=S.file||'', asset=(S.asset && (ml.assets()||[]).find(x=>x.id===S.asset)) || ml.byPath(f);
      const ver=S.version || null, isCopy=!!(ver && ver!=='original');
      const i=(isCopy && asset && vInfo((asset.version_video||{})[ver])) ? Object.assign({}, techInfo(asset.tech), vInfo(asset.version_video[ver]))
            : (asset && techInfo(asset.tech)) || _finfo[f] || (_files.find(x=>x.path===f)||{}).info;
      const lf=_files.find(x=>x.path===f);
      const sig=f+'|'+(i?1:0)+'|'+(lf?lf.thumb||1:0)+'|'+(asset?asset.id+(asset.thumb&&asset.thumb.v)+asset.updated_at:'')+'|'+ver; if(sig===_ldSig) return; _ldSig=sig;
      // ORIGINAL ou COPIE MODIFIÉE : dit en clair à côté du nom (décision du 2026-10-20 — une version
      // transcodée vit sous la fiche de l'original, il faut savoir laquelle passe à l'antenne).
      const verTag = ver ? ` <span class="plb-ver-tag${isCopy ? ' copy' : ''}" title="${esc(isCopy ? T('plugin.player.ver_tip','Copie transcodée de l\'original, au format de la sortie : c\'est elle que le player lit.') : T('plugin.player.ver_orig_tip','Le fichier original du média'))}">${esc(isCopy ? verLabel(ver) : T('plugin.player.ver_original','original'))}</span>` : '';
      $('.plb-mv-name').innerHTML = f ? esc(asset ? ((asset.meta||{}).title || asset.name) : (S.title || mediaName(baseName(f)))) + homHint({file:f, asset:S.asset||null}) + verTag
                                     : esc(T('plugin.player.lib_nothing','Aucun média chargé'));
      $('.plb-mv-path').textContent = f || '—';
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
      if(thumbOk){ im.src = asset ? ml.assetThumb(asset) : thumbUrl(f, lf && lf.thumb); im.hidden=false; } else im.hidden=true;
      const ib=$('.plb-mv-fiche'); ib.hidden = !asset; ib.dataset.aid = asset ? asset.id : '';
      if(f && !i && !asset && !/^https?:/.test(f)) api('/media_info',{files:[f]}).then(r=>r.json()).then(d=>{ Object.assign(_finfo,d.info||{}); _ldSig=''; renderLoaded(); }).catch(()=>{});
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
                     setProgress(ratio*100);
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
        setStyle(m.querySelector('.plb-meter-fill'), 'transform', 'scaleY('+(Math.round(v*200)/200)+')');
        const peak=m.querySelector('.plb-meter-peak');
        const prev=+(peak._p||0); const np=v>prev?v:(prev<0.005?0:prev*0.946);   // ≈ 0,92 par 120 ms peak._p=np;
        setStyle(peak, 'transform', 'translateY('+(-Math.round(np*1000)/10)+'cqh)');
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
    function plModel(){ return (S.playlist||[]).map(it=>({file:it.file, asset:it.asset||null, title:it.title||null,
      in:it.in, out:it.out, loop:!!it.loop, pause:!!it.pause})); }
    async function savePlaylist(arr){ await api('/playlist',{files:arr}); setTimeout(refresh,200); }

    function renderColsPop(){
      const pop=$('.plb-cols-pop'); const v=colsVis();
      pop.innerHTML=PL_COLS.map(c=>`<label><input type="checkbox" data-col="${c.key}" ${v[c.key]?'checked':''}> ${c.label}</label>`).join('');
      pop.querySelectorAll('input').forEach(inp=> inp.onchange=()=>setCol(inp.dataset.col, inp.checked));
    }

    // Le /state redemande la table toutes les 100 ms en lecture : on ne la reconstruit que si ce
    // qu'elle montre a changé (la reconstruire coûtait une mise en page complète à chaque poll).
    let _plSig='';
    function renderPlaylistIfChanged(){
      const sig=JSON.stringify([S.playlist, S.pl_index, plSel, [...plMulti], colsVis(), !!S.pl_auto, outFps, S.output, (ml.assets()||[]).length,
        Object.entries(_fetchSt).map(([k,x])=>[k, x.s, x.err||''])]);
      if(sig!==_plSig) renderPlaylist();
    }
    function renderPlaylist(){
      if(plEditing) return;
      _plSig='';
      const tbl=$('.plb-pl-table'), thead=tbl.querySelector('thead'), tbody=tbl.querySelector('tbody');
      const pl=S.playlist||[]; const cur=S.pl_index; const v=colsVis();
      $('.plb-pl-empty').hidden = !!pl.length; tbl.hidden = !pl.length;
      // en-tête
      let th='<tr><th></th><th>#</th><th>' + T('plugin.player.col_clip','Clip') + '</th>';
      PL_COLS.forEach(c=>{ if(v[c.key]) th+=`<th>${c.label}</th>`; });
      th+='<th>' + T('plugin.player.col_state','État') + '</th><th></th></tr>';
      thead.innerHTML=th;
      // corps
      let air=0; tbody.innerHTML='';
      pl.forEach((it,i)=>{
        const tr=document.createElement('tr');
        if(i===cur) tr.classList.add('current'); if(plMulti.has(i) || i===plSel) tr.classList.add('sel');
        const isNext = cur>=0 && pl.length>1 && i===((cur+1)%pl.length);
        const e=effDur(it), airin=air, airout=air+e; air=airout;
        if(it.avail==='missing') tr.classList.add('missing');
        const nm = entryName(it);
        let cells=`<td class="plb-col-grip"><span class="plb-grip" title="${esc(T('plugin.player.grip_tip','Glisser pour déplacer (Alt+↑/↓ au clavier)'))}">⠿</span></td><td class="plb-col-idx">${i+1}</td>`+
          `<td class="plb-col-name"><span class="plb-nm" title="${esc(it.file||it.asset||'')}">${esc(nm)}</span>${homHint(it)}${availTag(it)}${fmtTag(it)}</td>`;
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
        tr.onclick=(ev)=>{
          // A click on a row's own control (Loop, Pause fin, ✕) is not a selection: selecting redrew
          // the table, the checkbox was replaced before its change fired, and nothing was saved (2026-12-06).
          if(ev.target.closest('input, button, select')) return;
          if(ev.shiftKey || ev.ctrlKey || ev.metaKey){        // ajoute / retire ; référence = dernier cliqué
            if(!plMulti.size && plSel>=0) plMulti.add(plSel);
            if(plMulti.has(i)){ plMulti.delete(i); plSel = plMulti.size ? [...plMulti].pop() : -1; }
            else { plMulti.add(i); plSel=i; }
          } else { plMulti=new Set([i]); plSel=i; }
          renderPlaylist();
        };
        const grip=tr.querySelector('.plb-grip');
        grip.onpointerdown=(ev)=>{ ev.preventDefault(); ev.stopPropagation(); dragRows(ev, i); };
        grip.onclick=(ev)=>ev.stopPropagation();       // la poignée déplace, elle ne sélectionne pas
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
        if(del) del.onclick=(ev)=>{ ev.stopPropagation(); const a=plModel(); a.splice(i,1); plMulti=new Set(); if(plSel>=a.length) plSel=-1; savePlaylist(a); };
        tbody.appendChild(tr);
      });
      _plSig=JSON.stringify([S.playlist, S.pl_index, plSel, [...plMulti], colsVis(), !!S.pl_auto, outFps, S.output, (ml.assets()||[]).length,
        Object.entries(_fetchSt).map(([k,x])=>[k, x.s, x.err||''])]);
    }
    // Ligne d'un média sans copie sur ce nœud : rapatriement en cours, ou hors ligne (clic = réessayer).
    function availTag(it){
      if(it.avail!=='missing') return '';
      const st=it.asset ? _fetchSt[it.asset] : null;
      if(st && (st.s==='run' || st.s==='done'))
        return ` <span class="plb-pl-avail run" data-fetch-aid="${esc(it.asset)}">${st.s==='run' ? fetchLabel(st.p) : esc(T('plugin.player.fetch_done','copie faite'))}</span>`;
      // Échec : le libellé le DIT (« échec — réessayer »), la raison est dans l'infobulle.
      const failed = st && st.s==='fail';
      return ` <span class="plb-pl-avail off" data-retry="${esc(it.asset||'')}" title="${esc(failed ? T('plugin.player.fetch_failed_tip','Rapatriement en échec : {e} — clic : réessayer').replace('{e}', st.err||'') : T('plugin.player.offline_tip','Aucune copie sur ce nœud ; clic : réessayer le rapatriement'))}">${esc(failed ? T('plugin.player.fetch_failed','échec — réessayer') : T('plugin.player.offline','hors ligne'))}</span>`;
    }
    // Rapatriement AUTOMATIQUE des entrées sans copie ici (et du suivant), une à la fois. Un échec
    // reste affiché « hors ligne » sans relance en boucle ; un clic sur la ligne relance.
    const _fetchSt={}; let _fetchBusy=false;
    async function autoFetch(){
      if(_fetchBusy) return;
      const now=Date.now();
      const miss=[...(S.playlist||[]), ...(S.queued?[S.queued]:[])].filter(x=>x && x.avail==='missing' && x.asset
        && !(_fetchSt[x.asset] && (_fetchSt[x.asset].s==='fail' || (_fetchSt[x.asset].s==='done' && now-_fetchSt[x.asset].t<20000))));
      if(!miss.length) return;
      const aid=miss[0].asset; _fetchBusy=true; _fetchSt[aid]={s:'run', t:now}; renderPlaylist(); renderQueued();
      try{
        // Avancement mis à jour EN PLACE (la ligne, et « Suivant : »), sans reconstruire la table.
        const f=await fetchAsset(aid, p=>{ const x=_fetchSt[aid]; if(!x || x.s!=='run') return; x.p=p;
          el.querySelectorAll('[data-fetch-aid]').forEach(n=>{ if(n.dataset.fetchAid===aid) n.innerHTML=fetchLabel(p); });
          renderQueued(); });
        if(f.gone) return;
        if(f.ok) _fetchSt[aid]={s:'done', t:Date.now()};     // l'index du conteneur suit en ≤ 5 s
        else if(f.busy) delete _fetchSt[aid];                // autre opération en cours : plus tard
        else _fetchSt[aid]={s:'fail', t:Date.now(), err:f.error};
      } finally { _fetchBusy=false; if(!_gone){ renderPlaylist(); renderQueued(); setTimeout(refresh,300); } }
    }
    const onRetry = e=>{ const b=e.target.closest('[data-retry]'); if(!b) return;
      e.stopPropagation(); delete _fetchSt[b.dataset.retry]; autoFetch(); };
    $('.plb-pl-table').addEventListener('click', onRetry);
    { const nx=$('.plb-mv-next'); if(nx) nx.addEventListener('click', onRetry); }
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
          if(a[i].in!=null && a[i].out!=null && a[i].out<=a[i].in){ renderPlaylist(); toast(T('plugin.player.tc_order','TC Fin doit être > TC Début'),'warning'); }
          else savePlaylist(a); return;
        }
        renderPlaylist();
      };
      inp.onkeydown=(e)=>{ if(e.key==='Enter') commit(true); else if(e.key==='Escape') commit(false); };
      inp.onblur=()=>commit(true);
    }
    // Ajouts REGROUPÉS : l'action « + Playlist » sur une sélection appelle onAction ligne par ligne ;
    // un /playlist par ligne, chacun bâti sur un état pas encore relu, n'en gardait que le dernier.
    let _addQ=[], _addT=null, _addChain=Promise.resolve();
    function addEntries(list){
      list=(list||[]).filter(e=>e && (e.file||e.asset));
      if(!list.length){ toast(T('plugin.player.lib_pick','Indiquez un fichier'),'warning'); return; }
      _addQ.push(...list); clearTimeout(_addT);
      _addT=setTimeout(()=>{ const batch=_addQ; _addQ=[]; _addChain=_addChain.then(()=>flushAdd(batch)); }, 60);
    }
    async function flushAdd(list){
      const a=plModel().concat(list.map(e=>({file:e.file||'', asset:e.asset||null, title:e.title||null, in:null, out:null, loop:false, pause:false})));
      const d=await (await api('/playlist',{files:a})).json().catch(()=>({}));
      if(d && d.playlist) S.playlist=d.playlist;
      toast(list.length===1 ? T('plugin.player.added','Ajouté : ')+entryName(list[0])
                            : T('plugin.player.added_n','{n} médias ajoutés à la playlist').replace('{n}', list.length),'info');
      setTimeout(refresh,250);
    }
    function addToPlaylist(f){ return addEntries([entryFromPath(f)]); }
    // play=false => charge le clip calé sur sa 1re image, en pause (cue) ; double-clic.
    // play=true  => mise à l'antenne (lecture) ; bouton TAKE.
    async function loadClip(i, play){
      if(i==null||i<0){ toast(T('plugin.player.pick_clip','Sélectionnez un clip'),'warning'); return; }
      const r=await api('/plgoto',{index:i, play:!!play});
      if(r.status===409){ const it=(S.playlist||[])[i]||{};
        toast(T('plugin.player.offline_load','« {n} » n\'est pas sur ce nœud : rapatriement en cours ou hors ligne').replace('{n}', entryName(it)),'warning');
        if(it.asset){ delete _fetchSt[it.asset]; autoFetch(); } return; }
      setTimeout(refresh,400);
    }

    // ── actions ─────────────────────────────────────────────────────────
    // cue=true : chargé calé sur sa 1re image, en pause (geste de la bibliothèque).
    $('.plb-load').onclick = ()=> dropOne(entryFromPath($('.plb-file').value.trim()));
    $('.plb-add').onclick  = ()=> addToPlaylist($('.plb-file').value.trim());
    $('.plb-file').onkeydown = e=>{ if(e.key==='Enter') dropOne(entryFromPath($('.plb-file').value.trim())); };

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
    // ── Déplacer des lignes (07/11) : /pl_move, qui garde la ligne à l'antenne (/playlist garde le
    // NUMÉRO : déplacer la ligne courante y pointait sur un autre média). `to` = avant la ligne `to`
    // de la liste d'origine. La table est réordonnée tout de suite, puis relue.
    function moveOrder(n, sel, to){
      const rest=[...Array(n).keys()].filter(k=>!sel.includes(k)), at=to - sel.filter(k=>k<to).length;
      return [...rest.slice(0,at), ...sel, ...rest.slice(at)];      // nouvel ordre : ancien index par place
    }
    async function movePl(sel, to){
      const pl=S.playlist||[], order=moveOrder(pl.length, sel, to);
      if(order.every((o,k)=>o===k)) return;
      const r=await api('/pl_move',{indices:sel, to});
      const d=await r.json().catch(()=>({}));
      if(!r.ok || !d.ok){ toast(T('plugin.player.pl_move_fail','Déplacement refusé : ')+((d&&d.error)||r.status),'error'); return refresh(); }
      S.playlist=order.map(o=>pl[o]); S.pl_index=d.pl_index;
      plMulti=new Set(sel.map(k=>order.indexOf(k))); if(plSel>=0) plSel=order.indexOf(plSel);
      renderPlaylist(); setTimeout(refresh,200);
    }
    function dragRows(ev, i){
      if(!plMulti.has(i)){ plMulti=new Set([i]); plSel=i; }
      const sel=[...plMulti].sort((a,b)=>a-b);
      renderPlaylist();
      const tbody=$('.plb-pl-table tbody'), rows=[...tbody.children], scroll=$('.plb-pl-scroll');
      sel.forEach(k=>rows[k] && rows[k].classList.add('moving'));
      plEditing=true;                      // le /state ne reconstruit pas la table sous le doigt
      const grip=rows[i] && rows[i].querySelector('.plb-grip'); let to=null;   // redessinée : la poignée NEUVE
      if(!grip){ plEditing=false; return; }
      try{ grip.setPointerCapture(ev.pointerId); }catch(_){}
      const show=t=>{ rows.forEach((r,k)=>r.classList.toggle('drop-before', k===t)); tbody.classList.toggle('drop-end', t===rows.length); };
      const mv=e=>{
        let t=rows.length;
        for(let k=0;k<rows.length;k++){ const b=rows[k].getBoundingClientRect(); if(e.clientY < b.top + b.height/2){ t=k; break; } }
        const sb=scroll.getBoundingClientRect();
        if(e.clientY < sb.top+24) scroll.scrollTop-=12; else if(e.clientY > sb.bottom-24) scroll.scrollTop+=12;
        to=t; show(t);
      };
      const end=e=>{
        grip.removeEventListener('pointermove',mv); grip.removeEventListener('pointerup',end); grip.removeEventListener('pointercancel',end);
        rows.forEach(r=>r.classList.remove('moving','drop-before')); tbody.classList.remove('drop-end');
        plEditing=false;
        if(e.type==='pointerup' && to!=null) movePl(sel, to); else renderPlaylist();
      };
      grip.addEventListener('pointermove',mv); grip.addEventListener('pointerup',end); grip.addEventListener('pointercancel',end);
    }
    $('.plb-take').onclick = ()=> loadClip(plSel, true);   // TAKE : mise à l'antenne (lecture)

    // ── Nouvelle playlist (07/11) : vide le player par défaut ; option : garder le média en lecture.
    const newDlg=$('.plb-new-dlg'), saveDlg=$('.plb-save-dlg');
    [newDlg, saveDlg].forEach(d=>{ d.querySelector('.plb-dlg-cancel').onclick=()=>d.close(); });
    $('.plb-newlist').onclick=()=>{
      newDlg.querySelector('.plb-new-dirty').hidden = !(S.pl_dirty && (S.playlist||[]).length);
      newDlg.querySelector('input[value="clear"]').checked=true;
      newDlg.showModal();
    };
    newDlg.querySelector('form').onsubmit=async (e)=>{
      e.preventDefault();
      const keep=newDlg.querySelector('input[value="keep"]').checked;
      newDlg.close();
      const r=await api('/pl_new',{keep_current:keep});
      if(!r.ok){ toast(T('plugin.player.pl_new_fail','Nouvelle playlist refusée : ')+r.status,'error'); return; }
      plSel=-1; plMulti=new Set(); refresh();
    };
    $('.plb-pl-auto').onchange = async (e)=>{ await api('/plopts',{auto:e.target.checked}); };
    $('.plb-pl-loop').onchange = async (e)=>{ await api('/plopts',{loop:e.target.checked}); };

    // sélecteur de colonnes
    renderColsPop();
    const colsBtn=$('.plb-cols-btn'), colsPop=$('.plb-cols-pop');
    colsBtn.onclick=(e)=>{ e.stopPropagation(); colsPop.hidden=!colsPop.hidden; listsPop.hidden=true; };

    // export / import de playlists (dossier MEDIA_ROOT/Playlist côté container)
    const listsBtn=$('.plb-loadlist-btn'), listsPop=$('.plb-lists-pop');
    // ── Playlists de la BASE DES MÉDIAS (2026-11-07) : une playlist est une fiche, rangée dans les
    // bins, partagée entre les players. Le conteneur n'écrit pas dans la base : l'interface y
    // enregistre (POST nouvelle / PUT la même) puis dit au player ce qu'il porte (/pl_mark).
    const jfetch = async (url, method, body)=>{ const r=await fetch(url, {method:method||'GET', headers:{'Content-Type':'application/json'},
      body: body===undefined ? undefined : JSON.stringify(body)}); const d=await r.json().catch(()=>({})); return {ok:r.ok && d.ok!==false, d, status:r.status}; };
    async function basePlaylists(){
      const r=await jfetch('/api/media/search','POST',{vmid, query:{kinds:['playlist']}});
      return ((r.d||{}).assets||[]).sort((x,y)=>x.name.localeCompare(y.name));
    }
    const plExport = it => ({asset:it.asset||null, file:it.file||'', in:it.in ?? null, out:it.out ?? null, loop:!!it.loop, pause:!!it.pause});
    async function loadBasePl(id){
      if(S.pl_dirty && (S.playlist||[]).length && window.mxlConfirm
         && !(await window.mxlConfirm({message:T('plugin.player.pl_replace_confirm','La playlist en cours n\'est pas enregistrée : la remplacer ?')}))) return;
      const g=await jfetch('/api/media/playlists/'+encodeURIComponent(id));
      if(!g.ok){ toast(T('plugin.player.pl_load_fail','Échec chargement : ')+(g.d.error||g.status),'error'); return; }
      const p=g.d, files=(p.items||[]).filter(e=>!e.hidden).map(e=>({asset:e.asset, file:e.file||'', title:e.name||null, in:e.in, out:e.out, loop:e.loop, pause:e.pause}));
      const r=await api('/playlist',{files});
      if(!r.ok){ toast(T('plugin.player.pl_load_fail','Échec chargement : ')+r.status,'error'); return; }
      await api('/pl_mark',{id:p.id, name:p.name});
      plSel=-1; plMulti=new Set(); _viewUser='playlist'; setView('playlist');
      const lost=(p.items||[]).filter(e=>e.missing || e.hidden).length;
      toast(T('plugin.player.pl_loaded','Playlist chargée : ')+p.name+' ('+files.length+')'
            +(lost ? ' — '+T('plugin.player.pl_lost','{n} élément(s) introuvable(s) ou hors de vos projets').replace('{n}', lost) : ''), lost ? 'warning' : 'info');
      setTimeout(refresh,200);
    }
    // Enregistrer : une vraie fenêtre, le nom de la playlist chargée proposé. Même fiche (pl_id) et
    // même nom : elle est MISE À JOUR ; un autre nom : une NOUVELLE fiche (on n'écrase jamais
    // une autre playlist — un homonyme est seulement signalé).
    const saveIn=saveDlg.querySelector('.plb-save-name'), saveEx=saveDlg.querySelector('.plb-save-exists');
    let _baseNames=[];
    const saveChk=()=>{ const v=saveIn.value.trim(); saveEx.hidden = !v || (S.pl_id && v===(S.pl_name||'')) || !_baseNames.includes(v); };
    saveIn.oninput=saveChk;
    $('.plb-savelist').onclick = async ()=>{
      saveIn.value=S.pl_name||''; saveEx.hidden=true; saveDlg.showModal(); saveIn.select();
      try{ _baseNames=(await basePlaylists()).filter(x=>x.id!==S.pl_id).map(x=>x.name); }catch(_){ _baseNames=[]; }
      saveChk();
    };
    saveDlg.querySelector('form').onsubmit=async (e)=>{
      e.preventDefault();
      const name=saveIn.value.trim(); if(!name) return;
      saveDlg.close();
      const items=(S.playlist||[]).map(plExport), same=!!S.pl_id && name===(S.pl_name||'');
      const r = same ? await jfetch('/api/media/playlists/'+encodeURIComponent(S.pl_id),'PUT',{items, name})
                     : await jfetch('/api/media/playlists','POST',{name, items, vmid});
      if(!r.ok){ toast(T('plugin.player.pl_save_fail','Échec enregistrement : ')+((r.d&&r.d.error)||r.status),'error'); return; }
      await api('/pl_mark',{id:r.d.id, name});
      toast(T('plugin.player.pl_saved','Playlist enregistrée : ')+name,'info'); refresh(); if(ml.reload) ml.reload();
    };
    // Charger ▾ : les playlists de la base ; puis, s'il en reste, les ANCIENS fichiers du dossier
    // Playlist du player — un clic les importe dans la base (rangés dans le projet du player) et
    // les charge.
    async function importOld(name){
      const f=await (await api('/listfile?name='+encodeURIComponent(name))).json().catch(()=>({}));
      if(!f.ok){ toast(T('plugin.player.pl_load_fail','Échec chargement : ')+(f.error||'?'),'error'); return; }
      const r=await jfetch('/api/media/playlists/import','POST',{data:f.data, name:f.name, vmid});
      if(!r.ok){ toast(T('plugin.player.pl_imp_fail','Import refusé : ')+((r.d&&r.d.error)||r.status),'error'); return; }
      if(ml.reload) ml.reload();
      await loadBasePl(r.d.id);
    }
    async function openLists(){
      listsPop.hidden=false; colsPop.hidden=true;
      listsPop.innerHTML='<div class="plb-list-empty">'+esc(T('plugin.player.loading','Chargement…'))+'</div>';
      let base=[], old=[];
      try{ base=await basePlaylists(); }catch(_){}
      try{ old=(((await (await api('/lists')).json())||{}).lists||[]); }catch(_){}
      listsPop.innerHTML='';
      if(!base.length && !old.length){ listsPop.innerHTML='<div class="plb-list-empty">'+esc(T('plugin.player.no_playlist','Aucune playlist enregistrée.'))+'</div>'; return; }
      const row=(name, n, run, tip)=>{ const d=document.createElement('div'); d.className='plb-list-row'; if(tip) d.title=tip;
        d.innerHTML=`<span class="plb-list-name">${esc(name)}</span><span class="plb-list-n">${esc(n)}</span>`;
        d.onclick=()=>{ listsPop.hidden=true; run(); }; listsPop.appendChild(d); };
      base.forEach(x=>row(x.name, T('plugin.player.pl_n','{n} élément(s)').replace('{n}', (x.tech||{}).items||0), ()=>loadBasePl(x.id)));
      if(old.length){
        const h=document.createElement('div'); h.className='plb-list-head'; h.textContent=T('plugin.player.pl_old','Anciens fichiers du player — un clic les importe dans la base');
        listsPop.appendChild(h);
        old.forEach(l=>row(l.name, T('plugin.player.pl_n','{n} élément(s)').replace('{n}', l.items), ()=>importOld(l.name),
                           T('plugin.player.pl_old_tip','Importer dans la base des médias, puis charger')));
      }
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
      else if(e.altKey && (k==='ArrowUp' || k==='ArrowDown') && plPanelEl.dataset.view==='playlist' && plMulti.size){
        // Alt+↑/↓ : la sélection monte / descend d'une ligne (en bloc)
        e.preventDefault();
        const sel=[...plMulti].sort((a,b)=>a-b), n=(S.playlist||[]).length;
        if(k==='ArrowUp' && sel[0]>0) movePl(sel, sel[0]-1);
        else if(k==='ArrowDown' && sel[sel.length-1]<n-1) movePl(sel, sel[sel.length-1]+2);
      }
      else if(k==='Home'){ api('/seek',{seconds:0}).then(()=>setTimeout(refresh,300)); }
      else if(k==='End'){ api('/seek',{seconds:Math.max(0,(S.duration||0)-0.1)}).then(()=>setTimeout(refresh,300)); }
    }
    this._onKey = onKey;
    el.addEventListener('keydown', onKey);

    // ── Suivant (média glissé pendant la lecture, hors playlist) ─────────
    function renderQueued(){
      const q=S.queued, box=$('.plb-mv-next'); if(!box) return;
      box.hidden=!q;
      if(!q) return;
      const nx=box.querySelector('.plb-mv-next-name');
      const nh=esc(entryName(q)) + homHint(q); if(nx._h!==nh){ nx._h=nh; nx.innerHTML=nh; }
      nx.title = q.file || q.asset || '';
      const fe=box.querySelector('.plb-mv-next-fetch'); if(!fe) return;
      const fh=q.avail==='missing' ? availTag(q) : ''; if(fe._h!==fh){ fe._h=fh; fe.innerHTML=fh; }
    }
    $('.plb-mv-next-clear').onclick=async ()=>{ await api('/queue',{clear:true}); setTimeout(refresh,200); };

    // ── SORTIE OSD : réglages à chaud (/osd), préréglages de mise en page (base, tous players) ──
    const OSD_ELS=[['border','osd_el_border','Cadre d\'état'],['state','osd_el_state','État'],['title','osd_el_title','Nom du clip'],
      ['elapsed','osd_el_elapsed','Temps écoulé'],['remaining','osd_el_remaining','Temps restant'],['tc','osd_el_tc','TC du clip'],
      ['progress','osd_el_progress','Barre de progression'],['pl_pos','osd_el_pl_pos','Position playlist'],
      ['next','osd_el_next','Clip suivant'],['pl_remaining','osd_el_pl_remaining','Reste de la playlist'],['levels','osd_el_levels','Niveaux audio'],
      ['loop','osd_el_loop','Témoin de boucle']];
    const osdLang = () => String(document.documentElement.lang || 'fr').slice(0,2) === 'en' ? 'en' : 'fr';
    let _osdT=null, _osdBusy=0;
    function osdPost(body, now){
      _osdBusy=Date.now(); clearTimeout(_osdT);
      _osdT=setTimeout(async ()=>{ await api('/osd', body); setTimeout(refresh,300); }, now ? 0 : 300);
    }
    function buildOsd(){
      const t=$('.plb-osd-els');
      t.innerHTML=`<tr><th></th><th></th><th>X %</th><th>Y %</th><th>${esc(T('plugin.player.osd_size','Taille %'))}</th></tr>`
        + OSD_ELS.map(([k,key,fb])=>`<tr data-el="${k}"><td><input type="checkbox" data-f="on"></td><td>${esc(T('plugin.player.'+key,fb))}</td>`
          + ['x','y','s'].map(f=>`<td><input type="number" data-f="${f}" min="0" max="100" step="0.5"></td>`).join('') + '</tr>').join('');
      t.addEventListener('change', e=>{ const tr=e.target.closest('tr[data-el]'); if(!tr) return;
        const f=e.target.dataset.f, k=tr.dataset.el;
        const v = f==='on' ? e.target.checked : Math.max(0, Math.min(100, parseFloat(e.target.value)||0))/100;
        osdPost({elements:{[k]:{[f]:v}}}); });
    }
    function renderOsd(){
      const o=S.osd; if(!o) return;
      setText($('.plb-osd-state'), o.enabled ? T('plugin.player.osd_state_on','active') : T('plugin.player.osd_state_off','désactivée'));
      const set=(sel, prop, v)=>{ const n=$(sel); if(n && document.activeElement!==n && Date.now()-_osdBusy>1000 && n[prop]!==v) n[prop]=v; };
      set('.plb-osd-on','checked',!!o.enabled); set('.plb-osd-res','value',o.res||'full');
      set('.plb-osd-frames','checked',!!o.frames); set('.plb-osd-warn','value',o.warn_s); set('.plb-osd-alert','value',o.alert_s);
      if(Date.now()-_osdBusy>1000) $$('.plb-osd-els tr[data-el]').forEach(tr=>{ const e=(o.elements||{})[tr.dataset.el]||{};
        tr.querySelectorAll('input').forEach(inp=>{ if(document.activeElement===inp) return;
          if(inp.dataset.f==='on'){ if(inp.checked!==!!e.on) inp.checked=!!e.on; }
          else { const v=e[inp.dataset.f]!=null ? String(Math.round(e[inp.dataset.f]*1000)/10) : ''; if(inp.value!==v) inp.value=v; } }); });
      const st=S.osd_stats||{}, sEl=$('.plb-osd-stats');
      sEl.title=T('plugin.player.osd_stats_tip','');
      setText(sEl, o.enabled
        ? T('plugin.player.osd_stats','Flux {f} · {w}×{h} · {fps} img/s · {ms} ms/image · {r} éléments mis à jour/s')
            .replace('{f}', S.osd_flow||'').replace('{w}', st.width||'?').replace('{h}', st.height||'?')
            .replace('{fps}', st.fps!=null?st.fps:'…').replace('{ms}', st.render_ms!=null?st.render_ms:'…').replace('{r}', st.redraws_s!=null?st.redraws_s:'…')
        : T('plugin.player.osd_off_note','Désactivée : aucun rendu, aucun flux.'));
    }
    // ── SORTIE KEY : lue au LANCEMENT du script (config `key_output`) — la changer = redéployer,
    // par la route de déploiement (elle fusionne les paramètres : seule cette clé change).
    let _keyBusy=0;
    function renderKey(){
      const on=!!S.key_output, live=!!S.key_flow;
      const n=$('.plb-key-on'); if(n && Date.now()-_keyBusy>15000 && n.checked!==on) n.checked=on;
      setText($('.plb-key-state'), !on ? T('plugin.player.key_state_off','désactivée')
        : !live ? T('plugin.player.key_state_unavail','demandée, indisponible (image média trop ancienne)')
        : (S.key_alpha ? T('plugin.player.key_state_alpha','active · {f} · le clip a une transparence')
                       : T('plugin.player.key_state_opaque','active · {f} · clip sans transparence (key blanc)')).replace('{f}', S.key_flow));
      const osdOn=!!(S.osd||{}).enabled;
      setText($('.plb-out-state'), T('plugin.player.outputs_state','OSD {o} · key {k}')
        .replace('{o}', osdOn ? T('plugin.player.osd_state_on','active') : T('plugin.player.osd_state_off','désactivée'))
        .replace('{k}', on ? T('plugin.player.osd_state_on','active') : T('plugin.player.osd_state_off','désactivée')));
      $('.plb-osd-panel').dataset.on = (osdOn || on) ? '1' : '0';
    }
    $('.plb-key-on').onchange=async e=>{
      const v=e.target.checked;
      if(!window.confirm(T('plugin.player.key_confirm','Le player va être redéployé pour {a} la sortie key : coupure de quelques secondes. Continuer ?')
          .replace('{a}', v ? T('plugin.player.key_enable','activer') : T('plugin.player.key_disable','désactiver')))){
        e.target.checked=!v; return; }
      _keyBusy=Date.now();
      try{
        const r=await fetch(`/api/containers/${vmid}/deploy`,{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({type:'player', params:{key_output:v}})});
        const d=await r.json().catch(()=>({}));
        if(!r.ok || d.ok===false){ e.target.checked=!v; _keyBusy=0; toast(d.error || d.reason || ('HTTP '+r.status),'error'); return; }
        toast(T('plugin.player.key_redeploying','Redéploiement en cours…'),'info');
      }catch(err){ e.target.checked=!v; _keyBusy=0; toast(String(err.message||err),'error'); }
    };
    $('.plb-osd-on').onchange=e=>osdPost({enabled:e.target.checked, lang:osdLang()}, true);
    $('.plb-osd-res').onchange=e=>osdPost({res:e.target.value}, true);
    $('.plb-osd-frames').onchange=e=>osdPost({frames:e.target.checked});
    $('.plb-osd-warn').onchange=e=>osdPost({warn_s:parseFloat(e.target.value)||0});
    $('.plb-osd-alert').onchange=e=>osdPost({alert_s:parseFloat(e.target.value)||0});
    buildOsd();
    const osdDlg=$('.plb-osd-dlg');
    $('.plb-osd-open').onclick=()=>{ if(!osdDlg.open) osdDlg.showModal(); };
    $('.plb-osd-close').onclick=()=>osdDlg.close();
    // Préréglages : mécanisme générique du cœur (/api/plugins/player/presets, portée globale) — une
    // mise en page se rappelle sur n'importe quel player, et par macro (`osd_recall`).
    // Contenu : {kind:'osd', reglages:{'/osd': <mise en page>}} — sans `enabled` ni `lang`.
    const PRESETS='/api/plugins/player/presets';
    let _presets=[];
    async function loadPresets(){
      try{ _presets=((await (await fetch(PRESETS)).json()).presets||[]).filter(p=>(p.value||{}).kind==='osd'); }catch(e){ _presets=[]; }
      const sel=$('.plb-osd-preset'), cur=sel.value;
      sel.innerHTML=`<option value="">${esc(T('plugin.player.osd_preset_pick','— préréglage —'))}</option>`
        + _presets.map(p=>`<option value="${esc(p.name)}">${esc(p.name)}</option>`).join('');
      if(_presets.some(p=>p.name===cur)) sel.value=cur;
    }
    const presetLayout = () => { const p=_presets.find(x=>x.name===$('.plb-osd-preset').value); return p ? ((p.value||{}).reglages||{})['/osd'] : null; };
    $('.plb-osd-p-apply').onclick=async ()=>{ const l=presetLayout(); if(!l){ toast(T('plugin.player.osd_preset_none','Choisissez un préréglage'),'warning'); return; }
      await api('/osd', l); toast(T('plugin.player.osd_preset_applied','Préréglage appliqué'),'info'); setTimeout(refresh,300); };
    $('.plb-osd-p-save').onclick=async ()=>{
      const o=S.osd; if(!o) return;
      const name=(window.prompt(T('plugin.player.osd_preset_name','Nom du préréglage OSD :'), $('.plb-osd-preset').value||'')||'').trim();
      if(!name) return;
      const layout={res:o.res, warn_s:o.warn_s, alert_s:o.alert_s, frames:!!o.frames, elements:o.elements};
      const r=await fetch(`${PRESETS}/${encodeURIComponent(name)}`,{method:'PUT',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({kind:'osd', reglages:{'/osd':layout}})});
      const d=await r.json().catch(()=>({}));
      if(!r.ok){ toast(d.error||('HTTP '+r.status),'error'); return; }
      toast(T('plugin.player.osd_preset_saved','Préréglage enregistré : ')+name,'info'); await loadPresets(); $('.plb-osd-preset').value=name;
    };
    $('.plb-osd-p-del').onclick=async ()=>{ const n=$('.plb-osd-preset').value; if(!n) return;
      const r=await fetch(`${PRESETS}/${encodeURIComponent(n)}`,{method:'DELETE'});
      if(r.ok){ toast(T('plugin.player.osd_preset_deleted','Préréglage supprimé'),'info'); loadPresets(); } };
    // Appliquer à PLUSIEURS players : la liste des players démarrés, cochés un par un.
    $('.plb-osd-p-others').onclick=async ()=>{
      const box=$('.plb-osd-others');
      if(!box.hidden){ box.hidden=true; return; }
      if(!presetLayout()){ toast(T('plugin.player.osd_preset_none','Choisissez un préréglage'),'warning'); return; }
      let cts=[]; try{ cts=await (await fetch('/api/containers')).json(); }catch(e){}
      const players=(Array.isArray(cts)?cts:[]).filter(c=>{ try{ return JSON.parse(c.deploy_config||'{}').type==='player'; }catch(e){ return false; } })
        .filter(c=>c.vmid!==vmid && c.status==='running');
      box.innerHTML = players.length
        ? players.map(c=>`<label><input type="checkbox" value="${c.vmid}" checked> ${esc(c.hostname||('#'+c.vmid))}</label>`).join('')
          + `<button type="button" class="btn plb-osd-others-go">${esc(T('plugin.player.osd_apply_n','Appliquer'))}</button>`
        : `<span class="muted">${esc(T('plugin.player.osd_no_other','Aucun autre player démarré.'))}</span>`;
      box.hidden=false;
      const go=box.querySelector('.plb-osd-others-go');
      if(go) go.onclick=async ()=>{
        const l=presetLayout(), ids=[...box.querySelectorAll('input:checked')].map(x=>+x.value); let ok=0;
        for(const v of ids){ try{ const r=await fetch(`/api/containers/${v}/plugin/osd`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(l)}); if(r.ok) ok++; }catch(e){} }
        toast(T('plugin.player.osd_applied_n','Préréglage appliqué à {ok} player(s) sur {n}').replace('{ok}',ok).replace('{n}',ids.length), ok===ids.length?'info':'warning');
        box.hidden=true; };
    };
    loadPresets();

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
      st.dataset.st=stk; setText(st, stl);
      $('.plb-screen').dataset.st=stk;
      setText($('.plb-clip'), s.file || '—');
      $('.plb-clip').title = s.file || '';

      // timecode — mis à jour en interpolation rAF entre les polls
      _tcBase = pos; _tcBaseTime = performance.now(); _tcDur = dur; _tcPlaying = !!s.playing; _tcSpeed = s.speed||1;

      // badges
      setText($('.plb-b-fps'), (s.fps||0)+' fps');
      setText($('.plb-b-src'), s.source&&s.source.width ? `${s.source.width}×${s.source.height}` : 'src ?');
      setText($('.plb-b-speed'), (s.speed||1)+'×');
      const gapEl=$('.plb-b-gap');
      if(s.video_max_gap_ms){ setHidden(gapEl, false); setText(gapEl, 'gap '+s.video_max_gap_ms+'ms'); } else setHidden(gapEl, true);
      renderLoaded();
      const recEl=$('.plb-b-rec');
      setHidden(recEl, !s.recording_source);
      setHidden($('.plb-live'), !s.recording_source);
      if(s.recording_source){
        recEl.classList.toggle('plb-b-rec-stalled', !!s.growing_stalled);
        setText(recEl, s.growing_stalled ? T('plugin.player.rec_stalled','● REC — plus de données')
          : (s.behind_live_s!=null ? T('plugin.player.rec_behind','● REC −{s} s').replace('{s}', Number(s.behind_live_s).toFixed(1)) : '● REC'));
        recEl.title = T('plugin.player.rec_tip','Fichier en cours d\'enregistrement : retard sur ce qui est déjà écrit');
      }
      const warnEl=$('.plb-warn');
      if(s.format_warning){ setText(warnEl, '⚠ '+s.format_warning); setHidden(warnEl, false); } else { setHidden(warnEl, true); }

      // timeline — progress/playhead interpolés par rAF ; marqueurs mis à jour au poll
      if(!dragging){
        if(!_tcPlaying){ // en pause/arrêt le rAF ne tourne pas, on met à jour directement
          setProgress(dur>0 ? Math.min(100,pos/dur*100) : 0);
        }
        const inM=$('.plb-mark-in'), outM=$('.plb-mark-out'), rng=$('.plb-range');
        if(dur>0 && s.in_point!=null){ setHidden(inM, false); setStyle(inM, 'left', (s.in_point/dur*100)+'%'); } else setHidden(inM, true);
        if(dur>0 && s.out_point!=null){ setHidden(outM, false); setStyle(outM, 'left', (s.out_point/dur*100)+'%'); } else setHidden(outM, true);
        if(dur>0 && s.in_point!=null && s.out_point!=null){
          setStyle(rng, 'display', 'block'); setStyle(rng, 'left', (s.in_point/dur*100)+'%'); setStyle(rng, 'width', ((s.out_point-s.in_point)/dur*100)+'%');
        } else setStyle(rng, 'display', 'none');
      }
      const mi = s.in_point!=null?tc(s.in_point).slice(0,8):'—', mo=s.out_point!=null?tc(s.out_point).slice(0,8):'—';
      setText($('.plb-marks-info'), `In ${mi} · Out ${mo}`);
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
      if(plSel<0 && s.pl_index>=0){ plSel=s.pl_index; plMulti=new Set([plSel]); }
      { const nm=$('.plb-pl-name'), dirty=!!(s.pl_dirty && (s.playlist||[]).length);
        nm.textContent=(s.pl_name || T('plugin.player.pl_untitled','Sans nom')) + (dirty ? ' •' : '');
        nm.title=dirty ? T('plugin.player.pl_dirty_tip','Modifiée depuis son enregistrement') : ''; }
      renderPlaylistIfChanged(); autoFetch(); renderQueued(); renderOsd(); renderKey();

      // audio
      if(s.audio){
        if(Date.now()-_audioDirty > 1000)
          audio={ mute:(s.audio.mute||[]).slice(), solo:(s.audio.solo||[]).slice(), gain:(s.audio.gain||[]).slice() };
        renderAudioBtns(); renderRoute(s.audio_sources, s.audio.route); }

      const _etat = s.playing ? T('plugin.player.st_playing','lecture')
                  : (s.paused ? T('plugin.player.st_paused','pause') : T('plugin.player.st_stopped','arrêt'));
      setText(status, T('plugin.player.status_line', '{etat} · {fps} fps · sortie {sortie} · racine {racine} · v{version}')
        .replace('{etat}', _etat)
        .replace('{fps}', s.fps || 0)
        .replace('{sortie}', s.output ? `${s.output.width}×${s.output.height}@${s.output.fps}` : '?')
        .replace('{racine}', s.media_root)
        .replace('{version}', s.plugin_version));

      // cadence adaptative : rapide en lecture, lent au repos. 250 ms suffisent en lecture : le TC et
      // la timeline sont interpolés par l'horloge d'affichage ; chaque poll coûte une image de plus.
      schedule(s.playing ? 250 : 1200);
    }

    let _timer=null;
    function schedule(ms){ clearTimeout(_timer); _timer=setTimeout(()=>refresh(), ms); }
    _uiLoop();
    $('.plb-mark-in').dataset.l='IN'; $('.plb-mark-out').dataset.l='OUT';   // une fois : réécrit au poll, il restylait

    buildMeters();
    loadFiles();
    refresh();
    this._cleanup = ()=>{ _gone=true; clearTimeout(_timer); clearTimeout(_uiT); try{ ml.destroy(); }catch(_){}
      if(_tcRaf){ cancelAnimationFrame(_tcRaf); _tcRaf=null; }
      el.removeEventListener('keydown', onKey);
      if(this._onDocClick) document.removeEventListener('click', this._onDocClick); };
  },
  unmount(){
    try{ this._cleanup && this._cleanup(); }catch(_){}
  }
};

// ── Bloc « Lecteur — transport » exporté au workspace (ui.widgets, 2026-10-20) ─────────────────
// Le haut de la console, monté seul dans un panneau : état, timecode, DURÉE / RESTE, badges, barre de
// position (scrub), Mark In / Out / Clear + boucle In→Out, transport, Loop, vitesses, action de fin.
// Contrat du workspace : `el` vide, PLUSIEURS montages par page (rien de global, tout sous `el`),
// une boucle d'état par montage, `unmount()` arrête tout ; `ctx.editMode` : affiché, aucune commande.
// Touches, interrupteurs, choix de vitesse et liste de fin : contrôles du CATALOGUE partagé
// (ctl-push, BobiControls). L'écran et la barre de position gardent l'afficheur de la console (.plb-*).
// Mêmes requêtes que la console (/play, /seek, /speed…) : garder les deux en accord.
window.MXLPlugins["player"].widgets = {
  transport: {
    mount(el, vmid, ctx){
      ctx = ctx || {};
      const T = ctx.T || ((k, d) => { const v = window.t ? window.t(k) : k; return (v && v !== k) ? v : (d !== undefined ? d : k); });
      const toast = ctx.toast || (() => {});
      const editing = () => typeof ctx.editMode === 'function' ? !!ctx.editMode() : !!ctx.editMode;
      const BC = window.BobiControls;
      const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
      const base = `/api/containers/${vmid}/plugin`;
      const api = (path, body) => fetch(base + path, {method: body === undefined ? 'GET' : 'POST',
        headers: {'Content-Type': 'application/json'}, body: body === undefined ? undefined : JSON.stringify(body || {})});
      let gone = false, S = {}, outFps = 25, dragging = false, pollT = null, tickT = null;
      const ctls = [];
      // Commande : rien en édition ; sinon la requête, puis un relevé d'état rapproché.
      async function cmd(path, body, after){
        if(editing() || gone) return;
        try{ const r = await api(path, body || {}); if(!r.ok) toast(T('plugin.player.w_cmd_err', 'Commande refusée : {p} (HTTP {s})').replace('{p}', path).replace('{s}', r.status), 'warning'); }
        catch(e){ toast(T('plugin.player.w_cmd_err_net', 'Player injoignable'), 'error'); }
        schedule(after == null ? 300 : after);
      }
      const pb = (cls, txt, tip, extra) => `<button type="button" class="ctl-push ctl-push--small ${cls}"${tip ? ` title="${esc(tip)}" aria-label="${esc(tip)}"` : ''}${extra || ''}>${txt}</button>`;
      el.innerHTML = `<div class="plb plb-w" tabindex="0">
        <div class="plb-w-group meta" hidden></div>
        <div class="plb-screen" data-st="stop">
          <div class="plb-screen-top"><span class="plb-state" data-st="stop"></span><span class="plb-clip">—</span></div>
          <div class="plb-tc-row">
            <div class="plb-tc"><span class="plb-tc-pos">00:00:00:00</span></div>
            <div class="plb-tc-right">
              <div class="plb-tc-sub">${esc(T('plugin.player.duration_lbl', 'DURÉE'))} <b class="plb-tc-dur">--:--:--:--</b></div>
              <div class="plb-tc-sub">${esc(T('plugin.player.remaining_lbl', 'RESTE'))} <b class="plb-tc-rem">--:--:--:--</b></div>
            </div>
          </div>
          <div class="plb-badges"><span class="plb-badge plb-b-fps">— fps</span><span class="plb-badge plb-b-src">—</span><span class="plb-badge plb-b-speed">1×</span></div>
        </div>
        <div class="plb-timeline-wrap">
          <div class="plb-timeline" tabindex="0"><div class="plb-tl-tc" hidden></div><div class="plb-range"></div>
            <div class="plb-mark plb-mark-in" data-l="IN" hidden></div><div class="plb-mark plb-mark-out" data-l="OUT" hidden></div>
            <div class="plb-progress"></div><div class="plb-playhead"></div></div>
          <div class="plb-marks-row">
            ${pb('plb-w-in', '⟦ Mark In', T('plugin.player.w_in_tip', 'Point d\'entrée à la position courante (I)'))}
            ${pb('plb-w-out', 'Mark Out ⟧', T('plugin.player.w_out_tip', 'Point de sortie à la position courante (O)'))}
            ${pb('plb-w-clear', 'Clear', T('plugin.player.w_clear_tip', 'Effacer les points In et Out'))}
            <span class="plb-w-rl"></span>
            <span class="plb-marks-info"></span>
          </div>
        </div>
        <div class="plb-w-tr">
          ${pb('plb-w-start', '⏮︎', T('plugin.player.home_tip', 'Début (Home)'))}
          ${pb('plb-w-stepb', '◀︎ǁ', T('plugin.player.prev_tip', 'Image précédente (←)'))}
          ${pb('plb-w-cue', 'CUE', T('plugin.player.cue_tip', 'Cue : 1re image'))}
          ${pb('plb-w-play', '<span class="ctl-led" style="--ctl-led-col:var(--status-running-fg)"></span>▶︎', T('plugin.player.play_tip', 'Lecture (Espace)'))}
          ${pb('plb-w-pause', '<span class="ctl-led" style="--ctl-led-col:var(--status-warning-fg)"></span>⏸︎', T('plugin.player.pause_tip', 'Pause (Espace)'))}
          ${pb('plb-w-stepf', 'ǁ▶︎', T('plugin.player.w_next_tip', 'Image suivante (→)'))}
          ${pb('plb-w-end', '⏭︎', T('plugin.player.w_end_tip', 'Fin (End)'))}
          <span class="plb-w-loop"></span>
          <span class="plb-w-sp"></span>
          <span class="plb-w-ea"></span>
        </div>
      </div>`;
      const root = el.firstElementChild;
      const $ = s => root.querySelector(s);
      const setText = (n, v) => { if(n && n.textContent !== v) n.textContent = v; };
      const setStyle = (n, k, v) => { if(n && n.style[k] !== v) n.style[k] = v; };
      const setHidden = (n, v) => { v = !!v; if(n && n.hidden !== v) n.hidden = v; };
      const tc = sec => PlayerTC.fmt(sec, outFps);

      // Contrôles du catalogue. `src === 'user'` seulement : un set() au relevé d'état ne renvoie rien.
      const mk = (kind, host, opts, onUser) => {
        if(!BC) return null;
        const c = BC.create(kind, $(host), opts); ctls.push(c);
        c.on('change', (v, m) => { if(!m || m.source === 'user') onUser(v); });
        return c;
      };
      const rlCtl = mk('toggle', '.plb-w-rl', {label: 'In→Out', size: 'small', led: true}, v => cmd('/rangeloop', {on: !!v}));
      const loopCtl = mk('toggle', '.plb-w-loop', {label: 'Loop', size: 'small', led: true}, v => cmd('/loop', {loop: !!v}));
      const SPEEDS = [0.25, 0.5, 1, 2, 4];
      const spCtl = mk('buttons', '.plb-w-sp', {label: T('plugin.player.speed_tip', 'Vitesse de lecture'), showLabel: false,
        options: SPEEDS.map(x => ({value: String(x), label: x + '×'})), value: '1'}, v => v != null && cmd('/speed', {speed: parseFloat(v)}, 400));
      const eaCtl = mk('select', '.plb-w-ea', {label: T('plugin.player.end_action_tip', 'Action en fin de média'), showLabel: false,
        options: [['freeze', 'end_freeze', 'Fin : Freeze'], ['black', 'end_black', 'Fin : Noir'], ['loop', 'end_loop', 'Fin : Boucle'], ['next', 'end_next', 'Fin : Suivant']]
          .map(([v, k, d]) => ({value: v, label: T('plugin.player.' + k, d)})), value: 'freeze'}, v => cmd('/endaction', {mode: v}));
      const rlTip = $('.plb-w-rl button'); if(rlTip) rlTip.title = T('plugin.player.w_rangeloop_tip', 'Boucler la plage In→Out');

      const on = (sel, fn) => { const n = $(sel); if(n) n.addEventListener('click', fn); };
      on('.plb-w-play', () => cmd('/play', {}, 150));
      on('.plb-w-pause', () => cmd('/pause', {}, 150));
      on('.plb-w-cue', () => cmd('/cue', {}, 400));
      on('.plb-w-start', () => cmd('/seek', {seconds: 0}, 400));
      on('.plb-w-end', () => S.recording_source ? cmd('/chase_live', {}, 400) : cmd('/seek', {seconds: Math.max(0, (S.duration || 0) - 0.1)}, 400));
      on('.plb-w-stepb', () => cmd('/step', {frames: -1}, 300));
      on('.plb-w-stepf', () => cmd('/step', {frames: 1}, 300));
      on('.plb-w-in', () => cmd('/in', {}));
      on('.plb-w-out', () => cmd('/out', {}));
      on('.plb-w-clear', () => cmd('/clearmarks', {}));

      // Barre de position : survol = timecode visé ; glisser = scrub, la position part au relâcher.
      const tl = $('.plb-timeline'), tlTc = $('.plb-tl-tc');
      const ratio = ev => { const r = tl.getBoundingClientRect(); return r.width > 0 ? Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width)) : 0; };
      const setProgress = r => { r = Math.round(r * 10) / 10; setStyle($('.plb-progress'), 'transform', 'scaleX(' + (r / 100) + ')'); setStyle($('.plb-playhead'), 'left', r + '%'); };
      const showTip = ev => { const d = S.duration || 0; if(d <= 0){ tlTc.hidden = true; return; }
        const k = ratio(ev); tlTc.hidden = false; tlTc.style.left = (k * 100) + '%'; tlTc.textContent = tc(k * d).slice(0, 11); };
      tl.addEventListener('pointermove', ev => { if(!dragging) showTip(ev); });
      tl.addEventListener('pointerleave', () => { if(!dragging) tlTc.hidden = true; });
      tl.addEventListener('pointerdown', ev => {
        const d = S.duration || 0; if(d <= 0 || editing()) return;
        dragging = true; try{ tl.setPointerCapture(ev.pointerId); }catch(_){}
        const upd = e => { setProgress(ratio(e) * 100); showTip(e); };
        upd(ev);
        const up = e => { dragging = false; try{ tl.releasePointerCapture(ev.pointerId); }catch(_){}
          tl.removeEventListener('pointermove', upd); tl.removeEventListener('pointerup', up); tl.removeEventListener('pointercancel', up);
          tlTc.hidden = true; cmd('/seek', {seconds: ratio(e) * d}, 400); };
        tl.addEventListener('pointermove', upd); tl.addEventListener('pointerup', up); tl.addEventListener('pointercancel', up);
      });

      // Raccourcis : seulement quand CE bloc a le focus (deux lecteurs sur la page).
      const onKey = e => {
        if(['INPUT', 'SELECT', 'TEXTAREA'].includes(e.target.tagName || '')) return;
        const k = e.key, go = (p, b, a) => { e.preventDefault(); cmd(p, b, a); };
        if(k === ' ') go(S.playing ? '/pause' : '/play', {}, 150);
        else if(k === 'ArrowRight') go('/step', {frames: 1});
        else if(k === 'ArrowLeft') go('/step', {frames: -1});
        else if(k === 'i' || k === 'I') go('/in', {});
        else if(k === 'o' || k === 'O') go('/out', {});
        else if(k === 'Home') go('/seek', {seconds: 0});
        else if(k === 'End') go('/seek', {seconds: Math.max(0, (S.duration || 0) - 0.1)});
      };
      root.addEventListener('keydown', onKey);

      // Groupe de lecture / lecture synchrone : un geste ici reprend ce player à son groupe — le dire.
      [['/api/playout_groups/member/', 'group_banner', 'Sortie {l} du groupe de lecture « {n} » : le groupe la charge et la lance — pilotez-la depuis le groupe.'],
       ['/api/sync_groups/member/', 'sync_banner', 'Canal {l} de la lecture synchrone « {n} » : un geste de transport ici le fait sortir de la lecture commune — pilotez-le depuis le groupe.']]
        .forEach(([u, k, d]) => fetch(u + vmid).then(r => r.ok ? r.json() : null).then(j => { const g = j && j.group, b = $('.plb-w-group');
          if(!g || !b || gone) return; b.textContent = T('plugin.player.' + k, d).replace('{l}', g.letter).replace('{n}', g.name); b.hidden = false; }).catch(() => {}));

      // Horloge d'affichage : TC et position interpolés entre deux relevés (comme la console).
      let tcBase = 0, tcAt = 0, tcDur = 0, tcPlay = false, tcSpeed = 1;
      function tick(){
        if(gone) return;
        if(!root.isConnected){ stop(); return; }
        const pos = PlayerTC.position(tcBase, tcAt, performance.now(), tcPlay, tcSpeed, tcDur);
        setText($('.plb-tc-pos'), tc(pos));
        setText($('.plb-tc-dur'), tcDur > 0 ? tc(tcDur) : '--:--:--:--');
        const rem = $('.plb-tc-rem');
        if(tcDur > 0){ const r = PlayerTC.remaining(tcDur, pos, outFps); setText(rem, tc(r));
          rem.classList.toggle('tail-amber', r <= 10 && r > 3 && tcPlay); rem.classList.toggle('tail-red', r <= 3 && tcPlay); }
        else setText(rem, '--:--:--:--');
        if(!dragging && tcDur > 0) setProgress(Math.min(100, pos / tcDur * 100));
        tickT = setTimeout(tick, 80);
      }
      function render(s){
        const dur = s.duration || 0, pos = s.position || 0, k = PlayerTC.stateKey(s);
        const st = $('.plb-state'); st.dataset.st = k; $('.plb-screen').dataset.st = k;
        setText(st, T('plugin.player.' + {eof: 'st_eof', play: 'st_playing', pause: 'st_paused', stop: 'st_stopped'}[k], k));
        setText($('.plb-clip'), s.file || '—'); $('.plb-clip').title = s.file || '';
        tcBase = pos; tcAt = performance.now(); tcDur = dur; tcPlay = !!s.playing; tcSpeed = s.speed || 1;
        setText($('.plb-b-fps'), (s.fps || 0) + ' fps');
        setText($('.plb-b-src'), s.source && s.source.width ? `${s.source.width}×${s.source.height}` : 'src ?');
        setText($('.plb-b-speed'), (s.speed || 1) + '×');
        if(!dragging){
          if(!tcPlay) setProgress(dur > 0 ? Math.min(100, pos / dur * 100) : 0);
          const im = $('.plb-mark-in'), om = $('.plb-mark-out'), rg = $('.plb-range');
          if(dur > 0 && s.in_point != null){ setHidden(im, false); setStyle(im, 'left', (s.in_point / dur * 100) + '%'); } else setHidden(im, true);
          if(dur > 0 && s.out_point != null){ setHidden(om, false); setStyle(om, 'left', (s.out_point / dur * 100) + '%'); } else setHidden(om, true);
          if(dur > 0 && s.in_point != null && s.out_point != null){ setStyle(rg, 'display', 'block');
            setStyle(rg, 'left', (s.in_point / dur * 100) + '%'); setStyle(rg, 'width', ((s.out_point - s.in_point) / dur * 100) + '%'); }
          else setStyle(rg, 'display', 'none');
        }
        setText($('.plb-marks-info'), `In ${s.in_point != null ? tc(s.in_point).slice(0, 8) : '—'} · Out ${s.out_point != null ? tc(s.out_point).slice(0, 8) : '—'}`);
        $('.plb-w-play .ctl-led').classList.toggle('on', !!s.playing);
        $('.plb-w-pause .ctl-led').classList.toggle('on', !!s.paused && !s.playing);
        if(rlCtl) rlCtl.set(!!s.range_loop);
        if(loopCtl) loopCtl.set(!!s.loop);
        if(spCtl){ const sp = SPEEDS.find(x => Math.abs(x - (s.speed || 1)) < 1e-3); spCtl.set(sp != null ? String(sp) : null); }
        if(eaCtl && !root.querySelector('.plb-w-ea select:focus')) eaCtl.set(s.end_action || 'freeze');
      }
      async function poll(){
        if(gone) return;
        if(!root.isConnected){ stop(); return; }
        let ok = false;
        try{ const r = await api('/state'); if(r.ok){ S = await r.json(); outFps = (S.output && S.output.fps) || 25; ok = true; } }catch(_){}
        if(gone) return;
        if(ok) render(S); else { setText($('.plb-state'), T('plugin.player.state_na', 'état indisponible')); $('.plb-state').dataset.st = 'eof'; }
        schedule(ok && S.playing ? 250 : (ok ? 1000 : 3000));
      }
      function schedule(ms){ if(gone) return; clearTimeout(pollT); pollT = setTimeout(poll, ms); }
      function stop(){
        if(gone) return; gone = true;
        clearTimeout(pollT); clearTimeout(tickT);
        root.removeEventListener('keydown', onKey);
        ctls.forEach(c => { try{ c.destroy(); }catch(_){} });
      }
      poll(); tick();
      return {unmount(){ stop(); el.innerHTML = ''; }};
    }
  }
};
// Logique pure du bloc (sans DOM) — exécutée telle quelle par tests/verif_player_widget_transport.py.
/* player-tc-core:begin */
var PlayerTC = {
  // Timecode HH:MM:SS:FF à la cadence de SORTIE (la console arrondit l'image, plafonnée à fps-1).
  fmt(sec, fps){
    fps = Math.max(1, Math.round(fps || 25)); sec = Math.max(0, sec || 0);
    const p = n => String(Math.floor(n)).padStart(2, '0');
    let ff = Math.round((sec - Math.floor(sec)) * fps); if(ff >= fps) ff = fps - 1;
    return `${p(sec / 3600)}:${p(sec % 3600 / 60)}:${p(sec % 60)}:${p(ff)}`;
  },
  // Position affichée entre deux relevés : avance au temps écoulé × vitesse en lecture, bornée à la durée.
  position(base, at, now, playing, speed, dur){
    const p = base + (playing ? (now - at) / 1000 * (speed || 1) : 0);
    return dur > 0 ? Math.min(Math.max(0, p), dur) : Math.max(0, p);
  },
  stateKey(s){ return s.eof ? 'eof' : s.playing ? 'play' : s.paused ? 'pause' : 'stop'; },
  // Temps RESTANT = les images qui viennent APRÈS celle à l'antenne : la position est le DÉBUT de
  // l'image montrée, donc fin − position compte encore l'image en cours (« 00:00:00:01 » affiché sur
  // la dernière image, rapporté par l'utilisateur le 28/10). Tombe à 0 sur la dernière image.
  remaining(dur, pos, fps){
    fps = Math.max(1, fps || 25);
    return Math.max(0, (dur || 0) - (pos || 0) - 1 / fps);
  },
};
/* player-tc-core:end */
