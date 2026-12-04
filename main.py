import os, sqlite3, secrets, hashlib, hmac, json, time, random
from datetime import datetime, timezone
from typing import Optional, List
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

APP_SECRET = os.getenv("APP_SECRET", "")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
AGGREGATOR_CALLBACK_SECRET = os.getenv("AGGREGATOR_CALLBACK_SECRET", "")
AGGREGATOR_API_KEY = os.getenv("AGGREGATOR_API_KEY", "")
DB_PATH = os.getenv("DATABASE_PATH", "royal_club.db")
STARTING_CREDITS = 10000
SESSION_SECONDS = 60 * 60 * 24 * 7

if len(APP_SECRET) < 32:
    raise RuntimeError("Configure APP_SECRET com pelo menos 32 caracteres.")
if not ADMIN_USERNAME or len(ADMIN_PASSWORD) < 12:
    raise RuntimeError("Configure ADMIN_USERNAME e ADMIN_PASSWORD (mínimo 12 caracteres).")

app = FastAPI(title="Royal Club API", version="1.0.0")
app.mount("/static", StaticFiles(directory="static"), name="static")

def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def now():
    return datetime.now(timezone.utc).isoformat()

def hash_password(password: str, salt: Optional[str] = None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 310000)
    return salt + "$" + digest.hex()

def verify_password(password, stored):
    try:
        salt, digest = stored.split("$", 1)
        return hmac.compare_digest(hash_password(password, salt).split("$", 1)[1], digest)
    except Exception:
        return False

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
          password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'player',
          credits INTEGER NOT NULL DEFAULT 10000, created_at TEXT NOT NULL,
          active INTEGER NOT NULL DEFAULT 1, last_daily TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions(
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ledger(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
          amount INTEGER NOT NULL, balance_after INTEGER NOT NULL, reason TEXT NOT NULL,
          actor_id INTEGER, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS games(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
          game TEXT NOT NULL, stake INTEGER NOT NULL, payout INTEGER NOT NULL,
          result TEXT NOT NULL, created_at TEXT NOT NULL
        );
        """)

        # Migração segura de bancos criados por versões anteriores do Royal Club.
        columns = {row["name"] for row in c.execute("PRAGMA table_info(users)").fetchall()}
        migrations = {
            "password_hash": "TEXT NOT NULL DEFAULT ''",
            "role": "TEXT NOT NULL DEFAULT 'player'",
            "credits": "INTEGER NOT NULL DEFAULT 10000",
            "created_at": "TEXT NOT NULL DEFAULT ''",
            "active": "INTEGER NOT NULL DEFAULT 1",
            "last_daily": "TEXT"
        }
        for name, definition in migrations.items():
            if name not in columns:
                c.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")

        # Migra também a tabela de lançamentos de versões antigas sem apagar histórico.
        ledger_columns = {row["name"] for row in c.execute("PRAGMA table_info(ledger)").fetchall()}
        ledger_migrations = {
            "amount": "INTEGER NOT NULL DEFAULT 0",
            "balance_after": "INTEGER",
            "reason": "TEXT NOT NULL DEFAULT 'Registro legado'",
            "actor_id": "INTEGER",
            "created_at": "TEXT NOT NULL DEFAULT ''"
        }
        for name, definition in ledger_migrations.items():
            if name not in ledger_columns:
                c.execute(f"ALTER TABLE ledger ADD COLUMN {name} {definition}")

        # Aproveita apenas hashes no formato PBKDF2 usado por esta aplicação.
        columns = {row["name"] for row in c.execute("PRAGMA table_info(users)").fetchall()}
        if "password" in columns:
            c.execute("""UPDATE users SET password_hash=password
                         WHERE (password_hash IS NULL OR password_hash='')
                         AND password GLOB '[0-9a-fA-F]*$*'""")

        admin = c.execute("SELECT id FROM users WHERE username=?", (ADMIN_USERNAME,)).fetchone()
        if not admin:
            c.execute("INSERT INTO users(username,password_hash,role,credits,created_at) VALUES(?,?,?,?,?)",
                      (ADMIN_USERNAME, hash_password(ADMIN_PASSWORD), "admin", 0, now()))
        else:
            # As credenciais administrativas do painel são sempre as definidas no Render.
            c.execute("UPDATE users SET password_hash=?, role='admin', active=1 WHERE id=?",
                      (hash_password(ADMIN_PASSWORD), admin["id"]))

init_db()

# Aviator social: rodadas globais sincronizadas, apenas com créditos fictícios.
AVIATOR_ROUND_SECONDS = 14
AVIATOR_WAIT_SECONDS = 3
AVIATOR_GROWTH = 0.16

def aviator_crash_point(round_id: int) -> float:
    digest = hmac.new(APP_SECRET.encode(), ("royal-aviator:" + str(round_id)).encode(), hashlib.sha256).digest()
    u = int.from_bytes(digest[:8], "big") / (2**64)
    return round(1.05 + (u*u)*3.95, 2)

def aviator_clock():
    stamp = time.time()
    round_id = int(stamp // AVIATOR_ROUND_SECONDS)
    offset = stamp - round_id * AVIATOR_ROUND_SECONDS
    crash_point = aviator_crash_point(round_id)
    flight_seconds = min(23.0, max(0.05, __import__("math").log(crash_point) / AVIATOR_GROWTH))
    crash_at = AVIATOR_WAIT_SECONDS + flight_seconds
    if offset < AVIATOR_WAIT_SECONDS:
        phase, multiplier = "waiting", 1.0
    elif offset < crash_at:
        phase = "running"
        multiplier = min(crash_point, __import__("math").exp((offset-AVIATOR_WAIT_SECONDS)*AVIATOR_GROWTH))
    else:
        phase, multiplier = "crashed", crash_point
    return {"round_id":round_id, "phase":phase, "multiplier":round(multiplier,2),
            "crash_point":crash_point, "starts_at":round(round_id*AVIATOR_ROUND_SECONDS+AVIATOR_WAIT_SECONDS,3),
            "server_time":stamp}

with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS aviator_bets(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        stake INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        cashout REAL,
        payout INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        UNIQUE(round_id,user_id)
    )""")

    # Compatibilidade com tabelas Aviator criadas por versões anteriores.
    aviator_columns = {row["name"] for row in c.execute("PRAGMA table_info(aviator_bets)").fetchall()}
    aviator_migrations = {
        "round_id": "INTEGER NOT NULL DEFAULT 0",
        "user_id": "INTEGER NOT NULL DEFAULT 0",
        "stake": "INTEGER NOT NULL DEFAULT 0",
        "status": "TEXT NOT NULL DEFAULT 'pending'",
        "cashout": "REAL",
        "auto_cashout": "REAL",
        "payout": "INTEGER NOT NULL DEFAULT 0",
        "created": "TEXT NOT NULL DEFAULT ''",
        "created_at": "TEXT NOT NULL DEFAULT ''"
    }
    for name, definition in aviator_migrations.items():
        if name not in aviator_columns:
            c.execute(f"ALTER TABLE aviator_bets ADD COLUMN {name} {definition}")

class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=24, pattern=r"^[a-zA-Z0-9_]+$")
    password: str = Field(min_length=8, max_length=128)

class PlayRequest(BaseModel):
    game: str = ""
    stake: int = Field(ge=1, le=10000)
    choice: Optional[str] = None
    picks: Optional[List[int]] = None

class AdminCredit(BaseModel):
    user_id: int
    amount: int = Field(ge=-1000000, le=1000000)
    reason: str = Field(min_length=3, max_length=120)

def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def current_user(request: Request):
    token = request.cookies.get("rc_session")
    if not token:
        raise HTTPException(401, "Faça login.")
    with db() as c:
        row = c.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                           WHERE s.token_hash=? AND s.expires_at>?""",
                        (token_hash(token), int(time.time()))).fetchone()
    if not row or not row["active"]:
        raise HTTPException(401, "Sessão inválida ou conta bloqueada.")
    return dict(row)

def admin_user(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "Acesso exclusivo do administrador.")
    return user

def change_balance(c, user_id, amount, reason, actor_id=None):
    row = c.execute("SELECT credits FROM users WHERE id=? AND active=1", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Jogador não encontrado ou bloqueado.")
    new_balance = row["credits"] + amount
    if new_balance < 0:
        raise HTTPException(400, "Créditos insuficientes.")
    c.execute("UPDATE users SET credits=? WHERE id=?", (new_balance, user_id))
    c.execute("INSERT INTO ledger(user_id,amount,balance_after,reason,actor_id,created_at) VALUES(?,?,?,?,?,?)",
              (user_id, amount, new_balance, reason, actor_id, now()))
    return new_balance

@app.post("/api/aggregator/wallet")
async def aggregator_wallet_callback(request: Request):
    # Integração em modo demonstração: autentica callbacks, mas nunca movimenta saldo.
    raw_body = await request.body()
    signature = request.headers.get("X-SIGNATURE", "")
    if not AGGREGATOR_CALLBACK_SECRET or len(signature) != 64 or any(ch not in "0123456789abcdef" for ch in signature):
        raise HTTPException(401, "Assinatura inválida.")
    expected = hmac.new(AGGREGATOR_CALLBACK_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(401, "Assinatura inválida.")
    # Pagamentos e rodadas reais permanecem desativados até revisão e autorização.
    raise HTTPException(403, "Carteira em modo demonstração; transações financeiras desativadas.")

@app.get("/")
def home():
    return FileResponse("static/lobby.html")

@app.get("/api/health")
def health():
    return {"ok": True, "product": "Royal Club", "mode": "social-fictional-credits"}

@app.post("/api/register")
def register(data: Credentials, response: Response):
    with db() as c:
        if c.execute("SELECT id FROM users WHERE username=?", (data.username,)).fetchone():
            raise HTTPException(409, "Esse usuário já existe.")
        cur = c.execute("INSERT INTO users(username,password_hash,credits,created_at) VALUES(?,?,?,?)",
                        (data.username, hash_password(data.password), STARTING_CREDITS, now()))
        uid = cur.lastrowid
        c.execute("INSERT INTO ledger(user_id,amount,balance_after,reason,created_at) VALUES(?,?,?,?,?)",
                  (uid, STARTING_CREDITS, STARTING_CREDITS, "Créditos iniciais fictícios", now()))
    return login_user(uid, response)

def login_user(uid, response):
    token = secrets.token_urlsafe(40)
    with db() as c:
        c.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
                  (token_hash(token), uid, int(time.time()) + SESSION_SECONDS))
    response.set_cookie("rc_session", token, httponly=True, secure=os.getenv("COOKIE_SECURE","0") == "1",
                        samesite="lax", max_age=SESSION_SECONDS, path="/")
    return {"ok": True}

@app.post("/api/login")
def login(data: Credentials, response: Response):
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (data.username,)).fetchone()
    if not row or not verify_password(data.password, row["password_hash"]) or not row["active"]:
        raise HTTPException(401, "Usuário ou senha inválidos.")
    return login_user(row["id"], response)

@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get("rc_session")
    if token:
        with db() as c:
            c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
    response.delete_cookie("rc_session", path="/")
    return {"ok": True}

@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"user": {k:user[k] for k in ("id","username","role","credits","created_at")}}

@app.post("/api/daily")
def daily(user=Depends(current_user)):
    with db() as c:
        row = c.execute("SELECT last_daily FROM users WHERE id=?", (user["id"],)).fetchone()
        today = datetime.now(timezone.utc).date().isoformat()
        if row["last_daily"] == today:
            raise HTTPException(400, "Seu bônus diário já foi resgatado.")
        balance = change_balance(c, user["id"], 500, "Bônus diário fictício")
        c.execute("UPDATE users SET last_daily=? WHERE id=?", (today, user["id"]))
    return {"ok":True, "credits":balance, "bonus":500}

@app.post("/api/play")
def play(data: PlayRequest, user=Depends(current_user)):
    game = (data.game or "").lower()
    if game not in ("slots","tiger","roulette","dice","blackjack","coinflip","keno","mines","plinko","wheel","hilo","baccarat","limbo"):
        raise HTTPException(400, "Jogo inválido.")
    if data.stake > user["credits"]:
        raise HTTPException(400, "Créditos insuficientes.")
    if game == "slots":
        symbols = [random.choice(["🍒","🍋","🔔","⭐","💎"]) for _ in range(5)]
        multiplier = 0
        for start in range(3):
            trio = symbols[start:start+3]
            if len(set(trio)) == 1:
                multiplier = max(multiplier, 5 if trio[0] == "💎" else 3)
        result = {"symbols":symbols, "multiplier":multiplier, "message":"Trinca!" if multiplier else "Resultado"}
    elif game == "tiger":
        # Slot original Tigre Dourado: pagamento calculado no servidor.
        symbols = [random.choice(["🐯","👑","💎","🧧","🔥","🥇"]) for _ in range(5)]
        counts = {symbol:symbols.count(symbol) for symbol in set(symbols)}
        best = max(counts.values())
        multiplier = {3:2,4:8,5:25}.get(best,0)
        result = {"symbols":symbols,"matches":best,"multiplier":multiplier,
                  "message":"Grande combinação!" if multiplier>=8 else ("Combinação premiada" if multiplier else "Tente novamente")}
    elif game == "roulette":
        number = random.randint(0,36)
        color = "green" if number == 0 else ("red" if number in {1,3,5,7,9,12,14,16,18,19,21,23,25,27,30,32,34,36} else "black")
        choice = (data.choice or "red").lower()
        if choice not in ("red","black","green"):
            raise HTTPException(400, "Escolha red, black ou green.")
        multiplier = 36 if choice == "green" and color == "green" else (2 if choice == color and color != "green" else 0)
        result = {"number":number,"color":color,"choice":choice,"multiplier":multiplier}
    elif game == "dice":
        roll = random.randint(1,6)
        choice = (data.choice or "high").lower()
        if choice not in ("high","low"):
            raise HTTPException(400, "Escolha high ou low.")
        won = (roll >= 4 and choice == "high") or (roll <= 3 and choice == "low")
        multiplier = 2 if won else 0
        result = {"roll":roll,"choice":choice,"multiplier":multiplier}
    elif game == "blackjack":
        player = random.randint(15, 21); dealer = random.randint(15, 21)
        multiplier = 2 if player > dealer else (1 if player == dealer else 0)
        result = {"player":player,"dealer":dealer,"multiplier":multiplier,
                  "message":"Vitória" if multiplier == 2 else ("Empate" if multiplier == 1 else "Dealer venceu")}
    elif game == "coinflip":
        side = random.choice(["cara","coroa"]); choice=(data.choice or "cara").lower()
        if choice not in ("cara","coroa"): raise HTTPException(400,"Escolha cara ou coroa.")
        multiplier=2 if side==choice else 0; result={"side":side,"choice":choice,"multiplier":multiplier}
    elif game == "keno":
        picks=data.picks or []
        if len(picks)!=5 or len(set(picks))!=5 or any(n<1 or n>40 for n in picks):
            raise HTTPException(400,"Escolha exatamente 5 números diferentes entre 1 e 40.")
        drawn=random.sample(range(1,41),10)
        hits=len(set(drawn)&set(picks)); multiplier={0:0,1:0,2:1,3:2,4:5,5:20}.get(hits,0)
        result={"drawn":drawn,"picks":picks,"hits":hits,"multiplier":multiplier}
    elif game == "mines":
        mines=random.randint(1,5); safe=random.randint(0,5); multiplier=round((1+safe*.22) if safe>=2 else 0,2)
        result={"mines":mines,"safe_picks":safe,"multiplier":multiplier}
    elif game == "plinko":
        slot=random.randint(0,8); multiplier=[5,2,1,0.5,0.2,0.5,1,2,5][slot]
        result={"slot":slot,"multiplier":multiplier}
    elif game == "wheel":
        segment=random.randint(0,7); multiplier=[0,1,2,3,0,5,1,10][segment]
        result={"segment":segment,"multiplier":multiplier}
    elif game == "hilo":
        first=random.randint(1,13); second=random.randint(1,13)
        choice=(data.choice or "higher").lower()
        if choice not in ("higher","lower"): raise HTTPException(400,"Escolha maior ou menor.")
        won=(second>first and choice=="higher") or (second<first and choice=="lower")
        multiplier=2 if won else (1 if second==first else 0)
        result={"first":first,"second":second,"choice":choice,"multiplier":multiplier}
    elif game == "baccarat":
        def baccarat_card():
            rank=random.choice(["A","2","3","4","5","6","7","8","9","10","J","Q","K"])
            suit=random.choice(["♠","♥","♦","♣"])
            points=1 if rank=="A" else (int(rank) if rank in "23456789" else 0)
            return {"rank":rank,"suit":suit,"points":points}
        def baccarat_total(cards):
            return sum(card["points"] for card in cards)%10
        player_cards=[baccarat_card(),baccarat_card()]
        banker_cards=[baccarat_card(),baccarat_card()]
        player_points=baccarat_total(player_cards)
        banker_points=baccarat_total(banker_cards)
        if player_points not in (8,9) and banker_points not in (8,9):
            player_third=None
            if player_points<=5:
                player_third=baccarat_card()
                player_cards.append(player_third)
                player_points=baccarat_total(player_cards)
            draw_banker=False
            if player_third is None:
                draw_banker=banker_points<=5
            else:
                third=player_third["points"]
                draw_banker=(banker_points<=2 or
                             (banker_points==3 and third!=8) or
                             (banker_points==4 and 2<=third<=7) or
                             (banker_points==5 and 4<=third<=7) or
                             (banker_points==6 and third in (6,7)))
            if draw_banker:
                banker_cards.append(baccarat_card())
                banker_points=baccarat_total(banker_cards)
        winner="player" if player_points>banker_points else ("banker" if banker_points>player_points else "tie")
        choice=(data.choice or "player").lower()
        if choice not in ("player","banker","tie"):
            raise HTTPException(400,"Escolha Player, Banker ou Tie.")
        multiplier=(9 if winner=="tie" else (1.95 if winner=="banker" else 2)) if choice==winner else 0
        result={"player":player_points,"banker":banker_points,"player_cards":player_cards,
                "banker_cards":banker_cards,"winner":winner,"choice":choice,"multiplier":multiplier}
    else: # limbo
        try:
            target=float(data.choice or 2.0)
        except (TypeError,ValueError):
            raise HTTPException(400,"Escolha um alvo válido para o Limbo.")
        if target<1.1 or target>100:
            raise HTTPException(400,"O alvo do Limbo deve ficar entre 1,10× e 100×.")
        crash_point=round(1.0+random.random()*19.0,2)
        multiplier=target if crash_point>=target else 0
        result={"multiplier":multiplier,"target":target,"crash_point":crash_point}
    payout = data.stake * multiplier
    with db() as c:
        balance = change_balance(c, user["id"], payout - data.stake, f"Partida: {game}")
        c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                  (user["id"],game,data.stake,payout,json.dumps(result,ensure_ascii=False),now()))
    return {"ok":True,"game":game,"stake":data.stake,"payout":payout,"net":payout-data.stake,
            "credits":balance,"result":result}



# Blackjack interativo: uma mão por jogador, com distribuição e decisões reais.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS blackjack_rounds(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        stake INTEGER NOT NULL,
        player_cards TEXT NOT NULL,
        dealer_cards TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        payout INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_blackjack_user_status ON blackjack_rounds(user_id,status)")

    columns = {row["name"] for row in c.execute("PRAGMA table_info(blackjack_rounds)").fetchall()}
    if "table_id" not in columns:
        c.execute("ALTER TABLE blackjack_rounds ADD COLUMN table_id INTEGER")
    c.execute("""CREATE TABLE IF NOT EXISTS blackjack_table_rounds(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dealer_cards TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        created_at TEXT NOT NULL
    )""")


with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS blackjack_presence(
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        username TEXT NOT NULL,
        last_seen REAL NOT NULL
    )""")

@app.post("/api/blackjack/presence")
def blackjack_presence(user=Depends(current_user)):
    stamp=time.time()
    with db() as c:
        c.execute("""INSERT INTO blackjack_presence(user_id,username,last_seen) VALUES(?,?,?)
                     ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,last_seen=excluded.last_seen""",
                  (user["id"],user["username"],stamp))
        c.execute("DELETE FROM blackjack_presence WHERE last_seen<?",(stamp-45,))
        count=c.execute("SELECT COUNT(*) n FROM blackjack_presence WHERE last_seen>=?",(stamp-45,)).fetchone()["n"]
    return {"ok":True,"players":count}

@app.get("/api/blackjack/table")
def blackjack_table(user=Depends(current_user)):
    stamp=time.time()
    with db() as c:
        c.execute("DELETE FROM blackjack_presence WHERE last_seen<?",(stamp-45,))
        count=c.execute("SELECT COUNT(*) n FROM blackjack_presence WHERE last_seen>=?",(stamp-45,)).fetchone()["n"]
    return {"players":count,"table":"Royal Blackjack"}


# Mines interativo: tabuleiro e resultado controlados pelo servidor.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS mines_rounds(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        stake INTEGER NOT NULL,
        mine_count INTEGER NOT NULL,
        mine_positions TEXT NOT NULL,
        revealed TEXT NOT NULL DEFAULT '[]',
        multiplier REAL NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'active',
        payout INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_mines_user_status ON mines_rounds(user_id,status)")

def mines_multiplier(mine_count, safe_count):
    probability=1.0
    for i in range(safe_count):
        probability *= (25-mine_count-i)/(25-i)
    return round((0.96/probability),2) if probability>0 else 0

def mines_payload(row, balance, reveal_all=False):
    mines=json.loads(row["mine_positions"])
    revealed=json.loads(row["revealed"])
    visible=sorted(set(revealed))
    if reveal_all:
        visible=sorted(set(visible+mines))
    return {"ok":True,"round_id":row["id"],"status":row["status"],
            "stake":row["stake"],"mine_count":row["mine_count"],
            "revealed":visible,"safe_revealed":len([x for x in revealed if x not in mines]),
            "multiplier":row["multiplier"],"payout":row["payout"],
            "mine_positions":mines if reveal_all else [],"credits":balance}

class MinesStart(BaseModel):
    stake:int=Field(ge=1,le=10000)
    mines:int=Field(ge=1,le=20)

@app.get("/api/mines/state")
def mines_state(user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM mines_rounds WHERE user_id=? ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        balance=c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
    if not row:
        return {"ok":True,"status":"idle","credits":balance}
    return mines_payload(row,balance,row["status"]!="active")

@app.post("/api/mines/start")
def mines_start(data:MinesStart,user=Depends(current_user)):
    if data.mines not in (1,3,5,7,10,15,20):
        raise HTTPException(400,"Selecione uma quantidade de minas disponível.")
    with db() as c:
        active=c.execute("SELECT id FROM mines_rounds WHERE user_id=? AND status='active'",(user["id"],)).fetchone()
        if active: raise HTTPException(400,"Finalize sua rodada de Mines antes de iniciar outra.")
        balance=change_balance(c,user["id"],-data.stake,"Aposta Mines fictícia")
        positions=sorted(random.sample(range(25),data.mines))
        cur=c.execute("""INSERT INTO mines_rounds(user_id,stake,mine_count,mine_positions,revealed,multiplier,status,created_at)
                         VALUES(?,?,?,?,?,1,'active',?)""",
                      (user["id"],data.stake,data.mines,json.dumps(positions),"[]",now()))
        row=c.execute("SELECT * FROM mines_rounds WHERE id=?",(cur.lastrowid,)).fetchone()
    return mines_payload(row,balance)

@app.post("/api/mines/reveal/{cell}")
def mines_reveal(cell:int,user=Depends(current_user)):
    if cell<0 or cell>24: raise HTTPException(400,"Casa inválida.")
    with db() as c:
        row=c.execute("SELECT * FROM mines_rounds WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        if not row: raise HTTPException(400,"Inicie uma rodada de Mines primeiro.")
        mines=json.loads(row["mine_positions"]); revealed=json.loads(row["revealed"])
        if cell in revealed: raise HTTPException(400,"Essa casa já foi aberta.")
        if cell in mines:
            revealed.append(cell)
            c.execute("UPDATE mines_rounds SET revealed=?,status='bust',multiplier=0,payout=0 WHERE id=?",
                      (json.dumps(revealed),row["id"]))
            c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                      (user["id"],"mines",row["stake"],0,json.dumps({"mine_count":row["mine_count"],"revealed":revealed,"outcome":"mine"}),now()))
        else:
            revealed.append(cell)
            mult=min(1000,mines_multiplier(row["mine_count"],len(revealed)))
            c.execute("UPDATE mines_rounds SET revealed=?,multiplier=? WHERE id=?",
                      (json.dumps(revealed),mult,row["id"]))
        row=c.execute("SELECT * FROM mines_rounds WHERE id=?",(row["id"],)).fetchone()
        balance=c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
    return mines_payload(row,balance,row["status"]!="active")

@app.post("/api/mines/cashout")
def mines_cashout(user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM mines_rounds WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        if not row: raise HTTPException(400,"Não existe uma rodada ativa para sacar.")
        revealed=json.loads(row["revealed"])
        if not revealed: raise HTTPException(400,"Abra pelo menos uma casa antes de sacar.")
        payout=max(0,int(round(row["stake"]*row["multiplier"])))
        balance=change_balance(c,user["id"],payout,"Prêmio Mines fictício")
        c.execute("UPDATE mines_rounds SET status='cashout',payout=? WHERE id=?",(payout,row["id"]))
        c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                  (user["id"],"mines",row["stake"],payout,json.dumps({"mine_count":row["mine_count"],"revealed":revealed,"multiplier":row["multiplier"],"outcome":"cashout"}),now()))
        row=c.execute("SELECT * FROM mines_rounds WHERE id=?",(row["id"],)).fetchone()
    return mines_payload(row,balance,True)

def blackjack_card():
    rank = random.choice(["A","2","3","4","5","6","7","8","9","10","J","Q","K"])
    suit = random.choice(["♠","♥","♦","♣"])
    value = 11 if rank == "A" else (10 if rank in ("J","Q","K") else int(rank))
    return {"rank":rank,"suit":suit,"value":value}

def blackjack_total(cards):
    total=sum(x["value"] for x in cards)
    aces=sum(1 for x in cards if x["rank"]=="A")
    while total>21 and aces:
        total-=10
        aces-=1
    return total

def blackjack_finish_table(c, table_id):
    table=c.execute("SELECT * FROM blackjack_table_rounds WHERE id=? AND status='active'",(table_id,)).fetchone()
    if not table:
        return
    players=c.execute("SELECT * FROM blackjack_rounds WHERE table_id=?",(table_id,)).fetchall()
    if not players or any(p["status"]=="active" for p in players):
        return
    dealer=json.loads(table["dealer_cards"])
    if blackjack_total(dealer)==21 and len(dealer)==2:
        pass
    else:
        while blackjack_total(dealer)<17:
            dealer.append(blackjack_card())
    dealer_total=blackjack_total(dealer)
    for p in players:
        cards=json.loads(p["player_cards"])
        player_total=blackjack_total(cards)
        if p["status"]=="bust_pending":
            outcome="bust"; payout=0
        elif len(cards)==2 and player_total==21 and dealer_total!=21:
            outcome="blackjack"; payout=int(p["stake"]*2.5)
        elif dealer_total>21 or player_total>dealer_total:
            outcome="win"; payout=p["stake"]*2
        elif player_total==dealer_total:
            outcome="push"; payout=p["stake"]
        else:
            outcome="loss"; payout=0
        if payout:
            change_balance(c,p["user_id"],payout,"Liquidação da mesa Blackjack fictícia")
        result={"player":cards,"dealer":dealer,"player_total":player_total,
                "dealer_total":dealer_total,"outcome":outcome,"table_id":table_id}
        c.execute("UPDATE blackjack_rounds SET dealer_cards=?,status=?,payout=? WHERE id=?",
                  (json.dumps(dealer,ensure_ascii=False),outcome,payout,p["id"]))
        c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                  (p["user_id"],"blackjack",p["stake"],payout,json.dumps(result,ensure_ascii=False),now()))
    c.execute("UPDATE blackjack_table_rounds SET dealer_cards=?,status='complete' WHERE id=?",
              (json.dumps(dealer,ensure_ascii=False),table_id))

def blackjack_payload(round_row, balance):
    player=json.loads(round_row["player_cards"])
    dealer=json.loads(round_row["dealer_cards"])
    waiting=round_row["status"] in ("stood","bust_pending")
    active=round_row["status"]=="active"
    status="waiting" if waiting else round_row["status"]
    return {"ok":True,"round_id":round_row["id"],"table_id":round_row["table_id"],
            "status":status,"stake":round_row["stake"],"payout":round_row["payout"],
            "credits":balance,"player_cards":player,
            "dealer_cards":dealer if not (active or waiting) else dealer[:1],
            "dealer_hidden":active or waiting,"player_total":blackjack_total(player),
            "dealer_total":blackjack_total(dealer) if not (active or waiting) else blackjack_total(dealer[:1])}

class BlackjackStart(BaseModel):
    stake:int=Field(ge=1,le=100)

@app.get("/api/blackjack/state")
def blackjack_state(user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM blackjack_rounds WHERE user_id=? ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        balance=c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
    if not row:
        return {"ok":True,"status":"idle","credits":balance}
    return blackjack_payload(row,balance)

@app.post("/api/blackjack/start")
def blackjack_start(data:BlackjackStart,user=Depends(current_user)):
    with db() as c:
        previous=c.execute("SELECT id FROM blackjack_rounds WHERE user_id=? AND status IN ('active','stood','bust_pending') ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        if previous:
            raise HTTPException(400,"Sua mão atual ainda está sendo concluída na mesa.")
        balance=change_balance(c,user["id"],-data.stake,"Aposta na mesa Blackjack fictícia")
        table=c.execute("SELECT * FROM blackjack_table_rounds WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
        if not table:
            dealer=[blackjack_card(),blackjack_card()]
            cur_table=c.execute("INSERT INTO blackjack_table_rounds(dealer_cards,status,created_at) VALUES(?,'active',?)",
                                (json.dumps(dealer,ensure_ascii=False),now()))
            table_id=cur_table.lastrowid
        else:
            table_id=table["id"]
            dealer=json.loads(table["dealer_cards"])
        player=[blackjack_card(),blackjack_card()]
        player_status="stood" if blackjack_total(player)==21 else "active"
        c.execute("""INSERT INTO blackjack_rounds(user_id,stake,player_cards,dealer_cards,status,payout,created_at,table_id)
                     VALUES(?,?,?,?,?,0,?,?)""",
                  (user["id"],data.stake,json.dumps(player,ensure_ascii=False),
                   json.dumps(dealer,ensure_ascii=False),player_status,now(),table_id))
        row=c.execute("SELECT * FROM blackjack_rounds WHERE user_id=? ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        if blackjack_total(dealer)==21 and len(dealer)==2:
            c.execute("UPDATE blackjack_rounds SET status='stood' WHERE table_id=? AND status='active'",(table_id,))
        blackjack_finish_table(c,table_id)
        row=c.execute("SELECT * FROM blackjack_rounds WHERE id=?",(row["id"],)).fetchone()
        balance=c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
    return blackjack_payload(row,balance)

@app.post("/api/blackjack/hit")
def blackjack_hit(user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM blackjack_rounds WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        if not row: raise HTTPException(400,"Você não tem uma mão ativa para pedir carta.")
        player=json.loads(row["player_cards"])
        player.append(blackjack_card())
        status="bust_pending" if blackjack_total(player)>21 else "active"
        c.execute("UPDATE blackjack_rounds SET player_cards=?,status=? WHERE id=?",
                  (json.dumps(player,ensure_ascii=False),status,row["id"]))
        blackjack_finish_table(c,row["table_id"])
        row=c.execute("SELECT * FROM blackjack_rounds WHERE id=?",(row["id"],)).fetchone()
        balance=c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
    return blackjack_payload(row,balance)

@app.post("/api/blackjack/stand")
def blackjack_stand(user=Depends(current_user)):
    with db() as c:
        row=c.execute("SELECT * FROM blackjack_rounds WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",(user["id"],)).fetchone()
        if not row: raise HTTPException(400,"Você não tem uma mão ativa para parar.")
        c.execute("UPDATE blackjack_rounds SET status='stood' WHERE id=?",(row["id"],))
        blackjack_finish_table(c,row["table_id"])
        row=c.execute("SELECT * FROM blackjack_rounds WHERE id=?",(row["id"],)).fetchone()
        balance=c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
    return blackjack_payload(row,balance)

@app.get("/api/profile")
def player_profile(user=Depends(current_user)):
    with db() as c:
        summary = c.execute("""SELECT COUNT(*) AS played,
            SUM(CASE WHEN payout > stake THEN 1 ELSE 0 END) AS wins,
            SUM(CASE WHEN payout = 0 THEN 1 ELSE 0 END) AS losses,
            COALESCE(SUM(stake),0) AS wagered,
            COALESCE(SUM(payout),0) AS returned
            FROM games WHERE user_id=?""", (user["id"],)).fetchone()
        rows = c.execute("""SELECT game,stake,payout,result,created_at
            FROM games WHERE user_id=? ORDER BY id DESC LIMIT 50""", (user["id"],)).fetchall()
    played = summary["played"] or 0
    xp = played * 10
    level = xp // 100 + 1
    progress = xp % 100
    wins = summary["wins"] or 0
    badges = []
    if played >= 1: badges.append({"name":"Primeira partida","icon":"🎮","description":"Sua jornada começou"})
    if played >= 10: badges.append({"name":"Veterano","icon":"🏅","description":"10 partidas concluídas"})
    if played >= 50: badges.append({"name":"Lenda do salão","icon":"👑","description":"50 partidas concluídas"})
    if wins >= 10: badges.append({"name":"Mão de ouro","icon":"✨","description":"10 resultados positivos"})
    if wins >= 50: badges.append({"name":"Campeão","icon":"🏆","description":"50 resultados positivos"})
    return {"username":user["username"],"credits":user["credits"],"created_at":user["created_at"],
            "played":played,"wins":wins,"losses":summary["losses"] or 0,
            "wagered":summary["wagered"],"returned":summary["returned"],
            "xp":xp,"level":level,"progress":progress,"xp_next":100,
            "badges":badges,"history":[dict(r) for r in rows]}

@app.get("/api/history")
def history(user=Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT game,stake,payout,result,created_at FROM games WHERE user_id=? ORDER BY id DESC LIMIT 30",
                         (user["id"],)).fetchall()
    return {"items": [dict(r) for r in rows]}

@app.get("/api/ranking")
def ranking(user=Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT username,credits FROM users WHERE role='player' AND active=1 ORDER BY credits DESC LIMIT 20").fetchall()
    return {"items": [dict(r) for r in rows]}

@app.get("/api/admin/overview")
def overview(admin=Depends(admin_user)):
    with db() as c:
        users = c.execute("SELECT COUNT(*) n FROM users WHERE role='player'").fetchone()["n"]
        active = c.execute("SELECT COUNT(*) n FROM users WHERE role='player' AND active=1").fetchone()["n"]
        games = c.execute("SELECT COUNT(*) n FROM games").fetchone()["n"]
        credits = c.execute("SELECT COALESCE(SUM(credits),0) n FROM users WHERE role='player'").fetchone()["n"]
        recent = c.execute("""SELECT g.id,u.username,g.game,g.stake,g.payout,g.created_at
                              FROM games g JOIN users u ON u.id=g.user_id ORDER BY g.id DESC LIMIT 10""").fetchall()
    return {"users":users,"active":active,"games":games,"credits_in_circulation":credits,"recent":[dict(x) for x in recent]}

@app.get("/api/admin/users")
def admin_users(admin=Depends(admin_user)):
    with db() as c:
        rows = c.execute("SELECT id,username,role,credits,active,created_at FROM users ORDER BY id DESC LIMIT 200").fetchall()
    return {"items": [dict(r) for r in rows]}

@app.post("/api/admin/credits")
def admin_credits(data: AdminCredit, admin=Depends(admin_user)):
    if data.amount == 0:
        raise HTTPException(400, "Informe um valor diferente de zero.")
    with db() as c:
        balance = change_balance(c, data.user_id, data.amount, "Admin: "+data.reason, admin["id"])
    return {"ok":True,"credits":balance}

@app.post("/api/admin/users/{user_id}/toggle")
def toggle_user(user_id:int, admin=Depends(admin_user)):
    if user_id == admin["id"]:
        raise HTTPException(400, "Não é possível bloquear a própria conta.")
    with db() as c:
        row = c.execute("SELECT active FROM users WHERE id=? AND role='player'",(user_id,)).fetchone()
        if not row: raise HTTPException(404,"Jogador não encontrado.")
        active = 0 if row["active"] else 1
        c.execute("UPDATE users SET active=? WHERE id=?",(active,user_id))
        if not active: c.execute("DELETE FROM sessions WHERE user_id=?",(user_id,))
    return {"ok":True,"active":bool(active)}

@app.get("/api/admin/ledger")
def admin_ledger(admin=Depends(admin_user)):
    with db() as c:
        rows = c.execute("""SELECT l.id,u.username,l.amount,l.balance_after,l.reason,l.created_at
                            FROM ledger l JOIN users u ON u.id=l.user_id ORDER BY l.id DESC LIMIT 100""").fetchall()
    return [dict(r) for r in rows]


# Compatibilidade das páginas e rotas dedicadas dos jogos
@app.get("/game/{game}")
def generic_game_page(game: str):
    allowed={"dice","blackjack","coinflip","keno","mines","plinko","wheel","hilo","baccarat","limbo","tiger"}
    if game not in allowed: raise HTTPException(404,"Jogo não encontrado.")
    return FileResponse("static/game.html")

@app.get("/blackjack")
def blackjack_page():
    return FileResponse("static/game.html")

@app.get("/roulette")
def roulette_page():
    return FileResponse("static/roulette.html")

@app.get("/ranking")
def ranking_page():
    return FileResponse("static/ranking.html")

@app.get("/profile")
def profile_page():
    return FileResponse("static/profile.html")

@app.get("/lobby")
def lobby_page():
    return FileResponse("static/lobby.html")

@app.get("/slots")
def slots_page():
    return FileResponse("static/slots.html")

@app.get("/games/aviator")
def aviator_page():
    return FileResponse("static/aviator.html")

@app.post("/api/daily-bonus")
def daily_bonus(user=Depends(current_user)):
    return daily(user)

@app.post("/api/play/{game}")
def play_compat(game: str, data: PlayRequest, user=Depends(current_user)):
    data.game = game.lower()
    return play(data, user)

@app.get("/api/admin/summary")
def admin_summary(admin=Depends(admin_user)):
    return overview(admin)

@app.post("/api/admin/users/{user_id}/adjust")
def admin_adjust(user_id: int, data: AdminCredit, admin=Depends(admin_user)):
    data.user_id = user_id
    return admin_credits(data, admin)


# Aviator com duas apostas independentes por jogador e rodada.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS aviator_bets_multi(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        round_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        slot INTEGER NOT NULL CHECK(slot IN (1,2)),
        stake INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        cashout REAL,
        auto_cashout REAL,
        payout INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        UNIQUE(round_id,user_id,slot)
    )""")
    # Preserva apostas antigas como painel 1; não duplica em reinicializações.
    c.execute("""INSERT OR IGNORE INTO aviator_bets_multi
        (round_id,user_id,slot,stake,status,cashout,auto_cashout,payout,created_at)
        SELECT round_id,user_id,1,stake,status,cashout,auto_cashout,payout,created_at
        FROM aviator_bets""")

@app.get("/api/aviator/status")
def aviator_status(user=Depends(current_user)):
    clock = aviator_clock()
    with db() as c:
        bets = c.execute("SELECT * FROM aviator_bets_multi WHERE round_id=? AND user_id=? ORDER BY slot",
                         (clock["round_id"],user["id"])).fetchall()
        for bet in bets:
            if bet["status"] != "pending":
                continue
            target = bet["auto_cashout"]
            reached = target is not None and (
                (clock["phase"] == "running" and clock["multiplier"] >= target) or
                (clock["phase"] == "crashed" and clock["crash_point"] >= target))
            if reached:
                payout = int(bet["stake"] * float(target))
                change_balance(c,user["id"],payout,"Retirada automática Aviator fictícia")
                c.execute("UPDATE aviator_bets_multi SET status='cashed',cashout=?,payout=? WHERE id=? AND status='pending'",
                          (float(target),payout,bet["id"]))
                c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                          (user["id"],"aviator",bet["stake"],payout,
                           json.dumps({"round_id":clock["round_id"],"slot":bet["slot"],"cashout":float(target),"automatic":True}),now()))
            elif clock["phase"] == "crashed":
                c.execute("UPDATE aviator_bets_multi SET status='lost' WHERE id=? AND status='pending'",(bet["id"],))
                c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                          (user["id"],"aviator",bet["stake"],0,
                           json.dumps({"round_id":clock["round_id"],"slot":bet["slot"],"crash_point":clock["crash_point"]}),now()))
        current = c.execute("SELECT * FROM aviator_bets_multi WHERE round_id=? AND user_id=? ORDER BY slot",
                             (clock["round_id"],user["id"])).fetchall()
        balance = c.execute("SELECT credits FROM users WHERE id=?",(user["id"],)).fetchone()["credits"]
        history = [{"multiplier":aviator_crash_point(clock["round_id"]-i)} for i in range(1,21)]
        stats_row = c.execute("""SELECT COUNT(*) AS played,
            SUM(CASE WHEN payout > stake THEN 1 ELSE 0 END) AS wins,
            SUM(CASE WHEN payout = 0 THEN 1 ELSE 0 END) AS losses
            FROM games WHERE user_id=? AND game='aviator'""",(user["id"],)).fetchone()
    return {**clock,"bets":[dict(x) for x in current],"credits":balance,"history":history,
            "stats":{"played":stats_row["played"] or 0,"wins":stats_row["wins"] or 0,"losses":stats_row["losses"] or 0}}

class AviatorBetRequest(BaseModel):
    stake: int = Field(ge=1,le=100)
    slot: int = Field(default=1,ge=1,le=2)
    auto_cashout: Optional[float] = Field(default=None,ge=1.01,le=1000)

@app.post("/api/aviator/bet")
def aviator_bet(data:AviatorBetRequest,user=Depends(current_user)):
    clock=aviator_clock()
    if clock["phase"] != "waiting":
        raise HTTPException(400,"Aguarde a próxima rodada para apostar.")
    with db() as c:
        existing=c.execute("SELECT id FROM aviator_bets_multi WHERE round_id=? AND user_id=? AND slot=?",
                           (clock["round_id"],user["id"],data.slot)).fetchone()
        if existing:
            raise HTTPException(400,"Este painel já tem uma aposta nesta rodada.")
        balance=change_balance(c,user["id"],-data.stake,"Aposta Aviator fictícia")
        c.execute("""INSERT INTO aviator_bets_multi
            (round_id,user_id,slot,stake,status,auto_cashout,created_at)
            VALUES(?,?,?,?,'pending',?,?)""",
            (clock["round_id"],user["id"],data.slot,data.stake,data.auto_cashout,now()))
    return {"ok":True,"round_id":clock["round_id"],"slot":data.slot,"credits":balance}

class AviatorCashoutRequest(BaseModel):
    slot: int = Field(default=1,ge=1,le=2)

@app.post("/api/aviator/cashout")
def aviator_cashout(data:AviatorCashoutRequest,user=Depends(current_user)):
    clock=aviator_clock()
    if clock["phase"] != "running":
        raise HTTPException(400,"A retirada só pode acontecer enquanto o avião está no ar.")
    with db() as c:
        bet=c.execute("""SELECT * FROM aviator_bets_multi
            WHERE round_id=? AND user_id=? AND slot=? AND status='pending'""",
            (clock["round_id"],user["id"],data.slot)).fetchone()
        if not bet:
            raise HTTPException(400,"Não há aposta ativa neste painel para retirar.")
        payout=int(bet["stake"]*clock["multiplier"])
        balance=change_balance(c,user["id"],payout,"Retirada Aviator fictícia")
        c.execute("UPDATE aviator_bets_multi SET status='cashed',cashout=?,payout=? WHERE id=? AND status='pending'",
                  (clock["multiplier"],payout,bet["id"]))
        c.execute("INSERT INTO games(user_id,game,stake,payout,result,created_at) VALUES(?,?,?,?,?,?)",
                  (user["id"],"aviator",bet["stake"],payout,
                   json.dumps({"round_id":clock["round_id"],"slot":data.slot,"cashout":clock["multiplier"]}),now()))
    return {"ok":True,"cashed_out":True,"slot":data.slot,"multiplier":clock["multiplier"],
            "payout":payout,"credits":balance}


# Aggregator.gg: catálogo e sessões DEMO sem carteira ou movimentação financeira.
import urllib.request, urllib.error
from urllib.parse import urlencode

def aggregator_request(path, method="GET", payload=None):
    if not AGGREGATOR_API_KEY:
        raise HTTPException(503, "Configure AGGREGATOR_API_KEY nas variáveis do Render.")
    body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    req = urllib.request.Request(
        "https://api.aggregator.gg/v1" + path,
        data=body,
        headers={"Authorization": "Bearer " + AGGREGATOR_API_KEY,
                 "Content-Type": "application/json"},
        method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # A Aggregator usa tanto envelopes {error:{code:...}} quanto
        # respostas planas para autenticação e algumas recusas de configuração.
        try:
            detail = json.loads(exc.read().decode("utf-8"))
            nested = detail.get("error") if isinstance(detail, dict) else None
            if isinstance(nested, dict):
                code = nested.get("code") or nested.get("type") or "aggregator_error"
            elif isinstance(nested, str):
                code = nested
            elif isinstance(detail, dict):
                code = detail.get("code") or detail.get("type") or "aggregator_error"
            else:
                code = "aggregator_error"
        except Exception:
            code = "aggregator_error"

        # Mensagens fixas e seguras: não repassar corpo, mensagem ou credenciais.
        if exc.code == 401 or code == "invalid_token":
            message = "Chave da Aggregator rejeitada (401). Confira se AGGREGATOR_API_KEY contém a chave ativa completa, sem espaços."
        elif exc.code == 403 and code == "operator_settings_not_configured":
            message = "A Aggregator ainda não liberou as configurações de callback para os estúdios desta conta. Confira API > Callbacks no painel."
        elif exc.code == 403 and code == "operator_settings_not_configured":
            message = "Callback ainda não está ativo para este operador. Confira API > Callbacks na Aggregator e salve novamente a URL e o Signing secret."
        elif exc.code == 403 and code == "PROVIDER_ACCESS_REQUIRED":
            message = "Este provedor exige aprovação da Aggregator para sua organização. Solicite liberação do provedor ao suporte."
        elif exc.code == 403 and code == "E1003":
            message = "Este estúdio ainda não concluiu a ativação ou foi suspenso pela Aggregator. Solicite confirmação ao suporte."
        elif exc.code == 403:
            safe_code = code if code in ("E2003", "E3004", "E6006", "E6005", "E6010") else "código não reconhecido"
            message = "A Aggregator negou o acesso (403; " + safe_code + "). É necessária confirmação da equipe Aggregator."
        elif exc.code == 429 or code == "rate_limit_exceeded":
            message = "Limite de requisições da Aggregator atingido (429). Aguarde e tente novamente."
        else:
            message = "Aggregator recusou a solicitação (HTTP " + str(exc.code) + ", código " + str(code) + ")."
        raise HTTPException(exc.code, message)
    except Exception:
        raise HTTPException(502, "Não foi possível comunicar com a Aggregator.")

@app.get("/aggregator")
def aggregator_demo_page():
    return FileResponse("static/aggregator.html")

@app.get("/api/aggregator/demo-games")
def aggregator_demo_games(user=Depends(current_user)):
    # Demo catalog does not need a wallet currency. Fetch the available catalog,
    # then keep only demo-enabled games not blocked in Brazil.
    params = urlencode({"per_page": 100, "page": 1})
    result = aggregator_request("/games?" + params)
    games = result.get("games", []) if isinstance(result, dict) else []
    eligible = [
        g for g in games
        if g.get("has_demo") is True
        and "BR" not in (g.get("blocked_countries") or [])
    ]
    return {"games": eligible, "total": len(games), "demo_count": len(eligible)}

class AggregatorDemoRequest(BaseModel):
    game_id: str = Field(min_length=36, max_length=36, pattern=r"^[0-9a-fA-F-]{36}$")

@app.post("/api/aggregator/demo")
def aggregator_create_demo(data: AggregatorDemoRequest, user=Depends(current_user)):
    result = aggregator_request("/demo-sessions", method="POST", payload={"game_id": data.game_id})
    if not isinstance(result, dict) or not result.get("game_url"):
        raise HTTPException(502, "A Aggregator não retornou um endereço de jogo válido.")
    return {"game_url": result["game_url"]}
