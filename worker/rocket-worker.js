// Telegram webhook for Rocket | صاروخ (the TinyASR bot).
// A recording arrives, the Worker queues it and wakes the GitHub Actions job
// that transcribes it. Nothing else is asked and nothing else is answered.

const API = "https://api.telegram.org";



const AUDIO_EXT = [".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
  ".amr", ".3gp", ".mp4", ".mov", ".mkv", ".webm"];

const LIMIT_MB = 20; // Telegram cloud API download cap

function hello(env) {
  const name = env.BOT_NAME_AR || "قَطْر";   // Rocket sets BOT_NAME_AR=صاروخ
  return `أهلاً، أنا ${name} — ابعت أو حوّل المحاضرة وأنا أرجّعلك النص جاهز للمذاكرة.`;
}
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
    await send(env, chatId, hello(env));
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
    await send(env, chatId, "حصلت مشكلة عندي ومقدرتش أبدأ التفريغ — دي مشكلة عندي مش عندك، وهراجعها.");
  }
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

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ ok: true }), {
        headers: { "content-type": "application/json" },
      });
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
    const message = update.message || update.edited_message;
    if (message) {
      ctx.waitUntil(handle(env, message).catch((err) => console.log("handle failed", err && err.message)));
    }
    return new Response("ok");
  },
};
