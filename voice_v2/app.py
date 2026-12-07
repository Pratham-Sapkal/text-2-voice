"""
Vaani - Text to Voice + Multilingual Meeting Notes

Run:  python app.py
Needs: pip install fastapi uvicorn edge-tts python-multipart

Optional environment variables
  SECRET_KEY            long random string (otherwise one is generated and saved to .vaani_secret)
  FREE_WORDS_PER_DAY    default 1000
  MAX_WORDS_PER_REQUEST default 10000
  RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET   enable real payments
  DEV_MODE=1            shows a "add test words" button (never use in production)
  COOKIE_SECURE=1       set when serving over HTTPS
  DB_PATH               sqlite file location
  PORT                  default 8000
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import string
import time
import urllib.request
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO

import edge_tts
import uvicorn
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

app = FastAPI()

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "vaani.db"))
FREE_WORDS_PER_DAY = int(os.environ.get("FREE_WORDS_PER_DAY", 1000))
MAX_WORDS_PER_REQUEST = int(os.environ.get("MAX_WORDS_PER_REQUEST", 10000))
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
DEV_MODE = os.environ.get("DEV_MODE") == "1"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
SESSION_DAYS = 30
IST = timezone(timedelta(hours=5, minutes=30))

# Word packs (price in INR). Edit freely.
PACKS = [
    {"id": "starter", "name": "Starter", "words": 5000, "price": 29},
    {"id": "creator", "name": "Creator", "words": 25000, "price": 99},
    {"id": "pro", "name": "Pro", "words": 100000, "price": 299},
]
PACK_BY_ID = {p["id"]: p for p in PACKS}


def _load_secret() -> str:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = os.path.join(BASE_DIR, ".vaani_secret")
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with open(path, "w") as f:
        f.write(key)
    return key


SECRET = _load_secret().encode()

# --------------------------------------------------------------------------
# Voices (all Indian)
# --------------------------------------------------------------------------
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
    "marathi": {
        "label": "मराठी",
        "hint": "Write in Devanagari script (Marathi).",
        "sample": "नमस्कार मित्रांनो! आज आपण एका खूप रंजक विषयाबद्दल बोलणार आहोत.",
        "voices": [
            {"id": "mr-IN-ManoharNeural", "name": "Manohar", "gender": "Male", "desc": "Steady & clear"},
            {"id": "mr-IN-AarohiNeural", "name": "Aarohi", "gender": "Female", "desc": "Warm & friendly"},
        ],
    },
    "bengali": {
        "label": "বাংলা",
        "hint": "Write in Bengali script (India).",
        "sample": "নমস্কার বন্ধুরা! আজ আমরা একটি খুব মজার বিষয় নিয়ে কথা বলব।",
        "voices": [
            {"id": "bn-IN-BashkarNeural", "name": "Bashkar", "gender": "Male", "desc": "Calm & natural"},
            {"id": "bn-IN-TanishaaNeural", "name": "Tanishaa", "gender": "Female", "desc": "Bright & friendly"},
        ],
    },
    "gujarati": {
        "label": "ગુજરાતી",
        "hint": "Write in Gujarati script.",
        "sample": "નમસ્તે મિત્રો! આજે આપણે એક ખૂબ રસપ્રદ વિષય વિશે વાત કરવાના છીએ.",
        "voices": [
            {"id": "gu-IN-NiranjanNeural", "name": "Niranjan", "gender": "Male", "desc": "Clear & confident"},
            {"id": "gu-IN-DhwaniNeural", "name": "Dhwani", "gender": "Female", "desc": "Soft & pleasant"},
        ],
    },
    "tamil": {
        "label": "தமிழ்",
        "hint": "Write in Tamil script (India).",
        "sample": "வணக்கம் நண்பர்களே! இன்று நாம் ஒரு சுவாரசியமான தலைப்பைப் பற்றி பேசப் போகிறோம்.",
        "voices": [
            {"id": "ta-IN-ValluvarNeural", "name": "Valluvar", "gender": "Male", "desc": "Deep & steady"},
            {"id": "ta-IN-PallaviNeural", "name": "Pallavi", "gender": "Female", "desc": "Warm & expressive"},
        ],
    },
    "telugu": {
        "label": "తెలుగు",
        "hint": "Write in Telugu script.",
        "sample": "నమస్కారం మిత్రులారా! ఈ రోజు మనం ఒక ఆసక్తికరమైన విషయం గురించి మాట్లాడబోతున్నాం.",
        "voices": [
            {"id": "te-IN-MohanNeural", "name": "Mohan", "gender": "Male", "desc": "Clear & friendly"},
            {"id": "te-IN-ShrutiNeural", "name": "Shruti", "gender": "Female", "desc": "Gentle & clear"},
        ],
    },
    "kannada": {
        "label": "ಕನ್ನಡ",
        "hint": "Write in Kannada script.",
        "sample": "ನಮಸ್ಕಾರ ಸ್ನೇಹಿತರೇ! ಇಂದು ನಾವು ಒಂದು ಆಸಕ್ತಿದಾಯಕ ವಿಷಯದ ಬಗ್ಗೆ ಮಾತನಾಡಲಿದ್ದೇವೆ.",
        "voices": [
            {"id": "kn-IN-GaganNeural", "name": "Gagan", "gender": "Male", "desc": "Calm & confident"},
            {"id": "kn-IN-SapnaNeural", "name": "Sapna", "gender": "Female", "desc": "Soft & natural"},
        ],
    },
    "malayalam": {
        "label": "മലയാളം",
        "hint": "Write in Malayalam script.",
        "sample": "നമസ്കാരം സുഹൃത്തുക്കളേ! ഇന്ന് നമ്മൾ രസകരമായ ഒരു വിഷയത്തെക്കുറിച്ച് സംസാരിക്കാൻ പോകുന്നു.",
        "voices": [
            {"id": "ml-IN-MidhunNeural", "name": "Midhun", "gender": "Male", "desc": "Clear & warm"},
            {"id": "ml-IN-SobhanaNeural", "name": "Sobhana", "gender": "Female", "desc": "Smooth & friendly"},
        ],
    },
    "urdu": {
        "label": "اردو",
        "hint": "Write in Urdu script (India).",
        "sample": "السلام علیکم دوستو! آج ہم ایک بہت دلچسپ موضوع پر بات کریں گے۔",
        "voices": [
            {"id": "ur-IN-SalmanNeural", "name": "Salman", "gender": "Male", "desc": "Calm & clear"},
            {"id": "ur-IN-GulNeural", "name": "Gul", "gender": "Female", "desc": "Soft & friendly"},
        ],
    },
}
ALLOWED_VOICES = {v["id"] for m in VOICES.values() for v in m["voices"]}

# Languages offered for meeting-notes dictation (browser speech recognition codes).
# Availability depends on the user's browser (Chrome / Edge work best).
NOTE_LANGS = [
    {"code": "en-IN", "label": "English / Hinglish (India)"},
    {"code": "hi-IN", "label": "हिन्दी Hindi"},
    {"code": "mr-IN", "label": "मराठी Marathi"},
    {"code": "bn-IN", "label": "বাংলা Bengali"},
    {"code": "gu-IN", "label": "ગુજરાતી Gujarati"},
    {"code": "ta-IN", "label": "தமிழ் Tamil"},
    {"code": "te-IN", "label": "తెలుగు Telugu"},
    {"code": "kn-IN", "label": "ಕನ್ನಡ Kannada"},
    {"code": "ml-IN", "label": "മലയാളം Malayalam"},
    {"code": "pa-Guru-IN", "label": "ਪੰਜਾਬੀ Punjabi"},
    {"code": "ur-IN", "label": "اردو Urdu"},
]

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
@contextmanager
def conn():
    con = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        con.close()


def init_db():
    statements = [
        """CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            pw TEXT NOT NULL,
            paid_words INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS usage(
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            words INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, day)
        )""",
        """CREATE TABLE IF NOT EXISTS payments(
            order_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            pack_id TEXT NOT NULL,
            words INTEGER NOT NULL,
            amount_paise INTEGER NOT NULL,
            status TEXT NOT NULL,
            payment_id TEXT,
            created TEXT NOT NULL
        )""",
    ]
    with conn() as con:
        for stmt in statements:
            con.execute(stmt)


def today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def hash_pw(password: str, salt: str = None) -> str:
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"{salt}${h}"


def check_pw(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_pw(password, salt), stored)


def make_token(uid: int) -> str:
    exp = int(time.time()) + SESSION_DAYS * 86400
    payload = f"{uid}.{exp}"
    sig = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_token(token: str):
    try:
        uid, exp, sig = token.split(".")
        expect = hmac.new(SECRET, f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect) or int(exp) < time.time():
            return None
        return int(uid)
    except Exception:
        return None


def user_from_request(request: Request):
    uid = read_token(request.cookies.get("vaani_session", ""))
    if not uid:
        return None
    with conn() as con:
        return con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def require_user(request: Request):
    user = user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please log in first.")
    return user


def session_response(payload: dict, uid: int) -> JSONResponse:
    resp = JSONResponse(payload)
    resp.set_cookie(
        "vaani_session", make_token(uid), max_age=SESSION_DAYS * 86400,
        httponly=True, samesite="lax", secure=COOKIE_SECURE,
    )
    return resp


# --------------------------------------------------------------------------
# Word wallet
# --------------------------------------------------------------------------
def count_words(text: str) -> int:
    return len(text.split())


def get_balance(con, uid: int):
    row = con.execute("SELECT words FROM usage WHERE user_id=? AND day=?", (uid, today())).fetchone()
    used = row["words"] if row else 0
    paid = con.execute("SELECT paid_words FROM users WHERE id=?", (uid,)).fetchone()["paid_words"]
    return max(0, FREE_WORDS_PER_DAY - used), paid


def balance_for(uid: int):
    with conn() as con:
        return get_balance(con, uid)


def spend_words(uid: int, words: int) -> bool:
    """Deduct words: free daily allowance first, then paid words. False if not enough."""
    with conn() as con:
        free_left, paid = get_balance(con, uid)
        if words > free_left + paid:
            return False
        from_free = min(words, free_left)
        from_paid = words - from_free
        if from_free:
            con.execute(
                "INSERT INTO usage(user_id, day, words) VALUES(?,?,?) "
                "ON CONFLICT(user_id, day) DO UPDATE SET words = words + excluded.words",
                (uid, today(), from_free),
            )
        if from_paid:
            con.execute("UPDATE users SET paid_words = paid_words - ? WHERE id=?", (from_paid, uid))
        return True


# --------------------------------------------------------------------------
# Text to speech
# --------------------------------------------------------------------------
RATE_RE = re.compile(r"^[+-]\d{1,3}%$")
PITCH_RE = re.compile(r"^[+-]\d{1,3}Hz$")


def split_text(text: str, limit: int = 1800):
    """Split a long script into chunks at sentence boundaries."""
    parts = re.split(r"(?<=[.!?।॥۔؟\n])\s+", text.strip())
    chunks, cur = [], ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        while len(p) > limit:  # a single very long sentence
            if cur:
                chunks.append(cur)
                cur = ""
            cut = p.rfind(" ", 0, limit)
            if cut <= 0:
                cut = limit
            chunks.append(p[:cut])
            p = p[cut:].strip()
        if not p:
            continue
        if cur and len(cur) + len(p) + 1 > limit:
            chunks.append(cur)
            cur = p
        else:
            cur = f"{cur} {p}".strip()
    if cur:
        chunks.append(cur)
    return chunks


async def synthesize(text: str, voice: str, rate: str, pitch: str) -> BytesIO:
    buf = BytesIO()
    for piece in split_text(text):
        communicate = edge_tts.Communicate(text=piece, voice=voice, rate=rate, pitch=pitch)
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                buf.write(chunk["data"])
    buf.seek(0)
    return buf


# --------------------------------------------------------------------------
# Payments (Razorpay)
# --------------------------------------------------------------------------
def razorpay_create_order(amount_paise: int, receipt: str) -> dict:
    auth = base64.b64encode(f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode()).decode()
    body = json.dumps({"amount": amount_paise, "currency": "INR", "receipt": receipt}).encode()
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def razorpay_signature_ok(order_id: str, payment_id: str, signature: str) -> bool:
    expect = hmac.new(
        RAZORPAY_KEY_SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expect, signature or "")


# --------------------------------------------------------------------------
# Meeting notes (summary / action items / decisions)
# --------------------------------------------------------------------------
PUNCT = string.punctuation + "।॥“”‘’…،؟"

STOP = set(
    """the a an and or to of in is it that this for on with as at by be are was were i you we they he she so but
    if then have has do does will can not no yes ok okay just also very there their our your my me us
    hai hain ho tha thi the ka ki ke ko se me mein par aur toh to ye yeh woh wo hum aap nahi na bhi kya kuch
    ek isko usko jo jab tab abhi phir raha rahe rahi kar karo karna
    है हैं का की के को से में पर और तो ये यह वो हम आप नहीं भी क्या था थी थे कुछ एक जो जब तब अभी फिर रहा रहे रही
    आहे आणि हे ते मी तू आम्ही तुम्ही
    এবং আমি আপনি এটা সেটা
    மற்றும் இது அது நான்
    మరియు ఇది అది నేను
    ಮತ್ತು ಇದು ಅದು ನಾನು
    ഒപ്പം ഇത് അത് ഞാൻ
    અને આ તે હું
    ਅਤੇ ਇਹ ਉਹ ਮੈਂ
    اور یہ وہ میں""".split()
)

# Keyword heuristics (not AI): sentences containing these are flagged.
ACTION_KEYS = [
    # English
    "need to", "needs to", "should ", "must ", "action item", "deadline", "follow up", "follow-up", "assign",
    "will send", "will share", "will prepare", "will check", "by tomorrow", "by monday", "by friday",
    "next week", "to do", "todo", "please send", "please share", "finalize", "schedule",
    # Hinglish
    "karna hai", "karni hai", "karna padega", "karenge", "karunga", "karungi", "bhejna", "bhej do", "dena hai",
    "chahiye", "kal tak", "tak complete", "zaruri", "zaroori", "dekhna hai", "banana hai", "hona chahiye",
    # Hindi / Marathi
    "करना है", "करनी है", "करेंगे", "करूँगा", "करूंगा", "करूँगी", "चाहिए", "भेजना", "देना है", "बनाना है",
    "कल तक", "होना चाहिए", "पाहिजे", "करायचे", "करायचं", "करावे लागेल",
    # Other Indian languages (common "must do" phrases)
    "করতে হবে", "செய்ய வேண்டும்", "చేయాలి", "ಮಾಡಬೇಕು", "ചെയ്യണം", "કરવું પડશે", "ਕਰਨਾ ਹੈ", "کرنا ہے",
]
DECISION_KEYS = [
    "decided", "agreed", "finalized", "finalised", "approved", "confirmed", "we will go with", "final decision",
    "tay hua", "tay kiya", "fix hai", "final hai", "decide kiya", "manzoor",
    "तय", "फैसला", "निर्णय", "मंजूर", "तय्य", "ठरले", "নির্ণয়", "முடிவு", "నిర్ణయ", "ತೀರ್ಮಾನ", "തീരുമാനം",
    "નક્કી", "ਫੈਸਲਾ", "فیصلہ",
]

TAG_RE = re.compile(r"^\s*\[[A-Za-z\-]{2,12}\]\s*", re.MULTILINE)


def note_tokens(s: str):
    return [t for t in (w.strip(PUNCT) for w in s.lower().split()) if t]


def note_sentences(text: str):
    return [s.strip() for s in re.split(r"(?<=[.!?।॥؟])\s+|\n+", text) if s.strip()]


def build_notes(transcript: str) -> dict:
    text = TAG_RE.sub("", transcript)
    sents = note_sentences(text)
    freq = Counter(
        t for s in sents for t in note_tokens(s) if t not in STOP and len(t) >= 2 and not t.isdigit()
    )

    def score(s):
        toks = note_tokens(s)
        return sum(freq.get(t, 0) for t in toks) / (len(toks) or 1) ** 0.5

    if len(sents) <= 5:
        summary = sents
    else:
        eligible = [(i, s) for i, s in enumerate(sents) if len(note_tokens(s)) >= 4]
        top = sorted(eligible, key=lambda x: score(x[1]), reverse=True)[:5]
        summary = [s for _, s in sorted(top)]

    def pick(keys, cap):
        out, seen = [], set()
        for s in sents:
            low = s.lower()
            if any(k in low for k in keys) and s not in seen:
                seen.add(s)
                out.append(s)
            if len(out) >= cap:
                break
        return out

    return {
        "summary": summary,
        "actions": pick(ACTION_KEYS, 15),
        "decisions": pick(DECISION_KEYS, 10),
        "word_count": count_words(text),
    }


# --------------------------------------------------------------------------
# Request models
# --------------------------------------------------------------------------
class Creds(BaseModel):
    email: str
    password: str


class PackReq(BaseModel):
    pack_id: str


class VerifyReq(BaseModel):
    order_id: str
    payment_id: str
    signature: str


class NotesReq(BaseModel):
    transcript: str


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@app.on_event("startup")
def _startup():
    init_db()


@app.get("/", response_class=HTMLResponse)
async def home():
    cfg = {
        "voices": VOICES,
        "packs": PACKS,
        "free_per_day": FREE_WORDS_PER_DAY,
        "max_words": MAX_WORDS_PER_REQUEST,
        "note_langs": NOTE_LANGS,
        "razorpay_key": RAZORPAY_KEY_ID,
        "dev": DEV_MODE,
    }
    return HTML_PAGE.replace("__CONFIG__", json.dumps(cfg, ensure_ascii=False))


@app.get("/api/me")
def me(request: Request):
    user = user_from_request(request)
    if not user:
        return {"logged_in": False}
    free_left, paid = balance_for(user["id"])
    return {"logged_in": True, "email": user["email"], "free_left": free_left, "paid_words": paid}


@app.post("/api/signup")
def signup(c: Creds):
    email = c.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Enter a valid email.")
    if len(c.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters.")
    try:
        with conn() as con:
            cur = con.execute(
                "INSERT INTO users(email, pw, created) VALUES(?,?,?)",
                (email, hash_pw(c.password), datetime.now(IST).isoformat()),
            )
            uid = cur.lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(400, "This email is already registered. Please log in.")
    return session_response({"ok": True}, uid)


@app.post("/api/login")
def login(c: Creds):
    email = c.email.strip().lower()
    with conn() as con:
        user = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not user or not check_pw(c.password, user["pw"]):
        raise HTTPException(401, "Wrong email or password.")
    return session_response({"ok": True}, user["id"])


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("vaani_session")
    return resp


@app.post("/generate")
async def generate_audio(
    request: Request,
    text: str = Form(...),
    voice: str = Form("en-IN-PrabhatNeural"),
    rate: str = Form("+0%"),
    pitch: str = Form("+0Hz"),
):
    user = require_user(request)
    text = text.strip()
    if not text:
        raise HTTPException(400, "Text cannot be empty.")
    if voice not in ALLOWED_VOICES:
        raise HTTPException(400, "Unknown voice.")
    if not RATE_RE.match(rate) or not PITCH_RE.match(pitch):
        raise HTTPException(400, "Invalid speed or pitch.")

    words = count_words(text)
    if words > MAX_WORDS_PER_REQUEST:
        raise HTTPException(400, f"Script too long. Maximum {MAX_WORDS_PER_REQUEST:,} words at a time.")

    free_left, paid = balance_for(user["id"])
    if words > free_left + paid:
        need = words - free_left - paid
        raise HTTPException(
            402,
            f"Your script has {words:,} words but you have {free_left + paid:,} left. "
            f"Buy at least {need:,} more words to continue.",
        )

    try:
        audio = await synthesize(text, voice, rate, pitch)
    except Exception as e:
        raise HTTPException(502, f"TTS failed: {e}")

    # Charge only after the audio was generated successfully.
    if not spend_words(user["id"], words):
        raise HTTPException(402, "Not enough words left. Please buy a pack.")

    return StreamingResponse(
        audio,
        media_type="audio/mpeg",
        headers={"Content-Disposition": 'attachment; filename="voiceover.mp3"'},
    )


@app.post("/api/pay/create")
def pay_create(req: PackReq, request: Request):
    user = require_user(request)
    pack = PACK_BY_ID.get(req.pack_id)
    if not pack:
        raise HTTPException(400, "Unknown pack.")
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        raise HTTPException(503, "Payments are not set up yet. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET.")
    amount = pack["price"] * 100
    try:
        order = razorpay_create_order(amount, f"u{user['id']}-{int(time.time())}")
    except Exception as e:
        raise HTTPException(502, f"Could not create payment order: {e}")
    with conn() as con:
        con.execute(
            "INSERT INTO payments(order_id, user_id, pack_id, words, amount_paise, status, created) "
            "VALUES(?,?,?,?,?,?,?)",
            (order["id"], user["id"], pack["id"], pack["words"], amount, "created", datetime.now(IST).isoformat()),
        )
    return {
        "order_id": order["id"], "amount": amount, "key_id": RAZORPAY_KEY_ID,
        "description": f"{pack['name']} - {pack['words']:,} words",
    }


@app.post("/api/pay/verify")
def pay_verify(req: VerifyReq, request: Request):
    user = require_user(request)
    if not razorpay_signature_ok(req.order_id, req.payment_id, req.signature):
        raise HTTPException(400, "Payment verification failed.")
    with conn() as con:
        pay = con.execute(
            "SELECT * FROM payments WHERE order_id=? AND user_id=?", (req.order_id, user["id"])
        ).fetchone()
        if not pay:
            raise HTTPException(404, "Order not found.")
        if pay["status"] != "paid":  # idempotent: never credit twice
            con.execute(
                "UPDATE payments SET status='paid', payment_id=? WHERE order_id=?",
                (req.payment_id, req.order_id),
            )
            con.execute("UPDATE users SET paid_words = paid_words + ? WHERE id=?", (pay["words"], user["id"]))
    return {"ok": True}


@app.post("/api/dev/grant")
def dev_grant(request: Request):
    if not DEV_MODE:
        raise HTTPException(404, "Not found.")
    user = require_user(request)
    with conn() as con:
        con.execute("UPDATE users SET paid_words = paid_words + 5000 WHERE id=?", (user["id"],))
    return {"ok": True}


@app.post("/api/notes")
def notes(req: NotesReq):
    transcript = req.transcript.strip()
    if not transcript:
        raise HTTPException(400, "Transcript is empty.")
    if len(transcript) > 200_000:
        raise HTTPException(400, "Transcript too long.")
    return build_notes(transcript)


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------
HTML_PAGE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Vaani · Voice &amp; Meeting Notes</title>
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
      padding: 22px 16px 60px;
    }
    .wrap { max-width: 780px; margin: 0 auto; }
    .topbar { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 6px; }
    .logo { font-size: 1.8rem; font-weight: 700; letter-spacing: .5px;
      background: linear-gradient(90deg, var(--accent3), var(--accent), var(--accent2));
      -webkit-background-clip: text; background-clip: text; color: transparent; }
    .tag { color: var(--muted); font-size: .9rem; margin-bottom: 16px; }
    #acct { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .chip { font-size: .8rem; padding: 6px 10px; border-radius: 999px; background: rgba(255,255,255,.08); border: 1px solid var(--border); }
    .chip b { color: var(--accent3); }
    .pill { padding: 8px 14px; border-radius: 999px; border: none; cursor: pointer; font: 600 .85rem inherit; font-family: inherit; color: #fff;
      background: linear-gradient(135deg, var(--accent), var(--accent2)); }
    .link { background: none; border: none; color: var(--accent3); cursor: pointer; font: 500 .85rem inherit; font-family: inherit; }
    .link:hover { text-decoration: underline; }

    .card { background: var(--card); border: 1px solid var(--border); border-radius: 20px;
      padding: 20px; backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
      box-shadow: 0 20px 50px rgba(0,0,0,.35); }

    .tabs { display: flex; flex-wrap: wrap; gap: 8px; background: rgba(0,0,0,.25); padding: 6px; border-radius: 14px; margin-bottom: 14px; }
    .tab { flex: 1; min-width: 84px; padding: 10px; border: none; border-radius: 10px; background: transparent;
      color: var(--muted); font: 600 .95rem inherit; font-family: inherit; cursor: pointer; transition: .2s; }
    .tab.active { color: #fff; background: linear-gradient(135deg, var(--accent), var(--accent2)); box-shadow: 0 6px 18px rgba(139,92,246,.4); }
    .main-tabs { margin-bottom: 16px; }

    .hint { color: var(--muted); font-size: .85rem; margin: 0 0 10px; }
    textarea, input[type=email], input[type=password], select {
      width: 100%; padding: 14px; border-radius: 14px; border: 1px solid var(--border);
      background: rgba(0,0,0,.28); color: var(--text); font: 1rem/1.5 inherit; font-family: inherit; outline: none; transition: .2s; }
    textarea { height: 170px; resize: vertical; }
    select option { color: #111; }
    textarea:focus, input:focus, select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(139,92,246,.25); }
    .row { display: flex; justify-content: space-between; align-items: center; margin-top: 8px; gap: 10px; flex-wrap: wrap; }
    .count { color: var(--muted); font-size: .8rem; }
    .count.warn { color: #fbbf24; }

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

    .big { width: 100%; margin-top: 22px; padding: 15px; border: none; border-radius: 14px; cursor: pointer;
      font: 600 1.05rem inherit; font-family: inherit; color: #fff;
      background: linear-gradient(135deg, var(--accent), var(--accent2)); box-shadow: 0 10px 28px rgba(236,72,153,.35); transition: .2s; }
    .big:hover { transform: translateY(-2px); filter: brightness(1.08); }
    .big:disabled { opacity: .6; cursor: wait; transform: none; }
    .ghost { padding: 10px 16px; border-radius: 12px; border: 1px solid var(--border); background: rgba(255,255,255,.06);
      color: var(--text); cursor: pointer; font: 500 .9rem inherit; font-family: inherit; }
    .ghost:hover { background: rgba(255,255,255,.12); }
    .rec { background: linear-gradient(135deg, #ef4444, #f97316); border: none; color: #fff; font-weight: 600; }
    .rec.on { animation: pulse 1.2s infinite; }
    @keyframes pulse { 0%,100% { box-shadow: 0 0 0 0 rgba(239,68,68,.6); } 50% { box-shadow: 0 0 0 10px rgba(239,68,68,0); } }

    .status { margin-top: 12px; text-align: center; color: var(--muted); font-size: .9rem; min-height: 1.2em; }
    .status.err { color: #fca5a5; }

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

    .ctrl { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
    .ctrl select { width: auto; flex: 1; min-width: 200px; padding: 10px 12px; }
    #interim { color: var(--muted); font-size: .9rem; min-height: 1.4em; margin-top: 6px; font-style: italic; }
    #notesText { height: 230px; }
    .out { margin-top: 18px; display: none; }
    .block { background: rgba(0,0,0,.25); border: 1px solid var(--border); border-radius: 14px; padding: 14px 16px; margin-bottom: 12px; }
    .block h4 { margin: 0 0 8px; font-size: .95rem; }
    .block ul { margin: 0; padding-left: 20px; } .block li { margin: 4px 0; line-height: 1.5; }
    .empty { color: var(--muted); font-size: .85rem; }
    .warnbox { background: rgba(251,191,36,.12); border: 1px solid rgba(251,191,36,.4); color: #fde68a; padding: 10px 12px; border-radius: 12px; font-size: .82rem; margin-bottom: 12px; display: none; }

    .modal { position: fixed; inset: 0; background: rgba(5,8,20,.7); display: none; align-items: center; justify-content: center; padding: 16px; z-index: 10; }
    .modal.on { display: flex; }
    .sheet { width: 100%; max-width: 420px; background: #141a38; border: 1px solid var(--border); border-radius: 20px; padding: 22px; }
    .sheet h2 { margin: 0 0 14px; font-size: 1.2rem; }
    .sheet input { margin-bottom: 10px; }
    .packs { display: grid; gap: 10px; }
    .pack { display: flex; justify-content: space-between; align-items: center; padding: 14px; border-radius: 14px; border: 1px solid var(--border);
      background: rgba(255,255,255,.05); color: var(--text); cursor: pointer; font-family: inherit; text-align: left; }
    .pack:hover { border-color: var(--accent); }
    .pack .p-name { font-weight: 600; } .pack .p-words { color: var(--muted); font-size: .8rem; }
    .pack .p-price { font-weight: 700; font-size: 1.1rem; color: var(--accent3); }
    footer { text-align: center; color: var(--muted); font-size: .75rem; margin-top: 22px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div class="logo">🎙️ Vaani</div>
      <div id="acct"></div>
    </div>
    <div class="tag">Voices in 10 Indian languages + Hinglish · Meeting notes in Indian languages</div>

    <div class="tabs main-tabs">
      <button class="tab active" id="mtVoice" onclick="showPane('voice')">🎙️ Text to Voice</button>
      <button class="tab" id="mtNotes" onclick="showPane('notes')">📝 Meeting Notes</button>
    </div>

    <!-- ============ VOICE PANE ============ -->
    <div class="card" id="voicePane">
      <div class="tabs" id="tabs"></div>
      <p class="hint" id="hint"></p>
      <textarea id="text" placeholder="Type or paste your script here..."></textarea>
      <div class="row">
        <button class="link" onclick="useSample()">✨ Try sample text</button>
        <span class="count" id="wc"></span>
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

      <button class="big" id="genBtn" onclick="generate()">Generate Audio</button>
      <div class="bars" id="bars"><span></span><span></span><span></span><span></span><span></span><span></span><span></span><span></span></div>
      <div class="status" id="status"></div>

      <div id="result">
        <audio id="player" controls></audio>
        <a id="downloadLink" class="dl" download="voiceover.mp3">⬇ Download MP3</a>
      </div>
    </div>

    <!-- ============ NOTES PANE ============ -->
    <div class="card" id="notesPane" style="display:none">
      <p class="hint">Speak in any Indian language, switch language any time during the meeting, then turn the transcript into notes. Free to use.</p>
      <div class="warnbox" id="notesWarn"></div>
      <div class="ctrl">
        <select id="noteLang"></select>
        <button class="ghost rec" id="recBtn" onclick="toggleRec()">● Start recording</button>
      </div>
      <div id="interim"></div>
      <textarea id="notesText" placeholder="Your transcript appears here. You can also type or edit it."></textarea>
      <div class="row">
        <button class="link" onclick="clearNotes()">Clear</button>
        <span class="count" id="notesCount"></span>
      </div>
      <button class="big" onclick="makeNotes()">Create meeting notes</button>
      <div class="status" id="notesStatus"></div>

      <div class="out" id="notesOut">
        <div class="block"><h4>📌 Summary</h4><div id="oSummary"></div></div>
        <div class="block"><h4>✅ Action items</h4><div id="oActions"></div></div>
        <div class="block"><h4>🤝 Decisions</h4><div id="oDecisions"></div></div>
        <div class="ctrl">
          <button class="ghost" onclick="copyNotes()">Copy</button>
          <button class="ghost" onclick="downloadNotes()">⬇ Download .txt</button>
          <button class="ghost" onclick="readAloud()">🔊 Read summary aloud</button>
        </div>
        <p class="hint">Summary and action items are picked by simple keyword rules, so please review them. Action and decision detection works best for English, Hinglish and Hindi.</p>
      </div>
    </div>
    <footer>Voices by Microsoft Edge neural TTS · Speech recognition by your browser</footer>
  </div>

  <!-- Auth modal -->
  <div class="modal" id="authModal" onclick="if(event.target===this)closeModals()">
    <div class="sheet">
      <h2 id="authTitle">Log in</h2>
      <input type="email" id="email" placeholder="Email" autocomplete="email">
      <input type="password" id="password" placeholder="Password (min 6 characters)" autocomplete="current-password">
      <div class="status err" id="authErr"></div>
      <button class="big" style="margin-top:8px" onclick="submitAuth()" id="authBtn">Log in</button>
      <div class="row" style="justify-content:center"><button class="link" id="authSwitch" onclick="toggleAuth()">New here? Create an account</button></div>
    </div>
  </div>

  <!-- Buy modal -->
  <div class="modal" id="buyModal" onclick="if(event.target===this)closeModals()">
    <div class="sheet">
      <h2>Buy words</h2>
      <p class="hint" id="buyInfo"></p>
      <div class="packs" id="packs"></div>
      <div class="status err" id="buyErr"></div>
    </div>
  </div>

  <script>
    const CFG = __CONFIG__;
    const DATA = CFG.voices;
    let mode = "hinglish", voice = null, me = { logged_in: false };
    let authMode = "login";
    const $ = id => document.getElementById(id);
    const fmt = n => Number(n).toLocaleString("en-IN");
    const wordCount = s => { const t = s.trim(); return t ? t.split(/\s+/).length : 0; };

    async function api(path, opts = {}) {
      const res = await fetch(path, { credentials: "same-origin", ...opts });
      if (!res.ok) {
        const t = await res.text();
        let msg = t;
        try { const d = JSON.parse(t).detail; msg = typeof d === "string" ? d : JSON.stringify(d); } catch (e) {}
        const err = new Error(msg); err.status = res.status; throw err;
      }
      return res;
    }
    const postJSON = (p, body) => api(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(r => r.json());

    /* ---------- account ---------- */
    async function refreshMe() {
      try { me = await (await api("/api/me")).json(); } catch (e) { me = { logged_in: false }; }
      renderAcct(); updateWc();
    }
    function renderAcct() {
      const a = $("acct");
      if (!me.logged_in) { a.innerHTML = '<button class="pill" onclick="openAuth()">Log in / Sign up</button>'; return; }
      a.innerHTML = '<span class="chip">🎁 Free today <b>' + fmt(me.free_left) + '</b></span>' +
        '<span class="chip">💎 Paid <b>' + fmt(me.paid_words) + '</b></span>' +
        '<button class="pill" onclick="openBuy()">Buy words</button>' +
        '<button class="link" onclick="logout()">Logout</button>';
    }
    function closeModals() { $("authModal").classList.remove("on"); $("buyModal").classList.remove("on"); }
    function openAuth() { $("authErr").textContent = ""; $("authModal").classList.add("on"); $("email").focus(); }
    function toggleAuth() {
      authMode = authMode === "login" ? "signup" : "login";
      $("authTitle").textContent = authMode === "login" ? "Log in" : "Create account";
      $("authBtn").textContent = authMode === "login" ? "Log in" : "Sign up";
      $("authSwitch").textContent = authMode === "login" ? "New here? Create an account" : "Already have an account? Log in";
      $("password").autocomplete = authMode === "login" ? "current-password" : "new-password";
    }
    async function submitAuth() {
      $("authErr").textContent = "";
      try {
        await postJSON("/api/" + authMode, { email: $("email").value, password: $("password").value });
        $("password").value = "";
        closeModals(); await refreshMe();
      } catch (e) { $("authErr").textContent = e.message; }
    }
    async function logout() { await postJSON("/api/logout", {}); await refreshMe(); }

    /* ---------- buy ---------- */
    function openBuy() {
      if (!me.logged_in) return openAuth();
      $("buyErr").textContent = "";
      $("buyInfo").textContent = "Everyone gets " + fmt(CFG.free_per_day) + " free words every day. Packs never expire and are used after your free words.";
      let html = CFG.packs.map(p =>
        '<button class="pack" onclick="buy(\'' + p.id + '\')"><div><div class="p-name">' + p.name + '</div><div class="p-words">' + fmt(p.words) + ' words</div></div><div class="p-price">₹' + p.price + '</div></button>').join("");
      if (CFG.dev) html += '<button class="pack" onclick="devGrant()"><div><div class="p-name">Dev: add 5,000 test words</div><div class="p-words">Only visible in DEV_MODE</div></div></button>';
      $("packs").innerHTML = html;
      $("buyModal").classList.add("on");
    }
    function loadRzp() {
      return new Promise((resolve, reject) => {
        if (window.Razorpay) return resolve();
        const s = document.createElement("script");
        s.src = "https://checkout.razorpay.com/v1/checkout.js";
        s.onload = resolve; s.onerror = () => reject(new Error("Could not load payment window."));
        document.head.appendChild(s);
      });
    }
    async function buy(packId) {
      $("buyErr").textContent = "";
      try {
        const o = await postJSON("/api/pay/create", { pack_id: packId });
        await loadRzp();
        const rzp = new Razorpay({
          key: o.key_id, amount: o.amount, currency: "INR", name: "Vaani", description: o.description, order_id: o.order_id,
          handler: async r => {
            try {
              await postJSON("/api/pay/verify", { order_id: r.razorpay_order_id, payment_id: r.razorpay_payment_id, signature: r.razorpay_signature });
              closeModals(); await refreshMe(); setStatus("Payment successful. Words added!");
            } catch (e) { $("buyErr").textContent = e.message; }
          },
        });
        rzp.open();
      } catch (e) { $("buyErr").textContent = e.message; }
    }
    async function devGrant() { try { await postJSON("/api/dev/grant", {}); closeModals(); await refreshMe(); } catch (e) { $("buyErr").textContent = e.message; } }

    /* ---------- panes ---------- */
    function showPane(p) {
      $("voicePane").style.display = p === "voice" ? "" : "none";
      $("notesPane").style.display = p === "notes" ? "" : "none";
      $("mtVoice").classList.toggle("active", p === "voice");
      $("mtNotes").classList.toggle("active", p === "notes");
    }

    /* ---------- voice ---------- */
    function renderTabs() {
      $("tabs").innerHTML = Object.entries(DATA).map(([k, m]) =>
        '<button class="tab ' + (k === mode ? "active" : "") + '" onclick="setMode(\'' + k + '\')">' + m.label + '</button>').join("");
    }
    function renderVoices() {
      const m = DATA[mode];
      $("hint").textContent = m.hint;
      if (!m.voices.find(v => v.id === voice)) voice = m.voices[0].id;
      $("voices").innerHTML = m.voices.map(v =>
        '<button class="voice ' + (v.id === voice ? "active" : "") + '" onclick="setVoice(\'' + v.id + '\')">' +
        '<div class="avatar ' + v.gender + '">' + (v.gender === "Male" ? "👨" : "👩") + '</div>' +
        '<div><div class="v-name">' + v.name + ' · ' + v.gender + '</div><div class="v-desc">' + v.desc + '</div></div></button>').join("");
    }
    function setMode(k) { mode = k; renderTabs(); renderVoices(); }
    function setVoice(id) { voice = id; renderVoices(); }
    function useSample() { $("text").value = DATA[mode].sample; updateWc(); }

    function updateWc() {
      const n = wordCount($("text").value), el = $("wc");
      el.classList.remove("warn");
      if (!me.logged_in) { el.textContent = fmt(n) + " words · log in to generate (" + fmt(CFG.free_per_day) + " free words daily)"; return; }
      const avail = me.free_left + me.paid_words;
      if (n > CFG.max_words) { el.classList.add("warn"); el.textContent = fmt(n) + " words · max " + fmt(CFG.max_words) + " per script"; }
      else if (n > avail) { el.classList.add("warn"); el.textContent = fmt(n) + " words · you need " + fmt(n - avail) + " more (buy a pack)"; }
      else el.textContent = fmt(n) + " words · " + fmt(avail) + " available";
    }
    function setStatus(msg, err) { const s = $("status"); s.className = "status" + (err ? " err" : ""); s.textContent = msg; }

    $("rate").oninput = () => { const v = +$("rate").value; $("rateVal").textContent = v === 0 ? "Normal" : rateStr(); };
    $("pitch").oninput = () => { $("pitchVal").textContent = (+$("pitch").value) + " Hz"; };
    $("text").oninput = updateWc;
    function rateStr() { const v = +$("rate").value; return (v >= 0 ? "+" : "") + v + "%"; }
    function pitchStr() { const v = +$("pitch").value; return (v >= 0 ? "+" : "") + v + "Hz"; }

    async function generate() {
      const text = $("text").value.trim();
      if (!text) return setStatus("Please enter some text first.", true);
      if (!me.logged_in) return openAuth();

      const btn = $("genBtn");
      btn.disabled = true; btn.textContent = "Generating...";
      setStatus("Creating your voiceover... long scripts can take a minute.");
      $("bars").classList.add("on"); $("result").style.display = "none";

      const form = new FormData();
      form.append("text", text); form.append("voice", voice);
      form.append("rate", rateStr()); form.append("pitch", pitchStr());
      try {
        const res = await api("/generate", { method: "POST", body: form });
        const url = URL.createObjectURL(await res.blob());
        $("player").src = url; $("downloadLink").href = url;
        $("result").style.display = "block";
        setStatus("Done! Press play 🎧");
        $("player").play().catch(() => {});
      } catch (e) {
        setStatus(e.message, true);
        if (e.status === 401) openAuth();
        if (e.status === 402) openBuy();
      } finally {
        btn.disabled = false; btn.textContent = "Generate Audio";
        $("bars").classList.remove("on");
        refreshMe();
      }
    }

    /* ---------- meeting notes ---------- */
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    let rec = null, listening = false, lastLang = null;

    $("noteLang").innerHTML = CFG.note_langs.map(l => '<option value="' + l.code + '">' + l.label + '</option>').join("");
    $("noteLang").onchange = () => { if (listening && rec) rec.stop(); };  // onend restarts with the new language

    (function checkSupport() {
      const w = $("notesWarn"), msgs = [];
      if (!SR) msgs.push("Live dictation is not supported in this browser. Use Chrome or Edge, or type/paste your transcript.");
      else if (!window.isSecureContext) msgs.push("The microphone only works on https:// or http://localhost. On a phone, open the app through an https link (for example a tunnel), or paste a transcript.");
      if (msgs.length) { w.style.display = "block"; w.textContent = msgs.join(" "); }
    })();

    function appendTranscript(text, lang) {
      const ta = $("notesText");
      let prefix = "";
      if (lang !== lastLang || !ta.value.trim()) { prefix = (ta.value.trim() ? "\n" : "") + "[" + lang + "] "; lastLang = lang; }
      else prefix = " ";
      ta.value += prefix + text.trim();
      ta.scrollTop = ta.scrollHeight;
      updateNotesCount();
    }
    function updateNotesCount() { $("notesCount").textContent = fmt(wordCount($("notesText").value)) + " words"; }
    $("notesText").oninput = updateNotesCount;

    function startRec() {
      if (!SR) return setNotesStatus("Speech recognition is not supported in this browser.", true);
      rec = new SR();
      rec.continuous = true; rec.interimResults = true; rec.lang = $("noteLang").value;
      const lang = rec.lang;
      rec.onresult = e => {
        let interim = "";
        for (let i = e.resultIndex; i < e.results.length; i++) {
          const r = e.results[i];
          if (r.isFinal) appendTranscript(r[0].transcript, lang); else interim += r[0].transcript;
        }
        $("interim").textContent = interim;
      };
      rec.onerror = e => {
        if (e.error === "no-speech" || e.error === "aborted") return;
        listening = false; updateRecBtn();
        setNotesStatus(e.error === "not-allowed" ? "Microphone permission was blocked." : e.error === "language-not-supported" ? "This browser does not support that language." : "Recording error: " + e.error, true);
      };
      rec.onend = () => { $("interim").textContent = ""; if (listening) startRec(); };  // Chrome stops on silence, so restart
      try { rec.start(); } catch (e) {}
    }
    function toggleRec() {
      if (listening) { listening = false; if (rec) rec.stop(); updateRecBtn(); return; }
      listening = true; setNotesStatus(""); updateRecBtn(); startRec();
    }
    function updateRecBtn() { const b = $("recBtn"); b.classList.toggle("on", listening); b.textContent = listening ? "■ Stop recording" : "● Start recording"; }
    function clearNotes() { $("notesText").value = ""; lastLang = null; $("notesOut").style.display = "none"; updateNotesCount(); }
    function setNotesStatus(msg, err) { const s = $("notesStatus"); s.className = "status" + (err ? " err" : ""); s.textContent = msg; }

    let lastNotes = null;
    function fillList(id, items, emptyMsg) {
      const el = $(id); el.textContent = "";
      if (!items.length) { const p = document.createElement("div"); p.className = "empty"; p.textContent = emptyMsg; el.appendChild(p); return; }
      const ul = document.createElement("ul");
      items.forEach(t => { const li = document.createElement("li"); li.textContent = t; ul.appendChild(li); });
      el.appendChild(ul);
    }
    async function makeNotes() {
      const transcript = $("notesText").value.trim();
      if (!transcript) return setNotesStatus("Record or paste some meeting text first.", true);
      setNotesStatus("Creating notes...");
      try {
        lastNotes = await postJSON("/api/notes", { transcript });
        fillList("oSummary", lastNotes.summary, "Not enough text to summarise.");
        fillList("oActions", lastNotes.actions, "No action items detected.");
        fillList("oDecisions", lastNotes.decisions, "No decisions detected.");
        $("notesOut").style.display = "block"; setNotesStatus("");
      } catch (e) { setNotesStatus(e.message, true); }
    }
    function notesAsText() {
      if (!lastNotes) return "";
      const sec = (t, a) => t + "\n" + (a.length ? a.map(x => "- " + x).join("\n") : "- (none)") + "\n";
      return "MEETING NOTES\n" + new Date().toLocaleString("en-IN") + "\n\n" +
        sec("SUMMARY", lastNotes.summary) + "\n" + sec("ACTION ITEMS", lastNotes.actions) + "\n" + sec("DECISIONS", lastNotes.decisions) +
        "\nFULL TRANSCRIPT\n" + $("notesText").value + "\n";
    }
    function copyNotes() { navigator.clipboard.writeText(notesAsText()).then(() => setNotesStatus("Copied!")); }
    function downloadNotes() {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([notesAsText()], { type: "text/plain;charset=utf-8" }));
      a.download = "meeting-notes.txt"; a.click();
    }
    function readAloud() {
      if (!lastNotes) return;
      $("text").value = lastNotes.summary.join(" ");
      const m = { "en-IN": "hinglish", "hi-IN": "hindi", "mr-IN": "marathi", "bn-IN": "bengali", "gu-IN": "gujarati",
                  "ta-IN": "tamil", "te-IN": "telugu", "kn-IN": "kannada", "ml-IN": "malayalam", "ur-IN": "urdu" };
      if (lastLang && m[lastLang]) setMode(m[lastLang]);  // pick the voice tab matching the language spoken
      showPane("voice"); updateWc();
    }

    renderTabs(); renderVoices(); renderAcct(); updateWc(); updateNotesCount(); refreshMe();
  </script>
</body>
</html>
"""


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
    print(f"Phone Link: http://{local_ip}:{port}  (microphone notes need https or localhost)\n")
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        print("Note: Razorpay keys not set, so paid packs are disabled. Set DEV_MODE=1 to test with free credits.\n")
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
