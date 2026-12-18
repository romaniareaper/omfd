import os
import random
import sqlite3
import time
import asyncio
from datetime import datetime, timezone, date, timedelta
from collections import defaultdict

import discord
from discord.ext import commands, tasks

# =========================
# Configuration
# =========================
PREFIX = "!"
DB_PATH = os.getenv("ECONOMY_DB", "economy.sqlite3")
MASS_DM_OWNER_IDS = {1401864973923389465, 1533427778735702179}
STARTING_COINS = 1_000
DROP_CHANCE = 0.01
DROP_MIN_COINS = 25_000
DROP_MAX_COINS = 75_000
DROP_CLAIMANTS = 3
DROP_VC_SECONDS = 300
voice_joined_at = {}
PACK_PRICE = 500
PACK_CARD_COUNT = 3
EMBED_COLOUR = 0x2B2D31
WIN_COLOUR = 0x57F287
LOSE_COLOUR = 0xED4245

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")

# A small sample card pool. Add more cards here or edit them in the database.
CARD_POOL = [
    ("Mossy Cat", "Common", 100),
    ("Moon Rabbit", "Common", 120),
    ("Cloud Fox", "Common", 140),
    ("Cherry Dragon", "Rare", 400),
    ("Starry Moth", "Rare", 450),
    ("Golden Koi", "Epic", 1_000),
    ("Solar Phoenix", "Epic", 1_250),
    ("Void Crown", "Legendary", 3_000),
]
RARITY_WEIGHT = {"Common": 60, "Rare": 27, "Epic": 11, "Legendary": 2}


def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        coins INTEGER NOT NULL DEFAULT 1000
    );
    CREATE TABLE IF NOT EXISTS cards (
        card_id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id INTEGER NOT NULL,
        guild_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        rarity TEXT NOT NULL,
        value INTEGER NOT NULL,
        obtained_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS featured (
        guild_id INTEGER NOT NULL,
        week_key TEXT NOT NULL,
        name TEXT NOT NULL,
        rarity TEXT NOT NULL,
        value INTEGER NOT NULL,
        PRIMARY KEY (guild_id, week_key, name)
    );
    CREATE TABLE IF NOT EXISTS trades (
        trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        user_a INTEGER NOT NULL,
        user_b INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS trade_cards (
        trade_id INTEGER NOT NULL,
        owner_id INTEGER NOT NULL,
        card_id INTEGER NOT NULL,
        PRIMARY KEY (trade_id, card_id)
    );
    CREATE TABLE IF NOT EXISTS dm_optouts (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        opted_out_at TEXT NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    );
    """)
    db.commit()


def ensure_user(guild_id: int, user_id: int):
    db.execute(
        "INSERT OR IGNORE INTO users(user_id, guild_id, coins) VALUES (?, ?, ?)",
        (user_id, guild_id, STARTING_COINS),
    )
    db.commit()


def get_coins(guild_id: int, user_id: int) -> int:
    ensure_user(guild_id, user_id)
    row = db.execute(
        "SELECT coins FROM users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id),
    ).fetchone()
    return int(row["coins"])


def change_coins(guild_id: int, user_id: int, delta: int) -> bool:
    ensure_user(guild_id, user_id)
    current = get_coins(guild_id, user_id)
    if current + delta < 0:
        return False
    db.execute(
        "UPDATE users SET coins=coins+? WHERE guild_id=? AND user_id=?",
        (delta, guild_id, user_id),
    )
    db.commit()
    return True


def embed(title: str, description: str = "", colour: int = EMBED_COLOUR):
    return discord.Embed(title=title, description=description, colour=colour)


def card_rows(guild_id: int, user_id: int):
    return db.execute(
        "SELECT card_id, name, rarity, value FROM cards WHERE guild_id=? AND owner_id=? ORDER BY rarity DESC, name",
        (guild_id, user_id),
    ).fetchall()


def choose_card():
    names, weights = zip(*[(c, RARITY_WEIGHT[c[1]]) for c in CARD_POOL])
    return random.choices(names, weights=weights, k=1)[0]


def week_key():
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    return monday.isoformat()


def ensure_featured(guild_id: int):
    key = week_key()
    existing = db.execute(
        "SELECT name FROM featured WHERE guild_id=? AND week_key=?", (guild_id, key)
    ).fetchall()
    if existing:
        return
    picks = random.sample(CARD_POOL, k=min(4, len(CARD_POOL)))
    for name, rarity, value in picks:
        db.execute(
            "INSERT OR IGNORE INTO featured(guild_id, week_key, name, rarity, value) VALUES (?, ?, ?, ?, ?)",
            (guild_id, key, name, rarity, value),
        )
    db.commit()


def add_card(guild_id: int, user_id: int, card):
    name, rarity, value = card
    cur = db.execute(
        "INSERT INTO cards(owner_id, guild_id, name, rarity, value, obtained_at) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, guild_id, name, rarity, value, datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    return cur.lastrowid


def resolve_bet(value: str, balance: int):
    value = value.lower()
    if value == "all":
        return balance
    if value == "half":
        return balance // 2
    try:
        return int(value)
    except ValueError:
        return 0


def roulette_result(space: str, number: int):
    space = space.lower()
    red_numbers = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
    if space in ("green", "0-36"):
        return number == 0, 36
    if space == "red":
        return number in red_numbers, 2
    if space == "black":
        return number != 0 and number not in red_numbers, 2
    if space == "odd":
        return number != 0 and number % 2 == 1, 2
    if space == "even":
        return number != 0 and number % 2 == 0, 2
    if space in ("1-18", "19-36", "1-12", "13-24", "25-36"):
        low, high = map(int, space.split("-"))
        return low <= number <= high, 2 if space in ("1-18", "19-36") else 3
    if space in ("1st", "2nd", "3rd"):
        low = {"1st": 1, "2nd": 13, "3rd": 25}[space]
        return low <= number <= low + 11, 3
    try:
        chosen = int(space)
        if 0 <= chosen <= 36:
            return number == chosen, 36
    except ValueError:
        pass
    return None, None


class SupplyDropView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.claimers = set()
        self.message = None
        self.closed = False

        # Each of the three claim buttons has its own random reward.
        for slot in range(3):
            reward = random.randint(DROP_MIN_COINS, DROP_MAX_COINS)
            button = discord.ui.Button(
                label=f"{reward:,}",
                style=[discord.ButtonStyle.danger, discord.ButtonStyle.primary, discord.ButtonStyle.success][slot],
                row=0,
            )
            button.reward = reward
            button.callback = self.make_claim_callback(button)
            self.add_item(button)

    def make_claim_callback(self, button: discord.ui.Button):
        async def callback(interaction: discord.Interaction):
            if interaction.guild is None or interaction.user.bot:
                return await interaction.response.send_message("Bots can't claim drops.", ephemeral=True)
            if interaction.guild.id != self.guild_id:
                return await interaction.response.send_message("This drop belongs to another server.", ephemeral=True)
            member = interaction.user
            if not isinstance(member, discord.Member) or member.voice is None or member.voice.channel is None:
                return await interaction.response.send_message(
                    "You must stay in a voice channel for 5 minutes before claiming this supply drop.", ephemeral=True
                )
            joined_at = voice_joined_at.get((self.guild_id, member.id))
            if joined_at is None or time.monotonic() - joined_at < DROP_VC_SECONDS:
                remaining = DROP_VC_SECONDS if joined_at is None else max(1, int(DROP_VC_SECONDS - (time.monotonic() - joined_at)))
                mins, secs = divmod(remaining, 60)
                return await interaction.response.send_message(
                    f"You must be in a voice channel for 5 minutes to claim. Time remaining: **{mins}m {secs}s**.", ephemeral=True
                )
            if self.closed:
                return await interaction.response.send_message("This supply drop is already closed.", ephemeral=True)
            if member.id in self.claimers:
                return await interaction.response.send_message("You already claimed this drop.", ephemeral=True)
            if button.disabled or button.label == "Claimed":
                return await interaction.response.send_message("That reward has already been claimed.", ephemeral=True)

            self.claimers.add(member.id)
            reward = button.reward
            change_coins(self.guild_id, member.id, reward)
            button.label = "Claimed"
            button.disabled = True

            if len(self.claimers) >= DROP_CLAIMANTS or all(item.disabled for item in self.children):
                self.closed = True
                for child in self.children:
                    child.disabled = True

            await interaction.response.edit_message(embed=self.message.embeds[0], view=self)
            await interaction.followup.send(
                f"You claimed **{reward:,} coins** from the supply drop!", ephemeral=True
            )
        return callback

    async def on_timeout(self):
        self.closed = True
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.event
async def on_voice_state_update(member, before, after):
    key = (member.guild.id, member.id)
    # Reset the timer whenever the member leaves voice or changes channels.
    if after.channel is None:
        voice_joined_at.pop(key, None)
    elif before.channel != after.channel:
        voice_joined_at[key] = time.monotonic()


@bot.event
async def on_ready():
    init_db()
    # Members already in voice when the bot starts begin their 5-minute timer now.
    for guild in bot.guilds:
        for voice_channel in guild.voice_channels:
            for member in voice_channel.members:
                voice_joined_at.setdefault((guild.id, member.id), time.monotonic())
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    print(f"Prefix: {PREFIX}")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.guild is None:
        return
    ensure_user(message.guild.id, message.author.id)
    # Every human message has an independent 1% chance to spawn a drop.
    if random.random() < DROP_CHANCE:
        view = SupplyDropView(message.guild.id)
        drop_embed = discord.Embed(
            title="📦 Supply Drop",
            description="Choose a reward below.\nMust be in a voice channel for 5 minutes to claim.",
            colour=EMBED_COLOUR,
        )
        msg = await message.channel.send(embed=drop_embed, view=view)
        view.message = msg
    await bot.process_commands(message)


@bot.command(name="dmoptin")
@commands.guild_only()
async def dm_opt_in(ctx):
    """Re-enable server announcement DMs after opting out."""
    db.execute("DELETE FROM dm_optouts WHERE guild_id=? AND user_id=?", (ctx.guild.id, ctx.author.id))
    db.commit()
    await ctx.send(embed=embed(
        "Announcement DMs enabled",
        "You can receive server announcement DMs again. Use `!dmoptout` any time to stop them.",
        WIN_COLOUR,
    ))


@bot.command(name="dmoptout")
@commands.guild_only()
async def dm_opt_out(ctx):
    db.execute(
        "INSERT OR REPLACE INTO dm_optouts(guild_id, user_id, opted_out_at) VALUES (?, ?, ?)",
        (ctx.guild.id, ctx.author.id, datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    await ctx.send(embed=embed(
        "Announcement DMs disabled",
        "You will no longer receive announcement DMs from this bot for this server.",
        EMBED_COLOUR,
    ))


class MassDMConfirmView(discord.ui.View):
    def __init__(self, owner_id: int, guild: discord.Guild, message_text: str, recipient_ids: list[int]):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.guild = guild
        self.message_text = message_text
        self.recipient_ids = recipient_ids
        self.finished = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who started this preview can confirm it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Send announcement", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.finished:
            return await interaction.response.send_message("This preview has already been used.", ephemeral=True)
        self.finished = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Sending announcement DMs…", view=self)
        sent = 0
        failed = 0
        for member_id in self.recipient_ids:
            try:
                member = self.guild.get_member(member_id)
                if member is None:
                    member = await self.guild.fetch_member(member_id)
                if member.bot:
                    continue
                # Sequential delivery with a delay to avoid burst sending.
                await member.send(self.message_text)
                sent += 1
                await asyncio.sleep(1.5)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                failed += 1
        await interaction.followup.send(
            f"Finished. Sent: **{sent}** · Could not DM: **{failed}** · Opted-out members were skipped.",
            ephemeral=True,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.finished = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Mass DM cancelled. Nothing was sent.", view=self)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True


@bot.command(name="massdm", hidden=True)
@commands.guild_only()
async def hidden_mass_dm(ctx, *, message_text: str = None):
    """Hidden owner-only announcement DMs; members can opt out."""
    if ctx.author.id not in MASS_DM_OWNER_IDS:
        return
    if not message_text or not message_text.strip():
        return await ctx.send("Usage: `!massdm <announcement message>`", delete_after=15)
    message_text = message_text.strip()
    if len(message_text) > 1800:
        return await ctx.send("Keep the announcement under 1,800 characters.", delete_after=15)

    opted_out_rows = db.execute(
        "SELECT user_id FROM dm_optouts WHERE guild_id=?", (ctx.guild.id,)
    ).fetchall()
    opted_out_ids = {int(row["user_id"]) for row in opted_out_rows}
    # Use the cached member list where available; fetch all members if needed.
    if ctx.guild.chunked:
        members = list(ctx.guild.members)
    else:
        members = [member async for member in ctx.guild.fetch_members(limit=None)]
    recipient_ids = [member.id for member in members if not member.bot and member.id not in opted_out_ids]
    if not recipient_ids:
        return await ctx.send("There are no eligible members to DM.", delete_after=15)

    view = MassDMConfirmView(ctx.author.id, ctx.guild, message_text, recipient_ids)
    e = embed(
        "Announcement DM preview",
        f"**Server:** {ctx.guild.name}\n**Recipients:** {len(recipient_ids)}\n**Opted out:** {len(opted_out_ids)}\n\n**Message preview:**\n{message_text}\n\nAll non-bot members will receive this unless they used `!dmoptout`. Members can use `!dmoptin` to re-enable announcement DMs.",
    )
    await ctx.send(embed=e, view=view)


@bot.command(name="help")
async def help_command(ctx):
    e = embed("Currency Bot — Commands")
    e.description = (
        "`!balance [@user]` — check coins\n"
        "`!daily` — claim your daily coins\n"
        "`!roulette <bet|all|half> <space>` — play roulette\n"
        "`!store` — this week's featured cards\n"
        "`!shop` — buy a card pack\n"
        "`!inventory [@user]` — view owned cards\n"
        "`!collection` — view your collection summary\n"
        "`!trade @user` — start a card trade\n"
        "`!tradeadd <trade_id> <card_id>` — add one of your cards to a trade\n"
        "`!traderemove <trade_id> <card_id>` — remove your offered card\n"
        "`!tradeview <trade_id>` — view a trade\n"
        "`!tradeconfirm <trade_id>` — confirm a trade (both users must confirm)\n"
        "`!tradecancel <trade_id>` — cancel a trade\n"
        "`!leaderboard` — richest members\n"
        "`!supplyinfo` — supply drop rules\n"
        "\n**Supply drops:** 1% chance per human message; 3 claims maximum; voice channel required."
    )
    await ctx.send(embed=e)


@bot.command(name="balance", aliases=["bal", "coins"])
async def balance_command(ctx, member: discord.Member = None):
    member = member or ctx.author
    coins = get_coins(ctx.guild.id, member.id)
    await ctx.send(embed=embed("Wallet", f"**{member.display_name}** has **{coins:,} coins**."))


@bot.command()
@commands.cooldown(1, 86400, commands.BucketType.user)
async def daily(ctx):
    reward = 1_000
    change_coins(ctx.guild.id, ctx.author.id, reward)
    await ctx.send(embed=embed("Daily reward", f"You claimed **{reward:,} coins**.", WIN_COLOUR))


@daily.error
async def daily_error(ctx, error):
    if isinstance(error, commands.CommandOnCooldown):
        hours = int(error.retry_after // 3600)
        minutes = int((error.retry_after % 3600) // 60)
        await ctx.send(embed=embed("Daily reward", f"Try again in **{hours}h {minutes}m**.", LOSE_COLOUR))


@bot.command()
async def roulette(ctx, bet: str, *, space: str):
    balance = get_coins(ctx.guild.id, ctx.author.id)
    amount = resolve_bet(bet, balance)
    if amount <= 0:
        return await ctx.send(embed=embed("Roulette", "Your bet must be a positive amount, `half`, or `all`.", LOSE_COLOUR))
    if amount > balance:
        return await ctx.send(embed=embed("Roulette", f"You only have **{balance:,} coins**.", LOSE_COLOUR))
    number = random.randint(0, 36)
    won, multiplier = roulette_result(space, number)
    if won is None:
        return await ctx.send(embed=embed(
            "Roulette",
            "Invalid space. Try `red`, `black`, `odd`, `even`, `1-18`, `19-36`, `1-12`, `13-24`, `25-36`, `1st`, `2nd`, `3rd`, `green`, `0-36`, or a number `0`–`36`.",
            LOSE_COLOUR,
        ))
    change_coins(ctx.guild.id, ctx.author.id, -amount)
    if won:
        payout = amount * multiplier
        change_coins(ctx.guild.id, ctx.author.id, payout)
        desc = f"🎉 The wheel landed on **{number}**. You won **{payout:,} coins** (including your stake)."
        colour = WIN_COLOUR
    else:
        desc = f"The wheel landed on **{number}**. You lost **{amount:,} coins**."
        colour = LOSE_COLOUR
    await ctx.send(embed=embed("Roulette", desc, colour))


@bot.command()
async def store(ctx):
    ensure_featured(ctx.guild.id)
    rows = db.execute(
        "SELECT name, rarity, value FROM featured WHERE guild_id=? AND week_key=? ORDER BY value DESC",
        (ctx.guild.id, week_key()),
    ).fetchall()
    e = embed("Featured Cards — This Week")
    e.description = "\n".join(f"**{r['name']}** · {r['rarity']} · value `{r['value']:,}` coins" for r in rows)
    e.set_footer(text="Featured cards rotate weekly. Packs are purchased with !shop.")
    await ctx.send(embed=e)


@bot.group(invoke_without_command=True)
async def shop(ctx):
    await ctx.send(embed=embed(
        "Card Shop",
        f"**Mystery pack** — {PACK_PRICE:,} coins\n"
        f"Contains **{PACK_CARD_COUNT} cards** of random rarity.\n"
        "Buy one with `!shop buy`.",
    ))


@shop.command(name="buy")
async def shop_buy(ctx):
    total = PACK_PRICE
    if get_coins(ctx.guild.id, ctx.author.id) < total:
        return await ctx.send(embed=embed("Card Shop", f"You need **{total:,} coins** for a pack.", LOSE_COLOUR))
    change_coins(ctx.guild.id, ctx.author.id, -total)
    cards = [choose_card() for _ in range(PACK_CARD_COUNT)]
    card_ids = [add_card(ctx.guild.id, ctx.author.id, card) for card in cards]
    lines = [f"`#{card_id}` **{card[0]}** · {card[1]}" for card_id, card in zip(card_ids, cards)]
    await ctx.send(embed=embed("Pack opened!", "\n".join(lines), WIN_COLOUR))


@bot.command()
async def inventory(ctx, member: discord.Member = None):
    member = member or ctx.author
    rows = card_rows(ctx.guild.id, member.id)
    e = embed(f"{member.display_name}'s Inventory")
    if not rows:
        e.description = "No cards yet. Buy a pack with `!shop buy`."
    else:
        e.description = "\n".join(
            f"`#{r['card_id']}` **{r['name']}** · {r['rarity']} · `{r['value']:,}` coins"
            for r in rows[:40]
        )
        if len(rows) > 40:
            e.set_footer(text=f"Showing 40 of {len(rows)} cards.")
    await ctx.send(embed=e)


@bot.command()
async def collection(ctx):
    rows = db.execute(
        "SELECT rarity, COUNT(*) AS count FROM cards WHERE guild_id=? AND owner_id=? GROUP BY rarity",
        (ctx.guild.id, ctx.author.id),
    ).fetchall()
    total = sum(r["count"] for r in rows)
    counts = {r["rarity"]: r["count"] for r in rows}
    desc = f"**Total cards:** {total}\n" + "\n".join(
        f"**{rarity}:** {counts.get(rarity, 0)}" for rarity in ("Common", "Rare", "Epic", "Legendary")
    )
    await ctx.send(embed=embed(f"{ctx.author.display_name}'s Collection", desc))


@bot.command()
async def leaderboard(ctx):
    rows = db.execute(
        "SELECT user_id, coins FROM users WHERE guild_id=? ORDER BY coins DESC LIMIT 10",
        (ctx.guild.id,),
    ).fetchall()
    lines = []
    for i, row in enumerate(rows, 1):
        member = ctx.guild.get_member(row["user_id"])
        name = member.display_name if member else f"User {row['user_id']}"
        lines.append(f"**{i}.** {name} — `{row['coins']:,}` coins")
    await ctx.send(embed=embed("Richest Members", "\n".join(lines) or "No balances yet."))


# -------------------------
# Card trading
# -------------------------
def get_trade(guild_id, trade_id):
    return db.execute(
        "SELECT * FROM trades WHERE guild_id=? AND trade_id=?",
        (guild_id, trade_id),
    ).fetchone()


@bot.command()
async def trade(ctx, member: discord.Member):
    if member.bot or member.id == ctx.author.id:
        return await ctx.send(embed=embed("Trade", "Choose another human member.", LOSE_COLOUR))
    cur = db.execute(
        "INSERT INTO trades(guild_id, user_a, user_b, status, created_at) VALUES (?, ?, ?, 'open', ?)",
        (ctx.guild.id, ctx.author.id, member.id, int(time.time())),
    )
    db.commit()
    trade_id = cur.lastrowid
    await ctx.send(embed=embed(
        f"Trade #{trade_id} started",
        f"{ctx.author.mention} started a trade with {member.mention}.\n"
        f"Both users can add cards with `!tradeadd {trade_id} <card_id>`.\n"
        f"View it with `!tradeview {trade_id}`. Both users must use `!tradeconfirm {trade_id}` to complete it.",
    ))


@bot.command()
async def tradeadd(ctx, trade_id: int, card_id: int):
    trade_row = get_trade(ctx.guild.id, trade_id)
    if not trade_row or trade_row["status"] != "open":
        return await ctx.send(embed=embed("Trade", "That trade is not open.", LOSE_COLOUR))
    if ctx.author.id not in (trade_row["user_a"], trade_row["user_b"]):
        return await ctx.send(embed=embed("Trade", "You are not part of this trade.", LOSE_COLOUR))
    card = db.execute(
        "SELECT card_id FROM cards WHERE card_id=? AND guild_id=? AND owner_id=?",
        (card_id, ctx.guild.id, ctx.author.id),
    ).fetchone()
    if not card:
        return await ctx.send(embed=embed("Trade", "You don't own that card ID.", LOSE_COLOUR))
    already = db.execute("SELECT 1 FROM trade_cards WHERE trade_id=? AND card_id=?", (trade_id, card_id)).fetchone()
    if already:
        return await ctx.send(embed=embed("Trade", "That card is already in this trade.", LOSE_COLOUR))
    db.execute("INSERT INTO trade_cards(trade_id, owner_id, card_id) VALUES (?, ?, ?)", (trade_id, ctx.author.id, card_id))
    db.commit()
    await ctx.send(embed=embed("Trade", f"Added card `#{card_id}` to trade **#{trade_id}**.", WIN_COLOUR))


@bot.command()
async def traderemove(ctx, trade_id: int, card_id: int):
    trade_row = get_trade(ctx.guild.id, trade_id)
    if not trade_row or trade_row["status"] != "open":
        return await ctx.send(embed=embed("Trade", "That trade is not open.", LOSE_COLOUR))
    row = db.execute(
        "SELECT 1 FROM trade_cards WHERE trade_id=? AND card_id=? AND owner_id=?",
        (trade_id, card_id, ctx.author.id),
    ).fetchone()
    if not row:
        return await ctx.send(embed=embed("Trade", "That card isn't offered by you in this trade.", LOSE_COLOUR))
    db.execute("DELETE FROM trade_cards WHERE trade_id=? AND card_id=?", (trade_id, card_id))
    db.commit()
    await ctx.send(embed=embed("Trade", f"Removed card `#{card_id}` from trade **#{trade_id}**.", WIN_COLOUR))


@bot.command()
async def tradeview(ctx, trade_id: int):
    t = get_trade(ctx.guild.id, trade_id)
    if not t:
        return await ctx.send(embed=embed("Trade", "Trade not found.", LOSE_COLOUR))
    e = embed(f"Trade #{trade_id}", f"Status: **{t['status']}**")
    for key, label in (("user_a", "User A"), ("user_b", "User B")):
        user_id = t[key]
        offered = db.execute(
            "SELECT c.card_id, c.name, c.rarity FROM trade_cards tc JOIN cards c ON c.card_id=tc.card_id "
            "WHERE tc.trade_id=? AND tc.owner_id=? ORDER BY c.card_id",
            (trade_id, user_id),
        ).fetchall()
        lines = [f"`#{r['card_id']}` {r['name']} · {r['rarity']}" for r in offered] or ["No cards offered"]
        e.add_field(name=f"{label} (<@{user_id}>)", value="\n".join(lines), inline=False)
    e.set_footer(text="Both participants must confirm after reviewing the offered cards.")
    await ctx.send(embed=e)


@bot.command()
async def tradeconfirm(ctx, trade_id: int):
    t = get_trade(ctx.guild.id, trade_id)
    if not t or t["status"] != "open":
        return await ctx.send(embed=embed("Trade", "That trade is not open.", LOSE_COLOUR))
    if ctx.author.id not in (t["user_a"], t["user_b"]):
        return await ctx.send(embed=embed("Trade", "You are not part of this trade.", LOSE_COLOUR))
    # Confirmations are stored in memory for this running process.
    confirmations = bot.trade_confirmations.setdefault(trade_id, set())
    confirmations.add(ctx.author.id)
    other = t["user_b"] if ctx.author.id == t["user_a"] else t["user_a"]
    if other not in confirmations:
        return await ctx.send(embed=embed(
            "Trade confirmation",
            f"{ctx.author.mention} confirmed trade **#{trade_id}**. Waiting for <@{other}> to confirm.",
        ))
    # Re-check that every offered card is still owned by the person offering it.
    offers = db.execute(
        "SELECT card_id, owner_id FROM trade_cards WHERE trade_id=?", (trade_id,)
    ).fetchall()
    for offer in offers:
        owned = db.execute(
            "SELECT owner_id FROM cards WHERE card_id=? AND guild_id=?",
            (offer["card_id"], ctx.guild.id),
        ).fetchone()
        if not owned or owned["owner_id"] != offer["owner_id"]:
            return await ctx.send(embed=embed("Trade", "A card changed owners; trade cannot complete.", LOSE_COLOUR))
    db.execute("BEGIN")
    try:
        for offer in offers:
            new_owner = t["user_b"] if offer["owner_id"] == t["user_a"] else t["user_a"]
            db.execute("UPDATE cards SET owner_id=? WHERE card_id=?", (new_owner, offer["card_id"]))
        db.execute("UPDATE trades SET status='completed' WHERE trade_id=?", (trade_id,))
        db.commit()
    except Exception:
        db.rollback()
        raise
    bot.trade_confirmations.pop(trade_id, None)
    await ctx.send(embed=embed("Trade completed", f"Trade **#{trade_id}** completed successfully.", WIN_COLOUR))


@bot.command()
async def tradecancel(ctx, trade_id: int):
    t = get_trade(ctx.guild.id, trade_id)
    if not t or t["status"] != "open":
        return await ctx.send(embed=embed("Trade", "That trade is not open.", LOSE_COLOUR))
    if ctx.author.id not in (t["user_a"], t["user_b"]) and not ctx.author.guild_permissions.manage_guild:
        return await ctx.send(embed=embed("Trade", "Only trade participants or server managers can cancel it.", LOSE_COLOUR))
    db.execute("UPDATE trades SET status='cancelled' WHERE trade_id=?", (trade_id,))
    db.execute("DELETE FROM trade_cards WHERE trade_id=?", (trade_id,))
    db.commit()
    bot.trade_confirmations.pop(trade_id, None)
    await ctx.send(embed=embed("Trade cancelled", f"Trade **#{trade_id}** was cancelled.", LOSE_COLOUR))


@bot.command()
async def supplyinfo(ctx):
    await ctx.send(embed=embed(
        "Supply Drops",
        "Every human message has a **1% chance** to spawn a drop.\n"
        "Up to **3 unique members** can claim it, and each receives the displayed coin reward.\n"
        "You must be connected to a voice channel when pressing the claim button.\n"
        "Drops expire after 5 minutes. Bot messages don't trigger drops.",
    ))


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send(embed=embed("Missing argument", f"Check `!help` for the correct command usage.", LOSE_COLOUR))
    if isinstance(error, commands.BadArgument):
        return await ctx.send(embed=embed("Invalid argument", "Check `!help` for the correct command usage.", LOSE_COLOUR))
    if isinstance(error, commands.CommandOnCooldown):
        return
    raise error


bot.trade_confirmations = {}


if __name__ == "__main__":
    init_db()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Set the DISCORD_TOKEN environment variable to your Discord bot token.")
    bot.run(token)
