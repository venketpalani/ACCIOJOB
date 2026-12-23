import base64
import hashlib
import hmac
import json
import mimetypes
import os
import random
import re
import secrets
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
DATABASE = ROOT / "data" / "krikbuzz.sqlite3"
PORT = int(os.environ.get("PORT", "8000"))
configured_token_secret = os.environ.get("TOKEN_SECRET")
if configured_token_secret and len(configured_token_secret.encode()) < 32:
    raise RuntimeError("TOKEN_SECRET must be at least 32 bytes.")
TOKEN_SECRET = (configured_token_secret or secrets.token_urlsafe(32)).encode()
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
ADMIN_BOOTSTRAP_TOKEN = os.environ.get("ADMIN_BOOTSTRAP_TOKEN", "")
if ADMIN_BOOTSTRAP_TOKEN and len(ADMIN_BOOTSTRAP_TOKEN.encode()) < 32:
    raise RuntimeError("ADMIN_BOOTSTRAP_TOKEN must be at least 32 bytes.")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
DB_LOCK = threading.RLock()
HUB_LOCK = threading.RLock()
HUB = {}
RATE_LOCK = threading.Lock()
CHAT_TIMES = {}
STOP_SIMULATOR = threading.Event()


class APIError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


def connect_db():
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def initialize_db():
    with DB_LOCK:
        db = connect_db()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'fan',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS matches (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                team_a TEXT NOT NULL,
                team_b TEXT NOT NULL,
                venue TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'LIVE',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS match_state (
                match_id TEXT PRIMARY KEY REFERENCES matches(id),
                innings INTEGER NOT NULL DEFAULT 1,
                legal_balls INTEGER NOT NULL DEFAULT 0,
                innings_runs INTEGER NOT NULL DEFAULT 0,
                wickets INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS balls (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL REFERENCES matches(id),
                innings INTEGER NOT NULL,
                over INTEGER NOT NULL,
                ball INTEGER NOT NULL,
                batter TEXT NOT NULL,
                bowler TEXT NOT NULL,
                runs INTEGER NOT NULL,
                extras INTEGER NOT NULL DEFAULT 0,
                wicket INTEGER NOT NULL DEFAULT 0,
                legal INTEGER NOT NULL DEFAULT 1,
                commentary TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS balls_match_seq ON balls(match_id, seq);
            CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL REFERENCES matches(id),
                user_id INTEGER NOT NULL REFERENCES users(id),
                innings INTEGER NOT NULL,
                over INTEGER NOT NULL,
                bucket TEXT NOT NULL,
                points INTEGER NOT NULL DEFAULT 0,
                scored INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(match_id, user_id, innings, over)
            );
            CREATE TABLE IF NOT EXISTS chat (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT NOT NULL REFERENCES matches(id),
                user_id INTEGER NOT NULL REFERENCES users(id),
                name TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_match_id ON chat(match_id, id);
            """
        )
        db.execute(
            "INSERT OR IGNORE INTO matches(id, title, team_a, team_b, venue, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("demo", "T20 International · 2nd Match", "IND", "AUS", "Wankhede Stadium, Mumbai", now_iso()),
        )
        db.execute(
            "INSERT OR IGNORE INTO match_state(match_id, innings, legal_balls, innings_runs, wickets) VALUES ('demo', 1, 0, 0, 0)"
        )
        db.commit()
        db.close()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310000)
    return base64.urlsafe_b64encode(salt + digest).decode()


def verify_password(password, encoded):
    try:
        raw = base64.urlsafe_b64decode(encoded.encode())
        salt, expected = raw[:16], raw[16:]
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310000)
        return hmac.compare_digest(expected, actual)
    except (ValueError, TypeError):
        return False


def create_token(user):
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {"sub": user["id"], "name": user["name"], "email": user["email"], "role": user["role"],
             "exp": int(time.time()) + 60 * 60 * 24 * 14},
            separators=(",", ":"),
        ).encode()
    ).rstrip(b"=").decode()
    body = header + "." + payload
    signature = base64.urlsafe_b64encode(hmac.new(TOKEN_SECRET, body.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return body + "." + signature


def read_token(token):
    try:
        header, payload, signature = token.split(".")
        body = header + "." + payload
        expected = base64.urlsafe_b64encode(hmac.new(TOKEN_SECRET, body.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if data.get("exp", 0) < time.time():
            raise ValueError("expired token")
        return data
    except (ValueError, TypeError, json.JSONDecodeError):
        raise APIError(401, "Please log in to continue.")


def require_user(handler):
    authorization = handler.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise APIError(401, "Please log in to continue.")
    claims = read_token(authorization[7:])
    with DB_LOCK:
        db = connect_db()
        user = db.execute(
            "SELECT id, email, name, role FROM users WHERE id=?", (claims.get("sub"),)
        ).fetchone()
        db.close()
    if not user:
        raise APIError(401, "Please log in to continue.")
    return {"sub": user["id"], "email": user["email"], "name": user["name"], "role": user["role"]}


def ai_text(prompt, fallback, max_tokens=120):
    if not GEMINI_API_KEY:
        return fallback
    url = "https://generativelanguage.googleapis.com/v1beta/models/{0}:generateContent?key={1}".format(
        GEMINI_MODEL, GEMINI_API_KEY
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens},
    }
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            result = json.loads(response.read().decode())
        text = result["candidates"][0]["content"]["parts"][0]["text"].strip()
        return text[:500] if text else fallback
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
        print("Gemini request failed ({0}).".format(type(exc).__name__), flush=True)
        return fallback


def outcome_commentary(ball):
    if ball["wicket"]:
        return "{0} is gone! {1} strikes.".format(ball["batter"], ball["bowler"])
    if ball["runs"] == 6:
        return "SIX! {0} launches it over the ropes.".format(ball["batter"])
    if ball["runs"] == 4:
        return "FOUR! {0} finds the boundary.".format(ball["batter"])
    if ball["extras"]:
        return "{0} run{1} from the delivery, including {2} extra.".format(
            ball["runs"] + ball["extras"], "" if ball["runs"] + ball["extras"] == 1 else "s", ball["extras"]
        )
    return "{0} make{1} {2} run{3}.".format(
        ball["batter"], "s" if ball["runs"] == 1 else "", ball["runs"], "" if ball["runs"] == 1 else "s"
    )


def bucket_for(runs):
    if runs <= 5:
        return "0-5"
    if runs <= 10:
        return "6-10"
    return "11+"


BUCKETS = ["0-5", "6-10", "11+"]


def frame(payload, opcode=1):
    data = payload if isinstance(payload, bytes) else json.dumps(payload, separators=(",", ":")).encode()
    first = bytes([0x80 | opcode])
    length = len(data)
    if length < 126:
        return first + bytes([length]) + data
    if length < 65536:
        return first + bytes([126]) + struct.pack("!H", length) + data
    return first + bytes([127]) + struct.pack("!Q", length) + data


class SocketClient:
    def __init__(self, connection):
        self.connection = connection
        self.send_lock = threading.Lock()
        self.closed = False

    def send(self, payload):
        if self.closed:
            return
        try:
            with self.send_lock:
                self.connection.sendall(frame(payload))
        except OSError:
            self.closed = True


def broadcast(match_id, payload):
    with HUB_LOCK:
        clients = list(HUB.get(match_id, []))
    for client in clients:
        client.send(payload)
    with HUB_LOCK:
        HUB[match_id] = [client for client in HUB.get(match_id, []) if not client.closed]


def ball_payload(row):
    return {
        "type": "ball", "seq": row["seq"], "matchId": row["match_id"],
        "innings": row["innings"], "over": row["over"], "ball": row["ball"],
        "batter": row["batter"], "bowler": row["bowler"], "runs": row["runs"],
        "extras": row["extras"], "wicket": bool(row["wicket"]), "legal": bool(row["legal"]),
        "commentary": row["commentary"], "createdAt": row["created_at"],
    }


def score_for_match(match_id, innings=None):
    with DB_LOCK:
        db = connect_db()
        state = db.execute("SELECT * FROM match_state WHERE match_id=?", (match_id,)).fetchone()
        match = db.execute("SELECT team_a, team_b FROM matches WHERE id=?", (match_id,)).fetchone()
        if not state or not match:
            db.close()
            return None
        innings = innings or state["innings"]
        rows = db.execute(
            "SELECT COALESCE(SUM(runs + extras), 0) AS runs, "
            "COALESCE(SUM(wicket), 0) AS wickets, COALESCE(SUM(legal), 0) AS legal_balls "
            "FROM balls WHERE match_id=? AND innings=?",
            (match_id, innings),
        ).fetchone()
        inning_rows = db.execute(
            "SELECT innings, COALESCE(SUM(runs + extras), 0) AS runs, "
            "COALESCE(SUM(wicket), 0) AS wickets, COALESCE(SUM(legal), 0) AS legal_balls "
            "FROM balls WHERE match_id=? GROUP BY innings ORDER BY innings DESC",
            (match_id,),
        ).fetchall()
        db.close()
    legal_balls = rows["legal_balls"]
    overs = "{0}.{1}".format(legal_balls // 6, legal_balls % 6)
    rate = (rows["runs"] * 6 / legal_balls) if legal_balls else 0
    latest_team_scores = {}
    for inning_row in inning_rows:
        team_key = "teamA" if inning_row["innings"] % 2 else "teamB"
        if team_key not in latest_team_scores:
            balls = inning_row["legal_balls"]
            latest_team_scores[team_key] = {
                "runs": inning_row["runs"], "wickets": inning_row["wickets"],
                "legalBalls": balls, "overs": "{0}.{1}".format(balls // 6, balls % 6),
            }
    return {
        "innings": innings, "runs": rows["runs"], "wickets": rows["wickets"],
        "legalBalls": legal_balls, "overs": overs, "runRate": round(rate, 2),
        "battingTeam": "teamA" if innings % 2 else "teamB",
        "teamAScore": latest_team_scores.get("teamA"),
        "teamBScore": latest_team_scores.get("teamB"),
    }


def score_predictions(db, match_id, innings, over, over_runs):
    actual = bucket_for(over_runs)
    rows = db.execute(
        "SELECT id, bucket FROM predictions WHERE match_id=? AND innings=? AND over=? AND scored=0",
        (match_id, innings, over),
    ).fetchall()
    for prediction in rows:
        if prediction["bucket"] == actual:
            points = 10
        elif abs(BUCKETS.index(prediction["bucket"]) - BUCKETS.index(actual)) == 1:
            points = 3
        else:
            points = 0
        db.execute("UPDATE predictions SET points=?, scored=1 WHERE id=?", (points, prediction["id"]))


def create_ball(match_id="demo", overrides=None):
    overrides = overrides or {}
    with DB_LOCK:
        db = connect_db()
        state = db.execute("SELECT * FROM match_state WHERE match_id=?", (match_id,)).fetchone()
        match = db.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
        if not state or not match:
            db.close()
            raise APIError(404, "Match not found.")
        innings, legal_balls = state["innings"], state["legal_balls"]
        over, ball_number = legal_balls // 6 + 1, legal_balls % 6 + 1
        if overrides:
            try:
                runs = max(0, min(6, int(overrides.get("runs", 0))))
                wicket = bool(overrides.get("wicket", False))
                extras = max(0, min(2, int(overrides.get("extras", 0))))
                legal = bool(overrides.get("legal", True))
            except (TypeError, ValueError):
                raise APIError(400, "runs and extras must be valid integers.")
        else:
            rng = random.random()
            runs = 0 if rng < 0.28 else 1 if rng < 0.61 else 2 if rng < 0.76 else 3 if rng < 0.79 else 4 if rng < 0.94 else 6
            wicket = random.random() < 0.055
            extras = 1 if random.random() < 0.035 else 0
            legal = not (extras and random.random() < 0.42)
        if innings % 2:
            batter = random.choice(["R. Sharma", "S. Gill", "V. Kohli", "S. Yadav", "H. Pandya", "R. Jadeja"])
            bowler = random.choice(["P. Cummins", "M. Starc", "J. Hazlewood", "A. Zampa"])
        else:
            batter = random.choice(["D. Warner", "T. Head", "S. Smith", "M. Marsh", "G. Maxwell", "J. Inglis"])
            bowler = random.choice(["J. Bumrah", "M. Shami", "A. Singh", "K. Yadav"])
        commentary = outcome_commentary(
            {"batter": batter, "bowler": bowler, "runs": runs, "extras": extras, "wicket": wicket}
        )
        created_at = now_iso()
        cursor = db.execute(
            "INSERT INTO balls(match_id, innings, over, ball, batter, bowler, runs, extras, wicket, legal, commentary, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (match_id, innings, over, ball_number, batter, bowler, runs, extras, int(wicket), int(legal), commentary, created_at),
        )
        total = runs + extras
        next_legal_balls = legal_balls + int(legal)
        next_runs = state["innings_runs"] + total
        next_wickets = state["wickets"] + int(wicket)
        db.execute(
            "UPDATE match_state SET legal_balls=?, innings_runs=?, wickets=? WHERE match_id=?",
            (next_legal_balls, next_runs, next_wickets, match_id),
        )
        innings_ended = next_legal_balls >= 120 or next_wickets >= 10
        if (legal and next_legal_balls % 6 == 0) or innings_ended:
            over_total = db.execute(
                "SELECT COALESCE(SUM(runs + extras), 0) FROM balls "
                "WHERE match_id=? AND innings=? AND over=?",
                (match_id, innings, over),
            ).fetchone()[0]
            score_predictions(db, match_id, innings, over, over_total)
        if innings_ended:
            next_innings = innings + 1
            db.execute(
                "UPDATE match_state SET innings=?, legal_balls=0, innings_runs=0, wickets=0 WHERE match_id=?",
                (next_innings, match_id),
            )
        db.execute("UPDATE matches SET updated_at=? WHERE id=?", (created_at, match_id))
        row = db.execute("SELECT * FROM balls WHERE seq=?", (cursor.lastrowid,)).fetchone()
        payload = ball_payload(row)
        db.commit()
        db.close()
    return payload


def simulator():
    while not STOP_SIMULATOR.is_set():
        try:
            ball = create_ball()
            # The live feed is committed and broadcast before any optional AI request.
            broadcast(ball["matchId"], ball)
            if GEMINI_API_KEY:
                threading.Thread(target=refresh_commentary, args=(ball,), daemon=True).start()
        except (sqlite3.Error, OSError) as exc:
            print("Simulator error: {0}".format(exc), flush=True)
        STOP_SIMULATOR.wait(2.5)


def refresh_commentary(ball):
    facts = json.dumps(
        {key: ball[key] for key in ("innings", "over", "ball", "batter", "bowler", "runs", "extras", "wicket", "legal")},
        separators=(",", ":"),
    )
    prompt = (
        "Write one short cricket commentary line using only these ball facts. Do not infer match totals or add facts. "
        "Return only the line. Ball facts: " + facts
    )
    commentary = ai_text(prompt, ball["commentary"], 35)
    if commentary == ball["commentary"]:
        return
    with DB_LOCK:
        db = connect_db()
        db.execute("UPDATE balls SET commentary=? WHERE seq=?", (commentary, ball["seq"]))
        db.commit()
        db.close()
    broadcast(ball["matchId"], {"type": "commentary", "seq": ball["seq"], "commentary": commentary})


def make_match(match):
    score = score_for_match(match["id"])
    state = None
    with DB_LOCK:
        db = connect_db()
        state = db.execute("SELECT * FROM match_state WHERE match_id=?", (match["id"],)).fetchone()
        db.close()
    return {
        "id": match["id"], "title": match["title"], "teamA": match["team_a"],
        "teamB": match["team_b"], "venue": match["venue"], "status": match["state"],
        "score": score,
        "nextOver": (
            state["legal_balls"] // 6 + (1 if state["legal_balls"] % 6 == 0 else 2)
            if state else 1
        ),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "KrikbuzzLive/1.0"

    def log_message(self, fmt, *args):
        print("{0} - {1}".format(self.address_string(), fmt % args), flush=True)

    def send_json(self, status, body):
        raw = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(raw)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 16384:
                raise APIError(413, "Request body is too large.")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("object required")
            return data
        except (ValueError, json.JSONDecodeError):
            raise APIError(400, "Request body must be valid JSON.")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            self.websocket(parse_qs(parsed.query))
            return
        try:
            self.route_get(parsed.path, parse_qs(parsed.query))
        except APIError as exc:
            self.send_json(exc.status, {"error": exc.message})
        except (sqlite3.Error, OSError) as exc:
            print("Request error: {0}".format(exc), flush=True)
            self.send_json(500, {"error": "The server could not complete this request."})

    def do_POST(self):
        try:
            self.route_post(urlparse(self.path).path, self.read_json())
        except APIError as exc:
            self.send_json(exc.status, {"error": exc.message})
        except (sqlite3.Error, OSError) as exc:
            print("Request error: {0}".format(exc), flush=True)
            self.send_json(500, {"error": "The server could not complete this request."})

    def route_get(self, path, query):
        if path == "/api/health":
            self.send_json(200, {"status": "ok"})
            return
        if path == "/api/matches":
            with DB_LOCK:
                db = connect_db()
                matches = db.execute("SELECT * FROM matches ORDER BY updated_at DESC").fetchall()
                db.close()
            self.send_json(200, {"matches": [make_match(match) for match in matches]})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/balls", path)
        if match:
            match_id = unquote(match.group(1))
            try:
                since = max(0, int(query.get("since", ["0"])[0]))
            except ValueError:
                raise APIError(400, "since must be an integer sequence number.")
            limit = None
            if "limit" in query:
                try:
                    limit = int(query["limit"][0])
                except (TypeError, ValueError):
                    raise APIError(400, "limit must be an integer between 1 and 500.")
                if limit < 1 or limit > 500:
                    raise APIError(400, "limit must be an integer between 1 and 500.")
            with DB_LOCK:
                db = connect_db()
                exists = db.execute("SELECT 1 FROM matches WHERE id=?", (match_id,)).fetchone()
                if limit is None:
                    rows = db.execute(
                        "SELECT * FROM balls WHERE match_id=? AND seq>? ORDER BY seq",
                        (match_id, since),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT * FROM balls WHERE match_id=? AND seq>? ORDER BY seq DESC LIMIT ?",
                        (match_id, since, limit),
                    ).fetchall()
                    rows = list(reversed(rows))
                db.close()
            if not exists:
                raise APIError(404, "Match not found.")
            self.send_json(200, {"balls": [ball_payload(row) for row in rows]})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/leaderboard", path)
        if match:
            match_id = unquote(match.group(1))
            with DB_LOCK:
                db = connect_db()
                exists = db.execute("SELECT 1 FROM matches WHERE id=?", (match_id,)).fetchone()
                rows = db.execute(
                    "SELECT u.id, u.name, COALESCE(SUM(p.points), 0) AS points, COUNT(p.id) AS predictions "
                    "FROM users u LEFT JOIN predictions p ON p.user_id=u.id AND p.match_id=? "
                    "GROUP BY u.id ORDER BY points DESC, predictions DESC, u.name LIMIT 20",
                    (match_id,),
                ).fetchall()
                db.close()
            if not exists:
                raise APIError(404, "Match not found.")
            self.send_json(200, {"leaderboard": [dict(row) for row in rows]})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/chat", path)
        if match:
            match_id = unquote(match.group(1))
            with DB_LOCK:
                db = connect_db()
                exists = db.execute("SELECT 1 FROM matches WHERE id=?", (match_id,)).fetchone()
                rows = db.execute(
                    "SELECT id, name, text, created_at AS createdAt FROM chat WHERE match_id=? ORDER BY id DESC LIMIT 50",
                    (match_id,),
                ).fetchall()
                db.close()
            if not exists:
                raise APIError(404, "Match not found.")
            self.send_json(200, {"messages": [dict(row) for row in reversed(rows)]})
            return
        self.serve_static(path)

    def route_post(self, path, body):
        if path == "/api/auth/signup":
            email = str(body.get("email", "")).strip().lower()
            password = str(body.get("password", ""))
            name = str(body.get("name", "")).strip()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                raise APIError(400, "Enter a valid email address.")
            if len(password) < 8:
                raise APIError(400, "Password must be at least 8 characters.")
            if not name or len(name) > 60:
                raise APIError(400, "Name must be between 1 and 60 characters.")
            role = "fan"
            if ADMIN_EMAIL and email == ADMIN_EMAIL:
                supplied_bootstrap_token = str(body.get("adminBootstrapToken", ""))
                if not ADMIN_BOOTSTRAP_TOKEN:
                    raise APIError(503, "Admin signup is not configured.")
                if not hmac.compare_digest(supplied_bootstrap_token, ADMIN_BOOTSTRAP_TOKEN):
                    raise APIError(403, "A valid admin setup key is required.")
                role = "admin"
            with DB_LOCK:
                db = connect_db()
                try:
                    cursor = db.execute(
                        "INSERT INTO users(email, name, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
                        (email, name, hash_password(password), role, now_iso()),
                    )
                except sqlite3.IntegrityError:
                    db.close()
                    raise APIError(409, "An account with that email already exists.")
                user = {"id": cursor.lastrowid, "email": email, "name": name, "role": role}
                db.commit()
                db.close()
            self.send_json(201, {"token": create_token(user), "user": user})
            return
        if path == "/api/auth/login":
            email = str(body.get("email", "")).strip().lower()
            password = str(body.get("password", ""))
            with DB_LOCK:
                db = connect_db()
                row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
                db.close()
            if not row or not verify_password(password, row["password_hash"]):
                raise APIError(401, "Email or password is incorrect.")
            user = {"id": row["id"], "email": row["email"], "name": row["name"], "role": row["role"]}
            self.send_json(200, {"token": create_token(user), "user": user})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/predictions", path)
        if match:
            user = require_user(self)
            match_id = unquote(match.group(1))
            try:
                innings, over = int(body.get("innings")), int(body.get("over"))
            except (TypeError, ValueError):
                raise APIError(400, "innings and over must be integers.")
            bucket = body.get("bucket")
            if bucket not in BUCKETS or innings < 1 or over < 1:
                raise APIError(400, "Choose a valid innings, over, and runs bucket.")
            with DB_LOCK:
                db = connect_db()
                state = db.execute("SELECT * FROM match_state WHERE match_id=?", (match_id,)).fetchone()
                if not state:
                    db.close()
                    raise APIError(404, "Match not found.")
                active_over = state["legal_balls"] // 6 + (1 if state["legal_balls"] % 6 == 0 else 2)
                if innings != state["innings"] or over != active_over:
                    db.close()
                    raise APIError(409, "Predictions are only open for the upcoming over.")
                started = db.execute(
                    "SELECT 1 FROM balls WHERE match_id=? AND innings=? AND over=? LIMIT 1",
                    (match_id, innings, over),
                ).fetchone()
                if started:
                    db.close()
                    raise APIError(409, "That over has started. Predictions are locked.")
                try:
                    db.execute(
                        "INSERT INTO predictions(match_id, user_id, innings, over, bucket, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (match_id, user["sub"], innings, over, bucket, now_iso()),
                    )
                except sqlite3.IntegrityError:
                    db.close()
                    raise APIError(409, "You have already predicted this over.")
                db.commit()
                db.close()
            self.send_json(201, {"status": "ok", "innings": innings, "over": over, "bucket": bucket})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/chat", path)
        if match:
            user = require_user(self)
            match_id = unquote(match.group(1))
            text = str(body.get("text", "")).strip()
            if not text or len(text) > 280:
                raise APIError(400, "Message must be between 1 and 280 characters.")
            now = time.time()
            with RATE_LOCK:
                recent = [stamp for stamp in CHAT_TIMES.get(user["sub"], []) if now - stamp < 10]
                if len(recent) >= 5:
                    raise APIError(429, "Easy there! You can send 5 messages every 10 seconds.")
                recent.append(now)
                CHAT_TIMES[user["sub"]] = recent
            if re.search(
                r"\b(fuck|shit|bitch|cunt|nigger|faggot|asshole|bastard|motherfucker|"
                r"idiot|moron|stupid|dickhead)\b",
                text, re.IGNORECASE,
            ):
                raise APIError(422, "That message didn’t pass our community guidelines.")
            safe_text = text
            if GEMINI_API_KEY:
                verdict = ai_text(
                    "Classify this fan chat text for abusive, hateful, or threatening content. "
                    "Return exactly SAFE or BLOCK. Text: " + json.dumps(text),
                    "ERROR", 5,
                ).upper()
                if "BLOCK" in verdict:
                    raise APIError(422, "That message didn’t pass our community guidelines.")
                if "SAFE" not in verdict:
                    raise APIError(503, "Chat moderation is temporarily unavailable. Please try again.")
            with DB_LOCK:
                db = connect_db()
                if not db.execute("SELECT 1 FROM matches WHERE id=?", (match_id,)).fetchone():
                    db.close()
                    raise APIError(404, "Match not found.")
                cursor = db.execute(
                    "INSERT INTO chat(match_id, user_id, name, text, created_at) VALUES (?, ?, ?, ?, ?)",
                    (match_id, user["sub"], user["name"], safe_text, now_iso()),
                )
                message = {
                    "id": cursor.lastrowid, "name": user["name"], "text": safe_text,
                    "createdAt": now_iso(), "userId": user["sub"],
                }
                db.commit()
                db.close()
            broadcast(match_id, {"type": "chat", "message": message})
            self.send_json(201, {"message": message})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/ask", path)
        if match:
            match_id = unquote(match.group(1))
            question = str(body.get("question", "")).strip()
            if not question or len(question) > 500:
                raise APIError(400, "Question must be between 1 and 500 characters.")
            answer = self.answer_question(match_id, question)
            self.send_json(200, {"answer": answer})
            return
        match = re.fullmatch(r"/api/matches/([^/]+)/simulate", path)
        if match:
            user = require_user(self)
            if user.get("role") != "admin":
                raise APIError(403, "Admin access is required.")
            ball = create_ball(unquote(match.group(1)), body)
            broadcast(ball["matchId"], ball)
            self.send_json(201, {"ball": ball})
            return
        raise APIError(404, "Endpoint not found.")

    def answer_question(self, match_id, question):
        with DB_LOCK:
            db = connect_db()
            match = db.execute("SELECT * FROM matches WHERE id=?", (match_id,)).fetchone()
            state = db.execute("SELECT * FROM match_state WHERE match_id=?", (match_id,)).fetchone()
            if not match or not state:
                db.close()
                raise APIError(404, "Match not found.")
            rows = db.execute(
                "SELECT batter, SUM(runs) AS runs FROM balls WHERE match_id=? AND innings=? "
                "GROUP BY batter ORDER BY runs DESC, batter LIMIT 3",
                (match_id, state["innings"]),
            ).fetchall()
            recent = db.execute(
                "SELECT batter, bowler, runs, extras, wicket, over, ball FROM balls WHERE match_id=? ORDER BY seq DESC LIMIT 1",
                (match_id,),
            ).fetchone()
            boundaries = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN runs=4 THEN 1 ELSE 0 END), 0) AS fours, "
                "COALESCE(SUM(CASE WHEN runs=6 THEN 1 ELSE 0 END), 0) AS sixes "
                "FROM balls WHERE match_id=? AND innings=?",
                (match_id, state["innings"]),
            ).fetchone()
            db.close()
        score = score_for_match(match_id, state["innings"])
        lowered = question.lower()
        if any(term in lowered for term in ("top scorer", "most runs", "highest scorer", "leading scorer")):
            if not rows:
                return "There isn’t enough score data in this innings to identify a top scorer yet."
            leaders = [row for row in rows if row["runs"] == rows[0]["runs"]]
            names = ", ".join(row["batter"] for row in leaders)
            return "{0} lead{1} the scoring with {2} run{3} in innings {4}.".format(
                names, "s" if len(leaders) == 1 else "", rows[0]["runs"],
                "" if rows[0]["runs"] == 1 else "s", state["innings"],
            )
        if re.search(r"\b(six|sixes|maximum|maximums)\b", lowered):
            return "There have been {0} six{1} in innings {2}.".format(
                boundaries["sixes"], "" if boundaries["sixes"] == 1 else "es", state["innings"]
            )
        if re.search(r"\b(four|fours|boundary|boundaries)\b", lowered):
            return "There have been {0} four{1} in innings {2}.".format(
                boundaries["fours"], "" if boundaries["fours"] == 1 else "s", state["innings"]
            )
        if any(term in lowered for term in ("score", "runs", "wickets", "overs", "run rate")):
            return "Innings {0}: {1}/{2} after {3} overs (run rate {4}).".format(
                score["innings"], score["runs"], score["wickets"], score["overs"], score["runRate"]
            )
        if any(term in lowered for term in ("last ball", "last delivery", "just happened")):
            if not recent:
                return "No deliveries have been recorded yet."
            result = "wicket" if recent["wicket"] else "{0} run{1}".format(
                recent["runs"] + recent["extras"], "" if recent["runs"] + recent["extras"] == 1 else "s"
            )
            return "The last recorded delivery was {0} by {1}: {2}.".format(
                recent["batter"], recent["bowler"], result
            )
        if any(term in lowered for term in ("venue", "where", "stadium", "ground")):
            return "This match is being played at {0}.".format(match["venue"])
        return "I can’t answer that from the available match data yet."

    def websocket(self, query):
        match_id = query.get("matchId", ["demo"])[0]
        try:
            since = max(0, int(query.get("since", ["0"])[0]))
        except ValueError:
            self.send_error(400, "Invalid sequence number")
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "Missing WebSocket key")
            return
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        client = SocketClient(self.connection)
        with HUB_LOCK:
            with DB_LOCK:
                db = connect_db()
                rows = db.execute(
                    "SELECT * FROM balls WHERE match_id=? AND seq>? ORDER BY seq", (match_id, since)
                ).fetchall()
                exists = db.execute("SELECT 1 FROM matches WHERE id=?", (match_id,)).fetchone()
                db.close()
            if not exists:
                client.send({"type": "error", "message": "Match not found."})
                client.closed = True
            else:
                HUB.setdefault(match_id, []).append(client)
                for row in rows:
                    client.send(ball_payload(row))
        if client.closed:
            return
        try:
            while not client.closed:
                header = self.rfile.read(2)
                if len(header) < 2:
                    break
                opcode = header[0] & 0x0F
                length = header[1] & 0x7F
                if length == 126:
                    ext = self.rfile.read(2)
                    if len(ext) < 2:
                        break
                    length = struct.unpack("!H", ext)[0]
                elif length == 127:
                    ext = self.rfile.read(8)
                    if len(ext) < 8:
                        break
                    length = struct.unpack("!Q", ext)[0]
                mask = b""
                if header[1] & 0x80:
                    mask = self.rfile.read(4)
                data = self.rfile.read(length) if length < 1024 * 1024 else b""
                if opcode == 8:
                    break
                if opcode == 9:
                    client.send({"type": "pong"})
        except (OSError, ValueError):
            pass
        finally:
            client.closed = True
            with HUB_LOCK:
                if match_id in HUB:
                    HUB[match_id] = [item for item in HUB[match_id] if item is not client and not item.closed]

    def serve_static(self, path):
        relative = "index.html" if path in ("", "/") else unquote(path.lstrip("/"))
        target = (PUBLIC / relative).resolve()
        try:
            target.relative_to(PUBLIC.resolve())
        except ValueError:
            raise APIError(404, "Not found.")
        if not target.is_file():
            raise APIError(404, "Not found.")
        raw = target.read_bytes()
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") or content_type == "application/javascript" else ""))
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)


def main():
    initialize_db()
    threading.Thread(target=simulator, name="demo-simulator", daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print("Krikbuzz Live listening on http://localhost:{0}".format(PORT), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP_SIMULATOR.set()
        server.server_close()


if __name__ == "__main__":
    main()
