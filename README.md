<<<<<<< HEAD
# Krikbuzz Live

A mobile-first live cricket match centre with an always-on demo feed, replayable WebSocket delivery stream, predictions, chat, leaderboard and match Q&A.

## Run locally

Requires Python 3.9+ and no third-party packages.

```powershell
python app.py
```

Open [http://localhost:8000](http://localhost:8000). The `demo` match starts simulating a delivery every 2.5 seconds and persists match activity in `data/krikbuzz.sqlite3`.

## Configuration

| Variable | Purpose |
| --- | --- |
| `PORT` | HTTP port (default `8000`) |
| `TOKEN_SECRET` | At least 32 bytes; signs login tokens. If omitted, a random per-run secret is generated and tokens expire on restart |
| `ADMIN_EMAIL` | The one email address permitted to bootstrap the `admin` role |
| `ADMIN_BOOTSTRAP_TOKEN` | Separate secret required with `ADMIN_EMAIL` during admin signup; use a unique value of at least 32 bytes |
| `GEMINI_API_KEY` | Optional Gemini API key for asynchronous ball commentary and chat moderation |
| `GEMINI_MODEL` | Gemini model name (default `gemini-2.0-flash`) |

Without a Gemini key, the app uses ball-fact-only commentary and a conservative built-in chat profanity filter. Match Q&A is answered from database-backed handlers; unsupported questions are declined rather than passed to a free-form model, so statistical answers cannot be invented by model output.

## API

- `GET /api/health`
- `POST /api/auth/signup` (`email`, `password`, `name`, optional `adminBootstrapToken`) / `POST /api/auth/login` (`email`, `password`)
- `GET /api/matches`
- `GET /api/matches/:id/balls?since=<seq>&limit=<1-500>` (optional `limit` returns the latest balls in sequence order)
- `GET /api/matches/:id/leaderboard`
- `GET /api/matches/:id/chat`
- `POST /api/matches/:id/predictions` (`innings`, `over`, `bucket`)
- `POST /api/matches/:id/chat` (`text`)
- `POST /api/matches/:id/ask` (`question`)
- `POST /api/matches/:id/simulate` (admin only)
- WebSocket `/ws?matchId=demo&since=<seq>`

All authenticated endpoints accept `Authorization: Bearer <token>`. Roles are checked against the current user record on each request. Each ball has a monotonically increasing sequence number. A WebSocket connection is registered and its replay is sent under the same hub lock as live broadcasts, so new deliveries follow missed deliveries in order.

Run the focused contract and regression tests with:

```powershell
python -m unittest discover -s tests -v
```

## Production notes

The included implementation is intentionally self-contained for a runnable demo. Admin signup requires both the configured email and a separate bootstrap token. Keep both secrets private and never deploy with an omitted `TOKEN_SECRET`.

Reconnects send `since=<last-sequence>` and replay stored balls in sequence before the connection receives new live balls. This provides durable replay on a single app process. The in-memory WebSocket hub and one-request-thread-per-connection server are the first fan-scale limits; at 100,000 concurrent fans, move fanout to a managed WebSocket/pub-sub tier (for example Redis or a hosted realtime service) with horizontally scaled async gateways, shared rate limits, a production database, TLS, and a durable job queue for AI requests. Load-test fanout and replay on the intended deployment; this local demo does not claim 100,000-fan capacity.
=======
# ACCIOJOB
>>>>>>> ee7ce82bf79886fc5cd1afa678250d10970ce924
