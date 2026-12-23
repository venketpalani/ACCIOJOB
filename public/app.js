const API = location.protocol === "file:" ? "http://localhost:8000" : "";
const MATCH_ID = "demo";
const tokenKey = "krikbuzz-token";
const userKey = "krikbuzz-user";
let token = localStorage.getItem(tokenKey) || "";
let user = readStoredUser();
let activeMatch = null;
let lastSeq = 0;
let selectedBucket = "";
let predictionLocked = false;
let socket = null;
let reconnectTimer = null;
let scoreRefreshInFlight = false;
let scoreRefreshQueued = false;
let authMode = "login";
let soundEnabled = false;
const ballCache = new Map();

function readStoredUser() {
  try { return JSON.parse(localStorage.getItem(userKey) || "null"); } catch { return null; }
}

async function request(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (token) headers.Authorization = `Bearer ${token}`;
  let response;
  try {
    response = await fetch(`${API}${path}`, { ...options, headers });
  } catch {
    throw new Error("Can’t reach the match server. Start it with `python app.py`, then reload this page.");
  }
  const contentType = response.headers.get("content-type") || "";
  let data = {};
  if (response.status !== 204) {
    if (!contentType.includes("application/json")) {
      throw new Error("The match server returned a non-JSON response. Open the app at http://localhost:8000 and make sure `python app.py` is running.");
    }
    try {
      data = await response.json();
    } catch {
      throw new Error("The match server returned an invalid response. Please reload and try again.");
    }
  }
  if (!response.ok) throw new Error(data.error || "Something went wrong. Please try again.");
  return data;
}

function toast(message, error = false) {
  const element = document.getElementById("toast");
  element.textContent = message;
  element.classList.toggle("error", error);
  element.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => element.classList.remove("show"), 2800);
}

function safeText(value) {
  return String(value).replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
}

function formatClock(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function setAuthButton() {
  const button = document.getElementById("auth-button");
  button.textContent = user ? (user.name || "F").trim().charAt(0).toUpperCase() : "?";
  button.setAttribute("aria-label", user ? `Signed in as ${user.name}. Click to sign out.` : "Sign in");
  button.title = user ? `Signed in as ${user.name} · click to sign out` : "Sign in";
}

async function loadMatch() {
  try {
    const data = await request("/api/matches");
    activeMatch = data.matches.find(match => match.id === MATCH_ID);
    if (!activeMatch) throw new Error("The live demo match is unavailable.");
    paintScore(activeMatch.score);
    await Promise.all([loadBalls(), loadLeaderboard(), loadChat()]);
    await refreshScore();
    connectSocket();
  } catch (error) {
    document.getElementById("match-status-copy").textContent = error.message;
    document.getElementById("connection-label").textContent = "Offline";
    setTimeout(loadMatch, 4000);
  }
}

function paintScore(score) {
  if (!score) return;
  const teamAScore = score.teamAScore;
  const teamBScore = score.teamBScore;
  document.getElementById("team-a-score").textContent = teamAScore ? `${teamAScore.runs}/${teamAScore.wickets}` : "—";
  document.getElementById("team-a-overs").textContent = teamAScore ? `${teamAScore.overs} overs` : "Yet to bat";
  document.getElementById("team-b-score").textContent = teamBScore ? `${teamBScore.runs}/${teamBScore.wickets}` : "—";
  document.getElementById("team-b-overs").textContent = teamBScore ? `${teamBScore.overs} overs` : "Yet to bat";
  document.getElementById("run-rate").textContent = score.runRate.toFixed(2);
  const battingName = score.battingTeam === "teamA" ? "India" : "Australia";
  document.getElementById("match-status-copy").textContent = `${battingName} ${score.runs}/${score.wickets} · ${score.overs} overs`;
  document.getElementById("overs-fill").style.width = `${Math.min(100, (score.legalBalls / 120) * 100)}%`;
  if (activeMatch) {
    document.getElementById("next-over-label").textContent = activeMatch.nextOver || (Math.floor(score.legalBalls / 6) + 1);
    const battingCode = score.battingTeam === "teamA" ? "IND" : "AUS";
    document.getElementById("feed-summary").innerHTML =
      `<strong>${battingCode} ${score.runs}/${score.wickets}</strong> <span>·</span> ${safeText(score.overs)} overs <span>·</span> RR ${score.runRate.toFixed(2)} <span>·</span> Innings ${score.innings}`;
  }
}

async function loadBalls() {
  const data = await request(`/api/matches/${MATCH_ID}/balls?since=0&limit=30`);
  const feed = document.getElementById("ball-feed");
  feed.innerHTML = "";
  lastSeq = 0;
  data.balls.forEach(ball => addBall(ball, false));
  if (!data.balls.length) feed.innerHTML = `<div class="loading-state"><span class="spinner"></span><span>Waiting for the first ball…</span></div>`;
  feed.scrollTop = feed.scrollHeight;
}

function addBall(ball, scroll = true) {
  if (!ball || !Number.isInteger(Number(ball.seq)) || Number(ball.seq) <= lastSeq) return;
  const feed = document.getElementById("ball-feed");
  if (feed.querySelector(".loading-state")) feed.innerHTML = "";
  if (ball.innings !== addBall.currentInnings && addBall.currentInnings !== undefined) {
    const divider = document.createElement("div");
    divider.className = "inning-break";
    divider.textContent = `INNINGS ${ball.innings} UNDERWAY`;
    feed.appendChild(divider);
  }
  addBall.currentInnings = ball.innings;
  lastSeq = Number(ball.seq);
  ballCache.set(lastSeq, ball);
  while (ballCache.size > 200) ballCache.delete(ballCache.keys().next().value);
  const result = ball.wicket ? "W" : ball.extras ? `${ball.runs + ball.extras}e` : String(ball.runs);
  const resultClass = ball.wicket ? "wicket" : ball.runs >= 4 ? "boundary" : "";
  const item = document.createElement("article");
  item.className = "ball-item newest";
  item.dataset.seq = ball.seq;
  item.innerHTML = `<span class="ball-over">${ball.over}.${ball.ball}</span><div class="ball-copy"><strong>${safeText(ball.commentary || "Delivery complete.")}</strong><p>${safeText(ball.batter)} vs ${safeText(ball.bowler)} · ${ball.wicket ? "Wicket" : `${ball.runs + ball.extras} run${ball.runs + ball.extras === 1 ? "" : "s"}`}</p></div><span class="ball-result ${resultClass}" aria-label="${ball.wicket ? "Wicket" : result}">${result}</span>`;
  feed.appendChild(item);
  const items = feed.querySelectorAll(".ball-item");
  items.forEach((element, index) => element.classList.toggle("newest", index === items.length - 1));
  if (items.length > 30) items[0].remove();
  if (scroll) {
    feed.scrollTop = feed.scrollHeight;
    refreshScore();
    loadLeaderboard();
  }
}

async function refreshScore() {
  if (scoreRefreshInFlight) {
    scoreRefreshQueued = true;
    return;
  }
  scoreRefreshInFlight = true;
  try {
    do {
      scoreRefreshQueued = false;
      const requestedSeq = lastSeq;
      const data = await request("/api/matches");
      const updatedMatch = data.matches.find(match => match.id === MATCH_ID);
      if (updatedMatch && requestedSeq === lastSeq) {
        const previousOver = activeMatch && activeMatch.nextOver;
        activeMatch = updatedMatch;
        paintScore(activeMatch.score);
        if (previousOver && activeMatch.nextOver !== previousOver) {
          predictionLocked = false;
          selectedBucket = "";
          document.querySelectorAll(".bucket-button").forEach(button => button.classList.remove("selected"));
          document.getElementById("prediction-note").textContent = "10 points exact · 3 points one range away";
          document.getElementById("prediction-note").className = "form-note";
          document.getElementById("predict-submit").disabled = false;
        }
      } else if (requestedSeq !== lastSeq) {
        scoreRefreshQueued = true;
      }
    } while (scoreRefreshQueued);
  } catch (error) {
    console.warn("Could not refresh the scoreboard; the live ball feed is still connected.", error);
  } finally {
    scoreRefreshInFlight = false;
    if (scoreRefreshQueued) {
      refreshScore();
    }
  }
}

function connectSocket() {
  clearTimeout(reconnectTimer);
  if (socket) socket.close();
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  const host = location.protocol === "file:" ? "localhost:8000" : location.host;
  socket = new WebSocket(`${scheme}//${host}/ws?matchId=${encodeURIComponent(MATCH_ID)}&since=${lastSeq}`);
  socket.addEventListener("open", () => { document.getElementById("connection-label").textContent = "Ball-by-ball live"; });
  socket.addEventListener("message", event => {
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    if (message.type === "ball") {
      addBall(message);
      if (soundEnabled) playTick();
    } else if (message.type === "commentary") {
      const element = document.querySelector(`.ball-item[data-seq="${message.seq}"] .ball-copy strong`);
      if (element) element.textContent = message.commentary;
      if (ballCache.has(Number(message.seq))) ballCache.get(Number(message.seq)).commentary = message.commentary;
    } else if (message.type === "chat") {
      addChatMessage(message.message);
    } else if (message.type === "error") {
      toast(message.message, true);
    }
  });
  socket.addEventListener("close", () => {
    document.getElementById("connection-label").textContent = "Reconnecting";
    reconnectTimer = setTimeout(connectSocket, 1600);
  });
  socket.addEventListener("error", () => socket.close());
}

function playTick() {
  try {
    const context = new (window.AudioContext || window.webkitAudioContext)();
    const oscillator = context.createOscillator();
    const gain = context.createGain();
    oscillator.frequency.value = 690;
    gain.gain.setValueAtTime(.035, context.currentTime);
    gain.gain.exponentialRampToValueAtTime(.001, context.currentTime + .07);
    oscillator.connect(gain); gain.connect(context.destination);
    oscillator.start(); oscillator.stop(context.currentTime + .07);
    oscillator.onended = () => context.close();
  } catch { /* Audio is optional. */ }
}

async function loadLeaderboard() {
  try {
    const { leaderboard } = await request(`/api/matches/${MATCH_ID}/leaderboard`);
    const list = document.getElementById("leaderboard-list");
    if (!leaderboard.length) {
      list.innerHTML = `<div class="empty-inline">Make a prediction to get on the board.</div>`;
      return;
    }
    list.innerHTML = leaderboard.slice(0, 5).map((entry, index) =>
      `<div class="leader-row"><span class="leader-rank">${String(index + 1).padStart(2, "0")}</span><span class="leader-name">${safeText(entry.name)}</span><strong class="leader-points">${entry.points} pts</strong></div>`
    ).join("");
  } catch { document.getElementById("leaderboard-list").innerHTML = `<div class="empty-inline">Rankings are temporarily unavailable.</div>`; }
}

async function loadChat() {
  const { messages } = await request(`/api/matches/${MATCH_ID}/chat`);
  const container = document.getElementById("chat-messages");
  container.innerHTML = "";
  messages.forEach(addChatMessage);
  if (!messages.length) container.innerHTML = `<div class="empty-inline">The stands are warming up. Say hello 👋</div>`;
  container.scrollTop = container.scrollHeight;
}

function addChatMessage(message) {
  const container = document.getElementById("chat-messages");
  if (container.querySelector(".empty-inline")) container.innerHTML = "";
  if (message.id && container.querySelector(`[data-chat-id="${message.id}"]`)) return;
  const item = document.createElement("article");
  item.className = "chat-message";
  if (message.id) item.dataset.chatId = message.id;
  item.innerHTML = `<div class="chat-message-head"><strong>${safeText(message.name || "Fan")}</strong><time>${safeText(formatClock(message.createdAt))}</time></div><p>${safeText(message.text)}</p>`;
  container.appendChild(item);
  while (container.children.length > 50) container.firstElementChild.remove();
  container.scrollTop = container.scrollHeight;
}

function openAuth(mode = "login") {
  if (user) {
    if (confirm("Sign out of Krikbuzz Live?")) {
      token = ""; user = null;
      localStorage.removeItem(tokenKey); localStorage.removeItem(userKey);
      setAuthButton(); toast("You’re signed out.");
    }
    return;
  }
  setAuthMode(mode);
  document.getElementById("auth-modal").hidden = false;
  document.getElementById("auth-error").textContent = "";
  setTimeout(() => document.querySelector('#auth-form input[name="email"]').focus(), 0);
}

function setAuthMode(mode) {
  authMode = mode;
  document.querySelectorAll(".auth-tab").forEach(tab => tab.classList.toggle("active", tab.dataset.mode === mode));
  const nameField = document.getElementById("name-field");
  nameField.hidden = mode !== "signup";
  nameField.querySelector("input").required = mode === "signup";
  document.getElementById("admin-bootstrap-field").hidden = mode !== "signup";
  document.querySelector('#auth-form input[name="password"]').autocomplete = mode === "signup" ? "new-password" : "current-password";
  document.getElementById("auth-title").textContent = mode === "signup" ? "Find your place in the stands." : "Welcome back to the match.";
  document.querySelector(".auth-submit").innerHTML = mode === "signup" ? "Create account <span>→</span>" : "Let’s go <span>→</span>";
}

document.getElementById("auth-button").addEventListener("click", () => openAuth());
document.getElementById("auth-close").addEventListener("click", () => document.getElementById("auth-modal").hidden = true);
document.getElementById("auth-modal").addEventListener("click", event => {
  if (event.target.id === "auth-modal") event.currentTarget.hidden = true;
});
document.querySelectorAll(".auth-tab").forEach(tab => tab.addEventListener("click", () => setAuthMode(tab.dataset.mode)));
document.getElementById("auth-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const payload = { email: form.get("email"), password: form.get("password") };
  if (authMode === "signup") {
    payload.name = form.get("name");
    payload.adminBootstrapToken = form.get("adminBootstrapToken");
  }
  const error = document.getElementById("auth-error");
  error.textContent = "";
  try {
    const data = await request(`/api/auth/${authMode === "signup" ? "signup" : "login"}`, { method: "POST", body: JSON.stringify(payload) });
    token = data.token; user = data.user;
    localStorage.setItem(tokenKey, token); localStorage.setItem(userKey, JSON.stringify(user));
    setAuthButton();
    document.getElementById("auth-modal").hidden = true;
    toast(`You’re in, ${user.name.split(" ")[0]}!`);
  } catch (reason) { error.textContent = reason.message; }
});

document.querySelectorAll(".bucket-button").forEach(button => button.addEventListener("click", () => {
  if (predictionLocked) return;
  selectedBucket = button.dataset.bucket;
  document.querySelectorAll(".bucket-button").forEach(item => item.classList.toggle("selected", item === button));
  document.getElementById("prediction-note").textContent = `${selectedBucket} runs selected · lock it in before the over starts.`;
}));
document.getElementById("predict-submit").addEventListener("click", async () => {
  if (!user) return openAuth("signup");
  if (!selectedBucket) return toast("Pick a runs range first.", true);
  const score = activeMatch && activeMatch.score;
  const payload = {
    innings: score ? score.innings : 1,
    over: activeMatch ? activeMatch.nextOver : 1,
    bucket: selectedBucket,
  };
  try {
    await request(`/api/matches/${MATCH_ID}/predictions`, { method: "POST", body: JSON.stringify(payload) });
    predictionLocked = true;
    document.getElementById("predict-submit").disabled = true;
    document.getElementById("prediction-note").textContent = `Locked in: ${selectedBucket} runs. Good luck!`;
    document.getElementById("prediction-note").className = "form-note success";
    toast("Prediction locked in. Good luck!");
    loadLeaderboard();
  } catch (error) {
    document.getElementById("prediction-note").textContent = error.message;
    document.getElementById("prediction-note").className = "form-note error";
  }
});

document.getElementById("chat-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!user) return openAuth("signup");
  const input = document.getElementById("chat-input");
  const text = input.value.trim();
  if (!text) return;
  try {
    const { message } = await request(`/api/matches/${MATCH_ID}/chat`, { method: "POST", body: JSON.stringify({ text }) });
    addChatMessage(message);
    input.value = "";
  } catch (error) { toast(error.message, true); }
});

async function ask(question) {
  const answer = document.getElementById("ask-answer");
  answer.hidden = false; answer.className = "ask-answer loading"; answer.textContent = "Checking the match data…";
  try {
    const data = await request(`/api/matches/${MATCH_ID}/ask`, { method: "POST", body: JSON.stringify({ question }) });
    answer.className = "ask-answer"; answer.textContent = data.answer;
  } catch (error) { answer.className = "ask-answer"; answer.textContent = error.message; }
}
document.getElementById("ask-form").addEventListener("submit", event => {
  event.preventDefault();
  const input = document.getElementById("ask-input");
  const question = input.value.trim();
  if (!question) return;
  ask(question); input.value = "";
});
document.querySelectorAll(".suggestion-chip").forEach(button => button.addEventListener("click", () => ask(button.textContent)));
document.getElementById("leaderboard-refresh").addEventListener("click", loadLeaderboard);
document.getElementById("jump-live").addEventListener("click", () => {
  const feed = document.getElementById("ball-feed");
  feed.scrollTo({ top: feed.scrollHeight, behavior: "smooth" });
});
document.getElementById("share-button").addEventListener("click", async () => {
  try {
    if (navigator.share) await navigator.share({ title: "Krikbuzz Live", text: "Follow every ball live.", url: location.href });
    else { await navigator.clipboard.writeText(location.href); toast("Match link copied."); }
  } catch (error) { if (error.name !== "AbortError") toast("Couldn’t share the match link.", true); }
});
document.getElementById("sound-toggle").addEventListener("click", event => {
  soundEnabled = !soundEnabled;
  event.currentTarget.style.color = soundEnabled ? "var(--lime)" : "";
  event.currentTarget.setAttribute("aria-label", soundEnabled ? "Mute ball alerts" : "Enable ball alerts");
  toast(soundEnabled ? "Ball alerts are on." : "Ball alerts are off.");
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") document.getElementById("auth-modal").hidden = true;
});
setAuthButton();
loadMatch();
