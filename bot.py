"""Telegram-бот: пингует IP и сообщает, когда пропал/появился свет."""

import asyncio
import json
import logging
import os
import platform
import time
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
TARGET_IP = os.environ["TARGET_IP"]
# Telegram ID пользователей, которым разрешён бот (через запятую).
# Пусто -> бот открыт для всех.
ALLOWED_USERS = {
    int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x
}

# Кто нажал /start — им шлём уведомления, если ALLOWED_USERS пуст.
SUBSCRIBERS_FILE = Path(__file__).with_name("subscribers.json")


def load_subscribers() -> set[int]:
    try:
        return set(json.loads(SUBSCRIBERS_FILE.read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        return set()


def add_subscriber(user_id: int) -> None:
    if user_id not in subscribers:
        subscribers.add(user_id)
        SUBSCRIBERS_FILE.write_text(json.dumps(sorted(subscribers)), encoding="utf-8")


subscribers = load_subscribers()


def is_allowed(user_id: int) -> bool:
    return not ALLOWED_USERS or user_id in ALLOWED_USERS


def recipients() -> set[int]:
    return ALLOWED_USERS if ALLOWED_USERS else subscribers

PING_INTERVAL = float(os.getenv("PING_INTERVAL", "5"))  # сек между проверками
PING_TIMEOUT = float(os.getenv("PING_TIMEOUT", "2"))  # сек ожидания ответа
FAIL_THRESHOLD = int(os.getenv("FAIL_THRESHOLD", "3"))  # неудач подряд -> "свет отключили"
RECOVER_THRESHOLD = int(os.getenv("RECOVER_THRESHOLD", "2"))  # успехов подряд -> "свет включили"

logging.basicConfig(
    level=logging.WARNING,  # только предупреждения и ошибки
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("ping_bot")

IS_WINDOWS = platform.system() == "Windows"


class State:
    online: bool | None = None  # None — ещё не определили после запуска
    fails = 0
    successes = 0
    first_fail_at: float | None = None
    first_success_at: float | None = None
    changed_at = time.time()


state = State()


async def ping(ip: str) -> bool:
    """Один ICMP-пинг через системную утилиту ping."""
    if IS_WINDOWS:
        cmd = ["ping", "-n", "1", "-w", str(int(PING_TIMEOUT * 1000)), ip]
    else:
        cmd = ["ping", "-c", "1", "-W", str(max(1, int(PING_TIMEOUT))), ip]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=PING_TIMEOUT + 3)
    except asyncio.TimeoutError:
        proc.kill()
        return False

    # На Windows ping может вернуть код 0 при "Destination host unreachable",
    # поэтому проверяем наличие TTL в ответе — он есть только у реального ответа.
    return proc.returncode == 0 and b"ttl=" in out.lower()


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин"
    return f"{s} сек"


def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


async def send_with_retry(bot: Bot, chat_id: int, text: str) -> None:
    for attempt in range(1, 6):
        try:
            await bot.send_message(chat_id, text)
            return
        except Exception as e:  # сеть, лимиты Telegram, юзер не нажал /start и т.п.
            log.warning("Не удалось отправить %s (попытка %s): %s", chat_id, attempt, e)
            await asyncio.sleep(5 * attempt)
    log.error("Сообщение для %s так и не отправлено: %s", chat_id, text)


async def notify(bot: Bot, text: str) -> None:
    targets = recipients()
    if not targets:
        log.warning("Некому отправить (никто не нажал /start): %s", text)
        return
    await asyncio.gather(*(send_with_retry(bot, uid, text) for uid in targets))


async def monitor(bot: Bot) -> None:
    log.info("Мониторинг %s: интервал %ss, порог %s/%s",
             TARGET_IP, PING_INTERVAL, FAIL_THRESHOLD, RECOVER_THRESHOLD)
    while True:
        now = time.time()
        ok = await ping(TARGET_IP)

        if ok:
            if state.successes == 0:
                state.first_success_at = now
            state.successes += 1
            state.fails = 0
        else:
            if state.fails == 0:
                state.first_fail_at = now
            state.fails += 1
            state.successes = 0

        # Первое определение после запуска — молча, без уведомления,
        # чтобы перезапуск бота не слал повторных сообщений.
        if state.online is None:
            if state.fails >= FAIL_THRESHOLD:
                state.online = False
                state.changed_at = state.first_fail_at or now
            elif state.successes >= RECOVER_THRESHOLD:
                state.online = True
                state.changed_at = state.first_success_at or now

        elif state.online and state.fails >= FAIL_THRESHOLD:
            state.online = False
            state.changed_at = state.first_fail_at or now
            await notify(bot, f"🔴 Свет отключили ({fmt_time(state.changed_at)})")

        elif not state.online and state.successes >= RECOVER_THRESHOLD:
            on_at = state.first_success_at or now
            outage = on_at - state.changed_at
            state.online = True
            state.changed_at = on_at
            await notify(
                bot,
                f"🟢 Свет включили ({fmt_time(on_at)})\n"
                f"Не было света: {fmt_duration(outage)}",
            )

        await asyncio.sleep(PING_INTERVAL)


dp = Dispatcher()


@dp.message.outer_middleware()
async def access_middleware(handler, message: Message, data):
    """Если ALLOWED_USERS задан — пропускаем только их, иначе всех."""
    user = message.from_user
    if user and is_allowed(user.id):
        return await handler(message, data)
    log.info("Отказ в доступе: id=%s username=%s", user and user.id, user and user.username)
    await message.answer("⛔ У вас нет доступа к боту.")


@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    user = message.from_user
    add_subscriber(user.id)
    # ID только в консоль (никуда не сохраняется) — пригодится для ALLOWED_USERS
    print(f"/start: id={user.id} username={user.username}", flush=True)
    if state.online is None:
        text = "⏳ Проверяю, есть ли свет… Нажмите /start через 15 секунд."
    elif state.online:
        text = f"🟢 Свет есть (с {fmt_time(state.changed_at)})"
    else:
        text = f"🔴 Света нет (с {fmt_time(state.changed_at)})"
    await message.answer(text)


async def main() -> None:
    bot = Bot(BOT_TOKEN)
    monitor_task = asyncio.create_task(monitor(bot))
    try:
        await dp.start_polling(bot)
    finally:
        monitor_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
