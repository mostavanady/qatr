// A tiny internal endpoint for the lecture model: Workers AI on the account's
// own binding, no API key and no outside service. The GitHub Actions job posts
// the transcript and gets the model's raw answer back; the JSON is parsed on
// the Python side, so the schema lives in one place.
const PROMPT = `The text is an Arabic transcript of a medical lecture. Every paragraph starts with its time in the recording, written [mm:ss].
Return JSON only, exactly: {"title":"...","sections":[{"title":"...","start":"mm:ss","children":[{"title":"...","start":"mm:ss"}]}],"terms":[["<arabic as in text>","<english latin>"]]}

title: short ARABIC title for the lecture.
sections: 3-8 ARABIC main headings in order; "start" is the time of the paragraph where that section really begins, copied from the text, never invented.
children: 0-4 ARABIC subheadings inside a section, each with its own "start" the same way.
terms: every ENGLISH word written in ARABIC letters. Examples: روتاتور كاف -> rotator cuff ; امبينجمينت -> impingement ; سيندروم -> syndrome ; الكورتيزون -> cortisone.
Second element MUST be Latin letters. Skip ordinary Arabic words.

TEXT:
`;

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return json({ error: "method" }, 405);
    if (!env.LLM_SECRET || request.headers.get("x-llm-secret") !== env.LLM_SECRET) {
      return json({ error: "forbidden" }, 403);
    }
    let body;
    try {
      body = await request.json();
    } catch {
      return json({ error: "json" }, 400);
    }
    const text = String(body.text || "").slice(0, 14000);
    const instruction = String(body.prompt || PROMPT);
    const maxTokens = Number(body.max_tokens || 900);
    if (!text.trim()) return json({ error: "empty" }, 400);
    try {
      const model = String(body.model || env.LLM_MODEL || "@cf/meta/llama-3.3-70b-instruct-fp8-fast");
      const out = await env.AI.run(model, {
        messages: [
          { role: "system", content: "You reply only with JSON." },
          { role: "user", content: instruction + text },
        ],
        max_tokens: maxTokens,
      });
      return json({ answer: (out && (out.response || out.result)) || "" });
    } catch (err) {
      return json({ error: String((err && err.message) || err) }, 500);
    }
  },
};
