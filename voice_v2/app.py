from io import BytesIO
import edge_tts
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse

import os
import socket
import uvicorn
app = FastAPI()

VOICES = {
    "English (India - Male, Prabhat)": "en-IN-PrabhatNeural",
    "English (India - Female, Neerja)": "en-IN-NeerjaNeural",
    "English (US - Male, Guy)": "en-US-GuyNeural",
    "Hindi (Male, Madhur)": "hi-IN-MadhurNeural",
    "Hindi (Female, Swara)": "hi-IN-SwaraNeural",
}

HTML_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Text to Voice Generator</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; max-width: 720px; margin: 40px auto; padding: 0 20px; }
    h1 { font-size: 1.6rem; margin-bottom: 16px; }
    textarea { width: 100%; height: 180px; padding: 12px; border-radius: 8px; border: 1px solid #334155; background: #1e293b; color: #f8fafc; font-size: 1rem; box-sizing: border-box; }
    .controls { display: flex; gap: 12px; margin: 14px 0; flex-wrap: wrap; }
    select, input, button { padding: 10px 14px; border-radius: 8px; border: 1px solid #334155; background: #1e293b; color: #f8fafc; font-size: 0.95rem; }
    button { background: #3b82f6; border: none; cursor: pointer; font-weight: 600; }
    button:hover { background: #2563eb; }
    button:disabled { opacity: 0.6; cursor: not-allowed; }
    #result { margin-top: 20px; display: none; }
    audio { width: 100%; margin-bottom: 10px; }
    a.download { color: #60a5fa; text-decoration: none; font-weight: 600; }
    #status { margin-top: 10px; color: #94a3b8; font-size: 0.9rem; }
  </style>
</head>
<body>
  <h1>Text to Voice Generator</h1>
  <textarea id="text" placeholder="Paste your English or Hindi text here..."></textarea>

  <div class="controls">
    <select id="voice">
      VOICE_OPTIONS
    </select>
    <select id="rate">
      <option value="-15%">Slower (-15%)</option>
      <option value="+0%" selected>Normal (0%)</option>
      <option value="+10%">Faster (+10%)</option>
      <option value="+20%">Fast (+20%)</option>
    </select>
    <button id="genBtn" onclick="generate()">Generate Audio</button>
  </div>

  <div id="status"></div>
  <div id="result">
    <audio id="player" controls></audio>
    <a id="downloadLink" class="download" download="voiceover.mp3">Download MP3</a>
  </div>

  <script>
    async function generate() {
      const text = document.getElementById("text").value.trim();
      if (!text) return alert("Enter some text first.");

      const btn = document.getElementById("genBtn");
      const status = document.getElementById("status");
      const result = document.getElementById("result");

      btn.disabled = true;
      status.textContent = "Generating audio...";
      result.style.display = "none";

      const form = new FormData();
      form.append("text", text);
      form.append("voice", document.getElementById("voice").value);
      form.append("rate", document.getElementById("rate").value);

      try {
        const res = await fetch("/generate", { method: "POST", body: form });
        if (!res.ok) throw new Error(await res.text());

        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        document.getElementById("player").src = url;
        document.getElementById("downloadLink").href = url;
        result.style.display = "block";
        status.textContent = "Done.";
      } catch (err) {
        status.textContent = "Error: " + err.message;
      } finally {
        btn.disabled = false;
      }
    }
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def home():
    options = "\n".join(
        f'<option value="{v}">{label}</option>' for label, v in VOICES.items()
    )
    return HTML_PAGE.replace("VOICE_OPTIONS", options)


@app.post("/generate")
async def generate_audio(
    text: str = Form(...),
    voice: str = Form("en-IN-PrabhatNeural"),
    rate: str = Form("+0%"),
):
    if not text.strip():
        raise HTTPException(status_code=400, detail="Text cannot be empty.")

    audio_buffer = BytesIO()
    try:
        communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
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