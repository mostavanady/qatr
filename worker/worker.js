// Telegram webhook for قَطْر / Train.
// The Worker answers instantly. The real transcription runs on GitHub Actions,
// which this Worker wakes with a repository_dispatch the moment a recording arrives.

const API = "https://api.telegram.org";

const FIRST_QUIP = "سايب الفنجان على النار ومستنيك ☕";

const REPEAT_QUIPS = [
  "تاني؟ 😄 حاضر، بس أنا مش بطل سبام، أنا بطل تفريغ.",
  "لسه بتسلّم عليّا؟ ابعت المحاضرة على طول أحسن 😄",
  "/start تاني مش هيخلّيني أسرع، بس أنا مبسوط إنك هنا 🚆",
  "كل /start بزوّق زغرودة وأستنى المحاضرة 🎉",
  "شكلك بتتأكد إني صاحي. صاحي، والفنجان على النار ☕",
  "خلاص عرفناك يا نجم، هات المحاضرة بقى 😄",
];

const AUDIO_EXT = [".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
  ".amr", ".3gp", ".mp4", ".mov", ".mkv", ".webm"];

const LIMIT_MB = 20;          // Telegram cloud API download cap
const FOLDER_LINK = /drive\.google\.com\/drive\/(?:u\/\d+\/)?folders\//;

function welcome(name, quip) {
  const hi = name ? `أهلاً يا ${name} 👋` : "أهلاً 👋";
  return `${hi}\nأنا قَطْر، بفرّغ محاضراتك وأرجّعلك النص مكتوب جاهز للمذاكرة.\n\n` +
    `ابعتلي تسجيل المحاضرة (Voice Note أو ملف صوت/فيديو لحد ٢٠ ميجا) أو لينك مباشر، وأرجّعلك:\n` +
    `• النص كامل TXT\n• ملف Word\n• ترجمة بتوقيتات SRT\n• PDF منسّق\n\n` +
    `/status حالة طلباتك • /cancel تلغي آخر طلب\n\n${quip}`;
}

const HELP_TEXT =
  "ابعت تسجيل المحاضرة (Voice Note أو ملف صوت/فيديو لحد ٢٠ ميجا) أو لينك مباشر للملف.\n" +
  "الحد ١٢٠ دقيقة للتسجيل.\n/status • /cancel";

function tooBig(sizeMb, limitMb) {
  return `الملف ${Math.round(sizeMb)} ميجا، وده أكبر من اللي أقدر أستقبله من تليجرام 🙏\n` +
    `أسهل حل: ارفعه على Google Drive أو Dropbox، خلّيه مفتوح للكل (Anyone with the link)، ` +
    `وابعتلي اللينك هنا — هجيبه وأفرّغه عادي.`;
}

async function send(env, chatId, text) {
  const res = await fetch(`${API}/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true }),
  });
  return res.ok;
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

async function bumpStarts(env, chatId) {
  const key = `starts:${chatId}`;
  const current = parseInt((await env.QATR_KV.get(key)) || "0", 10);
  const next = current + 1;
  await env.QATR_KV.put(key, String(next));
  return next;
}

async function listKeys(env, prefix, limit = 100) {
  const out = [];
  let cursor;
  do {
    const page = await env.QATR_KV.list({ prefix, limit: 100, cursor });
    for (const key of page.keys || []) out.push(key.name);
    cursor = page.list_complete ? undefined : page.cursor;
  } while (cursor && out.length < limit);
  return out;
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
    body: JSON.stringify({ event_type: "qatr_job", client_payload: job }),
  });
  return res.ok;
}

async function enqueue(env, job) {
  const key = `job:pending:${job.created_at}:${job.id}`;
  await env.QATR_KV.put(key, JSON.stringify({ ...job, status: "pending" }));
  return key;
}

async function handle(env, message) {
  const chatId = message.chat.id;
  const from = message.from || {};
  const name = (from.first_name || from.username || "").trim();
  const text = (message.text || "").trim();

  if (text.startsWith("/help")) {
    await send(env, chatId, HELP_TEXT);
    return;
  }
  if (text.startsWith("/start")) {
    const starts = await bumpStarts(env, chatId);
    if (starts <= 1) {
      await send(env, chatId, welcome(name, FIRST_QUIP));
    } else {
      const pick = REPEAT_QUIPS[(message.message_id || 0) % REPEAT_QUIPS.length];
      await send(env, chatId, `${pick}\n\nابعت تسجيل المحاضرة وأنا أرجّعلك النص وWord وSRT وPDF. /help لو محتاج تفاصيل.`);
    }
    return;
  }
  if (text.startsWith("/status")) {
    const pending = await listKeys(env, "job:pending:");
    const running = await listKeys(env, "job:running:");
    if (!pending.length && !running.length) {
      await send(env, chatId, "مفيش طلبات شغالة عندك.");
    } else {
      await send(env, chatId, `في الطابور: ${pending.length} • بيتفرّغ دلوقتي: ${running.length}`);
    }
    return;
  }
  if (text.startsWith("/cancel")) {
    const keys = await listKeys(env, "job:pending:");
    for (const key of keys.reverse()) {
      const job = JSON.parse((await env.QATR_KV.get(key)) || "null");
      if (job && job.chat_id === chatId) {
        await env.QATR_KV.delete(key);
        await send(env, chatId, "تمام، شلت آخر طلب لسه ما بدأش.");
        return;
      }
    }
    await send(env, chatId, "مفيش طلبات شغالة عندك.");
    return;
  }

  const media = fileFrom(message);
  if (media) {
    const limitMb = Number(env.MAX_FILE_MB || LIMIT_MB);
    if (media.file_size > limitMb * 1024 * 1024) {
      await send(env, chatId, tooBig(media.file_size / (1024 * 1024), limitMb));
      return;
    }
    const job = {
      id: crypto.randomUUID().replace(/-/g, "").slice(0, 16),
      chat_id: chatId, user_id: from.id || null, username: from.username || "",
      file_id: media.file_id, file_name: media.file_name, file_size: media.file_size,
      source_url: null, message_id: message.message_id, created_at: nowIso(),
    };
    const mediaKey = await enqueue(env, job);
    await send(env, chatId, "استلمت التسجيل ✅ بدأت أفرّغه حالًا، وهبعتلك الملفات هنا أول ما يخلص.");
    if (!(await dispatch(env, job))) {
      await env.QATR_KV.delete(mediaKey);
      await send(env, chatId, "حصلت مشكلة عندي ومقدرتش أبدأ التفريغ. ابعت الملف تاني بعد لحظة 🙏");
    }
    return;
  }

  if (/^https?:\/\/\S+$/.test(text)) {
    if (FOLDER_LINK.test(text)) {
      await send(env, chatId, "اللينك ده فولدر مش ملف. افتحه، دوس على المحاضرة نفسها، وابعتلي لينك الملف.");
      return;
    }
    const job = {
      id: crypto.randomUUID().replace(/-/g, "").slice(0, 16),
      chat_id: chatId, user_id: from.id || null, username: from.username || "",
      file_id: null, file_name: "lecture", file_size: null,
      source_url: text, message_id: message.message_id, created_at: nowIso(),
    };
    const urlKey = await enqueue(env, job);
    await send(env, chatId, "استلمت اللينك ✅ بدأت أفرّغه حالًا، وهبعتلك الملفات هنا أول ما يخلص.");
    if (!(await dispatch(env, job))) {
      await env.QATR_KV.delete(urlKey);
      await send(env, chatId, "حصلت مشكلة عندي ومقدرتش أبدأ التفريغ. ابعت اللينك تاني بعد لحظة 🙏");
    }
    return;
  }

  await send(env, chatId, text ? HELP_TEXT : "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت.");
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ ok: true, service: "qatr" }), {
        headers: { "content-type": "application/json" },
      });
    }
    if (url.pathname !== "/tg") return new Response("not found", { status: 404 });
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
