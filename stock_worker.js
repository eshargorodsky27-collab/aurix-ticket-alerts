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
//   SUBS                 KV namespace binding (Worker -> Settings -> Bindings -> KV) for /alerts
//   PREMIUM_ROLE_NAME    optional plain text, default "Premium": who may use /alerts
//
// /alerts lets each member pick what they want (flights from EWR, amazon "airpods"
// under $150, ...). The deal feeds POST every new deal to /notify and the Worker
// DMs each member only the deals that match their alerts.
//
// /price <item> looks up 30 days of eBay sold prices (Apify caffein.dev/ebay-sold-listings).
// POST /recap (signed) posts the weekly best-deals recap to #wins; POST /post (signed) lets the
// GitHub feeds post into a channel as the bot (used by #local-flips).
//
// After saving, open https://<worker>.workers.dev/setup once to register the commands.

const STORES = {
  bestbuy: { name: "Best Buy", actor: "s_actors~best-buy-stock-checker", color: 0x0046be,
             extra: { onlySoldByBestBuy: true } },
  target: { name: "Target", actor: "s_actors~target-scraper", color: 0xcc0000, extra: {} },
  homedepot: { name: "Home Depot", actor: "s_actors~home-depot-scraper", color: 0xf96302, extra: {} },
  gamestop: { name: "GameStop", actor: "s_actors~gamestop-inventory-checker", color: 0x111111, extra: {} },
};

const FEEDS = {
  any: "Every feed", flights: "Flights & travel", amazon: "Amazon deals", gpu: "GPU deals",
  pokemon: "Pokémon TCG", sneakers: "Sneaker drops & deals", restocks: "Restocks",
  clearance: "Clearance", "price-errors": "Price errors",
};
const MAX_ALERTS = 15;

const ALERT_CMD = {
  name: "alerts",
  description: "Get DMs for only the deals you care about",
  dm_permission: false,
  options: [
    { type: 1, name: "add", description: "Add an alert, e.g. flights from EWR or amazon airpods", options: [
      { type: 3, name: "feed", description: "Which feed to watch", required: true,
        choices: Object.entries(FEEDS).map(([value, name]) => ({ name, value })) },
      { type: 3, name: "match", description: "Airport/city for flights (EWR, Newark, NYC) or keywords (airpods, rtx 5080). Commas = any of", required: false, max_length: 100 },
      { type: 10, name: "max_price", description: "Only deals at or under this price ($)", required: false, min_value: 1 },
      { type: 4, name: "min_discount", description: "Only deals at least this % off", required: false, min_value: 1, max_value: 99 },
    ] },
    { type: 1, name: "list", description: "Show your alerts" },
    { type: 1, name: "remove", description: "Remove one alert", options: [
      { type: 4, name: "number", description: "Alert number from /alerts list", required: true, min_value: 1 },
    ] },
    { type: 1, name: "clear", description: "Remove all your alerts" },
  ],
};

// Airport codes -> words that appear in deal titles / origin cities
const AIRPORTS = {
  EWR: ["newark", "new york", "nyc", "ewr"], JFK: ["new york", "nyc", "jfk"], LGA: ["new york", "nyc", "laguardia", "lga"],
  NYC: ["new york", "nyc", "newark", "jfk", "laguardia"], PHL: ["philadelphia", "phl"], BOS: ["boston", "bos"],
  DCA: ["washington", "dca", "reagan"], IAD: ["washington", "dulles", "iad"], BWI: ["baltimore", "bwi"],
  ATL: ["atlanta", "atl"], MIA: ["miami", "mia"], FLL: ["fort lauderdale", "fll"], MCO: ["orlando", "mco"],
  TPA: ["tampa", "tpa"], CLT: ["charlotte", "clt"], ORD: ["chicago", "ord", "o'hare"], MDW: ["chicago", "midway"],
  DTW: ["detroit", "dtw"], MSP: ["minneapolis", "msp"], DFW: ["dallas", "dfw"], IAH: ["houston", "iah"],
  AUS: ["austin", "aus"], DEN: ["denver", "den"], PHX: ["phoenix", "phx"], LAS: ["las vegas", "las"],
  LAX: ["los angeles", "lax"], SFO: ["san francisco", "sfo"], SJC: ["san jose", "sjc"], OAK: ["oakland", "oak"],
  SAN: ["san diego"], SEA: ["seattle", "sea"], PDX: ["portland", "pdx"], SLC: ["salt lake", "slc"],
  BNA: ["nashville", "bna"], RDU: ["raleigh", "rdu"], PIT: ["pittsburgh", "pit"], CLE: ["cleveland", "cle"],
  STL: ["st. louis", "st louis", "stl"], MSY: ["new orleans", "msy"], HNL: ["honolulu", "hnl"], SAT: ["san antonio"],
};

const PRICE_CMD = {
  name: "price",
  description: "What an item really sells for on eBay (last 30 days of sold listings)",
  dm_permission: false,
  options: [
    { type: 3, name: "item", description: "e.g. rtx 4080, pokemon 151 booster box, jordan 4 bred", required: true, max_length: 80 },
    { type: 3, name: "condition", description: "New, used or any (default any)", required: false,
      choices: [{ name: "Any", value: "any" }, { name: "New", value: "new" }, { name: "Used", value: "used" }] },
  ],
};
const PRICE_ACTOR = "caffein.dev~ebay-sold-listings";
const PRICE_PER_DAY = 8;          // lookups per member per day (each costs ~$0.06)
const RECAP_CHANNEL = "1579181490657300510"; // #wins

const COMMANDS = [ALERT_CMD, PRICE_CMD, {
  name: "stock",
  description: "Check which stores near you have a product on the shelf",
  options: [
    { type: 3, name: "product", description: "What to look for, e.g. pokemon elite trainer box", required: true, max_length: 80 },
    { type: 3, name: "zip", description: "5-digit ZIP (optional once you've saved one)", required: false, min_length: 5, max_length: 5 },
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

// ZIP a member already gave us: /stock, the #clearance panel, or the #local-flips panel
async function savedZip(env, uid) {
  if (!env.SUBS || !uid) return "";
  return (await env.SUBS.get(`zip:${uid}`)) || (await pfUsers(env, "clearance"))[uid]?.zip
    || ((await env.SUBS.get("lf:users", "json")) || {})[uid]?.zip || "";
}
function storeFromText(s) {
  const t = String(s || "").toLowerCase();
  if (/target/.test(t)) return "target";
  if (/home|depot|hd/.test(t)) return "homedepot";
  if (/game|stop/.test(t)) return "gamestop";
  return "bestbuy";
}

async function startLookup(interaction, env, origin) {
  const opts = Object.fromEntries((interaction.data.options || []).map((o) => [o.name, o.value]));
  const q = String(opts.product || "").trim();
  const uid = interaction.member?.user?.id || interaction.user?.id;
  let zip = String(opts.zip || "").trim();
  const storeKey = STORES[opts.store] ? opts.store : "bestbuy";
  const store = STORES[storeKey];
  if (!zip) zip = await savedZip(env, uid);
  if (!/^\d{5}$/.test(zip || "")) {
    return editReply(env, interaction.token, { content: "Add your ZIP once, like `/stock product:… zip:07722`, and I'll remember it. (Or set it on the #clearance or #local-flips panel.)" });
  }
  if (opts.zip && env.SUBS) await env.SUBS.put(`zip:${uid}`, zip);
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
    return editReply(env, interaction.token, { content: r.status === 402 || r.status === 403
      ? "💤 Stock checks are paused: the bot's monthly data budget is used up. They'll be back when it resets."
      : `Couldn't start the ${store.name} check right now (${r.status}). Try again in a minute.` });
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
    if (price != null) {
      const c = Math.round(Number(price) * 100) % 100;
      if (Number(price) === 0.01) head += "\n🪙 **Penny item**: usually being pulled; scan it in the app first";
      else if (store.name === "Home Depot" && c === 6) head += "\n🏷️ Ends in .06: clearance, usually drops again";
      else if (store.name === "Home Depot" && (c === 3 || c === 2)) head += "\n🏷️ Ends in .0" + c + ": usually the final markdown";
    }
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

// ---------- /price ----------

async function startPrice(interaction, env, origin) {
  const opts = Object.fromEntries((interaction.data.options || []).map((o) => [o.name, o.value]));
  const q = String(opts.item || "").trim().slice(0, 80);
  const cond = ["new", "used"].includes(opts.condition) ? opts.condition : "any";
  const user = interaction.member?.user || interaction.user;
  if (!(await isAllowed(interaction, env)))
    return editReply(env, interaction.token, { content: "🔒 `/price` is for **Premium** members. Grab Premium in #join-premium." });
  if (env.SUBS) {
    const day = new Date().toISOString().slice(0, 10);
    const key = `rl:${user.id}:${day}`;
    const used = Number((await env.SUBS.get(key)) || 0);
    if (used >= PRICE_PER_DAY) return editReply(env, interaction.token, { content: `You've used your ${PRICE_PER_DAY} price checks for today. Try again tomorrow.` });
    await env.SUBS.put(key, String(used + 1), { expirationTtl: 172800 });
  }
  const cb = new URL(origin + "/price-done");
  cb.searchParams.set("t", interaction.token);
  cb.searchParams.set("q", q);
  cb.searchParams.set("c", cond);
  cb.searchParams.set("k", await callbackKey(env));
  const hooks = btoa(JSON.stringify([{
    eventTypes: ["ACTOR.RUN.SUCCEEDED", "ACTOR.RUN.FAILED", "ACTOR.RUN.TIMED_OUT", "ACTOR.RUN.ABORTED"],
    requestUrl: cb.toString(),
  }]));
  const input = { keywords: [q], ebaySite: "ebay.com", itemCondition: ["new", "used"].includes(cond) ? cond : "any", count: 30, daysToScrape: 30, itemLocation: "domestic" };
  const r = await fetch(`https://api.apify.com/v2/acts/${PRICE_ACTOR}/runs?timeout=150&webhooks=${encodeURIComponent(hooks)}`, {
    method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${env.APIFY_TOKEN}` },
    body: JSON.stringify(input),
  });
  if (!r.ok) return editReply(env, interaction.token, { content: r.status === 403 || r.status === 402
    ? "💤 Price checks are paused: the bot's monthly data budget is used up. They'll be back when it resets."
    : `Couldn't start the price check right now (${r.status}). Try again in a minute.` });
  await editReply(env, interaction.token, { content: `💵 Checking what **${q}** actually sold for on eBay (last 30 days)… about 20–40 seconds.` });
}

const usd = (n) => n == null || isNaN(n) ? "?" : `$${Number(n).toLocaleString("en-US", { maximumFractionDigits: Number(n) < 100 ? 2 : 0 })}`;

async function finishPrice(url, request, env) {
  const p = url.searchParams;
  if (p.get("k") !== (await callbackKey(env))) return new Response("forbidden", { status: 403 });
  const token = p.get("t"), q = p.get("q"), cond = p.get("c") || "any";
  const run = ((await request.json().catch(() => ({}))).resource) || {};
  if (run.status !== "SUCCEEDED" || !run.defaultDatasetId) {
    await editReply(env, token, { content: `The price check for **${q}** didn't finish (${run.status || "error"}). Try again in a minute.` });
    return new Response("ok");
  }
  const d = await fetch(`https://api.apify.com/v2/datasets/${run.defaultDatasetId}/items?clean=1&limit=100`, {
    headers: { Authorization: `Bearer ${env.APIFY_TOKEN}` },
  });
  const rows = d.ok ? await d.json() : [];
  const num = (v) => { const m = String(v ?? "").match(/\d[\d,]*(?:\.\d+)?/); return m ? Number(m[0].replace(/,/g, "")) : NaN; };
  const sold = rows.map((r) => ({ ...r, soldPrice: num(r.soldPrice), soldDate: r.endedAt || r.endedDate }))
    // Best Offer sales show the asking price (real price hidden) and ranges are multi-variant: both overstate
    .filter((r) => !(r.isBestOfferAccepted || r.listingType === "best_offer_accepted" || r.soldPriceMax))
    .filter((r) => r.soldPrice > 0 && !/for parts|parts only|not working|broken|as[- ]is|\bpcb\b|board only|box only|empty box|case only|backplate|fans? only|cooler only|no chip|replacement|bracket|heatsink|cable|\bdonor\b/i.test(r.title || ""))
    .sort((a, b) => String(b.soldDate || "").localeCompare(String(a.soldDate || "")));
  const stats = {};
  if (!sold.length) {
    await editReply(env, token, { content: `No eBay sales found for **${q}** in the last 30 days. Try fewer or different words.` });
    return new Response("ok");
  }
  const prices = sold.map((r) => Number(r.soldPrice)).sort((a, b) => a - b);
  const med = stats.median ?? prices[Math.floor(prices.length / 2)];
  const p25 = prices[Math.floor(prices.length * 0.25)];
  const p75 = prices[Math.min(prices.length - 1, Math.floor(prices.length * 0.75))];
  const lines = [
    `**Typical sale: ${usd(med)}**  (most sell between ${usd(p25)} and ${usd(p75)})`,
    `Sales found in 30 days: ${stats.count ?? sold.length}${stats.count ? ` · about ${(stats.count / 30).toFixed(1)} sell per day` : ""}`,
    `After ~13% eBay fees you'd net about **${usd(med * 0.87)}** at the typical price.`,
    ...(cond === "any" ? (() => {
      const isNew = (r) => /^(new|brand new|new with|new other|new \()/i.test(String(r.condition || "")) || /\b(sealed|bnib|brand new|new in box)\b/i.test(r.title || "");
      const mid = (a) => { const s = a.map((r) => r.soldPrice).sort((x, y) => x - y); return s.length ? s[Math.floor(s.length / 2)] : null; };
      const nw = sold.filter(isNew), us = sold.filter((r) => !isNew(r));
      return nw.length && us.length ? [`Used: **${usd(mid(us))}** (${us.length} sales) · New/sealed: **${usd(mid(nw))}** (${nw.length} sales)`] : [];
    })() : []),
    "", "**Recent sales**",
    ...sold.slice(0, 5).map((r) => `• [${usd(r.soldPrice)}](${r.url}) · ${String(r.title || "").slice(0, 60)}${r.soldDate ? ` · ${String(r.soldDate).slice(0, 10)}` : ""}`),
  ];
  await editReply(env, token, {
    content: "",
    embeds: [{
      title: `💵 ${q} — eBay sold prices${cond !== "any" ? ` (${cond})` : ""}`.slice(0, 250),
      url: `https://www.ebay.com/sch/i.html?_nkw=${encodeURIComponent(q)}&LH_Sold=1&LH_Complete=1`,
      description: lines.join("\n").slice(0, 4000),
      color: 0x22c55e,
      thumbnail: sold[0].thumbnailUrl ? { url: sold[0].thumbnailUrl } : undefined,
      footer: { text: "Last 30 days of eBay sales · Best Offer sales left out (eBay hides their real price) · excludes shipping" },
    }],
  });
  return new Response("ok");
}

// ---------- weekly recap + channel posts from the deal feeds ----------

async function logRecap(env, feed, items) {
  if (!env.SUBS || !items.length) return;
  const cut = Date.now() - 8 * 864e5;
  const log = ((await env.SUBS.get("recap", "json")) || []).filter((r) => r.x > cut);
  for (const it of items.slice(0, 40)) {
    log.push({ f: feed, t: String(it.title || "").slice(0, 90), u: it.url || "", p: it.price ?? null, c: it.pct ?? null, x: Date.now() });
  }
  await env.SUBS.put("recap", JSON.stringify(log.slice(-600)));
}

const FEED_ICON = { flights: "✈️", amazon: "📦", gpu: "🖥️", pokemon: "🎴", sneakers: "👟", restocks: "🔔",
  clearance: "🏷️", "price-errors": "🚨", "local-flips": "📍" };

async function botPost(env, channelId, body) {
  const r = await fetch(`https://discord.com/api/v10/channels/${channelId}/messages`, {
    method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
    body: JSON.stringify({ allowed_mentions: { parse: [] }, ...body }),
  });
  if (!r.ok) return { ok: false, status: r.status, err: (await r.text()).slice(0, 200) };
  return { ok: true, status: r.status, message: await r.json().catch(() => null) };
}

function buildRecap(log) {
  const week = log.filter((r) => r.x > Date.now() - 7 * 864e5);
  if (!week.length) return null;
  const link = (r) => (r.u ? `[${r.t.slice(0, 70)}](${r.u})` : r.t.slice(0, 70));
  const counts = {};
  for (const r of week) counts[r.f] = (counts[r.f] || 0) + 1;
  const byPct = week.filter((r) => r.c > 0 && r.c < 100).sort((a, b) => b.c - a.c).slice(0, 5);
  const saved = week.filter((r) => r.c > 0 && r.c < 100 && r.p > 0)
    .map((r) => ({ ...r, s: (r.p * r.c) / (100 - r.c) })).sort((a, b) => b.s - a.s).slice(0, 3);
  const flights = week.filter((r) => r.f === "flights" && r.p > 0).sort((a, b) => a.p - b.p).slice(0, 3);
  const restocks = week.filter((r) => ["restocks", "pokemon", "gpu"].includes(r.f) && /back|stock|available/i.test(r.t)).slice(-3);
  const fields = [{ name: "📊 Deals posted this week", value: Object.entries(counts).sort((a, b) => b[1] - a[1])
    .map(([f, n]) => `${FEED_ICON[f] || "•"} ${f}: **${n}**`).join("\n"), inline: false }];
  if (byPct.length) fields.push({ name: "🔥 Biggest discounts", value: byPct.map((r) => `**${Math.round(r.c)}% off** ${r.p ? usd(r.p) + " · " : ""}${link(r)}`).join("\n").slice(0, 1024) });
  if (saved.length) fields.push({ name: "💰 Most money saved", value: saved.map((r) => `save **${usd(r.s)}** · ${link(r)}`).join("\n").slice(0, 1024) });
  if (flights.length) fields.push({ name: "✈️ Cheapest flights", value: flights.map((r) => `**${usd(r.p)}** · ${link(r)}`).join("\n").slice(0, 1024) });
  if (restocks.length) fields.push({ name: "🔔 Restocks caught", value: restocks.map(link).join("\n").slice(0, 1024) });
  const from = new Date(Date.now() - 6 * 864e5).toLocaleDateString("en-US", { month: "short", day: "numeric" });
  const to = new Date().toLocaleDateString("en-US", { month: "short", day: "numeric" });
  return {
    content: "🏆 **Aurix weekly recap** — here's what members could have grabbed this week.",
    embeds: [{ title: `Best of the week · ${from} – ${to}`, color: 0xfacc15, fields,
      footer: { text: `${week.length} deals posted · get only the ones you want with /alerts` } }],
  };
}

async function signedJson(request, env) {
  if (request.headers.get("X-Aurix-Key") !== (await callbackKey(env))) return null;
  return request.json().catch(() => ({}));
}

// ---------- /alerts ----------

async function loadSubs(env) {
  return (await env.SUBS.get("subs", "json")) || {};
}

const eph = (content, extra = {}) => json({ type: 4, data: { content, flags: 64, ...extra } });

async function isAllowed(interaction, env) {
  const m = interaction.member;
  if (!m) return false;
  if ((BigInt(m.permissions || "0") & 8n) === 8n) return true; // admins
  const want = (env.PREMIUM_ROLE_NAME || "Premium").toLowerCase();
  const r = await fetch(`https://discord.com/api/v10/guilds/${interaction.guild_id}/roles`, {
    headers: { Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
  });
  if (!r.ok) return true; // don't lock people out if Discord hiccups
  const ids = (await r.json()).filter((x) => x.name.toLowerCase() === want).map((x) => x.id);
  return (m.roles || []).some((id) => ids.includes(id));
}

function describe(a, i) {
  let t = `**${i + 1}.** ${FEEDS[a.feed] || a.feed}`;
  if (a.match) t += a.feed === "flights" ? ` from **${a.match}**` : ` matching **${a.match}**`;
  if (a.max) t += ` · under $${a.max}`;
  if (a.pct) t += ` · ${a.pct}%+ off`;
  return t;
}

async function handleAlerts(interaction, env) {
  if (!env.SUBS) return eph("Alerts aren't set up yet (the SUBS storage isn't connected). Tell an admin.");
  const sub = interaction.data.options?.[0];
  const opts = Object.fromEntries((sub?.options || []).map((o) => [o.name, o.value]));
  const user = interaction.member?.user || interaction.user;
  if (!(await isAllowed(interaction, env))) return eph("🔒 Personal alerts are for **Premium** members. Grab Premium in #join-premium.");
  const subs = await loadSubs(env);
  const mine = subs[user.id] || { dm: null, alerts: [] };

  if (sub.name === "list") {
    if (!mine.alerts.length) return eph("You have no alerts yet. Try `/alerts add feed:Flights match:EWR` or `/alerts add feed:Amazon match:airpods max_price:150`.");
    return eph("🔔 **Your alerts** (you get a DM when a new deal matches):\n" + mine.alerts.map(describe).join("\n") +
      "\n\nRemove one with `/alerts remove number:<n>`.");
  }
  if (sub.name === "clear") {
    delete subs[user.id];
    await env.SUBS.put("subs", JSON.stringify(subs));
    return eph("🗑️ All your alerts are removed.");
  }
  if (sub.name === "remove") {
    const n = Number(opts.number) - 1;
    if (!mine.alerts[n]) return eph("No alert with that number. See `/alerts list`.");
    const [gone] = mine.alerts.splice(n, 1);
    subs[user.id] = mine;
    await env.SUBS.put("subs", JSON.stringify(subs));
    return eph("Removed: " + describe(gone, n).replace(/^\*\*\d+\.\*\* /, ""));
  }
  if (sub.name === "add") {
    if (mine.alerts.length >= MAX_ALERTS) return eph(`You already have ${MAX_ALERTS} alerts. Remove one first.`);
    const a = { feed: opts.feed };
    if (opts.match) a.match = String(opts.match).trim().slice(0, 100);
    if (opts.max_price) a.max = Math.round(Number(opts.max_price) * 100) / 100;
    if (opts.min_discount) a.pct = Number(opts.min_discount);
    if (a.feed === "any" && !a.match && !a.max && !a.pct)
      return eph("For **Every feed**, add a `match` keyword (or a price / discount limit) so you don't get flooded.");
    if (!mine.dm) {
      const d = await fetch("https://discord.com/api/v10/users/@me/channels", {
        method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
        body: JSON.stringify({ recipient_id: user.id }),
      });
      if (d.ok) mine.dm = (await d.json()).id;
    }
    mine.alerts.push(a);
    mine.name = user.username;
    subs[user.id] = mine;
    await env.SUBS.put("subs", JSON.stringify(subs));
    return eph("✅ Alert added: " + describe(a, mine.alerts.length - 1).replace(/^\*\*\d+\.\*\* /, "") +
      "\nYou'll get a **DM** when a new deal matches. Make sure DMs from server members are on (Server name → Privacy Settings).");
  }
  return eph("Unknown option.");
}

function terms(a) {
  if (!a.match) return [];
  return a.match.split(",").map((t) => t.trim()).filter(Boolean).map((t) => {
    const code = t.toUpperCase();
    if (a.feed === "flights" && AIRPORTS[code]) return { any: AIRPORTS[code] };
    return { all: t.toLowerCase().split(/\s+/) };
  });
}

function matches(a, feed, item) {
  if (a.feed !== "any" && a.feed !== feed) return false;
  if (a.max && !(item.price > 0 && item.price <= a.max)) return false;
  if (a.pct && !(item.pct >= a.pct)) return false;
  const ts = terms(a);
  if (!ts.length) return true;
  const text = (item.text || item.title || "").toLowerCase();
  return ts.some((t) => t.any ? t.any.some((w) => text.includes(w)) : t.all.every((w) => text.includes(w)));
}

async function notify(request, env) {
  if (request.headers.get("X-Aurix-Key") !== (await callbackKey(env))) return new Response("forbidden", { status: 403 });
  if (!env.SUBS) return json({ sent: 0, note: "no SUBS binding" });
  const { feed, items = [] } = await request.json();
  await logRecap(env, feed, items).catch(() => {});
  const subs = await loadSubs(env);
  let sent = 0;
  for (const [uid, u] of Object.entries(subs)) {
    if (!u.dm || !u.alerts?.length) continue;
    const hits = items.filter((it) => u.alerts.some((a) => matches(a, feed, it))).slice(0, 10);
    if (!hits.length) continue;
    const embeds = hits.map((it) => ({
      title: String(it.title).slice(0, 250), url: it.url || undefined,
      description: [it.price ? `**$${Number(it.price).toFixed(2)}**` : "", it.pct ? `${Math.round(it.pct)}% off` : "", it.extra || ""]
        .filter(Boolean).join(" · ").slice(0, 400) || undefined,
      color: it.color || 0x22c55e,
      thumbnail: it.image ? { url: it.image } : undefined,
      footer: { text: `Aurix · ${FEEDS[feed] || feed} · /alerts list to change` },
    }));
    if (sent >= 40) break; // stay inside the Worker's request limit
    const r = await fetch(`https://discord.com/api/v10/channels/${u.dm}/messages`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
      body: JSON.stringify({ content: `🔔 **${hits.length} new match${hits.length > 1 ? "es" : ""}** for your alerts`, embeds }),
    });
    if (r.ok) sent++;
  }
  return json({ sent });
}

// ---------- Local flips: per-member area + filters (buttons on a pinned panel) ----------
// KV "lf:users" = { userId: { zip, place, lat, lon, miles, cats: [...], minProfit, paused } }
const LF_CATS = [
  { value: "gpu", label: "Graphics cards", description: "RTX 4090, 4080, 4070, 3080" },
  { value: "console", label: "Consoles", description: "PS5, Xbox Series X, Switch OLED" },
  { value: "handheld", label: "Handhelds & VR", description: "Steam Deck OLED, Meta Quest 3" },
  { value: "apple", label: "Apple", description: "iPhone 15 Pro, MacBook Air M2, Apple Watch Ultra" },
];
const LF_CHANNEL = "1579698597325180928";

async function lfUsers(env) { return (await env.SUBS.get("lf:users", "json")) || {}; }
async function lfSave(env, users) { await env.SUBS.put("lf:users", JSON.stringify(users)); }
function lfSummary(u) {
  if (!u || !u.zip) return "You haven't set your area yet. Tap **📍 Set my area** first.";
  const cats = (u.cats && u.cats.length ? u.cats : LF_CATS.map((c) => c.value))
    .map((v) => LF_CATS.find((c) => c.value === v)?.label || v).join(", ");
  return [`📍 **${u.place || u.zip}** (${u.zip}) · within **${u.miles} mi**`,
    `🎯 ${cats}`, `💰 Only flips with at least **$${u.minProfit}** profit after eBay fees`,
    u.paused ? "⏸ Pings are **paused**" : "🔔 Pings are **on**: you get @mentioned in this channel when a match drops near you"].join("\n");
}
function lfPanel() {
  return {
    embeds: [{
      title: "📍 Local flips near YOU",
      description: [
        "Every flip here is a Facebook Marketplace listing priced well under what the same item (same condition) actually sold for on eBay in the last 30 days.",
        "", "**Set it up once and the bot @pings you only for flips near you that you care about:**",
        "1️⃣ **📍 Set my area**: your ZIP, how far you'll drive, and your minimum profit",
        "2️⃣ **🎯 What I flip**: pick categories (leave empty for everything)",
        "", "Your settings are private: only you can see them. Everyone still sees every post, but you're only pinged for yours.",
      ].join("\n"),
      color: 0x1877f2,
    }],
    components: [{ type: 1, components: [
      { type: 2, style: 1, custom_id: "lf:area", label: "Set my area", emoji: { name: "📍" } },
      { type: 2, style: 2, custom_id: "lf:cats", label: "What I flip", emoji: { name: "🎯" } },
      { type: 2, style: 2, custom_id: "lf:me", label: "My settings", emoji: { name: "📋" } },
      { type: 2, style: 2, custom_id: "lf:pause", label: "Pause / resume", emoji: { name: "⏸️" } },
    ] }],
  };
}
async function handleLocalFlips(interaction, env) {
  const uid = interaction.member?.user?.id || interaction.user?.id;
  if (!(await isAllowed(interaction, env))) return eph("🔒 Local flip pings are a **Premium** perk. Grab Premium in #get-started.");
  const id = interaction.data.custom_id;
  const users = await lfUsers(env);
  const me = users[uid] || { miles: 25, minProfit: 50, cats: [] };
  if (interaction.type === 3 && id === "lf:area") {
    const field = (custom_id, label, value, placeholder, max) => ({ type: 1, components: [{
      type: 4, custom_id, label, style: 1, required: true, max_length: max, placeholder, value: value ? String(value) : undefined }] });
    return json({ type: 9, data: { custom_id: "lf:area-save", title: "Your local flip area", components: [
      field("zip", "ZIP code", me.zip, "07722", 5),
      field("miles", "How far will you drive? (miles, 5-100)", me.miles, "25", 3),
      field("profit", "Minimum profit after fees ($)", me.minProfit, "50", 5),
    ] } });
  }
  if (interaction.type === 5 && id === "lf:area-save") {
    const v = Object.fromEntries(interaction.data.components.map((r) => [r.components[0].custom_id, String(r.components[0].value || "").trim()]));
    if (!/^\d{5}$/.test(v.zip)) return eph("That ZIP doesn't look right. Use 5 digits, like 07722.");
    const miles = Math.max(5, Math.min(100, parseInt(v.miles, 10) || 25));
    const minProfit = Math.max(0, Math.min(5000, parseInt(String(v.profit).replace(/[^\d]/g, ""), 10) || 0));
    const g = await fetch(`https://api.zippopotam.us/us/${v.zip}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    const p = g?.places?.[0];
    if (!p) return eph(`I couldn't find ZIP **${v.zip}**. Double-check it and try again.`);
    users[uid] = { ...me, zip: v.zip, place: `${p["place name"]}, ${p["state abbreviation"]}`,
      lat: Number(p.latitude), lon: Number(p.longitude), miles, minProfit, at: Date.now() };
    await lfSave(env, users);
    return eph(`✅ Saved!\n${lfSummary(users[uid])}\n\nNext: tap **🎯 What I flip** to narrow it down (optional). The scanner covers your area starting with its next run (8:30 AM and 6:30 PM).`);
  }
  if (interaction.type === 3 && id === "lf:cats") {
    return eph("Pick what you want pings for (pick none of them to get everything):", { components: [{ type: 1, components: [{
      type: 3, custom_id: "lf:cats-save", placeholder: "Choose categories", min_values: 0, max_values: LF_CATS.length,
      options: LF_CATS.map((c) => ({ ...c, default: (me.cats || []).includes(c.value) })) }] }] });
  }
  if (interaction.type === 3 && id === "lf:cats-save") {
    users[uid] = { ...me, cats: interaction.data.values || [] };
    await lfSave(env, users);
    return json({ type: 7, data: { content: `✅ Updated.\n${lfSummary(users[uid])}`, components: [] } });
  }
  if (interaction.type === 3 && id === "lf:pause") {
    if (!users[uid]) return eph(lfSummary(null));
    users[uid] = { ...me, paused: !me.paused };
    await lfSave(env, users);
    return eph(users[uid].paused ? "⏸ Paused. You won't be pinged until you tap it again." : "🔔 Resumed. You'll be pinged for flips near you.");
  }
  if (interaction.type === 3 && id === "lf:me") return eph(lfSummary(users[uid]));
  return eph("Unknown button.");
}

// ---------- Personal filter panels for #flight-deals, #amazon-deals, #clearance ----------
// KV "pf:<feed>" = { userId: { ...fields, paused } }. Feeds ask /match before posting and
// @ping the members whose filters fit that deal.
const PANELS = {
  flights: {
    channel: "1579576420512833626", color: 0x0ea5e9, title: "✈️ Flight deals for YOU",
    intro: "Get @pinged only for fares from **your** airports, to places you care about, under your budget.",
    fields: [
      { id: "airports", label: "Home airports (codes)", ph: "EWR, JFK, PHL", req: true, max: 60 },
      { id: "dest", label: "Destinations (optional, comma separated)", ph: "Japan, Europe, Miami, Hawaii", req: false, max: 200 },
      { id: "max", label: "Max round-trip price $ (optional)", ph: "450", req: false, max: 6 },
    ],
  },
  amazon: {
    channel: "1579582722035290112", color: 0xff9900, title: "🛒 Amazon deals for YOU",
    intro: "Get @pinged only for Amazon deals on things you actually want.",
    fields: [
      { id: "kw", label: "What are you looking for? (comma separated)", ph: "airpods, lego, ps5 controller, protein", req: true, max: 300 },
      { id: "pct", label: "Minimum % off (optional)", ph: "30", req: false, max: 3 },
      { id: "max", label: "Max price $ (optional)", ph: "200", req: false, max: 6 },
    ],
  },
  clearance: {
    channel: "1579572954281414666", color: 0xef4444, title: "🏷️ Clearance near YOU",
    intro: "Home Depot and Target clearance (50%+ off) at stores **near you**. Set your ZIP and the bot also checks the stores in your area, then @pings you only for what you want within your driving range.",
    fields: [
      { id: "zip", label: "Your ZIP code", ph: "07722", req: true, max: 5 },
      { id: "miles", label: "How far will you drive? (miles, 5-60)", ph: "20", req: true, max: 2 },
      { id: "kw", label: "What are you looking for? (blank = anything)", ph: "dewalt, grill, penny item, hidden clearance", req: false, max: 300 },
      { id: "pct", label: "Minimum % off (optional)", ph: "70", req: false, max: 3 },
      { id: "max", label: "Max price $ (optional)", ph: "300", req: false, max: 6 },
    ],
  },
};
const csv = (s) => String(s || "").split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
const num = (s) => { const n = parseFloat(String(s || "").replace(/[^\d.]/g, "")); return isFinite(n) && n > 0 ? n : null; };
async function pfUsers(env, feed) { return (await env.SUBS.get(`pf:${feed}`, "json")) || {}; }
function miles(aLat, aLon, bLat, bLon) {
  const p = Math.PI / 180;
  const h = Math.sin((bLat - aLat) * p / 2) ** 2 + Math.cos(aLat * p) * Math.cos(bLat * p) * Math.sin((bLon - aLon) * p / 2) ** 2;
  return 7918 * Math.asin(Math.sqrt(h));
}
function pfMatch(feed, u, item) {
  if (!u || u.paused) return false;
  if (u.lat != null && item.lat != null && miles(u.lat, u.lon, item.lat, item.lon) > (u.miles || 20)) return false;
  const text = `${item.text || ""} ${item.title || ""} ${item.extra || ""}`.toLowerCase();
  if (u.max && !(item.price > 0 && item.price <= u.max)) return false;
  if (u.pct && !(item.pct >= u.pct)) return false;
  const has = (phrase) => phrase.split(/\s+/).every((w) => text.includes(w));
  if (feed === "flights") {
    const from = (u.airports || []).some((code) => (AIRPORTS[code.toUpperCase()] || [code]).some((w) => text.includes(w)));
    if (!from) return false;
    return !(u.dest || []).length || u.dest.some(has);
  }
  return !(u.kw || []).length || u.kw.some(has);
}
function pfSummary(feed, u) {
  if (!u) return "You haven't set any filters here yet. Tap **🎯 Set my filters**.";
  const p = [];
  if (u.zip) p.push(`📍 **${u.place || u.zip}** (${u.zip}) · stores within **${u.miles} mi**`);
  if (feed === "clearance" && !(u.kw || []).length) p.push("🔎 Looking for: anything");
  if (u.airports) p.push(`🛫 From: **${u.airports.map((a) => a.toUpperCase()).join(", ")}**`);
  if (u.dest?.length) p.push(`🌍 To: ${u.dest.join(", ")}`);
  if (u.kw?.length) p.push(`🔎 Looking for: ${u.kw.join(", ")}`);
  if (u.pct) p.push(`📉 At least ${u.pct}% off`);
  if (u.max) p.push(`💲 Under $${u.max}`);
  p.push(u.paused ? "⏸ Pings are **paused**" : "🔔 Pings are **on**: you get @mentioned in this channel when a match posts");
  return p.join("\n");
}
function pfPanel(feed) {
  const P = PANELS[feed];
  return {
    embeds: [{ title: P.title, color: P.color, description: [P.intro, "",
      "**🎯 Set my filters**: tell the bot what you want",
      "**📋 My filters**: see what you set (only you can see it)",
      "**⏸️ Pause / resume**: stop pings without losing your filters",
      "**🗑️ Clear**: remove your filters", "",
      ...(feed === "clearance" ? ["**📦 Check stock near me**: see which stores near your ZIP have an item on the shelf (Home Depot, Target, Best Buy, GameStop)", "",
        "Tip: add `penny item`, `hidden clearance` or `final markdown` to what you're looking for to get pinged for those."] : []),
      "Everyone still sees every deal here. You just get pinged for yours."].join("\n") }],
    components: [{ type: 1, components: [
      { type: 2, style: 1, custom_id: `pf:${feed}:set`, label: "Set my filters", emoji: { name: "🎯" } },
      { type: 2, style: 2, custom_id: `pf:${feed}:me`, label: "My filters", emoji: { name: "📋" } },
      { type: 2, style: 2, custom_id: `pf:${feed}:pause`, label: "Pause / resume", emoji: { name: "⏸️" } },
      { type: 2, style: 4, custom_id: `pf:${feed}:clear`, label: "Clear", emoji: { name: "🗑️" } },
    ] }, ...(feed === "clearance" ? [{ type: 1, components: [
      { type: 2, style: 3, custom_id: "pf:clearance:stock", label: "Check stock near me", emoji: { name: "📦" } },
    ] }] : [])],
  };
}
async function handlePanel(interaction, env) {
  const [, feed, action] = String(interaction.data.custom_id).split(":");
  const P = PANELS[feed];
  if (!P) return eph("Unknown panel.");
  if (!(await isAllowed(interaction, env))) return eph("🔒 Personal deal pings are a **Premium** perk. Grab Premium in #get-started.");
  const uid = interaction.member?.user?.id || interaction.user?.id;
  const users = await pfUsers(env, feed);
  const me = users[uid];
  const save = async () => env.SUBS.put(`pf:${feed}`, JSON.stringify(users));
  if (interaction.type === 3 && action === "set") {
    const cur = (f) => {
      if (!me) return undefined;
      if (f.id === "airports") return (me.airports || []).map((a) => a.toUpperCase()).join(", ");
      if (f.id === "dest") return (me.dest || []).join(", ");
      if (f.id === "kw") return (me.kw || []).join(", ");
      return me[f.id] ? String(me[f.id]) : undefined;
    };
    return json({ type: 9, data: { custom_id: `pf:${feed}:save`, title: P.title.replace(/^\S+\s/, "").slice(0, 45), components:
      P.fields.map((f) => ({ type: 1, components: [{ type: 4, custom_id: f.id, label: f.label, style: f.max > 80 ? 2 : 1,
        required: f.req, max_length: f.max, placeholder: f.ph, value: cur(f) || undefined }] })) } });
  }
  if (interaction.type === 5 && action === "save") {
    const v = Object.fromEntries(interaction.data.components.map((r) => [r.components[0].custom_id, String(r.components[0].value || "").trim()]));
    const u = { paused: me?.paused || false, at: Date.now() };
    if ("airports" in v) {
      u.airports = csv(v.airports).map((a) => a.replace(/[^a-z]/g, "")).filter((a) => a.length === 3);
      if (!u.airports.length) return eph("Use 3-letter airport codes, like `EWR, JFK, PHL`.");
      const unknown = u.airports.filter((a) => !AIRPORTS[a.toUpperCase()]);
      if (unknown.length) u.note = `I'll match ${unknown.map((a) => a.toUpperCase()).join(", ")} by code only.`;
    }
    if ("zip" in v) {
      if (!/^\d{5}$/.test(v.zip)) return eph("That ZIP doesn't look right. Use 5 digits, like 07722.");
      const g = await fetch(`https://api.zippopotam.us/us/${v.zip}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
      const pl = g?.places?.[0];
      if (!pl) return eph(`I couldn't find ZIP **${v.zip}**. Double-check it and try again.`);
      Object.assign(u, { zip: v.zip, place: `${pl["place name"]}, ${pl["state abbreviation"]}`, lat: Number(pl.latitude), lon: Number(pl.longitude),
        miles: Math.max(5, Math.min(60, parseInt(v.miles, 10) || 20)) });
    }
    if ("dest" in v) u.dest = csv(v.dest);
    if ("kw" in v) {
      u.kw = csv(v.kw).slice(0, 25);
      if (!u.kw.length && !u.zip) return eph("Add at least one thing you're looking for.");
    }
    if (v.pct) u.pct = Math.min(95, num(v.pct) || 0) || undefined;
    if (v.max) u.max = num(v.max) || undefined;
    users[uid] = u;
    await save();
    const extra = feed === "clearance" ? "\n\nYour area's stores get checked starting with the next daily clearance scan (about 8:45 AM)." : "";
    return eph(`✅ Saved!\n${pfSummary(feed, u)}${u.note ? `\n_${u.note}_` : ""}${extra}`);
  }
  if (interaction.type === 3 && action === "stock") {
    return json({ type: 9, data: { custom_id: "pf:clearance:stockgo", title: "Check stock near me", components: [
      { type: 1, components: [{ type: 4, custom_id: "product", label: "What item?", style: 1, required: true, max_length: 80, placeholder: "dewalt 20v drill" }] },
      { type: 1, components: [{ type: 4, custom_id: "store", label: "Store: Home Depot, Target, Best Buy or GameStop", style: 1, required: true, max_length: 20, value: "Home Depot" }] },
      { type: 1, components: [{ type: 4, custom_id: "zip", label: "ZIP (blank = your saved ZIP)", style: 1, required: false, max_length: 5, value: me?.zip || undefined }] },
    ] } });
  }
  if (interaction.type === 3 && action === "me") return eph(pfSummary(feed, me));
  if (interaction.type === 3 && action === "pause") {
    if (!me) return eph(pfSummary(feed, null));
    users[uid] = { ...me, paused: !me.paused };
    await save();
    return eph(users[uid].paused ? "⏸ Paused. Tap again to resume." : "🔔 Resumed.");
  }
  if (interaction.type === 3 && action === "clear") {
    delete users[uid];
    await save();
    return eph("🗑️ Your filters for this channel are cleared.");
  }
  return eph("Unknown button.");
}

// ---- Reliable scheduling ----
// GitHub's own cron often skips or delays runs, so a Cloudflare cron trigger (every 15 min)
// starts the GitHub workflows instead. Needs the GH_TOKEN secret (fine-grained token,
// this repo only, Actions: read and write). Times are UTC.
const GH_REPO = "eshargorodsky27-collab/aurix-ticket-alerts";
function dueWorkflows(d) {
  const m = d.getUTCMinutes(), h = d.getUTCHours(), dow = d.getUTCDay(), day = d.getUTCDate();
  const q = Math.floor(m / 15) * 15; // tick: 0, 15, 30, 45
  const runs = [["alerts.yml", {}]];                                    // presales every 15 min
  if (q === 45) runs.push(["hotdeals.yml", {}]);                        // hourly
  if (q === 15) runs.push(["travel.yml", {}]);                          // hourly
  if (q === 15 && (h <= 2 || h >= 13)) runs.push(["deal-feeds.yml", { feed: "restocks" }]); // 8 AM-10 PM ET
  if (q === 45 && h === 13) runs.push(["deal-feeds.yml", { feed: "clearance" }]);           // daily
  if (q === 30 && (h === 13 || h === 23)) runs.push(["localflips.yml", {}]);                // twice a day
  if (q === 30 && h === 14 && day % 2 === 0) runs.push(["drops.yml", { which: "all" }]);    // every other day
  if (q === 0 && h === 15 && (dow === 1 || dow === 4)) runs.push(["flip.yml", {}]);         // Mon + Thu
  if (q === 0 && h === 23 && dow === 0) runs.push(["recap.yml", { dry_run: "false" }]);     // Sunday 7 PM ET
  return runs;
}
// Apify budget guard: don't start Apify jobs that would just fail, and warn in #bot-logs
// once at 80% and once when the monthly limit is hit.
const APIFY_WORKFLOWS = new Set(["deal-feeds.yml", "drops.yml", "flip.yml", "localflips.yml"]);
const BOT_LOGS = "1579181216517587144";
async function apifyBudget(env) {
  const r = await fetch("https://api.apify.com/v2/users/me/limits", { headers: { Authorization: `Bearer ${env.APIFY_TOKEN}` } }).catch(() => null);
  if (!r || !r.ok) return null;
  const d = (await r.json()).data || {};
  const used = d.current?.monthlyUsageUsd, max = d.limits?.maxMonthlyUsageUsd;
  if (used == null || !max) return null;
  return { used, max, pct: used / max, cycle: d.monthlyUsageCycle?.endAt || "" };
}
async function budgetWarn(env, b) {
  if (!b || !env.SUBS) return;
  const level = b.pct >= 0.99 ? "out" : b.pct >= 0.8 ? "80" : null;
  if (!level) return;
  const k = `apify-warn:${level}:${b.cycle.slice(0, 10)}`;
  if (await env.SUBS.get(k)) return;
  await env.SUBS.put(k, "1", { expirationTtl: 40 * 86400 });
  const msg = level === "out"
    ? `🚨 **Apify monthly limit reached** ($${b.used.toFixed(2)} of $${b.max.toFixed(2)}). Restocks, clearance, sneakers, Amazon, local flips, \`/price\` and the ticket flip finder are paused until it resets${b.cycle ? ` on ${b.cycle.slice(0, 10)}` : ""} or the plan is upgraded. Free feeds (hot deals, travel, price errors, presales) keep running.`
    : `⚠️ Apify usage is at **${Math.round(b.pct * 100)}%** of this month's $${b.max.toFixed(2)} limit.`;
  await botPost(env, BOT_LOGS, { content: msg });
}

async function dispatchWorkflows(env, when) {
  if (!env.GH_TOKEN) return [];
  const out = [];
  const budget = await apifyBudget(env);
  if (when.getUTCMinutes() < 15) await budgetWarn(env, budget).catch(() => {});
  const apifyOut = budget && budget.pct >= 0.99;
  for (const [wf, inputs] of dueWorkflows(when)) {
    if (apifyOut && APIFY_WORKFLOWS.has(wf)) { out.push(`${wf}:skipped(apify limit)`); continue; }
    const r = await fetch(`https://api.github.com/repos/${GH_REPO}/actions/workflows/${wf}/dispatches`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.GH_TOKEN}`, Accept: "application/vnd.github+json", "User-Agent": "aurix-stock", "Content-Type": "application/json" },
      body: JSON.stringify({ ref: "main", inputs }),
    });
    out.push(`${wf}:${r.status}`);
  }
  return out;
}

// Local flips go stale fast: hourly, delete the bot's own #local-flips posts older than 24h
// (never the pinned settings panel).
async function cleanLocalFlips(env, now) {
  const r = await fetch(`https://discord.com/api/v10/channels/${LF_CHANNEL}/messages?limit=100`, {
    headers: { Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
  });
  if (!r.ok) return `list ${r.status}`;
  let n = 0;
  for (const m of await r.json()) {
    const old = now - Date.parse(m.timestamp) > 24 * 3600e3;
    const isPanel = m.pinned || JSON.stringify(m.components || []).includes('"lf:');
    if (m.author?.id !== env.DISCORD_APP_ID || !old || isPanel) continue;
    const d = await fetch(`https://discord.com/api/v10/channels/${LF_CHANNEL}/messages/${m.id}`, {
      method: "DELETE", headers: { Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
    });
    if (d.ok) n++;
    await new Promise((res) => setTimeout(res, 400)); // stay under Discord's delete rate limit
  }
  return `deleted ${n}`;
}

export default {
  async scheduled(event, env, ctx) {
    const when = new Date(event.scheduledTime);
    ctx.waitUntil(dispatchWorkflows(env, when).then((r) => console.log("dispatched", r.join(" "))));
    if (when.getUTCMinutes() < 15) ctx.waitUntil(cleanLocalFlips(env, when.getTime()).then((r) => console.log("local flips cleanup", r)));
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/schedule") {
      const b = await apifyBudget(env);
      return json({ github_token_set: !!env.GH_TOKEN, now_utc: new Date().toISOString(), due_now: dueWorkflows(new Date()).map((x) => x[0]),
        apify: b ? { used: b.used, max: b.max, pct: Math.round(b.pct * 100), paused_apify_jobs: b.pct >= 0.99 } : "unknown" });
    }
    if (request.method === "GET" && url.pathname === "/setup") {
      const r = await fetch(`https://discord.com/api/v10/applications/${env.DISCORD_APP_ID}/commands`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
        body: JSON.stringify(COMMANDS),
      });
      return new Response(r.ok ? "/stock, /price and /alerts registered. You can close this tab." : `Discord said ${r.status}`, { status: r.ok ? 200 : 500 });
    }
    if (request.method === "POST" && url.pathname === "/price-done") {
      return finishPrice(url, request, env);
    }
    if (request.method === "POST" && url.pathname === "/recap") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      const msg = buildRecap((env.SUBS && (await env.SUBS.get("recap", "json"))) || []);
      if (!msg) return json({ posted: false, note: "no deals logged this week" });
      if (body.dry) return json({ posted: false, preview: msg });
      return json(await botPost(env, body.channel || RECAP_CHANNEL, msg));
    }
    if (request.method === "POST" && url.pathname === "/post") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      if (!/^\d{15,22}$/.test(String(body.channel || ""))) return json({ ok: false, err: "bad channel" }, 400);
      if (body.feed && body.items) await logRecap(env, body.feed, body.items).catch(() => {});
      const pings = (body.ping || []).filter((id) => /^\d{15,22}$/.test(String(id))).slice(0, 50);
      const res = await botPost(env, body.channel, {
        content: [body.content, pings.map((id) => `<@${id}>`).join(" ")].filter(Boolean).join("\n") || undefined,
        embeds: (body.embeds || []).slice(0, 10),
        components: body.components || undefined,
        allowed_mentions: { users: pings },
      });
      return json({ ok: res.ok, status: res.status, err: res.err });
    }
    if (request.method === "POST" && url.pathname === "/match") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      if (!PANELS[body.feed] || !env.SUBS) return json({ pings: (body.items || []).map(() => []) });
      const users = Object.entries(await pfUsers(env, body.feed));
      return json({ pings: (body.items || []).map((it) => users.filter(([, u]) => pfMatch(body.feed, u, it)).map(([id]) => id).slice(0, 50)) });
    }
    if (request.method === "POST" && url.pathname === "/pf-users") {
      const body = await signedJson(request, env);
      if (!body || !PANELS[body.feed]) return new Response("forbidden", { status: 403 });
      return json({ users: await pfUsers(env, body.feed) });
    }
    if (request.method === "POST" && url.pathname === "/pf-panel") {
      const body = await signedJson(request, env);
      if (!body || !PANELS[body.feed]) return new Response("forbidden", { status: 403 });
      const res = await botPost(env, PANELS[body.feed].channel, pfPanel(body.feed));
      return json({ ok: res.ok, err: res.err, id: res.message?.id });
    }
    if (request.method === "POST" && url.pathname === "/lf-users") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      return json({ users: await lfUsers(env) });
    }
    if (request.method === "POST" && url.pathname === "/lf-panel") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      const res = await botPost(env, LF_CHANNEL, lfPanel());
      if (res.ok && body.pin !== false) {
        const m = res.message;
        if (m?.id) await fetch(`https://discord.com/api/v10/channels/${LF_CHANNEL}/pins/${m.id}`, { method: "PUT", headers: { Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` } });
      }
      return json({ ok: res.ok, err: res.err });
    }
    if (request.method === "POST" && url.pathname === "/notify") {
      return notify(request, env);
    }
    if (request.method === "POST" && url.pathname === "/apify-done") {
      return finishLookup(url, request, env);
    }
    if (request.method !== "POST") return new Response("Aurix stock bot is running.");
    const body = await request.text();
    if (!(await verify(request, body, env.DISCORD_PUBLIC_KEY))) return new Response("bad signature", { status: 401 });
    const interaction = JSON.parse(body);
    if (interaction.type === 1) return json({ type: 1 }); // PING
    if (interaction.type === 5 && interaction.data?.custom_id === "pf:clearance:stockgo") {
      if (!(await isAllowed(interaction, env))) return eph("🔒 Stock checks are a **Premium** perk. Grab Premium in #get-started.");
      const v = Object.fromEntries(interaction.data.components.map((r) => [r.components[0].custom_id, String(r.components[0].value || "").trim()]));
      const fake = { ...interaction, data: { ...interaction.data, options: [
        { name: "product", value: v.product }, { name: "store", value: storeFromText(v.store) }, ...(v.zip ? [{ name: "zip", value: v.zip }] : []) ] } };
      ctx.waitUntil(startLookup(fake, env, url.origin));
      return json({ type: 5, data: { flags: 64 } });
    }
    if ((interaction.type === 3 || interaction.type === 5) && String(interaction.data?.custom_id || "").startsWith("pf:")) {
      return handlePanel(interaction, env);
    }
    if ((interaction.type === 3 || interaction.type === 5) && String(interaction.data?.custom_id || "").startsWith("lf:")) {
      return handleLocalFlips(interaction, env);
    }
    if (interaction.type === 2 && interaction.data.name === "alerts") {
      return handleAlerts(interaction, env);
    }
    if (interaction.type === 2 && interaction.data.name === "price") {
      ctx.waitUntil(startPrice(interaction, env, url.origin));
      return json({ type: 5 });
    }
    if (interaction.type === 2 && interaction.data.name === "stock") {
      ctx.waitUntil(startLookup(interaction, env, url.origin));
      return json({ type: 5 });
    }
    return json({ type: 4, data: { content: "Unknown command." } });
  },
};
