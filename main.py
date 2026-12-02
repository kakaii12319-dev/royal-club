import os, sqlite3, secrets, hashlib, hmac
from pathlib import Path
from datetime import datetime, date, timezone
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

ROOT=Path(__file__).parent
DB=Path(os.getenv("DATABASE_PATH",str(ROOT/"data"/"royal.db")))
DB.parent.mkdir(parents=True,exist_ok=True)
SECRET=os.getenv("APP_SECRET","development-only-change-me")
app=FastAPI(title="Royal Club",version="1.0.0")
app.add_middleware(SessionMiddleware,secret_key=SECRET,same_site="lax",https_only=os.getenv("RENDER")=="true",max_age=604800)
app.mount("/static",StaticFiles(directory=str(ROOT/"static")),name="static")
def connect():
 c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row; return c
def stamp(): return datetime.now(timezone.utc).isoformat()
def pw(password,salt): return hashlib.pbkdf2_hmac("sha256",password.encode(),bytes.fromhex(salt),240000).hex()
def init():
 with connect() as c:
  c.executescript("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE COLLATE NOCASE,password TEXT,salt TEXT,credits INTEGER DEFAULT 1000,admin INTEGER DEFAULT 0,blocked INTEGER DEFAULT 0,last_bonus TEXT,created TEXT);
  CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY,user_id INTEGER,game TEXT,stake INTEGER,payout INTEGER,result TEXT,created TEXT);
  CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY,user_id INTEGER,amount INTEGER,reason TEXT,created TEXT);""")
  name=os.getenv("ADMIN_USERNAME","").strip(); password=os.getenv("ADMIN_PASSWORD","")
  if name and password and not c.execute("SELECT id FROM users WHERE username=?",(name,)).fetchone():
   salt=secrets.token_hex(16); c.execute("INSERT INTO users(username,password,salt,admin,created) VALUES(?,?,?,?,?)",(name,pw(password,salt),salt,1,stamp()))
@app.on_event("startup")
def startup(): init()
def user(req:Request):
 uid=req.session.get("uid")
 if not uid: raise HTTPException(401,"Faça login.")
 with connect() as c: u=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
 if not u or u["blocked"]: req.session.clear(); raise HTTPException(401,"Sessão inválida ou conta bloqueada.")
 return u
def admin(u=Depends(user)):
 if not u["admin"]: raise HTTPException(403,"Acesso administrativo restrito.")
 return u
def profile(u): return {"id":u["id"],"username":u["username"],"credits":u["credits"],"is_admin":bool(u["admin"])}
class Auth(BaseModel):
 username:str=Field(min_length=3,max_length=20,pattern=r"^[A-Za-z0-9_]+$")
 password:str=Field(min_length=8,max_length=128)
class Bet(BaseModel): stake:int=Field(ge=1,le=100)
class Adjust(BaseModel):
 amount:int=Field(ge=-1000000,le=1000000)
 reason:str=Field(min_length=3,max_length=120)
@app.get("/")
def home(): return FileResponse(ROOT/"static"/"lobby.html")
@app.get("/slots")
def slots_page(): return FileResponse(ROOT/"static"/"slots.html")
@app.get("/games/aviator")
def aviator_page(): return FileResponse(ROOT/"static"/"aviator.html")
@app.get("/health")
def health(): return {"status":"ok"}
@app.post("/api/register")
def register(d:Auth,r:Request):
 salt=secrets.token_hex(16)
 try:
  with connect() as c:
   cur=c.execute("INSERT INTO users(username,password,salt,created) VALUES(?,?,?,?)",(d.username,pw(d.password,salt),salt,stamp())); uid=cur.lastrowid
   c.execute("UPDATE users SET credits=1000 WHERE id=?",(uid,)); c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",(uid,1000,"Créditos fictícios iniciais",stamp()))
 except sqlite3.IntegrityError: raise HTTPException(409,"Usuário já existe.")
 r.session.clear(); r.session["uid"]=uid
 return {"user":{"id":uid,"username":d.username,"credits":1000,"is_admin":False}}
@app.post("/api/login")
def login(d:Auth,r:Request):
 with connect() as c: u=c.execute("SELECT * FROM users WHERE username=?",(d.username,)).fetchone()
 if not u or not hmac.compare_digest(pw(d.password,u["salt"]),u["password"]): raise HTTPException(401,"Usuário ou senha incorretos.")
 if u["blocked"]: raise HTTPException(403,"Conta bloqueada.")
 r.session.clear(); r.session["uid"]=u["id"]; return {"user":profile(u)}
@app.post("/api/logout")
def logout(r:Request): r.session.clear(); return {"ok":True}
@app.get("/api/me")
def me(u=Depends(user)): return {"user":profile(u)}
@app.post("/api/daily-bonus")
def bonus(u=Depends(user)):
 today=date.today().isoformat()
 with connect() as c:
  row=c.execute("SELECT last_bonus FROM users WHERE id=?",(u["id"],)).fetchone()
  if row["last_bonus"]==today: raise HTTPException(409,"Bônus de hoje já recebido.")
  c.execute("UPDATE users SET credits=credits+100,last_bonus=? WHERE id=?",(today,u["id"]))
  c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",(u["id"],100,"Bônus diário fictício",stamp()))
  bal=c.execute("SELECT credits FROM users WHERE id=?",(u["id"],)).fetchone()["credits"]
 return {"bonus":100,"credits":bal}
@app.post("/api/play/{game}")
def play(game:str,d:Bet,u=Depends(user)):
 if game not in ("slots","roulette","dice"): raise HTTPException(404,"Jogo inexistente.")
 symbols=["🍒","🍋","🔔","⭐","💎"]
 if game=="slots":
  reels=[secrets.choice(symbols) for _ in range(5)]
  longest=1; run=1
  for i in range(1,len(reels)):
   if reels[i]==reels[i-1]: run+=1; longest=max(longest,run)
   else: run=1
  mult=5 if longest>=3 and reels[0]=="💎" and reels[1]=="💎" and reels[2]=="💎" else 3 if longest>=3 else 0
  result=" ".join(reels)
 elif game=="roulette":
  n=secrets.randbelow(37); mult=2 if n and secrets.randbelow(2)==0 else 0; result=f"Número {n}"
 else:
  n=secrets.randbelow(6)+1; mult=2 if n>=4 else 0; result=f"Dado: {n}"
 with connect() as c:
  c.execute("BEGIN IMMEDIATE"); row=c.execute("SELECT credits FROM users WHERE id=?",(u["id"],)).fetchone()
  if row["credits"]<d.stake: raise HTTPException(400,"Créditos fictícios insuficientes.")
  payout=d.stake*mult; net=payout-d.stake
  c.execute("UPDATE users SET credits=credits+? WHERE id=?",(net,u["id"]))
  c.execute("INSERT INTO history(user_id,game,stake,payout,result,created) VALUES(?,?,?,?,?,?)",(u["id"],game,d.stake,payout,result,stamp()))
  c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",(u["id"],net,"Resultado de jogo virtual: "+game,stamp()))
  bal=c.execute("SELECT credits FROM users WHERE id=?",(u["id"],)).fetchone()["credits"]
 return {"game":game,"result":result,"stake":d.stake,"payout":payout,"net":net,"credits":bal}
@app.get("/api/history")
def history(u=Depends(user)):
 with connect() as c: rows=c.execute("SELECT game,stake,payout,result,created FROM history WHERE user_id=? ORDER BY id DESC LIMIT 30",(u["id"],)).fetchall()
 return {"items":[dict(x) for x in rows]}
@app.get("/api/ranking")
def ranking(u=Depends(user)):
 with connect() as c: rows=c.execute("SELECT username,credits FROM users WHERE blocked=0 ORDER BY credits DESC LIMIT 10").fetchall()
 return {"items":[dict(x) for x in rows]}
@app.get("/api/admin/summary")
def summary(a=Depends(admin)):
 with connect() as c:
  return {"users":c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],"games":c.execute("SELECT COUNT(*) n FROM history").fetchone()["n"],"credits":c.execute("SELECT COALESCE(SUM(credits),0) n FROM users").fetchone()["n"]}
@app.get("/api/admin/users")
def users(a=Depends(admin)):
 with connect() as c: rows=c.execute("SELECT id,username,credits,admin,blocked,created FROM users ORDER BY id DESC LIMIT 100").fetchall()
 return {"items":[dict(x) for x in rows]}
@app.post("/api/admin/users/{uid}/adjust")
def adjust(uid:int,d:Adjust,a=Depends(admin)):
 with connect() as c:
  c.execute("BEGIN IMMEDIATE"); row=c.execute("SELECT credits FROM users WHERE id=?",(uid,)).fetchone()
  if not row: raise HTTPException(404,"Usuário não encontrado.")
  if row["credits"]+d.amount<0: raise HTTPException(400,"Saldo não pode ficar negativo.")
  c.execute("UPDATE users SET credits=credits+? WHERE id=?",(d.amount,uid))
  c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",(uid,d.amount,"Admin: "+d.reason,stamp()))
 return {"ok":True}
@app.post("/api/admin/users/{uid}/block")
def block(uid:int,a=Depends(admin)):
 if uid==a["id"]: raise HTTPException(400,"Não bloqueie sua própria conta.")
 with connect() as c:
  row=c.execute("SELECT blocked FROM users WHERE id=?",(uid,)).fetchone()
  if not row: raise HTTPException(404,"Usuário não encontrado.")
  value=0 if row["blocked"] else 1; c.execute("UPDATE users SET blocked=? WHERE id=?",(value,uid))
 return {"blocked":bool(value)}


# Royal Aviator — rodadas globais compartilhadas; somente créditos fictícios.
import math, time

class AviatorBet(BaseModel):
    stake: int = Field(ge=1, le=100)

AVIATOR_CYCLE = 22.0
AVIATOR_BET_WINDOW = 8.0

def aviator_init(c):
    c.execute("""CREATE TABLE IF NOT EXISTS aviator_global_rounds(
      id INTEGER PRIMARY KEY AUTOINCREMENT, period INTEGER NOT NULL UNIQUE,
      starts_at REAL NOT NULL, crash_at REAL NOT NULL, crash_point REAL NOT NULL,
      created TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS aviator_bets(
      id INTEGER PRIMARY KEY AUTOINCREMENT, round_id INTEGER NOT NULL,
      user_id INTEGER NOT NULL, stake INTEGER NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', cashout REAL,
      payout INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL,
      UNIQUE(round_id,user_id))""")

def aviator_round(c, now):
    period = int(now // AVIATOR_CYCLE)
    starts_at = period * AVIATOR_CYCLE + AVIATOR_BET_WINDOW
    row = c.execute("SELECT * FROM aviator_global_rounds WHERE period=?", (period,)).fetchone()
    if row:
        return row
    # Resultado criado uma única vez no servidor e compartilhado por todos.
    crash_point = round(1.05 + (secrets.randbelow(246) / 100), 2)
    crash_at = starts_at + math.log(crash_point) / 0.12
    c.execute(
      "INSERT OR IGNORE INTO aviator_global_rounds(period,starts_at,crash_at,crash_point,created) VALUES(?,?,?,?,?)",
      (period, starts_at, crash_at, crash_point, stamp())
    )
    return c.execute("SELECT * FROM aviator_global_rounds WHERE period=?", (period,)).fetchone()

def aviator_multiplier(now, starts_at):
    return round(math.exp(0.12 * max(0, now - starts_at)), 2)

def aviator_settle_losses(c, round_row):
    # As apostas não retiradas tornam-se perdidas uma única vez após a queda.
    c.execute("UPDATE aviator_bets SET status='lost' WHERE round_id=? AND status='pending'", (round_row["id"],))
    rows = c.execute(
      "SELECT b.user_id,b.stake FROM aviator_bets b WHERE b.round_id=? AND b.status='lost' AND NOT EXISTS (SELECT 1 FROM history h WHERE h.user_id=b.user_id AND h.game='aviator' AND h.result=? AND h.stake=b.stake)",
      (round_row["id"], "Rodada #" + str(round_row["id"]) + " caiu em " + str(round_row["crash_point"]) + "x")
    ).fetchall()
    result = "Rodada #" + str(round_row["id"]) + " caiu em " + str(round_row["crash_point"]) + "x"
    for b in rows:
      c.execute("INSERT INTO history(user_id,game,stake,payout,result,created) VALUES(?,?,?,?,?,?)",
                (b["user_id"], "aviator", b["stake"], 0, result, stamp()))
      c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",
                (b["user_id"], 0, "Aposta fictícia perdida no Royal Aviator", stamp()))

@app.get("/api/aviator/status")
def aviator_status(u=Depends(user)):
    now = time.time()
    with connect() as c:
      c.execute("BEGIN IMMEDIATE")
      aviator_init(c)
      # Liquida apostas pendentes de qualquer rodada anterior, mesmo após reinício do servidor.
      expired = c.execute("SELECT * FROM aviator_global_rounds WHERE crash_at<=? ORDER BY period", (now,)).fetchall()
      for old_round in expired:
        aviator_settle_losses(c, old_round)
      r = aviator_round(c, now)
      phase = "waiting" if now < r["starts_at"] else ("running" if now < r["crash_at"] else "crashed")
      if phase == "crashed":
        aviator_settle_losses(c, r)
      bet = c.execute("SELECT * FROM aviator_bets WHERE round_id=? AND user_id=?", (r["id"], u["id"])).fetchone()
      balance = c.execute("SELECT credits FROM users WHERE id=?", (u["id"],)).fetchone()["credits"]
      recent = c.execute("SELECT id,crash_point FROM aviator_global_rounds WHERE period<? ORDER BY period DESC LIMIT 12", (r["period"],)).fetchall()
      return {
        "round_id": r["id"], "phase": phase, "server_time": now,
        "starts_at": r["starts_at"], "crash_at": r["crash_at"],
        "multiplier": aviator_multiplier(now, r["starts_at"]) if phase == "running" else (1.0 if phase == "waiting" else r["crash_point"]),
        "crash_point": r["crash_point"] if phase == "crashed" else None,
        "bet": dict(bet) if bet else None, "credits": balance,
        "history": [{"round_id": x["id"], "multiplier": x["crash_point"]} for x in recent]
      }

@app.post("/api/aviator/bet")
def aviator_place_bet(d:AviatorBet, u=Depends(user)):
    now = time.time()
    with connect() as c:
      c.execute("BEGIN IMMEDIATE")
      aviator_init(c)
      r = aviator_round(c, now)
      if now >= r["starts_at"]:
        raise HTTPException(409, "As apostas desta rodada já fecharam. Aguarde a próxima.")
      balance = c.execute("SELECT credits FROM users WHERE id=?", (u["id"],)).fetchone()["credits"]
      if balance < d.stake:
        raise HTTPException(400, "Créditos fictícios insuficientes.")
      try:
        c.execute("INSERT INTO aviator_bets(round_id,user_id,stake,status,created) VALUES(?,?,?,'pending',?)",
                  (r["id"], u["id"], d.stake, stamp()))
      except sqlite3.IntegrityError:
        raise HTTPException(409, "Você já apostou nesta rodada.")
      c.execute("UPDATE users SET credits=credits-? WHERE id=?", (d.stake, u["id"]))
      c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",
                (u["id"], -d.stake, "Aposta fictícia Royal Aviator", stamp()))
      return {"ok": True, "round_id": r["id"], "credits": balance-d.stake}

@app.post("/api/aviator/cashout")
def aviator_cashout(u=Depends(user)):
    now = time.time()
    with connect() as c:
      c.execute("BEGIN IMMEDIATE")
      aviator_init(c)
      period = int(now // AVIATOR_CYCLE)
      r = c.execute("SELECT * FROM aviator_global_rounds WHERE period=?", (period,)).fetchone()
      if not r:
        raise HTTPException(409, "Não há rodada em andamento.")
      if now < r["starts_at"] or now >= r["crash_at"]:
        if now >= r["crash_at"]:
          aviator_settle_losses(c, r)
        raise HTTPException(409, "A rodada não está mais disponível para retirada.")
      b = c.execute("SELECT * FROM aviator_bets WHERE round_id=? AND user_id=?", (r["id"],u["id"])).fetchone()
      if not b or b["status"] != "pending":
        raise HTTPException(409, "Você não tem aposta pendente nesta rodada.")
      mult = aviator_multiplier(now, r["starts_at"])
      payout = int(b["stake"] * mult)
      c.execute("UPDATE aviator_bets SET status='cashed',cashout=?,payout=? WHERE id=? AND status='pending'", (mult,payout,b["id"]))
      c.execute("UPDATE users SET credits=credits+? WHERE id=?", (payout,u["id"]))
      c.execute("INSERT INTO history(user_id,game,stake,payout,result,created) VALUES(?,?,?,?,?,?)",
                (u["id"],"aviator",b["stake"],payout,"Retirada na rodada #"+str(r["id"])+" em "+str(mult)+"x",stamp()))
      c.execute("INSERT INTO ledger(user_id,amount,reason,created) VALUES(?,?,?,?)",
                (u["id"],payout,"Retirada em créditos fictícios Royal Aviator",stamp()))
      balance = c.execute("SELECT credits FROM users WHERE id=?", (u["id"],)).fetchone()["credits"]
      return {"cashed_out":True,"multiplier":mult,"payout":payout,"credits":balance}

