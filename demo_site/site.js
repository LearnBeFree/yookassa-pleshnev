(function () {
  'use strict';

  var API_FALLBACK = '';
  var apiBase = API_FALLBACK;

  var scriptTag = document.querySelector('script[data-api-base]');
  if (scriptTag && scriptTag.dataset.apiBase) {
    apiBase = scriptTag.dataset.apiBase.replace(/\/+$/, '');
  }

  /* ---------- helpers ---------- */

  var priceFormatter = new Intl.NumberFormat('ru-RU');
  var wholeFormatter = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 });

  var UNIT_LABEL = { pi: 'шт', sq: 'м²', cu: 'м³' };

  /* ---------- tenants ---------- */

  var tenants = [];
  var tenantsById = {};
  var activeTenantId = null;

  function unitLabel(unit) {
    return UNIT_LABEL[unit] || 'шт';
  }

  function formatPrice(value, unit) {
    var num = Number(value);
    if (!isFinite(num)) return '';
    return 'от ' + priceFormatter.format(num) + ' ₽/' + unitLabel(unit);
  }

  function formatLengths(lengthsMm) {
    if (!Array.isArray(lengthsMm) || lengthsMm.length === 0) return '';
    var meters = [];
    for (var i = 0; i < lengthsMm.length; i++) {
      var m = Number(lengthsMm[i]) / 1000;
      if (isFinite(m) && meters.indexOf(m) === -1) meters.push(m);
    }
    meters.sort(function (a, b) { return a - b; });
    if (meters.length === 0) return '';
    return 'длины ' + meters.join('/') + ' м';
  }

  function svgEl(name, attrs) {
    var el = document.createElementNS('http://www.w3.org/2000/svg', name);
    if (attrs) {
      for (var key in attrs) {
        if (Object.prototype.hasOwnProperty.call(attrs, key)) {
          el.setAttribute(key, String(attrs[key]));
        }
      }
    }
    return el;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  /* ---------- card artwork (no innerHTML, DOM/SVG API only) ---------- */

  var WOOD_PALETTE = [
    { top: '#A7CE9F', bottom: '#51934C' },
    { top: '#C9E0C2', bottom: '#7CB273' },
    { top: '#DCEBD7', bottom: '#8FBE86' }
  ];

  /* Карминовая палитра для «ГранитПро»: фото плитки пока нет, но
   * плейсхолдеры должны попадать в тему магазина, а не спорить с ней. */
  var TILE_PALETTE = [
    { top: '#F3C7C7', bottom: '#C62828' },
    { top: '#FCEEEE', bottom: '#E53935' },
    { top: '#F7DADA', bottom: '#8E1B1B' }
  ];

  function isTilesTenant() {
    return activeTenantId === 'tiles';
  }

  function lumberArt(index) {
    var palette = isTilesTenant() ? TILE_PALETTE : WOOD_PALETTE;
    var stroke = isTilesTenant() ? '#C62828' : '#51934C';
    var tone = palette[index % palette.length];
    var svg = svgEl('svg', { viewBox: '0 0 200 96', role: 'presentation', focusable: 'false' });
    var rows = 3;
    for (var r = 0; r < rows; r++) {
      var y = 16 + r * 24;
      var x = 16 + r * 10;
      var w = 168 - r * 20;
      var fill = r % 2 === 0 ? tone.top : tone.bottom;
      svg.appendChild(svgEl('rect', {
        x: x, y: y, width: w, height: 18, rx: 6, fill: fill
      }));
      svg.appendChild(svgEl('path', {
        d: 'M' + (x + 10) + ' ' + (y + 9) + 'h' + (w - 20),
        stroke: stroke, 'stroke-opacity': '0.45', 'stroke-width': '1.4',
        'stroke-linecap': 'round', fill: 'none'
      }));
    }
    return svg;
  }

  function serviceArt(index) {
    var tones = isTilesTenant()
      ? ['#C62828', '#E53935', '#8E1B1B', '#D98888']
      : ['#51934C', '#7CB273', '#3F7739', '#8FBE86'];
    var color = tones[index % tones.length];
    var svg = svgEl('svg', { viewBox: '0 0 200 96', role: 'presentation', focusable: 'false' });
    // handle
    svg.appendChild(svgEl('rect', {
      x: 92, y: 14, width: 16, height: 40, rx: 6, fill: '#0B0B0B', 'fill-opacity': '0.16'
    }));
    // roller / brush head
    svg.appendChild(svgEl('rect', {
      x: 62, y: 52, width: 76, height: 24, rx: 10, fill: color
    }));
    // paint streaks
    for (var i = 0; i < 3; i++) {
      svg.appendChild(svgEl('path', {
        d: 'M' + (72 + i * 18) + ' 60v8',
        stroke: '#FFFFFF', 'stroke-opacity': '0.5', 'stroke-width': '2',
        'stroke-linecap': 'round', fill: 'none'
      }));
    }
    return svg;
  }

  function pieceArt() {
    var svg = svgEl('svg', { viewBox: '0 0 200 96', role: 'presentation', focusable: 'false' });
    var bodyFill = isTilesTenant() ? '#E53935' : '#7CB273';
    var lidFill = isTilesTenant() ? '#C62828' : '#51934C';
    var tapeFill = isTilesTenant() ? '#FCEEEE' : '#F1F7F0';
    // box body
    svg.appendChild(svgEl('rect', {
      x: 56, y: 34, width: 88, height: 44, rx: 8, fill: bodyFill
    }));
    // box lid
    svg.appendChild(svgEl('rect', {
      x: 48, y: 24, width: 104, height: 18, rx: 6, fill: lidFill
    }));
    // tape
    svg.appendChild(svgEl('rect', {
      x: 92, y: 24, width: 16, height: 54, fill: tapeFill, 'fill-opacity': '0.65'
    }));
    return svg;
  }

  /* ---------- catalog photos ---------- */

  /* Фото каталога по SKU. Файлы лежат в `demo_site/images/` и раздаются
   * маршрутом `/demo/images/<имя>`. Если файла нет — `onerror` вернёт
   * SVG-плейсхолдер, вид карточки не ломается. */
  var LUMBER_IMAGES = {
    'DECK-45-140': '01-lumber-deck.jpg',
    'PLANED-20-90': '02-lumber-planed.jpg',
    'BEAM-100-100': '03-lumber-beam.jpg',
    'SCREW-5-50-100': '04-lumber-screws.jpg',
    'PAINT': '05-lumber-paint.jpg',
    'ANTISEPTIC': '06-lumber-antiseptic.jpg',
    'BRUSHING': '07-lumber-brushed.jpg',
    'THERMO': '08-lumber-thermo.jpg'
  };

  /* Маппинг для «ГранитПро» заведён заранее: файлов ещё нет, поэтому карточки
   * плитки рисуются SVG. Когда фото появятся — достаточно снять гейт в
   * `imageFor`. */
  var TILE_IMAGES = {
    'TILE-600-600': '09-tiles-matte-600.jpg',
    'TILE-600-1200': '10-tiles-rect-1200.jpg',
    'TILE-CUT': '11-tiles-miter-45.jpg',
    'TILE-LAYOUT': '12-tiles-layout.jpg',
    'GLUE-25': '13-tiles-glue.jpg',
    'GROUT-2': '14-tiles-grout.jpg',
    'LEVEL-100': '15-tiles-level.jpg'
  };

  function imageFor(tenantId, sku) {
    if (tenantId === 'tiles') {
      /* Фото ГранитПро пока нет — карточки остаются SVG. TILE_IMAGES
       * держим готовым маппингом для будущих файлов. */
      return null;
    }
    var file = LUMBER_IMAGES[sku];
    if (!file) return null;
    return '/demo/images/' + file;
  }

  function cardArtWithImage(art, imageUrl, alt) {
    var box = el('div', 'card-art');
    if (!imageUrl) {
      box.appendChild(art);
      return box;
    }
    var img = document.createElement('img');
    img.className = 'card-photo';
    img.loading = 'lazy';
    img.decoding = 'async';
    img.src = imageUrl;
    img.alt = alt || '';
    img.addEventListener('error', function () {
      box.textContent = '';
      box.appendChild(art);
    });
    box.appendChild(img);
    return box;
  }

  /* ---------- card builders ---------- */

  function makeCard(spec) {
    var card = el('article', 'card');

    card.appendChild(cardArtWithImage(spec.art, spec.imageUrl, spec.imageAlt));

    card.appendChild(el('h3', 'card-title', spec.title));

    if (spec.specs.length) {
      var specs = el('div', 'card-specs');
      for (var i = 0; i < spec.specs.length; i++) {
        specs.appendChild(el('span', '', spec.specs[i]));
      }
      card.appendChild(specs);
    }

    if (spec.tags.length) {
      var tags = el('div', 'card-tags');
      for (var t = 0; t < spec.tags.length; t++) {
        tags.appendChild(el('span', 'tag', spec.tags[t]));
      }
      card.appendChild(tags);
    }

    if (spec.stock !== null) {
      card.appendChild(el('p', 'stock', 'в наличии: ' + priceFormatter.format(spec.stock) + ' шт'));
    }

    var foot = el('div', 'card-foot');
    var price = el('div', 'price');
    price.appendChild(document.createTextNode(spec.price));
    foot.appendChild(price);

    var btn = el('button', 'btn btn-primary btn-sm', 'Рассчитать в чате');
    btn.type = 'button';
    btn.addEventListener('click', function () {
      openWidget(spec.prefill);
    });
    foot.appendChild(btn);
    card.appendChild(foot);

    return card;
  }

  function lumberCard(item, index) {
    var specs = [];
    if (item.thickness_mm && item.width_mm) {
      var dims = item.thickness_mm + '×' + item.width_mm + ' мм';
      var lengths = formatLengths(item.lengths_mm);
      specs.push(lengths ? dims + ' · ' + lengths : dims);
    }
    var tags = [];
    if (item.grade) tags.push('Сорт ' + item.grade);
    if (item.moisture) tags.push('Влажность: ' + item.moisture);

    var stock = (item.stock_pieces === undefined || item.stock_pieces === null)
      ? null
      : Number(item.stock_pieces);

    return makeCard({
      art: lumberArt(index),
      imageUrl: imageFor(activeTenantId, item.sku),
      imageAlt: item.name || 'Пиломатериал',
      title: item.name || 'Пиломатериал',
      specs: specs,
      tags: tags,
      stock: stock,
      price: formatPrice(item.price_rub, item.price_unit),
      prefill: 'Посчитайте: ' + (item.name || 'позицию') + ' — сколько нужно и стоимость'
    });
  }

  function serviceCard(item, index) {
    return makeCard({
      art: serviceArt(index),
      imageUrl: imageFor(activeTenantId, item.sku),
      imageAlt: item.name || 'Услуга',
      title: item.name || 'Услуга',
      specs: [],
      tags: [],
      stock: null,
      price: formatPrice(item.price_rub, item.price_unit),
      prefill: 'Посчитайте: ' + (item.name || 'услугу') + ' — сколько нужно и стоимость'
    });
  }

  function pieceCard(item) {
    return makeCard({
      art: pieceArt(),
      imageUrl: imageFor(activeTenantId, item.sku),
      imageAlt: item.name || 'Товар',
      title: item.name || 'Товар',
      specs: [],
      tags: [],
      stock: null,
      price: formatPrice(item.price_rub, 'pi'),
      prefill: 'Посчитайте: ' + (item.name || 'товар') + ' — сколько нужно и стоимость'
    });
  }

  /* ---------- skeleton / status ---------- */

  function renderSkeletons(count) {
    var grid = document.getElementById('catalog-grid');
    if (!grid) return;
    grid.textContent = '';
    for (var i = 0; i < count; i++) {
      var card = el('div', 'skeleton-card');
      card.appendChild(el('div', 'sk sk-art'));
      card.appendChild(el('div', 'sk sk-line'));
      card.appendChild(el('div', 'sk sk-line w60'));
      card.appendChild(el('div', 'sk sk-line w40'));
      grid.appendChild(card);
    }
  }

  function setStatus(text, isError) {
    var status = document.getElementById('catalog-status');
    if (!status) return;
    status.textContent = text || '';
    status.className = 'catalog-status' + (isError ? ' error' : '');
  }

  /* ---------- tenants ---------- */

  function activeTenant() {
    return tenantsById[activeTenantId] || tenants[0] || null;
  }

  function depositPercentLabel(tenant) {
    var percent = tenant && tenant.deposit_percent != null
      ? Number(tenant.deposit_percent) * 100
      : 20;
    if (!isFinite(percent) || percent <= 0) percent = 20;
    var rounded = Math.round(percent * 10) / 10;
    return String(rounded).replace('.', ',');
  }

  function depositTerms(tenant) {
    var min = tenant && tenant.deposit_min_rub != null
      ? Number(tenant.deposit_min_rub)
      : 3000;
    if (!isFinite(min) || min < 0) min = 3000;
    return 'Депозит ' + depositPercentLabel(tenant) + '% (мин. ' +
      wholeFormatter.format(min) +
      ' ₽), остаток — при подтверждении заказа';
  }

  function renderTenantSwitch() {
    var box = document.getElementById('stand-tenant-switch');
    if (!box) return;
    box.textContent = '';
    tenants.forEach(function (tenant) {
      var active = tenant.tenant_id === activeTenantId;
      var btn = el(
        'button',
        'tenant-pill' + (active ? ' is-active' : ''),
        String(tenant.brand_name || tenant.display_name || tenant.tenant_id)
      );
      btn.type = 'button';
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      btn.dataset.tenant = tenant.tenant_id;
      btn.addEventListener('click', function () {
        setActiveTenant(this.dataset.tenant, { notifyWidget: true });
      });
      box.appendChild(btn);
    });
  }

  function applyBranding() {
    var tenant = activeTenant();
    if (!tenant) return;
    var name = String(tenant.display_name || tenant.brand_name || '');
    var tagline = String(tenant.tagline || '');
    var brand = document.getElementById('site-brand-name');
    var footer = document.getElementById('site-brand-footer');
    var headline = document.getElementById('site-headline');
    var sub = document.getElementById('site-tagline');
    if (brand && name) brand.textContent = name;
    if (footer && name) footer.textContent = name;
    if (headline && name) headline.textContent = name;
    if (sub && tagline) sub.textContent = tagline;
    document.title = 'Овернайт · ' + (name || 'Магазин') + (tagline ? ' — ' + tagline : '');

    /* Тема магазина: `tiles` переопределяет CSS-переменные на карминовые. */
    if (document.documentElement.dataset) {
      document.documentElement.dataset.tenant = tenant.tenant_id || 'lumber';
    }

    /* Маркетинговые секции про цех и сырьё относятся к пиломатериалам:
     * для другого домена не показываем неправду про производство. */
    var isLumber = tenant.tenant_id === 'lumber';
    var sections = document.querySelectorAll('[data-domain-section]');
    for (var i = 0; i < sections.length; i++) {
      sections[i].style.display = isLumber ? '' : 'none';
    }
  }

  function demoChips(tenant) {
    var zoneChip = null;
    var zones = Array.isArray(tenant.delivery_zones) ? tenant.delivery_zones : [];
    for (var i = 0; i < zones.length; i++) {
      if (zones[i] && zones[i].zone_id && zones[i].zone_id !== 'pickup') {
        zoneChip = 'Доставьте в ' + String(zones[i].name || zones[i].zone_id);
        break;
      }
    }
    if (tenant.tenant_id === 'tiles') {
      var tileChips = [
        'Рассчитайте керамогранит 60×60 см (TILE-600-600) на пол 4×3 м, шов 2 мм, запас 10%',
        'Нужна резка и раскладка керамогранита',
        'Хочу оплатить депозитом 20%'
      ];
      if (zoneChip) tileChips.push(zoneChip);
      return tileChips;
    }
    var lumberChips = [
      'Посчитайте террасу 4×3 м из доски 45×140 мм (DECK-45-140) с покраской',
      'Сколько стоит покраска?',
      'Хочу оплатить депозитом 20%'
    ];
    if (zoneChip) lumberChips.push(zoneChip);
    return lumberChips;
  }

  function renderScenario() {
    var tenant = activeTenant();
    if (!tenant) return;

    var chipsBox = document.getElementById('demo-chips');
    if (chipsBox) {
      chipsBox.textContent = '';
      demoChips(tenant).forEach(function (text) {
        var chip = el('button', 'demo-chip', text);
        chip.type = 'button';
        chip.addEventListener('click', function () {
          openWidget(text);
        });
        chipsBox.appendChild(chip);
      });
    }

    var payBox = document.getElementById('site-pay-modes');
    if (payBox) {
      payBox.textContent = '';
      payBox.appendChild(el('span', 'pay-mode', 'Оплата полностью'));
      payBox.appendChild(
        el(
          'span',
          'pay-mode',
          'Депозит ' + depositPercentLabel(tenant) + '% (мин. ' +
            wholeFormatter.format(Number(tenant.deposit_min_rub) || 3000) +
            ' ₽)'
        )
      );
      payBox.appendChild(el('p', 'pay-note', depositTerms(tenant)));
    }

    var zoneBox = document.getElementById('site-zones');
    if (zoneBox) {
      zoneBox.textContent = '';
      var zones = Array.isArray(tenant.delivery_zones) ? tenant.delivery_zones : [];
      zones.forEach(function (zone) {
        var estimate = Number(zone.estimate_rub);
        var price = isFinite(estimate) && estimate > 0
          ? ' · ' + wholeFormatter.format(estimate) + ' ₽'
          : ' · бесплатно';
        zoneBox.appendChild(
          el('li', 'zone-item', String(zone.name || zone.zone_id || '') + price)
        );
      });
      if (!zones.length) {
        zoneBox.appendChild(el('li', 'zone-item', 'Зоны уточняются у менеджера'));
      }
    }
  }

  function setActiveTenant(id, opts) {
    if (!tenantsById[id]) return;
    var options = opts || {};
    if (id === activeTenantId && !options.force) return;
    activeTenantId = id;
    renderTenantSwitch();
    applyBranding();
    renderScenario();
    loadCatalog(id);
    if (
      options.notifyWidget !== false &&
      window.LumberWidget &&
      typeof window.LumberWidget.setTenant === 'function'
    ) {
      window.LumberWidget.setTenant(id);
    }
  }

  function loadTenants() {
    return fetch(apiBase + '/api/tenants', {
      headers: { Accept: 'application/json' }
    })
      .then(function (response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      })
      .then(function (data) {
        if (!data || !Array.isArray(data.tenants) || !data.tenants.length) {
          throw new Error('empty tenants');
        }
        tenants = data.tenants;
        tenantsById = {};
        tenants.forEach(function (tenant) {
          tenantsById[tenant.tenant_id] = tenant;
        });
        var defaultId = tenantsById[data.default_tenant_id]
          ? data.default_tenant_id
          : tenants[0].tenant_id;
        activeTenantId = defaultId;
        setActiveTenant(defaultId, { force: true, notifyWidget: false });
      })
      .catch(function () {
        /* API недоступен — витрина остаётся в статическом брендинге. */
        loadCatalog();
      });
  }

  /* ---------- catalog load ---------- */

  function renderCatalog(data) {
    var grid = document.getElementById('catalog-grid');
    if (!grid) return;
    grid.textContent = '';

    var index = 0;
    var lumber = Array.isArray(data.lumber) ? data.lumber : [];
    var services = Array.isArray(data.services) ? data.services : [];
    var pieces = Array.isArray(data.piece_goods) ? data.piece_goods : [];

    for (var i = 0; i < lumber.length; i++) {
      grid.appendChild(lumberCard(lumber[i], index++));
    }
    for (var s = 0; s < services.length; s++) {
      grid.appendChild(serviceCard(services[s], index++));
    }
    for (var p = 0; p < pieces.length; p++) {
      grid.appendChild(pieceCard(pieces[p]));
    }

    grid.setAttribute('aria-busy', 'false');
    if (!grid.children.length) {
      setStatus('Каталог пуст.', false);
    } else {
      setStatus('', false);
    }
  }

  function loadCatalog(tenantId) {
    renderSkeletons(6);
    setStatus('Загружаем каталог…', false);

    var url = apiBase + '/api/catalog';
    if (tenantId) {
      url += '?tenant=' + encodeURIComponent(tenantId);
    }

    fetch(url, { headers: { Accept: 'application/json' } })
      .then(function (response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      })
      .then(function (data) {
        renderCatalog(data || {});
      })
      .catch(function () {
        var grid = document.getElementById('catalog-grid');
        if (grid) {
          grid.textContent = '';
          grid.setAttribute('aria-busy', 'false');
        }
        setStatus('Каталог временно недоступен', true);
      });
  }

  /* ---------- widget bridge ---------- */

  var toastTimer = null;

  function showToast(message) {
    var toast = document.querySelector('.toast');
    if (!toast) {
      toast = el('div', 'toast');
      toast.setAttribute('role', 'status');
      document.body.appendChild(toast);
    }
    toast.textContent = message;
    // force reflow so re-show animates
    void toast.offsetWidth;
    toast.classList.add('show');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toast.classList.remove('show');
    }, 2600);
  }

  function callWidgetOpen(prefill) {
    try {
      if (
        activeTenantId &&
        typeof window.LumberWidget.setTenant === 'function'
      ) {
        window.LumberWidget.setTenant(activeTenantId);
      }
      if (prefill) {
        window.LumberWidget.open(prefill);
      } else {
        window.LumberWidget.open();
      }
      return true;
    } catch (err) {
      return false;
    }
  }

  function openWidget(prefill) {
    if (window.LumberWidget && typeof window.LumberWidget.open === 'function') {
      callWidgetOpen(prefill);
      return;
    }

    // widget script may still be loading — poll for up to 3s
    var deadline = Date.now() + 3000;
    var timer = setInterval(function () {
      if (window.LumberWidget && typeof window.LumberWidget.open === 'function') {
        clearInterval(timer);
        callWidgetOpen(prefill);
        return;
      }
      if (Date.now() >= deadline) {
        clearInterval(timer);
        showToast('Консультант загружается…');
      }
    }, 100);
  }

  /* ---------- wiring ---------- */

  function wireWidgetButtons() {
    var buttons = document.querySelectorAll('[data-widget-open]');
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener('click', function () {
        openWidget();
      });
    }
    /* Виджет сам сменил магазин — синхронизируем брендинг и каталог витрины. */
    window.addEventListener('lumber-tenant-change', function (event) {
      var id = event && event.detail ? event.detail.tenant : null;
      if (id) {
        setActiveTenant(id, { notifyWidget: false });
      }
    });
  }

  function setFooterYear() {
    var node = document.getElementById('footer-year');
    if (node) node.textContent = String(new Date().getFullYear());
  }

  /* ---------- часы МСК и график отдела продаж ---------- */

  var MSK_TIME = new Intl.DateTimeFormat('ru-RU', {
    timeZone: 'Europe/Moscow',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23'
  });
  var MSK_WEEKDAY = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Europe/Moscow',
    weekday: 'short'
  });
  var WORKDAYS = { Mon: true, Tue: true, Wed: true, Thu: true, Fri: true };

  function moscowNow() {
    var now = new Date();
    var text = MSK_TIME.format(now);
    var parts = text.split(':');
    var hour = Number(parts[0]);
    var minute = Number(parts[1]);
    var weekday = MSK_WEEKDAY.format(now);
    return {
      label: text,
      open: WORKDAYS[weekday] === true && hour >= 10 && (hour < 18),
      day: weekday
    };
  }

  function updateSalesHours() {
    var clock = document.getElementById('stand-clock');
    var text = document.getElementById('stand-hours-text');
    var badge = document.getElementById('badge-night');
    if (!clock || !text) return;
    var info = moscowNow();
    clock.textContent = info.label + ' МСК';
    if (info.open) {
      text.textContent =
        'Отдел продаж на связи — ИИ-продавец отвечает сразу';
    } else {
      text.textContent =
        'Отдел продаж сейчас не работает (пн–пт 10:00–18:00 МСК). ' +
        'Отвечает ИИ-продавец Овернайт: посчитает, оформит заказ и примет оплату';
    }
    if (badge) {
      badge.dataset.state = info.open ? 'open' : 'closed';
    }
  }

  function startSalesClock() {
    updateSalesHours();
    setInterval(updateSalesHours, 30000);
  }

  function init() {
    setFooterYear();
    startSalesClock();
    wireWidgetButtons();
    loadTenants();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();