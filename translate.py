"""Mail.ru matnidan faqat fikrlarni oladi va o'zbekcha + ruscha YANGI matn yozdiradi.

1-so'rov: ruscha matn -> qisqa fikrlar (munosabat, ish, pul, maslahat).
2-so'rov: faqat shu fikrlar -> yangi matn. Asl matn bu so'rovga berilmaydi.
Sanani AI emas, shu kod yozadi (date_for asosida).

Sinov (JSON fayllarga tegmaydi):  python translate.py --sample aries leo
"""
import html
import json
import logging
import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-v4-flash"
REWRITE_VERSION = 2
DATE_IN_TEXT = True  # birinchi abzats "2-yanvar, shanba." bilan boshlanadi

OUT_DIR = Path("horo_data")
LOG_DIR = Path("logs")
STATE_FILE = Path(".horo_state.json")
RAW_BASE = "https://raw.githubusercontent.com/acramov/burj/main/horo_data"
DAYS = ["yesterday", "today", "tomorrow"]

MAX_RETRIES = 4
DEFAULT_RETRY_WAIT_SEC = 10
MAX_RETRY_WAIT_SEC = 120
REQUEST_TIMEOUT = 180
SLEEP_BETWEEN_CALLS = (1, 2)
COPY_WINDOW = 6  # asl matndan ketma-ket shuncha so'z ko'chirilsa, rad etiladi

MONTHS = {
    "uz": ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust",
           "sentabr", "oktabr", "noyabr", "dekabr"],
    "ru": ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
           "сентября", "октября", "ноября", "декабря"],
}
WEEKDAYS = {
    "uz": ["dushanba", "seshanba", "chorshanba", "payshanba", "juma", "shanba", "yakshanba"],
    "ru": ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"],
}
SECTIONS = {
    "love": {"uz": "Sevgi", "ru": "Любовь"},
    "work": {"uz": "Ish", "ru": "Работа"},
    "money": {"uz": "Pul", "ru": "Деньги"},
    "advice": {"uz": "Kun maslahati", "ru": "Совет дня"},
}
SCORE_KEYS = ("love", "luck", "money", "mood")  # sayt va Mini App'dagi foizlar
SCORE_SPREAD = 4  # model 78 va 82 ni yaxshi ko'radi; burjlar bir xil chiqmasligi uchun
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
DATE_RE = re.compile(
    r"\d{1,2}\s*-?\s*(?:" + "|".join(MONTHS["uz"] + MONTHS["ru"]) + r")|\b20\d\d\b", re.IGNORECASE
)

log = logging.getLogger("translate")


def setup_logging():
    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(LOG_DIR / "translate.log", encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


def tashkent_now_iso():
    return datetime.now(timezone(timedelta(hours=5))).isoformat(timespec="seconds")


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except Exception as exc:
        log.warning("%s o'qishda xato: %s", path, exc)
        return default


def save_json(path: Path, data):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.write("\n")
    temp_path.replace(path)


def date_label(iso: str, lang: str) -> str:
    d = date.fromisoformat(iso)
    sep = "-" if lang == "uz" else " "
    return f"{d.day}{sep}{MONTHS[lang][d.month - 1]}, {WEEKDAYS[lang][d.weekday()]}"


def clean(text, lang: str) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).replace("**", "").strip()
    if lang == "uz":
        text = re.sub(r"([oOgG])['`‘’ʻʼ]+", "\\1‘", text)
        text = re.sub(r"(?<![oOgG])['`‘ʻʼ]", "’", text)
    return text


# ---------- So'rov matnlari ----------

def extract_messages(source: str):
    return [
        {"role": "system", "content": "Ты редактор. Отвечаешь только валидным JSON."},
        {"role": "user", "content": (
            "Выдели из гороскопа только идеи. Не цитируй: передай каждую мысль другими словами, "
            "3-8 слов на пункт.\n"
            'Верни JSON: {"mood": [], "love": [], "work": [], "money": [], "advice": [], '
            '"scores": {"love": 0, "luck": 0, "money": 0, "mood": 0}}\n'
            "mood: настроение дня и отношения с людьми. advice: что стоит или не стоит делать.\n"
            "scores: целые числа, насколько удачен день по смыслу текста. 30-45: ссора, потеря, запрет; "
            "46-58: напряжение, нужна осторожность; 59-70: ровно или темы нет; 71-82: хорошо; "
            "83-97: редкая удача, прямо обещанная в тексте. Не завышай: если есть и хорошее, и плохое, "
            "ставь 50-68. Если темы звучат по-разному, числа должны заметно различаться.\n"
            "Если темы в тексте нет, оставь пустой список. Ничего не придумывай. "
            "Не упоминай знак зодиака, даты и дни недели.\n\n"
            f"ТЕКСТ:\n{source}"
        )},
    ]


def write_messages(points: dict, used_headlines: list):
    ideas = {k: v for k, v in points.items() if k != "scores"}
    wanted = [k for k in ("love", "work", "money") if points.get(k)] + ["advice"]
    shape = {k: "..." for k in ["headline", "intro", *wanted]}
    avoid = "\n".join(f"- {h}" for h in used_headlines[-11:]) or "- (hali yo'q)"
    return [
        {"role": "system", "content": (
            "Sen o'zbek va rus tillarida yozadigan tajribali jurnalistsan. "
            "Faqat yaroqli JSON qaytarasan."
        )},
        {"role": "user", "content": (
            "Quyidagi fikrlar asosida kunlik burj bashoratini ikki tilda YANGIDAN yoz.\n\n"
            f"FIKRLAR (JSON):\n{json.dumps(ideas, ensure_ascii=False)}\n\n"
            "USLUB:\n"
            "- Yaqin do'st maslahat berayotgandek: iliq, aniq, sodda. Qisqa gaplar.\n"
            "- O'zbekchasi jonli so'zlashuvga yaqin adabiy til bo'lsin, ruscha gap qolipini takrorlama.\n"
            "- O'quvchiga \"siz\" deb murojaat qil.\n"
            "- Fikrlarda yo'q voqea, raqam yoki va'da qo'shma. Sog'liq haqida yozma.\n"
            "- Ruschasi o'zbekchaning so'zma-so'z tarjimasi bo'lmasin, lekin ma'nosi bir xil bo'lsin.\n\n"
            "MAYDONLAR:\n"
            "- headline: kunning asosiy fikri, 4-9 so'z, oxirida nuqta.\n"
            "- intro: 2-3 gap.\n"
            "- love, work, money: har biri 1-2 gap, faqat so'ralganlari.\n"
            "- advice: bugun qilsa bo'ladigan bitta aniq ish, 1-2 gap.\n\n"
            "TAQIQ: sana, oy, hafta kuni va burj nomini yozma; emoji, yulduzcha va bo'lim nomini qo'yma. "
            "uz qismida kirill harfi bo'lmasin.\n\n"
            f"Bu sarlavhalar bugun ishlatilgan, ularga o'xshatma:\n{avoid}\n\n"
            f"Aynan shu JSON shaklida qaytar:\n{json.dumps({'uz': shape, 'ru': shape}, ensure_ascii=False)}"
        )},
    ]


# ---------- Tekshiruv ----------

def check_points(data):
    if not isinstance(data, dict):
        return "JSON obyekt emas"
    filled = [k for k in ("mood", "love", "work", "money", "advice") if data.get(k)]
    if len(filled) < 2:
        return "fikrlar juda kam"
    scores = data.get("scores")
    if not isinstance(scores, dict) or any(
        type(scores.get(k)) is not int or not 1 <= scores[k] <= 99 for k in SCORE_KEYS
    ):
        return "scores noto'g'ri: love, luck, money, mood uchun 30-97 butun son kerak"
    return None


def words(text: str):
    return re.findall(r"\w+", text.lower())


def copied_phrase(source: str, text: str):
    src = words(source)
    grams = {tuple(src[i:i + COPY_WINDOW]) for i in range(len(src) - COPY_WINDOW + 1)}
    out = words(text)
    for i in range(len(out) - COPY_WINDOW + 1):
        if tuple(out[i:i + COPY_WINDOW]) in grams:
            return " ".join(out[i:i + COPY_WINDOW])
    return None


def check_article(data, points: dict, source: str):
    if not isinstance(data, dict):
        return "JSON obyekt emas"
    need = ["headline", "intro", "advice"] + [k for k in ("love", "work", "money") if points.get(k)]
    for lang in ("uz", "ru"):
        part = data.get(lang)
        if not isinstance(part, dict):
            return f"{lang} qismi yo'q"
        for key in need:
            if not isinstance(part.get(key), str) or not part[key].strip():
                return f"{lang}.{key} bo'sh"
        full = " ".join(part[k] for k in need)
        if not 180 <= len(full) <= 1600:
            return f"{lang} uzunligi mos emas: {len(full)} belgi"
        if DATE_RE.search(full):
            return f"{lang} ichida sana yozilgan, sana kerak emas"
        letters = sum(ch.isalpha() for ch in full)
        cyrillic = len(CYRILLIC_RE.findall(full)) / max(letters, 1)
        if lang == "uz" and cyrillic > 0:
            return "uz qismida kirill harfi bor"
        if lang == "ru" and cyrillic < 0.9:
            return "ru qismi ruscha emas"
    phrase = copied_phrase(source, " ".join(data["ru"][k] for k in need))
    return f"ru asl matndan ko'chirilgan: \"{phrase}\"" if phrase else None


# ---------- DeepSeek ----------

def parse_content(content: str):
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", (content or "").strip())
    return json.loads(content)


def call_json(messages: list, check, temperature: float, max_tokens: int):
    """To'g'ri JSON qaytguncha so'raydi; xato sababini modelga qaytarib aytadi."""
    extra = []
    for attempt in range(1, MAX_RETRIES + 1):
        backoff = min(DEFAULT_RETRY_WAIT_SEC * (2 ** (attempt - 1)), MAX_RETRY_WAIT_SEC)
        try:
            resp = requests.post(
                DEEPSEEK_API_URL,
                headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": MODEL,
                    "messages": messages + extra,
                    "temperature": temperature,
                    "thinking": {"type": "disabled"},
                    "response_format": {"type": "json_object"},
                    "max_tokens": max_tokens,
                },
                timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.RequestException as exc:
            log.warning("Tarmoq xatosi: %s (%s/%s)", type(exc).__name__, attempt, MAX_RETRIES)
            if attempt < MAX_RETRIES:
                time.sleep(backoff)
            continue

        if resp.status_code == 200:
            content = ""
            try:
                content = resp.json()["choices"][0]["message"]["content"]
                data = parse_content(content)
                problem = check(data)
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                data, problem = None, f"JSON o'qilmadi: {exc}"
            if not problem:
                return data
            log.warning("Yaroqsiz javob: %s (%s/%s)", problem, attempt, MAX_RETRIES)
            extra = [
                {"role": "assistant", "content": content or "{}"},
                {"role": "user", "content": f"Xato: {problem}. Shuni tuzatib, to'liq JSON'ni qaytadan ber."},
            ]
            if attempt < MAX_RETRIES:
                time.sleep(2)
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            try:
                wait = min(float(resp.headers.get("Retry-After", backoff)), MAX_RETRY_WAIT_SEC)
            except ValueError:
                wait = backoff
            log.warning("HTTP %s: %.0fs kutish (%s/%s)", resp.status_code, wait, attempt, MAX_RETRIES)
            if attempt < MAX_RETRIES:
                time.sleep(wait + random.uniform(0, 2))
            continue

        log.error("DeepSeek HTTP %s: %s", resp.status_code, resp.text[:300])
        return None
    return None


def rewrite(source: str, used_headlines: list):
    points = call_json(extract_messages(source), check_points, 0.2, 900)
    if not points:
        return None
    article = call_json(
        write_messages(points, used_headlines),
        lambda data: check_article(data, points, source),
        0.9,
        2500,
    )
    return (points, article) if article else None


# ---------- Natijani yig'ish ----------

def build_lang(part: dict, points: dict, iso: str, lang: str) -> dict:
    headline, intro = clean(part["headline"], lang), clean(part["intro"], lang)
    sections = [
        {"key": key, "title": names[lang], "text": clean(part[key], lang)}
        for key, names in SECTIONS.items()
        if key == "advice" or points.get(key)
    ]
    label = date_label(iso, lang)
    first = f"{headline} {intro}"
    if DATE_IN_TEXT:
        first = f"{label}. {first}"
    paragraphs = [first] + [f"{s['title']}: {s['text']}" for s in sections]
    return {"date": label, "headline": headline, "intro": intro, "sections": sections, "paragraphs": paragraphs}


def apply_result(info: dict, points: dict, article: dict, iso: str):
    uz = build_lang(article["uz"], points, iso, "uz")
    ru = build_lang(article["ru"], points, iso, "ru")
    text = "\n\n".join(uz["paragraphs"])
    info.update({
        # Sayt va bot hozir o'qiydigan maydonlar
        "translated": text,
        "translated_paragraphs": uz["paragraphs"],
        "translated_html": "\n".join(f"<p>{html.escape(p)}</p>" for p in uz["paragraphs"]),
        "translated_at": tashkent_now_iso(),
        "translated_via": MODEL,
        "translated_char_count": len(text),
        # Yangi maydonlar
        "rewrite_version": REWRITE_VERSION,
        "scores": {
            k: min(97, max(30, points["scores"][k] + random.randint(-SCORE_SPREAD, SCORE_SPREAD)))
            for k in SCORE_KEYS
        },
        "uz": uz,
        "ru": ru,
    })


def is_done(info: dict) -> bool:
    return info.get("rewrite_version") == REWRITE_VERSION and bool(info.get("translated_paragraphs"))


def rewrite_day(day: str) -> bool:
    path = OUT_DIR / f"{day}.json"
    data = load_json(path, None)
    if not isinstance(data, dict) or not data.get("date_for"):
        log.error("%s topilmadi yoki sanasi yo'q", path)
        return False

    iso = data["date_for"]
    data["date_uz"], data["date_ru"] = date_label(iso, "uz"), date_label(iso, "ru")
    zodiacs = data.get("zodiacs", {})

    for round_no in (1, 2):  # yiqilgan burjlar oxirida yana bir marta uriniladi
        todo = [(s, i) for s, i in zodiacs.items() if not is_done(i) and i.get("text")]
        for slug, info in todo:
            used = [i["uz"]["headline"] for i in zodiacs.values() if is_done(i)]
            result = rewrite(info["text"], used)
            if result:
                apply_result(info, *result, iso)
                log.info("OK %s: %s", slug, info["uz"]["headline"])
            else:
                log.error("FAIL %s (%s-urinish)", slug, round_no)
            save_json(path, data)
            time.sleep(random.uniform(*SLEEP_BETWEEN_CALLS))

    complete = sum(1 for i in zodiacs.values() if is_done(i))
    log.info("%s (%s): %s/%s tayyor", day.upper(), data["date_uz"], complete, len(zodiacs))
    return len(zodiacs) > 0 and complete == len(zodiacs)


def run_sample(slugs: list):
    """Bugungi matnda sinaydi va natijani namuna.md ga yozadi. JSON o'zgarmaydi."""
    data = load_json(OUT_DIR / "today.json", None)
    if not data:
        data = requests.get(f"{RAW_BASE}/today.json", timeout=30).json()
    slugs = slugs or list(data["zodiacs"])
    unknown = [s for s in slugs if s not in data["zodiacs"]]
    if unknown:
        raise SystemExit(f"Bunday burj yo'q: {', '.join(unknown)}")
    out, used, failed = [], [], []
    for slug in slugs:
        info = dict(data["zodiacs"][slug])
        result = rewrite(info["text"], used)
        if not result:
            failed.append(slug)
            out.append(f"# {slug}\n\nXATO: matn chiqmadi, yuqoridagi logga qarang.")
            continue
        apply_result(info, *result, data["date_for"])
        used.append(info["uz"]["headline"])
        scores = ", ".join(f"{k} {v}%" for k, v in info["scores"].items())
        out.append(f"# {slug}\n\n{scores}\n\n" + "\n\n".join(info["uz"]["paragraphs"] + ["---"] + info["ru"]["paragraphs"]))
    Path("namuna.md").write_text("\n\n\n".join(out) + "\n", encoding="utf-8")
    log.info("Tayyor: namuna.md, %s/%s burj", len(slugs) - len(failed), len(slugs))
    if failed:
        raise SystemExit(1)


def main():
    setup_logging()
    if not DEEPSEEK_API_KEY:
        raise SystemExit("DEEPSEEK_API_KEY topilmadi. GitHub Actions Secret qo'shing.")

    if sys.argv[1:2] == ["--sample"]:
        run_sample(sys.argv[2:])
        return

    state = load_json(STATE_FILE, {})
    bootstrap = not state.get("translation_initialized", False)
    targets = DAYS if bootstrap else ["tomorrow"]
    log.info("Yozish boshlandi: %s", ", ".join(targets))

    results = [rewrite_day(day) for day in targets]
    if not all(results):
        raise SystemExit(1)

    if bootstrap:
        state["translation_initialized"] = True
        state["translation_initialized_at"] = tashkent_now_iso()
        save_json(STATE_FILE, state)


if __name__ == "__main__":
    main()
