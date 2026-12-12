// Chrome sync for stores that block servers (Cloudflare): run on a https://hahishook.com/ or
// https://www.hinam-plus.com/ tab in the owner's own Chrome, as a normal visitor.
// It reads the catalog from the store's own API, adds a button that opens BOT/sync-receive,
// and hands the catalog over with postMessage. Result ends up in window.__kniyotResult.
const BOT = 'https://kniyot-bot.onrender.com';
(async () => {
  window.__kniyotResult = { state: 'loading' };
  const products = []; let error = null;
  const json = async (url) => {
    const r = await fetch(url, { headers: { Accept: 'application/json' } });
    if (!r.ok || !(r.headers.get('content-type') || '').includes('json')) throw new Error('store API returned HTTP ' + r.status);
    return r.json();
  };
  try {
    if (location.host === 'hahishook.com') {
      for (let page = 1; page < 30; page++) {
        const d = await json('/wp-json/wc/store/v1/products?per_page=100&page=' + page);
        if (!d.length) break;
        for (const p of d) products.push({
          id: p.id, name: p.name, permalink: p.permalink, is_in_stock: p.is_in_stock,
          images: (p.images || []).slice(0, 1).map(i => ({ thumbnail: i.thumbnail })),
          prices: { price: p.prices.price, currency_minor_unit: p.prices.currency_minor_unit },
          short_description: (p.short_description || '').replace(/<[^>]+>/g, ' ').slice(0, 160)
        });
      }
    } else if (location.host === 'www.maxstock.co.il') {
      // only food, cleaning, laundry, paper, disposables and toiletries (the rest is home goods)
      const cats = '4036,1645,1652,1739,1786,2756,1785,1778,1762,2470,3360,4125,4145,2072,2761,2763';
      for (let page = 1; page < 40; page++) {
        const d = await json(`/wp-json/wc/store/v1/products?per_page=100&page=${page}&category=${cats}`);
        if (!d.length) break;
        for (const p of d) products.push({
          id: p.id, name: p.name, permalink: p.permalink, is_in_stock: p.is_in_stock,
          images: (p.images || []).slice(0, 1).map(i => ({ thumbnail: i.thumbnail })),
          prices: { price: p.prices.price, currency_minor_unit: p.prices.currency_minor_unit },
          short_description: (p.short_description || '').replace(/<[^>]+>/g, ' ').slice(0, 160)
        });
      }
    } else if (location.host === 'www.hinam-plus.com') {
      const branch = 92; // תנובות
      const f = encodeURIComponent(JSON.stringify({ must: { exists: ['family.id', 'branch.regularPrice'], term: { 'branch.isActive': true, 'branch.isVisible': true } }, mustNot: { term: { 'branch.regularPrice': 0, 'branch.isOutOfStock': true } } }));
      for (let from = 0; from < 40000; from += 500) {
        const d = await json(`/v2/retailers/1054/branches/${branch}/products?appId=4&filters=${f}&from=${from}&size=500`);
        for (const p of d.products || []) products.push({
          id: p.id, localName: p.localName, barcode: p.barcode, weight: p.weight,
          image: p.image && p.image.url,
          unitOfMeasure: p.unitOfMeasure ? { id: p.unitOfMeasure.id } : null,
          branch: { regularPrice: p.branch && p.branch.regularPrice }
        });
        if (!d.products || d.products.length < 500) break;
      }
    } else error = 'unsupported site ' + location.host;
  } catch (e) { error = String(e); }
  window.addEventListener('message', (ev) => {
    if (ev.origin !== BOT) return;
    if (ev.data && ev.data.kniyot === 'ready') ev.source.postMessage({ kniyot: 'catalog', products, error }, BOT);
    if (ev.data && ev.data.kniyot === 'result') window.__kniyotResult = ev.data;
  });
  document.getElementById('kniyot-sync')?.remove();
  const b = document.createElement('button');
  b.id = 'kniyot-sync'; b.textContent = 'סנכרון לבוט הקניות';
  b.style.cssText = 'position:fixed;top:120px;left:20px;z-index:2147483647;padding:18px 28px;font-size:20px;background:#0a7;color:#fff;border:0;border-radius:10px';
  b.onclick = () => window.open(BOT + '/sync-receive', 'kniyot-sync');
  document.body.appendChild(b);
  window.__kniyotResult = { state: 'ready-to-click', count: products.length, error };
})();
