#!/usr/bin/env python3
"""Вызов REST-методов Битрикс24 через входящий вебхук.

Токен живёт в config/.env и НИКОГДА не попадает в вывод: любая строка,
уходящая в stdout/stderr, прогоняется через mask(). Пагинация, троттлинг
и повтор при лимите запросов внутри, наружу отдаётся TSV или JSON.

Примеры:
    python3 b24.py --probe
    python3 b24.py crm.deal.list --params '{"filter":{">OPPORTUNITY":100000}}' --all
    python3 b24.py tasks.task.list --tsv /tmp/tasks.tsv
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(SKILL_DIR, "config", ".env")

# Битрикс держит планку 2 запроса в секунду на портал. Идём с запасом.
PAUSE = 0.6
MAX_RETRY = 4
STDOUT_LINES = 30  # гигиена контекста: в чат короткая выжимка, полное в файл


def die(msg):
    print(mask(msg), file=sys.stderr)
    sys.exit(1)


def mask(text):
    """Прячет user_id и токен вебхука в любом тексте."""
    return re.sub(r"/rest/\d+/[^/\s]+", "/rest/***/***", str(text))


def webhook():
    if not os.path.exists(CONFIG):
        die("Нет config/.env. Как завести вебхук: config/README.md")
    url = None
    with open(CONFIG, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("B24_WEBHOOK="):
                url = line.split("=", 1)[1].strip().strip("'\"")
    if not url:
        die("В config/.env нет строки B24_WEBHOOK=. См. config/README.md")
    if not re.match(r"^https://[^/]+/rest/\d+/[^/]+/?$", url):
        die("B24_WEBHOOK не похож на вебхук. Ожидаю "
            "https://портал.bitrix24.ru/rest/<id>/<токен>/")
    return url.rstrip("/") + "/"


def portal(url):
    return urllib.parse.urlparse(url).netloc


def request(method, params, url):
    """Один вызов метода. Возвращает разобранный JSON или падает с понятным текстом."""
    body = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(
        url + method + ".json",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    for attempt in range(MAX_RETRY):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {"error": err.code, "error_description": raw[:300]}
            code = str(payload.get("error", ""))
            # Лимит запросов и переезд портала лечатся ожиданием, остальное нет.
            if code in ("QUERY_LIMIT_EXCEEDED", "OPERATION_TIME_LIMIT") or err.code >= 500:
                time.sleep(2 ** attempt)
                continue
            hint = ""
            if code == "insufficient_scope":
                hint = ("\nВебхуку не выдали это право. Открой Приложения -> "
                        "Разработчикам -> Входящий вебхук и добавь нужный скоуп.")
            if code in ("INVALID_CREDENTIALS", "NO_AUTH_FOUND", "expired_token"):
                hint = "\nВебхук не принят: удалён, отозван или скопирован не целиком."
            die("Битрикс ответил ошибкой %s: %s%s"
                % (code, payload.get("error_description", ""), hint))
        except urllib.error.URLError as err:
            time.sleep(2 ** attempt)
            last = err
    die("Портал не ответил после %d попыток: %s" % (MAX_RETRY, last))


def fetch(method, params, url, take_all, limit):
    """Тянет метод с пагинацией. Битрикс отдаёт по 50 записей и поле next."""
    rows, start = [], 0
    total = None
    while True:
        page = dict(params)
        if start:
            page["start"] = start
        data = request(method, page, url)
        result = data.get("result")
        total = data.get("total", total)
        if isinstance(result, list):
            rows.extend(result)
        elif isinstance(result, dict) and "tasks" in result:
            rows.extend(result["tasks"])  # tasks.task.list прячет список внутрь
        else:
            return result, total
        if not take_all or "next" not in data:
            break
        if limit and len(rows) >= limit:
            break
        start = data["next"]
        time.sleep(PAUSE)
    return (rows[:limit] if limit else rows), total


def to_tsv(rows):
    if not rows or not isinstance(rows, list) or not isinstance(rows[0], dict):
        return None
    cols = []
    for row in rows:
        for key in row:
            if key not in cols:
                cols.append(key)
    lines = ["\t".join(cols)]
    for row in rows:
        cells = []
        for key in cols:
            val = row.get(key, "")
            if isinstance(val, (dict, list)):
                val = json.dumps(val, ensure_ascii=False)
            cells.append(str(val).replace("\t", " ").replace("\n", " "))
        lines.append("\t".join(cells))
    return "\n".join(lines)


def probe(url):
    """Проверка связи: кто мы на портале и какие права у вебхука."""
    me = request("profile", {}, url).get("result", {})
    print("Портал:      %s" % portal(url))
    print("Вебхук от:   %s %s (id %s)"
          % (me.get("NAME", ""), me.get("LAST_NAME", ""), me.get("ID", "?")))
    print("Админ:       %s" % ("да" if me.get("ADMIN") else "нет"))
    scopes = request("scope", {}, url).get("result", [])
    print("Права:       %s" % (", ".join(scopes) if scopes else "пусто"))
    for need, label in (("crm", "CRM"), ("task", "Задачи")):
        if need not in scopes:
            print("  нет права %-5s -> %s читать не сможем" % (need, label))
    return 0


def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("method", nargs="?", help="метод REST, например crm.deal.list")
    ap.add_argument("--params", default="{}", help="параметры метода одной строкой JSON")
    ap.add_argument("--all", action="store_true", help="забрать все страницы, не первые 50")
    ap.add_argument("--limit", type=int, default=0, help="остановиться на N записях")
    ap.add_argument("--tsv", help="файл для полной выгрузки таблицей")
    ap.add_argument("--json", dest="as_json", action="store_true", help="сырой JSON в stdout")
    ap.add_argument("--probe", action="store_true", help="проверить связь и права")
    args = ap.parse_args()

    url = webhook()
    if args.probe:
        return probe(url)
    if not args.method:
        die("Не указан метод. Пример: b24.py crm.deal.list --params '{\"select\":[\"ID\"]}'")
    try:
        params = json.loads(args.params)
    except ValueError as err:
        die("--params не разобрался как JSON: %s" % err)

    rows, total = fetch(args.method, params, url, args.all, args.limit)

    if args.as_json:
        print(mask(json.dumps(rows, ensure_ascii=False, indent=2))[:20000])
        return 0

    tsv = to_tsv(rows) if isinstance(rows, list) else None
    if tsv is None:
        print(mask(json.dumps(rows, ensure_ascii=False, indent=2))[:4000])
        return 0

    got = len(rows)
    print("%s: получено %d%s" % (args.method, got,
                                 (" из %s на портале" % total) if total else ""))
    if args.tsv:
        with open(args.tsv, "w", encoding="utf-8") as fh:
            fh.write(tsv + "\n")
        print("Полная выгрузка: %s" % args.tsv)
    lines = tsv.split("\n")
    for line in lines[:STDOUT_LINES]:
        print(mask(line[:400]))
    if len(lines) > STDOUT_LINES:
        print("... ещё %d строк%s" % (len(lines) - STDOUT_LINES,
                                      "" if args.tsv else " (сохрани с --tsv)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
