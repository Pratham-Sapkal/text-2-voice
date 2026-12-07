"""
Vaani - AI Voice Studio + Multilingual Meeting Notes

Run:  python app.py
Needs: pip install fastapi uvicorn edge-tts python-multipart

Environment variables (all optional)
  SECRET_KEY              long random string (otherwise generated and saved to .vaani_secret)
  FREE_WORDS_PER_DAY      free words per user per day (default 150)
  MAX_WORDS_PER_REQUEST   max words in one script (default 150)
  PRICE_STARTER_INR       price of the Starter pack in rupees   (no default - plan can't be bought until set)
  PRICE_CREATOR_INR       price of the Creator pack
  PRICE_PRO_INR           price of the Pro pack
  PRICE_ULTIMATE_INR      price of the Ultimate pack
  RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET   enable real payments
  DEV_MODE=1              adds an "add test words" button (never use in production)
  COOKIE_SECURE=1         set when serving over HTTPS
  DB_PATH                 sqlite file location
  PORT                    default 8000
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
FREE_WORDS_PER_DAY = int(os.environ.get("FREE_WORDS_PER_DAY", 150))
MAX_WORDS_PER_REQUEST = int(os.environ.get("MAX_WORDS_PER_REQUEST", 150))
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
DEV_MODE = os.environ.get("DEV_MODE") == "1"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"
SESSION_DAYS = 30
IST = timezone(timedelta(hours=5, minutes=30))


def _price(plan_id: str):
    """Price in rupees from PRICE_<PLAN>_INR, or None when not configured."""
    raw = os.environ.get(f"PRICE_{plan_id.upper()}_INR", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return None
    if value <= 0:
        return None
    return int(value) if value == int(value) else round(value, 2)


# Word packs. Prices come from environment variables and are never invented.
PACKS = [
    {"id": "starter", "name": "Starter", "words": 1000, "price": _price("starter")},
    {"id": "creator", "name": "Creator", "words": 5000, "price": _price("creator")},
    {"id": "pro", "name": "Pro", "words": 10000, "price": _price("pro")},
    {"id": "ultimate", "name": "Ultimate", "words": 50000, "price": _price("ultimate")},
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
        # One row per successful generation (powers the usage history in the wallet).
        """CREATE TABLE IF NOT EXISTS history(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            created TEXT NOT NULL,
            words INTEGER NOT NULL,
            free_used INTEGER NOT NULL,
            paid_used INTEGER NOT NULL,
            voice TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id, id)",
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


def spend_words(uid: int, words: int, voice: str = "") -> bool:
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
        con.execute(
            "INSERT INTO history(user_id, created, words, free_used, paid_used, voice) VALUES(?,?,?,?,?,?)",
            (uid, datetime.now(IST).isoformat(), words, from_free, from_paid, voice),
        )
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
# Meeting notes (summary / action items / decisions) - rule based, not AI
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


@app.get("/api/wallet")
def wallet(request: Request):
    """Balance plus real usage and purchase history for the wallet and account pages."""
    user = require_user(request)
    uid = user["id"]
    with conn() as con:
        free_left, paid = get_balance(con, uid)
        daily = con.execute(
            "SELECT substr(created,1,10) AS day, SUM(words) AS words FROM history "
            "WHERE user_id=? GROUP BY day ORDER BY day DESC LIMIT 14", (uid,),
        ).fetchall()
        recent = con.execute(
            "SELECT created, words, free_used, paid_used, voice FROM history "
            "WHERE user_id=? ORDER BY id DESC LIMIT 15", (uid,),
        ).fetchall()
        buys = con.execute(
            "SELECT pack_id, words, amount_paise, created FROM payments "
            "WHERE user_id=? AND status='paid' ORDER BY created DESC LIMIT 20", (uid,),
        ).fetchall()
    return {
        "email": user["email"],
        "free_left": free_left,
        "free_per_day": FREE_WORDS_PER_DAY,
        "used_today": max(0, FREE_WORDS_PER_DAY - free_left),
        "paid_words": paid,
        "daily": [{"day": r["day"], "words": r["words"]} for r in daily],
        "recent": [dict(r) for r in recent],
        "purchases": [
            {"pack_id": r["pack_id"], "words": r["words"], "amount": r["amount_paise"] / 100, "created": r["created"]}
            for r in buys
        ],
    }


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
    if not spend_words(user["id"], words, voice):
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
    if pack["price"] is None:
        raise HTTPException(503, f"The price for {pack['name']} has not been configured yet.")
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        raise HTTPException(503, "Payments are not set up yet. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET.")
    amount = int(round(pack["price"] * 100))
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
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#070b1a">
<title>Vaani · AI Voice Studio</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=Noto+Sans+Devanagari:wght@400;500;600&family=Noto+Sans+Bengali:wght@400;500&family=Noto+Sans+Gujarati:wght@400;500&family=Noto+Sans+Tamil:wght@400;500&family=Noto+Sans+Telugu:wght@400;500&family=Noto+Sans+Kannada:wght@400;500&family=Noto+Sans+Malayalam:wght@400;500&family=Noto+Naskh+Arabic:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#070b1a; --bg2:#0b1230; --panel:rgba(255,255,255,.045); --panel2:rgba(255,255,255,.08);
  --line:rgba(255,255,255,.09); --line2:rgba(255,255,255,.18);
  --text:#eef1ff; --muted:#9aa4c8; --faint:#67719a;
  --violet:#8b5cf6; --blue:#3b82f6; --cyan:#22d3ee;
  --grad:linear-gradient(135deg,#8b5cf6 0%,#3b82f6 60%,#22d3ee 130%);
  --ok:#34d399; --warn:#fbbf24; --err:#f87171;
  --r:18px; --rs:12px; --sidebar:268px; --ease:cubic-bezier(.2,.8,.2,1);
  --font:'Plus Jakarta Sans','Noto Sans Devanagari','Noto Sans Bengali','Noto Sans Gujarati','Noto Sans Tamil','Noto Sans Telugu','Noto Sans Kannada','Noto Sans Malayalam','Noto Naskh Arabic',system-ui,-apple-system,'Segoe UI',sans-serif;
}
*{box-sizing:border-box}
[hidden]{display:none!important}
html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;color:var(--text);font-family:var(--font);font-size:15px;line-height:1.55;background:var(--bg);
  background-image:radial-gradient(900px 520px at 8% -8%,rgba(139,92,246,.22),transparent 60%),radial-gradient(800px 520px at 100% 0%,rgba(59,130,246,.16),transparent 60%),radial-gradient(700px 500px at 60% 115%,rgba(34,211,238,.10),transparent 60%);
  background-attachment:fixed;-webkit-font-smoothing:antialiased}
h1,h2,h3,h4,p{margin:0}
button,input,select,textarea{font:inherit;color:inherit}
button{cursor:pointer}
:focus-visible{outline:2px solid var(--cyan);outline-offset:2px;border-radius:8px}
.skip{position:absolute;left:-999px;top:8px;background:#fff;color:#000;padding:8px 12px;border-radius:8px;z-index:100}
.skip:focus{left:8px}
.i{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex-shrink:0}
.i.fill{fill:currentColor;stroke:none}

/* ---------- shell ---------- */
.sidebar{position:fixed;inset:0 auto 0 0;width:var(--sidebar);z-index:30;display:flex;flex-direction:column;padding:18px 14px;
  background:rgba(8,12,30,.82);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border-right:1px solid var(--line);transition:width .25s var(--ease),transform .28s var(--ease)}
.brand{display:flex;align-items:center;gap:10px;padding:4px 6px 18px}
.logo-mark{width:38px;height:38px;border-radius:12px;background:var(--grad);display:grid;place-items:center;box-shadow:0 8px 24px rgba(99,102,241,.45);flex-shrink:0}
.logo-mark svg{width:22px;height:22px;stroke:#fff;fill:none;stroke-width:2.4;stroke-linecap:round}
.brand-name{font-weight:800;font-size:1.3rem;letter-spacing:.2px}
.collapse{margin-left:auto}
.icon-btn{width:38px;height:38px;border-radius:11px;border:1px solid var(--line);background:var(--panel);display:grid;place-items:center;transition:.2s;color:var(--muted)}
.icon-btn:hover{background:var(--panel2);color:var(--text)}
.nav{display:flex;flex-direction:column;gap:4px}
.nav a,.nav button.navlink{display:flex;align-items:center;gap:12px;padding:11px 12px;border-radius:12px;color:var(--muted);text-decoration:none;font-weight:600;font-size:.93rem;border:1px solid transparent;background:none;width:100%;text-align:left;transition:.18s}
.nav a:hover{background:var(--panel);color:var(--text)}
.nav a[aria-current=page]{color:#fff;background:linear-gradient(135deg,rgba(139,92,246,.30),rgba(59,130,246,.18));border-color:rgba(139,92,246,.45);box-shadow:inset 0 0 0 1px rgba(255,255,255,.04)}
.side-bottom{margin-top:auto;display:flex;flex-direction:column;gap:10px}
.user-card{display:flex;align-items:center;gap:10px;padding:10px;border-radius:14px;background:var(--panel);border:1px solid var(--line)}
.avatar-s{width:36px;height:36px;border-radius:50%;background:var(--grad);display:grid;place-items:center;font-weight:700;flex-shrink:0;text-transform:uppercase}
.user-meta{min-width:0}
.user-meta b{display:block;font-size:.85rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.user-meta small{color:var(--muted);font-size:.75rem}
.main{margin-left:var(--sidebar);min-height:100vh;transition:margin .25s var(--ease)}
.topbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;padding:12px 28px;background:rgba(7,11,26,.72);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.crumb{font-weight:700;font-size:1rem}
.menu-btn{display:none}
.top-right{margin-left:auto;display:flex;align-items:center;gap:10px}
.bal{display:flex;align-items:center;gap:8px;padding:8px 14px;border-radius:999px;background:var(--panel);border:1px solid var(--line);text-decoration:none;color:var(--text);font-weight:600;font-size:.85rem;transition:.2s}
.bal:hover{border-color:var(--line2);background:var(--panel2)}
.bal b{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.menu-wrap{position:relative}
.menu{position:absolute;right:0;top:calc(100% + 8px);min-width:210px;padding:8px;border-radius:14px;background:#10173a;border:1px solid var(--line2);box-shadow:0 20px 50px rgba(0,0,0,.5);animation:pop .16s var(--ease)}
.menu .who{padding:8px 10px 10px;border-bottom:1px solid var(--line);margin-bottom:6px;color:var(--muted);font-size:.8rem;word-break:break-all}
.menu a,.menu button{display:flex;align-items:center;gap:10px;width:100%;padding:9px 10px;border-radius:9px;border:none;background:none;color:var(--text);text-decoration:none;font-size:.9rem;text-align:left}
.menu a:hover,.menu button:hover{background:var(--panel2)}
.scrim{position:fixed;inset:0;background:rgba(3,5,15,.6);z-index:25;opacity:0;pointer-events:none;transition:.25s}
.content{padding:28px;max-width:1220px;margin:0 auto}
@keyframes pop{from{opacity:0;transform:translateY(-6px) scale(.98)}to{opacity:1;transform:none}}
@keyframes rise{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
.page{animation:rise .35s var(--ease)}
@media(min-width:901px){
  body.collapsed{--sidebar:84px}
  body.collapsed .label,body.collapsed .brand-name,body.collapsed .user-meta{display:none}
  body.collapsed .brand{flex-direction:column;gap:12px;padding-bottom:14px}
  body.collapsed .collapse{margin-left:0}
  body.collapsed .collapse svg{transform:rotate(180deg)}
  body.collapsed .nav a,body.collapsed .nav button.navlink{justify-content:center}
  body.collapsed .user-card{justify-content:center}
}
@media(max-width:900px){
  .sidebar{width:290px;transform:translateX(-104%)}
  body.drawer .sidebar{transform:none;box-shadow:0 0 60px rgba(0,0,0,.6)}
  body.drawer .scrim{opacity:1;pointer-events:auto}
  .main{margin-left:0}
  .menu-btn{display:grid}
  .collapse{display:none}
  .topbar{padding:10px 16px}
  .content{padding:18px 16px 40px}
}

/* ---------- primitives ---------- */
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:20px;backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);transition:border-color .2s,transform .2s}
.card.hover:hover{border-color:var(--line2);transform:translateY(-2px)}
.stack{display:flex;flex-direction:column;gap:16px}
.row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.spacer{flex:1}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:10px 16px;border-radius:12px;border:1px solid var(--line2);background:var(--panel2);color:var(--text);font-weight:600;font-size:.9rem;text-decoration:none;transition:transform .15s,box-shadow .2s,background .2s,opacity .2s}
.btn:hover{background:rgba(255,255,255,.13)}
.btn:active{transform:scale(.97)}
.btn:disabled{opacity:.5;cursor:not-allowed;transform:none}
.btn.primary{border:none;background:var(--grad);color:#fff;box-shadow:0 10px 28px rgba(99,102,241,.38)}
.btn.primary:hover{filter:brightness(1.1);box-shadow:0 12px 34px rgba(99,102,241,.5)}
.btn.big{padding:15px 22px;font-size:1.02rem;border-radius:14px;width:100%}
.btn.sm{padding:7px 11px;font-size:.8rem;border-radius:10px}
.btn.danger{border-color:rgba(248,113,113,.4);color:#fecaca}
.linkbtn{background:none;border:none;color:var(--cyan);font-weight:600;font-size:.85rem;padding:4px 2px}
.linkbtn:hover{text-decoration:underline}
.badge{display:inline-flex;align-items:center;gap:6px;padding:5px 12px;border-radius:999px;font-size:.78rem;font-weight:600;background:rgba(139,92,246,.16);border:1px solid rgba(139,92,246,.4);color:#d9ccff}
.badge .i{width:14px;height:14px}
.badge.ok{background:rgba(52,211,153,.12);border-color:rgba(52,211,153,.4);color:#a7f3d0}
label.lbl{display:block;font-size:.8rem;font-weight:600;color:var(--muted);margin-bottom:6px}
textarea,input[type=email],input[type=password],input[type=text],select{width:100%;padding:12px 14px;border-radius:var(--rs);border:1px solid var(--line);background:rgba(2,5,18,.55);color:var(--text);outline:none;transition:border-color .2s,box-shadow .2s}
select option{color:#111}
textarea:focus,input:focus,select:focus{border-color:var(--violet);box-shadow:0 0 0 3px rgba(139,92,246,.25)}
textarea{resize:vertical;line-height:1.65}
h1.title{font-size:clamp(1.7rem,3.2vw,2.4rem);font-weight:800;letter-spacing:-.5px;line-height:1.15}
.grad-text{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--muted)}
.page-head{margin-bottom:22px;display:flex;flex-direction:column;gap:6px}
.page-head p{color:var(--muted)}
.step-h{display:flex;align-items:center;gap:10px;margin-bottom:14px}
.step-h h2{font-size:1rem;font-weight:700}
.step{width:26px;height:26px;border-radius:50%;display:grid;place-items:center;font-size:.78rem;font-weight:700;background:var(--grad);color:#fff;flex-shrink:0}
.field-err,.form-err{color:#fca5a5;font-size:.8rem;min-height:1.1em;margin-top:4px}
.form-err{margin:8px 0}

/* sliders */
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:6px;border-radius:99px;outline-offset:6px;cursor:pointer;
  background:linear-gradient(90deg,var(--violet) var(--p,50%),rgba(255,255,255,.14) var(--p,50%))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:20px;height:20px;border-radius:50%;background:#fff;border:4px solid var(--violet);box-shadow:0 2px 10px rgba(139,92,246,.6);transition:transform .15s}
input[type=range]::-webkit-slider-thumb:hover{transform:scale(1.15)}
input[type=range]::-moz-range-thumb{width:14px;height:14px;border-radius:50%;background:#fff;border:4px solid var(--violet)}
.slider-row{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:10px;font-size:.85rem;color:var(--muted);font-weight:600}
.slider-row output{color:var(--text);font-weight:700;background:var(--panel2);padding:2px 10px;border-radius:999px;font-size:.8rem}
.toggle{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:12px 0;border-bottom:1px solid var(--line)}
.toggle:last-child{border-bottom:none}
.toggle small{display:block;color:var(--muted);font-size:.8rem}
.switch{position:relative;width:46px;height:26px;flex-shrink:0}
.switch input{position:absolute;inset:0;opacity:0;cursor:pointer;margin:0;z-index:1}
.switch span{position:absolute;inset:0;border-radius:99px;background:rgba(255,255,255,.14);transition:.2s}
.switch span::after{content:"";position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:#fff;transition:.2s}
.switch input:checked+span{background:var(--violet)}
.switch input:checked+span::after{transform:translateX(20px)}
.switch input:focus-visible+span{outline:2px solid var(--cyan);outline-offset:2px}

/* ---------- Voice Studio ---------- */
.hero{position:relative;overflow:hidden;display:flex;align-items:center;justify-content:space-between;gap:24px;padding:28px 30px;margin-bottom:20px;border-radius:24px;
  background:linear-gradient(135deg,rgba(139,92,246,.20),rgba(59,130,246,.10) 55%,rgba(34,211,238,.08));border:1px solid rgba(139,92,246,.30)}
.hero-text{display:flex;flex-direction:column;gap:12px;max-width:560px;position:relative;z-index:1}
.hero-wave{display:flex;align-items:center;gap:4px;height:110px;flex-shrink:0;opacity:.95}
.hero-wave span{width:5px;border-radius:99px;background:linear-gradient(180deg,var(--cyan),var(--violet));height:var(--h);transform-origin:center;animation:eq 1.6s ease-in-out infinite;animation-delay:var(--d)}
@keyframes eq{0%,100%{transform:scaleY(.25)}50%{transform:scaleY(1)}}
.studio-grid{display:grid;grid-template-columns:minmax(0,1.4fr) minmax(0,1fr);gap:20px;align-items:start}
.editor-wrap{position:relative}
#text{min-height:230px;font-size:1.05rem}
.meter{height:5px;border-radius:99px;background:rgba(255,255,255,.1);margin:12px 0 8px;overflow:hidden}
.meter i{display:block;height:100%;width:0;border-radius:99px;background:var(--grad);transition:width .2s,background .2s}
.meter i.warn{background:var(--warn)} .meter i.over{background:var(--err)}
.counts{display:flex;gap:16px;flex-wrap:wrap;font-size:.8rem;color:var(--muted)}
.counts b{color:var(--text)}
.counts .over{color:#fca5a5}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip-lang{display:flex;flex-direction:column;align-items:flex-start;gap:0;padding:9px 14px;border-radius:12px;border:1px solid var(--line);background:var(--panel);transition:.18s;min-width:92px;text-align:left}
.chip-lang .native{font-weight:700;font-size:.95rem;line-height:1.3}
.chip-lang .en{font-size:.7rem;color:var(--muted)}
.chip-lang:hover{border-color:var(--line2);transform:translateY(-1px)}
.chip-lang.on{border-color:var(--violet);background:rgba(139,92,246,.2);box-shadow:0 0 0 1px var(--violet),0 8px 24px rgba(139,92,246,.28)}
.voices{display:grid;gap:10px}
.voice{display:flex;align-items:center;gap:12px;padding:12px;border-radius:14px;border:1px solid var(--line);background:var(--panel);text-align:left;transition:.18s;width:100%}
.voice:hover{border-color:var(--line2);transform:translateY(-1px)}
.voice.on{border-color:var(--violet);background:rgba(139,92,246,.17);box-shadow:0 0 0 1px var(--violet),0 0 26px rgba(139,92,246,.35)}
.avatar{width:44px;height:44px;border-radius:50%;display:grid;place-items:center;font-size:1.3rem;flex-shrink:0}
.avatar.Male{background:linear-gradient(135deg,#38bdf8,#6366f1)}
.avatar.Female{background:linear-gradient(135deg,#f472b6,#a78bfa)}
.v-name{font-weight:700;font-size:.93rem}
.v-desc{color:var(--muted);font-size:.78rem}
.vcheck{margin-left:auto;width:22px;height:22px;border-radius:50%;background:var(--violet);display:none;place-items:center}
.voice.on .vcheck{display:grid}
.vcheck .i{width:13px;height:13px;stroke:#fff;stroke-width:3}
.hint-note{font-size:.8rem;color:var(--muted);margin-top:10px}
.gen-note{font-size:.8rem;color:var(--muted);text-align:center;margin-top:10px;min-height:1.2em}
.spin{width:18px;height:18px;border-radius:50%;border:3px solid rgba(255,255,255,.35);border-top-color:#fff;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

/* audio panel */
.audio-card{margin-top:20px}
.audio-idle{display:flex;align-items:center;gap:18px;color:var(--muted)}
.audio-idle .ghost-wave{display:flex;gap:4px;align-items:center;height:42px}
.audio-idle .ghost-wave span{width:4px;border-radius:99px;background:rgba(255,255,255,.14);height:var(--h)}
.skel{position:relative;overflow:hidden;border-radius:10px;background:rgba(255,255,255,.07)}
.skel::after{content:"";position:absolute;inset:0;transform:translateX(-100%);background:linear-gradient(90deg,transparent,rgba(255,255,255,.12),transparent);animation:shimmer 1.4s infinite}
@keyframes shimmer{to{transform:translateX(100%)}}
.gen-wave{display:flex;align-items:center;justify-content:center;gap:4px;height:70px}
.gen-wave span{width:5px;border-radius:99px;background:var(--grad);height:60px;animation:eq 1s ease-in-out infinite;animation-delay:var(--d)}
.player{display:flex;flex-direction:column;gap:14px}
.wave-box{position:relative;border-radius:14px;background:rgba(2,5,18,.6);border:1px solid var(--line);padding:10px}
#wave{display:block;width:100%;height:96px;cursor:pointer;border-radius:8px}
.ctrls{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.play{width:54px;height:54px;border-radius:50%;border:none;background:var(--grad);color:#fff;display:grid;place-items:center;box-shadow:0 8px 24px rgba(99,102,241,.5);transition:transform .15s}
.play:hover{transform:scale(1.06)} .play:active{transform:scale(.95)}
.time{font-variant-numeric:tabular-nums;color:var(--muted);font-size:.85rem}
.time b{color:var(--text)}
.ctrls select{width:auto;padding:8px 10px;font-size:.82rem}
.meta{font-size:.8rem;color:var(--muted)}

/* ---------- Meeting notes ---------- */
.notes-grid{display:grid;grid-template-columns:minmax(0,.9fr) minmax(0,1.3fr);gap:20px;align-items:start}
.rec-center{display:flex;flex-direction:column;align-items:center;gap:10px;padding:10px 0 18px}
.mic-btn{position:relative;width:104px;height:104px;border-radius:50%;border:none;background:var(--grad);color:#fff;display:grid;place-items:center;box-shadow:0 14px 40px rgba(99,102,241,.5);transition:transform .15s,background .3s}
.mic-btn:hover{transform:scale(1.05)} .mic-btn:active{transform:scale(.96)}
.mic-btn .i{width:40px;height:40px;stroke-width:1.8}
.mic-btn.on{background:linear-gradient(135deg,#ef4444,#f97316);box-shadow:0 14px 40px rgba(239,68,68,.5)}
.mic-btn.on::before,.mic-btn.on::after{content:"";position:absolute;inset:0;border-radius:50%;border:2px solid rgba(239,68,68,.7);animation:ring 1.8s ease-out infinite}
.mic-btn.on::after{animation-delay:.9s}
@keyframes ring{from{transform:scale(1);opacity:.9}to{transform:scale(1.7);opacity:0}}
.timer{font-size:1.8rem;font-weight:700;font-variant-numeric:tabular-nums;letter-spacing:1px}
.mic-status{display:flex;align-items:center;gap:8px;font-size:.85rem;color:var(--muted)}
.dot{width:9px;height:9px;border-radius:50%;background:var(--faint)}
.dot.live{background:#ef4444;box-shadow:0 0 0 4px rgba(239,68,68,.25);animation:blink 1.2s infinite}
@keyframes blink{50%{opacity:.4}}
#interim{min-height:1.5em;font-size:.88rem;color:var(--cyan);font-style:italic;margin-top:10px}
#notesText{min-height:290px}
.warnbox{background:rgba(251,191,36,.1);border:1px solid rgba(251,191,36,.4);color:#fde68a;padding:10px 12px;border-radius:12px;font-size:.82rem;margin-bottom:14px}
.results{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-top:20px}
.res h3{display:flex;align-items:center;gap:10px;font-size:1rem;margin-bottom:12px}
.res h3 .ico{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:rgba(139,92,246,.2);color:#c4b5fd}
.res.a h3 .ico{background:rgba(34,211,238,.16);color:#67e8f9}
.res.d h3 .ico{background:rgba(52,211,153,.16);color:#6ee7b7}
.res ul{margin:0;padding-left:18px} .res li{margin:7px 0;line-height:1.55}
.res .empty{color:var(--muted);font-size:.88rem}
.task{display:flex;gap:10px;align-items:flex-start;margin:9px 0;cursor:pointer}
.task input{margin-top:5px;accent-color:var(--cyan);width:17px;height:17px;flex-shrink:0}
.task input:checked+span{text-decoration:line-through;color:var(--muted)}
.decision{padding:10px 12px;border-radius:12px;background:rgba(52,211,153,.09);border:1px solid rgba(52,211,153,.28);margin:8px 0}

/* ---------- Wallet / pricing ---------- */
.stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-bottom:20px}
.stat small{color:var(--muted);font-weight:600;font-size:.78rem;text-transform:uppercase;letter-spacing:.8px}
.stat .big-n{font-size:2rem;font-weight:800;margin:4px 0;font-variant-numeric:tabular-nums}
.progress{height:8px;border-radius:99px;background:rgba(255,255,255,.1);overflow:hidden;margin:10px 0 6px}
.progress i{display:block;height:100%;border-radius:99px;background:var(--grad);transition:width .6s var(--ease)}
.plans{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px}
.plan{position:relative;display:flex;flex-direction:column;gap:12px;padding:22px 20px}
.plan.rec{border-color:var(--violet);background:linear-gradient(180deg,rgba(139,92,246,.2),rgba(59,130,246,.07));box-shadow:0 0 0 1px var(--violet),0 18px 50px rgba(139,92,246,.28)}
.plan .tagrec{position:absolute;top:-12px;left:50%;transform:translateX(-50%);padding:4px 14px;border-radius:99px;background:var(--grad);font-size:.72rem;font-weight:700;white-space:nowrap}
.plan h3{font-size:1.05rem}
.plan .words{font-size:1.9rem;font-weight:800;line-height:1.1}
.plan .words small{font-size:.85rem;color:var(--muted);font-weight:600}
.plan .price{font-size:1.5rem;font-weight:800}
.plan .price.na{font-size:.95rem;color:var(--muted);font-weight:600}
.plan ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px;font-size:.85rem;color:var(--muted);flex:1}
.plan li{display:flex;gap:8px;align-items:flex-start}
.plan li .i{width:16px;height:16px;color:var(--ok);stroke-width:2.6;margin-top:3px}
.two{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-top:20px}
.list{display:flex;flex-direction:column}
.list .it{display:flex;justify-content:space-between;gap:12px;padding:10px 0;border-bottom:1px solid var(--line);font-size:.86rem}
.list .it:last-child{border-bottom:none}
.list .it small{display:block;color:var(--muted)}
.list .none{color:var(--muted);font-size:.88rem;padding:6px 0}
.daily{display:flex;align-items:flex-end;gap:6px;height:120px;margin-top:8px}
.daily .col{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:6px;height:100%;min-width:0}
.daily .bar{width:100%;max-width:34px;border-radius:7px 7px 3px 3px;background:var(--grad);min-height:3px}
.daily small{font-size:.65rem;color:var(--muted)}
.gate{display:flex;flex-direction:column;align-items:center;gap:14px;text-align:center;padding:50px 20px}
.gate .ico{width:60px;height:60px;border-radius:18px;display:grid;place-items:center;background:rgba(139,92,246,.18);color:#c4b5fd}

/* ---------- auth ---------- */
.auth{position:fixed;inset:0;z-index:60;display:grid;grid-template-columns:1.05fr 1fr;background:var(--bg);animation:fade .25s}
@keyframes fade{from{opacity:0}to{opacity:1}}
.auth-art{position:relative;overflow:hidden;display:flex;flex-direction:column;justify-content:center;gap:22px;padding:56px;
  background:radial-gradient(600px 400px at 20% 10%,rgba(139,92,246,.55),transparent 60%),radial-gradient(600px 400px at 90% 90%,rgba(34,211,238,.35),transparent 60%),linear-gradient(160deg,#10163a,#0a0f28)}
.auth-art h2{font-size:clamp(1.8rem,3vw,2.6rem);font-weight:800;line-height:1.15;letter-spacing:-.5px}
.auth-art ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:12px;color:#cdd5ff}
.auth-art li{display:flex;gap:10px;align-items:center}
.auth-art li .i{color:var(--cyan);stroke-width:2.6}
.auth-panel{position:relative;display:flex;align-items:center;justify-content:center;padding:28px;overflow:auto}
.auth-close{position:absolute;top:18px;right:18px}
.auth-form{width:100%;max-width:400px}
.auth-form h2{font-size:1.7rem;font-weight:800;margin-bottom:6px}
.seg{display:grid;grid-template-columns:1fr 1fr;gap:4px;padding:4px;border-radius:13px;background:rgba(255,255,255,.06);margin:20px 0 16px}
.seg button{padding:9px;border:none;border-radius:10px;background:none;color:var(--muted);font-weight:600}
.seg button[aria-selected=true]{background:var(--grad);color:#fff}
.pw{position:relative}
.pw input{padding-right:48px}
.pw .icon-btn{position:absolute;right:5px;top:5px;width:34px;height:34px;border:none;background:none}
.field{margin-bottom:12px}
@media(max-width:900px){.auth{grid-template-columns:1fr}.auth-art{display:none}}

/* ---------- toasts ---------- */
.toasts{position:fixed;right:18px;bottom:18px;z-index:80;display:flex;flex-direction:column;gap:10px;max-width:min(380px,calc(100vw - 36px))}
.toast{padding:12px 16px;border-radius:14px;background:#141b42;border:1px solid var(--line2);box-shadow:0 14px 40px rgba(0,0,0,.5);font-size:.88rem;opacity:0;transform:translateY(12px);transition:.28s var(--ease);border-left:4px solid var(--blue)}
.toast.in{opacity:1;transform:none}
.toast.success{border-left-color:var(--ok)} .toast.error{border-left-color:var(--err)}

/* ---------- responsive ---------- */
@media(max-width:1000px){
  .studio-grid,.notes-grid{grid-template-columns:1fr}
  .results{grid-template-columns:1fr}
  .stats{grid-template-columns:1fr}
  .two{grid-template-columns:1fr}
  .hero{flex-direction:column;align-items:flex-start;padding:22px}
  .hero-wave{height:70px}
}
@media(max-width:560px){
  .bal .txt{display:none}
  .crumb{font-size:.92rem}
  .btn.hide-sm span{display:none}
  .toasts{left:12px;right:12px;bottom:12px;max-width:none}
  .chip-lang{min-width:calc(50% - 4px)}
  .play{width:50px;height:50px}
}
.reduce-motion *,.reduce-motion *::before,.reduce-motion *::after{animation:none!important;transition:none!important}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important;scroll-behavior:auto!important}}
</style>
</head>
<body>

<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false">
  <symbol id="i-wave" viewBox="0 0 24 24"><path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/></symbol>
  <symbol id="i-mic" viewBox="0 0 24 24"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v4"/></symbol>
  <symbol id="i-wallet" viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h13a1 1 0 0 1 1 1v2"/><path d="M3 7v11a2 2 0 0 0 2 2h14a1 1 0 0 0 1-1v-3"/><path d="M21 10h-5a2 2 0 0 0 0 4h5z"/></symbol>
  <symbol id="i-tag" viewBox="0 0 24 24"><path d="M20 13l-7 7a2 2 0 0 1-3 0L3 13V4h9l8 8a1 1 0 0 1 0 1z"/><circle cx="7.5" cy="8.5" r="1.2"/></symbol>
  <symbol id="i-user" viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/></symbol>
  <symbol id="i-sliders" viewBox="0 0 24 24"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/></symbol>
  <symbol id="i-menu" viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></symbol>
  <symbol id="i-play" viewBox="0 0 24 24"><path d="M7 4.5v15l13-7.5z"/></symbol>
  <symbol id="i-pause" viewBox="0 0 24 24"><rect x="6" y="4" width="4.5" height="16" rx="1"/><rect x="13.5" y="4" width="4.5" height="16" rx="1"/></symbol>
  <symbol id="i-download" viewBox="0 0 24 24"><path d="M12 3v12M7 10l5 5 5-5M4 21h16"/></symbol>
  <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h8"/></symbol>
  <symbol id="i-trash" viewBox="0 0 24 24"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></symbol>
  <symbol id="i-sparkle" viewBox="0 0 24 24"><path d="M12 3l2 6 6 2-6 2-2 6-2-6-6-2 6-2z"/></symbol>
  <symbol id="i-check" viewBox="0 0 24 24"><path d="M5 12l5 5 9-10"/></symbol>
  <symbol id="i-eye" viewBox="0 0 24 24"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></symbol>
  <symbol id="i-eyeoff" viewBox="0 0 24 24"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/><path d="M3 3l18 18"/></symbol>
  <symbol id="i-left" viewBox="0 0 24 24"><path d="M15 6l-6 6 6 6"/></symbol>
  <symbol id="i-x" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></symbol>
  <symbol id="i-logout" viewBox="0 0 24 24"><path d="M9 4H5a1 1 0 0 0-1 1v14a1 1 0 0 0 1 1h4M16 8l4 4-4 4M20 12H9"/></symbol>
  <symbol id="i-volume" viewBox="0 0 24 24"><path d="M4 9v6h4l5 4V5L8 9z"/><path d="M16 9a4 4 0 0 1 0 6"/></symbol>
  <symbol id="i-file" viewBox="0 0 24 24"><path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5M10 13h6M10 17h6"/></symbol>
  <symbol id="i-tasks" viewBox="0 0 24 24"><path d="M4 6l2 2 3-3M4 14l2 2 3-3M12 7h8M12 15h8"/></symbol>
  <symbol id="i-gavel" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12l3 3 5-6"/></symbol>
  <symbol id="i-globe" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/></symbol>
  <symbol id="i-bolt" viewBox="0 0 24 24"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></symbol>
  <symbol id="i-stop" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/></symbol>
</svg>

<a class="skip" href="#main">Skip to content</a>

<aside class="sidebar" id="sidebar" aria-label="Main navigation">
  <div class="brand">
    <div class="logo-mark" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/></svg></div>
    <span class="brand-name">Vaani</span>
    <button class="icon-btn collapse" id="collapseBtn" type="button" aria-label="Collapse sidebar" aria-expanded="true"><svg class="i"><use href="#i-left"/></svg></button>
  </div>
  <nav class="nav" id="nav">
    <a href="#studio" data-page="studio" title="Voice Studio"><svg class="i"><use href="#i-wave"/></svg><span class="label">Voice Studio</span></a>
    <a href="#notes" data-page="notes" title="Meeting Notes"><svg class="i"><use href="#i-mic"/></svg><span class="label">Meeting Notes</span></a>
    <a href="#wallet" data-page="wallet" title="Word Wallet"><svg class="i"><use href="#i-wallet"/></svg><span class="label">Word Wallet</span></a>
    <a href="#pricing" data-page="pricing" title="Pricing"><svg class="i"><use href="#i-tag"/></svg><span class="label">Pricing</span></a>
  </nav>
  <div class="side-bottom">
    <nav class="nav" aria-label="Account">
      <a href="#settings" data-page="settings" title="Settings"><svg class="i"><use href="#i-sliders"/></svg><span class="label">Settings</span></a>
    </nav>
    <div id="sideUser"></div>
  </div>
</aside>
<div class="scrim" id="scrim"></div>

<div class="main">
  <header class="topbar">
    <button class="icon-btn menu-btn" id="menuBtn" type="button" aria-label="Open menu"><svg class="i"><use href="#i-menu"/></svg></button>
    <div class="crumb" id="crumb">Voice Studio</div>
    <div class="top-right" id="topRight"></div>
  </header>

  <main class="content" id="main" tabindex="-1">

    <!-- ===== VOICE STUDIO ===== -->
    <section class="page" id="page-studio" data-title="Voice Studio">
      <div class="hero">
        <div class="hero-text">
          <span class="badge"><svg class="i"><use href="#i-globe"/></svg>11 Languages Supported</span>
          <h1 class="title">Give Your Words <span class="grad-text">a Voice.</span></h1>
          <p class="sub">Transform your text into natural-sounding speech across multiple Indian languages.</p>
        </div>
        <div class="hero-wave" id="heroWave" aria-hidden="true"></div>
      </div>

      <div class="studio-grid">
        <div class="stack">
          <div class="card">
            <div class="step-h"><span class="step">1</span><h2>Enter your text</h2><span class="spacer"></span>
              <button class="btn sm" type="button" id="sampleBtn"><svg class="i" style="width:15px;height:15px"><use href="#i-sparkle"/></svg>Try sample</button>
              <button class="btn sm" type="button" id="clearBtn"><svg class="i" style="width:15px;height:15px"><use href="#i-trash"/></svg>Clear</button>
            </div>
            <label class="lbl" for="text" style="position:absolute;left:-9999px">Script</label>
            <textarea id="text" dir="auto" placeholder="Paste or type your text here..." aria-describedby="counts"></textarea>
            <div class="meter" aria-hidden="true"><i id="wBar"></i></div>
            <div class="counts" id="counts" aria-live="polite">
              <span id="wCount"></span><span id="cCount"></span><span id="credCount"></span>
            </div>
            <p class="hint-note" id="langHint"></p>
          </div>
          <div class="card">
            <div class="step-h"><span class="step">2</span><h2>Choose a language</h2></div>
            <div class="chips" id="langChips" role="radiogroup" aria-label="Language"></div>
          </div>
        </div>

        <div class="stack">
          <div class="card">
            <div class="step-h"><span class="step">3</span><h2>Pick a voice</h2></div>
            <div class="voices" id="voices" role="radiogroup" aria-label="Voice"></div>
          </div>
          <div class="card">
            <div class="step-h"><span class="step">4</span><h2>Customize speech</h2></div>
            <div class="stack">
              <div>
                <div class="slider-row"><label for="rate">Speed</label><output id="rateVal" for="rate">Normal</output></div>
                <input type="range" id="rate" min="-30" max="40" step="5" value="0">
              </div>
              <div>
                <div class="slider-row"><label for="pitch">Pitch</label><output id="pitchVal" for="pitch">0 Hz</output></div>
                <input type="range" id="pitch" min="-20" max="20" step="2" value="0">
              </div>
            </div>
          </div>
          <div>
            <button class="btn primary big" type="button" id="genBtn"><svg class="i"><use href="#i-wave"/></svg><span id="genLabel">Generate Voice</span></button>
            <div class="gen-note" id="genNote" aria-live="polite"></div>
          </div>
        </div>
      </div>

      <div class="card audio-card" id="audioCard" aria-live="polite">
        <div class="step-h"><span class="step">5</span><h2>Listen &amp; download</h2><span class="spacer"></span><span class="badge ok" id="audioBadge" hidden>Ready</span></div>
        <div id="audioIdle" class="audio-idle">
          <div class="ghost-wave" id="ghostWave" aria-hidden="true"></div>
          <p>Your generated audio will appear here.</p>
        </div>
        <div id="audioLoading" hidden>
          <div class="gen-wave" id="genWave" aria-hidden="true"></div>
          <div class="skel" style="height:14px;width:60%;margin:8px auto 0"></div>
          <p class="meta" style="text-align:center;margin-top:12px">Creating your audio. This usually takes a few seconds.</p>
        </div>
        <div id="audioReady" class="player" hidden>
          <div class="wave-box"><canvas id="wave" role="slider" tabindex="0" aria-label="Audio position" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"></canvas></div>
          <div class="ctrls">
            <button class="play" type="button" id="playBtn" aria-label="Play"><svg class="i fill" id="playIcon" style="width:24px;height:24px"><use href="#i-play"/></svg></button>
            <div class="time"><b id="tCur">0:00</b> / <span id="tDur">0:00</span></div>
            <span class="spacer"></span>
            <label class="lbl" for="playRate" style="margin:0;position:absolute;left:-9999px">Playback speed</label>
            <select id="playRate"><option value="0.75">0.75x</option><option value="1" selected>1x</option><option value="1.25">1.25x</option><option value="1.5">1.5x</option></select>
            <a class="btn primary" id="dlLink" download="vaani-voiceover.mp3"><svg class="i"><use href="#i-download"/></svg>Download MP3</a>
          </div>
          <div class="meta" id="audioMeta"></div>
          <audio id="aud" preload="auto"></audio>
        </div>
      </div>
    </section>

    <!-- ===== MEETING NOTES ===== -->
    <section class="page" id="page-notes" data-title="Meeting Notes" hidden>
      <div class="page-head">
        <h1 class="title">Meeting Notes</h1>
        <p>Capture conversations. Extract insights. Get things done.</p>
      </div>
      <div class="notes-grid">
        <div class="card">
          <div class="warnbox" id="notesWarn" hidden></div>
          <div class="rec-center">
            <button class="mic-btn" id="micBtn" type="button" aria-pressed="false" aria-label="Start recording"><svg class="i"><use href="#i-mic"/></svg></button>
            <div class="timer" id="recTimer" aria-label="Recording time">00:00</div>
            <div class="mic-status" aria-live="polite"><span class="dot" id="micDot"></span><span id="micStatus">Microphone idle</span></div>
          </div>
          <label class="lbl" for="noteLang">Spoken language (you can switch during the meeting)</label>
          <select id="noteLang"></select>
          <div class="row" style="margin-top:14px">
            <button class="btn primary" type="button" id="startBtn"><svg class="i"><use href="#i-mic"/></svg>Start Recording</button>
            <button class="btn" type="button" id="stopBtn" disabled><svg class="i"><use href="#i-stop"/></svg>Stop Recording</button>
          </div>
          <div id="interim" aria-live="off"></div>
        </div>
        <div class="card">
          <div class="step-h"><h2>Transcript</h2><span class="spacer"></span>
            <button class="btn sm" type="button" id="clearNotes"><svg class="i" style="width:15px;height:15px"><use href="#i-trash"/></svg>Clear transcript</button>
          </div>
          <label class="lbl" for="notesText" style="position:absolute;left:-9999px">Transcript</label>
          <textarea id="notesText" dir="auto" placeholder="Your transcript appears here while you speak. You can also type, paste or edit it."></textarea>
          <div class="row" style="margin-top:10px"><span class="counts"><span id="notesCount">0 words</span></span><span class="spacer"></span></div>
          <button class="btn primary big" type="button" id="makeNotes" style="margin-top:14px"><svg class="i"><use href="#i-sparkle"/></svg>Generate Summary</button>
          <div class="gen-note" id="notesStatus" aria-live="polite"></div>
        </div>
      </div>
      <div id="notesOut" hidden>
        <div class="results">
          <div class="card res"><h3><span class="ico"><svg class="i"><use href="#i-file"/></svg></span>Meeting Summary</h3><div id="oSummary"></div></div>
          <div class="card res d"><h3><span class="ico"><svg class="i"><use href="#i-gavel"/></svg></span>Key Decisions</h3><div id="oDecisions"></div></div>
          <div class="card res a"><h3><span class="ico"><svg class="i"><use href="#i-tasks"/></svg></span>Action Items</h3><div id="oActions"></div></div>
        </div>
        <div class="row" style="margin-top:16px">
          <button class="btn" type="button" id="copyNotes"><svg class="i"><use href="#i-copy"/></svg>Copy Notes</button>
          <button class="btn" type="button" id="dlNotes"><svg class="i"><use href="#i-download"/></svg>Download TXT</button>
          <button class="btn" type="button" id="readNotes"><svg class="i"><use href="#i-volume"/></svg>Read Summary Aloud</button>
        </div>
        <p class="hint-note">Summary, decisions and action items are picked with keyword rules, not AI, so please review them. Detection works best in English, Hinglish and Hindi.</p>
      </div>
    </section>

    <!-- ===== WALLET ===== -->
    <section class="page" id="page-wallet" data-title="Word Wallet" hidden>
      <div class="page-head"><h1 class="title">Word Wallet</h1><p>Your free daily words, purchased words and history in one place.</p></div>
      <div class="gate card" id="gate-wallet" hidden></div>
      <div id="wallet-body"></div>
    </section>

    <!-- ===== PRICING ===== -->
    <section class="page" id="page-pricing" data-title="Pricing" hidden>
      <div class="page-head"><h1 class="title">Simple, pay-as-you-go <span class="grad-text">word packs</span></h1><p>Start free every day. Buy a pack only when you need more. Packs never expire.</p></div>
      <div id="pricing-banner"></div>
      <div class="plans" id="pricing-plans"></div>
      <p class="hint-note" id="pricing-note"></p>
    </section>

    <!-- ===== ACCOUNT ===== -->
    <section class="page" id="page-account" data-title="Account" hidden>
      <div class="page-head"><h1 class="title">Account</h1><p>Your profile, balance and recent activity.</p></div>
      <div class="gate card" id="gate-account" hidden></div>
      <div id="account-body"></div>
    </section>

    <!-- ===== SETTINGS ===== -->
    <section class="page" id="page-settings" data-title="Settings" hidden>
      <div class="page-head"><h1 class="title">Settings</h1><p>Saved on this device only.</p></div>
      <div class="two" style="margin-top:0">
        <div class="card">
          <div class="step-h"><h2>Voice Studio defaults</h2></div>
          <div class="stack">
            <div><label class="lbl" for="setLang">Default language</label><select id="setLang"></select></div>
            <div>
              <div class="slider-row"><label for="setRate">Default speed</label><output id="setRateVal" for="setRate"></output></div>
              <input type="range" id="setRate" min="-30" max="40" step="5">
            </div>
            <div>
              <div class="slider-row"><label for="setPitch">Default pitch</label><output id="setPitchVal" for="setPitch"></output></div>
              <input type="range" id="setPitch" min="-20" max="20" step="2">
            </div>
          </div>
        </div>
        <div class="card">
          <div class="step-h"><h2>Preferences</h2></div>
          <div class="toggle"><div><b>Play audio automatically</b><small>Start playing as soon as it is generated.</small></div><label class="switch"><input type="checkbox" id="setAuto"><span></span><span class="sr" hidden>Autoplay</span></label></div>
          <div class="toggle"><div><b>Reduce motion</b><small>Turns off animations.</small></div><label class="switch"><input type="checkbox" id="setMotion"><span></span></label></div>
          <div style="margin-top:14px"><label class="lbl" for="setNoteLang">Default meeting language</label><select id="setNoteLang"></select></div>
          <div class="row" style="margin-top:18px"><button class="btn" type="button" id="resetPrefs">Reset to defaults</button></div>
        </div>
      </div>
    </section>

  </main>
</div>

<!-- ===== AUTH ===== -->
<div class="auth" id="auth" hidden role="dialog" aria-modal="true" aria-labelledby="authTitle">
  <div class="auth-art">
    <div class="row" style="gap:12px"><div class="logo-mark" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/></svg></div><span class="brand-name">Vaani</span></div>
    <h2>Premium AI voice for <span class="grad-text">every Indian language.</span></h2>
    <ul>
      <li><svg class="i"><use href="#i-check"/></svg>Natural voices in 11 languages, male and female</li>
      <li><svg class="i"><use href="#i-check"/></svg><span id="authFree">Free words every day</span></li>
      <li><svg class="i"><use href="#i-check"/></svg>Meeting notes in Indian languages</li>
    </ul>
    <div class="hero-wave" id="authWave" aria-hidden="true" style="height:80px"></div>
  </div>
  <div class="auth-panel">
    <button class="icon-btn auth-close" id="authClose" type="button" aria-label="Close"><svg class="i"><use href="#i-x"/></svg></button>
    <form class="auth-form" id="authForm" novalidate>
      <h2 id="authTitle">Welcome back</h2>
      <p class="sub" id="authSub">Log in to start creating voiceovers.</p>
      <div class="seg" role="tablist" aria-label="Log in or sign up">
        <button type="button" role="tab" id="tabLogin" aria-selected="true">Log in</button>
        <button type="button" role="tab" id="tabSignup" aria-selected="false">Sign up</button>
      </div>
      <div class="field"><label class="lbl" for="email">Email</label><input id="email" type="email" autocomplete="email" inputmode="email" placeholder="you@example.com" aria-describedby="emailErr"><div class="field-err" id="emailErr"></div></div>
      <div class="field"><label class="lbl" for="password">Password</label>
        <div class="pw"><input id="password" type="password" autocomplete="current-password" placeholder="At least 6 characters" aria-describedby="pwErr"><button class="icon-btn" type="button" id="pwToggle" aria-label="Show password"><svg class="i"><use href="#i-eye"/></svg></button></div>
        <div class="field-err" id="pwErr"></div></div>
      <div class="form-err" id="authErr" role="alert"></div>
      <button class="btn primary big" id="authBtn" type="submit">Log in</button>
    </form>
  </div>
</div>

<div class="toasts" id="toasts" aria-live="polite"></div>

<script>
const CFG = __CONFIG__;
const DATA = CFG.voices;
const EN_NAMES = {english:"English",hinglish:"Hinglish",hindi:"Hindi",marathi:"Marathi",bengali:"Bengali",gujarati:"Gujarati",tamil:"Tamil",telugu:"Telugu",kannada:"Kannada",malayalam:"Malayalam",urdu:"Urdu"};
const NOTE_TO_TAB = {"en-IN":"hinglish","hi-IN":"hindi","mr-IN":"marathi","bn-IN":"bengali","gu-IN":"gujarati","ta-IN":"tamil","te-IN":"telugu","kn-IN":"kannada","ml-IN":"malayalam","ur-IN":"urdu"};
const VOICE_NAME = {};
Object.values(DATA).forEach(m => m.voices.forEach(v => { VOICE_NAME[v.id] = v.name; }));
const PAGES = {studio:"Voice Studio", notes:"Meeting Notes", wallet:"Word Wallet", pricing:"Pricing", account:"Account", settings:"Settings"};

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = n => Number(n).toLocaleString("en-IN");
const wordCount = s => { const t = s.trim(); return t ? t.split(/\s+/).length : 0; };
const ico = (name, cls) => '<svg class="i ' + (cls || "") + '"><use href="#i-' + name + '"/></svg>';
const store = {
  get(k, d) { try { const v = localStorage.getItem("vaani." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem("vaani." + k, JSON.stringify(v)); } catch (e) {} },
};

/* ---------------- state ---------------- */
const DEFAULTS = { lang: "hinglish", rate: 0, pitch: 0, autoplay: true, reduceMotion: false, noteLang: "en-IN" };
let prefs = Object.assign({}, DEFAULTS, store.get("prefs", {}));
if (!DATA[prefs.lang]) prefs.lang = DEFAULTS.lang;
let me = { logged_in: false };
let W = null;                 // wallet data
let mode = prefs.lang, voice = null, busy = false;
let authMode = "login";

/* ---------------- helpers ---------------- */
async function api(path, opts = {}) {
  const res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts));
  if (!res.ok) {
    const t = await res.text();
    let msg = t;
    try { const d = JSON.parse(t).detail; msg = typeof d === "string" ? d : JSON.stringify(d); } catch (e) {}
    const err = new Error(msg || ("Request failed (" + res.status + ")")); err.status = res.status; throw err;
  }
  return res;
}
const postJSON = (p, body) => api(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(r => r.json());

function toast(msg, type) {
  const t = document.createElement("div");
  t.className = "toast " + (type || "info");
  t.setAttribute("role", type === "error" ? "alert" : "status");
  t.textContent = msg;
  $("toasts").appendChild(t);
  requestAnimationFrame(() => t.classList.add("in"));
  setTimeout(() => { t.classList.remove("in"); setTimeout(() => t.remove(), 320); }, type === "error" ? 6500 : 3800);
}
function setFill(el) { const p = (el.value - el.min) / (el.max - el.min) * 100; el.style.setProperty("--p", p + "%"); }
const total = () => me.logged_in ? me.free_left + me.paid_words : 0;
function signedPct(v) { return (v >= 0 ? "+" : "") + v + "%"; }
function signedHz(v) { return (v >= 0 ? "+" : "") + v + "Hz"; }
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
  return new Promise((res, rej) => {
    const ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy") ? res() : rej(new Error("copy failed")); } catch (e) { rej(e); } finally { ta.remove(); }
  });
}
function waveBars(el, n, minH, maxH) {
  let h = "";
  for (let i = 0; i < n; i++) {
    const v = Math.abs(Math.sin(i * 1.7) * Math.cos(i * .53)) * (maxH - minH) + minH;
    h += '<span style="--h:' + v.toFixed(0) + 'px;--d:' + ((i % 9) * -0.17).toFixed(2) + 's"></span>';
  }
  el.innerHTML = h;
}

/* ---------------- account ---------------- */
async function refreshMe() {
  try { me = await (await api("/api/me")).json(); } catch (e) { me = { logged_in: false }; }
  renderChrome(); updateCounts(); renderGates();
  if (me.logged_in && (location.hash === "#wallet" || location.hash === "#account")) loadWallet();
}
function renderChrome() {
  const tr = $("topRight"), su = $("sideUser");
  if (!me.logged_in) {
    tr.innerHTML = '<button class="btn sm" type="button" data-auth="login">Log in</button><button class="btn primary sm" type="button" data-auth="signup">Sign up</button>';
    su.innerHTML = '<button class="btn primary big" type="button" data-auth="login" style="padding:11px">' + ico("user") + '<span class="label">Log in</span></button>';
    return;
  }
  const initial = esc(me.email.charAt(0));
  tr.innerHTML =
    '<a class="bal" href="#wallet" title="Free today: ' + fmt(me.free_left) + ' · Paid: ' + fmt(me.paid_words) + '">' + ico("wallet") + '<span><b>' + fmt(total()) + '</b><span class="txt"> words</span></span></a>' +
    '<div class="menu-wrap"><button class="avatar-s" id="profBtn" type="button" aria-haspopup="menu" aria-expanded="false" aria-label="Account menu" style="border:none;color:#fff;cursor:pointer">' + initial + '</button></div>';
  su.innerHTML = '<a class="user-card" href="#account" style="text-decoration:none;color:inherit"><div class="avatar-s">' + initial + '</div><div class="user-meta"><b>' + esc(me.email) + '</b><small>' + fmt(total()) + ' words available</small></div></a>';
}
function toggleProfileMenu(force) {
  const wrap = document.querySelector(".menu-wrap"), btn = $("profBtn");
  if (!wrap) return;
  const open = wrap.querySelector(".menu");
  if (open || force === false) { if (open) open.remove(); if (btn) btn.setAttribute("aria-expanded", "false"); return; }
  const m = document.createElement("div"); m.className = "menu"; m.setAttribute("role", "menu");
  m.innerHTML = '<div class="who">' + esc(me.email) + '</div>' +
    '<a href="#account" role="menuitem">' + ico("user") + 'Account</a>' +
    '<a href="#wallet" role="menuitem">' + ico("wallet") + 'Word Wallet</a>' +
    '<a href="#settings" role="menuitem">' + ico("sliders") + 'Settings</a>' +
    '<button type="button" role="menuitem" data-logout>' + ico("logout") + 'Log out</button>';
  wrap.appendChild(m); btn.setAttribute("aria-expanded", "true");
}
async function doLogout() {
  try { await postJSON("/api/logout", {}); } catch (e) {}
  W = null; me = { logged_in: false }; renderChrome(); updateCounts(); renderGates();
  location.hash = "#studio"; toast("You have been logged out.", "success");
}

/* auth overlay */
function openAuth(m) {
  setAuthMode(m || "login");
  $("auth").hidden = false; document.body.style.overflow = "hidden";
  setTimeout(() => $("email").focus(), 50);
}
function closeAuth() { $("auth").hidden = true; document.body.style.overflow = ""; }
function setAuthMode(m) {
  authMode = m;
  $("tabLogin").setAttribute("aria-selected", m === "login"); $("tabSignup").setAttribute("aria-selected", m === "signup");
  $("authTitle").textContent = m === "login" ? "Welcome back" : "Create your account";
  $("authSub").textContent = m === "login" ? "Log in to start creating voiceovers." : "Sign up free. No card needed.";
  $("authBtn").textContent = m === "login" ? "Log in" : "Create account";
  $("password").autocomplete = m === "login" ? "current-password" : "new-password";
  clearAuthErrors();
}
function clearAuthErrors() { $("emailErr").textContent = ""; $("pwErr").textContent = ""; $("authErr").textContent = ""; }
async function submitAuth(e) {
  e.preventDefault(); clearAuthErrors();
  const email = $("email").value.trim(), pw = $("password").value;
  let bad = false;
  if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { $("emailErr").textContent = "Enter a valid email address."; bad = true; }
  if (pw.length < 6) { $("pwErr").textContent = "Password must be at least 6 characters."; bad = true; }
  if (bad) return;
  const btn = $("authBtn"), label = btn.textContent;
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>Please wait...';
  try {
    await postJSON("/api/" + authMode, { email, password: pw });
    $("password").value = "";
    closeAuth(); await refreshMe();
    location.hash = "#studio"; route();
    toast(authMode === "signup" ? "Account created. Welcome to Vaani!" : "Logged in. Welcome back!", "success");
  } catch (err) { $("authErr").textContent = err.message; }
  finally { btn.disabled = false; btn.textContent = label; }
}

/* ---------------- routing ---------------- */
function route() {
  let p = (location.hash || "#studio").slice(1);
  if (!PAGES[p]) p = "studio";
  document.querySelectorAll(".page").forEach(s => { s.hidden = s.id !== "page-" + p; });
  document.querySelectorAll("#nav a, .side-bottom .nav a").forEach(a => {
    if (a.dataset.page === p) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  $("crumb").textContent = PAGES[p];
  document.title = PAGES[p] + " · Vaani";
  document.body.classList.remove("drawer"); toggleProfileMenu(false);
  window.scrollTo(0, 0);
  if (p === "pricing") renderPricing();
  if ((p === "wallet" || p === "account")) { renderGates(); if (me.logged_in) loadWallet(); }
  if (p === "settings") syncSettings();
}
function renderGates() {
  [["wallet", "Log in to see your wallet", "Your free daily words, purchased words and usage history live here."],
   ["account", "Log in to see your account", "View your profile, balance and recent activity."]].forEach(([k, t, d]) => {
    const g = $("gate-" + k), b = $(k + "-body");
    if (me.logged_in) { g.hidden = true; b.hidden = false; return; }
    b.hidden = true; g.hidden = false;
    g.innerHTML = '<div class="ico">' + ico("user") + '</div><h2>' + t + '</h2><p class="sub">' + d + '</p><button class="btn primary" type="button" data-auth="login">Log in / Sign up</button>';
  });
}

/* ---------------- Voice Studio ---------------- */
function renderChips() {
  $("langChips").innerHTML = Object.entries(DATA).map(([k, m]) =>
    '<button type="button" class="chip-lang' + (k === mode ? " on" : "") + '" role="radio" aria-checked="' + (k === mode) + '" data-lang="' + k + '">' +
    '<span class="native">' + esc(m.label) + '</span>' + (m.label !== EN_NAMES[k] ? '<span class="en">' + esc(EN_NAMES[k]) + '</span>' : '<span class="en">&nbsp;</span>') + '</button>').join("");
}
function renderVoices() {
  const m = DATA[mode];
  $("langHint").textContent = m.hint;
  if (!m.voices.find(v => v.id === voice)) voice = m.voices[0].id;
  $("voices").innerHTML = m.voices.map(v =>
    '<button type="button" class="voice' + (v.id === voice ? " on" : "") + '" role="radio" aria-checked="' + (v.id === voice) + '" data-voice="' + esc(v.id) + '">' +
    '<div class="avatar ' + v.gender + '" aria-hidden="true">' + (v.gender === "Male" ? "👨" : "👩") + '</div>' +
    '<div><div class="v-name">' + esc(v.name) + ' · ' + v.gender + '</div><div class="v-desc">' + esc(v.desc) + '</div></div>' +
    '<span class="vcheck">' + ico("check") + '</span></button>').join("");
}
function setMode(k) { if (!DATA[k]) return; mode = k; renderChips(); renderVoices(); }
function updateSliders() {
  const r = +$("rate").value, p = +$("pitch").value;
  $("rateVal").textContent = r === 0 ? "Normal" : signedPct(r);
  $("pitchVal").textContent = (p >= 0 ? "+" : "") + p + " Hz";
  setFill($("rate")); setFill($("pitch"));
}
function updateCounts() {
  const t = $("text").value, n = wordCount(t), max = CFG.max_words, over = n > max;
  $("wCount").innerHTML = '<b' + (over ? ' class="over"' : "") + '>' + fmt(n) + ' / ' + fmt(max) + '</b> words';
  $("cCount").innerHTML = '<b>' + fmt(t.length) + '</b> characters';
  const bar = $("wBar"); bar.style.width = Math.min(100, n / max * 100) + "%";
  bar.className = over ? "over" : (n > max * .85 ? "warn" : "");
  const cc = $("credCount");
  if (me.logged_in) cc.innerHTML = 'Available: <b>' + fmt(total()) + '</b> (free ' + fmt(me.free_left) + ' · paid ' + fmt(me.paid_words) + ')';
  else cc.innerHTML = 'Free <b>' + fmt(CFG.free_per_day) + '</b> words every day when you log in';
  let note = "", disable = false;
  if (n === 0) { disable = true; note = "Add some text to get started."; }
  else if (over) { disable = true; note = "Maximum " + fmt(max) + " words per generation. Please shorten your script."; }
  else if (me.logged_in && n > total()) { note = "You need " + fmt(n - total()) + " more words. Buy a pack to continue."; }
  else if (!me.logged_in) note = "Log in to generate. It's free to start.";
  else note = "Uses " + fmt(n) + " words. Tip: press Ctrl + Enter to generate.";
  if (!busy) { $("genBtn").disabled = disable; $("genNote").textContent = note; }
}
function setAudioState(s) {
  $("audioIdle").hidden = s !== "idle"; $("audioLoading").hidden = s !== "loading"; $("audioReady").hidden = s !== "ready";
  $("audioBadge").hidden = s !== "ready";
}
async function generate() {
  if (busy) return;
  const text = $("text").value.trim(), n = wordCount(text);
  if (!text) return toast("Please enter some text first.", "error");
  if (n > CFG.max_words) return toast("Maximum " + CFG.max_words + " words per generation.", "error");
  if (!me.logged_in) return openAuth("login");
  busy = true; const btn = $("genBtn");
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span><span>Generating...</span>';
  $("genNote").textContent = "Creating your voiceover...";
  aud.pause(); setAudioState("loading");
  document.getElementById("audioCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
  const form = new FormData();
  form.append("text", text); form.append("voice", voice);
  form.append("rate", signedPct(+$("rate").value)); form.append("pitch", signedHz(+$("pitch").value));
  const t0 = performance.now();
  try {
    const res = await api("/generate", { method: "POST", body: form });
    const blob = await res.blob();
    const secs = ((performance.now() - t0) / 1000).toFixed(1);
    const meta = fmt(n) + " words · " + (VOICE_NAME[voice] || voice) + " · " + EN_NAMES[mode] + " · generated in " + secs + "s";
    await showAudio(blob, meta);
    toast("Your audio is ready.", "success");
    if (prefs.autoplay) aud.play().catch(() => {});
  } catch (e) {
    setAudioState(objUrl ? "ready" : "idle");
    toast(e.message, "error");
    if (e.status === 401) openAuth("login");
    if (e.status === 402) location.hash = "#pricing";
  } finally {
    busy = false; btn.innerHTML = ico("wave") + '<span id="genLabel">Generate Voice</span>';
    await refreshMe(); updateCounts();
  }
}

/* audio player + real waveform */
const aud = $("aud"); let peaks = null, audioDur = 0, objUrl = null, raf = 0;
const dur = () => (isFinite(aud.duration) && aud.duration > 0) ? aud.duration : audioDur;
const mmss = s => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
function computePeaks(buf, n) {
  const d = buf.getChannelData(0), step = Math.max(1, Math.floor(d.length / n)), out = [];
  for (let i = 0; i < n; i++) {
    let m = 0; const s = i * step, e = Math.min(d.length, s + step), stride = Math.max(1, Math.floor(step / 40));
    for (let j = s; j < e; j += stride) { const v = Math.abs(d[j]); if (v > m) m = v; }
    out.push(m);
  }
  const mx = Math.max.apply(null, out) || 1;
  return out.map(v => v / mx);
}
function drawWave() {
  const c = $("wave"); if (!c || $("audioReady").hidden) return;
  const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  if (c.width !== Math.round(w * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  const g = c.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  const n = peaks ? peaks.length : 96, gap = 3, bw = Math.max(2, (w - gap * (n - 1)) / n);
  const d = dur(), prog = d ? Math.min(1, aud.currentTime / d) : 0;
  const grad = g.createLinearGradient(0, 0, w, 0); grad.addColorStop(0, "#22d3ee"); grad.addColorStop(.55, "#3b82f6"); grad.addColorStop(1, "#8b5cf6");
  for (let i = 0; i < n; i++) {
    const v = peaks ? peaks[i] : (Math.abs(Math.sin(i * 1.7) * Math.cos(i * .53)) * .8 + .12);
    const bh = Math.max(4, v * (h - 8)), x = i * (bw + gap), y = (h - bh) / 2;
    g.fillStyle = (i / n) <= prog ? grad : "rgba(255,255,255,.22)";
    g.beginPath(); if (g.roundRect) g.roundRect(x, y, bw, bh, Math.min(3, bw / 2)); else g.rect(x, y, bw, bh); g.fill();
  }
  c.setAttribute("aria-valuenow", Math.round(prog * 100));
}
function tick() {
  $("tCur").textContent = mmss(aud.currentTime); drawWave();
  if (!aud.paused) raf = requestAnimationFrame(tick);
}
function setPlayIcon(playing) {
  $("playIcon").innerHTML = '<use href="#i-' + (playing ? "pause" : "play") + '"/>';
  $("playBtn").setAttribute("aria-label", playing ? "Pause" : "Play");
}
async function showAudio(blob, meta) {
  if (objUrl) URL.revokeObjectURL(objUrl);
  objUrl = URL.createObjectURL(blob);
  aud.src = objUrl; $("dlLink").href = objUrl; $("audioMeta").textContent = meta;
  peaks = null; audioDur = 0; setPlayIcon(false); $("tCur").textContent = "0:00"; $("tDur").textContent = "0:00";
  setAudioState("ready"); drawWave();
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (AC) {
      const ctx = new AC(), buf = await blob.arrayBuffer();
      const dec = await new Promise((res, rej) => { const p = ctx.decodeAudioData(buf, res, rej); if (p && p.catch) p.catch(rej); });
      audioDur = dec.duration; peaks = computePeaks(dec, 96); if (ctx.close) ctx.close();
      $("tDur").textContent = mmss(dur()); drawWave();
    }
  } catch (e) { peaks = null; }
}
aud.addEventListener("loadedmetadata", () => { $("tDur").textContent = mmss(dur()); });
aud.addEventListener("play", () => { setPlayIcon(true); cancelAnimationFrame(raf); raf = requestAnimationFrame(tick); });
aud.addEventListener("pause", () => { setPlayIcon(false); tick(); });
aud.addEventListener("ended", () => { setPlayIcon(false); tick(); });
function seekTo(ratio) { const d = dur(); if (d) { aud.currentTime = Math.max(0, Math.min(d, ratio * d)); tick(); } }
$("wave").addEventListener("click", e => { const r = e.currentTarget.getBoundingClientRect(); seekTo((e.clientX - r.left) / r.width); });
$("wave").addEventListener("keydown", e => {
  if (e.key === "ArrowRight") { aud.currentTime = Math.min(dur(), aud.currentTime + 5); tick(); e.preventDefault(); }
  if (e.key === "ArrowLeft") { aud.currentTime = Math.max(0, aud.currentTime - 5); tick(); e.preventDefault(); }
  if (e.key === " ") { $("playBtn").click(); e.preventDefault(); }
});
$("playBtn").addEventListener("click", () => { if (aud.paused) aud.play().catch(() => {}); else aud.pause(); });
$("playRate").addEventListener("change", e => { aud.playbackRate = +e.target.value; });
window.addEventListener("resize", () => drawWave());

/* ---------------- Meeting Notes ---------------- */
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
let rec = null, listening = false, lastLang = null, recStart = 0, timerId = 0, lastNotes = null, done = new Set();

$("noteLang").innerHTML = CFG.note_langs.map(l => '<option value="' + esc(l.code) + '">' + esc(l.label) + '</option>').join("");
$("noteLang").onchange = () => { if (listening && rec) rec.stop(); };  // onend restarts with the new language
(function () {
  const w = $("notesWarn"), msgs = [];
  if (!SR) msgs.push("Live dictation is not supported in this browser. Use Chrome or Edge, or type or paste your transcript.");
  else if (!window.isSecureContext) msgs.push("The microphone only works on https:// or http://localhost. Open the app through its https address, or paste a transcript.");
  if (msgs.length) { w.hidden = false; w.textContent = msgs.join(" "); }
  if (!SR) { $("micBtn").disabled = true; $("startBtn").disabled = true; }
})();
function updateNotesCount() { $("notesCount").textContent = fmt(wordCount($("notesText").value)) + " words"; }
function appendTranscript(text, lang) {
  const ta = $("notesText"); let prefix;
  if (lang !== lastLang || !ta.value.trim()) { prefix = (ta.value.trim() ? "\n" : "") + "[" + lang + "] "; lastLang = lang; } else prefix = " ";
  ta.value += prefix + text.trim(); ta.scrollTop = ta.scrollHeight; updateNotesCount();
}
function setMic(state, msg) {
  const on = state === "live";
  $("micBtn").classList.toggle("on", on); $("micBtn").setAttribute("aria-pressed", on);
  $("micBtn").setAttribute("aria-label", on ? "Stop recording" : "Start recording");
  $("micDot").classList.toggle("live", on); $("micStatus").textContent = msg;
  $("startBtn").disabled = on || !SR; $("stopBtn").disabled = !on;
}
function tickTimer() { const s = Math.floor((Date.now() - recStart) / 1000); $("recTimer").textContent = String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0"); }
function startRec() {
  if (!SR) return;
  rec = new SR(); rec.continuous = true; rec.interimResults = true; rec.lang = $("noteLang").value;
  const lang = rec.lang;
  rec.onstart = () => setMic("live", "Listening... speak now");
  rec.onresult = e => {
    let interim = "";
    for (let i = e.resultIndex; i < e.results.length; i++) { const r = e.results[i]; if (r.isFinal) appendTranscript(r[0].transcript, lang); else interim += r[0].transcript; }
    $("interim").textContent = interim;
  };
  rec.onerror = e => {
    if (e.error === "no-speech" || e.error === "aborted") return;
    stopRec(e.error === "not-allowed" || e.error === "service-not-allowed" ? "Microphone permission was blocked" : e.error === "language-not-supported" ? "This browser does not support that language" : "Recording error: " + e.error);
    toast("Recording stopped. " + $("micStatus").textContent, "error");
  };
  rec.onend = () => { $("interim").textContent = ""; if (listening) startRec(); };  // Chrome stops on silence, so restart
  try { rec.start(); } catch (e) {}
}
function beginRec() {
  if (listening || !SR) return;
  listening = true; recStart = Date.now(); tickTimer(); timerId = setInterval(tickTimer, 1000);
  setMic("live", "Starting microphone..."); startRec();
}
function stopRec(msg) {
  listening = false; clearInterval(timerId);
  if (rec) { try { rec.stop(); } catch (e) {} }
  setMic("idle", msg || "Microphone idle"); $("interim").textContent = "";
}
$("micBtn").onclick = () => listening ? stopRec() : beginRec();
$("startBtn").onclick = beginRec; $("stopBtn").onclick = () => stopRec();
$("clearNotes").onclick = () => { $("notesText").value = ""; lastLang = null; lastNotes = null; $("notesOut").hidden = true; $("recTimer").textContent = "00:00"; updateNotesCount(); };
$("notesText").addEventListener("input", updateNotesCount);

function fillList(id, items, emptyMsg, kind) {
  const el = $(id); el.textContent = "";
  if (!items.length) { const p = document.createElement("p"); p.className = "empty"; p.textContent = emptyMsg; el.appendChild(p); return; }
  if (kind === "task") {
    items.forEach((t, i) => {
      const l = document.createElement("label"); l.className = "task";
      const c = document.createElement("input"); c.type = "checkbox"; c.checked = done.has(i);
      c.onchange = () => { c.checked ? done.add(i) : done.delete(i); };
      const s = document.createElement("span"); s.textContent = t; l.append(c, s); el.appendChild(l);
    }); return;
  }
  if (kind === "decision") { items.forEach(t => { const d = document.createElement("div"); d.className = "decision"; d.textContent = t; el.appendChild(d); }); return; }
  const ul = document.createElement("ul"); items.forEach(t => { const li = document.createElement("li"); li.textContent = t; ul.appendChild(li); }); el.appendChild(ul);
}
async function makeNotes() {
  const transcript = $("notesText").value.trim(), st = $("notesStatus");
  if (!transcript) { st.textContent = "Record or paste some meeting text first."; return toast("Record or paste some meeting text first.", "error"); }
  const btn = $("makeNotes"); btn.disabled = true; st.textContent = "Creating notes...";
  try {
    lastNotes = await postJSON("/api/notes", { transcript }); done = new Set();
    fillList("oSummary", lastNotes.summary, "Not enough text to summarise.");
    fillList("oDecisions", lastNotes.decisions, "No decisions detected.", "decision");
    fillList("oActions", lastNotes.actions, "No action items detected.", "task");
    $("notesOut").hidden = false; st.textContent = "";
    $("notesOut").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) { st.textContent = e.message; toast(e.message, "error"); }
  finally { btn.disabled = false; }
}
function notesAsText() {
  if (!lastNotes) return "";
  const sec = (t, a, tick) => t + "\n" + (a.length ? a.map((x, i) => (tick ? (done.has(i) ? "[x] " : "[ ] ") : "- ") + x).join("\n") : "- (none)") + "\n";
  return "MEETING NOTES\n" + new Date().toLocaleString("en-IN") + "\n\n" + sec("SUMMARY", lastNotes.summary) + "\n" + sec("KEY DECISIONS", lastNotes.decisions) + "\n" + sec("ACTION ITEMS", lastNotes.actions, true) + "\nFULL TRANSCRIPT\n" + $("notesText").value + "\n";
}
$("makeNotes").onclick = makeNotes;
$("copyNotes").onclick = () => copyText(notesAsText()).then(() => toast("Notes copied.", "success")).catch(() => toast("Could not copy. Select the text manually.", "error"));
$("dlNotes").onclick = () => {
  const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob([notesAsText()], { type: "text/plain;charset=utf-8" }));
  a.download = "meeting-notes.txt"; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
};
$("readNotes").onclick = () => {
  if (!lastNotes || !lastNotes.summary.length) return toast("Generate a summary first.", "error");
  let out = [], count = 0;
  for (const s of lastNotes.summary) { const w = wordCount(s); if (out.length && count + w > CFG.max_words) break; out.push(s); count += w; }
  $("text").value = out.join(" ");
  if (lastLang && NOTE_TO_TAB[lastLang]) setMode(NOTE_TO_TAB[lastLang]);
  updateCounts(); location.hash = "#studio";
  toast(out.length < lastNotes.summary.length ? "Loaded the first " + out.length + " summary sentences (limit " + CFG.max_words + " words per generation)." : "Summary loaded. Press Generate Voice.", "success");
};

/* ---------------- Wallet / pricing ---------------- */
const payOK = () => !!CFG.razorpay_key;
function planHTML(p, opts) {
  opts = opts || {};
  const free = p.id === "free", rec = p.id === "creator";
  const price = free ? '<div class="price">Free</div>' : (p.price == null ? '<div class="price na">Price not set yet</div>' : '<div class="price">₹' + fmt(p.price) + '</div>');
  const per = (!free && p.price != null) ? '<li>' + ico("check") + '₹' + (+(p.price / p.words * 1000).toFixed(2)) + ' per 1,000 words</li>' : "";
  const feats = free
    ? '<li>' + ico("check") + 'Resets every day</li><li>' + ico("check") + 'All 11 languages and every voice</li><li>' + ico("check") + 'Speed &amp; pitch controls, MP3 download</li>'
    : per + '<li>' + ico("check") + 'Never expires</li><li>' + ico("check") + 'Used after your free daily words</li><li>' + ico("check") + 'All languages and voices</li>';
  let action;
  if (free) action = '<button class="btn" type="button" disabled>' + (me.logged_in ? "Included in your account" : "Included with every account") + '</button>';
  else if (p.price == null) action = '<button class="btn" type="button" disabled>Not available yet</button>';
  else if (!payOK()) action = '<button class="btn" type="button" disabled title="Payments are not enabled on this server">Payments unavailable</button>';
  else action = '<button class="btn ' + (rec ? "primary" : "") + '" type="button" data-buy="' + esc(p.id) + '">Buy ' + esc(p.name) + '</button>';
  return '<div class="card plan hover' + (rec ? " rec" : "") + '">' + (rec ? '<span class="tagrec">Recommended</span>' : "") +
    '<h3>' + esc(p.name) + '</h3><div class="words">' + fmt(p.words) + ' <small>' + (free ? "words / day" : "words") + '</small></div>' + price +
    '<ul>' + feats + '</ul>' + action + '</div>';
}
function allPlans() { return [{ id: "free", name: "Free", words: CFG.free_per_day, price: 0 }].concat(CFG.packs); }
function renderPricing() {
  let banner = "";
  if (me.logged_in) banner = '<div class="card row" style="margin-bottom:22px"><span class="badge ok">Your balance</span><span><b>' + fmt(me.free_left) + '</b> free words left today</span><span><b>' + fmt(me.paid_words) + '</b> paid words</span><span class="spacer"></span><a class="btn sm" href="#wallet">Open wallet</a></div>';
  else banner = '<div class="card row" style="margin-bottom:22px"><span class="badge">New here?</span><span>Create a free account to get ' + fmt(CFG.free_per_day) + ' words every day.</span><span class="spacer"></span><button class="btn primary sm" type="button" data-auth="signup">Sign up free</button></div>';
  $("pricing-banner").innerHTML = banner;
  $("pricing-plans").innerHTML = allPlans().map(p => planHTML(p)).join("");
  $("pricing-note").textContent = payOK() ? "Payments are processed securely by Razorpay. Words are added only after the payment is verified by our server." : "Payments are not enabled on this server yet, so purchases are switched off.";
}
async function buy(packId) {
  if (!me.logged_in) return openAuth("signup");
  const btn = document.querySelector('[data-buy="' + packId + '"]'); if (btn) { btn.disabled = true; btn.textContent = "Opening checkout..."; }
  try {
    const o = await postJSON("/api/pay/create", { pack_id: packId });
    await new Promise((res, rej) => {
      if (window.Razorpay) return res();
      const s = document.createElement("script"); s.src = "https://checkout.razorpay.com/v1/checkout.js"; s.onload = res; s.onerror = () => rej(new Error("Could not load the payment window."));
      document.head.appendChild(s);
    });
    new Razorpay({
      key: o.key_id, amount: o.amount, currency: "INR", name: "Vaani", description: o.description, order_id: o.order_id,
      theme: { color: "#8b5cf6" },
      handler: async r => {
        try {
          await postJSON("/api/pay/verify", { order_id: r.razorpay_order_id, payment_id: r.razorpay_payment_id, signature: r.razorpay_signature });
          toast("Payment verified. Words added to your wallet.", "success"); await refreshMe(); renderPricing(); if (location.hash === "#wallet") loadWallet();
        } catch (e) { toast(e.message, "error"); }
      },
      modal: { ondismiss: () => { renderPricing(); if (location.hash === "#wallet") renderWallet(); } },
    }).open();
  } catch (e) { toast(e.message, "error"); renderPricing(); if (location.hash === "#wallet") renderWallet(); }
}
function resetIn() {
  const IST = 5.5 * 3600000, now = Date.now(), next = (Math.floor((now + IST) / 86400000) + 1) * 86400000 - IST, ms = next - now;
  return Math.floor(ms / 3600000) + "h " + Math.floor(ms % 3600000 / 60000) + "m";
}
function skeletonHTML() { return '<div class="stats"><div class="card"><div class="skel" style="height:90px"></div></div><div class="card"><div class="skel" style="height:90px"></div></div><div class="card"><div class="skel" style="height:90px"></div></div></div><div class="card"><div class="skel" style="height:160px"></div></div>'; }
async function loadWallet() {
  const wb = $("wallet-body"), ab = $("account-body");
  if (!W) { wb.innerHTML = skeletonHTML(); ab.innerHTML = skeletonHTML(); }
  try { W = await (await api("/api/wallet")).json(); renderWallet(); renderAccount(); }
  catch (e) { if (e.status !== 401) toast(e.message, "error"); const m = '<div class="card gate"><p class="sub">Could not load your wallet.</p><button class="btn" type="button" data-retry>Try again</button></div>'; wb.innerHTML = m; ab.innerHTML = m; }
}
function dailyHTML() {
  const d = (W.daily || []).slice().reverse();
  if (!d.length) return '<div class="none">No audio generated yet.</div>';
  const mx = Math.max.apply(null, d.map(x => x.words)) || 1;
  return '<div class="daily">' + d.map(x => '<div class="col" title="' + esc(x.day) + ': ' + fmt(x.words) + ' words"><div class="bar" style="height:' + Math.max(3, x.words / mx * 90) + '%"></div><small>' + esc(x.day.slice(8)) + '/' + esc(x.day.slice(5, 7)) + '</small></div>').join("") + '</div>';
}
function recentHTML() {
  if (!W.recent.length) return '<div class="none">Nothing here yet. Generate your first voiceover in Voice Studio.</div>';
  return W.recent.map(r => '<div class="it"><div>' + fmt(r.words) + ' words<small>' + esc(VOICE_NAME[r.voice] || r.voice || "Voice") + ' · free ' + fmt(r.free_used) + ' / paid ' + fmt(r.paid_used) + '</small></div><div style="text-align:right;color:var(--muted)">' + esc(r.created.slice(0, 16).replace("T", " ")) + '</div></div>').join("");
}
function purchasesHTML() {
  if (!W.purchases.length) return '<div class="none">No purchases yet.</div>';
  const nm = {}; CFG.packs.forEach(p => { nm[p.id] = p.name; });
  return W.purchases.map(r => '<div class="it"><div>' + esc(nm[r.pack_id] || r.pack_id) + ' · ' + fmt(r.words) + ' words<small>' + esc(r.created.slice(0, 16).replace("T", " ")) + '</small></div><div><b>₹' + fmt(r.amount) + '</b></div></div>').join("");
}
function renderWallet() {
  if (!W) return;
  const pct = W.free_per_day ? Math.min(100, W.used_today / W.free_per_day * 100) : 0;
  $("wallet-body").innerHTML =
    '<div class="stats">' +
    '<div class="card stat"><small>Free words today</small><div class="big-n">' + fmt(W.free_left) + '</div><div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="' + W.free_per_day + '" aria-valuenow="' + W.used_today + '"><i style="width:' + pct + '%"></i></div><div class="sub" style="font-size:.8rem">' + fmt(W.used_today) + ' of ' + fmt(W.free_per_day) + ' used · resets in <span class="reset-in">' + resetIn() + '</span> (midnight IST)</div></div>' +
    '<div class="card stat"><small>Purchased words</small><div class="big-n">' + fmt(W.paid_words) + '</div><div class="sub" style="font-size:.8rem">Never expire. Used after free words.</div></div>' +
    '<div class="card stat"><small>Total available</small><div class="big-n grad-text">' + fmt(W.free_left + W.paid_words) + '</div><div class="sub" style="font-size:.8rem">Free first, then purchased.</div></div></div>' +
    '<h2 style="margin:6px 0 14px;font-size:1.15rem">Top up your wallet</h2><div class="plans">' + CFG.packs.map(p => planHTML(p)).join("") + '</div>' +
    (payOK() ? "" : '<p class="hint-note">Payments are not enabled on this server yet.</p>') +
    (CFG.dev ? '<div class="row" style="margin-top:14px"><button class="btn" type="button" data-dev>Add 5,000 test words (development mode)</button></div>' : "") +
    '<div class="two"><div class="card"><h2 style="font-size:1.05rem;margin-bottom:6px">Usage history</h2><div class="sub" style="font-size:.8rem">Words used per day (last 14 days)</div>' + dailyHTML() + '<div class="list" style="margin-top:12px">' + recentHTML() + '</div></div>' +
    '<div class="card"><h2 style="font-size:1.05rem;margin-bottom:6px">Purchase history</h2><div class="list">' + purchasesHTML() + '</div></div></div>';
}
function renderAccount() {
  if (!W) return;
  const total7 = (W.daily || []).slice(0, 7).reduce((a, b) => a + b.words, 0);
  $("account-body").innerHTML =
    '<div class="card row" style="gap:16px;margin-bottom:20px"><div class="avatar-s" style="width:56px;height:56px;font-size:1.4rem">' + esc(W.email.charAt(0)) + '</div><div><b>' + esc(W.email) + '</b><div class="sub" style="font-size:.85rem">Signed in on this device</div></div><span class="spacer"></span><a class="btn" href="#settings">' + ico("sliders") + 'Settings</a><button class="btn danger" type="button" data-logout>' + ico("logout") + 'Log out</button></div>' +
    '<div class="stats"><div class="card stat"><small>Available words</small><div class="big-n grad-text">' + fmt(W.free_left + W.paid_words) + '</div><div class="sub" style="font-size:.8rem">Free ' + fmt(W.free_left) + ' · paid ' + fmt(W.paid_words) + '</div></div>' +
    '<div class="card stat"><small>Used today</small><div class="big-n">' + fmt(W.recent.filter(r => r.created.slice(0, 10) === (W.daily[0] || {}).day && (W.daily[0] || {}).day === new Date(Date.now() + 19800000).toISOString().slice(0, 10)).reduce((a, b) => a + b.words, 0)) + '</div><div class="sub" style="font-size:.8rem">Words generated today</div></div>' +
    '<div class="card stat"><small>Last 7 days</small><div class="big-n">' + fmt(total7) + '</div><div class="sub" style="font-size:.8rem">Words generated (days with activity)</div></div></div>' +
    '<div class="two" style="margin-top:0"><div class="card"><h2 style="font-size:1.05rem">Recent activity</h2><div class="list" style="margin-top:8px">' + recentHTML() + '</div></div>' +
    '<div class="card"><h2 style="font-size:1.05rem">Daily usage</h2>' + dailyHTML() + '<div class="row" style="margin-top:16px"><a class="btn primary" href="#wallet">' + ico("wallet") + 'Open Word Wallet</a></div></div></div>';
}

/* ---------------- Settings ---------------- */
function syncSettings() {
  $("setLang").value = prefs.lang; $("setRate").value = prefs.rate; $("setPitch").value = prefs.pitch;
  $("setAuto").checked = prefs.autoplay; $("setMotion").checked = prefs.reduceMotion; $("setNoteLang").value = prefs.noteLang;
  $("setRateVal").textContent = prefs.rate === 0 ? "Normal" : signedPct(prefs.rate); $("setPitchVal").textContent = (prefs.pitch >= 0 ? "+" : "") + prefs.pitch + " Hz";
  setFill($("setRate")); setFill($("setPitch"));
}
function applyPrefs(applyToStudio) {
  document.body.classList.toggle("reduce-motion", !!prefs.reduceMotion);
  if (applyToStudio) {
    $("rate").value = prefs.rate; $("pitch").value = prefs.pitch; updateSliders();
    $("noteLang").value = prefs.noteLang; setMode(prefs.lang);
  }
}
$("setLang").innerHTML = Object.entries(DATA).map(([k, m]) => '<option value="' + k + '">' + esc(m.label) + (m.label !== EN_NAMES[k] ? " (" + EN_NAMES[k] + ")" : "") + '</option>').join("");
$("setNoteLang").innerHTML = $("noteLang").innerHTML;
function savePref(k, v) { prefs[k] = v; store.set("prefs", prefs); applyPrefs(k === "lang" || k === "rate" || k === "pitch" || k === "noteLang"); syncSettings(); }
$("setLang").onchange = e => savePref("lang", e.target.value);
$("setRate").oninput = e => savePref("rate", +e.target.value);
$("setPitch").oninput = e => savePref("pitch", +e.target.value);
$("setAuto").onchange = e => savePref("autoplay", e.target.checked);
$("setMotion").onchange = e => savePref("reduceMotion", e.target.checked);
$("setNoteLang").onchange = e => savePref("noteLang", e.target.value);
$("resetPrefs").onclick = () => { prefs = Object.assign({}, DEFAULTS); store.set("prefs", prefs); applyPrefs(true); syncSettings(); toast("Settings reset.", "success"); };

/* ---------------- wiring ---------------- */
document.addEventListener("click", e => {
  const t = e.target;
  const a = t.closest("[data-auth]"); if (a) return openAuth(a.dataset.auth);
  const b = t.closest("[data-buy]"); if (b) return buy(b.dataset.buy);
  if (t.closest("[data-logout]")) return doLogout();
  if (t.closest("[data-retry]")) return loadWallet();
  if (t.closest("[data-dev]")) { postJSON("/api/dev/grant", {}).then(() => { toast("Test words added.", "success"); refreshMe(); loadWallet(); }).catch(err => toast(err.message, "error")); return; }
  const lg = t.closest("[data-lang]"); if (lg) return setMode(lg.dataset.lang);
  const vc = t.closest("[data-voice]"); if (vc) { voice = vc.dataset.voice; return renderVoices(); }
  if (t.closest("#profBtn")) return toggleProfileMenu();
  if (!t.closest(".menu-wrap")) toggleProfileMenu(false);
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape") { toggleProfileMenu(false); document.body.classList.remove("drawer"); if (!$("auth").hidden) closeAuth(); }
});
$("menuBtn").onclick = () => document.body.classList.toggle("drawer");
$("scrim").onclick = () => document.body.classList.remove("drawer");
$("collapseBtn").onclick = () => {
  const c = document.body.classList.toggle("collapsed"); store.set("collapsed", c);
  $("collapseBtn").setAttribute("aria-expanded", !c); $("collapseBtn").setAttribute("aria-label", c ? "Expand sidebar" : "Collapse sidebar");
};
$("authClose").onclick = closeAuth;
$("tabLogin").onclick = () => setAuthMode("login"); $("tabSignup").onclick = () => setAuthMode("signup");
$("authForm").addEventListener("submit", submitAuth);
$("pwToggle").onclick = () => {
  const p = $("password"), show = p.type === "password"; p.type = show ? "text" : "password";
  $("pwToggle").setAttribute("aria-label", show ? "Hide password" : "Show password");
  $("pwToggle").innerHTML = ico(show ? "eyeoff" : "eye");
};
$("sampleBtn").onclick = () => { $("text").value = DATA[mode].sample; updateCounts(); };
$("clearBtn").onclick = () => { $("text").value = ""; updateCounts(); $("text").focus(); };
$("text").addEventListener("input", updateCounts);
$("text").addEventListener("keydown", e => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") generate(); });
$("rate").addEventListener("input", updateSliders); $("pitch").addEventListener("input", updateSliders);
$("genBtn").onclick = generate;
window.addEventListener("hashchange", route);
setInterval(() => document.querySelectorAll(".reset-in").forEach(el => { el.textContent = resetIn(); }), 60000);

/* ---------------- init ---------------- */
waveBars($("heroWave"), 34, 14, 100); waveBars($("authWave"), 30, 12, 70); waveBars($("ghostWave"), 40, 8, 38); waveBars($("genWave"), 36, 20, 60);
$("authFree").textContent = fmt(CFG.free_per_day) + " free words every day";
if (store.get("collapsed", false) && window.innerWidth > 900) { document.body.classList.add("collapsed"); $("collapseBtn").setAttribute("aria-expanded", "false"); }
applyPrefs(true); renderChips(); renderVoices(); updateSliders(); updateCounts(); updateNotesCount(); setAudioState("idle");
$("noteLang").value = prefs.noteLang;
route();
refreshMe();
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
        print("Note: Razorpay keys not set, so paid packs are disabled. Set DEV_MODE=1 to test with free credits.")
    missing = [p["name"] for p in PACKS if p["price"] is None]
    if missing:
        print("Note: no price set for " + ", ".join(missing) + " (set PRICE_<PLAN>_INR). Those packs can't be bought yet.")
    print()
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=False)
