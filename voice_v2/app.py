import json
import os
import socket
from io import BytesIO

import edge_tts
import uvicorn
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse

app = FastAPI()

# Language mode -> list of Indian voices (male + female)
VOICES = {
    "english": {
        "label": "English",
        "hint": "Indian-accent English. Paste normal English text.",
        "sample": "Hello! Welcome to our channel. Today we are going to explore something truly exciting.",
        "voices": [
            {"id": "en-IN-PrabhatNeural", "name": "Prabhat", "gender": "Male", "desc": "Warm & clear"},
            {"id": "en-IN-NeerjaNeural", "name": "Neerja", "gender": "Female", "desc": "Friendly & bright"},
            {"id": "en-IN-NeerjaExpressiveNeural", "name": "Neerja Expressive", "gender": "Female", "desc": "Lively storytelling"},
        ],
    },
    "hinglish": {
        "label": "Hinglish",
        "hint": "Write Hindi in English letters (e.g. 'Kaise ho dost?'). Indian English voices read Hinglish most naturally.",
        "sample": "Namaste dosto! Aaj hum ek bahut mast cheez seekhne wale hain, toh video ko end tak zaroor dekhna.",
        "voices": [
            {"id": "en-IN-PrabhatNeural", "name": "Prabhat", "gender": "Male", "desc": "Best for Roman Hinglish"},
            {"id": "en-IN-NeerjaNeural", "name": "Neerja", "gender": "Female", "desc": "Best for Roman Hinglish"},
            {"id": "hi-IN-MadhurNeural", "name": "Madhur", "gender": "Male", "desc": "Hindi accent, mixes English words"},
            {"id": "hi-IN-SwaraNeural", "name": "Swara", "gender": "Female", "desc": "Hindi accent, mixes English words"},
        ],
    },
    "hindi": {
        "label": "हिन्दी",
        "hint": "Write in Devanagari script for the most natural Hindi.",
        "sample": "नमस्ते दोस्तों! आज हम एक बहुत ही दिलचस्प विषय के बारे में बात करने वाले हैं।",
        "voices": [
            {"id": "hi-IN-MadhurNeural", "name": "Madhur", "gender": "Male", "desc": "Calm & confident"},
            {"id": "hi-IN-SwaraNeural", "name": "Swara", "gender": "Female", "desc": "Soft & expressive"},
        ],
    },
}

ALLOWED_VOICES = {v["id"] for m in VOICES.values() for v in m["voices"]}

HTML_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Vaani · Text to Voice</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;500;600;700&family=Noto+Sans+Devanagari:wght@400;500&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg1: #0b1020; --bg2: #1a1040;
      --card: rgba(255,255,255,0.06); --border: rgba(255,255,255,0.12);
      --text: #eef2ff; --muted: #9aa4c7;
      --accent: #8b5cf6; --accent2: #ec4899; --accent3: #22d3ee;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; color: var(--text);
      font-family: 'Poppins', 'Noto Sans Devanagari', system-ui, sans-serif;
      background:
        radial-gradient(900px 500px at 10% -10%, rgba(139,92,246,.35), transparent 60%),
        radial-gradient(800px 500px at 100% 0%, rgba(236,72,153,.25), transparent 60%),
        radial-gradient(700px 500px at 50% 110%, rgba(34,211,238,.18), transparent 60%),
        linear-gradient(160deg, var(--bg1), var(--bg2));
      background-attachment: fixed;
      padding: 28px 16px 60px;
    }
    .wrap { max-width: 760px; margin: 0 auto; }
    header { text-align: center; margin-bottom: 22px; }
    .logo { font-size: 2.1rem; font-weight: 700; letter-spacing: .5px;
      background: linear-gradient(90deg, var(--accent3), var(--accent), var(--accent2));
      -webkit-background-clip: text; background-clip: text; color: transparent; }
    .tag { color: var(--muted); font-size: .95rem; margin-top: 4px; }

    .card { background: var(--card); border: 1px solid var(--border); border-radius: 20px;
      padding: 20px; backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
      box-shadow: 0 20px 50px rgba(0,0,0,.35); }

    .tabs { display: flex; gap: 8px; background: rgba(0,0,0,.25); padding: 6px; border-radius: 14px; margin-bottom: 14px; }
    .tab { flex: 1; padding: 10px; border: none; border-radius: 10px; background: transparent;
      color: var(--muted); font: 600 .95rem inherit; font-family: inherit; cursor: pointer; transition: .2s; }
    .tab.active { color: #fff; background: linear-gradient(135deg, var(--accent), var(--accent2)); box-shadow: 0 6px 18px rgba(139,92,246,.4); }

    .hint { color: var(--muted); font-size: .85rem; margin: 0 0 10px; }
    textarea { width: 100%; height: 170px; padding: 14px; border-radius: 14px; resize: vertical;
      border: 1px solid var(--border); background: rgba(0,0,0,.28); color: var(--text);
      font: 1rem/1.5 inherit; font-family: inherit; outline: none; transition: .2s; }
    textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(139,92,246,.25); }
    .row { display: flex; justify-content: space-between; align-items: center; margin-top: 8px; gap: 10px; flex-wrap: wrap; }
    .count { color: var(--muted); font-size: .8rem; }
    .link { background: none; border: none; color: var(--accent3); cursor: pointer; font: 500 .85rem inherit; font-family: inherit; }
    .link:hover { text-decoration: underline; }

    h3 { margin: 20px 0 10px; font-size: .85rem; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 1px; }
    .voices { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 10px; }
    .voice { text-align: left; padding: 12px 14px; border-radius: 14px; border: 1px solid var(--border);
      background: rgba(255,255,255,.04); color: var(--text); cursor: pointer; font-family: inherit; transition: .2s; display: flex; gap: 12px; align-items: center; }
    .voice:hover { transform: translateY(-2px); border-color: rgba(255,255,255,.3); }
    .voice.active { border-color: var(--accent); background: rgba(139,92,246,.18); box-shadow: 0 0 0 2px rgba(139,92,246,.35); }
    .avatar { width: 42px; height: 42px; border-radius: 50%; display: grid; place-items: center; font-size: 1.3rem; flex-shrink: 0; }
    .avatar.Male { background: linear-gradient(135deg, #38bdf8, #6366f1); }
    .avatar.Female { background: linear-gradient(135deg, #f472b6, #fb923c); }
    .v-name { font-weight: 600; font-size: .95rem; }
    .v-desc { color: var(--muted); font-size: .75rem; margin-top: 2px; }

    .sliders { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
    @media (max-width: 520px) { .sliders { grid-template-columns: 1fr; } }
    .slider label { display: flex; justify-content: space-between; font-size: .85rem; color: var(--muted); margin-bottom: 6px; }
    .slider label b { color: var(--text); font-weight: 600; }
    input[type=range] { width: 100%; accent-color: var(--accent); }

    #genBtn { width: 100%; margin-top: 22px; padding: 15px; border: none; border-radius: 14px; cursor: pointer;
      font: 600 1.05rem inherit; font-family: inherit; color: #fff;
      background: linear-gradient(135deg, var(--accent), var(--accent2)); box-shadow: 0 10px 28px rgba(236,72,153,.35); transition: .2s; }
    #genBtn:hover { transform: translateY(-2px); filter: brightness(1.08); }
    #genBtn:disabled { opacity: .6; cursor: wait; transform: none; }

    #status { margin-top: 12px; text-align: center; color: var(--muted); font-size: .9rem; min-height: 1.2em; }
    #status.err { color: #fca5a5; }

    .bars { display: none; justify-content: center; gap: 4px; height: 28px; align-items: flex-end; margin-top: 10px; }
    .bars.on { display: flex; }
    .bars span { width: 4px; background: linear-gradient(var(--accent3), var(--accent2)); border-radius: 3px; animation: bar 1s ease-in-out infinite; }
    .bars span:nth-child(2n) { animation-delay: .15s; } .bars span:nth-child(3n) { animation-delay: .3s; }
    @keyframes bar { 0%,100% { height: 6px; } 50% { height: 26px; } }

    #result { display: none; margin-top: 18px; padding: 16px; border-radius: 16px; background: rgba(0,0,0,.28); border: 1px solid var(--border); }
    audio { width: 100%; }
    .dl { display: inline-block; margin-top: 12px; padding: 10px 18px; border-radius: 10px; text-decoration: none;
      color: #fff; font-weight: 600; font-size: .9rem; background: rgba(34,211,238,.18); border: 1px solid rgba(34,211,238,.5); }
    .dl:hover { background: rgba(34,211,238,.3); }
    footer { text-align: center; color: var(--muted); font-size: .75rem; margin-top: 22px; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="logo">🎙️ Vaani</div>
      <div class="tag">Indian voices for English, Hinglish &amp; Hindi</div>
    </header>

    <div class="card">
      <div class="tabs" id="tabs"></div>
      <p class="hint" id="hint"></p>
      <textarea id="text" maxlength="5000" placeholder="Type or paste your text here..."></textarea>
      <div class="row">
        <button class="link" onclick="useSample()">✨ Try sample text</button>
        <span class="count"><span id="cnt">0</span> / 5000</span>
      </div>

      <h3>Choose a voice</h3>
      <div class="voices" id="voices"></div>

      <h3>Fine-tune</h3>
      <div class="sliders">
        <div class="slider">
          <label>Speed <b id="rateVal">Normal</b></label>
          <input type="range" id="rate" min="-30" max="40" step="5" value="0">
        </div>
        <div class="slider">
          <label>Pitch <b id="pitchVal">0 Hz</b></label>
          <input type="range" id="pitch" min="-20" max="20" step="2" value="0">
        </div>
      </div>

      <button id="genBtn" onclick="generate()">Generate Audio</button>
      <div class="bars" id="bars"><span></span><span></span><span></span><span></span><span></span><span></span><span></span><span></span></div>
      <div id="status"></div>

      <div id="result">
        <audio id="player" controls></audio>
        <a id="downloadLink" class="dl" download="voiceover.mp3">⬇ Download MP3</a>
      </div>
    </div>
    <footer>Powered by Microsoft Edge neural voices</footer>
  </div>

  <script>
    const DATA = __VOICES__;
    let mode = "hinglish";
    let voice = null;

    const $ = id => document.getElementById(id);

    function renderTabs() {
      $("tabs").innerHTML = Object.entries(DATA).map(([k, m]) =>
        `<button class="tab ${k === mode ? "active" : ""}" onclick="setMode('${k}')">${m.label}</button>`).join("");
    }

    function renderVoices() {
      const m = DATA[mode];
      $("hint").textContent = m.hint;
      if (!m.voices.find(v => v.id === voice)) voice = m.voices[0].id;
      $("voices").innerHTML = m.voices.map(v => `
        <button class="voice ${v.id === voice ? "active" : ""}" onclick="setVoice('${v.id}')">
          <div class="avatar ${v.gender}">${v.gender === "Male" ? "👨" : "👩"}</div>
          <div><div class="v-name">${v.name} · ${v.gender}</div><div class="v-desc">${v.desc}</div></div>
        </button>`).join("");
    }

    function setMode(k) { mode = k; renderTabs(); renderVoices(); }
    function setVoice(id) { voice = id; renderVoices(); }
    function useSample() { $("text").value = DATA[mode].sample; updateCount(); }
    function updateCount() { $("cnt").textContent = $("text").value.length; }

    function rateStr() { const v = +$("rate").value; return (v >= 0 ? "+" : "") + v + "%"; }
    function pitchStr() { const v = +$("pitch").value; return (v >= 0 ? "+" : "") + v + "Hz"; }

    $("rate").oninput = () => { const v = +$("rate").value; $("rateVal").textContent = v === 0 ? "Normal" : rateStr(); };
    $("pitch").oninput = () => { $("pitchVal").textContent = (+$("pitch").value) + " Hz"; };
    $("text").oninput = updateCount;

    async function generate() {
      const text = $("text").value.trim();
      if (!text) { $("status").className = "err"; $("status").textContent = "Please enter some text first."; return; }

      const btn = $("genBtn");
      btn.disabled = true; btn.textContent = "Generating...";
      $("status").className = ""; $("status").textContent = "Creating your voiceover...";
      $("bars").classList.add("on"); $("result").style.display = "none";

      const form = new FormData();
      form.append("text", text);
      form.append("voice", voice);
      form.append("rate", rateStr());
      form.append("pitch", pitchStr());

      try {
        const res = await fetch("/generate", { method: "POST", body: form });
        if (!res.ok) throw new Error(await res.text());
        const url = URL.createObjectURL(await res.blob());
        $("player").src = url;
        $("downloadLink").href = url;
        $("result").style.display = "block";
        $("status").textContent = "Done! Press play 🎧";
        $("player").play().catch(() => {});
      } catch (err) {
        $("status").className = "err";
        $("status").textContent = "Error: " + err.message;
      } finally {
        btn.disabled = false; btn.textContent = "Generate Audio";
        $("bars").classList.remove("on");
      }
    }

    renderTabs(); renderVoices(); updateCount();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def home():
    return HTML_PAGE.replace("__VOICES__", json.dumps(VOICES, ensure_ascii=False))


@app.post("/generate")
async def generate_audio(
    text: str = Form(...),
    voice: str = Form("en-IN-PrabhatNeural"),
    rate: str = Form("+0%"),
    pitch: str = Form("+0Hz"),
):
    if not text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty.")
    if voice not in ALLOWED_VOICES:
        raise HTTPException(status_code=400, detail="Unknown voice.")

    audio_buffer = BytesIO()
    try:
        communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_buffer.write(chunk["data"])
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TTS failed: {e}")

    audio_buffer.seek(0)
    return StreamingResponse(
        audio_buffer,
        media_type="audio/mpeg",
        headers={"Content-Disposition": 'attachment; filename="voiceover.mp3"'},
    )


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    local_ip = get_local_ip()
    print(f"\nPC Link:    http://127.0.0.1:{port}")
    print(f"Phone Link: http://{local_ip}:{port}\n")
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
