/* ============================================================
 * KlineTools —— 全站 K 线图统一交互组件
 *  1) 十字光标（纵横贯穿主图/副图，Plotly spikes）
 *  2) 左侧浮动数据面板（跟随鼠标，显示当日 开/高/低/收/涨跌/量 等）
 *  3) 标的输入自动补全（代码前缀 / 中文名匹配，下拉选择）
 * 今后所有 K 线图渲染都必须使用本文件，保证体验一致。
 * ============================================================ */
(function () {
  const KLT = {};

  /* ---------------- 1. 十字光标（自绘 shapes，彻底无残影） ----------------
   * 为什么不用 Plotly 内置 spikes：
   *   spikes 是 Plotly 内部绘制的 SVG 线，pan/relayout 改变 range 后
   *   旧位置的线不会立即清除，表现为「平移后纵轴线残影」。
   *   这里改成自己用 shapes 画：每次更新都整组替换，鼠标移出时清空，
   *   因此绝对不会有残影，且线宽/颜色可以精确控制。
   */
  // 返回可合并进 layout 的坐标轴配置（不再启用 Plotly spikes）
  KLT.spikeAxis = function (theme, opts) {
    opts = opts || {};
    return {
      showspikes: false,   // 关闭内置 spikes，改由 KLT.bindCrosshair 自绘
      spikemode: 'across',
      spikesnap: 'cursor',
      spikecolor: opts.color || (theme === 'dark' ? 'rgba(235,238,245,.75)' : 'rgba(72,95,130,.75)'),
      spikethickness: opts.thickness != null ? opts.thickness : 1,
      spikedash: opts.dash || 'solid',
    };
  };
  // 可合并进 layout 的十字光标 hover 配置（保证 Plotly 触发 plotly_hover 并画出纵横贯穿线）
  KLT.hoverLayout = function (theme) {
    return {
      hovermode: 'x',
      hoverlabel: {
        bgcolor: theme === 'dark' ? 'rgba(0,0,0,0)' : 'rgba(255,255,255,0)',
        bordercolor: 'rgba(0,0,0,0)',
        font: { color: 'rgba(0,0,0,0)' },
      },
    };
  };
  // 把十字线配置应用到 layout 的指定轴（内部 spikes 已关闭，线由 bindCrosshair 绘制）
  KLT.applySpikes = function (layout, theme, axisIds, opts) {
    (axisIds || ['xaxis', 'yaxis']).forEach(id => {
      layout[id] = Object.assign(layout[id] || {}, KLT.spikeAxis(theme, opts));
    });
    return layout;
  };

  /* ---------------- 统一几何：Plotly 真实绘图区（精确对齐 K 线） ----------------
   * Plotly 的 _fullLayout._size 中 w/h 已经是「扣除边距后的绘图宽高」，
   * l/r/t/b 是绘图区相对图表容器的偏移；xaxis._offset / _length 与
   * yaxis._offset / _length 是 Plotly 内部实际使用的像素位置，直接采用即可，
   * 绝不能再叠加 margin.l / margin.r（否则十字光标整体偏移数十~数百像素）。
   */
  function dateToMs(s) {
    if (s == null) return NaN;
    if (typeof s === 'number') return s;
    let m = String(s).match(/^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2})(?::(\d{2}))?)?/);
    if (m) {
      // Plotly 日期轴统一按 UTC 解析；JS 对 'YYYY-MM-DD HH:MM' 会按本地时区解析，
      // 必须显式补 Z，否则分钟线会出现 8 小时（上百根 K 线）错位。
      return Date.parse(m[1] + 'T' + (m[2] || '00:00') + ':' + (m[3] || '00') + 'Z');
    }
    return new Date(s).getTime();
  }
  KLT.dateToMs = dateToMs;
  function axisVal(ax, v) {
    return (ax && typeof ax.d2c === 'function') ? ax.d2c(v) : dateToMs(v);
  }
  function plotGeom(el) {
    const lay = el && (el._fullLayout || el.layout);
    if (!lay || !lay._size) return null;
    const s = lay._size;
    const ax = lay.xaxis || {}, ay = lay.yaxis || {};
    const xd = ax.domain || [0, 1], yd = ay.domain || [0, 1];
    const x0 = Number.isFinite(ax._offset) ? ax._offset : (s.l + xd[0] * s.w);
    const xLen = Number.isFinite(ax._length) ? ax._length : ((xd[1] - xd[0]) * s.w);
    const y0 = Number.isFinite(ay._offset) ? ay._offset : (s.t + (1 - yd[1]) * s.h);
    const yLen = Number.isFinite(ay._length) ? ay._length : ((yd[1] - yd[0]) * s.h);
    // 纵向范围取主图 + 成交量 + 全部副图 y 轴域的并集，保证竖线贯穿所有面板
    let top = y0, bot = y0 + yLen;
    Object.keys(lay).forEach(function (k) {
      if (/^yaxis\d*$/.test(k) && lay[k] &&
          Number.isFinite(lay[k]._offset) && Number.isFinite(lay[k]._length)) {
        top = Math.min(top, lay[k]._offset);
        bot = Math.max(bot, lay[k]._offset + lay[k]._length);
      }
    });
    return { x0: x0, x1: x0 + xLen, y0: top, y1: bot, w: xLen, h: bot - top };
  }
  KLT.plotGeom = plotGeom;
  function insidePlot(el, ev) {
    if (!ev) return false;
    const g = plotGeom(el);
    if (!g) return false;
    const r = el.getBoundingClientRect();
    const x = ev.clientX - r.left, y = ev.clientY - r.top;
    return x >= g.x0 - 3 && x <= g.x1 + 3 && y >= g.y0 - 3 && y <= g.y1 + 3;
  }
  KLT.insidePlot = insidePlot;

  /* ---------------- 1b. 自绘十字光标（DOM 覆盖层，无残影、无 Plotly 冲突） ----------------
   * 为什么用 DOM 覆盖层而不是 Plotly shapes：
   *   shapes 需要 Plotly.relayout，而拖拽平移时 Plotly 内部正在做 relayout，
   *   并发调用会触发 Plotly 内部异常（_extremes undefined）且平移后易留残影。
   *   改用绝对定位的 div 覆盖在图表上：只改 left/top，永不触碰 Plotly 状态，
   *   因此既无残影、也不会与平移冲突，性能也更好（不触发重绘）。
   *
   * KLT.bindCrosshair(divId, opts)
   *  opts: {
   *    theme, thickness, color, highlightFill,
   *    getDate: (i) => dateString,     // 竖线定位用的日期
   *    getHighlight: (i) => {x0,x1}     // 高亮带边界（可选）
   *  }
   */
  KLT.bindCrosshair = function (divId, opts) {
    opts = opts || {};
    const el = document.getElementById(divId);
    if (!el) return;
    const theme = opts.theme || 'light';
    const thickness = opts.thickness != null ? opts.thickness : 0.6;
    const color = opts.color || (theme === 'dark' ? 'rgba(235,238,245,.55)' : 'rgba(72,95,130,.55)');
    const hlFill = opts.highlightFill ||
      (theme === 'dark' ? 'rgba(227,176,102,.12)' : 'rgba(37,99,235,.09)');

    if (getComputedStyle(el).position === 'static') el.style.position = 'relative';

    // 建立覆盖层：竖线 / 横线 / 高亮带
    let layer = el.querySelector('.klt-cross-layer');
    if (!layer) {
      layer = document.createElement('div');
      layer.className = 'klt-cross-layer';
      layer.style.cssText =
        'position:absolute;inset:0;pointer-events:none;z-index:20;overflow:hidden;';
      const v = document.createElement('div');
      v.className = 'klt-cross-v';
      const h = document.createElement('div');
      h.className = 'klt-cross-h';
      const band = document.createElement('div');
      band.className = 'klt-cross-band';
      layer.appendChild(band); layer.appendChild(v); layer.appendChild(h);
      el.appendChild(layer);
    }
    const vLine = layer.querySelector('.klt-cross-v');
    const hLine = layer.querySelector('.klt-cross-h');
    const band = layer.querySelector('.klt-cross-band');
    vLine.style.cssText = 'position:absolute;top:0;bottom:0;width:0;border-left:' +
      thickness + 'px solid ' + color + ';display:none;';
    hLine.style.cssText = 'position:absolute;left:0;right:0;height:0;border-top:' +
      thickness + 'px solid ' + color + ';display:none;';
    band.style.cssText = 'position:absolute;top:0;bottom:0;background:' + hlFill +
      ';display:none;';

    /* 日期 → 像素：直接用 Plotly 的 xaxis._offset / _length 与 d2c 换算 */
    function xToPx(dateStr) {
      const lay = el._fullLayout || el.layout;
      if (!lay || !lay.xaxis || !lay.xaxis.range) return null;
      const ax = lay.xaxis, g = plotGeom(el);
      if (!g) return null;
      const r0 = axisVal(ax, ax.range[0]);
      const r1 = axisVal(ax, ax.range[1]);
      if (!isFinite(r0) || !isFinite(r1) || r1 === r0) return null;
      const t = axisVal(ax, dateStr);
      if (!isFinite(t)) return null;
      const f = (t - r0) / (r1 - r0);
      if (f < -0.002 || f > 1.002) return null;   // 超出当前显示区间则不画线
      return g.x0 + Math.max(0, Math.min(1, f)) * g.w;
    }

    function clear() {
      vLine.style.display = 'none';
      hLine.style.display = 'none';
      band.style.display = 'none';
    }

    function draw(index, mouseY) {
      if (index == null || index < 0) { clear(); return; }
      const dateStr = opts.getDate ? opts.getDate(index) : null;
      if (!dateStr) { clear(); return; }
      const px = xToPx(dateStr);
      const g = plotGeom(el);
      if (px == null || !g) { clear(); return; }
      vLine.style.display = 'block';
      vLine.style.left = px + 'px';
      vLine.style.top = g.y0 + 'px';
      vLine.style.bottom = 'auto';
      vLine.style.height = g.h + 'px';
      // 高亮带（当前 K 线所在窄带）
      const hl = opts.getHighlight ? opts.getHighlight(index) : null;
      if (hl && hl.x0 != null && hl.x1 != null) {
        const a = xToPx(hl.x0), b = xToPx(hl.x1);
        if (a != null && b != null) {
          band.style.display = 'block';
          band.style.left = Math.max(g.x0, Math.min(a, b)) + 'px';
          band.style.width = Math.max(1, Math.min(g.x1, Math.max(a, b)) - Math.max(g.x0, Math.min(a, b))) + 'px';
          band.style.top = g.y0 + 'px';
          band.style.bottom = 'auto';
          band.style.height = g.h + 'px';
        }
      } else {
        band.style.display = 'none';
      }
      // 横线跟随鼠标纵向位置，且只画在真实绘图区内（不越过左右/上下留白）
      if (mouseY != null) {
        const rect = el.getBoundingClientRect();
        const top = Math.max(g.y0, Math.min(g.y1, mouseY - rect.top));
        hLine.style.display = 'block';
        hLine.style.top = top + 'px';
        hLine.style.left = g.x0 + 'px';
        hLine.style.right = 'auto';
        hLine.style.width = g.w + 'px';
      }
    }

    // 平移/缩放/双击复位时坐标轴 range 变化，旧像素位置的自绘线会滞留 → 立即清除，
    // 待鼠标再次移动按新 range 重绘，彻底消除「纵轴线残影」
    if (typeof el.on === 'function') {
      ['plotly_relayout', 'plotly_doubleclick', 'plotly_drag'].forEach(function (evName) {
        el.on(evName, function () { try { clear(); } catch (e) {} });
      });
    }
    el._kltDrawCross = draw;
    el._kltClearCross = clear;
    return { draw: draw, clear: clear };
  };

  /* ---------------- 2. 左侧浮动数据面板 ---------------- */
  /**
   * bindHoverPanel(divId, getter, opts)
   *  - divId : Plotly 图表容器 id
   *  - getter: () => ({dates, open, high, low, close, volume}) 当前图表数据
   *  - opts  : { theme:'light'|'dark', extra:(i)=>[{label,value,color}] }
   */
  KLT.bindHoverPanel = function (divId, getter, opts) {
    opts = opts || {};
    const el = document.getElementById(divId);
    if (!el || typeof el.on !== 'function') return;
    // 重复渲染同一图表时只更新数据引用，避免重复绑定事件
    if (el._kltHoverBound) { el._kltGetter = getter; el._kltOpts = opts; return; }
    el._kltHoverBound = true; el._kltGetter = getter; el._kltOpts = opts;
    if (getComputedStyle(el).position === 'static') el.style.position = 'relative';

    const dark = opts.theme === 'dark';
    const up = dark ? '#f87171' : '#d92d20';
    const down = dark ? '#4ade80' : '#039855';
    const txt = dark ? '#e6e9ef' : '#1c2736';
    const muted = dark ? '#9aa0ad' : '#6b7a90';

    let panel = el.querySelector('.klt-hover-panel');
    if (!panel) {
      panel = document.createElement('div');
      panel.className = 'klt-hover-panel';
      el.appendChild(panel);
    }
    panel.style.cssText =
      'position:absolute;left:10px;top:10px;z-index:25;pointer-events:none;display:none;' +
      'padding:7px 10px;border-radius:8px;white-space:nowrap;' +
      'font:11px/1.75 ui-monospace,SFMono-Regular,Menlo,monospace;' +
      'background:' + (dark ? 'rgba(15,18,25,.90)' : 'rgba(255,255,255,.94)') + ';' +
      'border:1px solid ' + (dark ? '#2c3648' : '#d8dfe9') + ';color:' + txt + ';' +
      'box-shadow:0 4px 16px rgba(0,0,0,' + (dark ? '.35' : '.10') + ');';

    function fmtPrice(v) { const n = Number(v); return Number.isFinite(n) ? n.toFixed(2) : '—'; }
    function fmtVol(v) {
      v = Number(v) || 0;
      if (v >= 1e8) return (v / 1e8).toFixed(2) + ' 亿';
      if (v >= 1e4) return (v / 1e4).toFixed(1) + ' 万';
      return String(Math.round(v));
    }
    function fmtAmount(v) {
      if (v == null) return '—';
      v = Number(v) || 0;
      if (v >= 1e8) return (v / 1e8).toFixed(2) + ' 亿';
      if (v >= 1e4) return (v / 1e4).toFixed(1) + ' 万';
      return String(Math.round(v));
    }
    function row(label, val, color) {
      return '<div>' + label + ' <b style="color:' + (color || txt) + '">' + val + '</b></div>';
    }

    function hidePanel() { panel.style.display = 'none'; }
    function clearCross() {
      if (typeof el._kltClearCross === 'function') { try { el._kltClearCross(); } catch (e) {} }
    }
    el.on('plotly_hover', function (ev) {
      // 鼠标进入右侧/底部留白（Plotly 仍会对边缘 K 线发 hover）时隐藏十字与面板，
      // 避免「鼠标已经超出走势图范围、十字光标却还在最右侧」的错位感。
      if (!insidePlot(el, ev && ev.event)) { hidePanel(); clearCross(); return; }
      const pt = ev.points && ev.points[0];
      if (!pt) return;
      const k = el._kltGetter();
      const o2 = el._kltOpts || {};
      if (!k || !k.dates || !k.dates.length) return;
      let i = (pt.pointIndex != null && pt.pointIndex >= 0 && pt.pointIndex < k.dates.length)
        ? pt.pointIndex : k.dates.indexOf(pt.x);
      if (i < 0) return;
      const o = k.open[i], h = k.high[i], l = k.low[i], c = k.close[i];
      const prev = i > 0 ? k.close[i - 1] : o;
      const pct = prev ? (c - prev) / prev * 100 : 0;
      const pc = pct >= 0 ? up : down;
      let html = '<div style="color:' + muted + ';font-weight:700">' + k.dates[i] + '</div>' +
        row('开', fmtPrice(o)) + row('高', fmtPrice(h)) + row('低', fmtPrice(l)) + row('收', fmtPrice(c)) +
        row('涨跌', (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%', pc);
      if (k.volume) html += row('量', fmtVol(k.volume[i]));
      if (k.amount && k.amount[i] != null) html += row('额', fmtAmount(k.amount[i]));
      if (k.turn && k.turn[i]) html += row('换手', Number(k.turn[i]).toFixed(2) + '%');
      if (typeof o2.extra === 'function') {
        const ex = o2.extra(i) || [];
        ex.forEach(r => { html += row(r.label, r.value, r.color); });
      }
      // 回调当前索引：用于高亮当前那根 K 线（方案15 精准定位）
      if (typeof o2.onIndex === 'function') {
        try { o2.onIndex(i); } catch (e) { /* 忽略高亮失败 */ }
      }
      // 自绘十字光标：与浮动面板同步，无残影（DOM 覆盖层，不触碰 Plotly 状态）
      if (typeof el._kltDrawCross === 'function') {
        const my = (ev.event && typeof ev.event.clientY === 'number') ? ev.event.clientY : null;
        try { el._kltDrawCross(i, my); } catch (e) { /* 忽略绘制失败 */ }
      }
      panel.innerHTML = html;
      panel.style.display = 'block';
      if (ev.event) {
        const rect = el.getBoundingClientRect();
        let y = ev.event.clientY - rect.top - 12;
        y = Math.max(4, Math.min(y, rect.height - panel.offsetHeight - 4));
        panel.style.top = y + 'px';
      }
    });
    // Plotly 在移动鼠标时会交替发出 hover/unhover；只要光标仍在图内就不隐藏面板，
    // 仅当鼠标真正离开图表时隐藏，避免面板闪烁/消失。
    el.on('plotly_unhover', function (ev) {
      if (ev && ev.event && !insidePlot(el, ev.event)) {
        hidePanel(); clearCross();
      }
    });
    el.addEventListener('mouseleave', function () {
      hidePanel(); clearCross();
    });
    // 偶发 Plotly 只画 spikes 不发 plotly_hover（尤其单次跳入图表时）；
    // 用原生 mousemove 兜底推算最近 bar，保证浮动面板始终跟随光标。
    function guessIndex(ev) {
      const k = el._kltGetter();
      if (!k || !k.dates || !k.dates.length) return -1;
      const dates = k.dates, N = dates.length;
      const lay = el._fullLayout || el.layout;
      let lo = 0, hi = N - 1;
      const ax = lay && lay.xaxis, rg = ax && ax.range;
      if (rg && rg.length === 2) {
        const a = axisVal(ax, rg[0]), b = axisVal(ax, rg[1]);
        lo = Math.max(0, dates.findIndex(d => axisVal(ax, d) >= a));
        const end = dates.findIndex(d => axisVal(ax, d) > b);
        hi = end < 0 ? N - 1 : Math.max(lo, end - 1);
      }
      // 优先用 Plotly 的真实绘图区与轴换算：把鼠标 X 像素精确映射到日期轴，
      // 再在日期序列里找最近的一根 K 线（与 Plotly 画的柱子中心一致）。
      try {
        const g = plotGeom(el), ax = el._fullLayout && el._fullLayout.xaxis;
        if (g && ax && ax.range) {
          const r = el.getBoundingClientRect();
          const f = (ev.clientX - r.left - g.x0) / Math.max(1, g.w);
          if (f < -0.002 || f > 1.002) return -1;
          const r0 = axisVal(ax, ax.range[0]), r1 = axisVal(ax, ax.range[1]);
          const t = r0 + (r1 - r0) * Math.max(0, Math.min(1, f));
          let best = -1, bestDiff = Infinity;
          for (let i = lo; i <= hi; i++) {
            const dt = axisVal(ax, dates[i]);
            const diff = Math.abs(dt - t);
            if (diff < bestDiff) { bestDiff = diff; best = i; }
          }
          if (best >= 0) return best;
        }
      } catch (e) { /* 落到下面的像素等分兜底 */ }
      const g = plotGeom(el);
      const dr = el.getBoundingClientRect();
      const f = g ? (ev.clientX - dr.left - g.x0) / Math.max(1, g.w) : 0;
      if (f < 0 || f > 1) return -1;
      return Math.min(hi, lo + Math.round(f * (hi - lo)));
    }
    el.addEventListener('mousemove', function (ev) {
      if (!insidePlot(el, ev) || panel.style.display === 'block') return;
      const i = guessIndex(ev);
      if (i < 0) return;
      const k = el._kltGetter();
      el.emit('plotly_hover', { points: [{ pointIndex: i, x: k.dates[i] }], event: ev });
    });
  };

  /* ---------------- 3. 标的输入自动补全 ---------------- */
  let _instCache = null, _instPromise = null;
  KLT.loadInstruments = function () {
    if (_instCache) return Promise.resolve(_instCache);
    if (!_instPromise) {
      _instPromise = fetch('/api/instruments').then(r => r.json()).then(d => {
        _instCache = (d.instruments || []).map(i => ({ symbol: i.symbol, name: i.name || '' }));
        return _instCache;
      }).catch(() => { _instPromise = null; return []; });
    }
    return _instPromise;
  };

  // 把用户输入的代码或中文名解析为 6 位代码（精确匹配优先，其次唯一前缀/包含匹配）
  KLT.resolveSymbol = function (text) {
    const q = String(text || '').trim();
    if (!q) return Promise.resolve(null);
    return KLT.loadInstruments().then(list => {
      if (/^\d{6}$/.test(q)) return list.some(i => i.symbol === q) ? q : null;
      const exact = list.find(i => i.name === q);
      if (exact) return exact.symbol;
      const hit = list.filter(i => i.name && i.name.includes(q));
      return hit.length === 1 ? hit[0].symbol : (hit[0] ? hit[0].symbol : null);
    });
  };

  // 注入一次下拉样式
  let _styleDone = false;
  function ensureStyle() {
    if (_styleDone) return; _styleDone = true;
    const st = document.createElement('style');
    st.textContent =
      '.klt-sug{position:fixed;z-index:9999;min-width:220px;max-width:320px;max-height:260px;overflow:auto;' +
      'border-radius:9px;box-shadow:0 10px 30px rgba(0,0,0,.18);padding:4px;display:none}' +
      '.klt-sug.light{background:#fff;border:1px solid #d8dfe9}' +
      '.klt-sug.dark{background:#171c26;border:1px solid #2c3648}' +
      '.klt-sug .it{display:flex;gap:8px;align-items:baseline;padding:6px 9px;border-radius:6px;cursor:pointer;font-size:12px}' +
      '.klt-sug.light .it:hover,.klt-sug.light .it.sel{background:#e8f0fe}' +
      '.klt-sug.dark .it:hover,.klt-sug.dark .it.sel{background:#232d40}' +
      '.klt-sug .code{font:600 12px ui-monospace,Menlo,monospace}' +
      '.klt-sug.light .code{color:#2563eb}.klt-sug.dark .code{color:#7dd3fc}' +
      '.klt-sug .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}' +
      '.klt-sug.light .nm{color:#1c2736}.klt-sug.dark .nm{color:#e6e9ef}' +
      '.klt-sug .empty{padding:8px 10px;font-size:11px;color:#9aa0ad}' +
      // Plotly 的 candlestick 会画深灰原生 hoverlabel（无视 hoverlabel.bgcolor），
      // 与十字光标 + 左侧浮动数据面板重叠；用 opacity 隐藏（visibility:hidden 会破坏 hover 事件）。
      '.js-plotly-plot .hoverlayer .hovertext{opacity:0!important}';
    document.head.appendChild(st);
  }
  ensureStyle();

  /**
   * attachSuggest(input, opts)
   *  - opts.multi : 多代码模式（textarea，逗号/空格分隔），补全当前 token
   *  - opts.theme : 'light' | 'dark'（默认 light）
   *  - opts.onPick(symbol, name)
   */
  KLT.attachSuggest = function (input, opts) {
    if (!input || input._kltSug) return;
    opts = opts || {};
    input._kltSug = true;
    ensureStyle();
    input.setAttribute('autocomplete', 'off');

    const box = document.createElement('div');
    box.className = 'klt-sug ' + (opts.theme === 'dark' ? 'dark' : 'light');
    document.body.appendChild(box);
    let items = [], sel = -1;

    function curToken() {
      if (!opts.multi) return { q: input.value.trim(), start: 0 };
      const pos = input.selectionStart || input.value.length;
      const before = input.value.slice(0, pos);
      const m = before.match(/[^,，\s]*$/);
      return { q: m ? m[0] : '', start: pos - (m ? m[0].length : 0) };
    }
    function hide() { box.style.display = 'none'; items = []; sel = -1; }
    function place() {
      const r = input.getBoundingClientRect();
      box.style.left = r.left + 'px';
      box.style.top = (r.bottom + 4) + 'px';
      box.style.width = Math.max(r.width, 230) + 'px';
    }
    function render() {
      if (!items.length) {
        box.innerHTML = '<div class="empty">无匹配标的</div>';
      } else {
        box.innerHTML = items.map((it, i) =>
          '<div class="it' + (i === sel ? ' sel' : '') + '" data-i="' + i + '">' +
          '<span class="code">' + it.symbol + '</span><span class="nm">' + it.name + '</span></div>').join('');
        box.querySelectorAll('.it').forEach(el => {
          el.onmousedown = e => { e.preventDefault(); pick(Number(el.dataset.i)); };
          el.onmousemove = () => { sel = Number(el.dataset.i); refreshSel(); };
        });
      }
      place();
      box.style.display = 'block';
    }
    function refreshSel() {
      box.querySelectorAll('.it').forEach((el, i) => el.classList.toggle('sel', i === sel));
    }
    function pick(i) {
      const it = items[i]; if (!it) return;
      if (opts.multi) {
        const t = curToken();
        input.value = input.value.slice(0, t.start) + it.symbol + input.value.slice(input.selectionStart);
        const np = t.start + it.symbol.length;
        input.setSelectionRange(np, np);
      } else {
        input.value = it.symbol;
      }
      hide();
      if (typeof opts.onPick === 'function') opts.onPick(it.symbol, it.name);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    function search() {
      const q = curToken().q;
      if (!q || q.length < 1) { hide(); return; }
      KLT.loadInstruments().then(list => {
        const qq = q.toLowerCase();
        const byCode = /^\d/.test(q);
        items = list.filter(it => byCode
          ? it.symbol.startsWith(qq)
          : (it.name && it.name.toLowerCase().includes(qq))).slice(0, 8);
        // 代码模式顺带匹配名称
        if (byCode) {
          const extra = list.filter(it => !it.symbol.startsWith(qq) && it.name && it.name.includes(q)).slice(0, 8 - items.length);
          items = items.concat(extra);
        }
        sel = items.length ? 0 : -1;
        render();
      });
    }
    let deb = null;
    input.addEventListener('input', () => { clearTimeout(deb); deb = setTimeout(search, 160); });
    input.addEventListener('focus', () => { if (input.value.trim()) search(); });
    input.addEventListener('blur', () => setTimeout(hide, 160));
    input.addEventListener('keydown', e => {
      if (box.style.display !== 'block') return;
      if (e.key === 'ArrowDown') { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); refreshSel(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); sel = Math.max(sel - 1, 0); refreshSel(); }
      else if (e.key === 'Enter' && sel >= 0) { e.preventDefault(); e.stopPropagation(); pick(sel); }
      else if (e.key === 'Escape') hide();
    }, true);
    window.addEventListener('scroll', () => { if (box.style.display === 'block') place(); }, true);
    window.addEventListener('resize', hide);
  };

  // 北京时间交易时段（周一~周五 09:25-11:35 / 12:55-15:05）
  KLT.isTradingNow = function () {
    const t = new Date();
    const bj = new Date(t.getTime() + (t.getTimezoneOffset() + 480) * 60000);
    const day = bj.getDay(), m = bj.getHours() * 60 + bj.getMinutes();
    if (day === 0 || day === 6) return false;
    return (9 * 60 + 25 <= m && m <= 11 * 60 + 35) || (12 * 60 + 55 <= m && m <= 15 * 60 + 5);
  };

  window.KlineTools = KLT;
})();
