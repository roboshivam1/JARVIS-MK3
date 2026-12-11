/* ==========================================================================
   The HUD renderer. Used by the full HUD page and by the panel in the
   conversation; each page owns its own socket and calls into this.

   It draws scenes from the HUD language and nothing else: every piece of
   text goes in as text, never as HTML, and the only markup that is
   inserted is the SVG Mermaid produces in strict mode. Libraries load
   the first time a block needs them - Mermaid alone is 2.5 MB.

     const hud = JarvisHUD.create(rootElement, { token: () => state.token });
     hud.load()           fetch what is already on the HUD
     hud.upsert(scene)    draw a new scene or redraw one with the same id
     hud.remove(ids)      take scenes away
     hud.resize()         after the HUD becomes visible (maps need it)
   ========================================================================== */

(function () {
  'use strict';

  const BASE = '/app/static/vendor/';
  const PALETTE = ['#c9b79c', '#d4685f', '#7fa37a', '#8fa3c9', '#b48fc9', '#c9a24f'];
  const loading = {};

  function loadScript(src) {
    if (!loading[src]) {
      loading[src] = new Promise((resolve, reject) => {
        const s = document.createElement('script');
        s.src = BASE + src;
        s.onload = resolve;
        s.onerror = () => { delete loading[src]; reject(new Error('could not load ' + src)); };
        document.head.appendChild(s);
      });
    }
    return loading[src];
  }

  function loadCss(href) {
    if (!loading[href]) {
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = BASE + href;
      document.head.appendChild(link);
      loading[href] = Promise.resolve();
    }
    return loading[href];
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function fmt(value, unit) {
    if (value === null || value === undefined || value === '') return '-';
    if (typeof value !== 'number') return String(value);
    const rounded = Math.abs(value) >= 100 ? Math.round(value) : Math.round(value * 10) / 10;
    const text = rounded.toLocaleString('en-IN');
    if (unit === '₹') return '₹' + text;
    return unit ? `${text} ${unit}` : text;
  }

  // -- a little markdown, built as DOM ------------------------------------

  function inline(parent, text) {
    const pattern = /(\*\*[^*]+\*\*|\*[^*]+\*)/g;
    let last = 0;
    for (const match of text.matchAll(pattern)) {
      if (match.index > last) parent.appendChild(document.createTextNode(text.slice(last, match.index)));
      const token = match[0];
      const bold = token.startsWith('**');
      parent.appendChild(el(bold ? 'strong' : 'em', null, token.slice(bold ? 2 : 1, bold ? -2 : -1)));
      last = match.index + token.length;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function note(block) {
    const box = el('div', 'hud-note');
    let list = null;
    for (const raw of block.text.split('\n')) {
      const line = raw.trim();
      if (!line) { list = null; continue; }
      if (/^[-•]\s+/.test(line)) {
        if (!list) { list = el('ul'); box.appendChild(list); }
        const item = el('li');
        inline(item, line.replace(/^[-•]\s+/, ''));
        list.appendChild(item);
      } else {
        list = null;
        const p = el('p');
        inline(p, line);
        box.appendChild(p);
      }
    }
    return box;
  }

  // -- blocks -------------------------------------------------------------

  function stat(block) {
    const box = el('div', 'hud-stat');
    if (block.label) box.appendChild(el('div', 'label', block.label));
    const value = el('div', 'value', fmt(block.value, block.unit));
    if (block.target) value.appendChild(el('small', null, ' of ' + fmt(block.target, block.unit)));
    box.appendChild(value);
    if (block.target && typeof block.value === 'number') {
      const ratio = block.value / block.target;
      const track = el('div', 'track');
      const fill = el('div', 'fill' + (block.limit ? (ratio > 1 ? ' over' : '') : (ratio >= 1 ? ' met' : '')));
      fill.style.width = Math.min(ratio, 1) * 100 + '%';
      track.appendChild(fill);
      box.appendChild(track);
    }
    if (block.change) box.appendChild(el('div', 'change', block.change));
    return box;
  }

  async function chart(block, card) {
    const box = el('div', 'hud-chart');
    const canvas = el('canvas');
    box.appendChild(canvas);
    await loadScript('chart.umd.min.js');
    const Chart = window.Chart;
    const muted = '#8a8a92', rule = '#2a2a2f';
    const scatter = block.kind === 'scatter';
    const datasets = (block.series || []).map((s, i) => ({
      label: s.name,
      data: scatter ? (s.points || []).map(([x, y]) => ({ x, y })) : s.values,
      backgroundColor: PALETTE[i % PALETTE.length] + (block.kind === 'line' ? '33' : 'cc'),
      borderColor: PALETTE[i % PALETTE.length],
      borderWidth: block.kind === 'bar' ? 0 : 2,
      pointRadius: block.kind === 'line' ? 2 : 3,
      cubicInterpolationMode: 'monotone',
      spanGaps: false,
    }));
    if (block.goal !== undefined && block.goal !== null && !scatter) {
      datasets.push({
        type: 'line', label: block.goal_label || 'goal',
        data: (block.labels || []).map(() => block.goal),
        borderColor: '#d4685f', borderDash: [5, 4], borderWidth: 1.5,
        pointRadius: 0, fill: false,
      });
    }
    const axis = (title) => ({
      ticks: { color: muted, font: { family: 'JetBrains Mono', size: 10 }, maxRotation: 0, autoSkip: true },
      grid: { color: rule }, border: { color: rule },
      title: title ? { display: true, text: title, color: muted, font: { family: 'JetBrains Mono', size: 10 } } : undefined,
    });
    card.charts.push(new Chart(canvas, {
      type: scatter ? 'scatter' : block.kind,
      data: { labels: scatter ? undefined : block.labels, datasets },
      options: {
        responsive: true, maintainAspectRatio: false, animation: { duration: 300 },
        plugins: {
          legend: { display: datasets.length > 1, labels: { color: muted, boxWidth: 10,
                    font: { family: 'JetBrains Mono', size: 10 } } },
          tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${fmt(scatter ? c.parsed.y : c.parsed.y, block.unit)}` } },
        },
        scales: { x: axis(block.x_label), y: { ...axis(block.y_label), beginAtZero: block.kind === 'bar' } },
      },
    }));
    return box;
  }

  function table(block) {
    const t = el('table', 'hud-table');
    const head = el('tr');
    const rows = block.rows || [];
    (block.columns || []).forEach((c, i) => {
      const numeric = rows.length && rows.every((r) => typeof r[i] === 'number' || r[i] === null);
      head.appendChild(el('th', numeric ? 'num' : null, c));
    });
    t.appendChild(el('thead')).appendChild(head);
    const body = el('tbody');
    for (const row of block.rows || []) {
      const tr = el('tr');
      for (const cell of row) {
        const number = typeof cell === 'number';
        tr.appendChild(el('td', number ? 'num' : null, number ? cell.toLocaleString('en-IN') : (cell ?? '')));
      }
      body.appendChild(tr);
    }
    t.appendChild(body);
    return t;
  }

  async function map(block, card) {
    const box = el('div', 'hud-map');
    await loadCss('leaflet/leaflet.css');
    await loadScript('leaflet/leaflet.js');
    const L = window.L;
    L.Icon.Default.imagePath = BASE + 'leaflet/images/';
    // Drawn once the box is in the page: Leaflet needs real dimensions.
    card.after.push(() => {
      const m = L.map(box, { scrollWheelZoom: false, attributionControl: true });
      L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19, attribution: '© OpenStreetMap contributors',
      }).addTo(m);
      const points = [];
      for (const pin of block.pins) {
        const marker = L.marker([pin.lat, pin.lon]).addTo(m);
        const popup = el('div');
        popup.appendChild(el('strong', null, pin.label || ''));
        if (pin.note) { popup.appendChild(el('br')); popup.appendChild(document.createTextNode(pin.note)); }
        marker.bindPopup(popup);
        if (pin.label) marker.bindTooltip(pin.label);
        points.push([pin.lat, pin.lon]);
      }
      if (block.path && points.length > 1) {
        L.polyline(points, { color: '#d4685f', weight: 3, opacity: 0.8 }).addTo(m);
      }
      if (points.length === 1) m.setView(points[0], 15);
      else m.fitBounds(points, { padding: [30, 30] });
      card.maps.push(m);
    });
    return box;
  }

  let diagramCount = 0;

  async function diagram(block) {
    const box = el('div', 'hud-diagram');
    try {
      await loadScript('mermaid.min.js');
      const mermaid = window.mermaid;
      if (!mermaid.__jarvis) {
        mermaid.initialize({
          startOnLoad: false, securityLevel: 'strict', theme: 'dark',
          fontFamily: 'JetBrains Mono, monospace',
          themeVariables: { background: '#17171a', primaryColor: '#1e1e22',
            primaryBorderColor: '#c9b79c', primaryTextColor: '#ece5d8',
            lineColor: '#8a8a92', fontSize: '13px', edgeLabelBackground: '#17171a',
            tertiaryColor: '#17171a' },
        });
        mermaid.__jarvis = true;
      }
      const { svg } = await mermaid.render('hud-diagram-' + (++diagramCount), block.mermaid);
      box.innerHTML = svg;      // Mermaid's own output, sanitised in strict mode
    } catch (error) {
      box.className = 'hud-problem';
      box.appendChild(el('div', null, 'This diagram could not be drawn.'));
      box.appendChild(el('pre', null, block.mermaid));
    }
    return box;
  }

  function images(block, card, hud) {
    const box = el('div', 'hud-images' + (block.images.length === 1 ? ' single' : ''));
    for (const picture of block.images) {
      const figure = el('figure');
      const img = el('img');
      img.alt = picture.caption || '';
      figure.appendChild(img);
      if (picture.caption) figure.appendChild(el('figcaption', null, picture.caption));
      box.appendChild(figure);
      const source = picture.artifact
        ? '/artifact/' + encodeURIComponent(picture.artifact)
        : '/hud-data/image?url=' + encodeURIComponent(picture.url);
      hud.blob(source).then((url) => {
        img.src = url;
        card.urls.push(url);
        img.onclick = () => window.open(url, '_blank');
      }).catch(() => {
        figure.replaceChildren(el('div', 'hud-problem', 'Picture unavailable' +
          (picture.caption ? ': ' + picture.caption : '')));
      });
    }
    return box;
  }

  // -- scenes -------------------------------------------------------------

  function create(root, options) {
    root.classList.add('hud-root');
    const cards = new Map();          // id -> { node, scene, charts, maps, urls, after }
    const token = options.token;

    async function api(path, init) {
      const response = await fetch(path, {
        ...(init || {}),
        headers: { Authorization: 'Bearer ' + token(), 'Content-Type': 'application/json' },
      });
      if (!response.ok) throw new Error(path + ' ' + response.status);
      return response;
    }

    const hud = {
      async blob(path) {
        const response = await api(path);
        return URL.createObjectURL(await response.blob());
      },

      async load() {
        try {
          const data = await (await api('/hud-data/scenes')).json();
          for (const scene of data.scenes.slice().reverse()) await hud.upsert(scene, true);
        } catch (error) { /* the socket will bring new ones */ }
        empty();
      },

      async upsert(scene, quiet) {
        const card = { scene, charts: [], maps: [], urls: [], after: [] };
        const node = el('article', 'hud-scene' + (scene.pinned ? ' pinned' : ''));
        node.dataset.id = scene.id;
        const head = el('div', 'hud-head');
        head.appendChild(el('span', 'hud-title', scene.title));
        const when = new Date(scene.updated_ts);
        head.appendChild(el('span', 'hud-time', when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })));
        if (scene.refreshable) head.appendChild(button('Refresh', () => api(`/hud-data/scenes/${scene.id}/refresh`, { method: 'POST' })));
        head.appendChild(button(scene.pinned ? 'Unpin' : 'Pin', () =>
          api(`/hud-data/scenes/${scene.id}/pin`, { method: 'POST', body: JSON.stringify({ pinned: !scene.pinned }) })));
        head.appendChild(button('Close', () => api(`/hud-data/scenes/${scene.id}`, { method: 'DELETE' })));
        node.appendChild(head);

        const blocks = el('div', 'hud-blocks' + (scene.layout === 'grid' ? ' grid' : ''));
        node.appendChild(blocks);
        for (const block of scene.blocks) {
          const wrap = el('section', 'hud-block' + (['map', 'diagram'].includes(block.type) && scene.layout === 'grid' ? ' wide' : ''));
          if (block.title) wrap.appendChild(el('h3', null, block.title));
          let body;
          try {
            if (block.type === 'note') body = note(block);
            else if (block.type === 'stat') body = stat(block);
            else if (block.type === 'chart') body = await chart(block, card);
            else if (block.type === 'table') body = table(block);
            else if (block.type === 'map') body = await map(block, card);
            else if (block.type === 'diagram') body = await diagram(block);
            else if (block.type === 'image') body = images(block, card, hud);
            else body = el('div', 'hud-problem', 'Unknown block: ' + block.type);
          } catch (error) {
            body = el('div', 'hud-problem', `This ${block.type} could not be drawn.`);
          }
          wrap.appendChild(body);
          blocks.appendChild(wrap);
        }

        const old = cards.get(scene.id);
        if (old) { release(old); old.node.replaceWith(node); }
        else root.prepend(node);
        cards.set(scene.id, { ...card, node });
        order();
        for (const run of card.after) run();
        empty();
        if (!quiet && !old) node.scrollIntoView({ behavior: 'smooth', block: 'start' });
        return node;
      },

      remove(ids) {
        for (const id of ids) {
          const card = cards.get(id);
          if (!card) continue;
          release(card);
          card.node.remove();
          cards.delete(id);
        }
        empty();
      },

      resize() {
        for (const card of cards.values()) {
          for (const m of card.maps) m.invalidateSize();
          for (const c of card.charts) c.resize();
        }
      },

      count() { return cards.size; },
    };

    function button(label, action) {
      const b = el('button', null, label);
      b.onclick = () => action().catch(() => {});
      return b;
    }

    function release(card) {
      for (const c of card.charts) c.destroy();
      for (const m of card.maps) m.remove();
      for (const u of card.urls) URL.revokeObjectURL(u);
    }

    // Pinned first, then newest.
    function order() {
      const list = [...cards.values()].sort((a, b) =>
        (b.scene.pinned - a.scene.pinned) || b.scene.updated_ts.localeCompare(a.scene.updated_ts));
      for (const card of list) root.appendChild(card.node);
    }

    function empty() {
      let blank = root.querySelector('.hud-empty');
      if (cards.size === 0 && !blank) {
        blank = el('div', 'hud-empty');
        blank.appendChild(document.createTextNode('Nothing on the HUD yet. Ask JARVIS something worth seeing - '));
        blank.appendChild(el('b', null, '"how\'s my month going?"'));
        blank.appendChild(document.createTextNode(' - while this screen is live.'));
        root.appendChild(blank);
      } else if (cards.size && blank) blank.remove();
    }

    return hud;
  }

  function presence(node, stateName) {
    node.classList.remove('live', 'reconnecting');
    if (stateName === 'live') node.classList.add('live');
    if (stateName === 'reconnecting') node.classList.add('reconnecting');
    node.textContent = { live: 'Live', reconnecting: 'Reconnecting', off: 'Off' }[stateName] || 'Not live';
    node.title = stateName === 'live'
      ? 'JARVIS can draw on this screen.'
      : 'JARVIS cannot draw here right now - it is hidden, switched off or disconnected.';
  }

  window.JarvisHUD = { create, presence };
})();
