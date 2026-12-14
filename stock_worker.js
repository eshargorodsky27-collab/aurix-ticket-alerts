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
//   PREMIUM_ROLE_NAME    optional plain text, default "Premium": who may use /alerts and /watch
//   WATCH_THREAD_CHANNEL optional plain text: channel for private watchlist threads when a member's
//                        DMs are closed (default #settings)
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

// /watch: a personal watchlist. Each member names an item and the most they'd pay; when any
// feed posts a match (price errors included) the bot DMs them the moment it posts, with a line
// saying which watch it matched. If their DMs are closed it uses a private thread instead.
// KV "watch" = { userId: { name, dm, thread, paused, items: [{ q, max, feed, store, newOnly, at }] } }
const MAX_WATCHES = 10;
const WATCH_FEEDS = Object.fromEntries(Object.entries(FEEDS).filter(([k]) => k !== "any"));
const WATCH_CMD = {
  name: "watch",
  description: "Your watchlist: get a DM the moment an item you want shows up at your price",
  dm_permission: false,
  options: [
    { type: 1, name: "add", description: "Watch for an item, e.g. rtx 5080 under 1100", options: [
      { type: 3, name: "item", description: "What you want, e.g. rtx 5080, pokemon 151 etb, ps5 slim. Commas = any of", required: true, max_length: 80 },
      { type: 10, name: "max_price", description: "The most you'd pay ($)", required: false, min_value: 1, max_value: 100000 },
      { type: 3, name: "category", description: "Only from one feed (default: every feed)", required: false,
        choices: Object.entries(WATCH_FEEDS).map(([value, name]) => ({ name, value })) },
      { type: 3, name: "store", description: "Only from one store, e.g. Best Buy", required: false, max_length: 40 },
      { type: 5, name: "new_only", description: "Skip used, refurbished and open-box listings", required: false },
    ] },
    { type: 1, name: "list", description: "Show your watchlist" },
    { type: 1, name: "remove", description: "Remove one watch", options: [
      { type: 4, name: "number", description: "Watch number from /watch list", required: true, min_value: 1, max_value: MAX_WATCHES },
    ] },
    { type: 1, name: "pause", description: "Pause or resume all your watches" },
    { type: 1, name: "clear", description: "Remove every watch" },
  ],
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
const FLIP_CMD = {
  name: "flip",
  description: "Is it worth flipping? Real eBay sold prices, fees, shipping and your profit",
  dm_permission: false,
  options: [
    { type: 3, name: "item", description: "Exact model, e.g. ps5 slim disc, rtx 4070 super, dyson v15", required: true, max_length: 80 },
    { type: 10, name: "price", description: "What they're asking (USD)", required: true, min_value: 1, max_value: 50000 },
    { type: 3, name: "condition", description: "Condition of the one you'd buy (default used)", required: false,
      choices: [{ name: "Used", value: "used" }, { name: "New / sealed", value: "new" }] },
    { type: 10, name: "shipping", description: "Your shipping cost if you sell on eBay (default: estimated)", required: false, min_value: 0, max_value: 500 },
  ],
};
const PRICE_ACTOR = "caffein.dev~ebay-sold-listings";
const PRICE_PER_DAY = 8;          // lookups per member per day (each costs ~$0.06)
const RECAP_CHANNEL = "1579181490657300510"; // #wins

const COMMANDS = [{
  name: "track",
  description: "Track ticket prices for one event, by seating area",
  options: [
    { type: 1, name: "add", description: "Track an event, e.g. 76ers vs pistons", options: [
      { type: 3, name: "event", description: "Teams or artist (add the date if there are several), or a SeatGeek event link", required: true, max_length: 150 },
      { type: 3, name: "seats", description: "Which seats you care about (default: any)", required: false,
        choices: [{ name: "Any seat", value: "any" }, { name: "Floor / courtside / pit", value: "floor" }, { name: "Lower level", value: "lower" },
          { name: "Middle / club level", value: "middle" }, { name: "Upper level", value: "upper" }, { name: "Suites / boxes", value: "suite" }] },
      { type: 10, name: "max_price", description: "Ping me when a seat is at or under this price each, fees included ($)", required: false, min_value: 1 },
      { type: 4, name: "tickets", description: "How many seats together (default 2)", required: false, min_value: 1, max_value: 8 },
    ] },
    { type: 1, name: "list", description: "Show the events you track" },
    { type: 1, name: "remove", description: "Stop tracking one event", options: [
      { type: 4, name: "number", description: "Number from /track list", required: true, min_value: 1 },
    ] },
  ],
}, ALERT_CMD, WATCH_CMD, PRICE_CMD, FLIP_CMD, {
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
    return editReply(env, interaction.token, { content: "Add your ZIP once, like `/stock product:… zip:07722`, and I'll remember it. (Or set it on the #clearance panel.)" });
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
  const flip = interaction.data.name === "flip";
  const cond = ["new", "used"].includes(opts.condition) ? opts.condition : flip ? "used" : "any";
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
  if (flip) {
    cb.searchParams.set("a", String(Number(opts.price)));
    if (opts.shipping != null) cb.searchParams.set("s", String(Number(opts.shipping)));
  }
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
  await editReply(env, interaction.token, { content: flip
    ? `🧮 Checking if **${q}** at **$${Number(opts.price)}** is worth flipping (real ${cond} eBay sales, last 30 days)… about 20–40 seconds.`
    : `💵 Checking what **${q}** actually sold for on eBay (last 30 days)… about 20–40 seconds.` });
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
  if (p.get("a")) return finishFlip(env, token, q, cond, Number(p.get("a")), p.get("s"), sold);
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

// /flip: profit on one specific listing, priced only against sales in the same condition
function shipGuess(q) {
  const s = q.toLowerCase();
  if (/traeger|grill|snow ?blower|mower|cooler|yeti tundra|tv\b|monitor|desk|chair/.test(s)) return 60;
  if (/console|ps5|playstation|xbox|vitamix|kitchenaid|mixer|dyson|vacuum|combo kit|drill|saw|gpu|rtx|rx \d|graphics card|laptop|macbook/.test(s)) return 22;
  if (/driver|golf|lego|switch|steam deck|quest|headphones|airpods/.test(s)) return 15;
  if (/card|etb|booster|pokemon|sneaker|jordan|dunk|yeezy/.test(s)) return 12;
  return 15;
}
async function finishFlip(env, token, q, cond, ask, shipParam, sold) {
  const isNew = (r) => /^(new|brand new|new with|new other|new \()/i.test(String(r.condition || "")) || /\b(sealed|bnib|brand new|new in box)\b/i.test(r.title || "");
  const same = sold.filter((r) => (cond === "new" ? isNew(r) : !isNew(r)));
  if (same.length < 3) {
    await editReply(env, token, { content: `Only ${same.length} ${cond} eBay sale${same.length === 1 ? "" : "s"} of **${q}** in the last 30 days, not enough to price it fairly. Try the exact model name, or check with \`/price\`.` });
    return new Response("ok");
  }
  const pr = same.map((r) => r.soldPrice).sort((a, b) => a - b);
  const cut = pr.length >= 8 ? Math.floor(pr.length * 0.1) : 0; // drop odd outliers
  const t = pr.slice(cut, pr.length - cut);
  const med = t[Math.floor(t.length / 2)], low = t[Math.floor(t.length * 0.25)], high = t[Math.min(t.length - 1, Math.floor(t.length * 0.75))];
  const ship = shipParam != null && shipParam !== "" ? Number(shipParam) : shipGuess(q);
  const FEE = 0.1325; // eBay final value fee incl. payment processing, most categories
  const net = (sale) => sale * (1 - FEE) - ship;
  const profit = net(med) - ask, quick = net(low) - ask;
  const roi = profit / ask * 100;
  const maxBuy = Math.floor(net(med) - 40);
  const verdict = profit >= 40 && quick > 0 ? ["✅ Good flip", 0x22c55e] : profit > 0 ? ["🟡 Thin margin", 0xeab308] : ["❌ Pass", 0xef4444];
  const perDay = same.length / 30;
  const lines = [
    `**${verdict[0]}**: about **${usd(profit)} profit** (${roi.toFixed(0)}% return) if it sells at the typical price.`,
    "",
    `Asking: **${usd(ask)}** · Typical ${cond} sale: **${usd(med)}** (most between ${usd(low)} and ${usd(high)})`,
    `eBay fees ~13.25%: −${usd(med * FEE)} · Shipping: −${usd(ship)}${shipParam == null || shipParam === "" ? " (estimate)" : ""}`,
    `You'd net **${usd(net(med))}** → profit **${usd(profit)}** · quick sale at ${usd(low)}: ${usd(quick)}`,
    `Most you should pay for $40+ profit: **${maxBuy > 0 ? usd(maxBuy) : "not worth it at any price"}**`,
    `Demand: ${same.length} ${cond} sales in 30 days (${perDay >= 1 ? `~${perDay.toFixed(1)} a day` : `about ${Math.round(perDay * 7 * 10) / 10} a week`})`,
    "", "**Recent sales**",
    ...same.slice(0, 4).map((r) => `• [${usd(r.soldPrice)}](${r.url}) · ${String(r.title || "").slice(0, 55)}${r.soldDate ? ` · ${String(r.soldDate).slice(0, 10)}` : ""}`),
  ];
  await editReply(env, token, { content: "", embeds: [{
    title: `🧮 Flip check: ${q} at ${usd(ask)}`.slice(0, 250),
    url: `https://www.ebay.com/sch/i.html?_nkw=${encodeURIComponent(q)}&LH_Sold=1&LH_Complete=1&LH_ItemCondition=${cond === "new" ? 1000 : 3000}`,
    description: lines.join("\n").slice(0, 4000), color: verdict[1],
    thumbnail: same[0].thumbnailUrl ? { url: same[0].thumbnailUrl } : undefined,
    footer: { text: "Only same-condition eBay sales · Best Offer sales left out · test it in person and make sure it isn't stolen" },
  }] });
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

const eph = (content, extra = {}) => json({ type: 4, data: { content: extra.content || content, flags: 64, ...extra } });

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

const SEAT_NAMES = { any: "any seat", floor: "floor / courtside", lower: "lower level", middle: "middle / club level", upper: "upper level", suite: "suites / boxes" };
const TRACK_MAX = 3;

async function handleTrack(interaction, env) {
  if (!env.SUBS) return eph("Tracking isn't set up yet. Tell an admin.");
  const sub = interaction.data.options?.[0];
  const opts = Object.fromEntries((sub?.options || []).map((o) => [o.name, o.value]));
  const user = interaction.member?.user || interaction.user;
  if (!(await isAllowed(interaction, env))) return eph("🔒 Event tracking is for **Premium** members. Grab Premium in #join-premium.");
  const all = (await env.SUBS.get("tk:users", "json")) || {};
  const mine = all[user.id] || [];
  const line = (t, i) => `**${i + 1}.** ${t.q} · ${SEAT_NAMES[t.seats] || t.seats} · ${t.qty || 2} together${t.max ? ` · ping at $${t.max} or less` : ""}`;
  if (sub.name === "list") {
    return eph(mine.length ? "🎟️ **Events you track** (updates land in #ticket-prices):\n" + mine.map(line).join("\n") + "\n\nStop one with `/track remove number:<n>`."
      : "You aren't tracking any events. Try `/track add event:76ers vs pistons seats:Floor`.");
  }
  if (sub.name === "remove") {
    const n = Number(opts.number) - 1;
    if (!mine[n]) return eph("No event with that number. Check `/track list`.");
    const [gone] = mine.splice(n, 1);
    if (mine.length) all[user.id] = mine; else delete all[user.id];
    await env.SUBS.put("tk:users", JSON.stringify(all));
    return eph(`🗑️ Stopped tracking **${gone.q}**.`);
  }
  if (mine.length >= TRACK_MAX) return eph(`You can track ${TRACK_MAX} events at a time. Remove one with \`/track remove\` first.`);
  const q = String(opts.event || "").trim().slice(0, 150);
  if (q.length < 3) return eph("Tell me the event, e.g. `76ers vs pistons` or a SeatGeek event link.");
  mine.push({ q, seats: opts.seats || "any", max: opts.max_price || null, qty: opts.tickets || 2, at: Date.now() });
  all[user.id] = mine;
  await env.SUBS.put("tk:users", JSON.stringify(all));
  return eph(`🎟️ Tracking **${q}** (${SEAT_NAMES[opts.seats || "any"]}). The first price check posts in #ticket-prices within a few hours, then you're pinged when the price moves${opts.max_price ? ` or drops to $${opts.max_price}` : ""}. Tracking stops by itself after the event.`);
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

// ---------- /watch ----------
async function loadWatch(env) { return (await env.SUBS.get("watch", "json")) || {}; }
const money2 = (n) => "$" + Number(n).toLocaleString("en-US", { maximumFractionDigits: 2 });
function watchLine(w) {
  let t = `**${w.q}**`;
  if (w.max) t += ` under ${money2(w.max)}`;
  const extra = [w.feed ? WATCH_FEEDS[w.feed] || w.feed : "", w.store ? `at ${w.store}` : "", w.newOnly ? "new only" : ""].filter(Boolean);
  return extra.length ? `${t} (${extra.join(", ")})` : t;
}

async function openDM(env, uid) {
  const d = await fetch("https://discord.com/api/v10/users/@me/channels", {
    method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
    body: JSON.stringify({ recipient_id: uid }),
  });
  return d.ok ? (await d.json()).id : null;
}

async function handleWatch(interaction, env) {
  if (!env.SUBS) return eph("Watchlists aren't set up yet (the SUBS storage isn't connected). Tell an admin.");
  const sub = interaction.data.options?.[0];
  const opts = Object.fromEntries((sub?.options || []).map((o) => [o.name, o.value]));
  const user = interaction.member?.user || interaction.user;
  if (!(await isAllowed(interaction, env))) return eph("🔒 Watchlists are for **Premium** members. Grab Premium in #join-premium.");
  const all = await loadWatch(env);
  const mine = all[user.id] || { items: [] };
  const save = async () => {
    if (mine.items.length) all[user.id] = mine; else delete all[user.id];
    await env.SUBS.put("watch", JSON.stringify(all));
  };
  if (sub.name === "list") {
    if (!mine.items.length) return eph("Your watchlist is empty. Try `/watch add item: rtx 5080 max_price: 1100`.");
    return eph(`👀 **Your watchlist** (${mine.items.length}/${MAX_WATCHES})${mine.paused ? " · ⏸️ **paused**" : ""}\n` +
      mine.items.map((w, i) => `**${i + 1}.** ${watchLine(w)}`).join("\n") +
      "\n\nYou get a DM the moment a match posts in any Aurix channel, price errors included. Remove one with `/watch remove number:<n>`.");
  }
  if (sub.name === "clear") {
    mine.items = [];
    await save();
    return eph("🗑️ Your watchlist is cleared.");
  }
  if (sub.name === "remove") {
    const n = Number(opts.number) - 1;
    if (!mine.items[n]) return eph("No watch with that number. See `/watch list`.");
    const [gone] = mine.items.splice(n, 1);
    await save();
    return eph(`Removed: ${watchLine(gone)}`);
  }
  if (sub.name === "pause") {
    if (!mine.items.length) return eph("Your watchlist is empty, so there's nothing to pause.");
    mine.paused = !mine.paused;
    await save();
    return eph(mine.paused ? "⏸️ Your watchlist is paused. Run `/watch pause` again to turn it back on." : "▶️ Your watchlist is back on.");
  }
  if (sub.name === "add") {
    if (mine.items.length >= MAX_WATCHES) return eph(`You already have ${MAX_WATCHES} watches. Remove one with \`/watch remove\` first.`);
    const q = String(opts.item || "").trim().replace(/\s+/g, " ").slice(0, 80);
    if (q.replace(/[^a-z0-9]/gi, "").length < 2) return eph("Tell me the item, e.g. `rtx 5080` or `pokemon 151 etb`.");
    const w = { q, at: Date.now() };
    if (opts.max_price) w.max = Math.round(Number(opts.max_price) * 100) / 100;
    if (opts.category) w.feed = opts.category;
    if (opts.store) w.store = String(opts.store).trim().slice(0, 40);
    if (opts.new_only) w.newOnly = true;
    if (mine.items.some((x) => x.q.toLowerCase() === q.toLowerCase() && x.max === w.max && x.feed === w.feed && x.store === w.store))
      return eph("You're already watching that. See `/watch list`.");
    if (!mine.dm) mine.dm = await openDM(env, user.id);
    mine.items.push(w);
    mine.name = user.username;
    await save();
    return eph(`✅ Watching ${watchLine(w)}.\nYou'll get a **DM** the moment a match posts${mine.paused ? " (your watchlist is paused, so run `/watch pause` to turn it on)" : ""}. ` +
      "Keep DMs from server members on (server name → Privacy Settings); if they're off, the bot uses a private thread instead.");
  }
  return eph("Unknown option.");
}

const USED_RE = /\b(used|pre-?owned|refurb(ished)?|renewed|open[- ]box|for parts)\b/i;
function watchMatches(w, feed, it) {
  if (w.feed && w.feed !== feed) return false;
  if (w.max && !(it.price > 0 && it.price <= w.max)) return false;
  const text = `${it.title || ""} ${it.text || ""} ${it.extra || ""}`.toLowerCase();
  if (w.store && !text.includes(w.store.toLowerCase())) return false;
  if (w.newOnly && USED_RE.test(text)) return false;
  return w.q.toLowerCase().split(",").map((t) => t.trim().split(/\s+/).filter(Boolean)).filter((t) => t.length)
    .some((words) => words.every((wd) => text.includes(wd)));
}

// Send one watch alert: DM first; if the member's DMs are closed, a private thread in #settings
// that only they (and staff) can see. Returns how many Discord calls it used.
async function deliverWatch(env, uid, u, payload) {
  const H = { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` };
  let calls = 0;
  if (!u.dm && !u.thread) { u.dm = await openDM(env, uid); calls++; }
  if (u.dm) {
    const r = await fetch(`https://discord.com/api/v10/channels/${u.dm}/messages`, { method: "POST", headers: H, body: JSON.stringify(payload) });
    calls++;
    if (r.ok) return { calls, ok: true };
    if (r.status !== 403) return { calls, ok: false };
    u.dm = null; // DMs are closed: fall back to a private thread from now on
  }
  const parent = env.WATCH_THREAD_CHANNEL || SETTINGS_CHANNEL;
  if (!u.thread) {
    const t = await fetch(`https://discord.com/api/v10/channels/${parent}/threads`, {
      method: "POST", headers: H,
      body: JSON.stringify({ name: `👀 ${(u.name || "member").slice(0, 60)}'s watchlist`, type: 12, invitable: false, auto_archive_duration: 10080 }),
    });
    calls++;
    if (!t.ok) return { calls, ok: false };
    u.thread = (await t.json()).id;
    await fetch(`https://discord.com/api/v10/channels/${u.thread}/thread-members/${uid}`, { method: "PUT", headers: H });
    calls++;
  }
  const r = await fetch(`https://discord.com/api/v10/channels/${u.thread}/messages`, {
    method: "POST", headers: H,
    body: JSON.stringify({ ...payload, content: `<@${uid}> ${payload.content}`, allowed_mentions: { users: [uid] } }),
  });
  calls++;
  if (!r.ok && r.status === 404) u.thread = null; // thread was deleted: make a new one next time
  return { calls, ok: r.ok };
}

async function notifyWatches(env, feed, items, budget) {
  const all = await loadWatch(env);
  let sent = 0, used = 0, changed = false;
  for (const [uid, u] of Object.entries(all)) {
    if (u.paused || !u.items?.length) continue;
    const hits = [];
    for (const it of items) {
      const w = u.items.find((x) => watchMatches(x, feed, it));
      if (w) hits.push([it, w]);
    }
    if (!hits.length) continue;
    if (used + 4 > budget) break; // stay inside the Worker's request limit
    const embeds = hits.slice(0, 10).map(([it, w]) => ({
      title: String(it.title).slice(0, 250), url: it.url || undefined,
      description: [`👀 Matched your watch: ${watchLine(w)}`,
        [it.price ? `**$${Number(it.price).toFixed(2)}**` : "", it.pct ? `${Math.round(it.pct)}% off` : "", it.extra || ""].filter(Boolean).join(" · ")]
        .filter(Boolean).join("\n").slice(0, 400),
      color: it.color || 0x22c55e,
      thumbnail: it.image ? { url: it.image } : undefined,
      footer: { text: `Aurix · ${FEEDS[feed] || feed} · /watch list to change` },
    }));
    const before = `${u.dm}|${u.thread}`;
    const r = await deliverWatch(env, uid, u, { content: `👀 **Watchlist match${hits.length > 1 ? "es" : ""}**`, embeds });
    used += r.calls;
    if (r.ok) sent++;
    if (`${u.dm}|${u.thread}` !== before) changed = true;
  }
  if (changed) await env.SUBS.put("watch", JSON.stringify(all));
  return { sent, used };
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
  // watchlists go first: they're the members' own picks and price errors are time-critical
  const w = await notifyWatches(env, feed, items, 30).catch((e) => { console.log("watch error", e && e.stack); return { sent: 0, used: 0 }; });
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
    if (sent + w.used >= 40) break; // stay inside the Worker's request limit
    const r = await fetch(`https://discord.com/api/v10/channels/${u.dm}/messages`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
      body: JSON.stringify({ content: `🔔 **${hits.length} new match${hits.length > 1 ? "es" : ""}** for your alerts`, embeds }),
    });
    if (r.ok) sent++;
  }
  return json({ sent, watch: w.sent });
}

// ---------- Local flips: per-member area + filters (buttons on a pinned panel) ----------
// KV "lf:users" = { userId: { zip, place, lat, lon, miles, cats: [...], minProfit, paused } }
const LF_CATS = [
  { value: "gpu", label: "Graphics cards", description: "RTX 4090, 4080, 4070, 3080" },
  { value: "console", label: "Consoles", description: "PS5, Xbox Series X, Switch OLED" },
  { value: "handheld", label: "Handhelds & VR", description: "Steam Deck OLED, Meta Quest 3" },
  { value: "tools", label: "Power tools", description: "Milwaukee, DeWalt, Festool" },
  { value: "home", label: "Home", description: "Dyson, KitchenAid, Vitamix" },
  { value: "outdoor", label: "Outdoor", description: "YETI, Traeger, snowblowers, EGO" },
  { value: "golf", label: "Golf", description: "TaylorMade + Callaway drivers" },
  { value: "lego", label: "LEGO (sealed)", description: "Exact set number" },
  { value: "pokemon", label: "Pokémon (sealed)", description: "ETBs + booster boxes" },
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
  const toks = text.split(/[^a-z0-9]+/).filter(Boolean);
  // each word of a phrase must appear, allowing a typo or two in longer words (e.g. "dewlat" still finds "dewalt")
  const hasWord = (w) => text.includes(w) || (matchLimit(w) > 0 && toks.some((t) => Math.abs(t.length - w.length) <= 2 && lev(t, w) <= matchLimit(w)));
  const has = (phrase) => phrase.split(/\s+/).filter(Boolean).every(hasWord);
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

// ---------- #settings: one place for location + everything a member wants pings for ----------
// Master profile in KV "prof:<uid>"; applyProfile() fans it out to the per-feed stores the
// feeds already match against (lf:users, pf:<feed>). Typos are corrected on save (fixText) and
// near-misses still match at ping time (fuzzy matching in pfMatch).
const WANTS = [
  { value: "lf:gpu", group: "local", label: "Local flips · GPUs", desc: "RTX 4090/4080/4070/3080 on Marketplace under eBay value", emoji: "🖥️" },
  { value: "lf:console", group: "local", label: "Local flips · Consoles", desc: "PS5, Xbox Series X, Switch OLED", emoji: "🎮" },
  { value: "lf:handheld", group: "local", label: "Local flips · Handhelds & VR", desc: "Steam Deck OLED, Meta Quest 3", emoji: "🕹️" },
  { value: "lf:tools", group: "local", label: "Local flips · Power tools", desc: "Milwaukee + DeWalt combo kits, Festool", emoji: "🛠️" },
  { value: "lf:home", group: "local", label: "Local flips · Home", desc: "Dyson vacuums, KitchenAid mixers, Vitamix", emoji: "🏠" },
  { value: "lf:outdoor", group: "local", label: "Local flips · Outdoor", desc: "YETI coolers, Traeger grills, snowblowers, EGO mowers", emoji: "🌲" },
  { value: "lf:golf", group: "local", label: "Local flips · Golf", desc: "TaylorMade + Callaway drivers", emoji: "⛳" },
  { value: "lf:lego", group: "local", label: "Local flips · LEGO (sealed)", desc: "Sealed sets, priced by exact set number", emoji: "🧱" },
  { value: "lf:pokemon", group: "local", label: "Local flips · Pokémon (sealed)", desc: "Sealed ETBs + booster boxes with a real listed price", emoji: "🎴" },
  { value: "pokemon", group: "stores", label: "Pokémon TCG near me", desc: "ETBs, booster bundles and card deals near you", emoji: "🎴" },
  { value: "clearance", group: "stores", label: "Clearance near me", desc: "Home Depot + Target clearance near you (your keywords)", emoji: "🏷️" },
  { value: "restocks", group: "stores", label: "Restocks near me", desc: "What you list in Keywords, back in stock near you", emoji: "🔄" },
  { value: "errors", group: "online", label: "Price errors", desc: "Items priced way too low by mistake", emoji: "🚨" },
  { value: "amazon", group: "online", label: "Amazon deals", desc: "Only deals matching your Amazon keywords", emoji: "🛒" },
  { value: "gpu", group: "online", label: "GPU deals online", desc: "Graphics card deals online", emoji: "💻" },
  { value: "sneakers", group: "online", label: "Sneaker drops + deals", desc: "Hyped releases with resale value + sneaker deals", emoji: "👟" },
  { value: "lego", group: "online", label: "LEGO deals", desc: "LEGO sets on sale online (great for flipping retired sets)", emoji: "🧱" },
  { value: "freebies", group: "online", label: "Freebies", desc: "Free samples and $0 deals", emoji: "🎁" },
  { value: "flights", group: "online", label: "Flight deals", desc: "Cheap fares from your home airports", emoji: "✈️" },
];
// Groups hidden from members for now (their saved picks are kept). Local flips is paused.
const HIDDEN_GROUPS = new Set(["local"]);
const shownWants = () => WANTS.filter((o) => !HIDDEN_GROUPS.has(o.group));
const WANT_GROUPS = [
  { id: "local", placeholder: "📍 Local flips near me (Facebook Marketplace)" },
  { id: "stores", placeholder: "🏬 Stores near me (Pokémon, clearance, restocks)" },
  { id: "online", placeholder: "🔥 Online deals (price errors, Amazon, GPUs, sneakers, flights)" },
];
function wantPicker(p, note = "") {
  const want = new Set(p.want || []);
  const picked = shownWants().filter((o) => want.has(o.value));
  const rows = WANT_GROUPS.filter((g) => !HIDDEN_GROUPS.has(g.id)).map((g) => {
    const opts = WANTS.filter((o) => o.group === g.id);
    const n = opts.filter((o) => want.has(o.value)).length;
    return { type: 1, components: [{ type: 3, custom_id: `set:wantsave:${g.id}`, min_values: 0, max_values: opts.length,
      placeholder: n ? `${g.placeholder.split(" (")[0]}: ${n} on` : g.placeholder,
      options: opts.map((o) => ({ label: o.label, value: o.value, description: o.desc, emoji: { name: o.emoji }, default: want.has(o.value) })) }] };
  });
  rows.push({ type: 1, components: [
    { type: 2, style: 3, custom_id: "set:wantall", label: "Everything", emoji: { name: "✅" } },
    { type: 2, style: 2, custom_id: "set:wantnone", label: "Clear all", emoji: { name: "🧹" } },
  ] });
  const needLoc = picked.some((o) => o.group !== "online") && !p.zip;
  const content = [
    "**🔔 What should Aurix ping you for?**",
    "Open each menu and tick what you want. It saves as soon as you close a menu.",
    "",
    picked.length ? `**On (${picked.length}):** ${picked.map((o) => `${o.emoji} ${o.label}`).join(" · ")}` : "**On:** nothing yet",
    needLoc ? "⚠️ Set your **📍 Location** so the nearby ones can find you." : "",
    note,
  ].filter(Boolean).join("\n");
  return { content, components: rows };
}
const PING_FEEDS = new Set(["flights", "amazon", "clearance", "restocks", "pokemon", "gpu", "sneakers", "errors", "freebies", "lego"]);
const VOCAB = ("dewalt milwaukee ryobi makita bosch craftsman ridgid husky kobalt stanley yeti weber traeger blackstone grill grills " +
  "christmas halloween lights tools drill impact saw mower trimmer blower snowblower generator compressor vacuum dyson shark roomba " +
  "kitchenaid ninja instant keurig nespresso vitamix airpods iphone ipad macbook apple watch samsung galaxy pixel sony bose beats " +
  "headphones speaker tv television monitor laptop playstation ps5 xbox nintendo switch steam deck oled meta quest rtx radeon nvidia " +
  "graphics card gpu pokemon tcg booster elite trainer box etb pack bundle collection tin lego technic starwars marvel funko jordan nike " +
  "adidas yeezy dunk samba balance asics converse vans hoka stanley cup tumbler toys games console controller penny hidden clearance " +
  "final markdown camera gopro drone dji printer ink garmin fitbit kindle echo ring nest arlo tesla bike scooter").split(" ");
const CITY_AIRPORT = { newark: "EWR", "new york": "NYC", nyc: "NYC", manhattan: "NYC", brooklyn: "NYC", queens: "NYC", philly: "PHL",
  philadelphia: "PHL", boston: "BOS", dc: "DCA", washington: "DCA", baltimore: "BWI", laguardia: "LGA", jfk: "JFK", kennedy: "JFK" };

function lev(a, b) {
  const d = Array.from({ length: a.length + 1 }, (_, i) => [i, ...Array(b.length).fill(0)]);
  for (let j = 1; j <= b.length; j++) d[0][j] = j;
  for (let i = 1; i <= a.length; i++) for (let j = 1; j <= b.length; j++) {
    d[i][j] = Math.min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) d[i][j] = Math.min(d[i][j], d[i - 2][j - 2] + 1);
  }
  return d[a.length][b.length];
}
const typoLimit = (w) => (w.length >= 8 ? 2 : w.length >= 4 ? 1 : 0);
const matchLimit = (w) => (w.length >= 9 ? 2 : w.length >= 6 ? 1 : 0); // stricter at ping time: "lego" must not match "logo"
function fixWord(w, fixes) {
  if (!w || /\d/.test(w) || VOCAB.includes(w) || typoLimit(w) === 0) return w;
  if (VOCAB.includes(w.replace(/e?s$/, ""))) return w; // plural of a known word ("cards", "grills") is fine
  let best = null, bestD = 99;
  for (const v of VOCAB) {
    if (Math.abs(v.length - w.length) > 2) continue;
    const dd = lev(w, v);
    if (dd < bestD) { best = v; bestD = dd; }
  }
  if (best && bestD <= typoLimit(w)) { if (best !== w) fixes.push(`${w} → ${best}`); return best; }
  return w;
}
// "dewlat, pokemn cards" -> ["dewalt", "pokemon cards"], recording what was fixed
function fixList(s, fixes) {
  return String(s || "").toLowerCase().replace(/[;\n|/]+/g, ",").split(",")
    .map((p) => p.replace(/[^a-z0-9 .'&+-]/g, " ").split(/\s+/).filter(Boolean).map((w) => fixWord(w, fixes)).join(" "))
    .filter(Boolean).slice(0, 25);
}
function fixAirports(s, fixes) {
  const out = [];
  for (const raw of String(s || "").split(/[,;/]+|\s+and\s+/i).map((x) => x.trim()).filter(Boolean)) {
    const up = raw.toUpperCase().replace(/[^A-Z]/g, "");
    const low = raw.toLowerCase().trim();
    if (AIRPORTS[up]) { out.push(up); continue; }
    if (CITY_AIRPORT[low]) { fixes.push(`${raw} → ${CITY_AIRPORT[low]}`); out.push(CITY_AIRPORT[low]); continue; }
    let hit = null;
    for (const [code, names] of Object.entries(AIRPORTS)) {
      if (names.some((n) => n.length >= 4 && lev(low, n) <= typoLimit(n))) { hit = code; break; }
    }
    if (!hit) for (const [city, code] of Object.entries(CITY_AIRPORT)) if (city.length >= 4 && lev(low, city) <= typoLimit(city)) { hit = code; break; }
    if (!hit && up.length === 3) {
      const near = Object.keys(AIRPORTS).filter((c) => c.length === 3 && lev(up, c) === 1);
      hit = near.length === 1 ? near[0] : up; // one letter off a known airport: fix it; otherwise keep the code as typed
    }
    if (hit) { if (hit !== up) fixes.push(`${raw} → ${hit}`); out.push(hit); }
  }
  return [...new Set(out)].slice(0, 6);
}
function fixZip(s, fixes) {
  const dgt = String(s || "").replace(/\D/g, "");
  if (dgt.length === 5) return dgt;
  if (dgt.length === 4 || dgt.length === 3) { const z = dgt.padStart(5, "0"); fixes.push(`${s} → ${z} (leading zeros)`); return z; }
  if (dgt.length > 5) { const z = dgt.slice(0, 5); fixes.push(`${s} → ${z}`); return z; }
  return "";
}
const firstNum = (s) => { const m = String(s || "").match(/\d+(\.\d+)?/); return m ? Number(m[0]) : null; };

async function getProfile(env, uid) {
  const p = await env.SUBS.get(`prof:${uid}`, "json");
  if (p) return p;
  // first visit: import anything they set on the old per-channel panels
  const lf = ((await env.SUBS.get("lf:users", "json")) || {})[uid];
  const pc = {};
  for (const f of ["clearance", "amazon", "flights"]) pc[f] = (await pfUsers(env, f))[uid];
  const loc = lf?.zip ? lf : pc.clearance?.zip ? pc.clearance : null;
  return {
    zip: loc?.zip, place: loc?.place, lat: loc?.lat, lon: loc?.lon, miles: loc?.miles || 25,
    want: [...(lf ? (lf.cats?.length ? lf.cats : ["gpu", "console", "handheld", "apple"]).map((c) => `lf:${c}`) : []),
      ...["clearance", "amazon", "flights"].filter((f) => pc[f])],
    kw: { amazon: pc.amazon?.kw || [], clearance: pc.clearance?.kw || [], restocks: [] },
    pct: pc.amazon?.pct || pc.clearance?.pct, minProfit: lf?.minProfit ?? 40,
    airports: pc.flights?.airports || [], dest: pc.flights?.dest || [], flightMax: pc.flights?.max, paused: false,
  };
}
async function applyProfile(env, uid, p) {
  p.want = (p.want || []).filter((v) => WANTS.some((o) => o.value === v)); // drop retired options (e.g. Apple)
  await env.SUBS.put(`prof:${uid}`, JSON.stringify(p));
  if (p.zip) await env.SUBS.put(`zip:${uid}`, p.zip);
  const loc = p.lat != null ? { zip: p.zip, place: p.place, lat: p.lat, lon: p.lon, miles: p.miles } : {};
  const want = new Set(p.want || []);
  // local flips
  const lf = (await env.SUBS.get("lf:users", "json")) || {};
  const cats = [...want].filter((x) => x.startsWith("lf:")).map((x) => x.slice(3));
  if (cats.length && p.lat != null) lf[uid] = { ...loc, miles: Math.min(p.miles || 25, 100), cats, minProfit: p.minProfit ?? 40, paused: !!p.paused, at: Date.now() };
  else delete lf[uid];
  await env.SUBS.put("lf:users", JSON.stringify(lf));
  // every other feed
  const per = {
    clearance: { ...loc, kw: p.kw?.clearance || [], pct: p.pct, max: p.max },
    restocks: { ...loc, kw: p.kw?.restocks || [] },
    pokemon: { ...loc }, gpu: {}, sneakers: {}, errors: {}, freebies: {}, lego: {},
    amazon: { kw: p.kw?.amazon || [], pct: p.pct, max: p.max },
    flights: { airports: p.airports || [], dest: p.dest || [], max: p.flightMax },
  };
  for (const [feed, entry] of Object.entries(per)) {
    const users = await pfUsers(env, feed);
    const ok = want.has(feed) && (feed !== "flights" || (p.airports || []).length) && (feed !== "restocks" || (p.kw?.restocks || []).length);
    if (ok) users[uid] = { ...entry, paused: !!p.paused, at: Date.now() };
    else delete users[uid];
    await env.SUBS.put(`pf:${feed}`, JSON.stringify(users));
  }
}
function profileSummary(p) {
  const W = (v) => WANTS.find((x) => x.value === v);
  p = { ...p, want: (p.want || []).filter((v) => !HIDDEN_GROUPS.has(W(v)?.group)) }; // hidden picks stay saved, not shown
  const lines = [];
  lines.push(p.zip ? `📍 **${p.place || p.zip}** (${p.zip}) · within **${p.miles} mi**` : "📍 Location: **not set** (tap 📍 Location)");
  lines.push(`🔔 Pinging you for: ${(p.want || []).length ? p.want.map((v) => { const o = W(v); return o ? `${o.emoji} ${o.label}` : v; }).join(", ") : "**nothing yet** (tap 🔔 What to ping me for)"}`);
  if (p.kw?.amazon?.length) lines.push(`🛒 Amazon: ${p.kw.amazon.join(", ")}`);
  if (p.kw?.clearance?.length) lines.push(`🏷️ Clearance: ${p.kw.clearance.join(", ")}`);
  if (p.kw?.restocks?.length) lines.push(`🔄 Restocks: ${p.kw.restocks.join(", ")}`);
  if (p.pct) lines.push(`📉 At least ${p.pct}% off (Amazon + clearance)`);
  if ((p.want || []).some((v) => v.startsWith("lf:"))) lines.push(`💰 Local flips: at least $${p.minProfit ?? 40} profit`);
  if ((p.airports || []).length) lines.push(`✈️ From ${p.airports.map((a) => a.toUpperCase()).join(", ")}${p.dest?.length ? ` to ${p.dest.join(", ")}` : ""}${p.flightMax ? ` under $${p.flightMax}` : ""}`);
  const warn = [];
  if ((p.want || []).some((v) => v.startsWith("lf:") || v === "clearance" || v === "restocks" || v === "pokemon") && !p.zip) warn.push("set your 📍 location so nearby deals can find you");
  if ((p.want || []).includes("flights") && !(p.airports || []).length) warn.push("add your ✈️ airports");
  if ((p.want || []).includes("restocks") && !(p.kw?.restocks || []).length) warn.push("add 🔎 restock keywords");
  if (warn.length) lines.push(`⚠️ To finish: ${warn.join("; ")}`);
  const dl = DELIV.find((o) => o.value === (p.deliv || "ping"));
  const qt = QUIET.find((o) => o.value === (p.quiet || "off"));
  const cp = p.cap == null ? DEFAULT_CAP : Number(p.cap);
  lines.push(`${dl.emoji} ${dl.label}${p.quiet && p.quiet !== "off" ? ` · 🌙 quiet ${qt.label}` : ""}${cp > 0 && p.deliv !== "digest" ? ` · 🚦 up to ${cp} pings a day` : ""}`);
  lines.push(p.paused ? "⏸ All pings **paused**" : "🔔 Pings **on**");
  return lines.join("\n");
}
function settingsPanel() {
  return {
    embeds: [{ title: "⚙️ Your Aurix settings", color: 0x5865f2, description: [
      "Set this up once and Aurix @pings you **only** for deals near you that you actually want, in every channel.",
      "", "**1. 📍 Location**: your ZIP and how far you'll drive (clearance, restocks, Pokémon, `/stock`)",
      "**2. 🔔 What to ping me for**: pick the channels and categories you care about",
      "**3. 🔎 Keywords & limits**: what you shop for, min % off, min flip profit",
      "**4. ✈️ Flights**: home airports and where you want to go",
      "**5. 📬 Pings or DMs**: get deals by DM, set quiet hours, cap your daily pings, or get one digest a day", "",
      "Typos are fine: `dewlat`, `pokemn`, `newark` and `7722` all get fixed for you.",
      "Only you can see your settings. **⏸ Pause** stops all pings without losing anything.",
    ].join("\n") }],
    components: [
      { type: 1, components: [
        { type: 2, style: 1, custom_id: "set:loc", label: "Location", emoji: { name: "📍" } },
        { type: 2, style: 1, custom_id: "set:want", label: "What to ping me for", emoji: { name: "🔔" } },
        { type: 2, style: 1, custom_id: "set:kw", label: "Keywords & limits", emoji: { name: "🔎" } },
        { type: 2, style: 1, custom_id: "set:fly", label: "Flights", emoji: { name: "✈️" } },
      ] },
      { type: 1, components: [
        { type: 2, style: 1, custom_id: "set:deliv", label: "Pings or DMs", emoji: { name: "📬" } },
        { type: 2, style: 2, custom_id: "set:me", label: "My settings", emoji: { name: "📋" } },
        { type: 2, style: 2, custom_id: "set:pause", label: "Pause / resume", emoji: { name: "⏸️" } },
        { type: 2, style: 3, custom_id: "pf:clearance:stock", label: "Check stock near me", emoji: { name: "📦" } },
        { type: 2, style: 4, custom_id: "set:reset", label: "Reset", emoji: { name: "🗑️" } },
      ] },
    ],
  };
}
async function handleSettings(interaction, env) {
  if (!(await isAllowed(interaction, env))) return eph("🔒 Personal pings are a **Premium** perk. Grab Premium in #get-started.");
  const uid = interaction.member?.user?.id || interaction.user?.id;
  const action = String(interaction.data.custom_id).split(":")[1];
  const p = await getProfile(env, uid);
  const field = (id, label, value, ph, max, req = false, long = false) => ({ type: 1, components: [{
    type: 4, custom_id: id, label, style: long ? 2 : 1, required: req, max_length: max, placeholder: ph,
    value: value != null && String(value) !== "" ? String(value).slice(0, max) : undefined }] });
  const vals = () => Object.fromEntries(interaction.data.components.map((r) => [r.components[0].custom_id, String(r.components[0].value || "").trim()]));
  const done = async (fixes, extra = "") => {
    await applyProfile(env, uid, p);
    return eph(`✅ Saved!${fixes.length ? `\n✏️ Fixed: ${fixes.join(" · ")}` : ""}\n\n${profileSummary(p)}${extra}`);
  };

  if (interaction.type === 3 && action === "loc") return json({ type: 9, data: { custom_id: "set:locsave", title: "Your location", components: [
    field("zip", "ZIP code", p.zip, "07722", 10, true), field("miles", "How far will you drive? (miles)", p.miles, "25", 6, true)] } });
  if (interaction.type === 5 && action === "locsave") {
    const v = vals(), fixes = [];
    const zip = fixZip(v.zip, fixes);
    if (!zip) return eph(`I couldn't read a ZIP from "${v.zip}". Use 5 digits, like 07722.`);
    const g = await fetch(`https://api.zippopotam.us/us/${zip}`).then((r) => (r.ok ? r.json() : null)).catch(() => null);
    const pl = g?.places?.[0];
    if (!pl) return eph(`ZIP **${zip}** doesn't exist. Double-check it.`);
    Object.assign(p, { zip, place: `${pl["place name"]}, ${pl["state abbreviation"]}`, lat: Number(pl.latitude), lon: Number(pl.longitude),
      miles: Math.max(5, Math.min(100, Math.round(firstNum(v.miles) || 25))) });
    return done(fixes, (p.want || []).length ? "" : "\n\nNext: tap **🔔 What to ping me for**.");
  }
  if (interaction.type === 3 && action === "want") return eph("", wantPicker(p));
  if (interaction.type === 3 && action === "wantsave") {
    const group = String(interaction.data.custom_id).split(":")[2];
    const inGroup = new Set(WANTS.filter((o) => o.group === group).map((o) => o.value));
    p.want = [...(p.want || []).filter((v) => !inGroup.has(v)), ...(interaction.data.values || [])];
    await applyProfile(env, uid, p);
    return json({ type: 7, data: wantPicker(p, "✅ Saved.") });
  }
  if (interaction.type === 3 && (action === "wantall" || action === "wantnone")) {
    p.want = action === "wantall" ? [...shownWants().map((o) => o.value), ...(p.want || []).filter((v) => v.startsWith("lf:"))]
      : (p.want || []).filter((v) => HIDDEN_GROUPS.has(WANTS.find((o) => o.value === v)?.group));
    await applyProfile(env, uid, p);
    return json({ type: 7, data: wantPicker(p, action === "wantall" ? "✅ Everything is on." : "🧹 All off.") });
  }
  if (interaction.type === 3 && action === "kw") return json({ type: 9, data: { custom_id: "set:kwsave", title: "Keywords & limits", components: [
    field("amazon", "Amazon: what are you shopping for?", (p.kw?.amazon || []).join(", "), "airpods, lego, ps5 controller", 300, false, true),
    field("clearance", "Clearance: what do you want? (blank = all)", (p.kw?.clearance || []).join(", "), "dewalt, grill, penny item", 300, false, true),
    field("restocks", "Restocks: items to watch near you", (p.kw?.restocks || []).join(", "), "pokemon etb, ps5, rtx 5090", 300, false, true),
    field("pct", "Minimum % off (Amazon + clearance)", p.pct, "40", 4),
    field("profit", "Local flips: minimum profit $", p.minProfit ?? 40, "40", 6)] } });
  if (interaction.type === 5 && action === "kwsave") {
    const v = vals(), fixes = [];
    p.kw = { amazon: fixList(v.amazon, fixes), clearance: fixList(v.clearance, fixes), restocks: fixList(v.restocks, fixes) };
    const pct = firstNum(v.pct); p.pct = pct ? Math.min(95, Math.round(pct)) : undefined;
    const prof = firstNum(v.profit); p.minProfit = prof != null ? Math.min(5000, Math.round(prof)) : 40;
    const add = [["amazon", p.kw.amazon.length], ["restocks", p.kw.restocks.length], ["clearance", p.kw.clearance.length]]
      .filter(([f, n]) => n && !(p.want || []).includes(f)).map(([f]) => f);
    p.want = [...new Set([...(p.want || []), ...add])]; // typing keywords = you want those pings
    return done(fixes);
  }
  if (interaction.type === 3 && action === "fly") return json({ type: 9, data: { custom_id: "set:flysave", title: "Flight deals", components: [
    field("airports", "Home airports (codes or cities)", (p.airports || []).join(", "), "EWR, JFK or Newark, Philly", 80, true),
    field("dest", "Where to? (optional, comma separated)", (p.dest || []).join(", "), "Japan, Europe, Miami", 200, false, true),
    field("max", "Max round-trip price $ (optional)", p.flightMax, "450", 6)] } });
  if (interaction.type === 5 && action === "flysave") {
    const v = vals(), fixes = [];
    p.airports = fixAirports(v.airports, fixes);
    if (!p.airports.length) return eph(`I couldn't find an airport in "${v.airports}". Try codes like EWR, JFK, PHL or a city like Newark.`);
    p.dest = fixList(v.dest, fixes); p.flightMax = firstNum(v.max) || undefined;
    p.want = [...new Set([...(p.want || []), "flights"])];
    return done(fixes);
  }
  if (interaction.type === 3 && action === "me") return eph(profileSummary(p));
  if (interaction.type === 3 && action === "deliv") return eph("", delivPicker(p));
  if (interaction.type === 3 && (action === "delivsave" || action === "quietsave" || action === "capsave")) {
    const v = String(interaction.data.values?.[0] || "");
    if (action === "delivsave" && DELIV.some((o) => o.value === v)) p.deliv = v;
    if (action === "quietsave" && QUIET.some((o) => o.value === v)) p.quiet = v;
    if (action === "capsave" && CAPS.some((o) => o.value === v)) p.cap = Number(v);
    await applyProfile(env, uid, p);
    return json({ type: 7, data: delivPicker(p, "✅ Saved.") });
  }
  if (interaction.type === 3 && action === "pause") { p.paused = !p.paused; await applyProfile(env, uid, p); return eph(p.paused ? "⏸ All pings paused. Tap again to resume." : "🔔 Pings resumed."); }
  if (interaction.type === 3 && action === "reset") {
    const blank = { want: [], kw: {}, airports: [], dest: [], paused: false };
    await applyProfile(env, uid, blank);
    await env.SUBS.delete(`prof:${uid}`);
    return eph("🗑️ All your settings are cleared.");
  }
  return eph("Unknown button.");
}

// ---- Reliable scheduling ----
// GitHub's own cron often skips or delays runs, so a Cloudflare cron trigger (every 15 min)
// starts the GitHub workflows instead. Needs the GH_TOKEN secret (fine-grained token,
// this repo only, Actions: read and write). Times are UTC.
const GH_REPO = "eshargorodsky27-collab/aurix-ticket-alerts";
// Deal feeds are hidden from members while the server is sports-only: nothing is scheduled until this is false.
const FEEDS_PAUSED = true;
function dueWorkflows(d) {
  if (FEEDS_PAUSED) return [];
  const m = d.getUTCMinutes(), h = d.getUTCHours(), dow = d.getUTCDay(), day = d.getUTCDate();
  const q = Math.floor(m / 15) * 15; // tick: 0, 15, 30, 45
  const runs = [["alerts.yml", {}]];                                    // presales every 15 min
  if (q === 45) runs.push(["hotdeals.yml", {}]);                        // hourly
  if (q === 15) runs.push(["travel.yml", {}]);                          // hourly
  if (q === 15 && (h <= 2 || h >= 13)) runs.push(["deal-feeds.yml", { feed: "restocks" }]); // 8 AM-10 PM ET
  if (q === 45 && h === 13) runs.push(["deal-feeds.yml", { feed: "clearance" }]);           // daily
  if (q === 30 && (h >= 12 || h <= 4)) runs.push(["localflips.yml", {}]);                 // hourly, ~7 AM-11 PM ET
  if (q === 30 && h === 14 && day % 2 === 0) runs.push(["drops.yml", { which: "all" }]);    // every other day
  if (q === 0 && h === 15 && (dow === 1 || dow === 4)) runs.push(["flip.yml", {}]);         // Mon + Thu
  if (q === 0 && h % 3 === 0) runs.push(["extras.yml", {}]);                                // every 3 hours: bonuses, settlements, auctions, movers
  if (q === 0 && h === 23 && dow === 0) runs.push(["recap.yml", { dry_run: "false" }]);     // Sunday 7 PM ET
  return runs;
}

// ---- delivery: ping in the channel, DM, or both; quiet hours ----
const DELIV = [
  { value: "ping", label: "Ping me in the channel", emoji: "🔔" },
  { value: "dm", label: "DM me instead (no channel pings)", emoji: "📬" },
  { value: "both", label: "Both: ping and DM", emoji: "🔁" },
  { value: "digest", label: "Daily digest: one DM at 6 PM, no pings", emoji: "🗞️" },
];
const CAPS = [
  { value: "0", label: "No daily limit" },
  { value: "5", label: "Up to 5 pings a day" },
  { value: "10", label: "Up to 10 pings a day" },
  { value: "20", label: "Up to 20 pings a day" },
  { value: "40", label: "Up to 40 pings a day" },
];
const DEFAULT_CAP = 20; // members who never chose: extra deals roll into the evening digest
const QUIET = [
  { value: "off", label: "No quiet hours" },
  { value: "22-7", label: "10 PM to 7 AM" },
  { value: "23-7", label: "11 PM to 7 AM" },
  { value: "0-8", label: "Midnight to 8 AM" },
  { value: "21-9", label: "9 PM to 9 AM" },
  { value: "23-9", label: "11 PM to 9 AM" },
];
function tzFor(p) {
  const lon = p?.lon;
  if (lon == null) return "America/New_York";
  return lon > -87.5 ? "America/New_York" : lon > -101.5 ? "America/Chicago" : lon > -114.5 ? "America/Denver" : lon > -130 ? "America/Los_Angeles" : lon > -150 ? "America/Anchorage" : "Pacific/Honolulu";
}
function inQuiet(p, now = new Date()) {
  if (!p?.quiet || p.quiet === "off") return false;
  const [s, e] = p.quiet.split("-").map(Number);
  const h = Number(new Intl.DateTimeFormat("en-US", { hour: "numeric", hourCycle: "h23", timeZone: tzFor(p) }).format(now));
  return s < e ? h >= s && h < e : h >= s || h < e;
}
function localDay(p, now = new Date()) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: tzFor(p) }).format(now);
}
function localHour(p, now = new Date()) {
  return Number(new Intl.DateTimeFormat("en-US", { hour: "numeric", hourCycle: "h23", timeZone: tzFor(p) }).format(now));
}
// item = { t: title, u: url } of the deal being sent, so capped/digest members still get it later
async function toDigest(env, id, item) {
  if (!env.SUBS || !item?.t) return;
  const q = ((await env.SUBS.get(`dg:${id}`, "json")) || []).filter((r) => r.x > Date.now() - 48 * 3600e3);
  if (q.some((r) => r.t === item.t)) return;
  q.push({ t: String(item.t).slice(0, 180), u: String(item.u || "").slice(0, 400), x: Date.now() });
  await env.SUBS.put(`dg:${id}`, JSON.stringify(q.slice(-40)), { expirationTtl: 3 * 86400 });
}
async function delivery(env, ids, item) {
  const ping = [], dm = [];
  const key = item?.t ? String(item.t).slice(0, 60) : "";
  for (const id of [...new Set(ids.map(String))].filter((x) => /^\d{15,22}$/.test(x)).slice(0, 50)) {
    const p = (env.SUBS && (await env.SUBS.get(`prof:${id}`, "json"))) || {};
    if (inQuiet(p)) continue; // quiet hours: no ping, no DM (the deal is still in the channel)
    const m = p.deliv || "ping";
    if (m === "digest") { await toDigest(env, id, item); continue; }
    const cap = p.cap == null ? DEFAULT_CAP : Number(p.cap);
    if (cap > 0 && env.SUBS) {
      const day = localDay(p);
      let c = (await env.SUBS.get(`pc:${id}`, "json")) || {};
      if (c.d !== day) c = { d: day, n: 0, k: [] };
      if (!key || !c.k.includes(key)) {       // the same deal can be checked twice (match, then post): count it once
        if (c.n >= cap) { await toDigest(env, id, item); continue; }
        c.n += 1; if (key) c.k = [...c.k, key].slice(-60);
        await env.SUBS.put(`pc:${id}`, JSON.stringify(c), { expirationTtl: 2 * 86400 });
      }
    }
    if (m !== "dm") ping.push(id);
    if (m !== "ping") dm.push(id);
  }
  return { ping, dm };
}
// once an hour: members whose local time is 6 PM get one DM listing what they skipped or saved up
async function sendDigests(env, now = new Date()) {
  if (!env.SUBS) return "no kv";
  let sent = 0, cursor;
  do {
    const page = await env.SUBS.list({ prefix: "dg:", cursor });
    for (const k of page.keys) {
      const id = k.name.slice(3);
      const p = (await env.SUBS.get(`prof:${id}`, "json")) || {};
      if (localHour(p, now) !== 18) continue;
      const q = (await env.SUBS.get(k.name, "json")) || [];
      await env.SUBS.delete(k.name);
      if (!q.length || p.paused) continue;
      const lines = q.slice(-20).map((r) => (r.u ? `• [${r.t.replace(/[\[\]]/g, "")}](${r.u})` : `• ${r.t}`));
      let desc = "";
      for (const l of lines) { if ((desc + l).length > 3800) break; desc += l + "\n"; }
      const r = await botDM(env, id, { embeds: [{ title: `🗞️ Your Aurix digest: ${q.length} deal${q.length === 1 ? "" : "s"}`, color: 0x1e6fe3,
        description: desc, footer: { text: "Change how you get deals: #settings → Pings or DMs" } }] }).catch(() => null);
      if (r?.ok) sent++;
    }
    cursor = page.list_complete ? null : page.cursor;
  } while (cursor);
  return `digests sent: ${sent}`;
}
async function botDM(env, uid, body) {
  const r = await fetch("https://discord.com/api/v10/users/@me/channels", {
    method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
    body: JSON.stringify({ recipient_id: uid }) });
  if (!r.ok) return { ok: false, status: r.status };
  const ch = await r.json();
  return botPost(env, ch.id, body);
}
async function sendDMs(env, ids, embeds, content) {
  for (const id of (ids || []).slice(0, 50)) {
    await botDM(env, id, { content: content || "📬 Matches your Aurix settings:", embeds: (embeds || []).slice(0, 10) }).catch(() => null);
  }
}
function delivPicker(p, note = "") {
  return {
    content: `${note ? note + "\n\n" : ""}**How should Aurix reach you?**\nQuiet hours use your local time (from your ZIP). During them you get no pings or DMs; deals still post in the channels.\n🚦 **Daily limit**: after that many pings, the rest wait for one digest DM at 6 PM. 🗞️ **Daily digest** skips pings completely.`,
    components: [
      { type: 1, components: [{ type: 3, custom_id: "set:delivsave", placeholder: "Pings or DMs", options: DELIV.map((o) => ({ ...o, emoji: { name: o.emoji }, default: (p.deliv || "ping") === o.value })) }] },
      { type: 1, components: [{ type: 3, custom_id: "set:quietsave", placeholder: "Quiet hours", options: QUIET.map((o) => ({ ...o, emoji: { name: "🌙" }, default: (p.quiet || "off") === o.value })) }] },
      { type: 1, components: [{ type: 3, custom_id: "set:capsave", placeholder: "Daily ping limit", options: CAPS.map((o) => ({ ...o, emoji: { name: "🚦" }, default: String(p.cap == null ? DEFAULT_CAP : p.cap) === o.value })) }] },
    ],
  };
}

// ---- free preview: a few deals a day for non-members, hours late, links hidden ----
const GUILD = "1579180461106790400";
const PREVIEW_CHANNEL = "1580048787605299361";
const JOIN_CHANNEL = "1579512904179519678"; // #join-premium
const SETTINGS_CHANNEL = "1579863020547604633";
const GUIDES_CHANNEL = "1579754298231750756";
const DEAL_CHANNELS = new Set([LF_CHANNEL, "1579572954281414666", "1579576420512833626", "1579582722035290112", "1579582610253021276",
  "1579582660232224838", "1579582678913655036", "1579573014003978293", "1579211545823543489", "1580048703723671653", "1580048750330511450",
  "1580083682226733056"]); // bank bonuses (1580083569592631466) and settlements (1580083637062344764) are members-only: never previewed // #gov-auctions (1580083660080681050) is hidden for now: keep it out of the free preview
const PREVIEW_HOURS_ET = [10, 13, 17, 20];   // up to 4 a day
const PREVIEW_DELAY_H = 3;
const PREVIEW_MIN_SCORE = 45;
const NO_PREVIEW = new Set(["1580083569592631466", "1580083637062344764"]);
const FREEBIES_CHANNEL = "1580048703723671653";
// How strong a post is as a free sample: real discount, community votes, a profit or good-buy verdict.
function previewScore(e, src) {
  const text = [e.title, e.description, ...(e.fields || []).map((f) => `${f.name} ${f.value}`)].join(" ");
  if (NO_PREVIEW.has(String(src)) || /settlement|class action|claim by|checking bonus|savings bonus|sign[- ]?up bonus/i.test(text)) return 0;   // also clears any already queued
  // market updates, announcements and weak verdicts are useful to members but are not "a deal"
  if (/card market ·|price movers|set coming|releases in|products listed|Price spike|Price up|Now tracking|Retiring Soon list|Hard to find|Fair price|Above what it resells|little or no flip/i.test(text)) return 0;
  const pcts = [...text.matchAll(/(\d{2,3})\s*%\s*(?:off|under|below|drop)/gi)].map((m) => Number(m[1])).filter((n) => n <= 95);
  const pct = pcts.length ? Math.max(...pcts) : 0;
  const votes = Number((text.match(/Votes\s*\+?(\d+)/i) || [])[1] || 0);
  const profit = Number(((text.match(/\$([\d,]+)\+?\s*(?:profit|after fees)/i) || text.match(/profit[^$]{0,20}\$([\d,]+)/i) || [])[1] || "0").replace(/,/g, ""));
  let score = pct + Math.min(votes, 100) * 0.6 + Math.min(profit, 200) * 0.2;
  if (/Good buy|Flip\b|price error|Under your price/i.test(text)) score += 45;
  else if (/sold for about/i.test(text)) score += 25;
  if (String(src) === FREEBIES_CHANNEL || /\bsample\b|sticker|poster|calendar|seeds/i.test(text)) score -= 40;   // freebies are a weak ad for a paid server
  return score;
}
async function queuePreview(env, embed, src) {
  if (!env.SUBS || !embed?.title || !/^\d+$/.test(PREVIEW_CHANNEL)) return;
  const q = ((await env.SUBS.get("preview:q", "json")) || []).filter((r) => r.x > Date.now() - 36 * 3600e3);
  if (q.some((r) => r.e.title === embed.title)) return;
  q.push({ e: embed, s: String(src || ""), x: Date.now() });
  await env.SUBS.put("preview:q", JSON.stringify(q.slice(-80)));
}
function lockLinks(s) {
  return String(s || "").replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/https?:\/\/\S+/g, "🔒 link for members");
}
function previewEmbed(e) {
  return {
    title: lockLinks(e.title).slice(0, 250), color: e.color, thumbnail: e.thumbnail,
    description: lockLinks(e.description).slice(0, 3000) || undefined,
    fields: (e.fields || []).slice(0, 8).map((f) => ({ name: lockLinks(f.name).slice(0, 250), value: lockLinks(f.value).slice(0, 900) || "\u200b", inline: f.inline })),
    footer: { text: `🔒 Premium members got this ${PREVIEW_DELAY_H}+ hours ago, with the link and a ping if it matched their settings.` },
  };
}
async function postPreview(env, when) {
  if (FEEDS_PAUSED) return "feeds paused";
  if (!env.SUBS || !/^\d+$/.test(PREVIEW_CHANNEL)) return "off";
  const et = new Date(when.toLocaleString("en-US", { timeZone: "America/New_York" }));
  if (!PREVIEW_HOURS_ET.includes(et.getHours())) return "not a preview hour";
  const day = et.toISOString().slice(0, 10), slot = `preview:done:${day}:${et.getHours()}`;
  if (await env.SUBS.get(slot)) return "already posted";
  const q = (await env.SUBS.get("preview:q", "json")) || [];
  const used = (await env.SUBS.get(`preview:src:${day}`, "json")) || [];
  const ready = q.filter((r) => r.x < Date.now() - PREVIEW_DELAY_H * 3600e3);
  // show the strongest find of the batch, not just the oldest; skip the slot when nothing is good enough
  const ranked = ready.map((r) => ({ r, score: previewScore(r.e, r.s) + (used.includes(r.s) ? 0 : 10) }))
    .filter((x) => x.score >= PREVIEW_MIN_SCORE).sort((a, b) => b.score - a.score);
  const pickIt = ranked[0]?.r;
  if (!pickIt) return ready.length ? "nothing good enough" : "nothing old enough";
  const res = await botPost(env, PREVIEW_CHANNEL, {
    content: "👀 **Free preview**: one of today's Aurix finds.",
    embeds: [previewEmbed(pickIt.e)],
    components: [{ type: 1, components: [
      { type: 2, style: 5, label: "Get it live + pinged: Join Premium", url: `https://discord.com/channels/${GUILD}/${JOIN_CHANNEL}` },
      { type: 2, style: 5, label: "Plans", url: "https://krypt.cc/aurix/shop" },
    ] }],
  });
  await env.SUBS.put(slot, "1", { expirationTtl: 172800 });
  await env.SUBS.put(`preview:src:${day}`, JSON.stringify([...used, pickIt.s]), { expirationTtl: 172800 });
  await env.SUBS.put("preview:q", JSON.stringify(q.filter((r) => r !== pickIt)));
  return res.ok ? "posted" : `failed ${res.status} ${res.err}`;
}

// ---- onboarding DM when someone gets Premium ----
async function premiumRole(env) {
  let id = await env.SUBS.get("cfg:premiumRole");
  if (id) return id;
  const r = await fetch(`https://discord.com/api/v10/guilds/${GUILD}/roles`, { headers: { Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` } });
  if (!r.ok) return null;
  id = ((await r.json()).find((x) => x.name.toLowerCase() === "premium") || {}).id;
  if (id) await env.SUBS.put("cfg:premiumRole", id, { expirationTtl: 86400 });
  return id;
}
function welcomeDM() {
  return { embeds: [{ title: "💎 Welcome to Aurix Premium", color: 0x1e6fe3,
    description: [
      "You're in. Three quick steps so Aurix starts finding deals **for you**:",
      "",
      `**1. Set your area** → <#${SETTINGS_CHANNEL}> → 📍 **Location**: your ZIP and how far you'll drive.`,
      `**2. Pick what you want** → 🔔 **What to ping me for**: clearance, price errors, Pokémon, sneakers and more. Choose 📬 **Pings or DMs** and set quiet hours if you like.`,
      `**3. Read Flip 101** → <#${GUIDES_CHANNEL}>: how to check a deal, avoid fakes and price your flip in 2 minutes.`,
      "",
      "**Tools you can use any time**",
      "• `/flip` + item + asking price → is it worth flipping? (real eBay sold prices, fees, shipping, profit)",
      "• `/price` → what something really sells for on eBay",
      "• `/stock` → which stores near you have it on the shelf",
      "",
      "Questions? Open a ticket in #support. Happy flipping!",
    ].join("\n") }] };
}
async function onboardNew(env) {
  if (!env.SUBS) return "no kv";
  const role = await premiumRole(env);
  if (!role) return "no premium role";
  const r = await fetch(`https://discord.com/api/v10/guilds/${GUILD}/members?limit=1000`, { headers: { Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` } });
  if (!r.ok) return `members ${r.status}`; // needs Server Members Intent turned on for the bot
  const prem = (await r.json()).filter((m) => (m.roles || []).includes(role) && !m.user?.bot).map((m) => m.user.id);
  const seeded = await env.SUBS.get("onb:seeded");
  let sent = 0;
  for (const id of prem) {
    if (await env.SUBS.get(`onb:${id}`)) continue;
    await env.SUBS.put(`onb:${id}`, String(Date.now()));
    if (!seeded) continue; // first run: existing members already know the server, don't DM them
    const res = await botDM(env, id, welcomeDM()).catch(() => null);
    if (res?.ok) sent++;
  }
  if (!seeded) await env.SUBS.put("onb:seeded", "1");
  return seeded ? `welcomed ${sent}` : `seeded ${prem.length} existing members`;
}

// ---- own server heartbeat ----
async function serverStatus(env) {
  const hb = env.SUBS ? await env.SUBS.get("server:hb", "json") : null;
  const age = hb ? (Date.now() - hb.at) / 60000 : null;
  return { alive: age != null && age < 20, age, hb };
}
async function serverAlert(env, s, alive) {
  if (!env.SUBS || !s.hb) return; // never had a server: nothing to report
  const was = await env.SUBS.get("server:state");
  const now = alive ? "up" : "down";
  if (was === now) return;
  await env.SUBS.put("server:state", now);
  const msg = alive ? "🟢 **Aurix server is back online.** All feeds are running on it again."
    : `🔴 **Aurix server hasn't checked in for ${Math.round(s.age)} min.** GitHub Actions has taken over as backup (slower: hourly local flips). Check the server.`;
  await fetch(`https://discord.com/api/v10/channels/${BOT_LOGS}/messages`, { method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
    body: JSON.stringify({ content: msg }) }).catch(() => null);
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
    ctx.waitUntil((async () => {
      // our own server runs everything while it's alive; GitHub Actions is only the backup
      const s = await serverStatus(env);
      if (s.alive) { await serverAlert(env, s, true); return console.log("server alive, skipping GitHub dispatch"); }
      await serverAlert(env, s, false);
      const r = await dispatchWorkflows(env, when);
      console.log("dispatched", r.join(" "));
    })());
    if (when.getUTCMinutes() < 15) ctx.waitUntil(cleanLocalFlips(env, when.getTime()).then((r) => console.log("local flips cleanup", r)));
    if (when.getUTCMinutes() < 15) ctx.waitUntil(postPreview(env, when).then((r) => console.log("preview", r)).catch((e) => console.log("preview error", e)));
    if (when.getUTCMinutes() < 15) ctx.waitUntil(sendDigests(env, when).then((r) => console.log(r)).catch((e) => console.log("digest error", e)));
    ctx.waitUntil(onboardNew(env).then((r) => console.log("onboarding", r)).catch((e) => console.log("onboarding error", e)));
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/schedule") {
      const b = await apifyBudget(env);
      const srv = await serverStatus(env);
      return json({ server: srv.hb ? { alive: srv.alive, last_seen_min: Math.round(srv.age), localflips_every_min: srv.hb.lf, jobs: srv.hb.jobs } : "not set up",
        github_token_set: !!env.GH_TOKEN, now_utc: new Date().toISOString(), due_now: srv.alive ? [] : dueWorkflows(new Date()).map((x) => x[0]),
        apify: b ? { used: b.used, max: b.max, pct: Math.round(b.pct * 100), paused_apify_jobs: b.pct >= 0.99 } : "unknown" });
    }
    if (request.method === "GET" && url.pathname === "/setup") {
      const r = await fetch(`https://discord.com/api/v10/applications/${env.DISCORD_APP_ID}/commands`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
        body: JSON.stringify(COMMANDS),
      });
      return new Response(r.ok ? "/stock, /price, /flip, /track, /alerts and /watch registered. You can close this tab." : `Discord said ${r.status}`, { status: r.ok ? 200 : 500 });
    }
    if (request.method === "POST" && url.pathname === "/price-done") {
      return finishPrice(url, request, env);
    }
    if (request.method === "POST" && url.pathname === "/heartbeat") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      await env.SUBS.put("server:hb", JSON.stringify({ at: Date.now(), jobs: body.jobs || {}, lf: body.localflips_every }));
      return json({ ok: true });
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
      const asked = (body.ping || []).filter((id) => /^\d{15,22}$/.test(String(id))).slice(0, 50);
      const { ping: pings, dm } = asked.length ? await delivery(env, asked, { t: body.embeds?.[0]?.title, u: body.embeds?.[0]?.url }) : { ping: [], dm: [] };
      if (dm.length) ctx.waitUntil(sendDMs(env, dm, body.embeds));
      if (DEAL_CHANNELS.has(String(body.channel)) && body.embeds?.[0]) ctx.waitUntil(queuePreview(env, body.embeds[0], body.channel));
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
      if (!PING_FEEDS.has(body.feed) || !env.SUBS) return json({ pings: (body.items || []).map(() => []) });
      const users = Object.entries(await pfUsers(env, body.feed));
      const pings = [], dms = [];
      for (const it of body.items || []) {
        const d = await delivery(env, users.filter(([, u]) => pfMatch(body.feed, u, it)).map(([id]) => id), { t: it.title, u: it.url });
        pings.push(d.ping); dms.push(d.dm);
      }
      return json({ pings, dms });
    }
    if (request.method === "POST" && url.pathname === "/preview") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      await queuePreview(env, body.embed, body.source);
      return json({ ok: true });
    }
    if (request.method === "POST" && url.pathname === "/dm") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      ctx.waitUntil(sendDMs(env, (body.users || []).filter((id) => /^\d{15,22}$/.test(String(id))), body.embeds));
      return json({ ok: true });
    }
    if (request.method === "POST" && url.pathname === "/reorg") {
      // Arrange categories and channels from a layout: [{ name, was?, channels: [ids] }]. Channel permissions are kept.
      const body = await signedJson(request, env);
      if (!body || !Array.isArray(body.layout)) return new Response("forbidden", { status: 403 });
      const H = { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` };
      const api = `https://discord.com/api/v10/guilds/${GUILD}/channels`;
      const lr = await fetch(api, { headers: H });
      if (!lr.ok) return json({ ok: false, step: "list", status: lr.status, err: (await lr.text()).slice(0, 200) });
      const all = await lr.json();
      const cats = all.filter((c) => c.type === 4);
      const log = [], moves = [];
      let pos = 0;
      for (const g of body.layout) {
        let cat = cats.find((c) => c.name === g.name) || (g.was && cats.find((c) => c.name === g.was));
        if (!cat) {
          const r = await fetch(api, { method: "POST", headers: H, body: JSON.stringify({ name: g.name, type: 4 }) });
          if (!r.ok) { log.push(`create ${g.name}: ${r.status} ${(await r.text()).slice(0, 120)}`); continue; }
          cat = await r.json(); log.push(`created ${g.name}`);
        } else if (cat.name !== g.name) {
          const r = await fetch(`https://discord.com/api/v10/channels/${cat.id}`, { method: "PATCH", headers: H, body: JSON.stringify({ name: g.name }) });
          log.push(`rename ${cat.name} -> ${g.name}: ${r.status}`);
        }
        moves.push({ id: cat.id, position: pos++ });
        (g.channels || []).forEach((id, i) => {
          if (all.some((c) => c.id === String(id))) moves.push({ id: String(id), position: i, parent_id: cat.id, lock_permissions: false });
          else log.push(`missing channel ${id}`);
        });
      }
      const pr = await fetch(api, { method: "PATCH", headers: H, body: JSON.stringify(moves) });
      return json({ ok: pr.ok, status: pr.status, err: pr.ok ? undefined : (await pr.text()).slice(0, 300), moved: moves.length, log });
    }
    if (request.method === "POST" && url.pathname === "/settings-panel") {
      const body = await signedJson(request, env);
      if (!body || !/^\d{15,22}$/.test(String(body.channel || ""))) return new Response("forbidden", { status: 403 });
      const res = await botPost(env, body.channel, settingsPanel());
      return json({ ok: res.ok, err: res.err, id: res.message?.id });
    }
    if (request.method === "POST" && url.pathname === "/tk-users") {
      const body = await signedJson(request, env);
      if (!body) return new Response("forbidden", { status: 403 });
      const all = (await env.SUBS.get("tk:users", "json")) || {};
      for (const [uid, q] of body.done || []) {        // events that are over: drop them
        all[uid] = (all[uid] || []).filter((t) => t.q !== q);
        if (!all[uid].length) delete all[uid];
      }
      if ((body.done || []).length) await env.SUBS.put("tk:users", JSON.stringify(all));
      return json({ users: all });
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
    if ((interaction.type === 3 || interaction.type === 5) && String(interaction.data?.custom_id || "").startsWith("set:")) {
      const act = String(interaction.data.custom_id).split(":")[1];
      // saving touches many KV entries + a ZIP lookup: acknowledge now (Discord allows 3s), finish in the background
      if (["locsave", "kwsave", "flysave", "wantsave", "wantall", "wantnone", "pause", "reset", "delivsave", "quietsave", "capsave"].includes(act)) {
        ctx.waitUntil((async () => {
          let data;
          try { data = (await (await handleSettings(interaction, env)).json()).data || {}; }
          catch (e) { data = { content: "Something went wrong saving that. Try again in a minute." }; console.log("settings error", e && e.stack); }
          await editReply(env, interaction.token, { content: data.content || "✅ Saved.", components: data.components || [] });
        })());
        return json(act.startsWith("want") || act === "delivsave" || act === "quietsave" || act === "capsave" ? { type: 6 } : { type: 5, data: { flags: 64 } });
      }
      return handleSettings(interaction, env);
    }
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
    if (interaction.type === 2 && interaction.data.name === "track") {
      return handleTrack(interaction, env);
    }
    if (interaction.type === 2 && interaction.data.name === "alerts") {
      return handleAlerts(interaction, env);
    }
    if (interaction.type === 2 && interaction.data.name === "watch") {
      return handleWatch(interaction, env);
    }
    if (interaction.type === 2 && (interaction.data.name === "price" || interaction.data.name === "flip")) {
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
