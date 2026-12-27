#!/usr/bin/env python3
"""Blackjack 'Death Dealer' — Python server (stdlib only).

Authoritative game logic: deck, hands, payouts and balance live here.
The HTML client only renders what the server sends.

Run:  python3 server.py [port]        (default 8000, host 0.0.0.0)
Env:  PORT, GAME_DB (sqlite path), BOT_TOKEN (Telegram bot token; when set,
      Telegram initData is verified and the balance is bound to the real
      Telegram user id).
"""
import hashlib
import hmac
import json
import os
import random
import sqlite3
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = os.environ.get("GAME_DB", str(ROOT / "game.db"))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
START_BALANCE = 1250
MIN_STAKE = 10
BLOOD_MOON_EVERY = 5          # every 5th round is a Blood Moon round
GOLD_CARDS_PER_DECK = 2       # golden (skull) cards shuffled into the deck
REVIVE_AMOUNT = 1000

SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
RANK_VALUE = {"A": 11, "J": 10, "Q": 10, "K": 10}

LOCK = threading.Lock()
ACTIVE_HANDS = {}  # user_id -> session dict (in-memory; balance itself is in SQLite)


# ------------------------------------------------------------------- cards
def build_deck(rng):
    deck = []
    for suit in SUITS:
        for rank in RANKS:
            deck.append({"id": f"{rank}{suit}", "rank": rank, "suit": suit, "gold": False})
    gold = rng.sample(deck, GOLD_CARDS_PER_DECK)
    for card in gold:
        card["gold"] = True
    rng.shuffle(deck)
    return deck


def hand_value(cards):
    """Return (total, soft). Soft means an ace is counted as 11."""
    total = 0
    aces = 0
    for card in cards:
        rank = card["rank"]
        if rank == "A":
            aces += 1
            total += 11
        elif rank in RANK_VALUE:
            total += RANK_VALUE[rank]
        else:
            total += int(rank)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total, aces > 0


def is_blackjack(cards):
    return len(cards) == 2 and hand_value(cards)[0] == 21


def streak_multiplier(streak_before):
    if streak_before >= 5:
        return 1.5
    if streak_before >= 3:
        return 1.25
    return 1.0


def settle(player, dealer, stake, blood_moon, streak_before):
    """Pure payout calculation. Returns outcome/profit/breakdown."""
    p_val, _ = hand_value(player)
    d_val, _ = hand_value(dealer)
    p_bj, d_bj = is_blackjack(player), is_blackjack(dealer)
    breakdown = []

    if p_bj and d_bj:
        outcome, returning = "push", stake
        breakdown.append("Оба с блэкджеком — ставка возвращена")
    elif p_bj:
        outcome = "player_blackjack"
        mult = 3.0 if blood_moon else 1.5
        returning = stake + round(stake * mult)
        breakdown.append(f"{'🌕 Кровавая луна' if blood_moon else 'Блэкджек'}: прибыль ×{mult:g} = +{round(stake * mult):,}")
    elif d_bj:
        outcome, returning = "dealer_blackjack", 0
        breakdown.append("У дилера блэкджек")
    elif p_val > 21:
        outcome, returning = "player_bust", 0
        breakdown.append(f"Перебор ({p_val}) — ставка сгорела")
    elif d_val > 21:
        outcome = "dealer_bust"
        mult = 2.0 if blood_moon else 1.0
        returning = stake + round(stake * mult)
        breakdown.append(f"Дилер перебрал ({d_val}): прибыль ×{mult:g} = +{round(stake * mult):,}")
    elif p_val > d_val:
        outcome = "win"
        mult = 2.0 if blood_moon else 1.0
        returning = stake + round(stake * mult)
        breakdown.append(f"{p_val} против {d_val}: прибыль ×{mult:g} = +{round(stake * mult):,}")
    elif p_val < d_val:
        outcome, returning = "lose", 0
        breakdown.append(f"{p_val} против {d_val} — ставка у Смерти")
    else:
        outcome, returning = "push", stake
        breakdown.append("Ничья — ставка возвращена")

    profit = returning - stake  # before streak/gold bonuses
    streak_mult = streak_multiplier(streak_before)
    gold_bonus = 0
    if outcome in ("win", "dealer_bust", "player_blackjack"):
        if streak_mult > 1.0:
            extra = round(profit * (streak_mult - 1.0))
            profit += extra
            returning += extra
            breakdown.append(f"🔥 Серия побед ×{streak_mult:g}: +{extra:,}")
        if any(c.get("gold") for c in player):
            gold_bonus = round(profit * 0.5)
            returning += gold_bonus
            breakdown.append(f"☠ Золотая карта в руке: +50% = +{gold_bonus:,}")
    return {
        "outcome": outcome,
        "returning": returning,
        "profit": returning - stake,
        "streak_mult": streak_mult,
        "gold_bonus": gold_bonus,
        "breakdown": breakdown,
    }


# ------------------------------------------------------------------- storage
def db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
               user_id TEXT PRIMARY KEY,
               balance INTEGER NOT NULL,
               streak INTEGER NOT NULL DEFAULT 0,
               best_streak INTEGER NOT NULL DEFAULT 0,
               hands_played INTEGER NOT NULL DEFAULT 0,
               wins INTEGER NOT NULL DEFAULT 0)"""
    )
    return conn


def get_user(user_id):
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO users(user_id, balance) VALUES(?,?)", (user_id, START_BALANCE))
            row = conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        return dict(row)


def update_user(user_id, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    with db_conn() as conn:
        conn.execute(f"UPDATE users SET {cols} WHERE user_id=?", (*fields.values(), user_id))
    return get_user(user_id)


def verify_init_data(init_data, token):
    """Verify Telegram WebApp initData HMAC; return user dict or None."""
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        given_hash = parsed.pop("hash", "")
        data_check = "\n".join(f"{k}={parsed[k]}" for k in sorted(parsed))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, given_hash):
            return None
        return json.loads(parsed.get("user", "{}"))
    except Exception:
        return None


def resolve_user_id(payload):
    """Identify the player. With BOT_TOKEN set, Telegram initData is authoritative."""
    init_data = payload.get("initData") or ""
    if BOT_TOKEN:
        if not init_data:
            raise PermissionError("Требуется авторизация через Telegram")
        user = verify_init_data(init_data, BOT_TOKEN)
        if not user or not user.get("id"):
            raise PermissionError("Недействительная подпись Telegram")
        return f"tg_{user['id']}"
    if init_data:  # demo mode: trust id inside initData if present
        try:
            parsed = dict(urllib.parse.parse_qsl(init_data))
            tg_user = json.loads(parsed.get("user", "{}"))
            if tg_user.get("id"):
                return f"tg_{tg_user['id']}"
        except Exception:
            pass
    raw = str(payload.get("userId") or "demo")
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in raw)[:64]
    return safe or "demo"


# ------------------------------------------------------------------- game flow
def public_cards(cards, hidden=False):
    return [dict(c) for c in cards] if not hidden else [dict(cards[0]), {"hidden": True}]


def state_response(user_id):
    user = get_user(user_id)
    sess = ACTIVE_HANDS.get(user_id)
    next_round = user["hands_played"] + 1
    resp = {
        "ok": True,
        "balance": user["balance"],
        "streak": user["streak"],
        "best_streak": user["best_streak"],
        "hands_played": user["hands_played"],
        "wins": user["wins"],
        "next_round": next_round,
        "blood_moon_next": (next_round % BLOOD_MOON_EVERY == 0),
        "rounds_to_moon": BLOOD_MOON_EVERY - (user["hands_played"] % BLOOD_MOON_EVERY),
        "min_stake": MIN_STAKE,
        "phase": "betting",
        "player": [],
        "dealer": [],
        "player_value": None,
        "dealer_value": None,
        "last_result": None,
    }
    if sess:
        finished = sess["phase"] == "finished"
        p_val, p_soft = hand_value(sess["player"])
        d_val, d_soft = hand_value(sess["dealer"])
        resp.update({
            "phase": sess["phase"],
            "player": public_cards(sess["player"]),
            "dealer": public_cards(sess["dealer"], hidden=not finished),
            "player_value": {"total": p_val, "soft": p_soft},
            "dealer_value": ({"total": d_val, "soft": d_soft} if finished
                             else {"total": hand_value(sess["dealer"][:1])[0], "soft": False, "partial": True}),
            "stake": sess["stake"],
            "effective_stake": sess["effective_stake"],
            "blood_moon": sess["blood_moon"],
            "round_number": sess["round_number"],
            "can_double": sess["phase"] == "player_turn" and len(sess["player"]) == 2,
            "last_result": sess.get("last_result"),
        })
    return resp


def finish_hand(user_id, sess):
    user = get_user(user_id)
    res = settle(sess["player"], sess["dealer"], sess["effective_stake"],
                 sess["blood_moon"], user["streak"])
    new_streak = user["streak"] + 1 if res["outcome"] in ("win", "dealer_bust", "player_blackjack") \
        else user["streak"] if res["outcome"] == "push" else 0
    update_user(
        user_id,
        balance=user["balance"] + res["returning"],
        streak=new_streak,
        best_streak=max(user["best_streak"], new_streak),
        hands_played=user["hands_played"] + 1,
        wins=user["wins"] + (1 if new_streak > user["streak"] else 0),
    )
    sess["phase"] = "finished"
    sess["last_result"] = {**res, "title_key": res["outcome"]}
    sess["deck"] = []


def dealer_play(sess):
    while hand_value(sess["dealer"])[0] < 17:  # dealer stands on all 17s
        sess["dealer"].append(sess["deck"].pop())


def do_deal(user_id, stake, blood_moon_opt):
    user = get_user(user_id)
    stake = int(stake)
    if stake < MIN_STAKE:
        raise ValueError(f"Минимальная ставка — {MIN_STAKE}")
    existing = ACTIVE_HANDS.get(user_id)
    if existing and existing["phase"] == "player_turn":
        raise ValueError("Раунд уже идёт — закончите текущую руку")
    round_number = user["hands_played"] + 1
    is_moon_round = (round_number % BLOOD_MOON_EVERY == 0)
    blood_moon = bool(blood_moon_opt and is_moon_round)
    effective = stake * 2 if blood_moon else stake
    if user["balance"] < effective:
        raise ValueError("Не хватает фишек на эту ставку")
    deck = build_deck(random)
    sess = {
        "phase": "player_turn",
        "player": [deck.pop(), deck.pop()],
        "dealer": [deck.pop(), deck.pop()],
        "deck": deck,
        "stake": stake,
        "effective_stake": effective,
        "blood_moon": blood_moon,
        "round_number": round_number,
        "last_result": None,
    }
    # deal order above is P,P,D,D — fine for a fresh shuffled deck
    ACTIVE_HANDS[user_id] = sess
    update_user(user_id, balance=user["balance"] - effective)
    if is_blackjack(sess["player"]) or is_blackjack(sess["dealer"]):
        finish_hand(user_id, sess)
    return state_response(user_id)


def _active_or_raise(user_id):
    sess = ACTIVE_HANDS.get(user_id)
    if not sess or sess["phase"] != "player_turn":
        raise ValueError("Нет активной руки")
    return sess


def do_hit(user_id):
    sess = _active_or_raise(user_id)
    sess["player"].append(sess["deck"].pop())
    total, _ = hand_value(sess["player"])
    if total > 21:
        finish_hand(user_id, sess)
    elif total == 21:
        dealer_play(sess)
        finish_hand(user_id, sess)
    return state_response(user_id)


def do_stand(user_id):
    sess = _active_or_raise(user_id)
    dealer_play(sess)
    finish_hand(user_id, sess)
    return state_response(user_id)


def do_double(user_id):
    sess = _active_or_raise(user_id)
    if len(sess["player"]) != 2:
        raise ValueError("Удвоить можно только на первых двух картах")
    user = get_user(user_id)
    if user["balance"] < sess["effective_stake"]:
        raise ValueError("Не хватает фишек для удвоения")
    update_user(user_id, balance=user["balance"] - sess["effective_stake"])
    sess["effective_stake"] *= 2
    sess["player"].append(sess["deck"].pop())
    if hand_value(sess["player"])[0] <= 21:
        dealer_play(sess)
    finish_hand(user_id, sess)
    return state_response(user_id)


def do_revive(user_id):
    user = get_user(user_id)
    sess = ACTIVE_HANDS.get(user_id)
    if user["balance"] >= MIN_STAKE:
        raise ValueError("Фишки ещё есть — возрождение не нужно")
    if sess and sess["phase"] == "player_turn":
        raise ValueError("Сначала закончите текущий раунд")
    update_user(user_id, balance=user["balance"] + REVIVE_AMOUNT)
    return state_response(user_id)


# ------------------------------------------------------------------- HTTP
MIME = {".html": "text/html; charset=utf-8", ".png": "image/png",
        ".jpg": "image/jpeg", ".css": "text/css", ".js": "text/javascript"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"{self.command} {self.path} — {fmt % args}")

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_file(self, path):
        if not path.is_file():
            return self.send_json({"ok": False, "error": "Файл не найден"}, 404)
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(path.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400" if path.suffix == ".png" else "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/health":
            return self.send_json({"ok": True})
        if parsed.path in ("/", "/index.html"):
            return self.serve_file(ROOT / "index.html")
        if parsed.path.startswith("/art/"):
            target = (ROOT / "art" / Path(parsed.path).name).resolve()
            if ROOT / "art" not in target.parents:
                return self.send_json({"ok": False, "error": "Запрещено"}, 403)
            return self.serve_file(target)
        return self.send_json({"ok": False, "error": "Не найден"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self.send_json({"ok": False, "error": "Некорректный JSON"}, 400)
        action = self.path.rstrip("/")  # /api/deal etc.
        try:
            with LOCK:
                user_id = resolve_user_id(payload)
                if action == "/api/state":
                    return self.send_json(state_response(user_id))
                if action == "/api/deal":
                    return self.send_json(do_deal(user_id, payload.get("stake", MIN_STAKE),
                                                   payload.get("bloodMoon", False)))
                if action == "/api/hit":
                    return self.send_json(do_hit(user_id))
                if action == "/api/stand":
                    return self.send_json(do_stand(user_id))
                if action == "/api/double":
                    return self.send_json(do_double(user_id))
                if action == "/api/revive":
                    return self.send_json(do_revive(user_id))
            return self.send_json({"ok": False, "error": "Неизвестное действие"}, 404)
        except PermissionError as exc:
            return self.send_json({"ok": False, "error": str(exc)}, 401)
        except (ValueError, TypeError) as exc:
            return self.send_json({"ok": False, "error": str(exc)}, 400)


def main():
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"🂡 Blackjack server on http://0.0.0.0:{port}  (db: {DB_PATH})")
    print("Telegram auth:", "BOT_TOKEN set — initData verified" if BOT_TOKEN else "demo mode (any userId accepted)")
    server.serve_forever()


if __name__ == "__main__":
    main()
