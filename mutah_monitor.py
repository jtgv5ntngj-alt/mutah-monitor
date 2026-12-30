#!/usr/bin/env python3
"""
مراقب جريدة المواد - جامعة مؤتة (كلية الأعمال / تخصص المحاسبة)
--------------------------------------------------------------
يراقب المواد المتبقية في الخطة الدراسية (الإجبارية والاختيارية) بدون أي مكتبات خارجية.
يدعم:
  - التشغيل المستمر في الخلفية (الافتراضي: فحص كل 5 دقائق)
  - التشغيل مرة واحدة (--once) لاستخدامه مع cron أو Task Scheduler
  - تنبيهات Telegram اختيارية عبر متغيرات البيئة TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID
  - تنبيه صوتي/سطح المكتب عند توفره، مع حفظ آخر حالة في mutah_state.json
"""

from __future__ import annotations

import argparse
import html as html_mod
import http.cookiejar
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Set, Tuple

# ضبط ترميز الإخراج ليدعم العربية على ويندوز
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

URL = "https://subp.mutah.edu.jo/"
BUSINESS_FACULTY_ID = "21"
JORDAN_TZ = timezone(timedelta(hours=3))
STATE_FILE = Path(__file__).resolve().with_name("mutah_state.json")

# المواد الخمس الرئيسية المطلوبة في الجدول
MAIN_COURSES: Dict[str, str] = {
    "2109101": "مبادئ التسويق (كلية إجباري)",
    "2104112": "مبادئ الاقتصاد الكلي (تخصص اختياري)",
    "2103470": "مناهج البحث العلمي وتطبيقاتها في المحاسبة (تخصص إجباري)",
    "2103472": "حالات محاسبية معاصرة (تخصص اختياري)",
    "2103466": "معايير التدقيق الدولية (تخصص إجباري)",
}

# باقي المواد الاختيارية غير المأخوذة (لتنبيهك إذا نزلت مادة أو شعبة جديدة)
OTHER_ELECTIVES: Dict[str, str] = {
    "2101303": "بحوث العمليات في الإدارة",
    "2101450": "الإدارة الاستراتيجية",
    "2102206": "السلوك التنظيمي",
    "2103367": "محاسبة تكاليف متقدمة",
    "2105332": "الأعمال الإلكترونية",
}

ALL_TRACKED: Dict[str, str] = {**MAIN_COURSES, **OTHER_ELECTIVES}
NON_HALAT_ELECTIVES: Set[str] = set(OTHER_ELECTIVES.keys())

PREFERRED_DAYS_TOKENS = ("أحد", "ثلاثاء", "خميس")
EXCLUDED_DAYS_TOKENS = ("إثنين", "اثنين", "أربعاء", "اربعاء", "سبت")


def now_jordan() -> str:
    return datetime.now(JORDAN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def is_sun_tue_thu(days: str) -> bool:
    has_preferred = any(tok in days for tok in PREFERRED_DAYS_TOKENS)
    has_excluded = any(tok in days for tok in EXCLUDED_DAYS_TOKENS)
    return has_preferred and not has_excluded


def extract_hidden_fields(page_html: str) -> Dict[str, str]:
    fields: Dict[str, str] = {}
    for name in ("__VIEWSTATE", "__VIEWSTATEGENERATOR", "__EVENTVALIDATION"):
        match = re.search(rf'name="{name}"[^>]*value="([^"]*)"', page_html)
        if match:
            fields[name] = html_mod.unescape(match.group(1))
    return fields


def parse_grid_and_pages(page_html: str) -> Tuple[List[Dict[str, str]], List[int]]:
    marker = page_html.find('id="GridView1"')
    if marker == -1:
        return [], []

    # نأخذ جزء الصفحة من بداية الجدول وحتى نهاية الـ form لتشمل صفحات الترقيم المتداخلة
    form_end = page_html.find("</form>", marker)
    section = page_html[marker : form_end if form_end != -1 else len(page_html)]

    pages = sorted({int(p) for p in re.findall(r"Page\$(\d+)", section)})

    rows: List[Dict[str, str]] = []
    for tr_html in re.findall(r"<tr[^>]*>(.*?)</tr>", section, re.S):
        tds = [
            re.sub(r"\s+", " ", html_mod.unescape(re.sub(r"<[^>]+>", "", td))).strip()
            for td in re.findall(r"<td[^>]*>(.*?)</td>", tr_html, re.S)
        ]
        if len(tds) == 12:
            rows.append(
                {
                    "faculty": tds[0],
                    "course_id": tds[1],
                    "name": tds[2],
                    "section": tds[3],
                    "instructor": tds[4],
                    "capacity": tds[5],
                    "enrolled": tds[6],
                    "days": tds[7],
                    "start": tds[8],
                    "end": tds[9],
                    "room": tds[10],
                    "notes": tds[11],
                }
            )
    return rows, pages


def fetch_business_courses(timeout: int = 25) -> Dict[str, Dict[str, str]]:
    """يجلب جميع شعب كلية الأعمال من الجريدة ويعيد قاموساً للشعب المتابعة."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", "Mozilla/5.0 (MutahScheduleMonitor/1.0)")]

    # 1) الصفحة الأولى للحصول على __VIEWSTATE والكوكيز
    first_html = opener.open(URL, timeout=timeout).read().decode("utf-8", "replace")
    hidden = extract_hidden_fields(first_html)
    if "__VIEWSTATE" not in hidden:
        raise RuntimeError("تعذّر قراءة __VIEWSTATE من الصفحة (ربما تغير تصميم الموقع).")

    # 2) فلترة كلية الأعمال (21)
    form_data = {
        "__EVENTTARGET": "lstSearchCol",
        "__EVENTARGUMENT": "",
        "__LASTFOCUS": "",
        **hidden,
        "lstSearchCol": BUSINESS_FACULTY_ID,
        "txtSearchSubID": "",
        "txtSearchSubName": "",
        "txtSearchSection": "",
        "txtSearchTeacher": "",
    }
    req = urllib.request.Request(
        URL,
        data=urllib.parse.urlencode(form_data).encode("utf-8"),
        method="POST",
    )
    current_html = opener.open(req, timeout=timeout).read().decode("utf-8", "replace")
    all_rows, found_pages = parse_grid_and_pages(current_html)
    visited_pages: Set[int] = {1}
    pending_pages: List[int] = [p for p in found_pages if p not in visited_pages]

    # 3) المرور على جميع الصفحات المتبقية
    while pending_pages:
        page_num = pending_pages.pop(0)
        if page_num in visited_pages:
            continue
        hidden = extract_hidden_fields(current_html)
        page_data = {
            "__EVENTTARGET": "GridView1",
            "__EVENTARGUMENT": f"Page${page_num}",
            "__LASTFOCUS": "",
            **hidden,
            "lstSearchCol": BUSINESS_FACULTY_ID,
            "txtSearchSubID": "",
            "txtSearchSubName": "",
            "txtSearchSection": "",
            "txtSearchTeacher": "",
        }
        req_p = urllib.request.Request(
            URL,
            data=urllib.parse.urlencode(page_data).encode("utf-8"),
            method="POST",
        )
        current_html = opener.open(req_p, timeout=timeout).read().decode("utf-8", "replace")
        rows_p, pages_p = parse_grid_and_pages(current_html)
        all_rows.extend(rows_p)
        visited_pages.add(page_num)
        for p in pages_p:
            if p not in visited_pages and p not in pending_pages:
                pending_pages.append(p)
        pending_pages.sort()

    tracked: Dict[str, Dict[str, str]] = {}
    for row in all_rows:
        cid = row["course_id"]
        if cid in ALL_TRACKED:
            key = f"{cid}#{row['section']}"
            tracked[key] = row

    return tracked


def format_section(row: Dict[str, str]) -> str:
    return (
        f"{row['course_id']} ({row['name']}) | شعبة {row['section']} | "
        f"{row['instructor']} | {row['days']} {row['start']}-{row['end']} | "
        f"مسجلين {row['enrolled']}/{row['capacity']} | القاعة: {row['room']}"
    )


def compare_snapshots(
    old: Dict[str, Dict[str, str]],
    new: Dict[str, Dict[str, str]],
    track_enrolled: bool = True,
) -> Tuple[List[str], List[str]]:
    """يقارن حالتين ويعيد (التغييرات المهمة, تغييرات عدد المسجلين فقط)."""
    important: List[str] = []
    enrolled_only: List[str] = []

    all_keys = sorted(set(old.keys()) | set(new.keys()))
    for key in all_keys:
        if key not in old:
            row = new[key]
            cid = row["course_id"]
            tags = []
            if cid == "2109101" and is_sun_tue_thu(row["days"]):
                tags.append("🔥 تسويق أحد/ثلاثاء")
            elif cid in ("2101450", "2103367"):
                tags.append("🔥 اختياري جديد نزل")
            elif cid in NON_HALAT_ELECTIVES:
                tags.append("⭐ شعبة اختياري جديدة")
            else:
                tags.append("🆕 شعبة جديدة")
            important.append(f"[{' | '.join(tags)}] {format_section(row)}")
            continue

        if key not in new:
            row = old[key]
            important.append(f"[❌ أُزيلت/أُلغيت شعبة] {format_section(row)}")
            continue

        prev = old[key]
        curr = new[key]
        structural_fields = {
            "days": "الأيام",
            "start": "من",
            "end": "إلى",
            "instructor": "المدرس",
            "capacity": "السعة",
            "room": "القاعة",
            "notes": "الملاحظات",
            "name": "اسم المادة",
        }
        diffs = []
        for field, label in structural_fields.items():
            if prev.get(field, "") != curr.get(field, ""):
                diffs.append(f"{label}: '{prev.get(field, '')}' ← '{curr.get(field, '')}'")

        if diffs:
            important.append(
                f"[✏️ تعديل] {curr['course_id']} ({curr['name']}) شعبة {curr['section']}: "
                + " ، ".join(diffs)
            )
        elif track_enrolled and prev.get("enrolled", "") != curr.get("enrolled", ""):
            note = " ⚠️ (انتبه! تغيّرت عن 0)" if prev.get("enrolled") == "0" or curr.get("enrolled") == "0" else ""
            enrolled_only.append(
                f"[👥 المسجلين] {curr['course_id']} ({curr['name']}) شعبة {curr['section']}: "
                f"{prev.get('enrolled')}/{prev.get('capacity')} ← "
                f"{curr.get('enrolled')}/{curr.get('capacity')}{note}"
            )

    return important, enrolled_only


def send_telegram(message: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": message[:4000]}
    ).encode("utf-8")
    try:
        req = urllib.request.Request(api_url, data=payload, method="POST")
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as exc:
        print(f"[{now_jordan()}] تعذّر إرسال تنبيه Telegram: {exc}", flush=True)


def notify_desktop(title: str, body: str) -> None:
    system = platform.system()
    try:
        if system == "Linux" and shutil.which("notify-send"):
            subprocess.Popen(["notify-send", title, body[:300]])
        elif system == "Darwin" and shutil.which("osascript"):
            safe_title = title.replace('"', '\\"')
            safe_body = body[:250].replace('"', '\\"').replace("\n", " ")
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{safe_body}" with title "{safe_title}"']
            )
        elif system == "Windows":
            import winsound

            winsound.Beep(1000, 350)
    except Exception:
        pass
    print("\a", end="", flush=True)


def notify(title: str, lines: List[str]) -> None:
    text = f"{title}\n" + "\n".join(lines) + f"\n\n{URL}"
    print("\n" + "=" * 68)
    print(f"[{now_jordan()}] {title}")
    for line in lines:
        print("  " + line)
    print("=" * 68 + "\n", flush=True)
    notify_desktop(title, "\n".join(lines))
    send_telegram(text)


def load_state(path: Path) -> Dict[str, Dict[str, str]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("courses", {}) if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(path: Path, courses: Dict[str, Dict[str, str]]) -> None:
    payload = {
        "updated_at": now_jordan(),
        "url": URL,
        "courses": courses,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def print_snapshot_summary(courses: Dict[str, Dict[str, str]]) -> None:
    print(f"[{now_jordan()}] تم حفظ خط الأساس ({len(courses)} شعبة متابعة):")
    for cid, label in ALL_TRACKED.items():
        secs = [v for v in courses.values() if v["course_id"] == cid]
        if not secs:
            print(f"  - {cid} {label}: غير مطروحة (0 شعب)")
        else:
            for s in sorted(secs, key=lambda x: int(x["section"]) if x["section"].isdigit() else 999):
                print(
                    f"  - {cid} ش{s['section']} ({s['name']}): "
                    f"{s['days']} {s['start']}-{s['end']} | {s['enrolled']}/{s['capacity']} | {s['instructor']}"
                )
    print(flush=True)


def run_check(state_path: Path, track_enrolled: bool) -> None:
    current = fetch_business_courses()
    previous = load_state(state_path)

    if not previous:
        save_state(state_path, current)
        print_snapshot_summary(current)
        if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
            lines = [f"✅ تم تفعيل مراقب جريدة جامعة مؤتة بنجاح ({len(current)} شعبة متابعة).", ""]
            for cid, label in ALL_TRACKED.items():
                secs = [v for v in current.values() if v["course_id"] == cid]
                if not secs:
                    lines.append(f"• {cid} {label}: 0 شعب")
                else:
                    for s in sorted(secs, key=lambda x: int(x["section"]) if x["section"].isdigit() else 999):
                        lines.append(
                            f"• {cid} ش{s['section']} ({s['name']}): {s['days']} {s['start']}-{s['end']} | {s['enrolled']}/{s['capacity']}"
                        )
            lines.append(f"\nسأرسل لك إشعاراً فور أي تغيير.\n{URL}")
            send_telegram("\n".join(lines))
        return

    important, enrolled_only = compare_snapshots(previous, current, track_enrolled=track_enrolled)
    if previous != current:
        save_state(state_path, current)

    if important:
        notify("🚨 تغييرات مهمة في جريدة مواد جامعة مؤتة!", important + enrolled_only)
    elif enrolled_only:
        # تغيّر عدد المسجلين في 2103472 أو أي مادة أخرى
        halat_changed = any("2103472" in line for line in enrolled_only)
        if halat_changed:
            notify("⚠️ تحديث على عدد المسجلين (بما فيها حالات محاسبية معاصرة)", enrolled_only)
        else:
            print(f"[{now_jordan()}] تحديث عدد المسجلين فقط:")
            for line in enrolled_only:
                print("  " + line)
            print(flush=True)
    else:
        print(f"[{now_jordan()}] لا توجد تغييرات جديدة ({len(current)} شعبة).", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="مراقب جريدة المواد - جامعة مؤتة")
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        help="المدة بين كل فحص بالثواني (الافتراضي: 300 = 5 دقائق)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="تشغيل فحص واحد فقط والخروج (مناسب لـ cron أو Task Scheduler)",
    )
    parser.add_argument(
        "--ignore-enrolled",
        action="store_true",
        help="تجاهل تغييرات عدد المسجلين والتنبيه فقط عند تغيير الشعب/الأوقات/المواد",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=STATE_FILE,
        help=f"مسار ملف حفظ الحالة (الافتراضي: {STATE_FILE.name})",
    )
    args = parser.parse_args()

    track_enrolled = not args.ignore_enrolled

    if args.once:
        try:
            run_check(args.state, track_enrolled=track_enrolled)
            return 0
        except Exception as exc:
            print(f"[{now_jordan()}] خطأ أثناء الفحص: {exc}", file=sys.stderr, flush=True)
            return 1

    print(
        f"[{now_jordan()}] بدء المراقبة كل {args.interval} ثانية... (لإيقاف السكربت اضغط Ctrl+C)",
        flush=True,
    )
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        print(f"[{now_jordan()}] تنبيهات Telegram: مفعّلة", flush=True)
    else:
        print(f"[{now_jordan()}] تنبيهات Telegram: غير مفعّلة (التنبيه داخل الطرفية/سطح المكتب فقط)", flush=True)

    while True:
        try:
            run_check(args.state, track_enrolled=track_enrolled)
        except KeyboardInterrupt:
            print(f"\n[{now_jordan()}] تم إيقاف المراقبة.", flush=True)
            return 0
        except Exception as exc:
            print(f"[{now_jordan()}] تعذّر إكمال الفحص (سيُعاد المحاولة لاحقاً): {exc}", flush=True)

        try:
            time.sleep(max(30, args.interval))
        except KeyboardInterrupt:
            print(f"\n[{now_jordan()}] تم إيقاف المراقبة.", flush=True)
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
