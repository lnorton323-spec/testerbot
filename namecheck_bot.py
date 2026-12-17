"""Name check bot: a small Discord bot with one job, checking if Ubisoft usernames are taken.

Commands (owner only):
  /checkname names:<one or more names>   checks up to 10 names, separated by commas or spaces
  /ticket                                paste a fresh Ubisoft ticket (a pop-up form)

It uses an unofficial Ubisoft lookup with the owner's OWN login ticket, copied from their own
browser. It is UNTESTED against the real service when this was written. "Nobody has that name"
does NOT promise the name can be used: Ubisoft can still refuse a name for its own rules.

Railway variables:
  DISCORD_BOT_TOKEN    the bot's token (required)
  OWNER_ID             your Discord user ID (required)
  UBI_AUTHORIZATION    a first ticket, e.g. Ubi_v1 t=... (optional; /ticket can set it instead)
  DATA_DIR             a Railway volume path such as /data, so /ticket survives restarts (optional)
  UBI_PLATFORM_APP_ID  optional extra header some lookups need
"""

import asyncio
import base64
import json
import os
import re
import time
from datetime import datetime

import discord
import requests
from discord import app_commands

LOOKUP_URL = "https://public-ubiservices.ubi.com/v3/profiles"
DATA_DIR = os.environ.get("DATA_DIR", "").strip() or "."
TICKET_FILE = os.path.join(DATA_DIR, "ticket.txt")
GAP_SECONDS = 3          # pause between two lookups
MAX_NAMES = 10


def stamp():
    return datetime.now().strftime("%H:%M:%S")


# ---------- the ticket ----------
def ticket_info(auth):
    """Reads the unencrypted first part of a ticket, which names its session and app IDs."""
    try:
        token = auth.split("t=", 1)[1] if "t=" in auth else auth
        head = token.split(".", 1)[0]
        head += "=" * (-len(head) % 4)
        data = json.loads(base64.urlsafe_b64decode(head.encode("ascii")))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def normalize_ticket(raw):
    """Cleans a pasted ticket. Returns (ticket, problem). The problem never contains the ticket."""
    text = "".join(str(raw).split()).strip("\"'")
    if text.lower().startswith("ubi_v1t="):
        text = "Ubi_v1 t=" + text[8:]
    elif text.startswith("t="):
        text = "Ubi_v1 " + text
    if not text.startswith("Ubi_v1 t="):
        return "", "That does not look like a ticket. It should start with Ubi_v1 t="
    info = ticket_info(text)
    if not info.get("sid") or not info.get("aid"):
        return "", ("I could not read a session out of that. Copy the WHOLE Authorization "
                    "value from your browser, including the dots.")
    return text, ""


def load_ticket():
    try:
        with open(TICKET_FILE, "r", encoding="utf-8") as f:
            text, problem = normalize_ticket(f.read())
            if not problem:
                return text
    except OSError:
        pass
    text, problem = normalize_ticket(os.environ.get("UBI_AUTHORIZATION", ""))
    return "" if problem else text


def save_ticket(ticket):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        temp = TICKET_FILE + ".new"
        with open(temp, "w", encoding="utf-8") as f:
            f.write(ticket)
        os.replace(temp, TICKET_FILE)
        return True
    except OSError:
        return False


# ---------- the lookup ----------
class AuthRefused(Exception):
    pass


class Busy(Exception):
    pass


def lookup(name, ticket):
    """Returns "taken", "free" or "unknown" for one name. Raises AuthRefused or Busy.
    Runs in a worker thread."""
    info = ticket_info(ticket)
    headers = {
        "Authorization": ticket,
        "Ubi-SessionId": str(info.get("sid") or ""),
        "Ubi-AppId": str(info.get("aid") or ""),
        "Ubi-RequestedPlatformType": "uplay",
        "Ubi-LocaleCode": "en-US",
        "User-Agent": "Mozilla/5.0",
        "Content-Type": "application/json",
    }
    extra = os.environ.get("UBI_PLATFORM_APP_ID", "").strip()
    if extra:
        headers["x-platform-appid"] = extra
    headers = {k: v for k, v in headers.items() if v}
    try:
        r = requests.get(LOOKUP_URL, params={"nameOnPlatform": name, "platformType": "uplay"},
                         headers=headers, timeout=20)
    except requests.RequestException:
        raise Busy()
    print(stamp() + "  Lookup answered HTTP " + str(r.status_code) + ".")
    if r.status_code in (401, 403):
        raise AuthRefused()
    if r.status_code == 429 or r.status_code >= 500:
        raise Busy()
    if r.status_code != 200:
        return "unknown"
    try:
        data = r.json()
    except ValueError:
        return "unknown"
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, list):
        return "unknown"
    wanted = name.lower()
    for item in profiles:
        if isinstance(item, dict) and str(item.get("nameOnPlatform") or "").lower() == wanted:
            return "taken"
    return "free"


# ---------- the bot ----------
class NameBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.none())
        self.tree = app_commands.CommandTree(self)
        self.ticket = load_ticket()
        self.owner_id = int(os.environ.get("OWNER_ID", "0") or 0)
        self.lock = asyncio.Lock()

    async def setup_hook(self):
        await self.tree.sync()

    async def on_ready(self):
        print(stamp() + "  Name check bot is online. Ticket loaded: " + ("yes" if self.ticket else "no"))


client = NameBot()


def is_owner(user):
    return client.owner_id != 0 and user.id == client.owner_id


class TicketModal(discord.ui.Modal, title="Paste a fresh Ubisoft ticket"):
    ticket = discord.ui.TextInput(label="Ticket (starts with Ubi_v1 t=)",
                                  style=discord.TextStyle.paragraph, max_length=4000)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_owner(interaction.user):
            await interaction.response.send_message("Only the owner can do this.", ephemeral=True)
            return
        text, problem = normalize_ticket(self.ticket.value)
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        client.ticket = text
        saved = save_ticket(text)
        await interaction.response.send_message(
            "Ticket saved. It lasts roughly 3 hours." + ("" if saved else
            " (I could not save it to disk, so it is forgotten if the bot restarts.)"),
            ephemeral=True)


@client.tree.command(name="ticket", description="Owner only: paste a fresh Ubisoft ticket")
async def ticket_command(interaction: discord.Interaction):
    if not is_owner(interaction.user):
        await interaction.response.send_message("Only the owner can use this.", ephemeral=True)
        return
    await interaction.response.send_modal(TicketModal())


@client.tree.command(name="checkname",
                     description="Owner only: check if Ubisoft usernames are already taken")
@app_commands.describe(names="One or more names, separated by commas or spaces (up to 10)")
async def checkname(interaction: discord.Interaction, names: str):
    if not is_owner(interaction.user):
        await interaction.response.send_message("Only the owner can use this.", ephemeral=True)
        return
    if not client.ticket:
        await interaction.response.send_message(
            "I have no ticket yet. Use **/ticket** and paste a fresh one.", ephemeral=True)
        return
    wanted, seen = [], set()
    for n in re.split(r"[,\s]+", names.strip()):
        if n and n.lower() not in seen:
            seen.add(n.lower())
            wanted.append(n)
    if not wanted:
        await interaction.response.send_message("Type at least one name.", ephemeral=True)
        return
    if len(wanted) > MAX_NAMES:
        await interaction.response.send_message(
            "Please check at most " + str(MAX_NAMES) + " names at a time.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    lines, stop = [], ""
    async with client.lock:                       # one check at a time
        for i, name in enumerate(wanted):
            if not 3 <= len(name) <= 15:
                lines.append("\u2753 **" + name[:20] + "**: Ubisoft names are 3 to 15 characters "
                             "(I believe), so I skipped it.")
                continue
            if i:
                await asyncio.sleep(GAP_SECONDS)
            try:
                result = await asyncio.to_thread(lookup, name, client.ticket)
            except AuthRefused:
                stop = ("Ubisoft refused the ticket (401/403). It has probably expired: "
                        "paste a fresh one with **/ticket**.")
                break
            except Busy:
                stop = "Ubisoft is busy or limiting requests. Wait a few minutes and try again."
                break
            if result == "taken":
                lines.append("\u274C **" + name + "**: taken")
            elif result == "free":
                lines.append("\u2705 **" + name + "**: nobody has it right now")
            else:
                lines.append("\u2753 **" + name + "**: could not tell (unreadable answer)")
    text = "\n".join(lines)
    if stop:
        text += ("\n\n" if text else "") + "\u26D4 " + stop
    if any("nobody has it" in l for l in lines):
        text += ("\n\n\u2139\uFE0F \"Nobody has it\" is not a promise you can use the name: Ubisoft "
                 "can still refuse a name for its own rules. Confirm on Ubisoft's own page.")
    await interaction.followup.send(text[:1900], ephemeral=True)


def main():
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token or not os.environ.get("OWNER_ID", "").strip().isdigit():
        raise SystemExit("Set DISCORD_BOT_TOKEN and OWNER_ID in the Railway variables.")
    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()
