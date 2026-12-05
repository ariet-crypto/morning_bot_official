"""
Утренняя сводка в Telegram: погода и одежда, расписание, зал, время на сборы.

Как работает: iPhone при выключении будильника открывает адрес /wake?token=...,
бот собирает сводку и присылает её в Telegram.

Запуск:
    pip install aiohttp tzdata
    python morning_bot.py
"""
import asyncio
import datetime as dt
import hmac
import html
import os
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

# ───────────────────────── НАСТРОЙКИ (меняй здесь) ─────────────────────────
LEAVE_TIME = dt.time(7, 30)      # во сколько выходишь из дома
FALLBACK_TIME = dt.time(7, 20)   # если за утро сводка не пришла, бот сам отправит её в это время
GYM_DAYS = {1, 3, 5}             # дни с залом: 0=пн, 1=вт, 2=ср, 3=чт, 4=пт, 5=сб, 6=вс

# Расписание уроков. Дня нет в списке = уроков нет (суббота и воскресенье).
SCHEDULE = {
    0: ["1. Информатика", "2. Математика", "3. Русский язык", "4. История",
        "5. Физика", "6. Физра", "7. ЧиЗ"],
    1: ["1. Английский язык", "2. География", "3. Химия", "4. Кыргызский язык",
        "5. Биология", "6. Физра", "7. Классный час"],
    2: ["1. Кыргызский язык", "2. География", "3. Русский язык", "4. Литература",
        "5. Человек и общество (ЧИО)", "6. Химия"],
    3: ["1. Математика", "2. Математика", "3. Ирр", "4. Информатика",
        "5. Английский язык", "6. Физика"],
    4: ["1. Биология", "2. Математика", "3. Физика", "4. Литература",
        "5. Адабият", "6. История", "7. Человек и его здоровье (ЧиЗ)"],
}
# ───────────────────────────────────────────────────────────────────────────

# Секреты берутся из переменных окружения, в файл их писать не нужно
BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
SECRET = os.environ["SECRET"]
LAT = float(os.environ["LAT"])
LON = float(os.environ["LON"])
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Moscow")
PORT = int(os.environ.get("PORT", "8080"))

TZ = ZoneInfo(TIMEZONE)
TIMEOUT = aiohttp.ClientTimeout(total=15)

WEEKDAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря"]

# Защита от повторов: сводка уходит один раз в день
state = {"last_date": None}
lock = asyncio.Lock()


# ───────────────────────────── ПОГОДА ─────────────────────────────
WEATHER_KEYS = ("temperature_2m", "apparent_temperature", "weather_code", "rain", "showers",
                "snowfall", "precipitation_probability", "wind_speed_10m", "wind_gusts_10m")


async def fetch_open_meteo(session):
    params = {
        "latitude": LAT,
        "longitude": LON,
        "hourly": ",".join(WEATHER_KEYS),
        "wind_speed_unit": "ms",
        "timezone": TIMEZONE,
        "forecast_days": 1,
    }
    async with session.get("https://api.open-meteo.com/v1/forecast", params=params) as r:
        r.raise_for_status()
        return (await r.json())["hourly"]


def symbol_to_code(symbol):
    """Переводим название погоды из met.no в коды, которые понимает остальной код."""
    s = symbol.lower()
    if "thunder" in s:
        return 95
    if "snow" in s or "sleet" in s:
        return 73
    if "rain" in s:
        return 63
    if "fog" in s:
        return 45
    if "partlycloudy" in s or "fair" in s:
        return 2
    if "clearsky" in s:
        return 0
    return 3


def wind_chill(temp, wind_ms):
    """Температура «как ощущается» с учётом ветра (формула для холода)."""
    kmh = wind_ms * 3.6
    if temp <= 10 and kmh > 4.8:
        return 13.12 + 0.6215 * temp - 11.37 * kmh ** 0.16 + 0.3965 * temp * kmh ** 0.16
    return temp


async def fetch_met_no(session):
    """Запасной источник погоды: met.no (норвежская метеослужба)."""
    params = {"lat": round(LAT, 4), "lon": round(LON, 4)}
    headers = {"User-Agent": "morning-school-bot/1.0 personal-project"}
    async with session.get("https://api.met.no/weatherapi/locationforecast/2.0/complete",
                           params=params, headers=headers) as r:
        r.raise_for_status()
        data = await r.json()

    today = dt.datetime.now(TZ).date()
    by_hour = {}
    for item in data["properties"]["timeseries"]:
        t = dt.datetime.fromisoformat(item["time"].replace("Z", "+00:00")).astimezone(TZ)
        if t.date() == today:
            by_hour[t.hour] = item["data"]
    if not by_hour:
        raise RuntimeError("met.no: нет данных на сегодня")

    out = {k: [] for k in WEATHER_KEYS}
    for hour in range(24):
        # Прошедших часов в прогнозе нет, берём ближайший доступный
        d = by_hour[min(by_hour, key=lambda x: abs(x - hour))]
        det = d["instant"]["details"]
        n1 = d.get("next_1_hours") or {}
        n1_det = n1.get("details") or {}
        symbol = (n1.get("summary") or d.get("next_6_hours", {}).get("summary") or {}).get("symbol_code", "cloudy")

        temp = det.get("air_temperature", 0)
        wind = det.get("wind_speed", 0)
        amount = n1_det.get("precipitation_amount", 0) or 0
        prob = n1_det.get("probability_of_precipitation")
        if prob is None:
            prob = 60 if amount >= 0.1 else 0
        is_snow = "snow" in symbol or "sleet" in symbol

        out["temperature_2m"].append(temp)
        out["apparent_temperature"].append(wind_chill(temp, wind))
        out["weather_code"].append(symbol_to_code(symbol))
        out["rain"].append(0 if is_snow else amount)
        out["showers"].append(0)
        out["snowfall"].append(amount if is_snow else 0)
        out["precipitation_probability"].append(prob)
        out["wind_speed_10m"].append(wind)
        out["wind_gusts_10m"].append(det.get("wind_speed_of_gust", wind))
    return out


async def get_weather(session):
    """Пробуем Open-Meteo, при отказе (например, 429) переключаемся на met.no."""
    for fetch in (fetch_open_meteo, fetch_met_no, fetch_open_meteo, fetch_met_no):
        try:
            return await fetch(session)
        except Exception as e:
            print(f"{fetch.__name__}: {e}")
            await asyncio.sleep(2)
    raise RuntimeError("ни один сервис погоды не ответил")


def fmt_temp(x):
    v = round(x)
    if v > 0:
        return f"+{v}°"
    if v < 0:
        return f"−{abs(v)}°"
    return "0°"


def weather_text(code):
    if code == 0:
        return "ясно"
    if code in (1, 2):
        return "малооблачно"
    if code == 3:
        return "пасмурно"
    if code in (45, 48):
        return "туман"
    if code in (51, 53, 55, 56, 57):
        return "морось"
    if code in (61, 63, 65, 66, 67, 80, 81, 82):
        return "дождь"
    if code in (71, 73, 75, 77, 85, 86):
        return "снег"
    if code in (95, 96, 99):
        return "гроза"
    return "облачно"


def clothes_tip(feel):
    if feel <= -15:
        return "очень холодно: пуховик, шапка, шарф, перчатки"
    if feel <= -5:
        return "тёплая куртка, шапка, перчатки"
    if feel <= 3:
        return "зимняя куртка и шапка"
    if feel <= 10:
        return "демисезонная куртка"
    if feel <= 17:
        return "лёгкая куртка или худи"
    return "лёгкая одежда, хватит футболки"


def weather_block(h):
    t8, t13 = h["temperature_2m"][8], h["temperature_2m"][13]
    f8, f13 = h["apparent_temperature"][8], h["apparent_temperature"][13]
    c8, c13 = h["weather_code"][8], h["weather_code"][13]

    lines = [
        f"8:00 — {fmt_temp(t8)} (ощущается {fmt_temp(f8)}), {weather_text(c8)}",
        f"13:00 — {fmt_temp(t13)} (ощущается {fmt_temp(f13)}), {weather_text(c13)}",
        "",
    ]

    # Смотрим на период с 7:00 до 14:00, пока ты в дороге и в школе
    hours = range(7, 15)
    rain = sum((h["rain"][i] or 0) + (h["showers"][i] or 0) for i in hours)
    snow = sum(h["snowfall"][i] or 0 for i in hours)
    prob = max((h["precipitation_probability"][i] or 0) for i in hours)
    wind = max((h["wind_speed_10m"][i] or 0) for i in hours)
    gust = max((h["wind_gusts_10m"][i] or 0) for i in hours)
    codes = {h["weather_code"][i] for i in hours}

    tips = [f"На улицу: {clothes_tip(min(f8, f13))}"]
    events = []

    if f13 - f8 >= 6:
        tips.append("днём заметно теплее, одевайся слоями")
    elif f8 - f13 >= 6:
        tips.append("днём станет холоднее, возьми что-то тёплое с собой")

    if snow >= 0.1:
        events.append("❄️ Будет снег")
        tips.append("обувь, которая не промокает")
    if rain >= 0.1:
        events.append("🌧 Будет дождь")
        tips.append("возьми зонт")
    if not events and prob >= 40:
        events.append(f"☂️ Возможны осадки ({prob}%)")
        tips.append("зонт на всякий случай")
    if wind >= 8 or gust >= 12:
        events.append(f"💨 Сильный ветер, порывы до {round(gust)} м/с")
        tips.append("застегнись и надень капюшон или шапку")
    if codes & {95, 96, 99}:
        events.append("⛈ Возможна гроза")
        tips.append("по дороге держись подальше от деревьев")
    if codes & {45, 48}:
        events.append("🌫 Туман")
        tips.append("на дороге будь осторожнее и заметнее")
    if codes & {56, 57, 66, 67}:
        events.append("🧊 Возможна наледь")
        tips.append("иди аккуратно, обувь с нескользящей подошвой")

    if not events:
        events.append("☀️ Осадков и сильного ветра не ждём")

    lines += events
    lines.append("")
    lines.append("💡 Подсказки:")
    lines += [f"• {t[0].upper()}{t[1:]}" for t in tips]
    return "\n".join(lines)


# ───────────────────────────── ШКОЛА ─────────────────────────────
def prep_text(now):
    leave = now.replace(hour=LEAVE_TIME.hour, minute=LEAVE_TIME.minute, second=0, microsecond=0)
    secs = (leave - now).total_seconds()
    if secs <= 0:
        return f"🚪 Выход в {LEAVE_TIME:%H:%M} — время уже вышло, беги!"
    mins = max(1, int(secs // 60))
    h, m = divmod(mins, 60)
    left = f"{h} ч {m} мин" if h else f"{m} мин"
    rush = " — поторопись!" if mins < 15 else ""
    return f"🚪 Выход в {LEAVE_TIME:%H:%M}\n⏳ На сборы: {left}{rush}"


def build_message(h, now, wd=None):
    if wd is None:
        wd = now.weekday()
    parts = [f"☀️ <b>Доброе утро!</b> {WEEKDAYS[wd]}, {now.day} {MONTHS[now.month - 1]}"]

    weather = weather_block(h) if h else "Не получилось загрузить погоду, посмотри в приложении."
    parts.append("🌤 <b>ПОГОДА И ОДЕЖДА</b>\n" + weather)

    school = ["🎒 <b>ШКОЛА</b>"]
    if wd in GYM_DAYS:
        school.append("🏋️ Сегодня зал! Возьми форму, воду и полотенце.")
    lessons = SCHEDULE.get(wd, [])
    if lessons:
        school.append("Уроки сегодня:")
        school += [html.escape(x) for x in lessons]
        school.append("")
        school.append(prep_text(now))
    else:
        school.append("Уроков сегодня нет 🎉")
    parts.append("\n".join(school))

    return "\n\n".join(parts)


# ───────────────────────────── ОТПРАВКА ─────────────────────────────
async def send_summary(session, force=False, test_day=None):
    async with lock:
        now = dt.datetime.now(TZ)
        if test_day is not None:
            force = True  # тестовая отправка не учитывается как сводка за сегодня
        if not force and state["last_date"] == now.date():
            return False
        try:
            h = await get_weather(session)
        except Exception as e:
            print("Погода недоступна:", e)
            h = None
        text = build_message(h, now, wd=test_day)
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        async with session.post(url, json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}) as r:
            r.raise_for_status()
        if test_day is None:
            state["last_date"] = now.date()
        return True


async def wake(request):
    token = request.query.get("token", "")
    if not hmac.compare_digest(token.encode(), SECRET.encode()):
        return web.Response(status=403, text="forbidden")
    day = request.query.get("day", "")
    test_day = int(day) if day.isdigit() and int(day) <= 6 else None  # 0=пн ... 6=вс
    try:
        sent = await send_summary(request.app["session"], force=request.query.get("force") == "1",
                                  test_day=test_day)
    except Exception as e:
        print("Ошибка отправки:", e)
        return web.Response(status=502, text="telegram error")
    return web.Response(text="sent" if sent else "already sent today")


async def health(request):
    return web.Response(text="ok")


async def fallback_loop(app):
    """Если будильник не прислал запрос, отправляем сводку сами (только в дни с уроками или залом)."""
    while True:
        await asyncio.sleep(30)
        try:
            now = dt.datetime.now(TZ)
            wd = now.weekday()
            if (SCHEDULE.get(wd) or wd in GYM_DAYS) and FALLBACK_TIME <= now.time() < LEAVE_TIME:
                await send_summary(app["session"])
        except Exception as e:
            print("Резервная отправка не удалась:", e)


async def on_startup(app):
    app["session"] = aiohttp.ClientSession(timeout=TIMEOUT)
    app["fallback"] = asyncio.create_task(fallback_loop(app))


async def on_cleanup(app):
    app["fallback"].cancel()
    await app["session"].close()


def main():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/wake", wake)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
