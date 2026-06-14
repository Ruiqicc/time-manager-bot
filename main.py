#!/usr/bin/env python3
"""
Time Manager Bot — AI secretary connecting Notion tasks with Telegram check-ins.
Scheduled check-ins at 9:00 / 12:00 / 18:00. Replies update Notion automatically.
"""

import asyncio
import json
import logging
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import anthropic
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from notion_client import AsyncClient as NotionClient
from telegram import Bot, Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

load_dotenv()

NOTION_TOKEN    = os.getenv("NOTION_TOKEN")
NOTION_DB_ID    = os.getenv("NOTION_DB_ID")
TELEGRAM_TOKEN  = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID"))
ANTHROPIC_KEY   = os.getenv("ANTHROPIC_API_KEY")
TZ              = ZoneInfo(os.getenv("TIMEZONE", "America/New_York"))

notion = NotionClient(auth=NOTION_TOKEN)
claude = anthropic.AsyncAnthropic(api_key=ANTHROPIC_KEY)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger(__name__)

# Rolling conversation history kept across the day; reset each morning
history: list[dict] = []

SYSTEM = """你是一个严格但有温度的时间管理私人秘书。你帮助用户管理 Notion 任务并追踪进度。

你的工作方式：
- 早中晚主动 check-in，语气简洁专业
- 分析延误规律，识别用户容易卡住的任务类型
- 当任务延误时给出具体重排建议，而不是空泛鼓励
- 每次回复不超过 180 字

当用户汇报进度时，在回复末尾附上 JSON 操作指令：
```json
{"updates": [{"task_id": "页面ID", "status": "Done或In progress或Not started或Canceled"}]}
```
不需要更新时 updates 为空数组。

可用的 status 值：Not started / In progress / Done / Canceled

用中文回复。"""


# ── Notion helpers ────────────────────────────────────────────────────────────

def _parse_task(page: dict) -> dict:
    p = page["properties"]

    name = ""
    if p.get("Name", {}).get("title"):
        name = p["Name"]["title"][0]["plain_text"]

    status = p.get("Status", {}).get("status", {}).get("name", "Not started")

    priority = [t["name"] for t in p.get("Multi-select", {}).get("multi_select", [])]

    due = None
    date_prop = p.get("Due date", {}).get("date")
    if date_prop:
        due = date_prop.get("start")

    project = ""
    sel = p.get("Project", {}).get("select")
    if sel:
        project = sel.get("name", "")

    hours = p.get("except", {}).get("number")

    return {
        "id":      page["id"],
        "name":    name,
        "status":  status,
        "priority": priority,
        "due":     due,
        "project": project,
        "hours":   hours,
    }


async def fetch_tasks() -> list[dict]:
    today = date.today().isoformat()
    resp = await notion.databases.query(
        database_id=NOTION_DB_ID,
        filter={
            "or": [
                {"property": "Due date", "date": {"equals": today}},
                {
                    "and": [
                        {"property": "Due date",  "date":   {"before": today}},
                        {"property": "Status",    "status": {"does_not_equal": "Done"}},
                        {"property": "Status",    "status": {"does_not_equal": "Canceled"}},
                    ]
                },
            ]
        },
    )
    return [_parse_task(p) for p in resp["results"]]


async def set_status(task_id: str, status: str):
    await notion.pages.update(
        page_id=task_id,
        properties={"Status": {"status": {"name": status}}},
    )
    log.info("Updated %s → %s", task_id[:8], status)


def tasks_to_text(tasks: list[dict]) -> str:
    if not tasks:
        return "今天暂无任务。"
    today = date.today().isoformat()
    lines = []
    for t in tasks:
        pri  = f"[{', '.join(t['priority'])}]" if t['priority'] else ""
        hrs  = f"{t['hours']}h" if t['hours'] else ""
        proj = f"({t['project']})" if t['project'] else ""
        flag = " ⚠️逾期" if t['due'] and t['due'] < today else ""
        lines.append(
            f"· [{t['status']}] {t['name']} {pri} {hrs} {proj}{flag} | id:{t['id']}"
        )
    return "\n".join(lines)


# ── Claude helper ─────────────────────────────────────────────────────────────

async def ask_claude(user_msg: str) -> str:
    history.append({"role": "user", "content": user_msg})
    if len(history) > 24:
        del history[:2]   # drop oldest pair

    resp = await claude.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=512,
        system=SYSTEM,
        messages=history,
    )
    reply = resp.content[0].text
    history.append({"role": "assistant", "content": reply})
    return reply


def strip_json(text: str) -> str:
    return text.split("```json")[0].strip()


async def apply_updates(reply: str):
    if "```json" not in reply:
        return
    try:
        blob = reply.split("```json")[1].split("```")[0].strip()
        data = json.loads(blob)
        for item in data.get("updates", []):
            await set_status(item["task_id"], item["status"])
    except Exception as e:
        log.warning("Could not parse task updates: %s", e)


# ── Scheduled check-ins ───────────────────────────────────────────────────────

async def morning_checkin(bot: Bot):
    global history
    history = []   # fresh start each day
    _mark_sent("morning")
    tasks = await fetch_tasks()
    now   = datetime.now(TZ).strftime("%Y年%m月%d日")
    msg   = (
        f"早上好，今天是 {now}。\n\n任务清单：\n{tasks_to_text(tasks)}\n\n"
        "请给我今日计划简报，按优先级排序，并提醒我最容易拖延的风险点。"
    )
    reply = await ask_claude(msg)
    await bot.send_message(TELEGRAM_CHAT_ID, f"☀️ 早安\n\n{strip_json(reply)}")


async def noon_checkin(bot: Bot):
    _mark_sent("noon")
    tasks = await fetch_tasks()
    msg   = (
        f"现在是中午。任务状态：\n{tasks_to_text(tasks)}\n\n"
        "请问我上午的进展，分析是否有延误，如果有，帮我重新安排下午优先级。"
    )
    reply = await ask_claude(msg)
    await bot.send_message(TELEGRAM_CHAT_ID, f"🌞 午间 check-in\n\n{strip_json(reply)}")


async def evening_checkin(bot: Bot):
    _mark_sent("evening")
    tasks = await fetch_tasks()
    msg   = (
        f"现在是傍晚 6 点。今日任务状态：\n{tasks_to_text(tasks)}\n\n"
        "请做今日复盘：完成了什么，哪里拖延了，分析原因，并给出明天的注意事项。"
    )
    reply = await ask_claude(msg)
    await bot.send_message(TELEGRAM_CHAT_ID, f"🌙 晚间复盘\n\n{strip_json(reply)}")


# ── Telegram message handler ──────────────────────────────────────────────────

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text  = update.message.text
    tasks = await fetch_tasks()
    msg   = f"用户回复：{text}\n\n当前任务状态：\n{tasks_to_text(tasks)}"

    reply = await ask_claude(msg)
    await apply_updates(reply)
    await context.bot.send_message(TELEGRAM_CHAT_ID, strip_json(reply))


# ── Startup catch-up ─────────────────────────────────────────────────────────

_STATE_FILE = Path(__file__).parent / ".checkin_state.json"

def _load_state() -> dict:
    if _STATE_FILE.exists():
        return json.loads(_STATE_FILE.read_text())
    return {}

def _mark_sent(key: str):
    state = _load_state()
    state[key] = date.today().isoformat()
    _STATE_FILE.write_text(json.dumps(state))


async def startup_catchup(bot: Bot):
    """If a scheduled check-in was missed because the computer was off, send it now."""
    now = datetime.now(TZ)
    hour = now.hour
    today = date.today().isoformat()
    state = _load_state()

    if 9 <= hour < 12 and state.get("morning") != today:
        _mark_sent("morning")
        await morning_checkin(bot)
    elif 12 <= hour < 18 and state.get("noon") != today:
        _mark_sent("noon")
        await noon_checkin(bot)
    elif 18 <= hour <= 23 and state.get("evening") != today:
        _mark_sent("evening")
        await evening_checkin(bot)


# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    bot = app.bot
    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(morning_checkin, "cron", hour=9,  minute=0,  args=[bot])
    scheduler.add_job(noon_checkin,    "cron", hour=12, minute=0,  args=[bot])
    scheduler.add_job(evening_checkin, "cron", hour=18, minute=0,  args=[bot])
    scheduler.start()

    log.info("Time Manager Bot running. Check-ins at 09:00 / 12:00 / 18:00 %s", TZ)

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    asyncio.create_task(startup_catchup(bot))

    try:
        await asyncio.Event().wait()   # run forever
    finally:
        scheduler.shutdown()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
