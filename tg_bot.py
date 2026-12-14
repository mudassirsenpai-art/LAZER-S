#!/usr/bin/env python3
"""Telegram bot for Manga-AutoTranslate: Manual (JSON) and Auto (OpenAI-compatible API) modes.

Env: API_ID, API_HASH, BOT_TOKEN, AUTHORIZED_USERS (comma ids), optional LLM_API_KEY.
"""
import asyncio
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import requests
from pyrogram import Client, filters, idle
from pyrogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "bot_data"
WORK = ROOT / "bot_work"
SETTINGS = DATA / "manga_settings.json"
USERS = {int(u) for u in os.environ.get("AUTHORIZED_USERS", "").split(",") if u.strip().isdigit()}
IMAGES = (".jpg", ".jpeg", ".png", ".webp", ".bmp")

PROVIDERS = {   # name: (base url, default model)
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.5-flash-lite"),
    "openai": ("https://api.openai.com/v1", ""),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "groq": ("https://api.groq.com/openai/v1", ""),
    "openrouter": ("https://openrouter.ai/api/v1", ""),
}
CHOICES = {
    "lang": ["roman-urdu", "hinglish", "en", "fa"],
    "format": ["pdf", "zip"],
    "ocr": ["en", "ko", "ja", "zh"],
    "sfx": ["translate", "skip"],
    "provider": list(PROVIDERS),
}
DEFAULTS = {**{k: v[0] for k, v in CHOICES.items()}, "model": "", "font": ""}

jobs: dict = {}                 # user id -> job
keys: dict = {}                 # user id -> API key, memory only
engine_lock = asyncio.Lock()    # one engine run at a time (CPU / RAM)


def load_all() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def settings(uid) -> dict:
    return {**DEFAULTS, **load_all().get(str(uid), {})}


def set_setting(uid, key, value):
    data = load_all()
    data.setdefault(str(uid), {})[key] = value
    DATA.mkdir(exist_ok=True)
    SETTINGS.write_text(json.dumps(data, indent=2), encoding="utf-8")


LABELS = {"lang": "🌐 Zaban", "format": "📦 Output", "ocr": "🔍 Comic zaban",
          "sfx": "💥 SFX", "provider": "🤖 AI (Auto)"}


def settings_keyboard(uid) -> Markup:
    cfg = settings(uid)
    rows = [[Button(f"{LABELS[k]}: {cfg[k]}", callback_data=f"open:{k}")] for k in CHOICES]
    return Markup(rows + [[Button("✖️ Band karo", callback_data="menu:close")]])


def option_keyboard(uid, key) -> Markup:
    current = settings(uid)[key]
    rows = [[Button(("✅ " if v == current else "") + v, callback_data=f"set:{key}:{v}")]
            for v in CHOICES[key]]
    return Markup(rows + [[Button("⬅️ Back", callback_data="menu:settings")]])


def main_keyboard() -> Markup:
    return Markup([[Button("⚙️ Settings", callback_data="menu:settings"),
                    Button("❓ Help", callback_data="menu:help")]])


HELP = ("**Manual:** chapter bhejo → ✍️ Manual → texts.json AI se translate karwao → .json wapas bhejo\n"
        "**Auto:** pehle `/key API_KEY`, phir chapter → 🤖 Auto\n"
        "`/cancel` rokna · `/done` naya chapter · `/model NAME` · font: .ttf bhejo")
CANCEL = Markup([[Button("❌ Cancel", callback_data="menu:cancel")]])


def status_text(job, log_text) -> str:
    extract = re.findall(r"استخراج متن: (\d+)/(\d+)", log_text)
    clean = re.findall(r"پاکسازی متن: (\d+)/(\d+)", log_text)
    done, total = map(int, extract[-1]) if extract else (0, 0)
    cleaned = int(clean[-1][0]) if clean else 0
    pct = min(99, int(99 * (done + cleaned) / (2 * total))) if total else 0
    stage = "⚙️ Engine start ho raha hai"
    if "ذخیرهٔ نهایی" in log_text:
        stage, pct = "💾 File save ho rahi hai", 99
    elif total and done == total:
        stage = "🧹 Cleaning / likhai"
    elif "[TIME] startup" in log_text:
        stage = "🔍 Bubble + OCR"
    return card(job, stage, pct, f"{done}/{total or '?'}", f"Cleaned: `{cleaned}/{total or '?'}`")


def card(job, stage, pct, pages="?", extra="") -> str:
    cfg, secs = job["cfg"], int(time.time() - job["t0"])
    bar = "▓" * (pct // 10) + "░" * (10 - pct // 10)
    return (f"📊 **Translation Status**\nMode: `{job['mode']}`\nStep: {job['step']}\n"
            f"Stage: {stage}\nProgress: [{bar}] {pct}%\nPages: `{pages}`\n{extra}\n"
            f"⏱ `{secs // 60}m {secs % 60:02d}s`\n"
            f"⚙️ {cfg['lang']} · {settings(job['uid'])['format']} · SFX {cfg['sfx']}")


async def show(job, text):
    try:
        await job["status"].edit_text(text, reply_markup=CANCEL)
    except Exception:       # unchanged text or Telegram rate limit: skip this tick
        pass


def short_error(log_text) -> str:
    lines = [l for l in log_text.splitlines() if l.strip() and "onnxruntime:" not in l]
    errors = [l for l in lines if l.startswith("Error:")]
    text = errors[-1] if errors else "\n".join(lines[-6:])
    return re.sub(r"/\S*/", "", text)[-700:]


def drop_job(uid):
    job = jobs.pop(uid, None)
    if job:
        if job.get("proc") and job["proc"].returncode is None:
            job["proc"].kill()
        shutil.rmtree(job["dir"], ignore_errors=True)


def source_of(job) -> str:
    files = sorted(job["dir"].joinpath("input").iterdir())
    if not files:
        raise RuntimeError("Koi input file nahi hai")
    return str(files[0].parent if files[0].suffix.lower() in IMAGES else files[0])


async def run_cli(job, *args):
    cfg = job["cfg"]
    cmd = [sys.executable, str(ROOT / "manga_cli.py"), *args,
           "--lang", cfg["lang"], "--ocr-lang", cfg["ocr"]]
    if cfg["sfx"] == "skip":
        cmd.append("--bubbles-only")
    if cfg["font"] and Path(cfg["font"]).is_file():
        cmd += ["--font", cfg["font"]]
    log = job["dir"] / "log.txt"
    with open(log, "wb") as out:
        job["proc"] = await asyncio.create_subprocess_exec(
            *cmd, stdout=out, stderr=out, cwd=ROOT, env={**os.environ, "PYTHONUNBUFFERED": "1"})
        waiter = asyncio.ensure_future(job["proc"].wait())
        while not (await asyncio.wait([waiter], timeout=5))[0]:
            await show(job, status_text(job, log.read_text(errors="replace")))
    if waiter.result():
        raise RuntimeError(short_error(log.read_text(errors="replace")))


def llm_translate(texts_path, out_path, provider, key, model, chunk=60):
    """Fill the exported JSON through an OpenAI-compatible chat endpoint."""
    doc = json.loads(Path(texts_path).read_text(encoding="utf-8"))
    result = {}
    for start in range(0, len(doc["blocks"]), chunk):
        part = {"blocks": doc["blocks"][start:start + chunk]}
        for attempt in range(3):
            r = requests.post(
                f"{PROVIDERS[provider][0]}/chat/completions", timeout=180,
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "messages": [
                    {"role": "system", "content": doc["instructions"]},
                    {"role": "user", "content": json.dumps(part, ensure_ascii=False)}]})
            if r.status_code in (429, 500, 502, 503) and attempt < 2:
                time.sleep(20 * (attempt + 1))
                continue
            if not r.ok:
                raise RuntimeError(f"API error {r.status_code}: {r.text[:300]}")
            text = r.json()["choices"][0]["message"]["content"]
            try:
                reply = json.loads(text[text.index("{"):text.rindex("}") + 1])
                result.update({b["id"]: b["translation"] for b in reply["blocks"]})
            except (ValueError, KeyError, TypeError):
                if attempt < 2:
                    continue
                raise RuntimeError("Model ne sahi JSON nahi diya")
            break
    Path(out_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


async def render(job, message):
    fmt = settings(job["uid"])["format"]
    output = job["dir"] / f"translated.{fmt}"
    output.with_suffix(".missing.json").unlink(missing_ok=True)
    await run_cli(job, "import", "-i", source_of(job), "-o", str(output), "-j", *job["json"])
    counts = re.findall(r"\((\d+)/(\d+) translated\)", (job["dir"] / "log.txt").read_text(errors="replace"))
    done, total = counts[-1] if counts else ("?", "?")
    await show(job, card(job, "📤 Upload ho rahi hai", 99))
    await message.reply_document(str(output), caption=f"✅ Translated: {done}/{total} blocks")
    missing = output.with_suffix(".missing.json")
    if missing.exists():
        await message.reply_document(str(missing), caption="Ye blocks reh gaye. Translate karke wapas bhejo.")


async def process(uid, message, mode):
    """Background task: export (+ API translate + render when mode is auto) or re-render."""
    job = jobs[uid]
    job["t0"], job["uid"] = time.time(), uid
    if mode != "render":
        job["mode"] = "Manual" if mode == "manual" else "Auto"
    job["step"] = "⏳ Queue me hai" if engine_lock.locked() else "Shuru"
    job["status"] = await message.reply_text(card(job, "⏳ Wait", 0), reply_markup=CANCEL)
    try:
        async with engine_lock:
            if jobs.get(uid) is not job:
                return
            if mode != "render":
                texts = job["dir"] / "texts.json"
                job["step"] = "1/2 · Text nikalna" if mode == "manual" else "1/3 · Text nikalna"
                await run_cli(job, "export", "-i", source_of(job), "-j", str(texts))
                count = len(json.loads(texts.read_text(encoding="utf-8"))["blocks"])
            if mode == "manual":
                await message.reply_document(
                    str(texts), caption=f"📝 {count} blocks. AI se translate karwao aur .json file wapas bhejo.")
                done_note = f"✅ Step 1 complete: {count} blocks.\n⬆️ Ab translated .json ka intezaar hai."
            else:
                if mode == "auto":
                    cfg = job["cfg"]
                    answer = job["dir"] / "auto.json"
                    job["step"] = "2/3 · AI translation"
                    await show(job, card(job, f"🤖 {count} blocks translate ho rahe hain", 50))
                    await asyncio.to_thread(
                        llm_translate, texts, answer, cfg["provider"], job["key"],
                        cfg["model"] or PROVIDERS[cfg["provider"]][1])
                    job["json"].append(str(answer))
                if jobs.get(uid) is not job:
                    return
                job["step"] = "3/3 · Page banana" if mode == "auto" else "2/2 · Page banana"
                await render(job, message)
                done_note = f"✅ Complete ({int(time.time() - job['t0'])}s). Naya chapter: /done"
            job["state"] = "waiting"
        await job["status"].edit_text(done_note)
    except Exception as e:
        if jobs.get(uid) is job:        # silent if the user cancelled
            if mode == "render":
                job["json"].pop()       # a bad reply must not break the next try
                job["state"] = "waiting"
            else:
                job["state"] = "collect"
            retry = None if mode == "render" else Markup([[
                Button("✍️ Manual", callback_data="go:manual"), Button("🤖 Auto", callback_data="go:auto")]])
            await job["status"].edit_text(f"❌ Error:\n{str(e)[-700:]}", reply_markup=retry)


async def on_command(client, message):
    uid = message.from_user.id
    cmd, *args = message.command
    if cmd == "start":
        await message.reply_text("📚 **Manga Translator**\nZIP / PDF / photos bhejo.", reply_markup=main_keyboard())
    elif cmd == "settings":
        await message.reply_text("⚙️ **Settings**", reply_markup=settings_keyboard(uid))
    elif cmd in ("cancel", "done"):
        drop_job(uid)
        await message.reply_text("Saaf kar diya.")
    elif cmd == "model":
        set_setting(uid, "model", args[0] if args else "")
        await message.reply_text(f"Model: {args[0] if args else 'default'}")
    elif cmd == "key":
        await message.delete()          # keep the key out of chat history
        if args:
            keys[uid] = args[0]
        await client.send_message(uid, "Key save ho gayi (sirf memory me)." if args else "Use: /key API_KEY")


async def on_file(client, message):
    uid = message.from_user.id
    doc = message.document
    name = (doc.file_name or "") if doc else "photo.jpg"
    ext = Path(name).suffix.lower()

    if ext in (".ttf", ".otf"):
        path = DATA / "fonts" / f"user_{uid}{ext}"
        await message.download(file_name=str(path))
        set_setting(uid, "font", str(path))
        return await message.reply_text("✅ Font set.")

    job = jobs.get(uid)
    if ext in (".json", ".txt"):
        if not job or job["state"] != "waiting":
            return await message.reply_text("Abhi JSON ka intezaar nahi hai. Pehle chapter bhejo.")
        job["state"] = "busy"
        path = job["dir"] / f"reply_{message.id}.json"
        await message.download(file_name=str(path))
        job["json"].append(str(path))
        return asyncio.create_task(process(uid, message, "render"))

    if ext not in IMAGES + (".zip", ".pdf", ".cbz"):
        return await message.reply_text("ZIP / PDF / CBZ / photo / JSON / font bhejo.")
    if job and job["state"] != "collect":
        return await message.reply_text("Pehla job chal raha hai. /done ya /cancel karo.")

    first = job is None
    if first:
        job = jobs[uid] = {"dir": WORK / f"{uid}_{message.id}", "state": "collect",
                           "json": [], "pending": 0, "kind": None}
        (job["dir"] / "input").mkdir(parents=True, exist_ok=True)
    kind = "images" if ext in IMAGES else "archive"
    if job["kind"] and (kind == "archive" or job["kind"] == "archive"):
        return await message.reply_text("Ek job me ek ZIP/PDF, ya sirf photos.")
    job["kind"] = kind
    job["pending"] += 1
    if first:
        await message.reply_text("Saari files bhej do, phir mode chuno:", reply_markup=Markup([[
            Button("✍️ Manual", callback_data="go:manual"), Button("🤖 Auto", callback_data="go:auto")]]))
    try:
        suffix = ".zip" if ext == ".cbz" else ext
        await message.download(file_name=str(job["dir"] / "input" / f"{message.id:012d}{suffix}"))
    finally:
        job["pending"] -= 1


async def on_button(client, query):
    uid = query.from_user.id
    action, value, *rest = query.data.split(":")
    if action == "set":
        set_setting(uid, value, rest[0])
        if value == "provider":
            set_setting(uid, "model", "")
            keys.pop(uid, None)      # never send one provider's key to another
    if action in ("set", "menu", "open"):
        if value == "cancel":
            drop_job(uid)
            await query.message.edit_text("❌ Cancel kar diya.")
        elif value == "close":
            await query.message.edit_text("✅ Settings save. Ab chapter bhejo.")
        elif value == "help":
            await query.message.edit_text(HELP, reply_markup=main_keyboard())
        elif action == "open":
            await query.message.edit_text(f"{LABELS[value]} chuno:", reply_markup=option_keyboard(uid, value))
        else:
            await query.message.edit_text("⚙️ **Settings**", reply_markup=settings_keyboard(uid))
        return await query.answer()

    job = jobs.get(uid)
    if not job or job["state"] != "collect":
        return await query.answer("Koi naya job nahi hai.", show_alert=True)
    if job["pending"]:
        return await query.answer("Download chal raha hai, thoda ruko.", show_alert=True)
    cfg = settings(uid)
    if value == "auto":
        key = keys.get(uid) or (os.environ.get("LLM_API_KEY") if cfg["provider"] == "gemini" else None)
        if not key:
            return await query.answer("Pehle /key API_KEY bhejo.", show_alert=True)
        if not (cfg["model"] or PROVIDERS[cfg["provider"]][1]):
            return await query.answer("Pehle /model NAME set karo.", show_alert=True)
        job["key"] = key
    job["cfg"], job["state"] = cfg, "busy"
    await query.answer()
    asyncio.create_task(process(uid, query.message, value))


async def main():
    missing = [v for v in ("API_ID", "API_HASH", "BOT_TOKEN") if not os.environ.get(v)]
    if missing or not USERS:
        sys.exit(f"Secrets missing: {', '.join(missing) or 'AUTHORIZED_USERS'}")
    from pyrogram.handlers import CallbackQueryHandler, MessageHandler
    app = Client("MangaBot", api_id=int(os.environ["API_ID"]), api_hash=os.environ["API_HASH"],
                 bot_token=os.environ["BOT_TOKEN"], workdir=str(ROOT))
    allowed = filters.user(list(USERS)) & filters.private
    app.add_handler(MessageHandler(
        on_command, filters.command(["start", "settings", "cancel", "done", "model", "key"]) & allowed))
    app.add_handler(MessageHandler(on_file, (filters.document | filters.photo) & allowed))
    app.add_handler(CallbackQueryHandler(on_button, filters.user(list(USERS))))
    async with app:
        print("Bot chal raha hai")
        await idle()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
