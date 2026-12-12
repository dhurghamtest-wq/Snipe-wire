import os
import asyncio
import aiohttp
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = "MTU4MTMyMjIzMTIzNjAwNjExMQ.GBVSj7.sV3wYsaDDZWKYNSQgjoF2EHfCAXNm5Eppy81hE"
PREMIUM_SKU_ID = int(os.getenv("PREMIUM_SKU_ID", "0"))
CHECKOUT_URL = os.getenv("CHECKOUT_URL", "https://discord.com")
DB_PATH = "snipewire.db"

FREE_MAX_TRACKERS = 1
FREE_DELAY_SECONDS = 300
PREMIUM_MAX_TRACKERS = 25


class SnipeWireBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.db: aiosqlite.Connection | None = None
        self.http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self):
        self.db = await aiosqlite.connect(DB_PATH)
        await self.db.execute("""
            CREATE TABLE IF NOT EXISTS premium_users (
                user_id INTEGER PRIMARY KEY,
                source TEXT NOT NULL
            )
        """)
        await self.db.execute("""
            CREATE TABLE IF NOT EXISTS trackers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                asset_id TEXT NOT NULL,
                target_price REAL NOT NULL,
                condition TEXT NOT NULL,
                triggered INTEGER DEFAULT 0,
                ready_at REAL DEFAULT 0
            )
        """)
        await self.db.commit()
        self.http_session = aiohttp.ClientSession()
        self.price_monitor.start()
        await self.tree.sync()

    async def close(self):
        self.price_monitor.cancel()
        if self.http_session:
            await self.http_session.close()
        if self.db:
            await self.db.close()
        await super().close()

    async def is_premium(self, interaction_or_user_id: discord.Interaction | int) -> bool:
        if isinstance(interaction_or_user_id, discord.Interaction):
            user_id = interaction_or_user_id.user.id
            if PREMIUM_SKU_ID and any(
                e.sku_id == PREMIUM_SKU_ID for e in interaction_or_user_id.entitlements
            ):
                return True
        else:
            user_id = interaction_or_user_id

        async with self.db.execute(
            "SELECT 1 FROM premium_users WHERE user_id = ?", (user_id,)
        ) as cursor:
            return await cursor.fetchone() is not None

    async def fetch_live_price(self, asset_id: str) -> float | None:
        url = f"https://api.coingecko.com/api/v3/simple/price?ids={asset_id}&vs_currencies=usd"
        try:
            async with self.http_session.get(url, timeout=10) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                return float(data[asset_id]["usd"])
        except Exception:
            return None

    @tasks.loop(seconds=30)
    async def price_monitor(self):
        async with self.db.execute(
            "SELECT id, user_id, channel_id, asset_id, target_price, condition, ready_at "
            "FROM trackers WHERE triggered = 0"
        ) as cursor:
            rows = await cursor.fetchall()

        if not rows:
            return

        assets = {row[3] for row in rows}
        prices = {}
        for asset in assets:
            price = await self.fetch_live_price(asset)
            if price is not None:
                prices[asset] = price

        now = asyncio.get_running_loop().time()

        for tracker_id, user_id, channel_id, asset_id, target, condition, ready_at in rows:
            current_price = prices.get(asset_id)
            if current_price is None:
                continue

            hit = (
                (condition == "below" and current_price <= target)
                or (condition == "above" and current_price >= target)
            )
            if not hit:
                continue

            premium = await self.is_premium(user_id)

            if not premium:
                if ready_at == 0:
                    await self.db.execute(
                        "UPDATE trackers SET ready_at = ? WHERE id = ?",
                        (now + FREE_DELAY_SECONDS, tracker_id),
                    )
                    await self.db.commit()
                    continue
                if now < ready_at:
                    continue

            await self.db.execute(
                "UPDATE trackers SET triggered = 1 WHERE id = ?", (tracker_id,)
            )
            await self.db.commit()

            embed = discord.Embed(
                title=f"⚡ SnipeWire Alert: {asset_id.upper()}",
                description=(
                    f"**Current Price:** `${current_price:,.4f}`\n"
                    f"**Your Target:** `{condition.upper()} ${target:,.4f}`\n"
                    f"**Speed:** {'⚡ Instant (Premium)' if premium else '🐢 Delayed 5m (Free Tier)'}"
                ),
                color=discord.Color.gold() if premium else discord.Color.blurple(),
            )

            channel = self.get_channel(channel_id)
            if channel:
                await channel.send(content=f"<@{user_id}>", embed=embed)

            if premium:
                try:
                    user = await self.fetch_user(user_id)
                    await user.send(embed=embed)
                except discord.Forbidden:
                    pass

    @price_monitor.before_loop
    async def before_monitor(self):
        await self.wait_until_ready()


bot = SnipeWireBot()


class UpgradeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        if PREMIUM_SKU_ID:
            self.add_item(discord.ui.Button(style=discord.ButtonStyle.premium, sku_id=PREMIUM_SKU_ID))
        self.add_item(
            discord.ui.Button(
                label="Upgrade to SnipeWire Pro ($5/mo)",
                style=discord.ButtonStyle.link,
                url=CHECKOUT_URL,
            )
        )


@bot.tree.command(name="track", description="Create a live price alert")
@app_commands.describe(
    asset="CoinGecko asset ID (e.g., bitcoin, solana, ethereum)",
    condition="Trigger when price goes above or below target",
    target_price="Target USD price",
)
@app_commands.choices(
    condition=[
        app_commands.Choice(name="Drops Below (<=)", value="below"),
        app_commands.Choice(name="Rises Above (>=)", value="above"),
    ]
)
async def track(
    interaction: discord.Interaction,
    asset: str,
    condition: app_commands.Choice[str],
    target_price: app_commands.Range[float, 0.000001, 10_000_000.0],
):
    await interaction.response.defer(ephemeral=True)
    asset_clean = asset.strip().lower()
    premium = await bot.is_premium(interaction)
    limit = PREMIUM_MAX_TRACKERS if premium else FREE_MAX_TRACKERS

    async with bot.db.execute(
        "SELECT COUNT(*) FROM trackers WHERE user_id = ? AND triggered = 0",
        (interaction.user.id,),
    ) as cursor:
        (active_count,) = await cursor.fetchone()

    if active_count >= limit:
        embed = discord.Embed(
            title="🔒 Tracker Limit Reached",
            description=(
                f"Free users can run **{FREE_MAX_TRACKERS}** active alert at a time.\n"
                f"Upgrade to **SnipeWire Pro** for **{PREMIUM_MAX_TRACKERS} alerts**, **zero delay**, and **instant DM pings**."
            ),
            color=discord.Color.red(),
        )
        return await interaction.followup.send(embed=embed, view=UpgradeView(), ephemeral=True)

    live_price = await bot.fetch_live_price(asset_clean)
    if live_price is None:
        return await interaction.followup.send(
            f"❌ Could not find `{asset_clean}`. Try IDs like `bitcoin`, `ethereum`, or `solana`.",
            ephemeral=True,
        )

    await bot.db.execute(
        "INSERT INTO trackers (user_id, channel_id, asset_id, target_price, condition) "
        "VALUES (?, ?, ?, ?, ?)",
        (interaction.user.id, interaction.channel_id, asset_clean, target_price, condition.value),
    )
    await bot.db.commit()

    speed_note = "⚡ **Instant** + DM alert" if premium else "🐢 **5-minute delay** (Upgrade for instant)"
    await interaction.followup.send(
        f"✅ Tracking **{asset_clean}** (`{condition.value} ${target_price:,.4f}`).\n"
        f"Current price: `${live_price:,.4f}` | Delivery: {speed_note}",
        ephemeral=True,
    )


@bot.tree.command(name="my_trackers", description="View your active alerts")
async def my_trackers(interaction: discord.Interaction):
    async with bot.db.execute(
        "SELECT id, asset_id, condition, target_price FROM trackers "
        "WHERE user_id = ? AND triggered = 0",
        (interaction.user.id,),
    ) as cursor:
        rows = await cursor.fetchall()

    if not rows:
        return await interaction.response.send_message("You have no active alerts.", ephemeral=True)

    lines = [f"`#{r[0]}` **{r[1]}** — {r[2]} `${r[3]:,.4f}`" for r in rows]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="premium", description="Compare Free vs. SnipeWire Pro features")
async def premium_info(interaction: discord.Interaction):
    is_pro = await bot.is_premium(interaction)
    embed = discord.Embed(
        title="⚡ SnipeWire Pro",
        description="Never miss a drop or price swing again.",
        color=discord.Color.gold(),
    )
    embed.add_field(name="Free Tier", value="• 1 active alert\n• 5-minute alert delay\n• Server channel ping only", inline=True)
    embed.add_field(name="Pro ($5/mo)", value="• **25 active alerts**\n• **0-second instant alerts**\n• **Private DM notifications**", inline=True)
    embed.set_footer(text=f"Your current status: {'ACTIVE PRO' if is_pro else 'Free Tier'}")
    await interaction.response.send_message(embed=embed, view=UpgradeView(), ephemeral=True)


@bot.tree.command(name="grant_premium", description="Owner only: Manually unlock Pro for a user")
@app_commands.describe(user="User to grant Pro access")
async def grant_premium(interaction: discord.Interaction, user: discord.User):
    if not await bot.is_owner(interaction.user):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    await bot.db.execute(
        "INSERT OR REPLACE INTO premium_users (user_id, source) VALUES (?, 'manual')",
        (user.id,),
    )
    await bot.db.commit()
    await interaction.response.send_message(f"✅ Granted Pro to {user.mention}.", ephemeral=True)


@bot.event
async def on_entitlement_create(entitlement: discord.Entitlement):
    if entitlement.user_id and entitlement.sku_id == PREMIUM_SKU_ID:
        await bot.db.execute(
            "INSERT OR REPLACE INTO premium_users (user_id, source) VALUES (?, 'discord_sku')",
            (entitlement.user_id,),
        )
        await bot.db.commit()


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing.")
    bot.run(TOKEN)
