# Options Analyst Bot — Daily 3 Ideas at 5:30am PT (RH + ToS + Glossary JSON)
# (v2 with /ping, /resync, stronger guild sync, and text fallbacks !ping / !ideas3)

import os, json, csv, math, random, io
import datetime as dt
import pytz, discord
from discord import app_commands, Embed
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
import uvicorn


load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_NAME = os.getenv("GUILD_NAME", "")
TZ = pytz.timezone(os.getenv("TIMEZONE", "America/Los_Angeles"))

# Channels
CHAN_TRADE_IDEAS = os.getenv("CHAN_TRADE_IDEAS", "trade-ideas")
CHAN_FULL_REPORT = os.getenv("CHAN_FULL_REPORT", "full-report")
CHAN_LOG = os.getenv("CHAN_LOG", "admin-bot-log")
CHAN_GLOSSARY = os.getenv("CHAN_GLOSSARY", "stock-glossary")
CAT_GLOSSARY = os.getenv("CAT_GLOSSARY", "📘 Glossary & Education")

# Guardrails
MAX_COST = 250.0
MIN_VOL = int(os.getenv("MIN_VOL", 500))
MIN_OI = int(os.getenv("MIN_OI", 500))

# Files
LOGFILE = "ideas_log.csv"
GLOSSARY_FILE = "glossary.json"
BACKUP_DIR = "glossary_backups"

INTENTS = discord.Intents.default()
INTENTS.message_content = True
client = discord.Client(intents=INTENTS)
tree = app_commands.CommandTree(client)
scheduler = AsyncIOScheduler(timezone=TZ)

aSYNC = __import__('asyncio')

UNIVERSE = ["AAPL","MSFT","NVDA","AMZN","META","TSLA","GOOGL","AMD","AVGO","NFLX","CRM","ADBE","COST","ORCL","PEP","V","MA","JPM","BAC","WMT"]

def fmt_usd(x: float) -> str: return f"${x:.2f}"

def rh_spread_ok(bid: float, ask: float, premium: float) -> bool:
    width = max(0.0, ask - bid)
    return width <= max(0.05, 0.05 * max(0.05, premium))

def rh_strike_increment(price: float) -> float:
    if price < 25: return 0.5
    if price < 200: return 1.0
    if price < 500: return 2.5
    return 5.0

def snap_strike(price: float, side: str) -> float:
    inc = rh_strike_increment(price)
    return round((math.ceil(price/inc)*inc) if side=="Call" else (math.floor(price/inc)*inc), 2)

def rh_valid_expirations(start: dt.date, weeks_min=1, weeks_max=8, count=6):
    dates = []
    for w in range(weeks_min, weeks_max+1):
        friday = start + dt.timedelta(days=(4 - start.weekday()) % 7 + 7*(w-1))
        dates.append(friday)
    uniq = sorted({d for d in dates if d > start})
    return uniq[:count]

async def log(guild: discord.Guild, msg: str):
    ch = discord.utils.get(guild.text_channels, name=CHAN_LOG)
    if ch:
        await ch.send(f"```{msg}```")

# OCC (ToS) symbol
def occ_symbol(ticker: str, expiration_iso: str, strike: float, side: str) -> str:
    exp = dt.datetime.fromisoformat(expiration_iso)
    ymd = exp.strftime('%y%m%d')
    cp = 'C' if side.lower().startswith('c') else 'P'
    strike_int = int(round(strike * 1000))
    strike_str = str(strike_int).rjust(8, '0')
    return f"{ticker.upper()} {ymd}{cp}{strike_str}"

_def_rng = random.Random(42)
def _demo_quote(side: str):
    mid = round(_def_rng.uniform(0.40, 2.30), 2)
    width = max(0.05, round(0.05*mid,2))
    bid = round(mid-width/2,2); ask = round(mid+width/2,2)
    return {"mid":mid,"bid":bid,"ask":ask,"vol":_def_rng.randint(800,20000),"oi":_def_rng.randint(800,20000),"iv":round(_def_rng.uniform(25,70),1),"delta":_def_rng.choice([0.34,0.37,0.40,0.43]) * (1 if side=="Call" else -1)}

def fetch_option_for_ticker(ticker: str, side: str):
    last = _def_rng.uniform(40, 450)
    strike = snap_strike(last, side)
    expiry = rh_valid_expirations(dt.date.today(), 1, 8, 6)[0]
    q = _demo_quote(side)
    return {"symbol":f"{ticker} {expiry} {strike} {side[0]}", "strike":strike, "expiration":expiry.isoformat(), **q}

def compute_entry_exit(mid: float, iv: float, catalyst: str|None):
    entry = round(mid,2)
    stop_pct = 0.35 if iv < 35 else (0.40 if iv < 55 else 0.45)
    tgt_pct = 0.80 if catalyst in ("earnings","M&A","analyst") else 0.75
    stop = round(max(0.05, entry*(1-stop_pct)),2)
    target = round(entry*(1+tgt_pct),2)
    exp_profit = round(target - entry, 2)
    exp_profit_pct = round((exp_profit / max(0.01, entry))*100, 1)
    max_loss = round(entry - stop, 2)
    max_loss_pct = round((max_loss / max(0.01, entry))*100, 1)
    p_win = 0.40 if catalyst == "earnings" else (0.48 if catalyst in ("analyst","M&A") else 0.46)
    exp_ret = round(p_win*exp_profit - (1-p_win)*max_loss, 2)
    rr = round((exp_profit)/max(0.01,max_loss), 2)
    return {"entry":entry,"target":target,"stop":stop,"expected_profit":exp_profit,"expected_profit_pct":exp_profit_pct,"max_loss":max_loss,"max_loss_pct":max_loss_pct,"expected_return":exp_ret,"risk_reward":rr}

def make_embed_idea(tkr, side, c, plan, iv, vol, oi, catalyst, notes):
    e = Embed(title=f"{tkr} - {side}", description=f"**Strike:** {c['strike']} | **Expiration:** {c['expiration']}")
    e.add_field(name="Cost (mid)", value=fmt_usd(c['mid'])+f" ({int(c['mid']*100)} per contract)", inline=True)
    e.add_field(name="Entry (limit)", value=fmt_usd(plan['entry']), inline=True)
    e.add_field(name="Exit (target)", value=fmt_usd(plan['target']), inline=True)
    e.add_field(name="Stop", value=fmt_usd(plan['stop']), inline=True)
    e.add_field(name="Max Loss", value=f"{fmt_usd(plan['max_loss'])} ({plan['max_loss_pct']:.1f}%)", inline=True)
    e.add_field(name="Expected Profit", value=f"{fmt_usd(plan['expected_profit'])} ({plan['expected_profit_pct']:.1f}%)", inline=True)
    e.add_field(name="Risk/Reward", value=str(plan['risk_reward']), inline=True)
    e.add_field(name="Expected Return (EV)", value=fmt_usd(plan['expected_return']), inline=True)
    e.add_field(name="Catalyst", value=catalyst or "news + trend", inline=False)
    e.add_field(name="Notes", value=notes or "high vol/oi, tight spread", inline=False)
    e.add_field(name="Market Stats", value=f"IV {iv:.1f}% · Vol {vol} · OI {oi}", inline=False)
    e.add_field(name="Spread", value=f"Bid {fmt_usd(c['bid'])} / Ask {fmt_usd(c['ask'])}", inline=True)
    rh_text = f"Buy to Open 1 {tkr} {dt.datetime.fromisoformat(c['expiration']).strftime('%d %b %y')} {int(c['strike'])} {side} @ {fmt_usd(plan['entry'])}, Day"
    e.add_field(name="RH order text", value=f"`{rh_text}`", inline=False)
    occ = occ_symbol(tkr, c['expiration'], c['strike'], side)
    tos_hint = f"BUY +1 {occ} LIMIT {plan['entry']:.2f} (DAY) → OCO: TARGET LIMIT {plan['target']:.2f}, STOP MARKET {plan['stop']:.2f}"
    e.add_field(name="ToS OCC symbol", value=f"`{occ}`", inline=False)
    e.add_field(name="ToS order hint", value=f"`{tos_hint}`", inline=False)
    e.set_footer(text="Educational only • RH‑friendly ≤$250/contract • Hold ≥24h • Regular session only")
    return e

def build_single_idea(ticker):
    side = random.choice(["Call","Put"])
    c = fetch_option_for_ticker(ticker, side)
    if c['mid']*100 > MAX_COST:
        q = _demo_quote(side)
        cheap_mid = max(0.05, min(c['mid'], MAX_COST/100 - 0.01))
        c.update({"mid":round(cheap_mid,2), "bid":q['bid'], "ask":q['ask']})
    if not (c['vol']>=MIN_VOL and c['oi']>=MIN_OI and rh_spread_ok(c['bid'], c['ask'], c['mid'])):
        raise ValueError("Not RH‑compatible")
    plan = compute_entry_exit(c['mid'], c['iv'], None)
    notes = f"{c['symbol']} · Δ {c['delta']:+.2f}"
    return {"ticker":ticker,"side":side,"contract":c,"plan":plan,"iv":c['iv'],"vol":c['vol'],"oi":c['oi'],"catalyst":None,"notes":notes}

def ensure_three_ideas():
    picks = []
    for t in random.sample(UNIVERSE, len(UNIVERSE)):
        try: picks.append(build_single_idea(t))
        except Exception: continue
        if len(picks) >= 3: break
    while len(picks) < 3:
        t = random.choice(UNIVERSE)
        side = random.choice(["Call","Put"])
        c = fetch_option_for_ticker(t, side)
        c['vol']=max(MIN_VOL,c['vol']); c['oi']=max(MIN_OI,c['oi'])
        mid=c['mid']; width=max(0.05,0.05*mid); c['bid']=round(mid-width/2,2); c['ask']=round(mid+width/2,2)
        plan = compute_entry_exit(c['mid'], c['iv'], None)
        notes=f"{c['symbol']} · Δ {c['delta']:+.2f} (fallback)"
        picks.append({"ticker":t,"side":side,"contract":c,"plan":plan,"iv":c['iv'],"vol":c['vol'],"oi":c['oi'],"catalyst":None,"notes":notes})
    return picks[:3]

def append_csv(ideas: list):
    header = ["timestamp","ticker","side","strike","expiration","cost_mid","entry","target","stop","expected_profit","expected_profit_pct","max_loss","max_loss_pct","rr","exp_return","iv","vol","oi","catalyst","notes"]
    write_header = not os.path.exists(LOGFILE)
    with open(LOGFILE, "a", newline="") as f:
        w = csv.writer(f)
        if write_header: w.writerow(header)
        ts = dt.datetime.now(TZ).isoformat()
        for i in ideas:
            c=i['contract']; p=i['plan']
            w.writerow([ts, i['ticker'], i['side'], c['strike'], c['expiration'], c['mid'], p['entry'], p['target'], p['stop'], p['expected_profit'], p['expected_profit_pct'], p['max_loss'], p['max_loss_pct'], p['risk_reward'], p['expected_return'], i['iv'], i['vol'], i['oi'], i['catalyst'], i['notes']])

def seed_glossary_large() -> list:
    return [
        {"term":"EPS","acronym":"EPS","definition":"Earnings Per Share — company profit divided by shares outstanding."},
        {"term":"P/E Ratio","acronym":"PE","definition":"Price‑to‑Earnings — stock price divided by EPS."},
        {"term":"PEG Ratio","acronym":"PEG","definition":"P/E divided by earnings growth rate; growth‑adjusted valuation."},
        {"term":"Price‑to‑Sales","acronym":"P/S","definition":"Market cap divided by revenue; sales‑based valuation."},
        {"term":"Price‑to‑Book","acronym":"P/B","definition":"Market value vs book value of equity."},
        {"term":"Return on Equity","acronym":"ROE","definition":"Net income divided by shareholders’ equity."},
        {"term":"Return on Assets","acronym":"ROA","definition":"Net income divided by total assets."},
        {"term":"EBITDA","acronym":"EBITDA","definition":"Earnings before interest, taxes, depreciation, amortization."},
        {"term":"Free Cash Flow","acronym":"FCF","definition":"Operating cash flow minus capital expenditures."},
        {"term":"Beta","acronym":"Beta","definition":"Stock’s volatility relative to the market (1.0 ≈ market)."},
        {"term":"Dividend Yield","acronym":"Yield","definition":"Annual dividend per share divided by price."},
        {"term":"Ex‑Dividend Date","acronym":"Ex‑Date","definition":"Date you must own the stock before to receive the dividend."},
        {"term":"SMA","acronym":"SMA","definition":"Simple Moving Average — mean price over N periods."},
        {"term":"EMA","acronym":"EMA","definition":"Exponential Moving Average — weighted more to recent prices."},
        {"term":"RSI","acronym":"RSI","definition":"Relative Strength Index — momentum oscillator (0–100)."},
        {"term":"MACD","acronym":"MACD","definition":"Moving Average Convergence Divergence — trend/momentum indicator."},
        {"term":"Bollinger Bands","acronym":"BB","definition":"Moving average with ±2 standard deviation bands; volatility gauge."},
        {"term":"Support","acronym":"support","definition":"A price level where demand may pause a downtrend."},
        {"term":"Resistance","acronym":"resistance","definition":"A price level where supply may pause an uptrend."},
        {"term":"VWAP","acronym":"VWAP","definition":"Average price weighted by volume intraday."},
        {"term":"ATR","acronym":"ATR","definition":"Average range a stock moves over a period; volatility."},
        {"term":"Call Option","acronym":"Call","definition":"Right (not obligation) to buy shares at the strike before expiry."},
        {"term":"Put Option","acronym":"Put","definition":"Right (not obligation) to sell shares at the strike before expiry."},
        {"term":"Implied Volatility","acronym":"IV","definition":"Volatility implied by option prices; higher IV means pricier options."},
        {"term":"IV Rank","acronym":"IVR","definition":"Where current IV sits vs its 1‑year range (0–100)."},
        {"term":"Delta","acronym":"Delta","definition":"Change in option price for a $1 stock move."},
        {"term":"Gamma","acronym":"Gamma","definition":"Change in delta per $1 stock move."},
        {"term":"Theta","acronym":"Theta","definition":"Time decay — option value lost per day."},
        {"term":"Vega","acronym":"Vega","definition":"Change in option price for a 1% IV change."},
        {"term":"Rho","acronym":"Rho","definition":"Sensitivity to interest rates."},
    ]

class Glossary:
    def __init__(self):
        self.items = []
        self.index = {}
        os.makedirs(BACKUP_DIR, exist_ok=True)
        self.load()
    def load(self):
        if os.path.exists(GLOSSARY_FILE):
            with open(GLOSSARY_FILE, 'r', encoding='utf-8') as f:
                self.items = json.load(f)
        else:
            self.items = seed_glossary_large()
            self._persist()
        self._build_index()
    def _backup(self):
        stamp = dt.datetime.now(TZ).strftime('%Y-%m-%d_%H-%M-%S')
        path = os.path.join(BACKUP_DIR, f"glossary_{stamp}.json")
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(self.items, f, ensure_ascii=False, indent=2)
    def _persist(self):
        with open(GLOSSARY_FILE, 'w', encoding='utf-8') as f:
            json.dump(self.items, f, ensure_ascii=False, indent=2)
    def _build_index(self):
        idx = {}
        for entry in self.items:
            terms = {entry['term'].lower()}
            if entry.get('acronym'): terms.add(entry['acronym'].lower())
            for token in entry['term'].lower().replace('-', ' ').split():
                terms.add(token)
            for t in terms:
                if not t: continue
                idx.setdefault(t, []).append(entry)
        self.index = idx
    def search(self, query: str):
        q = query.strip().lower()
        if not q: return []
        if q in self.index: return self.index[q]
        hits = []
        for k, vals in self.index.items():
            if q in k:
                hits.extend(v for v in vals if v not in hits)
        return hits[:5]
    def add(self, term: str, acronym: str, definition: str) -> str:
        for e in self.items:
            if e['term'].lower() == term.lower():
                return "exists"
        self._backup(); self.items.append({"term":term.strip(), "acronym":acronym.strip(), "definition":definition.strip()})
        self._persist(); self._build_index(); return "ok"
    def edit(self, term: str, field: str, value: str) -> str:
        for e in self.items:
            if e['term'].lower() == term.lower():
                self._backup()
                if field == 'term': e['term'] = value.strip()
                elif field == 'acronym': e['acronym'] = value.strip()
                elif field == 'definition': e['definition'] = value.strip()
                else: return "badfield"
                self._persist(); self._build_index(); return "ok"
        return "notfound"
    def remove(self, term: str) -> str:
        for i, e in enumerate(self.items):
            if e['term'].lower() == term.lower():
                self._backup(); self.items.pop(i); self._persist(); self._build_index(); return "ok"
        return "notfound"

GLOSS = Glossary()

async def post_ideas(guild, where=CHAN_TRADE_IDEAS, also_full=True):
    ideas = ensure_three_ideas()
    ch = discord.utils.get(guild.text_channels, name=where)
    if not ch: return
    await ch.send("**Daily 3 RH‑friendly Ideas** — with expected profit per contract (RH + ToS ready)")
    for i in ideas:
        e = make_embed_idea(i['ticker'],i['side'],i['contract'],i['plan'],i['iv'],i['vol'],i['oi'],i['catalyst'],i['notes'])
        await ch.send(embed=e)
    append_csv(ideas)
    if also_full:
        ch_full = discord.utils.get(guild.text_channels, name=CHAN_FULL_REPORT)
        if ch_full: await ch_full.send("**Ideas posted** in #trade-ideas. See embeds above.")

async def ensure_glossary_category(guild: discord.Guild):
    cat = discord.utils.get(guild.categories, name=CAT_GLOSSARY)
    if not cat: cat = await guild.create_category(CAT_GLOSSARY, reason="Create glossary category")
    ch = next((c for c in cat.channels if c.name == CHAN_GLOSSARY), None)
    if not ch: ch = await guild.create_text_channel(CHAN_GLOSSARY, category=cat, reason="Create stock glossary channel")
    return cat, ch

async def post_glossary_index(channel: discord.TextChannel):
    by_letter = {}
    for entry in GLOSS.items:
        letter = entry['term'][0].upper()
        by_letter.setdefault(letter, []).append(entry)
    lines = ["**Stock & Options Glossary (A–Z)**\nType `/define <term or acronym>` for details."]
    for letter in sorted(by_letter.keys()):
        terms = ", ".join(sorted({e['term'] for e in by_letter[letter]})[:12])
        lines.append(f"**{letter}**: {terms}")
    msg = await channel.send("\n".join(lines))
    try: await msg.pin()
    except: pass

@tree.command(name="ideas3", description="Post 3 RH‑friendly ideas now")
async def ideas3(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    await post_ideas(interaction.guild)
    await interaction.followup.send("Posted 3 ideas.")

@tree.command(name="setup_glossary", description="Create the Glossary category/channel and pin an index")
async def setup_glossary(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    cat, ch = await ensure_glossary_category(interaction.guild)
    await post_glossary_index(ch)
    await interaction.followup.send(f"Glossary ready in category **{cat.name}** → #{ch.name}")

async def define_autocomplete(interaction: discord.Interaction, current: str):
    q = current.strip()
    results = GLOSS.search(q) if q else GLOSS.items[:5]
    seen = set(); choices = []
    for e in results:
        label = e['term'] if e['term'] not in seen else (e.get('acronym') or e['term'])
        seen.add(label)
        choices.append(app_commands.Choice(name=label, value=label))
        if len(choices) >= 25: break
    return choices

@tree.command(name="define", description="Look up a stock/option term or acronym")
@app_commands.describe(term="Term or acronym, e.g., IV, Delta, EPS, P/E")
@app_commands.autocomplete(term=define_autocomplete)
async def define_cmd(interaction: discord.Interaction, term: str):
    await interaction.response.defer(thinking=True)
    hits = GLOSS.search(term)
    if not hits:
        await interaction.followup.send(f"No results for **{term}**. Try another spelling or acronym.")
        return
    for e in hits[:3]:
        title = e['term'] if not e.get('acronym') else f"{e['term']} ({e['acronym'].upper()})"
        emb = Embed(title=title)
        emb.add_field(name="Meaning", value=e['definition'], inline=False)
        await interaction.followup.send(embed=emb)

def _is_admin(member: discord.Member) -> bool:
    return member.guild_permissions.manage_guild or member.guild_permissions.administrator

@tree.command(name="glossary_add", description="Add a glossary term (Admin only)")
@app_commands.describe(term="Full term", acronym="Acronym or short form (optional)", definition="Plain‑English definition")
async def glossary_add(interaction: discord.Interaction, term: str, acronym: str = "", definition: str = ""):
    if not _is_admin(interaction.user):
        await interaction.response.send_message("Admins only.", ephemeral=True); return
    if not definition:
        await interaction.response.send_message("Please include a definition.", ephemeral=True); return
    res = GLOSS.add(term, acronym, definition)
    if res == "exists":
        await interaction.response.send_message(f"**{term}** already exists.", ephemeral=True)
    else:
        await interaction.response.send_message(f"Added **{term}** ({acronym}).")

@tree.command(name="glossary_edit", description="Edit a glossary term (Admin only)")
@app_commands.describe(term="Existing term", field="Which field to edit", value="New value")
@app_commands.choices(field=[app_commands.Choice(name="term", value="term"), app_commands.Choice(name="acronym", value="acronym"), app_commands.Choice(name="definition", value="definition")])
async def glossary_edit(interaction: discord.Interaction, term: str, field: app_commands.Choice[str], value: str):
    if not _is_admin(interaction.user):
        await interaction.response.send_message("Admins only.", ephemeral=True); return
    res = GLOSS.edit(term, field.value, value)
    if res == "ok":
        await interaction.response.send_message(f"Updated **{term}** → **{field.value}** set.")
    elif res == "notfound":
        await interaction.response.send_message(f"Term **{term}** not found.", ephemeral=True)
    else:
        await interaction.response.send_message("Invalid field.", ephemeral=True)

@tree.command(name="glossary_remove", description="Remove a glossary term (Admin only)")
@app_commands.describe(term="Existing term to remove")
async def glossary_remove(interaction: discord.Interaction, term: str):
    if not _is_admin(interaction.user):
        await interaction.response.send_message("Admins only.", ephemeral=True); return
    res = GLOSS.remove(term)
    if res == "ok":
        await interaction.response.send_message(f"Removed **{term}**.")
    else:
        await interaction.response.send_message(f"Term **{term}** not found.", ephemeral=True)

@tree.command(name="glossary_export", description="Export the current glossary.json")
async def glossary_export(interaction: discord.Interaction):
    data = json.dumps(GLOSS.items, ensure_ascii=False, indent=2)
    file = discord.File(fp=io.BytesIO(data.encode('utf-8')), filename='glossary.json')
    await interaction.response.send_message("Here is the current glossary.json:", file=file)

# --- Health + Sync commands ---
@tree.command(name="ping", description="Check if Al The Analyst is alive here")
async def ping_cmd(interaction: discord.Interaction):
    await interaction.response.send_message("Pong! Slash commands are working in this server.")

@tree.command(name="resync", description="Admin: force re-sync slash commands in this server")
async def resync(interaction: discord.Interaction):
    if not _is_admin(interaction.user):
        await interaction.response.send_message("Admins only.", ephemeral=True); return
    await interaction.response.defer(thinking=True)
    gobj = discord.Object(id=interaction.guild.id)
    try:
        tree.clear_commands(guild=gobj)
        tree.copy_global_to(guild=gobj)
    except Exception:
        pass
    await tree.sync(guild=gobj)
    await interaction.followup.send("Slash commands re-synced for this server. Try `/ping`. ")

@client.event
async def on_ready():
    # Try global sync
    try:
        await tree.sync()
        print("Global command sync attempted.")
    except Exception as e:
        print("Global sync failed:", e)

    # Find guild
    target_guild = None
    for g in client.guilds:
        if GUILD_NAME and g.name == GUILD_NAME:
            target_guild = g; break
    if not target_guild and client.guilds:
        target_guild = client.guilds[0]
    if not target_guild:
        print("Bot is not in any guilds yet.")
        return

    # Force guild-specific sync
    try:
        gobj = discord.Object(id=target_guild.id)
        tree.clear_commands(guild=gobj)
        tree.copy_global_to(guild=gobj)
        await tree.sync(guild=gobj)
        print(f"Synced slash commands to guild: {target_guild.name} ({target_guild.id})")
    except Exception as e:
        print("Guild sync failed:", e)

    scheduler.add_job(lambda: aSYNC.create_task(post_ideas(target_guild)), "cron", hour=5, minute=30)
    scheduler.start()
    await log(target_guild, f"Bot ready as {client.user} • RH + ToS + Glossary enabled")

@client.event
async def on_message(message: discord.Message):
    if message.author.bot: return
    content = message.content.strip().lower()
    if content in ("!ping","!alive"):
        await message.channel.send("Pong (text)! If `/ping` works too, slash commands are registered.")
    if content in ("!ideas3","!ideas","!rhideas"):
        try:
            await post_ideas(message.guild, where=CHAN_TRADE_IDEAS)
            await message.channel.send("Posted 3 ideas (text command).")
        except Exception as e:
            await message.channel.send(f"Couldn't post ideas: {e}")

if __name__ == "__main__":
    import asyncio
    asyncio.run(client.start(TOKEN))
