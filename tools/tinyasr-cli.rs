//! Command-line wrapper around the tinyasr Rust API: a raw 16 kHz mono f32le file in,
//! JSON pieces out (one JSON array per line: [{"text","start","end"}, ...]).
//!
//! Used by the Telegram bot pipeline (Python) so the recognition runs in-process-free:
//! ffmpeg converts the lecture to raw f32, this binary transcribes, Python stitches.
//!
//!   tinyasr-cli --model ar.tzf --vad silero_vad.onnx --lang ar --raw audio.f32 \
//!               [--beam 4] [--threads 4] [--para tinypar.tpar] [--chunk-s 30]

use std::env;
use std::fs::File;
use std::io::{BufWriter, Read, Write};
use std::time::Instant;

fn usage() -> ! {
    eprintln!(
        "usage: tinyasr-cli --model PATH --vad PATH --lang CODE --raw PATH [--beam N] [--threads N] [--para PATH] [--chunk-s N]"
    );
    std::process::exit(2)
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 8);
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn main() {
    let mut model: Option<String> = None;
    let mut vad: Option<String> = None;
    let mut lang = String::from("ar");
    let mut raw: Option<String> = None;
    let mut para: Option<String> = None;
    let mut beam: usize = tinyasr::DEFAULT_BEAM;
    let mut threads: usize = 1;
    let mut chunk_s: f64 = 30.0;
    let mut terms: Vec<String> = Vec::new();

    let mut args = env::args().skip(1);
    while let Some(a) = args.next() {
        match a.as_str() {
            "--model" => model = args.next(),
            "--vad" => vad = args.next(),
            "--lang" => lang = args.next().unwrap_or_else(|| usage()),
            "--raw" => raw = args.next(),
            "--para" => para = args.next(),
            "--beam" => beam = args.next().and_then(|v| v.parse().ok()).unwrap_or(4),
            "--threads" => threads = args.next().and_then(|v| v.parse().ok()).unwrap_or(1),
            "--chunk-s" => chunk_s = args.next().and_then(|v| v.parse().ok()).unwrap_or(30.0),
            "--terms" => terms = args.next().unwrap_or_default().split(',').map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect(),
            "-h" | "--help" => usage(),
            other => {
                eprintln!("unknown argument: {other}");
                usage()
            }
        }
    }
    let (model, vad, raw) = match (model, vad, raw) {
        (Some(m), Some(v), Some(r)) => (m, v, r),
        _ => usage(),
    };

    let t_load = Instant::now();
    let mut models = match tinyasr::Models::load_file(&model, &vad) {
        Ok(m) => m,
        Err(e) => {
            eprintln!("model load failed: {e}");
            std::process::exit(3)
        }
    };
    if threads > 1 {
        models.set_threads(threads);
    }
    if let Some(p) = para.as_deref() {
        if let Err(e) = models.set_para_file(Some(std::path::Path::new(p))) {
            eprintln!("para model failed: {e}");
            std::process::exit(3);
        }
    }
    eprintln!(
        "loaded in {:.2}s langs={:?} chunk_ms={}",
        t_load.elapsed().as_secs_f64(),
        models.langs(),
        models.chunk_ms()
    );

    let mut tr = match tinyasr::Transcription::new(&models, &lang, beam) {
        Ok(t) => t,
        Err(e) => {
            eprintln!("transcription init failed: {e}");
            std::process::exit(3)
        }
    };

    if !terms.is_empty() {
        let refs: Vec<&str> = terms.iter().map(|s| s.as_str()).collect();
        tr.set_context_phrases(&refs, 0.0);
        eprintln!("context phrases: {}", terms.len());
    }

    let mut f = match File::open(&raw) {
        Ok(f) => f,
        Err(e) => {
            eprintln!("cannot open raw audio: {e}");
            std::process::exit(4)
        }
    };

    let stdout = std::io::stdout();
    let mut out = BufWriter::new(stdout.lock());

    let chunk_bytes = ((chunk_s * 16000.0) as usize) * 4;
    let mut buf = vec![0u8; chunk_bytes.max(4)];
    let t0 = Instant::now();
    let mut pushed_samples: usize = 0;
    let mut emitted: usize = 0;

    loop {
        let n = match f.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) => {
                eprintln!("read failed: {e}");
                std::process::exit(4)
            }
        };
        // keep whole f32 samples only (the file is always a multiple of 4 in practice)
        let n = n - (n % 4);
        let mut pcm = Vec::with_capacity(n / 4);
        for i in (0..n).step_by(4) {
            pcm.push(f32::from_le_bytes([buf[i], buf[i + 1], buf[i + 2], buf[i + 3]]));
        }
        pushed_samples += pcm.len();
        tr.push(&pcm);
        while let Some(words) = tr.next() {
            emit(&mut out, &words);
            emitted += words.len();
        }
        eprintln!(
            "pushed {:.1}s, words so far {emitted}, decoded {:.1}s, rtf {:.2}",
            pushed_samples as f64 / 16000.0,
            tr.position(),
            t0.elapsed().as_secs_f64() / (pushed_samples as f64 / 16000.0).max(0.001)
        );
    }
    tr.finish();
    while let Some(words) = tr.next() {
        emit(&mut out, &words);
        emitted += words.len();
    }
    out.flush().ok();
    let elapsed = t0.elapsed().as_secs_f64();
    let audio_s = pushed_samples as f64 / 16000.0;
    eprintln!(
        "DONE audio_s={:.1} elapsed_s={:.1} rtf={:.3} words={}",
        audio_s,
        elapsed,
        if audio_s > 0.0 { elapsed / audio_s } else { 0.0 },
        emitted
    );
}

fn emit(out: &mut BufWriter<std::io::StdoutLock>, words: &[tinyasr::Word]) {
    let items: Vec<String> = words
        .iter()
        .map(|w| {
            format!(
                "{{\"text\":\"{}\",\"start\":{:.2},\"end\":{:.2},\"join\":{}}}",
                json_escape(&w.text),
                w.start,
                w.end,
                w.join
            )
        })
        .collect();
    writeln!(out, "[{}]", items.join(",")).ok();
}
