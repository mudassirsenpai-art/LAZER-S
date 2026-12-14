#!/usr/bin/env python3
"""Telegram bot for Manga-AutoTranslate: Manual (JSON) and Auto (OpenAI-compatible API) modes.

Env: API_ID, API_HASH, BOT_TOKEN, AUTHORIZED_USERS (comma ids), optional LLM_API_KEY.
"""
import asyncio
import json
import os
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


def settings_keyboard(uid) -> Markup:
    cfg = settings(uid)
    return Markup([[Button(f"{key}: {cfg[key]}", callback_data=f"set:{key}")] for key in CHOICES])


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
        job["proc"] = await asyncio.create_subprocess_exec(*cmd, stdout=out, stderr=out, cwd=ROOT)
        code = await job["proc"].wait()
    if code:
        raise RuntimeError(log.read_text(errors="replace")[-700:])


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
    fmt = settings(message.chat.id)["format"]
    output = job["dir"] / f"translated.{fmt}"
    await run_cli(job, "import", "-i", source_of(job), "-o", str(output), "-j", *job["json"])
    await message.reply_document(str(output))
    missing = output.with_suffix(".missing.json")
    if missing.exists():
        await message.reply_document(str(missing), caption="Ye blocks reh gaye. Translate karke wapas bhejo.")
    else:
        await message.reply_text("✅ Complete. Naya chapter bhejne se pehle /done")


async def process(uid, message, mode):
    """Background task: export (+ API translate + render when mode is auto) or re-render."""
    job = jobs[uid]
    status = await message.reply_text("⏳ Queue / processing... (/cancel se roko)")
    try:
        async with engine_lock:
            if jobs.get(uid) is not job:
                return
            if mode != "render":
                texts = job["dir"] / "texts.json"
                await run_cli(job, "export", "-i", source_of(job), "-j", str(texts))
            if mode == "manual":
                await message.reply_document(
                    str(texts), caption="Ise AI se translate karwao aur .json file wapas bhejo.")
                job["state"] = "waiting"
            else:
                if mode == "auto":
                    cfg = job["cfg"]
                    answer = job["dir"] / "auto.json"
                    await asyncio.to_thread(
                        llm_translate, texts, answer, cfg["provider"], job["key"],
                        cfg["model"] or PROVIDERS[cfg["provider"]][1])
                    job["json"].append(str(answer))
                if jobs.get(uid) is not job:
                    return
                await render(job, message)
                job["state"] = "waiting"
        await status.delete()
    except Exception as e:
        if jobs.get(uid) is job:        # silent if the user cancelled
            job["state"] = "waiting" if job["json"] else "collect"
            await status.edit_text(f"❌ Error:\n{str(e)[-800:]}")


async def on_command(client, message):
    uid = message.from_user.id
    cmd, *args = message.command
    if cmd == "start":
        await message.reply_text(
            "Chapter bhejo (ZIP / PDF / photos), phir Manual ya Auto chuno.\n"
            "/settings, /model NAME, /key API_KEY, /cancel, /done\nFont badalne ke liye .ttf/.otf bhejo.")
    elif cmd == "settings":
        await message.reply_text("Badalne ke liye tap karo:", reply_markup=settings_keyboard(uid))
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
    if ext == ".json":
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
    action, value = query.data.split(":", 1)
    if action == "set":
        options = CHOICES[value]
        current = settings(uid)[value]
        set_setting(uid, value, options[(options.index(current) + 1) % len(options)]
                    if current in options else options[0])
        if value == "provider":
            set_setting(uid, "model", "")
            keys.pop(uid, None)      # never send one provider's key to another
        await query.message.edit_reply_markup(settings_keyboard(uid))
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
