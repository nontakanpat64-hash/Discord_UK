import os
import json
import asyncio
import logging
import getpass
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from aiohttp import web
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("game-schedule-bot")

TZ = ZoneInfo("Asia/Bangkok")
TOKEN = os.getenv("DISCORD_BOT_TOKEN")
HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", "10000"))
STATE_PATH = os.path.join(BASE_DIR, "bot_state.json")

DEFAULT_SCHEDULES = {
    "กล่องพิเศษ": {"first": 67, "interval": 67},
    "จุดขายสารสกัด": {"first": 30, "interval": 60},
    "กล่องลูป": {"first": 60, "interval": 120},
    "กล่องเทียร์": {"first": 30, "interval": 51},
    "กล่อง All": {"first": 50, "interval": 71},
}

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        schedules = data.get("schedules", DEFAULT_SCHEDULES)
        # Migrate the former misspelling without losing the saved schedule.
        if "กล่องเทีย" in schedules:
            schedules.setdefault("กล่องเทียร์", schedules["กล่องเทีย"])
            schedules.pop("กล่องเทีย", None)
        return {
            "start_time": data.get("start_time"),
            "start_date": data.get("start_date"),
            "channel_id": data.get("channel_id"),
            "last_reset_key": data.get("last_reset_key"),
            "notified": data.get("notified", []),
            "discord_retry_until": float(data.get("discord_retry_until", 0) or 0),
            "schedules": schedules,
        }
    except (OSError, json.JSONDecodeError, TypeError):
        return {
            "start_time": None, "start_date": None, "channel_id": None,
            "last_reset_key": None, "notified": [], "discord_retry_until": 0,
            "schedules": DEFAULT_SCHEDULES.copy(),
        }

state = load_state()

def save_state():
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def clear_active_schedule(reason: str):
    """Clear the active event schedule when Discord is unavailable."""
    had_schedule = bool(state.get("start_time") or state.get("start_date") or state.get("notified"))
    state["start_time"] = None
    state["start_date"] = None
    state["notified"] = []
    save_state()
    if had_schedule:
        log.warning("Active schedule cleared: %s", reason)

def parse_hhmm(value: str):
    try:
        return datetime.strptime(value.strip(), "%H:%M").time()
    except (ValueError, AttributeError):
        return None

def start_datetime():
    if not state["start_time"] or not state["start_date"]:
        return None
    t = parse_hhmm(state["start_time"])
    try:
        d = date.fromisoformat(state["start_date"])
    except (ValueError, TypeError):
        return None
    return datetime.combine(d, t, tzinfo=TZ) if t else None

def next_reset_after(moment):
    candidates = []
    for offset in range(3):
        d = moment.date() + timedelta(days=offset)
        for hour in (6, 18):
            candidate = datetime.combine(d, time(hour=hour), tzinfo=TZ)
            if candidate > moment:
                candidates.append(candidate)
    return min(candidates) if candidates else None

def make_schedule():
    start = start_datetime()
    if not start:
        return {}, None
    reset_at = next_reset_after(start)
    result = {}
    for name, cfg in state["schedules"].items():
        events = []
        i = 0
        while i < 1000:
            event = start + timedelta(minutes=int(cfg["first"]) + i * int(cfg["interval"]))
            if event >= reset_at:
                break
            events.append(event)
            i += 1
        result[name] = events
    return result, reset_at

def dashboard_data():
    now = datetime.now(TZ)
    bot_online = bot.is_ready()

    # Never serve a saved/old schedule while Discord is offline.
    if not bot_online:
        return {
            "ok": True,
            "bot_online": False,
            "status": "offline",
            "message": "BOT OFFLINE - ระบบหยุดทำงานชั่วคราว",
            "now": now.isoformat(),
            "now_timestamp": int(now.timestamp()),
            "start_time": None,
            "start_date": None,
            "reset_at": None,
            "reset_label": None,
            "categories": [],
        }

    schedule, reset_at = make_schedule()
    groups = []
    for name, events in schedule.items():
        upcoming = next((e for e in events if e >= now), None)
        groups.append({
            "name": name,
            "first": state["schedules"][name]["first"],
            "interval": state["schedules"][name]["interval"],
            "count": len(events),
            "events": [{"round": i, "time": e.strftime("%H:%M"), "timestamp": int(e.timestamp())}
                       for i, e in enumerate(events, 1)],
            "upcoming": {"time": upcoming.strftime("%H:%M"), "timestamp": int(upcoming.timestamp())}
                        if upcoming else None,
        })
    return {
        "ok": True,
        "bot_online": True,
        "status": "online",
        "message": "",
        "now": now.isoformat(),
        "now_timestamp": int(now.timestamp()),
        "start_time": state["start_time"],
        "start_date": state["start_date"],
        "reset_at": reset_at.isoformat() if reset_at else None,
        "reset_label": reset_at.strftime("%H:%M · %d/%m") if reset_at else None,
        "categories": groups,
    }

async def dashboard_home(request):
    return web.FileResponse(os.path.join(BASE_DIR, "dashboard", "index.html"))

async def dashboard_api(request):
    return web.json_response(dashboard_data())

async def health(request):
    return web.json_response({"status": "ok", "bot_ready": bot.is_ready()})

async def start_web():
    # Ensure the static directory exists on Render even if an upload/deploy
    # omitted an otherwise-empty directory. The bundled image files remain
    # served when present; a missing image must not prevent the bot starting.
    dashboard_dir = os.path.join(BASE_DIR, "dashboard")
    assets_dir = os.path.join(dashboard_dir, "assets")
    os.makedirs(assets_dir, exist_ok=True)
    index_path = os.path.join(dashboard_dir, "index.html")
    if not os.path.isfile(index_path):
        raise FileNotFoundError(
            f"Dashboard file not found: {index_path}. "
            "Deploy the complete dashboard/ folder alongside bot.py."
        )

    app = web.Application()
    app.router.add_get("/", dashboard_home)
    app.router.add_get("/api/state", dashboard_api)
    app.router.add_static("/assets/", assets_dir, show_index=False)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app, access_log=log)
    await runner.setup()
    site = web.TCPSite(runner, HOST, PORT)
    await site.start()
    log.info("Dashboard listening on %s:%s", HOST, PORT)
    return runner

intents = discord.Intents.default()

def get_retry_after(exc: discord.HTTPException):
    """Read Discord's retry delay from discord.py, response headers, or JSON body."""
    direct = getattr(exc, "retry_after", None)
    if direct is not None:
        try:
            return max(0.0, float(direct))
        except (TypeError, ValueError):
            pass
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) if response else {}

    for header in ("Retry-After", "retry-after", "X-RateLimit-Reset-After"):
        value = headers.get(header) if headers else None
        if value:
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                pass

    body = getattr(exc, "text", None)
    if body:
        try:
            payload = json.loads(body)
            value = payload.get("retry_after")
            if value is not None:
                return max(0.0, float(value))
        except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
            pass

    return None


class GameScheduleBot(commands.Bot):
    async def setup_hook(self):
        # Slash-command sync is separate from Gateway login. Retry 429s politely.
        delay = 30
        for attempt in range(1, 6):
            try:
                synced = await self.tree.sync()
                log.info("Synced %d application commands", len(synced))
                break
            except discord.HTTPException as exc:
                if exc.status == 429 and attempt < 5:
                    retry_after = get_retry_after(exc)
                    wait_seconds = max(delay, retry_after or 0.0)
                    log.warning(
                        "Slash-command sync was rate limited; retrying in %.1f seconds "
                        "(attempt %d/5).",
                        wait_seconds, attempt,
                    )
                    await asyncio.sleep(wait_seconds)
                    delay = min(delay * 2, 900)
                    continue
                log.exception("Failed to sync application commands")
                break

        if not reminder_loop.is_running():
            reminder_loop.start()
        if not reset_loop.is_running():
            reset_loop.start()

    async def close(self):
        for loop in (reminder_loop, reset_loop):
            if loop.is_running():
                loop.cancel()
        runner = getattr(self, "web_runner", None)
        if runner:
            await runner.cleanup()
        await super().close()

bot = GameScheduleBot(command_prefix="!", intents=intents)

def schedule_embed():
    groups, reset_at = make_schedule()
    embed = discord.Embed(
        title="✠ กิจกรรมเมือง Private แก๊ง Unknown",
        description=(
            f"🟢 เวลาเริ่ม: **{state['start_time']} น.** · วันที่ {state['start_date']}\n"
            f"♻️ รีเซ็ตรอบถัดไป: **{reset_at.strftime('%H:%M')} น.**"
            if reset_at else "ยังไม่ได้ตั้งเวลาเริ่ม ใช้คำสั่ง `/เปิดประเทศ` ก่อน"
        ),
        color=0x111111,
        timestamp=datetime.now(TZ),
    )
    for name, events in groups.items():
        lines = [f"**{event:%H:%M} น.**" for event in events]
        embed.add_field(name=f"✦ {name}", value="\n".join(lines) or "ไม่มีรอบในช่วงนี้", inline=False)
    embed.set_footer(text="เวลาไทย (Asia/Bangkok) · Game Schedule Bot V3")
    return embed

@bot.event
async def on_ready():
    if state.get("discord_retry_until"):
        state["discord_retry_until"] = 0
        save_state()
    log.info("Discord connected as %s (ID: %s)", bot.user, bot.user.id)


@bot.event
async def on_disconnect():
    # A transient Gateway disconnect must not erase the current schedule.
    log.warning("Discord Gateway disconnected; preserving the active schedule.")

@bot.tree.command(name="เปิดประเทศ", description="ตั้งเวลาเริ่มกิจกรรมและสร้างตาราง")
@app_commands.describe(เวลา="รูปแบบ 24 ชั่วโมง เช่น 18:49")
async def open_schedule(interaction: discord.Interaction, เวลา: str):
    parsed = parse_hhmm(เวลา)
    if parsed is None:
        await interaction.response.send_message("รูปแบบเวลาไม่ถูกต้อง ใช้ HH:MM เช่น `18:49`", ephemeral=True)
        return
    now = datetime.now(TZ)
    state["start_time"] = parsed.strftime("%H:%M")
    state["start_date"] = now.date().isoformat()
    state["channel_id"] = interaction.channel_id
    state["notified"] = []
    save_state()
    await interaction.response.send_message("ตั้งเวลาเรียบร้อยแล้ว!", embed=schedule_embed())

@bot.tree.command(name="ตาราง", description="แสดงตารางกิจกรรมทั้งหมด")
async def show_schedule(interaction: discord.Interaction):
    if not start_datetime():
        await interaction.response.send_message("ยังไม่มีตาราง ใช้ `/เปิดประเทศ` ก่อน", ephemeral=True)
        return
    await interaction.response.send_message(embed=schedule_embed())

@bot.tree.command(name="รอบถัดไป", description="แสดงกิจกรรม 5 รอบถัดไป")
async def next_events(interaction: discord.Interaction):
    groups, _ = make_schedule()
    now = datetime.now(TZ)
    upcoming = sorted(
        [(event, name, idx) for name, events in groups.items()
         for idx, event in enumerate(events, 1) if event >= now],
        key=lambda x: x[0],
    )[:5]
    if not upcoming:
        await interaction.response.send_message("ไม่มีรอบที่เหลือในตารางนี้", ephemeral=True)
        return
    embed = discord.Embed(title="⏭️ 5 กิจกรรมถัดไป", color=0x36B37E)
    embed.description = "\n".join(f"**{event:%H:%M} น.** · {name}" for event, name, idx in upcoming)
    await interaction.response.send_message(embed=embed)

CATEGORY_CHOICES = [
    app_commands.Choice(name=name, value=name) for name in DEFAULT_SCHEDULES
]

@bot.tree.command(name="ตั้งค่ารอบ", description="แก้เวลารอบแรกและระยะห่างของหมวดกิจกรรม")
@app_commands.describe(หมวด="เลือกหมวดกิจกรรม", รอบแรก="นาทีหลังเวลาเริ่ม", ระยะห่าง="นาทีระหว่างแต่ละรอบ")
@app_commands.choices(หมวด=CATEGORY_CHOICES)
async def set_schedule(interaction: discord.Interaction, หมวด: app_commands.Choice[str],
                       รอบแรก: app_commands.Range[int, 1, 1440],
                       ระยะห่าง: app_commands.Range[int, 1, 1440]):
    state["schedules"][หมวด.value] = {"first": รอบแรก, "interval": ระยะห่าง}
    save_state()
    await interaction.response.send_message(
        f"อัปเดต **{หมวด.value}** แล้ว: รอบแรก {รอบแรก} นาที และห่างรอบละ {ระยะห่าง} นาที",
        ephemeral=True,
    )

@bot.tree.command(name="รีเซ็ต", description="ล้างตารางกิจกรรมปัจจุบัน")
async def reset_schedule(interaction: discord.Interaction):
    state["start_time"] = None
    state["start_date"] = None
    state["notified"] = []
    save_state()
    await interaction.response.send_message("ล้างตารางปัจจุบันเรียบร้อยแล้ว", ephemeral=True)

@tasks.loop(seconds=5)
async def reminder_loop():
    if not state.get("channel_id") or not start_datetime():
        return
    channel = bot.get_channel(int(state["channel_id"]))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(state["channel_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.exception("Cannot access reminder channel")
            return
    groups, _ = make_schedule()
    now = datetime.now(TZ)
    changed = False
    for name, events in groups.items():
        for event in events:
            seconds = (event - now).total_seconds()
            event_key = f"{name}:{int(event.timestamp())}"

            # แจ้งเตือนล่วงหน้า 2 นาที (เผื่อช่วงตรวจสอบ 5 วินาที)
            pre_key = f"{event_key}:2m"
            if 0 < seconds <= 120 and pre_key not in state["notified"]:
                try:
                    await channel.send(f"⏳ อีก 2 นาทีจะเริ่มกิจกรรม **{name}** เวลา **{event:%H:%M} น.**")
                    state["notified"].append(pre_key)
                    changed = True
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Failed to send 2-minute reminder")

            # แจ้งเมื่อถึงเวลาเริ่ม (เผื่อความคลาดเคลื่อนจากรอบ polling)
            start_key = f"{event_key}:start"
            if -5 <= seconds <= 5 and start_key not in state["notified"]:
                try:
                    await channel.send(f"🔔 ถึงเวลาเริ่มกิจกรรม **{name}** แล้ว เวลา **{event:%H:%M} น.**")
                    state["notified"].append(start_key)
                    changed = True
                except (discord.Forbidden, discord.HTTPException):
                    log.exception("Failed to send start notice")
    if changed:
        save_state()

@reminder_loop.before_loop
async def before_reminders():
    await bot.wait_until_ready()

@tasks.loop(seconds=20)
async def reset_loop():
    now = datetime.now(TZ)
    if now.hour not in (6, 18) or now.minute != 0:
        return
    reset_key = now.strftime("%Y-%m-%d-%H")
    if state.get("last_reset_key") == reset_key:
        return
    state["last_reset_key"] = reset_key
    state["start_time"] = None
    state["start_date"] = None
    state["notified"] = []
    save_state()
    channel_id = state.get("channel_id")
    if channel_id:
        channel = bot.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(channel_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if channel:
            try:
                await channel.send(f"♻️ ถึงเวลารีเซ็ตกิจกรรมอัตโนมัติ {now:%H:%M} น. แล้ว ใช้ `/เปิดประเทศ` เมื่อต้องการเริ่มรอบใหม่")
            except (discord.Forbidden, discord.HTTPException):
                log.exception("Failed to send reset notice")

@reset_loop.before_loop
async def before_reset():
    await bot.wait_until_ready()

def get_or_create_token():
    """Load the bot token from .env, or securely ask once on first local run."""
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if token:
        return token

    if not os.isatty(0):
        raise RuntimeError(
            "ไม่พบ DISCORD_BOT_TOKEN: ไปที่ Pterodactyl > Startup/Variables แล้วเพิ่ม DISCORD_BOT_TOKEN"
        )

    print("\nยังไม่ได้ตั้งค่า Discord Bot Token")
    print("คัดลอก Bot Token จาก Discord Developer Portal แล้ววางด้านล่าง")
    print("(ตัวอักษรจะไม่แสดงขณะพิมพ์ และจะบันทึกไว้ในไฟล์ .env)\n")
    token = getpass.getpass("Discord Bot Token: ").strip()
    if not token:
        raise RuntimeError("ไม่ได้ป้อน Discord Bot Token")

    env_path = os.path.join(BASE_DIR, ".env")
    with open(env_path, "w", encoding="utf-8") as env_file:
        env_file.write("DISCORD_BOT_TOKEN=" + token.replace("\n", "") + "\n")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    print("บันทึก Token ลงไฟล์ .env แล้ว\n")
    return token


async def run_with_login_backoff(token: str):
    """
    Start the dashboard once, then connect the Discord bot.
    Respect Discord's Retry-After and persist the cooldown so a host restart
    cannot accidentally restart the login retry loop too early.
    """
    bot.web_runner = await start_web()
    delay = 60

    try:
        while True:
            retry_until = float(state.get("discord_retry_until", 0) or 0)
            remaining = retry_until - datetime.now().timestamp()
            if remaining > 0:
                log.warning(
                    "Discord login is cooling down; waiting another %.1f seconds. "
                    "Dashboard remains online. Do not restart the service.",
                    remaining,
                )
                await asyncio.sleep(remaining)

            try:
                log.info("Connecting to Discord...")
                await bot.start(token, reconnect=True)
                log.info("Discord client stopped normally.")
                return
            except discord.HTTPException as exc:
                if exc.status != 429:
                    raise

                retry_after = get_retry_after(exc)
                wait_seconds = max(delay, retry_after or 0.0)
                state["discord_retry_until"] = datetime.now().timestamp() + wait_seconds
                save_state()
                log.error(
                    "Discord returned HTTP 429 during login. "
                    "Dashboard remains online; retrying in %.1f seconds. "
                    "The cooldown is saved across restarts. Do not restart the service.",
                    wait_seconds,
                )
                await asyncio.sleep(wait_seconds)
                state["discord_retry_until"] = 0
                save_state()
                delay = min(delay * 2, 3600)
    finally:
        runner = getattr(bot, "web_runner", None)
        if runner:
            await runner.cleanup()
            bot.web_runner = None


if __name__ == "__main__":
    TOKEN = get_or_create_token()
    try:
        asyncio.run(run_with_login_backoff(TOKEN))
    except KeyboardInterrupt:
        log.info("Bot stopped by operator")
