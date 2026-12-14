# Manual mode, CLI aur Telegram bot

Ye files repo ke root me copy karo (workflow `.github/workflows/` me).

## CLI
    pip install -r requirements.txt
    python manga_cli.py export -i chapter.zip -j texts.json --lang roman-urdu
    python manga_cli.py import -i chapter.zip -j translated.json -o out.pdf --lang roman-urdu
Missing blocks: `-j translated.json missing_done.json`
SFX chhodna ho to dono commands me `--bubbles-only`.

## Bot
    pip install -r requirements.txt pyrogram tgcrypto
    export API_ID=... API_HASH=... BOT_TOKEN=... AUTHORIZED_USERS=123456
    python tg_bot.py
GitHub Actions: yahi naam Secrets me daalo (LLM_API_KEY optional, Gemini ke liye), phir workflow chalao.
Repo private rakho: bot_data (settings, fonts) repo me commit hota hai.

`.gitignore` me ye jodo: `bot_work/`, `*.session`, `*.session-journal`
