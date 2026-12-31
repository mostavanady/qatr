// Telegram webhook for قَطْر / Train.
// A recording arrives, the Worker queues it and wakes the GitHub Actions job
// that transcribes it. Nothing else is asked and nothing else is answered.

const API = "https://api.telegram.org";

const AUDIO_EXT = [".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
  ".amr", ".3gp", ".mp4", ".mov", ".mkv", ".webm"];

const LIMIT_MB = 20; // Telegram cloud API download cap

const HELLO = "أهلاً، أنا قَطْر — ابعت أو حوّل المحاضرة وأنا أرجّعلك النص جاهز للمذاكرة.";
const RECEIVED = "استلمت التسجيل ✅ بدأت أفرّغه حالًا، وهبعتلك الملفات هنا أول ما يخلص.";
const SLOTS = 4;            // how many recordings run at the same time
const MINUTES_PER_JOB = 10; // a one-hour lecture takes about this long
const NOT_AUDIO = "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت.";

function tooBig(sizeMb, limitMb) {
  return `الملف ده ${Math.round(sizeMb)} ميجا، وتليجرام مش بيسمح للبوت ينزّل أكتر من ${limitMb} ميجا.\n` +
    "ابعته Voice Note (تليجرام بيضغطه تلقائي) أو اضغطه وابعته تاني.";
}

async function send(env, chatId, text) {
  await fetch(`${API}/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true }),
  });
}

function nowIso() {
  return new Date().toISOString().replace(/\.\d+Z$/, "Z");
}

function fileFrom(message) {
  const doc = message.document;
  if (doc) {
    const mime = (doc.mime_type || "").toLowerCase();
    const name = doc.file_name || "";
    const looksAudio = mime.startsWith("audio/") || mime.startsWith("video/") ||
      AUDIO_EXT.some((ext) => name.toLowerCase().endsWith(ext));
    if (looksAudio) {
      return { file_id: doc.file_id, file_name: name || "lecture.m4a", file_size: doc.file_size || 0 };
    }
    return null;
  }
  for (const [key, fallback] of [["audio", "lecture.mp3"], ["voice", "voice.ogg"], ["video", "lecture.mp4"]]) {
    const media = message[key];
    if (media) {
      return { file_id: media.file_id, file_name: media.file_name || fallback, file_size: media.file_size || 0 };
    }
  }
  return null;
}

async function dispatch(env, job) {
  const res = await fetch(`https://api.github.com/repos/${env.GH_REPO}/dispatches`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${env.GITHUB_TOKEN}`,
      accept: "application/vnd.github+json",
      "content-type": "application/json",
      "user-agent": "qatr-worker",
    },
    // GitHub allows at most 10 properties in client_payload; send only what the job needs.
    body: JSON.stringify({
      event_type: env.EVENT_TYPE || "qatr_job",
      client_payload: {
        id: job.id,
        chat_id: job.chat_id,
        file_id: job.file_id,
        file_name: job.file_name,
        file_size: job.file_size,
        created_at: job.created_at,
        pool: job.pool,
      },
    }),
  });
  return res.ok;
}

async function handle(env, message) {
  const chatId = message.chat.id;
  const from = message.from || {};
  const text = (message.text || "").trim();

  if (text.startsWith("/start") || text.startsWith("/help")) {
    await send(env, chatId, HELLO);
    return;
  }

  const media = fileFrom(message);
  if (!media) {
    await send(env, chatId, NOT_AUDIO);
    return;
  }

  const limitMb = Number(env.MAX_FILE_MB || LIMIT_MB);
  if (media.file_size > limitMb * 1024 * 1024) {
    await send(env, chatId, tooBig(media.file_size / (1024 * 1024), limitMb));
    return;
  }

  const job = {
    id: crypto.randomUUID().replace(/-/g, "").slice(0, 16),
    chat_id: chatId,
    user_id: from.id || null,
    username: from.username || "",
    file_id: media.file_id,
    file_name: media.file_name,
    file_size: media.file_size,
    created_at: nowIso(),
  };
  job.pool = parseInt(job.id.slice(0, 2), 16) % 4;
  const key = `job:pending:${job.created_at}:${job.id}`;
  await env.QATR_KV.put(key, JSON.stringify(job));

  let ahead = 0;
  try {
    const [pending, running] = await Promise.all([
      countPrefix(env, "job:pending:"),
      countPrefix(env, "job:running:"),
    ]);
    ahead = Math.max(0, pending + running - 1);
  } catch (err) {
    console.log("queue count failed", err && err.message);
  }
  const waitMinutes = Math.max(MINUTES_PER_JOB,
    Math.ceil((ahead + 1) / SLOTS) * MINUTES_PER_JOB);
  if (ahead >= SLOTS) {
    await send(env, chatId, waitMessage(waitMinutes));
  } else {
    await send(env, chatId, RECEIVED);
  }
  if (!(await dispatch(env, job))) {
    await env.QATR_KV.delete(key);
    await send(env, chatId, "حصلت مشكلة عندي ومقدرتش أبدأ التفريغ. ابعت الملف تاني بعد لحظة 🙏");
  }
}

const SCORES = [2, 4, 6, 8, 10];

function ratingKeyboard() {
  const row = (prefix) => SCORES.map((n) => ({ text: String(n), callback_data: `${prefix}:${n}` }));
  return {
    inline_keyboard: [row("rt:s"), row("rt:q")],
  };
}

function ratingText(custom) {
  return custom ||
    "تقييم سريع لقطار من فضلك:\n" +
    "اضغط رقم من ٢ إلى ١٠ في كل سطر — ١٠ يعني ممتاز.";
}

async function sendRating(env, chatId, text) {
  await fetch(`${API}/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text,
      reply_markup: ratingKeyboard(),
      disable_web_page_preview: true,
    }),
  });
}

async function recordRating(env, chatId, dimension, score) {
  const key = `rating:${chatId}`;
  const existing = await env.QATR_KV.get(key, "json");
  const next = Object.assign({ chat_id: chatId, speed: null, quality: null }, existing || {});
  next[dimension] = score;
  next.updated_at = nowIso();
  await env.QATR_KV.put(key, JSON.stringify(next));
  return next;
}

async function listRatings(env) {
  const out = [];
  let cursor = undefined;
  do {
    const page = await env.QATR_KV.list({ prefix: "rating:", limit: 1000, cursor });
    for (const key of page.keys) {
      const value = await env.QATR_KV.get(key.name, "json");
      if (value) out.push(value);
    }
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  return out;
}

async function knownChats(env) {
  const chats = new Set();
  let cursor = undefined;
  do {
    const page = await env.QATR_KV.list({ prefix: "job:", limit: 1000, cursor });
    for (const key of page.keys) {
      const job = await env.QATR_KV.get(key.name, "json");
      if (job && job.chat_id && job.chat_id !== 1) chats.add(job.chat_id);
    }
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  return [...chats];
}

async function countPrefix(env, prefix) {
  let total = 0;
  let cursor = undefined;
  do {
    const page = await env.QATR_KV.list({ prefix, limit: 1000, cursor });
    total += page.keys.length;
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor);
  return total;
}

function waitMessage(minutes) {
  return `فيه طلبات كتير دلوقتي — دورك هيجي بعد حوالي ${minutes} دقيقة.\n` +
    "سيبه مفتوح وأنا هبعتلك الملفات أول ما تخلص.";
}

// A dispatch can die before its run ever starts: the run gets cancelled, GitHub drops
// it, or the concurrency group never frees. The job then sits in job:pending: forever
// and the sender waits with nothing to show. This sweep re-dispatches anything that
// has waited longer than minAgeMinutes, at most once per marker TTL, so a lost
// dispatch heals itself instead of waiting for someone to notice.
async function sweepPending(env, minAgeMinutes = 10) {
  const now = Date.now();
  const staleMs = Math.max(1, minAgeMinutes) * 60 * 1000;
  const redispatched = [];
  let cursor;
  do {
    const page = await env.QATR_KV.list({ prefix: "job:pending:", limit: 1000, cursor });
    for (const key of page.keys) {
      const job = await env.QATR_KV.get(key.name, "json");
      if (!job || !job.id || !job.created_at) continue;
      const created = Date.parse(job.created_at);
      if (!Number.isFinite(created) || now - created < staleMs) continue;
      const marker = `redisp:${job.id}`;
      if (await env.QATR_KV.get(marker)) continue;
      await env.QATR_KV.put(marker, String(now), { expirationTtl: 2700 });
      if (await dispatch(env, job)) redispatched.push(job.id);
    }
    cursor = page.list_complete ? null : page.cursor;
  } while (cursor);
  return redispatched;
}

// A run that dies after it claims a job leaves that job in job:running: forever: the
// queue counter then tells every new sender that more people are waiting than really
// are, and the sender waits for a file that will never come. No honest transcription
// takes hours, so a job that has not moved in maxAgeHours is dead: move it aside, and
// hand it to a fresh run once - a lost lecture is worse than one duplicate.
async function sweepStaleRunning(env, maxAgeHours = 3) {
  const now = Date.now();
  const maxAgeMs = Math.max(1, maxAgeHours) * 3600 * 1000;
  const cleaned = [];
  const retried = [];
  let cursor;
  do {
    const page = await env.QATR_KV.list({ prefix: "job:running:", limit: 1000, cursor });
    for (const key of page.keys) {
      const job = await env.QATR_KV.get(key.name, "json");
      if (!job || !job.id) continue;
      const seen = Date.parse(job.updated_at || job.created_at || "");
      if (!Number.isFinite(seen) || now - seen < maxAgeMs) continue;
      await env.QATR_KV.delete(key.name);
      job.status = "stale";
      job.updated_at = new Date(now).toISOString();
      await env.QATR_KV.put(`job:stale:${job.created_at || ""}:${job.id}`, JSON.stringify(job));
      cleaned.push(job.id);
      const marker = `retry:${job.id}`;
      if (await env.QATR_KV.get(marker)) continue;
      await env.QATR_KV.put(marker, String(now), { expirationTtl: 21600 });
      if (await dispatch(env, job)) retried.push(job.id);
    }
    cursor = page.list_complete ? null : page.cursor;
  } while (cursor);
  return { cleaned, retried };
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(
      Promise.all([
        sweepPending(env).then((ids) => { if (ids.length) console.log("re-dispatched stuck jobs", ids.join(",")); }),
        sweepStaleRunning(env).then((r) => {
          if (r.cleaned.length) console.log("cleared stale running jobs", r.cleaned.join(","));
          if (r.retried.length) console.log("retried dead jobs", r.retried.join(","));
        }),
      ]).catch((err) => console.log("sweep failed", err && err.message)),
    );
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ ok: true }), {
        headers: { "content-type": "application/json" },
      });
    }
    if (url.pathname.startsWith("/admin/")) {
      const given = request.headers.get("x-admin-key") || "";
      if (!env.ADMIN_KEY || given !== env.ADMIN_KEY) {
        return new Response("forbidden", { status: 403 });
      }
      if (url.pathname === "/admin/ratings") {
        const rows = await listRatings(env);
        return new Response(JSON.stringify({ count: rows.length, ratings: rows }, null, 2), {
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/admin/sweep") {
        const minutes = Number(url.searchParams.get("min") || 10);
        const hours = Number(url.searchParams.get("hours") || 3);
        const redispatched = await sweepPending(env, Number.isFinite(minutes) ? minutes : 10);
        const stale = await sweepStaleRunning(env, Number.isFinite(hours) ? hours : 3);
        return new Response(JSON.stringify({ redispatched, cleared: stale.cleaned, retried: stale.retried }), {
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/admin/chats") {
        const chats = await knownChats(env);
        return new Response(JSON.stringify({ count: chats.length, chats }), {
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/admin/rate" && request.method === "POST") {
        let body = {};
        try { body = await request.json(); } catch { body = {}; }
        const targets = Array.isArray(body.chats) && body.chats.length ? body.chats : await knownChats(env);
        const text = ratingText(body.text);
        const sent = [];
        for (const chatId of targets) {
          await sendRating(env, chatId, text);
          sent.push(chatId);
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
        return new Response(JSON.stringify({ sent: sent.length, chats: sent }), {
          headers: { "content-type": "application/json" },
        });
      }
      return new Response("not found", { status: 404 });
    }

    // The webhook lives on an unguessable path as well as behind Telegram's secret header.
    if (!env.WEBHOOK_PATH || url.pathname !== `/h/${env.WEBHOOK_PATH}`) {
      return new Response("not found", { status: 404 });
    }
    if (request.method !== "POST") return new Response("ok");

    const secret = request.headers.get("x-telegram-bot-api-secret-token");
    if (env.WEBHOOK_SECRET && secret !== env.WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }
    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("ok");
    }
    if (update.callback_query) {
      ctx.waitUntil((async () => {
        const query = update.callback_query;
        const data = query.data || "";
        const match = /^rt:([sq]):(\d+)$/.exec(data);
        if (match && query.message) {
          const dimension = match[1] === "s" ? "speed" : "quality";
          await recordRating(env, query.message.chat.id, dimension, Number(match[2]));
          await fetch(`${API}/bot${env.TELEGRAM_BOT_TOKEN}/answerCallbackQuery`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ callback_query_id: query.id, text: "اتسجلت، شكرًا 🙏" }),
          });
        }
      })().catch((err) => console.log("callback failed", err && err.message)));
      return new Response("ok");
    }

    const message = update.message || update.edited_message;
    if (message) {
      ctx.waitUntil(handle(env, message).catch((err) => console.log("handle failed", err && err.message)));
    }
    return new Response("ok");
  },
};
