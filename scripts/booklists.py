"""Resolve, freeze and reconcile two WeRead lists. Official API calls are read-only."""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

import zlibrary_links

NAMES = {"personal": "last30days个性化书单", "open": "last30days开放书单"}
SKILLS = Path(__file__).resolve().parents[2]
GATEWAY = "https://i.weread.qq.com/api/agent/gateway"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def normalized(value):
    return "".join(unicodedata.normalize("NFKC", str(value)).casefold().split())


def weread_version(text):
    """Read the two manifest layouts shipped by Tencent, ignoring the Markdown body."""
    header = re.match(r"\A---[ \t]*\n(.*?)^---[ \t]*$", text, re.M | re.S)
    require(header, "无法读取已安装微信读书技能的版本")
    in_metadata = False
    for line in header[1].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            in_metadata = line.rstrip() == "metadata:"
        elif not in_metadata:
            continue
        match = re.fullmatch(r"""version:\s*(["']?)(\d+\.\d+\.\d+)\1(?:\s+#.*)?""", line.strip())
        if match:
            return match[2]
    raise ValueError("无法读取已安装微信读书技能的版本")


def api(method, **params):
    key = os.environ.get("WEREAD_API_KEY")
    require(key, "未找到 WEREAD_API_KEY")
    spec = os.environ.get("WEREAD_SKILL_DIR")
    roots = [Path(spec)] if spec else [
        SKILLS / "weread-skills",
        Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "skills" / "weread-skills",
        Path.home() / ".agents" / "skills" / "weread-skills",
    ]
    manifest = next((root / "SKILL.md" for root in roots if (root / "SKILL.md").is_file()), None)
    require(manifest, "请安装 weread-skills，或用 WEREAD_SKILL_DIR 指定其目录")
    text = manifest.read_text(encoding="utf-8-sig")
    version = weread_version(text)
    body = json.dumps({"api_name": method, "skill_version": version, **params}).encode()
    req = Request(GATEWAY, data=body, headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + key})
    with urlopen(req, timeout=25) as response:
        result = json.load(response)
    require(isinstance(result, dict) and not result.get("errcode"), f"微信读书查询失败 {method}")
    return result


def official_link(book):
    for field in ("readerLink", "deepLink"):
        url = book.get(field, "")
        if not isinstance(url, str):
            continue
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "weread.qq.com":
            continue
        if re.fullmatch(r"/web/(?:reader|bookDetail)/[A-Za-z0-9_-]+", parsed.path):
            return "https://weread.qq.com" + parsed.path
        if parsed.path == "/book-detail":
            params = parse_qs(parsed.query)
            edition = params.get("v", [""])[0]
            if params.get("type") == ["1"] and re.fullmatch(r"[A-Za-z0-9_-]+", edition):
                return "https://weread.qq.com/book-detail?type=1&v=" + edition
    return None


def search(title, context):
    require(context.strip(), "缺少触发查书的用户请求")
    result = api("/store/search", scope=10, keyword=title, context=context)
    rows = []
    for group in result.get("results", []):
        for row in group.get("books", []):
            book = row.get("bookInfo", {})
            if book.get("bookId") and str(book.get("soldout", 0)) != "1":
                rows.append({**{k: book.get(k) for k in ("bookId", "title", "author", "translator")},
                             "link": official_link(book)})
    return rows


def edition_code(official_url):
    parsed = urlsplit(official_url)
    if parsed.path == "/book-detail":
        return parse_qs(parsed.query)["v"][0]
    return parsed.path.rsplit("/", 1)[-1]


def local_note(vault, ref):
    require(isinstance(ref, dict), "个性化书目缺少知识库出处")
    require(vault is not None and vault.is_dir(), "请用 --vault 指定可读取的 Markdown 笔记目录")
    relative = Path(ref["path"])
    require(not relative.is_absolute(), "笔记出处需要库内相对路径")
    full = (vault / relative).resolve()
    require(full.is_relative_to(vault.resolve()) and full.suffix.lower() == ".md" and full.is_file(),
            "知识库出处无法定位: " + str(relative))
    heading = ref.get("heading", "").strip()
    content = full.read_text(encoding="utf-8-sig")
    require(content.strip(), "笔记没有正文: " + str(relative))
    if not heading:
        return {"path": relative.as_posix()}
    headings = [m[1].strip().rstrip("#").strip() for m in
                re.finditer(r"(?m)^#{1,6}[ \t]+(.+)$", content)]
    require(heading in headings, "笔记标题未找到: " + str(relative) + " / " + heading)
    return {"path": relative.as_posix(), "heading": heading}


def checked_evidence(evidence, end):
    require(isinstance(evidence, list) and evidence, "每本书须有近期讨论出处")
    checked = []
    for item in evidence:
        day = date.fromisoformat(item["date"])
        require(end - timedelta(days=29) <= day <= end, "出处日期在本次窗口以外")
        parsed = urlsplit(item["url"])
        require(parsed.scheme in {"https", "http"} and parsed.hostname, "缺少有效的讨论链接")
        require(str(item.get("voice", "")).strip(), "须说明讨论来自哪个平台或读者")
        checked.append({k: item[k] for k in ("date", "voice", "url")})
    return checked


def account_and_name():
    profile = api("/user")
    vid = str(profile.get("userVid") or "").strip()
    require(vid, "无法确认微信读书账号")
    return hashlib.sha256(vid.encode()).hexdigest(), profile.get("name", "")


def preview_selection(draft, vault=None, group=None):
    end = date.fromisoformat(draft["as_of"])
    require(end <= date.today(), "截至日不能在未来")
    question = str(draft.get("question") or "").strip()
    groups = [group] if group else [
        k for k in NAMES if k in draft and (k == "open" or vault is not None or question)]
    lists = {}
    for key in groups:
        rows = draft.get(key)
        require(isinstance(rows, list), f"{NAMES[key]}书目格式无效")
        selected, seen = [], set()
        for row in rows:
            result = {f: row[f].strip() for f in ("title", "author", "reason")}
            require(all(result.values()), "缺少书名、作者或推荐理由")
            bid = str(row.get("bookId") or "").strip()
            identity = bid or (normalized(result["title"]), normalized(result["author"]))
            require(identity not in seen, f"{NAMES[key]}出现重复书目")
            seen.add(identity)
            result.update(bookId=bid, link=official_link(row), evidence=checked_evidence(row["evidence"], end))
            for field in ("isbn", "translator", "publisher"):
                if isinstance(row.get(field), str) and row[field].strip():
                    result[field] = row[field].strip()
            if key == "personal":
                if vault is not None and row.get("note"):
                    result["note"] = local_note(vault, row["note"])
                else:
                    require(question, "个性化推荐需要本次问题或明确指定的笔记目录")
            selected.append(result)
        lists[key] = selected
    require(any(lists.values()), "没有可显示的书目。个性化推荐可提供问题或指定笔记目录")
    return {"as_of": end.isoformat(), **lists}


def render_preview(selection, zlibrary_host=zlibrary_links.DEFAULT_HOST):
    end = date.fromisoformat(selection["as_of"])
    groups = [key for key in NAMES if key in selection]
    title = NAMES[groups[0]] if len(groups) == 1 else "微信读书双书单"
    lines = [f"# {title} · {end}", "", f"讨论时间：{end - timedelta(days=29)} 至 {end}。", ""]
    for key in groups:
        if len(groups) > 1:
            lines.extend([f"## {NAMES[key]}", ""])
        if not selection[key]:
            lines.append("本期没有找到符合条件的版本。")
        for book in selection[key]:
            lines.extend([f"### 《{book['title']}》 · {book['author']}", "", book["reason"], ""])
            if "note" in book:
                note = book["note"]
                where = note["path"] + (f" › {note['heading']}" if note.get("heading") else "")
                lines.extend([f"笔记依据：{where}", ""])
            links = [f"[{item['voice']} · {item['date']}]({item['url']})" for item in book["evidence"]]
            links.append(f"[微信读书]({book['link']})" if book["link"] else "微信读书版本待核实")
            edition = book.get("zlibrary_edition")
            if edition:
                links.append(f"[Z-Library 同版书目]({edition})")
            else:
                links.append(f"[在 Z-Library 搜索]({zlibrary_links.search_link(book, zlibrary_host)})")
            lines.extend([" · ".join(links), ""])
    lines.append("可选：回复「存到我的微信读书」，再选书目及保存方式。")
    return "\n".join(lines).rstrip() + "\n"


def save_new_plan(path, plan):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".booklists-", suffix=".tmp", delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            json.dump(plan, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        # Windows rename refuses to replace a destination. POSIX rename would replace it.
        if os.name == "nt":
            os.rename(staged, path)
        else:
            os.link(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def selected_editions(draft, picks):
    """Select a whole list (open) or individual editions (open:123) before any account call."""
    require(picks, "请先选择要保存的书单或书目")
    selected = {}
    for pick in picks:
        group, colon, bid = pick.partition(":")
        require(group in NAMES and (not colon or bid), f"无效选择 {pick}")
        rows = draft.get(group, [])
        require(isinstance(rows, list), "书目格式无效")
        matches = [r for r in rows if not colon or str(r.get("bookId") or "") == bid]
        require(matches, f"找不到所选书目 {pick}")
        entries = selected.setdefault(group, {})
        for row in matches:
            edition = str(row.get("bookId") or "").strip()
            require(edition, f"请先核实所选《{row['title']}》的微信读书版本")
            entries[edition] = row
    return selected


def save_editions(draft, picks):
    selected = selected_editions(draft, picks)
    catalog, lists = {}, {}
    for group, entries in selected.items():
        books = []
        for bid, row in entries.items():
            if bid not in catalog:
                catalog[bid] = api("/book/info", bookId=bid)
            book = catalog[bid]
            link = official_link(book)
            require(str(book.get("bookId")) == bid and str(book.get("soldout", 0)) != "1"
                    and link, f"无法确认可保存的电子书版本 {bid}")
            for field in ("title", "author"):
                require(book.get(field) and normalized(row[field]) == normalized(book[field]),
                        f"{bid} 与所选书名或作者不符，请重新核对版本")
            preview_link = official_link(row)
            if preview_link:
                require(edition_code(preview_link) == edition_code(link),
                        f"《{row['title']}》与预览中的版本链接不一致，请重新核对")
            books.append({"bookId": bid, "title": book["title"], "author": book["author"],
                          "link": link, **{k: book[k] for k in ("translator", "publisher", "isbn")
                                           if book.get(k)}})
        lists[group] = books
    return lists


def prepare(args):
    require(not args.state.exists(), "本批次已有固定计划。用 status 续办；新选书请另建批次")
    draft = load(args.draft)
    lists = save_editions(draft, args.pick)
    account, _ = account_and_name()
    plan = dict(schema=2, run=uuid.uuid4().hex, account=account, mode=args.mode,
                as_of=draft["as_of"], **lists)
    save_new_plan(args.state, plan)
    return {"run": plan["run"], "state": str(args.state), "lists": {
        NAMES[k]: len(rows) for k, rows in lists.items()}, "mode": args.mode}


def reconcile(plan, shelf_ids, views):
    mode = plan["mode"]
    require(mode in ("shelf", "booklist"), "未知保存方式，请重新选择")
    groups = [k for k in NAMES if plan.get(k)]
    require(groups, "计划中没有已选书目")
    result = {"run": plan["run"], "mode": mode, "shelf_missing": [], "lists": {}}
    if mode == "shelf":
        targets = {b["bookId"]: b for key in groups for b in plan[key]}
        result["shelf_missing"] = [{k: book[k] for k in ("bookId", "title", "link")}
                                   for bid, book in targets.items() if bid not in shelf_ids]
        result["verified"] = not result["shelf_missing"]
        return result
    for key, name in NAMES.items():
        if key not in groups:
            continue
        ids = [b["bookId"] for b in plan[key]]
        view = views.get(name, {})
        state = view.get("state", "unknown")
        require(state in {"unknown", "unavailable", "ambiguous", "missing", "present"}, "书单观察状态无效")
        if state in {"present", "missing", "ambiguous"}:
            require(view.get("scope") == "my_created_booklists",
                    "请从当前账号自己创建的书单取得观察结果")
        members = view.get("members", [])
        require(isinstance(members, list) and all(isinstance(i, str) for i in members),
                "members 必须是实际识别的版本 ID 数组")
        present = set(members) if state == "present" else set()
        absent = [bid for bid in ids if bid not in present]
        complete_scan = view.get("all_pages") is True
        if state == "present" and not absent:
            action = "verified"
        elif state == "present" and complete_scan:
            action = "add_missing"
        elif state == "missing" and complete_scan:
            action = "create"
        elif state == "ambiguous":
            action = "identify_list"
        elif state == "unavailable":
            action = "keep_recommendations"
        else:
            action = "inspect"
        result["lists"][name] = {"action": action, "target_count": len(ids),
                                "verified_ids": [i for i in ids if i in present],
                                "outstanding_ids": absent}
    result["verified"] = all(
        item["action"] == "verified" for item in result["lists"].values())
    return result


def status(args):
    plan = load(args.state)
    if plan["schema"] == 1:
        return {"run": plan["run"], "verified": False, "action": "choose_save_mode",
                "message": "旧计划未区分入架与建单。请按本次选择使用新文件建立保存计划。"}
    require(plan["schema"] == 2 and plan.get("mode") in ("shelf", "booklist"), "不支持的保存计划")
    account, name = account_and_name()
    require(account == plan["account"], "当前账号与本批次计划不同")
    shelf_ids = set()
    if plan["mode"] == "shelf":
        shelf = api("/shelf/sync")
        require(isinstance(shelf.get("books"), list), "书架返回不完整，稍后重查")
        shelf_ids = {str(b["bookId"]) for b in shelf["books"] if b.get("bookId")}
    views = {}
    if plan["mode"] == "booklist" and args.ui:
        proof = load(args.ui)
        require(proof.get("run") == plan["run"] and proof.get("account_checked") is True,
                "请在本次运行的同一账号重新观察个人书单")
        when = datetime.fromisoformat(proof["observed_at"])
        require(when.tzinfo is not None and timedelta(seconds=-30) <=
                datetime.now(timezone.utc) - when <= timedelta(minutes=10),
                "书单观察已过期或缺少时区，请重新打开书单")
        views = proof["lists"]
        require(isinstance(views, dict) and set(views) <= set(NAMES.values()),
                "书单观察的名称不匹配")
    return {"account_name": name, **reconcile(plan, shelf_ids, views)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    lookup = commands.add_parser("search")
    lookup.add_argument("title")
    lookup.add_argument("--context", required=True, help="本次用户请求，仅保留找书所需信息")
    preview = commands.add_parser("preview", help="免登录输出 Markdown 推荐，不访问微信读书账号")
    preview.add_argument("draft", type=Path)
    preview.add_argument("--vault", type=Path, help="仅在明确指定笔记目录时使用")
    preview.add_argument("--list", choices=NAMES, dest="group", help="只显示指定榜单")
    preview.add_argument("--match-zlibrary", action="store_true", help="用已登录的本机 zlib 查询当前书单的同版书目")
    preview.add_argument("--zlibrary-host", choices=zlibrary_links.HOSTS, default=zlibrary_links.DEFAULT_HOST,
                         help="为搜索链接选用自己常用的 Z-Library 站点")
    start = commands.add_parser("prepare", help="按用户选定的书目和保存方式准备计划")
    start.add_argument("draft", type=Path)
    start.add_argument("--mode", choices=("shelf", "booklist"), required=True)
    start.add_argument("--pick", action="append", required=True, help="open、personal 或 榜单:版本ID，可重复")
    start.add_argument("--state", type=Path, required=True)
    check = commands.add_parser("status")
    check.add_argument("state", type=Path)
    check.add_argument("--ui", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "search":
            result = search(args.title, args.context)
        elif args.action == "preview":
            selection = preview_selection(load(args.draft), args.vault, args.group)
            if args.match_zlibrary:
                books = (book for key in NAMES for book in selection.get(key, []))
                message = zlibrary_links.lookup_editions(books)
                if message:
                    print(message, file=sys.stderr)
            print(render_preview(selection, args.zlibrary_host), end="")
            return
        elif args.action == "prepare":
            result = prepare(args)
        else:
            result = status(args)
    except (ValueError, KeyError, TypeError, OSError, HTTPError, URLError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
