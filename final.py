import importlib
import json
import html
import sqlite3
import subprocess
import sys
import threading
import time


def ensure_packages():
    required = {
        "requests": "requests",
        "telebot": "pyTelegramBotAPI",
    }
    for mod, pkg in required.items():
        try:
            importlib.import_module(mod)
        except ImportError:
            cmd = [sys.executable, "-m", "pip", "install", "-q", pkg]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode != 0:
                subprocess.check_call(
                    cmd + ["--break-system-packages"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )


ensure_packages()

import requests
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# ════════════════════════════════════════════════════════════════
#  الإعدادات الأساسية
# ════════════════════════════════════════════════════════════════
TG_TOKEN = "6215377129:AAFajtaDOQ6gK0jjnvGkbURlwXQYJ4wcPKw"
ADMIN_ID = 1732486649
TIMEOUT  = 25

bot = telebot.TeleBot(TG_TOKEN, parse_mode="HTML")
db_lock = threading.Lock()
active_tasks = set()
user_sessions = {}  # تخزين مؤقت في الذاكرة أثناء خطوات الإدخال فقط


def safe_json(response):
    try:
        return response.json()
    except Exception:
        return None


# ════════════════════════════════════════════════════════════════
#  إدارة قاعدة البيانات والصلاحيات (SQLite)
# ════════════════════════════════════════════════════════════════
def init_db():
    with db_lock:
        conn = sqlite3.connect("qureo_users.db")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                username TEXT,
                status TEXT DEFAULT 'pending',
                used_count INTEGER DEFAULT 0,
                joined_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.commit()
        conn.close()


def register_user(user_id: int, full_name: str, username: str):
    with db_lock:
        conn = sqlite3.connect("qureo_users.db")
        conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, status)
            VALUES (?, ?, ?, 'pending')
            ON CONFLICT(user_id) DO UPDATE SET
                full_name = excluded.full_name,
                username = excluded.username
            """,
            (user_id, full_name or "مستخدم", username or ""),
        )
        conn.commit()
        conn.close()


def get_user_status(user_id: int) -> str:
    if user_id == ADMIN_ID:
        return "active"
    with db_lock:
        conn = sqlite3.connect("qureo_users.db")
        row = conn.execute("SELECT status FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
        return row[0] if row else "pending"


def set_user_status(user_id: int, status: str, increment_used: bool = False):
    with db_lock:
        conn = sqlite3.connect("qureo_users.db")
        if increment_used:
            conn.execute(
                "UPDATE users SET status = ?, used_count = used_count + 1 WHERE user_id = ?",
                (status, user_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (user_id, full_name, username, status)
                VALUES (?, 'مضاف يدوياً', '', ?)
                ON CONFLICT(user_id) DO UPDATE SET status = excluded.status
                """,
                (user_id, status),
            )
        conn.commit()
        conn.close()


def get_all_users():
    with db_lock:
        conn = sqlite3.connect("qureo_users.db")
        rows = conn.execute(
            "SELECT user_id, full_name, username, status, used_count FROM users ORDER BY joined_at DESC"
        ).fetchall()
        conn.close()
        return rows


# ════════════════════════════════════════════════════════════════
#  منطق منصة Qureo
# ════════════════════════════════════════════════════════════════
class QureoClient:
    BASE = "https://me-tp.qureo.education/api/study"
    LOGIN = "https://me-portal.qureo.education/oauth2/password-login"
    USERINFO = "https://me-portal.qureo.education/oauth2/userinfo"
    TP_HOME = "https://me-tp.qureo.education/"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36",
            "Content-Type": "application/json",
            "origin": "https://me-portal.qureo.education",
            "referer": "https://me-portal.qureo.education/login",
            "accept-language": "en-US,en;q=0.9,ar;q=0.8",
        })
        self.userinfo = {}
        self.courses = []

    def login(self, student_id, password):
        r = self.session.post(
            self.LOGIN,
            data=json.dumps({"student_id": student_id, "password": password}),
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        if r.status_code not in (200, 302):
            raise RuntimeError(f"فشل تسجيل الدخول (HTTP {r.status_code})")
        u = self.session.get(self.USERINFO, timeout=TIMEOUT)
        self.userinfo = safe_json(u) or {}
        if not self.userinfo.get("id"):
            raise RuntimeError("بيانات الطالب غير صحيحة أو الحساب غير موجود.")
        raw = self.userinfo.get("available_courses") or []
        real = [
            c for c in raw
            if "trial" not in (c.get("course_code") or "").lower()
            and "trial" not in (c.get("content_id") or "").lower()
        ]
        self.courses = real or raw
        return self.userinfo

    def is_grade_two(self):
        has_python = any(
            "python" in ((c.get("course_code") or c.get("content_id") or "").lower())
            for c in self.courses
        )
        return len(self.courses) >= 2 or has_python

    def find_course(self, keyword):
        kw = keyword.lower()
        for c in self.courses:
            text = f"{c.get('course_code', '')} {c.get('content_id', '')}".lower()
            if kw == "javascript" and ("javascript" in text or ("java" in text and "python" not in text)):
                return c
            if kw == "python" and "python" in text:
                return c
        return None

    def _select_course(self, content_id):
        self.session.headers.update({"referer": self.TP_HOME})
        self.session.cookies.set("student_selected_content_id", content_id, domain="me-tp.qureo.education")
        self.session.get(f"{self.TP_HOME}?content_id={content_id}", allow_redirects=False, timeout=TIMEOUT)
        self.session.get(f"{self.BASE}/students/me", allow_redirects=True, timeout=TIMEOUT)

    def _get_section_id(self, content_id):
        data = safe_json(self.session.get(f"{self.BASE}/courses/{content_id}", timeout=TIMEOUT)) or {}
        basic = data.get("basic_section")
        if isinstance(basic, dict) and basic.get("id") is not None:
            return basic["id"]
        sections = data.get("sections")
        if isinstance(sections, list) and sections:
            if isinstance(sections[0], dict) and sections[0].get("id") is not None:
                return sections[0]["id"]
        return 5 if content_id == "javascript_ar" else None

    def _get_test_result(self, cid, is_review):
        path = "review/result" if is_review else "test/result"
        data = safe_json(self.session.get(f"{self.BASE}/students/chapters/{cid}/{path}", timeout=TIMEOUT))
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        return data or {}

    def _extract_answers(self, result):
        answers = {}
        for c in result.get("choice_results", []):
            correct = next((ch["choice"]["id"] for ch in c.get("choices", []) if ch.get("correct")), None)
            if correct:
                answers[c["question_id"]] = ("choice", correct)
        for d in result.get("description_results", []):
            if d.get("model_answer"):
                answers[d["question_id"]] = ("desc", d["model_answer"])
        return answers

    def _solve_try_talk(self, talk, default_lang):
        talk_type = talk.get("type", "try")
        body = talk.get("body") or {}
        codes = body.get("codes", [])
        if not codes:
            return
        code = next((c for c in codes if c.get("editable")), codes[0])
        editor_type = body.get("editor_type", "code")
        lang = code.get("lang") or default_lang
        url = f"{self.BASE}/students/lecture-talks/{talk['id']}"

        if editor_type == "demo":
            self.session.put(
                url,
                json={"value": {f"{talk_type}_demo": {"lang": lang, "answer": code.get("code") or ""}}},
                timeout=TIMEOUT,
            )
            return

        if editor_type in ("part", "line"):
            placeholders = code.get("placeholders") or []
            if not placeholders:
                return
            partial = [{"name": p.get("name", ""), "code": p.get("model_answer", "")} for p in placeholders]
            r = self.session.put(
                url,
                json={"value": {f"{talk_type}_partial": {"lang": lang, "answers": partial}}},
                timeout=TIMEOUT,
            )
            if r.status_code != 200:
                values = [p.get("model_answer", "") for p in placeholders]
                self.session.put(
                    url,
                    json={"value": {talk_type: {"lang": lang, "answer": json.dumps({"parts": values})}}},
                    timeout=TIMEOUT,
                )
            return

        answer = code.get("model_answer") or ""
        if answer:
            self.session.put(url, json={"value": {talk_type: {"lang": lang, "answer": answer}}}, timeout=TIMEOUT)

    def _solve_talk(self, talk, default_lang):
        ttype = talk.get("type")
        body = talk.get("body") or {}
        url = f"{self.BASE}/students/lecture-talks/{talk['id']}"

        if ttype in ("choice_question", "choice_survey"):
            choices = body.get("choices", [])
            if choices:
                self.session.put(url, json={"value": {ttype: {"value": choices[0]["value"]}}}, timeout=TIMEOUT)
        elif ttype == "puzzle":
            model = body.get("model_answer") or [
                c.get("id", "") for c in (body.get("cards") or []) if isinstance(c, dict) and c.get("id")
            ]
            if model:
                self.session.put(url, json={"value": {"puzzle": {"answer": model}}}, timeout=TIMEOUT)
        elif ttype in ("try", "try_large"):
            self._solve_try_talk(talk, default_lang)

    def _solve_lectures(self, lectures, default_lang):
        for lec in lectures:
            lid = lec["id"]
            self.session.put(f"{self.BASE}/students/lectures/{lid}", timeout=TIMEOUT)
            lec_data = safe_json(self.session.get(f"{self.BASE}/lectures/{lid}", timeout=TIMEOUT)) or {}
            for talk in lec_data.get("talks", []):
                self._solve_talk(talk, default_lang)
            self.session.put(f"{self.BASE}/students/lectures/{lid}/complete", timeout=TIMEOUT)
            time.sleep(0.05)

    def _answer_question(self, qid, typ, val, is_review):
        path = "review-questions" if is_review else "test-questions"
        if typ == "choice":
            self.session.put(f"{self.BASE}/students/{path}/{qid}/answer/choice", json={"choice_id": val}, timeout=TIMEOUT)
        else:
            self.session.put(f"{self.BASE}/students/{path}/{qid}/answer/description", json={"answer_code": val}, timeout=TIMEOUT)

    def _fill_dummy(self, questions, is_review, default_lang):
        for q in questions:
            if not isinstance(q, dict) or "question" not in q:
                continue
            qid = q["question"]["id"]
            choices = q.get("choices")
            if choices:
                self._answer_question(qid, "choice", choices[0]["id"], is_review)
            elif q.get("descriptions") is not None:
                descs = q.get("descriptions") or []
                editable = next((d for d in descs if isinstance(d, dict) and d.get("editable")), descs[0] if descs else {})
                lang = (editable.get("lang") if isinstance(editable, dict) else None) or default_lang
                dummy = "print()" if "python" in lang.lower() else "console.log();"
                self._answer_question(qid, "desc", dummy, is_review)

    def _submit_answers(self, questions, answers, is_review):
        for q in questions:
            if not isinstance(q, dict) or "question" not in q:
                continue
            qid = q["question"]["id"]
            if qid in answers:
                typ, val = answers[qid]
                self._answer_question(qid, typ, val, is_review)

    def _solve_chapter(self, cid, is_review, default_lang):
        ch = safe_json(self.session.get(f"{self.BASE}/chapters/{cid}", timeout=TIMEOUT)) or {}
        if not ch:
            return
        lectures = sorted(ch.get("lectures", []), key=lambda x: x["seq"])
        total = (ch.get("chapter") or {}).get("question_count", 0)
        state = safe_json(self.session.get(f"{self.BASE}/students/chapters/{cid}/test", timeout=TIMEOUT)) or {}
        result = self._get_test_result(cid, is_review)
        correct = result.get("correct_count", 0) or 0

        if not state.get("work_in_process") and state.get("visible_result") and correct >= total:
            return

        self._solve_lectures(lectures, default_lang)

        if total == 0 or correct >= total:
            return

        self.session.put(f"{self.BASE}/students/chapters/{cid}/test", timeout=TIMEOUT)
        time.sleep(0.3)

        questions = safe_json(self.session.get(f"{self.BASE}/chapters/{cid}/test", timeout=TIMEOUT))
        if not isinstance(questions, list) or not questions:
            return

        answers = self._extract_answers(result)
        if len(answers) < len(questions):
            self._fill_dummy(questions, is_review, default_lang)
            time.sleep(1.2)
            result = self._get_test_result(cid, is_review)
            correct = result.get("correct_count", 0) or 0
            answers = self._extract_answers(result)
            if correct >= total:
                return
            self.session.put(f"{self.BASE}/students/chapters/{cid}/test", timeout=TIMEOUT)
            time.sleep(0.5)
            questions = safe_json(self.session.get(f"{self.BASE}/chapters/{cid}/test", timeout=TIMEOUT))
            if not isinstance(questions, list) or not questions:
                return

        self._submit_answers(questions, answers, is_review)
        time.sleep(1.2)

        result = self._get_test_result(cid, is_review)
        correct = result.get("correct_count", 0) or 0
        if 0 < correct < total:
            answers = self._extract_answers(result)
            if len(answers) >= total:
                self.session.put(f"{self.BASE}/students/chapters/{cid}/test", timeout=TIMEOUT)
                time.sleep(0.5)
                questions = safe_json(self.session.get(f"{self.BASE}/chapters/{cid}/test", timeout=TIMEOUT))
                if isinstance(questions, list) and questions:
                    self._submit_answers(questions, answers, is_review)
                    time.sleep(1.2)

    def run_course(self, course, label, progress_cb):
        content_id = course["content_id"]
        default_lang = "python" if "python" in content_id.lower() else "javascript"
        self._select_course(content_id)
        section_id = self._get_section_id(content_id)
        if section_id is None:
            raise RuntimeError(f"لم يتم العثور على قسم المادة: {label}")

        chapters = (safe_json(self.session.get(f"{self.BASE}/sections/{section_id}", timeout=TIMEOUT)) or {}).get("chapters", [])
        if not chapters:
            raise RuntimeError(f"لا توجد فصول متاحة في {label}")

        chapters.sort(key=lambda c: c.get("seq", 0))
        total_ch = len(chapters)
        for idx, ch in enumerate(chapters, 1):
            progress_cb(f"📘 <b>{label}</b>: الفصل {idx} من {total_ch}")
            is_review = ch.get("test_type", "review") == "review"
            self._solve_chapter(ch["id"], is_review, default_lang)
            time.sleep(0.1)


# ════════════════════════════════════════════════════════════════
#  منطق منصة SPX (الثقافة المالية)
# ════════════════════════════════════════════════════════════════
class SPXClient:
    BASE = "https://egy.app.spx-learning-square.com/api/v1"
    ORIGIN = "https://egy.app.spx-learning-square.com"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:159.0) Gecko/20100101 Firefox/159.0",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": self.ORIGIN,
            "Referer": f"{self.ORIGIN}/login",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        })
        self.subjects = []

    def login(self, login_id, password):
        r = self.session.post(
            f"{self.BASE}/auth/login",
            json={"login_id": login_id, "password": password},
            timeout=TIMEOUT,
        )
        body = safe_json(r) or {}
        if r.status_code != 200 or not body.get("success"):
            raise RuntimeError(f"فشل الدخول لمنصة SPX (HTTP {r.status_code})")
        me = safe_json(self.session.get(f"{self.BASE}/auth/me", timeout=TIMEOUT)) or {}
        userinfo = me.get("data") or body.get("data") or {}
        if not userinfo.get("id"):
            raise RuntimeError("ملف الطالب غير متاح في SPX")
        raw = (safe_json(self.session.get(f"{self.BASE}/subjects", timeout=TIMEOUT)) or {}).get("data") or []
        valid = [s for s in raw if s.get("kind") != "game" and (s.get("total_items") or 0) > 0]
        self.subjects = valid or [s for s in raw if s.get("kind") != "game"]
        return userinfo

    def _get_curriculum(self, subject_id):
        data = (safe_json(self.session.get(f"{self.BASE}/subjects/{subject_id}/curriculum", timeout=TIMEOUT)) or {}).get("data")
        return data if isinstance(data, list) else []

    def _solve_chapter(self, subject_id, chapter_id):
        r = self.session.get(f"{self.BASE}/chapters/{chapter_id}/blocks", timeout=TIMEOUT)
        if r.status_code != 200:
            return False
        data = (safe_json(r) or {}).get("data") or {}
        chapter_info = data.get("chapter") or {}
        if chapter_info.get("is_completed"):
            return True

        cleared = set(chapter_info.get("cleared_block_ids") or [])
        q_blocks = [b for b in (data.get("blocks") or []) if b.get("type") == "question" and b.get("id") not in cleared]

        for block in q_blocks:
            for opt in (block.get("options") or []):
                ans_r = self.session.post(
                    f"{self.BASE}/chapters/{chapter_id}/answer",
                    json={"block_id": block["id"], "selected_option_id": opt["id"], "hint_used": 0},
                    timeout=TIMEOUT,
                )
                ans_data = (safe_json(ans_r) or {}).get("data") or {}
                if ans_r.status_code == 200 and ans_data.get("is_correct"):
                    break
                time.sleep(0.03)

        comp_r = self.session.post(f"{self.BASE}/chapters/{chapter_id}/complete", json={}, timeout=TIMEOUT)
        comp_body = safe_json(comp_r) or {}
        if comp_r.status_code == 200 and comp_body.get("success"):
            self.session.post(f"{self.BASE}/subjects/{subject_id}/achievements/unlock", json={}, timeout=TIMEOUT)
            return True
        return False

    def _complete_review(self, review_id):
        self.session.get(f"{self.BASE}/reviews/{review_id}/items", timeout=TIMEOUT)
        r = self.session.post(f"{self.BASE}/reviews/{review_id}/complete", json={}, timeout=TIMEOUT)
        return r.status_code == 200 and bool((safe_json(r) or {}).get("success"))

    def _solve_test(self, test_id):
        known_correct = {}
        tried_wrong = {}
        best_passed = False

        for _ in range(1, 11):
            start_r = self.session.post(f"{self.BASE}/tests/{test_id}/start", json={}, timeout=TIMEOUT)
            if start_r.status_code != 200:
                return best_passed

            data = (safe_json(start_r) or {}).get("data") or {}
            test_questions = data.get("test_questions") or []
            options_dict = data.get("options") or {}
            if not test_questions:
                return False

            chosen_map = {}
            for tq in test_questions:
                tq_id = tq["id"]
                q_id = str(tq["question_id"])
                opts = options_dict.get(q_id) or []
                if not opts:
                    continue
                if q_id in known_correct:
                    selected_id = known_correct[q_id]
                else:
                    bad = tried_wrong.get(q_id, set())
                    selected_id = next((o["id"] for o in opts if o["id"] not in bad), opts[0]["id"])
                chosen_map[tq_id] = (q_id, selected_id)
                self.session.put(
                    f"{self.BASE}/tests/{test_id}/questions/{tq_id}/answer",
                    json={"selected_option_id": selected_id},
                    timeout=TIMEOUT,
                )

            sub_r = self.session.post(f"{self.BASE}/tests/{test_id}/submit", json={}, timeout=TIMEOUT)
            sub_body = safe_json(sub_r) or {}
            if sub_r.status_code != 200 or not sub_body.get("success"):
                return best_passed

            sub_data = sub_body.get("data") or {}
            resp_info = sub_data.get("response") or {}
            score = resp_info.get("total_score", 0) or 0
            if resp_info.get("passed"):
                best_passed = True

            for qr in sub_data.get("question_responses") or []:
                tq_id = qr.get("test_question_id")
                if tq_id not in chosen_map:
                    continue
                q_id, opt_id = chosen_map[tq_id]
                if qr.get("correct_option_id") is not None:
                    known_correct[q_id] = qr["correct_option_id"]
                elif qr.get("is_correct"):
                    known_correct[q_id] = opt_id
                else:
                    tried_wrong.setdefault(q_id, set()).add(opt_id)

            if score >= 100:
                return True
            time.sleep(0.3)

        return best_passed

    def run_all(self, progress_cb):
        for sub in self.subjects:
            sid = sub["id"]
            label = sub.get("name") or "Financial Literacy"
            self.session.headers.update({"Referer": f"{self.ORIGIN}/subjects/{sid}/curriculum"})
            self.session.post(f"{self.BASE}/subjects/{sid}/media-cookie", json={}, timeout=TIMEOUT)

            while True:
                curriculum = self._get_curriculum(sid)
                if not curriculum:
                    break
                all_items = [item for unit in curriculum for item in (unit.get("items") or [])]
                done_count = sum(1 for item in all_items if item.get("is_completed"))
                total = len(all_items)

                next_item = None
                for unit in curriculum:
                    for item in unit.get("items") or []:
                        if item.get("is_unlocked") and not item.get("is_completed"):
                            next_item = item
                            break
                    if next_item:
                        break

                if not next_item:
                    break

                progress_cb(f"💰 <b>{html.escape(label)}</b>: {done_count + 1} من {total}")
                item_id = next_item["id"]
                item_type = next_item.get("item_type", "")

                if item_type == "chapter":
                    ok = self._solve_chapter(sid, item_id)
                elif item_type == "review":
                    ok = self._complete_review(item_id)
                elif item_type == "test":
                    ok = self._solve_test(item_id)
                else:
                    break

                if not ok:
                    break
                time.sleep(0.1)


# ════════════════════════════════════════════════════════════════
#  تشغيل المهمة في الخلفية لكل طالب
# ════════════════════════════════════════════════════════════════
def execute_solver_task(uid: int, choice: str):
    session_data = user_sessions.get(uid)
    if not session_data:
        bot.send_message(uid, "⚠️ انتهت الجلسة، أرسل /solve للبدء من جديد.")
        return

    qureo: QureoClient = session_data["qureo"]
    student_id = session_data["student_id"]
    password = session_data["password"]

    status_msg = bot.send_message(uid, "🚀 <b>بدأ الحل التلقائي...</b> يُرجى الانتظار وعدم إغلاق المحادثة.")
    last_text = ""

    def update_progress(text: str):
        nonlocal last_text
        if text == last_text:
            return
        last_text = text
        try:
            bot.edit_message_text(text, uid, status_msg.message_id)
        except Exception:
            pass

    try:
        if choice in ("1", "4"):
            js_course = qureo.find_course("javascript") or (qureo.courses[0] if not qureo.is_grade_two() and qureo.courses else None)
            if js_course:
                qureo.run_course(js_course, "JavaScript", update_progress)

        if choice in ("2", "4"):
            py_course = qureo.find_course("python")
            if py_course:
                qureo.run_course(py_course, "Python", update_progress)

        if choice in ("3", "4"):
            update_progress("💰 <b>جارٍ تسجيل الدخول إلى الثقافة المالية (SPX)...</b>")
            spx = SPXClient()
            spx.login(student_id, password)
            if spx.subjects:
                spx.run_all(update_progress)

        # نجاح العملية بالكامل -> قفل الحساب تلقائياً
        update_progress("🎉 <b>تم الانتهاء من حل جميع الدروس والاختبارات بنجاح!</b>")

        if uid != ADMIN_ID:
            set_user_status(uid, "locked", increment_used=True)
            bot.send_message(
                uid,
                "🔒 <b>تم قفل البوت لحسابك بعد إتمام العملية بنجاح.</b>\n"
                "لإعادة التفعيل مرة أخرى تواصل مع الأدمن.",
            )
            try:
                bot.send_message(
                    ADMIN_ID,
                    f"✅ <b>أتمّ مستخدم عملية حل كاملة وتم قفله:</b>\n"
                    f"الآيدي: <code>{uid}</code> | كود الطالب: <code>{html.escape(student_id)}</code>",
                )
            except Exception:
                pass
        else:
            bot.send_message(uid, "✅ تمت العملية بنجاح (حساب الأدمن مفتوح دائماً).")

    except Exception as e:
        bot.send_message(
            uid,
            f"❌ <b>حدث خطأ أثناء الحل:</b> <code>{html.escape(str(e))}</code>\n"
            "💡 فرصتك ما زالت مفتوحة، يمكنك المحاولة مجدداً عبر /solve",
        )
    finally:
        user_sessions.pop(uid, None)
        active_tasks.discard(uid)


# ════════════════════════════════════════════════════════════════
#  واجهة المستخدمين في تيليجرام
# ════════════════════════════════════════════════════════════════
@bot.message_handler(commands=["start"])
def cmd_start(message):
    uid = message.from_user.id
    full_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip()
    uname = message.from_user.username
    register_user(uid, full_name, uname)
    status = get_user_status(uid)

    if uid == ADMIN_ID:
        bot.send_message(
            uid,
            "👑 <b>أهلاً بك يا أدمن!</b>\n"
            "• لبدء الحل لحسابك: /solve\n"
            "• لفتح لوحة التحكم وإدارة المستخدمين: /admin",
        )
        return

    if status == "active":
        bot.send_message(
            uid,
            "✅ <b>حسابك مُفعّل لعملية حل واحدة!</b>\n"
            "أرسل أمر /solve الآن لإدخال بيانات الطالب.",
        )
    elif status == "locked":
        bot.send_message(
            uid,
            "🔒 <b>انتهت صلاحية استخدامك للبوت.</b>\n"
            f"أرسل الآيدي الخاص بك للأدمن لإعادة التفعيل:\n<code>{uid}</code>",
        )
    else:
        bot.send_message(
            uid,
            "⏳ <b>تم تسجيل طلبك وهو في انتظار موافقة الأدمن.</b>\n"
            f"الآيدي الخاص بك:\n<code>{uid}</code>\n"
            "سيصلك إشعار هنا فور تفعيل حسابك.",
        )
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ تفعيل لمرة واحدة", callback_data=f"adm_allow_{uid}"),
            InlineKeyboardButton("🔒 رفض / قفل", callback_data=f"adm_lock_{uid}"),
        )
        try:
            bot.send_message(
                ADMIN_ID,
                f"🔔 <b>مستخدم جديد ضغط Start:</b>\n"
                f"الاسم: {html.escape(full_name)}\n"
                f"اليوزر: @{uname or 'لا يوجد'}\n"
                f"الآيدي: <code>{uid}</code>",
                reply_markup=kb,
            )
        except Exception:
            pass


@bot.message_handler(commands=["solve"])
def cmd_solve(message):
    uid = message.from_user.id
    if get_user_status(uid) != "active":
        bot.send_message(uid, "⛔ البوت مغلق لحسابك حالياً. انتظر موافقة الأدمن.")
        return

    if uid in active_tasks:
        bot.send_message(uid, "⏳ لديك عملية حل جارية بالفعل، انتظر انتهاءها.")
        return

    msg = bot.send_message(uid, "🆔 أرسل الآن <b>كود الطالب (Student ID)</b>\n(أو أرسل /cancel للإلغاء):")
    bot.register_next_step_handler(msg, step_student_id)


def step_student_id(message):
    uid = message.from_user.id
    if get_user_status(uid) != "active":
        return
    student_id = (message.text or "").strip()
    if student_id.lower() == "/cancel":
        bot.send_message(uid, "❎ تم إلغاء العملية.")
        return
    if not student_id:
        bot.send_message(uid, "❌ كود غير صالح. أرسل /solve للمحاولة مجدداً.")
        return

    msg = bot.send_message(uid, "🔑 أرسل الآن <b>كلمة المرور (Password)</b>\n(سيتم حذف رسالتك فوراً بعد استلامها):")
    bot.register_next_step_handler(msg, step_password, student_id)


def step_password(message, student_id: str):
    uid = message.from_user.id
    password = (message.text or "").strip()

    try:
        bot.delete_message(uid, message.message_id)
    except Exception:
        pass

    if password.lower() == "/cancel":
        bot.send_message(uid, "❎ تم إلغاء العملية.")
        return
    if not password or get_user_status(uid) != "active":
        return

    wait_msg = bot.send_message(uid, "⏳ <b>جارٍ تسجيل الدخول والتحقق من بيانات الطالب...</b>")

    def verify_login():
        try:
            qureo = QureoClient()
            qureo.login(student_id, password)
            grade_two = qureo.is_grade_two()
            user_sessions[uid] = {
                "qureo": qureo,
                "student_id": student_id,
                "password": password,
            }

            if not grade_two:
                bot.edit_message_text("✅ <b>تم الدخول (الصف الأول - Grade 1)</b>", uid, wait_msg.message_id)
                active_tasks.add(uid)
                execute_solver_task(uid, "1")
            else:
                kb = InlineKeyboardMarkup()
                kb.row(
                    InlineKeyboardButton("🟨 JavaScript", callback_data="sub_1"),
                    InlineKeyboardButton("🐍 Python", callback_data="sub_2"),
                )
                kb.row(
                    InlineKeyboardButton("💰 الثقافة المالية", callback_data="sub_3"),
                    InlineKeyboardButton("🔥 حل الكل (All)", callback_data="sub_4"),
                )
                bot.edit_message_text(
                    "✅ <b>تم تسجيل الدخول بنجاح (الصف الثاني - Grade 2)</b>\n"
                    "اختر المادة التي تريد حلها الآن:",
                    uid,
                    wait_msg.message_id,
                    reply_markup=kb,
                )
        except Exception as e:
            bot.edit_message_text(
                f"❌ <b>فشل تسجيل الدخول:</b> {html.escape(str(e))}\n"
                "تأكد من البيانات وأرسل /solve مجدداً (فرصتك ما زالت متاحة).",
                uid,
                wait_msg.message_id,
            )

    threading.Thread(target=verify_login, daemon=True).start()


@bot.callback_query_handler(func=lambda call: call.data.startswith("sub_"))
def handle_subject_choice(call):
    uid = call.from_user.id
    if get_user_status(uid) != "active":
        bot.answer_callback_query(call.id, "⛔ الحساب غير مفعل.", show_alert=True)
        return
    if uid in active_tasks:
        bot.answer_callback_query(call.id, "⏳ هناك عملية قيد التنفيذ بالفعل.", show_alert=True)
        return
    if uid not in user_sessions:
        bot.answer_callback_query(call.id, "⚠️ انتهت الجلسة، أرسل /solve مجدداً.", show_alert=True)
        return

    choice = call.data.split("_")[1]
    bot.answer_callback_query(call.id, "🚀 جاري البدء...")
    try:
        bot.edit_message_reply_markup(uid, call.message.message_id, reply_markup=None)
    except Exception:
        pass

    active_tasks.add(uid)
    threading.Thread(target=execute_solver_task, args=(uid, choice), daemon=True).start()


# ════════════════════════════════════════════════════════════════
#  لوحة تحكم الأدمن (محمية بـ ADMIN_ID فقط)
# ════════════════════════════════════════════════════════════════
def build_admin_panel():
    users = get_all_users()
    total = len(users)
    active_c = sum(1 for u in users if u[3] == "active")
    pending_c = sum(1 for u in users if u[3] == "pending")
    locked_c = sum(1 for u in users if u[3] == "locked")

    text = (
        "👑 <b>لوحة تحكم الأدمن</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 إجمالي المسجلين: <b>{total}</b>\n"
        f"🟡 قيد الانتظار: <b>{pending_c}</b> | 🟢 مُفعّل: <b>{active_c}</b> | 🔴 مقفل: <b>{locked_c}</b>\n\n"
        "اضغط على أي مستخدم بالأسفل لتفعيل أو قفل صلاحيته:"
    )

    kb = InlineKeyboardMarkup()
    for uid, fname, uname, st, cnt in users[:25]:
        if uid == ADMIN_ID:
            continue
        icon = "🟢" if st == "active" else ("🔴" if st == "locked" else "🟡")
        label = f"{icon} {fname[:14]} ({uid}) | مرات:{cnt}"
        kb.add(InlineKeyboardButton(label, callback_data=f"adm_view_{uid}"))

    kb.add(InlineKeyboardButton("🔄 تحديث القائمة", callback_data="adm_refresh"))
    return text, kb


@bot.message_handler(commands=["admin", "users"])
def cmd_admin(message):
    if message.from_user.id != ADMIN_ID:
        return
    text, kb = build_admin_panel()
    bot.send_message(ADMIN_ID, text, reply_markup=kb)


@bot.message_handler(commands=["allow"])
def cmd_allow(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "الاستخدام: <code>/allow 123456789</code>")
        return
    target_id = int(parts[1])
    set_user_status(target_id, "active")
    bot.reply_to(message, f"✅ تم تفعيل <code>{target_id}</code> لمرة واحدة.")
    try:
        bot.send_message(target_id, "✅ <b>تمت الموافقة على طلبك وتفعيل حسابك!</b>\nأرسل /solve الآن للبدء.")
    except Exception:
        pass


@bot.message_handler(commands=["lock"])
def cmd_lock(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        bot.reply_to(message, "الاستخدام: <code>/lock 123456789</code>")
        return
    target_id = int(parts[1])
    set_user_status(target_id, "locked")
    bot.reply_to(message, f"🔒 تم قفل الحساب <code>{target_id}</code>.")


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_"))
def handle_admin_callbacks(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "⛔ غير مصرح لك.", show_alert=True)
        return

    data = call.data
    if data == "adm_refresh":
        text, kb = build_admin_panel()
        try:
            bot.edit_message_text(text, ADMIN_ID, call.message.message_id, reply_markup=kb)
        except Exception:
            pass
        bot.answer_callback_query(call.id, "✅ تم التحديث")

    elif data.startswith("adm_view_"):
        target_id = int(data.split("_")[2])
        users = {u[0]: u for u in get_all_users()}
        u = users.get(target_id)
        if not u:
            bot.answer_callback_query(call.id, "المستخدم غير موجود")
            return
        _, fname, uname, st, cnt = u
        info = (
            f"👤 <b>إدارة المستخدم:</b>\n"
            f"• الاسم: {html.escape(fname)}\n"
            f"• اليوزر: @{uname or 'لا يوجد'}\n"
            f"• الآيدي: <code>{target_id}</code>\n"
            f"• الحالة الحالية: <b>{st}</b>\n"
            f"• مرات الاستخدام الناجحة: <b>{cnt}</b>"
        )
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ تفعيل لمرة واحدة", callback_data=f"adm_allow_{target_id}"),
            InlineKeyboardButton("🔒 قفل الحساب", callback_data=f"adm_lock_{target_id}"),
        )
        kb.add(InlineKeyboardButton("🔙 رجوع للقائمة", callback_data="adm_refresh"))
        bot.edit_message_text(info, ADMIN_ID, call.message.message_id, reply_markup=kb)
        bot.answer_callback_query(call.id)

    elif data.startswith("adm_allow_"):
        target_id = int(data.split("_")[2])
        set_user_status(target_id, "active")
        bot.answer_callback_query(call.id, f"✅ تم تفعيل {target_id}")
        try:
            bot.send_message(target_id, "✅ <b>تم تفعيل حسابك من قبل الأدمن!</b>\nأرسل /solve الآن لبدء الحل.")
        except Exception:
            pass
        text, kb = build_admin_panel()
        try:
            bot.edit_message_text(text, ADMIN_ID, call.message.message_id, reply_markup=kb)
        except Exception:
            pass

    elif data.startswith("adm_lock_"):
        target_id = int(data.split("_")[2])
        set_user_status(target_id, "locked")
        bot.answer_callback_query(call.id, f"🔒 تم قفل {target_id}")
        text, kb = build_admin_panel()
        try:
            bot.edit_message_text(text, ADMIN_ID, call.message.message_id, reply_markup=kb)
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════
#  نقطة التشغيل الرئيسية
# ════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    init_db()
    telebot.apihelper.CONNECT_TIMEOUT = 30
    telebot.apihelper.READ_TIMEOUT = 60

    print("🤖 بوت Qureo يعمل الآن بنظام الموافقة ولوحة تحكم الأدمن...")
    while True:
        try:
            bot.infinity_polling(timeout=40, long_polling_timeout=30)
        except Exception as e:
            print(f"⚠️ انقطع الاتصال ({e}) — إعادة المحاولة خلال 5 ثوانٍ...")
            time.sleep(5)
