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

async function send(env, chatId, text, extra = {}) {
  const res = await fetch(`${API}/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true, ...extra }),
  });
  return res.ok;
}

async function call(env, method, body) {
  const res = await fetch(`${API}/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.ok;
}

// The five design cards, sent once to every new user as a single album.
const GALLERY = [
  "https://raw.githubusercontent.com/mostavanady/qatr/main/assets/gallery/01-hero.png",
  "https://raw.githubusercontent.com/mostavanady/qatr/main/assets/gallery/02-chat.png",
  "https://raw.githubusercontent.com/mostavanady/qatr/main/assets/gallery/03-before-after.png",
  "https://raw.githubusercontent.com/mostavanady/qatr/main/assets/gallery/04-typo.png",
  "https://raw.githubusercontent.com/mostavanady/qatr/main/assets/gallery/05-formats.png",
];

// One album per user, ever. The KV flag is written only after Telegram accepts
// the album, so a failed send is retried on that user's next /start instead of
// being lost for good.
async function sendGallery(env, chatId) {
  const key = `gallery:${chatId}`;
  if (await env.QATR_KV.get(key)) return true;
  const media = GALLERY.map((url, i) => (i === 0
    ? { type: "photo", media: url, caption: "قَطْر — شكل الشغل معاك خطوة بخطوة 🚆" }
    : { type: "photo", media: url }));
  const ok = await call(env, "sendMediaGroup", { chat_id: chatId, media });
  if (ok) {
    await env.QATR_KV.put(key, new Date().toISOString());
  } else {
    console.log("gallery failed for", chatId);   // stays unset, retried on the next /start
  }
  return ok;
}

const FORMATS = { pdf: "PDF", docx: "Word", txt: "نص TXT", srt: "ترجمة SRT" };

function formatKeyboard(jobId) {
  return {
    inline_keyboard: [
      [{ text: "PDF", callback_data: `f:${jobId}:pdf` }, { text: "Word", callback_data: `f:${jobId}:docx` }],
      [{ text: "نص TXT", callback_data: `f:${jobId}:txt` }, { text: "ترجمة SRT", callback_data: `f:${jobId}:srt` }],
    ],
  };
}

const ASK_FORMAT = "وصلني التسجيل ✅\nعايز النتيجة إزاي؟ اختار وأنا أبدأ فورًا.";
const ASK_FORMAT_LINK = "وصلني اللينك ✅\nعايز النتيجة إزاي؟ اختار وأنا أبدأ فورًا.";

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
    // GitHub allows at most 10 properties in client_payload; send only what the job needs.
    body: JSON.stringify({
      event_type: "qatr_job",
      client_payload: {
        id: job.id,
        chat_id: job.chat_id,
        file_id: job.file_id,
        file_name: job.file_name,
        file_size: job.file_size,
        source_url: job.source_url,
        created_at: job.created_at,
        fmt: job.fmt,
      },
    }),
  });
  return res.ok;
}

async function enqueueAwaiting(env, job) {
  const key = `job:awaiting:${job.created_at}:${job.id}`;
  await env.QATR_KV.put(key, JSON.stringify({ ...job, status: "awaiting" }));
  return key;
}

function todayKey() {
  return new Date().toISOString().slice(0, 10);
}

async function usageSeconds(env, chatId) {
  const raw = await env.QATR_KV.get(`usage:${chatId}:${todayKey()}`);
  try {
    return Number(JSON.parse(raw || "{}").seconds || 0);
  } catch {
    return 0;
  }
}

async function gate(env, chatId) {
  // No daily cap: one recording at a time is the only limit per person.
  const active = await env.QATR_KV.get(`active:${chatId}`);
  if (active) {
    const waiting = await keyFor(env, "job:awaiting:", active);
    if (waiting) {
      await env.QATR_KV.delete(waiting);      // they moved on without picking a format
    } else {
      return "عندك محاضرة شغالة دلوقتي — استنى تخلص وبعدين ابعت التانية 🙏";
    }
  }
  return null;
}

// A plain wait estimate: the recordings already ahead of this one, at the
// measured run time of a lecture (about 11 minutes), plus this one's own turn.
async function queueAhead(env, job) {
  const keys = [...await listKeys(env, "job:pending:"), ...await listKeys(env, "job:running:")];
  let ahead = 0;
  for (const key of keys) {
    const other = JSON.parse((await env.QATR_KV.get(key)) || "null");
    if (!other || other.id === job.id) continue;
    if ((other.created_at || "") < (job.created_at || "")) ahead += 1;
  }
  return ahead;
}

// Measured on real lectures: 71 MB / 80 minutes of audio took 9.1-13.4 minutes
// of work, so roughly 0.15 minutes per MB plus setup. The range only ever
// describes this one recording; when others are ahead there is no number.
function workRange(sizeBytes) {
  if (!sizeBytes) return "حوالي ٥–١٥ دقيقة";        // a link: length unknown until it is fetched
  const mb = sizeBytes / (1024 * 1024);
  if (mb <= 10) return "حوالي ٣–٥ دقايق";
  if (mb <= 25) return "حوالي ٥–٧ دقايق";
  if (mb <= 60) return "حوالي ٧–١٢ دقيقة";
  return "حوالي ١٠–١٥ دقيقة";
}

function waitLine(ahead, sizeBytes) {
  if (ahead <= 0) return `هبدأ حالًا وهياخد ${workRange(sizeBytes)}.`;
  return "فيه ناس قبلك، هياخد وقت أطول شوية — هبعتلك أول ما يخلص.";
}

async function keyFor(env, prefix, jobId) {
  for (const name of await listKeys(env, prefix)) {
    if (name.endsWith(`:${jobId}`)) return name;
  }
  return null;
}

async function handleCallback(env, query) {
  const [tag, jobId, fmt] = (query.data || "").split(":");
  const message = query.message || {};
  const chatId = (message.chat || {}).id;
  const messageId = message.message_id;

  if (tag !== "f" || !jobId || !FORMATS[fmt]) {
    await call(env, "answerCallbackQuery", { callback_query_id: query.id });
    return;
  }
  const key = await keyFor(env, "job:awaiting:", jobId);
  if (!key) {
    await call(env, "answerCallbackQuery", {
      callback_query_id: query.id, text: "الطلب ده قديم — ابعت التسجيل تاني 🙏",
    });
    return;
  }
  const job = JSON.parse((await env.QATR_KV.get(key)) || "null");
  if (!job) {
    await call(env, "answerCallbackQuery", { callback_query_id: query.id, text: "ابعت التسجيل تاني 🙏" });
    return;
  }
  await env.QATR_KV.delete(key);
  job.fmt = fmt;
  job.status = "pending";
  await env.QATR_KV.put(`job:pending:${job.created_at}:${job.id}`, JSON.stringify(job));

  await call(env, "answerCallbackQuery", { callback_query_id: query.id, text: "تمام ✅" });
  if (messageId) await call(env, "editMessageReplyMarkup", { chat_id: chatId, message_id: messageId });
  const ahead = await queueAhead(env, job);
  await send(env, chatId, `تمام، هجهزلك ${FORMATS[fmt]}. ${waitLine(ahead, job.file_size)}`);

  if (!(await dispatch(env, job))) {
    const pendingKey = await keyFor(env, "job:pending:", jobId);
    if (pendingKey) await env.QATR_KV.delete(pendingKey);
    await send(env, chatId, "مش قادر أبدأ التفريغ دلوقتي 🙏 جرّب تاني بعد شوية.");
  }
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
    await sendGallery(env, chatId);
    return;
  }
  if (text.startsWith("/status")) {
    const pending = await listKeys(env, "job:pending:");
    const running = await listKeys(env, "job:running:");
    const used = Math.round((await usageSeconds(env, chatId)) / 60);
    const queue = pending.length + running.length;
    const head = queue ? `في الطابور: ${queue}` : "مفيش حد مستني دلوقتي";
    await send(env, chatId, `${head}\nفرّغت النهاردة: ${used} دقيقة.`);
    return;
  }
  if (text.startsWith("/cancel")) {
    const keys = await listKeys(env, "job:pending:");
    for (const key of keys.reverse()) {
      const job = JSON.parse((await env.QATR_KV.get(key)) || "null");
      if (job && job.chat_id === chatId) {
        await env.QATR_KV.delete(key);
        await env.QATR_KV.delete(`active:${chatId}`);
        await send(env, chatId, "تمام، شلت آخر طلب لسه ما بدأش.");
        return;
      }
    }
    await send(env, chatId, "مفيش طلبات شغالة عندك.");
    return;
  }

  const media = fileFrom(message);
  if (media) {
    const blocked = await gate(env, chatId);
    if (blocked) {
      await send(env, chatId, blocked);
      return;
    }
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
    await enqueueAwaiting(env, job);
    await env.QATR_KV.put(`active:${chatId}`, job.id);
    await send(env, chatId, ASK_FORMAT, { reply_markup: formatKeyboard(job.id) });
    return;
  }

  if (/^https?:\/\/\S+$/.test(text)) {
    const blockedLink = await gate(env, chatId);
    if (blockedLink) {
      await send(env, chatId, blockedLink);
      return;
    }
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
    await enqueueAwaiting(env, job);
    await env.QATR_KV.put(`active:${chatId}`, job.id);
    await send(env, chatId, ASK_FORMAT_LINK, { reply_markup: formatKeyboard(job.id) });
    return;
  }

  await send(env, chatId, text ? HELP_TEXT : "ده مش ملف صوت. ابعته mp3 أو m4a أو ogg أو wav، أو فيديو فيه صوت.");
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
    if (update.callback_query) {
      ctx.waitUntil(handleCallback(env, update.callback_query)
        .catch((err) => console.log("callback failed", err && err.message)));
      return new Response("ok");
    }
    const message = update.message || update.edited_message;
    if (message) {
      ctx.waitUntil(handle(env, message).catch((err) => console.log("handle failed", err && err.message)));
    }
    return new Response("ok");
  },
};
