#!/usr/bin/env python3
"""Собирает сайт в _site/: страница + данные + алерты.

Алерты считаются здесь (а не в браузере), чтобы их можно было вывести
в сводку GitHub Actions и увидеть в истории коммитов.

Запуск:  python scripts/build.py [--data путь/к/daily.json] [--campaigns путь/к/campaigns.json]
"""
import datetime as dt
import json
import os
import re
import shutil
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(__file__))
from common import ALERTS_FILE, CAMPAIGNS_FILE, DATA_FILE, METRICS, ROOT, detect_lang, load_config  # noqa: E402

ENC_ITER = 200_000
MSK = dt.timezone(dt.timedelta(hours=3))


def scenario_meta(cfg, seqs):
    meta = {}
    for s in seqs:
        c = cfg.get("scenarios", {}).get(s, {})
        meta[s] = {
            "name": c.get("name") or f"Сценарий #{s}",
            "product": c.get("product") or cfg.get("default_product") or "Другое",
            "lang": c.get("lang", "auto"),
            "configured": s in cfg.get("scenarios", {}),
        }
    return meta


def row_lang(row, meta):
    lang = meta[row["seq"]]["lang"]
    return lang if lang in ("ru", "en") else detect_lang(row["subject"], row["name"])


# «1. …», «(2) …», «💙 ПИСЬМО 5 …», «Письмо 1 (после демо)»
NUM_PREFIX = re.compile(r"^[^\w(]*\(?(?:письмо\s*)?(\d+)(?:[.)]|\s)", re.I)


def assign_letters(rows, cfg):
    """Определяет номер письма в цепочке (step) для каждой строки.

    1) Порядок из config.json: scenarios.<ID>.letters.<язык> — список фрагментов
       темы или названия письма по порядку. Так одно письмо склеивается, даже если
       его переименовали в Sendsay.
    2) Номер в начале названия: «1. …», «(2) …».
    3) Иначе — по дате первой отправки, после известных писем (step_guess = True).
    """
    groups = defaultdict(list)
    for r in rows:
        groups[(r["seq"], r["lang"])].append(r)
    for (seq, lang), grs in groups.items():
        spec = cfg.get("scenarios", {}).get(seq, {}).get("letters", {}).get(lang, [])
        spec = [[m] if isinstance(m, str) else m for m in spec]
        variants = {}
        for r in grs:
            k = (r["name"], r["subject"])
            if k not in variants:
                variants[k] = {"first": r["d"], "last": r["d"], "subject": r["subject"] or r["name"]}
            v = variants[k]
            if r["d"] < v["first"]:
                v["first"] = r["d"]
            if r["d"] >= v["last"]:
                v["last"], v["subject"] = r["d"], r["subject"] or r["name"]
        steps = {}
        for (name, subj), v in variants.items():
            hay = f"{name} {subj}".lower()
            step = next((i + 1 for i, ms in enumerate(spec) if any(m.lower() in hay for m in ms)), None)
            if step is None:
                m = NUM_PREFIX.match(name or "")
                step = int(m.group(1)) if m else None
            steps[(name, subj)] = step
        known = [st for st in steps.values() if st]
        nxt = max(known or [0]) + 1
        guessed = set()
        for k, v in sorted(variants.items(), key=lambda kv: kv[1]["first"]):
            if steps[k] is None:
                steps[k] = nxt
                guessed.add(k)
                nxt += 1
        for r in grs:
            k = (r["name"], r["subject"])
            r["step"] = steps[k]
            r["step_guess"] = k in guessed
            r["letter"] = f"{lang}:{steps[k]}"


def drop_unlisted(rows, cfg):
    """Для сценариев с only_chain: true убирает письма вне цепочки
    (без номера в названии и без совпадения с letters) — например, старые выпуски."""
    strict = {s for s, c in cfg.get("scenarios", {}).items() if c.get("only_chain")}
    return [r for r in rows if not (r["seq"] in strict and r["step_guess"])]


def letter_labels(rows):
    """Подпись письма: «Письмо 2 (en) «последняя тема»»."""
    last = {}
    one_lang = len({r["lang"] for r in rows}) <= 1
    for r in rows:
        key = (r["seq"], r["letter"])
        if key not in last or r["d"] >= last[key]["d"]:
            last[key] = r
    return {k: f"Письмо {r['step']}{'?' if r['step_guess'] else ''}{'' if one_lang else ' (' + r['lang'] + ')'} «{r['subject'] or r['name']}»"
            for k, r in last.items()}


def load_conversion():
    """data/conversion.json от scripts/fetch_conversion.py (если уже собран)."""
    path = ROOT / "data" / "conversion.json"
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def window(rows, start, end):
    return [r for r in rows if start <= r["d"] <= end]


def total(rows):
    t = {m: 0 for m in METRICS}
    for r in rows:
        for m in METRICS:
            t[m] += r[m]
    return t


def pct(x):
    return f"{x * 100:.1f}%".replace(".", ",")


def compute_alerts(rows, meta, cfg, today):
    a = cfg["alerts"]
    labels = letter_labels(rows)
    D = lambda n: (today - dt.timedelta(days=n)).isoformat()  # noqa: E731
    last_full = D(1)
    alerts = []

    by_seq = defaultdict(list)
    for r in rows:
        by_seq[r["seq"]].append(r)

    for seq, srows in by_seq.items():
        name = meta[seq]["name"]
        # 1. Триггер замолчал: за последние N дней 0 отправок, а раньше письма шли.
        n = a["silence_days"]
        recent = total(window(srows, D(n), last_full))["sent"]
        before = total(window(srows, D(n + 28), D(n + 1)))["sent"]
        if recent == 0 and before >= a["silence_min_prev_sends"]:
            alerts.append({
                "level": "high", "seq": seq, "letter": None, "kind": "silence",
                "title": f"{name}: нет отправок {n} дн.",
                "detail": f"За предыдущие 4 недели ушло {before} писем, за последние {n} дн. — ни одного. "
                          f"Проверьте, что в сценарий приходит вход (событие/триггер).",
            })
            continue

        # 2. Резкое падение объёма: последняя неделя против средней за 4 недели до неё.
        week = total(window(srows, D(7), last_full))["sent"]
        base = total(window(srows, D(35), D(8)))["sent"] / 4
        if base >= a["volume_min_weekly"] and week < base * a["volume_drop_ratio"]:
            alerts.append({
                "level": "medium", "seq": seq, "letter": None, "kind": "volume",
                "title": f"{name}: объём упал до {week} писем/нед",
                "detail": f"Обычно ~{base:.0f} в неделю (среднее за 4 недели до этого).",
            })

        by_letter = defaultdict(list)
        for r in srows:
            by_letter[r["letter"]].append(r)

        for key, lrows in by_letter.items():
            letter = labels[(seq, key)]
            # 3–4. Ошибки доставки и отписки — одним алертом на письмо.
            # Окно длиннее недели и минимум событий: на малых объёмах одна отписка даёт ложный процент.
            nwin = a.get("rate_window_days", 14)
            w = total(window(lrows, D(nwin), last_full))
            min_cnt = a.get("min_events", 3)
            issues, details = [], []
            if (w["sent"] >= a["bounce_min_sent"] and w["bounced"] >= min_cnt
                    and w["bounced"] / w["sent"] > a["bounce_rate_max"]):
                issues.append(f"ошибки доставки {pct(w['bounced'] / w['sent'])}")
                details.append(f"ошибки: {w['bounced']} из {w['sent']} отправленных (порог {pct(a['bounce_rate_max'])}; "
                               f"проверьте исключение hard bounce и качество базы)")
            if (w["delivered"] >= a["unsub_min_delivered"] and w["unsubs"] >= min_cnt
                    and w["unsubs"] / w["delivered"] > a["unsub_rate_max"]):
                issues.append(f"отписки {pct(w['unsubs'] / w['delivered'])}")
                details.append(f"отписки: {w['unsubs']} из {w['delivered']} доставленных (порог {pct(a['unsub_rate_max'])})")
            if issues:
                alerts.append({
                    "level": "medium", "seq": seq, "letter": letter, "kind": "quality",
                    "title": f"{name} · {letter}: {', '.join(issues)}",
                    "detail": f"За {nwin} дней — " + "; ".join(details) + ".",
                })
            # 5. Просадка открываемости: 14 дней (без последних 2, открытия ещё копятся) против 8 недель до этого.
            cur = total(window(lrows, D(16), D(3)))
            prev = total(window(lrows, D(72), D(17)))
            if cur["delivered"] >= a["or_min_delivered"] and prev["delivered"] >= a["or_min_delivered"] and prev["u_opens"]:
                cur_or = cur["u_opens"] / cur["delivered"]
                prev_or = prev["u_opens"] / prev["delivered"]
                if cur_or < prev_or * a["or_drop_ratio"]:
                    alerts.append({
                        "level": "low", "seq": seq, "letter": letter, "kind": "open_rate",
                        "title": f"{name} · {letter}: OR упал до {pct(cur_or)}",
                        "detail": f"Было {pct(prev_or)} за 8 недель до этого. Проверьте тему, отправителя и попадание во «Входящие».",
                    })

    order = {"high": 0, "medium": 1, "low": 2}
    alerts.sort(key=lambda x: (order[x["level"]], x["title"]))
    return alerts


def build_campaigns(cfg, path):
    """Массовые рассылки: по строке на выпуск + продукт и язык."""
    c = cfg.get("campaigns", {})
    out = {"rows": [], "generated_at": None, "since": None, "hidden": 0,
           "min_sent": int(c.get("min_sent", 0)),
           "thresholds": c.get("thresholds") or {"unsub": 0.008, "bounce": 0.03}}
    payload = {"rows": []}
    if path.exists():
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    out["generated_at"], out["since"] = payload.get("generated_at"), payload.get("since")
    manual = load_manual_campaigns()
    rules = [(p, [m.lower() for m in ms]) for p, ms in (c.get("products") or {}).items()]
    default = c.get("default_product") or cfg.get("default_product") or "Solar Staff"
    excl = [(e.get("dt", "")[:16], (e.get("subject") or "").strip().lower()) for e in c.get("exclude", [])]
    for r in payload.get("rows", []) + manual:
        if not r.get("source") and any(r["dt"][:16] == d and r["subject"].lower().startswith(sub) for d, sub in excl):
            continue
        if r["sent"] < out["min_sent"] and not r.get("source"):
            out["hidden"] += 1
            continue
        # Язык — по теме: название выпуска в Sendsay часто русское и у английских рассылок.
        hay = f"{r['name']} {r['subject']}".lower()
        r = dict(r, product=r.get("product") or next((p for p, ms in rules if any(m in hay for m in ms)), default),
                 lang=detect_lang(r["subject"] or r["name"]), d=r["dt"][:10])
        out["rows"].append(r)
    out["rows"].sort(key=lambda r: (r["dt"], r["id"]))
    return out


def load_manual_campaigns():
    """Рассылки, отправленные не через Sendsay (например, из amo), — цифры вносятся вручную.
    Источник: секрет MANUAL_CAMPAIGNS (JSON-список) или локальный data/campaigns_manual.json.
    В публичный репозиторий не попадают."""
    raw = os.environ.get("MANUAL_CAMPAIGNS", "").strip()
    local = ROOT / "data" / "campaigns_manual.json"
    if not raw and local.exists():
        raw = local.read_text(encoding="utf-8")
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"::warning::MANUAL_CAMPAIGNS: не JSON ({e}) — ручные рассылки пропущены")
        return []
    rows = []
    for i, m in enumerate(items):
        dt_ = str(m.get("dt", "")).strip()[:16]
        if len(dt_) < 16:
            print(f"::warning::MANUAL_CAMPAIGNS: у записи {i + 1} нет даты «ГГГГ-ММ-ДД ЧЧ:ММ» — пропущена")
            continue
        row = {"id": str(m.get("id") or f"manual-{i + 1}"), "dt": dt_, "name": (m.get("name") or "").strip(),
               "subject": (m.get("subject") or "").strip(), "source": (m.get("source") or "вручную").strip()}
        if m.get("product"):
            row["product"] = m["product"]
        for k in METRICS:
            row[k] = int(m.get(k) or 0)
        # Если сервис отдаёт только уникальные открытия/клики — общие считаем равными им.
        row["opens"] = row["opens"] or row["u_opens"]
        row["clicks"] = row["clicks"] or row["u_clicks"]
        row["bounced"] = row["bounced"] or max(0, row["sent"] - row["delivered"])
        rows.append(row)
    return rows


def write_summary(alerts, meta, rows, generated_at):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    # Сводка запуска в публичном репозитории видна всем — без цифр и названий писем, только количество.
    lines = [f"## Триггерные рассылки — данные на {generated_at}", "",
             f"Алертов: {len(alerts)}. Подробности — в отчёте."]
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    data_path = DATA_FILE
    if "--data" in sys.argv:
        data_path = ROOT / sys.argv[sys.argv.index("--data") + 1]
    camp_path = CAMPAIGNS_FILE
    if "--campaigns" in sys.argv:
        camp_path = ROOT / sys.argv[sys.argv.index("--campaigns") + 1]
    cfg = load_config()
    if data_path.exists():
        with open(data_path, encoding="utf-8") as f:
            payload = json.load(f)
    else:
        payload = {"generated_at": None, "source": None, "rows": []}
    excluded = set(map(str, cfg.get("exclude_scenarios", [])))
    rows = [r for r in payload["rows"] if r["seq"] not in excluded]

    # Порядок: сначала сценарии из config.json в их порядке, затем найденные автоматически.
    configured = list(cfg.get("scenarios", {}))
    configured = [s for s in configured if s not in excluded]
    discovered = sorted({r["seq"] for r in rows} - set(configured), key=int)
    meta = scenario_meta(cfg, configured + discovered)
    for r in rows:
        r["lang"] = row_lang(r, meta)
    assign_letters(rows, cfg)
    rows = drop_unlisted(rows, cfg)

    today = dt.datetime.now(MSK).date()
    alerts = compute_alerts(rows, meta, cfg, today) if rows else []

    # alerts.json коммитится вместе с данными — в истории git видно, когда что сработало.
    if data_path == DATA_FILE:
        ALERTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today.isoformat(), "alerts": alerts}, f, ensure_ascii=False, indent=1)
            f.write("\n")

    site = ROOT / "_site"
    if site.exists():
        shutil.rmtree(site)
    shutil.copytree(ROOT / "site", site)
    report = {
        "generated_at": payload.get("generated_at"),
        "source": payload.get("source"),
        "today": today.isoformat(),
        "scenarios": meta,
        "alerts": alerts,
        "thresholds": {"unsub": cfg["alerts"]["unsub_rate_max"], "bounce": cfg["alerts"]["bounce_rate_max"]},
        "benchmarks": cfg.get("benchmarks"),
        "conversion": load_conversion(),
        "campaigns": build_campaigns(cfg, camp_path),
        "rows": rows,
    }
    raw = json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    password = os.environ.get("REPORT_PASSWORD", "")
    if password:
        # PBKDF2-SHA256 -> ключ AES-256-GCM; страница расшифровывает в браузере по паролю (WebCrypto).
        import base64
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        salt, iv = os.urandom(16), os.urandom(12)
        key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ENC_ITER).derive(password.encode("utf-8"))
        b64 = lambda x: base64.b64encode(x).decode()  # noqa: E731
        with open(site / "report.enc.json", "w", encoding="utf-8") as f:
            json.dump({"v": 1, "iter": ENC_ITER, "salt": b64(salt), "iv": b64(iv),
                       "ct": b64(AESGCM(key).encrypt(iv, raw, None))}, f)
        print("Данные зашифрованы: _site/report.enc.json")
    elif os.environ.get("REQUIRE_ENCRYPTION") == "1":
        # Без пароля публикуем страницу без данных: открытые цифры на сайт не попадают.
        msg = "Нет секрета REPORT_PASSWORD — отчёт опубликован без данных. Добавьте секрет и перезапустите workflow."
        print(f"::warning::{msg}")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
                f.write(f"### ⚠️ {msg}\n")
    else:
        with open(site / "report.json", "wb") as f:
            f.write(raw)  # без пароля: данные открыты всем, у кого есть ссылка
    (site / ".nojekyll").touch()

    write_summary(alerts, meta, rows, payload.get("generated_at"))
    print(f"Сайт собран: _site/ ({len(rows)} строк, {len(alerts)} алертов)")


if __name__ == "__main__":
    main()
