// Run on a https://hahishook.com/ tab (the owner's real Chrome, as a normal visitor).
// 1) reads the catalog from the store's own API, 2) adds a button that opens BOT/sync-receive,
// 3) hands the catalog over with postMessage. Result ends up in window.__kniyotResult.
// Set BOT before running, e.g. const BOT = 'https://kniyot-bot.onrender.com';
(async () => {
  window.__kniyotResult = { state: 'running' };
  const products = []; let error = null;
  try {
    for (let page = 1; page < 30; page++) {
      const r = await fetch('/wp-json/wc/store/v1/products?per_page=100&page=' + page, { headers: { Accept: 'application/json' } });
      if (!r.ok || !(r.headers.get('content-type') || '').includes('json')) { error = 'HaHishook API returned HTTP ' + r.status; break; }
      const d = await r.json();
      if (!d.length) break;
      for (const p of d) products.push({
        id: p.id, name: p.name, permalink: p.permalink, is_in_stock: p.is_in_stock,
        prices: { price: p.prices.price, currency_minor_unit: p.prices.currency_minor_unit },
        short_description: (p.short_description || '').replace(/<[^>]+>/g, ' ').slice(0, 160)
      });
    }
  } catch (e) { error = String(e); }
  if (!error && products.length < 100) error = 'only ' + products.length + ' products';
  window.addEventListener('message', (ev) => {
    if (ev.origin !== BOT) return;
    if (ev.data && ev.data.kniyot === 'ready') ev.source.postMessage({ kniyot: 'catalog', products, error }, BOT);
    if (ev.data && ev.data.kniyot === 'result') window.__kniyotResult = ev.data;
  });
  const b = document.createElement('button');
  b.id = 'kniyot-sync'; b.textContent = 'סנכרון לבוט הקניות';
  b.style.cssText = 'position:fixed;top:120px;left:20px;z-index:2147483647;padding:18px 28px;font-size:20px;background:#0a7;color:#fff;border:0;border-radius:10px';
  b.onclick = () => window.open(BOT + '/sync-receive', 'kniyot-sync');
  document.body.appendChild(b);
  window.__kniyotResult = { state: 'ready-to-click', count: products.length, error };
})();
