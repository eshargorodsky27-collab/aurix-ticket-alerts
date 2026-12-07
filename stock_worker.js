// Aurix /stock command (Cloudflare Worker).
//   /stock product:<name> zip:<ZIP> store:<Best Buy | Target | Home Depot | GameStop>
// Starts the matching "Superior Actors" stock checker on Apify, which calls this
// Worker back when it finishes; the Worker then fills in the Discord reply with
// the nearby stores that have each product on the shelf.
//
// Cloudflare settings (Worker -> Settings -> Variables and Secrets):
//   DISCORD_PUBLIC_KEY   plain text (Discord app -> General Information)
//   DISCORD_APP_ID       plain text (Discord app -> General Information)
//   DISCORD_BOT_TOKEN    secret     (Discord app -> Bot -> Reset Token)
//   APIFY_TOKEN          secret     (Apify -> Settings -> API & Integrations)
//
// After saving, open https://<worker>.workers.dev/setup once to register /stock.

const STORES = {
  bestbuy: { name: "Best Buy", actor: "s_actors~best-buy-stock-checker", color: 0x0046be,
             extra: { onlySoldByBestBuy: true } },
  target: { name: "Target", actor: "s_actors~target-scraper", color: 0xcc0000, extra: {} },
  homedepot: { name: "Home Depot", actor: "s_actors~home-depot-scraper", color: 0xf96302, extra: {} },
  gamestop: { name: "GameStop", actor: "s_actors~gamestop-inventory-checker", color: 0x111111, extra: {} },
};

const COMMANDS = [{
  name: "stock",
  description: "Check which stores near a ZIP have a product on the shelf",
  options: [
    { type: 3, name: "product", description: "What to look for, e.g. pokemon elite trainer box", required: true, max_length: 80 },
    { type: 3, name: "zip", description: "5-digit ZIP code", required: true, min_length: 5, max_length: 5 },
    { type: 3, name: "store", description: "Which store (default Best Buy)", required: false,
      choices: Object.entries(STORES).map(([value, s]) => ({ name: s.name, value })) },
  ],
}];

const hexToBytes = (h) => new Uint8Array(h.match(/.{1,2}/g).map((b) => parseInt(b, 16)));

async function verify(request, body, publicKey) {
  const sig = request.headers.get("X-Signature-Ed25519");
  const ts = request.headers.get("X-Signature-Timestamp");
  if (!sig || !ts) return false;
  const data = new TextEncoder().encode(ts + body);
  for (const alg of [{ name: "Ed25519" }, { name: "NODE-ED25519", namedCurve: "NODE-ED25519" }]) {
    try {
      const key = await crypto.subtle.importKey("raw", hexToBytes(publicKey), alg, false, ["verify"]);
      return await crypto.subtle.verify(alg.name, key, hexToBytes(sig), data);
    } catch (e) { /* try the older algorithm name */ }
  }
  return false;
}

async function callbackKey(env) {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("aurix:" + env.APIFY_TOKEN));
  return [...new Uint8Array(d)].slice(0, 12).map((b) => b.toString(16).padStart(2, "0")).join("");
}

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { "Content-Type": "application/json" } });

async function editReply(env, token, payload) {
  await fetch(`https://discord.com/api/v10/webhooks/${env.DISCORD_APP_ID}/${token}/messages/@original`, {
    method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
}

const pick = (o, ...keys) => { for (const k of keys) if (o[k] !== undefined && o[k] !== null && o[k] !== "") return o[k]; };

async function startLookup(interaction, env, origin) {
  const opts = Object.fromEntries((interaction.data.options || []).map((o) => [o.name, o.value]));
  const q = String(opts.product || "").trim();
  const zip = String(opts.zip || "").trim();
  const storeKey = STORES[opts.store] ? opts.store : "bestbuy";
  const store = STORES[storeKey];
  if (!/^\d{5}$/.test(zip)) {
    return editReply(env, interaction.token, { content: "Please enter a 5-digit ZIP code." });
  }
  const cb = new URL(origin + "/apify-done");
  cb.searchParams.set("t", interaction.token);
  cb.searchParams.set("s", storeKey);
  cb.searchParams.set("z", zip);
  cb.searchParams.set("q", q.slice(0, 80));
  cb.searchParams.set("k", await callbackKey(env));
  const hooks = btoa(JSON.stringify([{
    eventTypes: ["ACTOR.RUN.SUCCEEDED", "ACTOR.RUN.FAILED", "ACTOR.RUN.TIMED_OUT", "ACTOR.RUN.ABORTED"],
    requestUrl: cb.toString(),
  }]));
  const input = { mode: "search", keywords: [q], zipCode: zip, maxStores: 5,
                  maxProductsPerSearch: 3, ...store.extra };
  const r = await fetch(`https://api.apify.com/v2/acts/${store.actor}/runs?timeout=180&webhooks=${encodeURIComponent(hooks)}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${env.APIFY_TOKEN}` },
    body: JSON.stringify(input),
  });
  if (!r.ok) {
    return editReply(env, interaction.token, { content: `Couldn't start the ${store.name} check right now (${r.status}). Try again in a minute.` });
  }
  await editReply(env, interaction.token, {
    content: `🔎 Checking **${store.name}** stores near **${zip}** for **${q}**… this takes about 30–60 seconds.`,
  });
}

async function finishLookup(url, request, env) {
  const p = url.searchParams;
  if (p.get("k") !== (await callbackKey(env))) return new Response("forbidden", { status: 403 });
  const token = p.get("t"), zip = p.get("z"), q = p.get("q");
  const store = STORES[p.get("s")] || STORES.bestbuy;
  const hook = await request.json().catch(() => ({}));
  const run = hook.resource || {};
  if (run.status !== "SUCCEEDED" || !run.defaultDatasetId) {
    await editReply(env, token, { content: `The ${store.name} check didn't finish (${run.status || "error"}). Try again in a minute.` });
    return new Response("ok");
  }
  const d = await fetch(`https://api.apify.com/v2/datasets/${run.defaultDatasetId}/items?clean=1&limit=200`, {
    headers: { Authorization: `Bearer ${env.APIFY_TOKEN}` },
  });
  const rows = d.ok ? await d.json() : [];
  // group rows (one per product per store) by product
  const products = new Map();
  for (const r of rows) {
    const id = String(pick(r, "sku", "tcin", "itemId", "productId", "url", "title") || "?");
    if (!products.has(id)) products.set(id, { r, stores: [] });
    if (pick(r, "storeName")) products.get(id).stores.push(r);
  }
  const embeds = [];
  for (const { r, stores } of [...products.values()].slice(0, 3)) {
    const inStock = stores.filter((s) => s.inStockAtStore === true || (Number(s.storeQuantity) > 0));
    inStock.sort((a, b) => (a.storeDistanceMiles ?? 99) - (b.storeDistanceMiles ?? 99));
    const lines = inStock.slice(0, 5).map((s) => {
      const qty = s.storeQuantity != null && s.storeQuantity !== "" ? ` · ${s.storeQuantity} on shelf` : (s.stockLevel === "low_stock" ? " · low stock" : "");
      const dist = s.storeDistanceMiles != null ? ` · ${Number(s.storeDistanceMiles).toFixed(1)} mi` : "";
      return `✅ **${s.storeName}**${s.storeCity && s.storeCity !== s.storeName ? `, ${s.storeCity}` : ""}${dist}${qty}`;
    });
    const price = pick(r, "clearancePrice", "price");
    const reg = pick(r, "regularPrice");
    let head = price != null ? `**$${Number(price).toFixed(2)}**` : "";
    if (reg && price != null && Number(reg) > Number(price)) head += ` ~~$${Number(reg).toFixed(2)}~~`;
    const online = pick(r, "onlineAvailable", "onlineStatus");
    if (online !== undefined) head += `${head ? " · " : ""}online: ${online === true || online === "IN_STOCK" ? "in stock" : "sold out"}`;
    embeds.push({
      title: String(pick(r, "title") || "Product").slice(0, 250),
      url: pick(r, "url"),
      description: `${head}\n\n${lines.length ? lines.join("\n") : `❌ Not on the shelf at the ${store.name} stores near ${zip}`}`,
      color: lines.length ? 0x22c55e : 0x64748b,
      thumbnail: pick(r, "image") ? { url: r.image } : undefined,
    });
  }
  if (!embeds.length) {
    await editReply(env, token, { content: `No ${store.name} results for **${q}** near ${zip}. Try different words.`, embeds: [] });
  } else {
    embeds[embeds.length - 1].footer = { text: `${store.name} near ${zip} · stock changes fast, call ahead before you drive` };
    await editReply(env, token, { content: `**${store.name}** stock near **${zip}** for **${q}**:`, embeds });
  }
  return new Response("ok");
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/setup") {
      const r = await fetch(`https://discord.com/api/v10/applications/${env.DISCORD_APP_ID}/commands`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
        body: JSON.stringify(COMMANDS),
      });
      return new Response(r.ok ? "/stock registered. You can close this tab." : `Discord said ${r.status}`, { status: r.ok ? 200 : 500 });
    }
    if (request.method === "POST" && url.pathname === "/apify-done") {
      return finishLookup(url, request, env);
    }
    if (request.method !== "POST") return new Response("Aurix stock bot is running.");
    const body = await request.text();
    if (!(await verify(request, body, env.DISCORD_PUBLIC_KEY))) return new Response("bad signature", { status: 401 });
    const interaction = JSON.parse(body);
    if (interaction.type === 1) return json({ type: 1 }); // PING
    if (interaction.type === 2 && interaction.data.name === "stock") {
      ctx.waitUntil(startLookup(interaction, env, url.origin));
      return json({ type: 5 });
    }
    return json({ type: 4, data: { content: "Unknown command." } });
  },
};
