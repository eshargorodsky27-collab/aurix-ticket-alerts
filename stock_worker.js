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

const COMMANDS = [ALERT_CMD, {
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

// ---------- /alerts ----------

async function loadSubs(env) {
  return (await env.SUBS.get("subs", "json")) || {};
}

const eph = (content) => json({ type: 4, data: { content, flags: 64 } });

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

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/setup") {
      const r = await fetch(`https://discord.com/api/v10/applications/${env.DISCORD_APP_ID}/commands`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", Authorization: `Bot ${env.DISCORD_BOT_TOKEN}` },
        body: JSON.stringify(COMMANDS),
      });
      return new Response(r.ok ? "/stock and /alerts registered. You can close this tab." : `Discord said ${r.status}`, { status: r.ok ? 200 : 500 });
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
    if (interaction.type === 2 && interaction.data.name === "alerts") {
      return handleAlerts(interaction, env);
    }
    if (interaction.type === 2 && interaction.data.name === "stock") {
      ctx.waitUntil(startLookup(interaction, env, url.origin));
      return json({ type: 5 });
    }
    return json({ type: 4, data: { content: "Unknown command." } });
  },
};
