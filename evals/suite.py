"""Local MyPrompts checks and scoring. No model calls, no network."""

import argparse
import hashlib
import json
import math
import re
import sys
import unittest
from pathlib import Path
from statistics import median
from urllib.parse import unquote, urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
KINDS = ("direct", "variant", "negative")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def string(value):
    return isinstance(value, str) and bool(value.strip())


def check_repo(root):
    skills = set()
    for folder in sorted((root / "skills").iterdir()):
        if not folder.is_dir():
            continue
        name = folder.name
        path = folder / "SKILL.md"
        parts = re.split(
            r"^---[ \t]*$", path.read_text(), maxsplit=2, flags=re.MULTILINE
        )
        require(len(parts) == 3 and not parts[0].strip() and parts[2].strip(), path)
        meta = yaml.safe_load(parts[1])
        require(
            isinstance(meta, dict)
            and meta.get("name") == name
            and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name)
            and len(name) <= 64
            and string(meta.get("description")),
            path,
        )
        interface = yaml.safe_load((folder / "agents/openai.yaml").read_text())[
            "interface"
        ]
        for field in ("display_name", "short_description", "default_prompt"):
            require(string(interface.get(field)), f"{name}: {field}")
        skills.add(name)
    require(skills, "Не найдены навыки")
    count = 0
    paths = [root / "README.md", root / "AGENTS.md", root / "global/AGENTS.md"]
    for directory in ("docs", "skills", "evals"):
        paths.extend((root / directory).rglob("*.md"))
    for path in paths:
        body = path.read_text()
        require(body.strip(), f"Пустой файл {path}")
        # Check inline links and reference definitions in the repository's Markdown.
        body = re.sub(r"^```.*?^```\s*$", "", body, flags=re.MULTILINE | re.DOTALL)
        body = re.sub(r"(\x60+)[^\x60\n]*\1", "", body)
        destination = r"(<[^>\n]+>|[^\s)]+)"
        links = re.findall(r"\[[^\]\n]*\]\(" + destination, body)
        definitions = dict(
            re.findall(
                r"^ {0,3}\[([^\]\n]+)\]:[ \t]*" + destination, body, re.MULTILINE
            )
        )
        defined = {key.casefold() for key in definitions}
        for label, ref in re.findall(r"\[([^\]\n]+)\]\[([^\]\n]*)\]", body):
            require((ref or label).casefold() in defined, f"{path} → [{ref or label}]")
        for href in [*links, *definitions.values()]:
            href = href.strip("<>")
            url = urlsplit(href)
            if url.scheme or url.netloc or not url.path:
                continue
            target = (path.parent / unquote(url.path)).resolve()
            require(target.is_relative_to(root) and target.exists(), f"{path} → {href}")
            count += 1
    print(f"Навыки {len(skills)}, локальные ссылки {count}")
    return skills


def load_cases(root, skills):
    entries = json.loads((root / "evals/cases.json").read_text())
    cases, covered, prompts = {}, set(), set()
    for item in entries:
        require(
            set(item) - {"negative_no_skills"}
            == {"id", "skill", "accept", "reject", *KINDS}
            and type(item.get("negative_no_skills", False)) is bool,
            "Поля сценария",
        )
        key, skill = item["id"], item["skill"]
        require(string(key) and re.fullmatch(r"\d{2,}", key) and skill in skills, key)
        require(string(item["accept"]) and string(item["reject"]), key)
        for kind in KINDS:
            name, prompt = f"{key}.{kind}", item[kind]
            require(
                name not in cases and string(prompt) and prompt.strip() not in prompts,
                name,
            )
            prompts.add(prompt.strip())
            cases[name] = item
        covered.add(skill)
    require(covered == skills, f"Нет сценариев для {sorted(skills - covered)}")
    digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    return cases, digest


def template(ids, digest):
    return {
        "suite": digest,
        "revision": "",
        "model": "",
        "runs": [
            {
                "id": key,
                "used": None,
                "ok": None,
                "evidence": "",
                "seconds": None,
                "tokens": None,
            }
            for key in ids
        ],
    }


def score(data, cases, digest, skills):
    require(data["suite"] == digest, "Изменились задания или критерии")
    require(
        string(data["revision"]) and string(data["model"]), "Укажите версию и модель"
    )
    results = {}
    for row in data["runs"]:
        key, used, ok = row["id"], row["used"], row["ok"]
        require(
            key in cases and key not in results, f"Лишний или повторный случай {key}"
        )
        require(used is None or (isinstance(used, list) and set(used) <= skills), key)
        require(ok is None or type(ok) is bool, key)
        require(
            (ok is None and used is None) or string(row["evidence"]),
            f"Нет основания {key}",
        )
        for metric in ("seconds", "tokens"):
            value = row.get(metric)
            if value is not None:
                require(
                    type(value) in (float, int) and math.isfinite(value) and value >= 0,
                    key,
                )
                require(metric != "tokens" or type(value) is int, key)
        expected = not key.endswith(".negative")
        route = None
        if used is not None:
            if not expected and cases[key].get("negative_no_skills"):
                route = not used
            else:
                route = (cases[key]["skill"] in used) == expected
        results[key] = {
            "route": route,
            "behavior": ok,
            "seconds": row.get("seconds"),
            "tokens": row.get("tokens"),
        }
    require(results, "Нет результатов")
    return results


def report(rows, previous=None, *, behavior_only=False):
    if previous is not None:
        require(rows.keys() == previous.keys(), "Наборы запусков различаются")
    bad, unknown = False, False
    if behavior_only:
        print("Оценивается только результат, выбор навыка исключён")
    for metric in ("behavior",) if behavior_only else ("route", "behavior"):
        failures = [k for k, v in rows.items() if v[metric] is False]
        gaps = [k for k, v in rows.items() if v[metric] is None]
        passed = len(rows) - len(failures) - len(gaps)
        print(f"{metric} {passed}/{len(rows)}, ошибки {failures}, нет данных {gaps}")
        bad |= bool(failures)
        unknown |= bool(gaps)
        if previous is not None:
            missing = [k for k in rows if previous[k][metric] is None]
            unknown |= bool(missing)
            comparable = [k for k in rows if k not in missing and k not in gaps]
            print(
                f"  Пар с данными {len(comparable)}/{len(rows)}, пропуски в исходной версии {missing}"
            )
            regressed = [
                k
                for k in rows
                if previous[k][metric] is True and rows[k][metric] is False
            ]
            gained = [
                k
                for k in rows
                if previous[k][metric] is False and rows[k][metric] is True
            ]
            print(f"  Регрессии {regressed}, улучшения {gained}")
    for metric in ("seconds", "tokens"):
        ids = [
            k
            for k in rows
            if rows[k][metric] is not None
            and (previous is None or previous[k][metric] is not None)
        ]
        if ids:
            before = (
                f"{median(previous[k][metric] for k in ids)} → " if previous else ""
            )
            print(
                f"{metric} медиана по {len(ids)}: {before}{median(rows[k][metric] for k in ids)}"
            )
    return 1 if bad else 2 if unknown else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("check")
    sub.add_parser("prompt").add_argument("id")
    sub.add_parser("template").add_argument("ids", nargs="*")
    grade = sub.add_parser("score")
    grade.add_argument("result", type=Path)
    grade.add_argument("--baseline", type=Path)
    grade.add_argument("--only", nargs="+")
    grade.add_argument("--behavior-only", action="store_true")
    args = parser.parse_args()
    skills = {p.name for p in (ROOT / "skills").iterdir() if p.is_dir()}
    if args.action == "check":
        skills = check_repo(ROOT)
    cases, digest = load_cases(ROOT, skills)
    if args.action == "check":
        tests = unittest.defaultTestLoader.discover(
            str(ROOT / "evals"), pattern="test_suite.py"
        )
        require(
            tests.countTestCases() > 0
            and unittest.TextTestRunner().run(tests).wasSuccessful(),
            "Не прошли проверки оценивания",
        )
        print(
            f"Проверена структура {len(cases)} запросов. Поведение модели не оценивалось."
        )
        return 0
    if args.action == "prompt":
        print(cases[args.id][args.id.split(".")[1]])
        return 0
    ids = (args.ids if args.action == "template" else args.only) or list(cases)
    require(len(set(ids)) == len(ids) and set(ids) <= cases.keys(), "Неверная выборка")
    if args.action == "template":
        print(json.dumps(template(ids, digest), ensure_ascii=False, indent=2))
        return 0

    def read(path):
        data = json.loads(path.read_text())
        rows = score(data, cases, digest, skills)
        require(
            rows.keys() == set(ids), "Неполный прогон или выборка не совпадает с --only"
        )
        print(f"{data['revision']} / {data['model']} / {len(rows)} из {len(cases)}")
        return data, rows

    previous = None
    if args.baseline:
        base, previous = read(args.baseline)
    data, rows = read(args.result)
    if previous is not None:
        require(
            base["model"] == data["model"] or base["revision"] == data["revision"],
            "Одновременно изменены версия и модель. Меняйте один фактор.",
        )
    return report(rows, previous, behavior_only=args.behavior_only)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        yaml.YAMLError,
    ) as exc:
        sys.exit(f"Ошибка проверки: {exc}")
