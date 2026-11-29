import asyncio
import csv
import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
CODES_FILE = BASE_DIR / "bird_codes.csv"
STATE_FILE = BASE_DIR / "bird_code_state.json"

DEFAULT_HELPER_MESSAGE_TEXT = "🐦 Bird code detected"
NFC_HELPER_MESSAGE_TEXT = "🌙 +🎙️ NFC code detected"

NFC_REFERENCE_BASE_URL = "https://beki.jamessw.com/nfc"
PROMPT_MESSAGE_INTERVAL = 25
PROMPT_TIME_INTERVAL = timedelta(hours=2)
PRIOR_MESSAGE_LOOKBACK_LIMIT = 25
CHANNEL_LOCKS = defaultdict(asyncio.Lock)

NFC_CODES = {
    "CUPS",
    "SWLI",
    "SFHS",
    "HSSP",
    "SBUF",
    "DESP",
    "DEWA",
    "BUNT",
    "GROS",
    "THSH",
    "GCBI",
    "ZEEP",
    "DBUP",
    "BZWA",
    "CCBRS",
    "MWAR",
    "TANA",
    "BLUEB",
}

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

# Optional:
# If you want the bot to post "Show me" buttons only in certain channels,
# add ENABLED_CHANNEL_IDS in Northflank or .env as a comma-separated list:
# ENABLED_CHANNEL_IDS=123456789,987654321
#
# For forum posts/threads, this code checks both:
# - the thread's own channel ID
# - the parent forum/channel ID
#
# So you can list either the thread/forum parent channel ID or a specific thread ID.
ENABLED_CHANNEL_IDS_RAW = os.getenv("ENABLED_CHANNEL_IDS", "").strip()

if ENABLED_CHANNEL_IDS_RAW:
    ENABLED_CHANNEL_IDS = {
        int(channel_id.strip())
        for channel_id in ENABLED_CHANNEL_IDS_RAW.split(",")
        if channel_id.strip()
    }
else:
    ENABLED_CHANNEL_IDS = set()


def load_state():
    try:
        with STATE_FILE.open("r", encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict) and state.get("version") == 2:
            return state
    except (ValueError, OSError):
        pass
    # Daily cooldown records cannot be converted into reliable timestamps.
    return {"version": 2, "channels": {}}


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        temporary.replace(STATE_FILE)
    except OSError as exc:
        print(f"Could not persist prompt cooldowns: {exc}")


def get_thread_or_channel_key(message):
    guild_id = message.guild.id if message.guild else "dm"
    return f"{guild_id}:{message.channel.id}"


def record_human_message(message, now):
    state = load_state()
    if not state["channels"]:
        return
    cutoff = (now - PROMPT_TIME_INTERVAL).timestamp()
    # Expired records no longer affect eligibility, even after a restart.
    for key, channel in list(state["channels"].items()):
        channel["codes"] = {
            code: record for code, record in channel["codes"].items()
            if record["prompted_at"] > cutoff
        }
        if not channel["codes"]:
            del state["channels"][key]
    channel = state["channels"].get(get_thread_or_channel_key(message))
    if channel:
        channel["message_count"] += 1
    save_state(state)


def get_eligible_codes(message, results, now):
    channel = load_state()["channels"].get(get_thread_or_channel_key(message), {})
    records = channel.get("codes", {})
    eligible = []
    for code, _ in results:
        record = records.get(code)
        if (record is None
                or now.timestamp() - record["prompted_at"] >= PROMPT_TIME_INTERVAL.total_seconds()
                # The current triggering message is not an intervening message.
                or channel["message_count"] - record["message_count"] > PROMPT_MESSAGE_INTERVAL):
            eligible.append(code)
    return eligible


def mark_codes_prompted(message, codes, now):
    state = load_state()
    channel = state["channels"].setdefault(
        get_thread_or_channel_key(message), {"message_count": 0, "codes": {}}
    )
    for code in codes:
        channel["codes"][code] = {
            "prompted_at": now.timestamp(),
            "message_count": channel["message_count"],
        }
    save_state(state)


def channel_is_enabled(message):
    """
    If no channel filter is set, allow all channels the bot can read.

    If a channel filter is set:
    - allow a normal channel if its ID is listed
    - allow a thread if either the thread ID or its parent channel ID is listed
    """
    if not ENABLED_CHANNEL_IDS:
        return True

    channel = message.channel

    if channel.id in ENABLED_CHANNEL_IDS:
        return True

    parent = getattr(channel, "parent", None)
    if parent and parent.id in ENABLED_CHANNEL_IDS:
        return True

    return False


def load_bird_codes():
    codes = {}

    with CODES_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        for row in reader:
            code = row["code"].strip().upper()
            common_name = row["common_name"].strip()

            if code and common_name:
                codes[code] = common_name

    return codes


BIRD_CODES = load_bird_codes()

# Match standalone uppercase 4- or 5-letter codes, plus one special lowercase
# NFC call-type exception: "zeep".
#
# This means:
# - AMRO works
# - CUPS works
# - CCBRS works
# - BLUEB works
# - ZEEP works
# - zeep also works and outputs as ZEEP
# - cups, amro, ccbrs, blueb do not auto-trigger
CODE_PATTERN = re.compile(r"\b(?:[A-Z]{4,5}|zeep)\b")


def normalize_search_text(text):
    """
    Normalize text for common-name matching.

    This makes matching more forgiving around case, punctuation, apostrophes,
    slashes, and repeated spaces.
    """
    if not text:
        return ""

    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def text_contains_common_name(text, common_name):
    """
    Return True if the common name appears in the supplied text.

    This is case-insensitive and punctuation-tolerant.
    """
    normalized_text = normalize_search_text(text)
    normalized_name = normalize_search_text(common_name)

    if not normalized_text or not normalized_name:
        return False

    return normalized_name in normalized_text


async def recent_human_messages(message):
    """Read up to 25 human messages from the two hours before this message."""
    texts = []
    try:
        async for prior in message.channel.history(
            limit=None, before=message,
            after=message.created_at - PROMPT_TIME_INTERVAL,
            oldest_first=False,
        ):
            if prior.author.bot or getattr(prior, "webhook_id", None):
                continue
            texts.append(prior.content or "")
            if len(texts) >= PRIOR_MESSAGE_LOOKBACK_LIMIT:
                break
    except (discord.Forbidden, discord.HTTPException):
        # Missing history must not prevent useful prompts.
        pass
    return texts


def decode_single_raw_code(raw_code):
    """
    Normalize one matched raw code and look it up.
    """
    if raw_code == "zeep":
        code = "ZEEP"
    else:
        code = raw_code.upper()

    common_name = BIRD_CODES.get(code)

    if not common_name:
        return None

    return code, common_name


def decode_codes_in_text(text):
    """
    Decode all recognized codes in a text string without applying the
    common-name-before-code suppression rule.
    """
    found = []

    for match in CODE_PATTERN.finditer(text or ""):
        decoded = decode_single_raw_code(match.group(0))

        if decoded:
            found.append(decoded)

    return found


def unique_results(results):
    unique = []
    seen = set()

    for code, common_name in results:
        if code not in seen:
            unique.append((code, common_name))
            seen.add(code)

    return unique


def get_thread_title_text_from_message(message):
    """
    If the message is inside a thread or forum post, message.channel.name is the
    thread/forum post title.

    For ordinary text channels, this function returns an empty string so the bot
    does not scan channel names.
    """
    if isinstance(message.channel, discord.Thread):
        return message.channel.name or ""

    return ""


def decode_message_codes(message):
    """Explicit lookups bypass all automatic-prompt suppression rules."""
    title = get_thread_title_text_from_message(message)
    source = message.content or ""
    if message.id == message.channel.id:
        source = f"{title}\n{source}"
    return unique_results(decode_codes_in_text(source))


async def decode_codes_from_message_and_title(message):
    message_text = message.content or ""
    title_text = get_thread_title_text_from_message(message)
    candidates = [
        (code, name) for code, name in decode_message_codes(message)
        if not text_contains_common_name(message_text, name)
        and not text_contains_common_name(title_text, name)
    ]
    if not candidates:
        return []
    # Fetch history once, regardless of how many codes appear in the message.
    prior_texts = await recent_human_messages(message)
    return [
        (code, name) for code, name in candidates
        if not any(text_contains_common_name(text, name) for text in prior_texts)
    ]


def get_helper_message_text(results):
    """
    Use the NFC helper text if any matched code is one of the NFC call-type codes.
    Otherwise use the default bird-code helper text.
    """
    for code, _common_name in results:
        if code in NFC_CODES:
            return NFC_HELPER_MESSAGE_TEXT

    return DEFAULT_HELPER_MESSAGE_TEXT


def format_results(results):
    if not results:
        return "I didn’t find any recognized bird codes in that message or thread title."

    lines = []

    for code, common_name in results:
        if code in NFC_CODES:
            linked_common_name = f"[{common_name}]({NFC_REFERENCE_BASE_URL}#{code})"
            lines.append(f"**{code}** = {linked_common_name}")
        else:
            lines.append(f"**{code}** = {common_name}")

    return "\n".join(lines)


def is_helper_message(message):
    """
    Return True for this bot's own helper/display messages.

    This is extra protection against recursive helper behavior if Discord surfaces
    an interaction/helper message in a way that reaches on_message.
    """
    if not message.author.bot:
        return False

    content = (message.content or "").strip()

    if content in {DEFAULT_HELPER_MESSAGE_TEXT, NFC_HELPER_MESSAGE_TEXT}:
        return True

    # The ephemeral button response usually has one or more decoded lines like:
    # **CUPS** = Cup-shaped sparrow call type.
    if re.search(r"\*\*[A-Z]{4,5}\*\*\s*=", content):
        return True

    return False


class ShowBirdCodesView(discord.ui.View):
    def __init__(self):
        # timeout=None makes the button view persistent while the bot is running.
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Show me",
        style=discord.ButtonStyle.secondary,
        custom_id="bird_code_helper_show_me",
    )
    async def show_me(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        helper_message = interaction.message

        if not helper_message or not helper_message.reference:
            await interaction.response.send_message(
                "I couldn’t find the original message.",
                ephemeral=True,
            )
            return

        source_message_id = helper_message.reference.message_id

        if not source_message_id:
            await interaction.response.send_message(
                "I couldn’t find the original message.",
                ephemeral=True,
            )
            return

        # Guard against an accidental self-reference.
        if source_message_id == helper_message.id:
            await interaction.response.send_message(
                "I couldn’t find the original user message.",
                ephemeral=True,
            )
            return

        try:
            source_message = await interaction.channel.fetch_message(source_message_id)
        except discord.NotFound:
            await interaction.response.send_message(
                "I couldn’t find the original message. It may have been deleted.",
                ephemeral=True,
            )
            return
        except discord.Forbidden:
            await interaction.response.send_message(
                "I don’t have permission to read the original message.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await interaction.response.send_message(
                "Something went wrong while reading the original message.",
                ephemeral=True,
            )
            return

        # Do not decode bot/helper messages. This prevents a helper response from
        # becoming the source for another helper-style response.
        if source_message.author.bot or is_helper_message(source_message):
            await interaction.response.send_message(
                "I couldn’t find the original user message.",
                ephemeral=True,
            )
            return

        results = decode_message_codes(source_message)
        response = format_results(results)

        await interaction.response.send_message(
            response,
            ephemeral=True,
        )


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    # Re-register the persistent button view after startup.
    bot.add_view(ShowBirdCodesView())

    print(f"Logged in as {bot.user}.")

    # Since the Apps/context-menu command has been removed,
    # this should sync only one global command: /birdcode.
    synced = await bot.tree.sync()
    print(f"Synced {len(synced)} global command(s).")

    # Optional one-time cleanup for your original test server:
    # If GUILD_ID is present, this clears old server-specific commands,
    # including the former Apps → Bird Code Helper → Decode bird codes command.
    guild_id = os.getenv("GUILD_ID")

    if guild_id:
        guild = discord.Object(id=int(guild_id))
        bot.tree.clear_commands(guild=guild)
        guild_synced = await bot.tree.sync(guild=guild)

        print(f"Cleared server-specific commands for {guild_id}.")
        print(f"Synced {len(guild_synced)} server-specific command(s).")


@bot.event
async def on_message(message):
    # Ignore bot messages, webhook messages, and this bot's own helper messages.
    if message.author.bot:
        return

    if getattr(message, "webhook_id", None):
        return

    if is_helper_message(message):
        return

    # Optional channel restriction.
    # If ENABLED_CHANNEL_IDS is empty, the bot works in all channels it can read.
    if not channel_is_enabled(message):
        return

    # Serialize this channel through send + state update to avoid duplicate prompts.
    async with CHANNEL_LOCKS[get_thread_or_channel_key(message)]:
        now = datetime.now(timezone.utc)
        record_human_message(message, now)
        raw_results = decode_message_codes(message)
        eligible = set(get_eligible_codes(message, raw_results, now))
        if not eligible:
            return
        results = await decode_codes_from_message_and_title(message)
        results = [(code, name) for code, name in results if code in eligible]
        if not results:
            return
        try:
            await message.reply(
                get_helper_message_text(results),
                view=ShowBirdCodesView(),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            mark_codes_prompted(message, [code for code, _ in results],
                                datetime.now(timezone.utc))
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"reply failed: {exc}")


@bot.tree.command(name="birdcode", description="Look up a 4- or 5-letter bird/NFC code.")
@app_commands.describe(code="Example: AMRO, NOCA, CUPS, CCBRS, zeep")
async def birdcode(interaction: discord.Interaction, code: str):
    normalized = code.strip().upper()
    common_name = BIRD_CODES.get(normalized)

    if common_name:
        await interaction.response.send_message(
            f"**{normalized}** = {common_name}",
            ephemeral=True,
        )
    else:
        await interaction.response.send_message(
            f"I don’t recognize **{normalized}** as a bird/NFC code in the current list.",
            ephemeral=True,
        )


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable.")
    bot.run(DISCORD_TOKEN)
