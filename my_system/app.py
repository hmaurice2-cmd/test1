import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
import click
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, session
import pymysql
from pymysql.cursors import DictCursor
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

app = Flask(__name__)
from flask import redirect
from urllib.parse import quote

# WhatsApp redirect route
@app.route('/contact-whatsapp')
def whatsapp():
    phone = "250781212647"
    message = "Hello, I need support!"
    
    whatsapp_url = f"https://wa.me/{phone}?text={quote(message)}"
    
    return redirect(whatsapp_url)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or (
    secrets.token_hex(32) if os.environ.get("FLASK_ENV") != "production" else None
)
if not app.secret_key:
    raise RuntimeError("FLASK_SECRET_KEY must be configured in production")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_ENV") == "production",
)

QUIZ_DURATION_SECONDS = 20 * 60     # baseline 20-minute window
QUESTION_DURATION_SECONDS = 60      # 1 minute per question
SUBMIT_GRACE_SECONDS = 10           # buffer for network/auto-submit delay
RESET_CODE_TTL_MINUTES = 15
FIRST_LOGIN_CODE_TTL_MINUTES = 15
RESEND_EMAILS_URL = "https://api.resend.com/emails"

DB_CONFIG = {
    "host": os.environ.get("MYSQLHOST") or os.environ.get("MYSQL_HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSQLPORT") or os.environ.get("MYSQL_PORT", "3306")),
    "user": os.environ.get("MYSQLUSER") or os.environ.get("MYSQL_USER", "root"),
    "password": os.environ.get("MYSQLPASSWORD") or os.environ.get("MYSQL_PASSWORD", ""),
    "database": os.environ.get("MYSQLDATABASE") or os.environ.get("MYSQL_DB", "quiz_app"),
    "cursorclass": DictCursor,
    "autocommit": False,
}


class VerificationCooldownError(Exception):
    def __init__(self, remaining_seconds: int):
        super().__init__(f"Verification code already sent. Try again in {remaining_seconds}s.")
        self.remaining_seconds = remaining_seconds


def remaining_code_seconds(expires_at) -> int:
    if not expires_at:
        return 0
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)
    delta = (expires_at - datetime.utcnow()).total_seconds()
    return max(0, int(delta))


def format_wait_time(seconds: int) -> str:
    mins, secs = divmod(max(0, int(seconds)), 60)
    return f"{mins}m {secs:02d}s" if mins else f"{secs}s"


def send_email(recipient: str, subject: str, body: str) -> None:
    """Send transactional email via Resend HTTP API (HTTPS / port 443)."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    sender_email = (
        os.environ.get("MAIL_FROM")
        or os.environ.get("MAIL_DEFAULT_SENDER")
        or os.environ.get("MAIL_USERNAME")
        or "noreply@imenyereze.com"
    ).strip()
    sender_name = os.environ.get("MAIL_FROM_NAME", "Imenyereze").strip()

    if not api_key:
        raise RuntimeError("RESEND_API_KEY must be configured")

    from_header = f"{sender_name} <{sender_email}>" if sender_name else sender_email
    payload = {
        "from": from_header,
        "to": [recipient],
        "subject": subject,
        "text": body,
    }
    req = urllib.request.Request(
        RESEND_EMAILS_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Imenyereze-Flask/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status not in (200, 201, 202):
                raise RuntimeError(f"Resend API returned HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Resend API error ({exc.code}): {detail}") from exc


@app.cli.command("send-test-email")
@click.argument("recipient")
def send_test_email_command(recipient):
    """Send a test email: flask --app app send-test-email you@example.com"""
    try:
        send_email(recipient, "Imenyereze email test", "Your Imenyereze Resend configuration works!")
    except Exception as exc:
        raise click.ClickException(f"Email sending failed: {type(exc).__name__}: {exc}") from exc
    click.echo("Test email sent successfully.")


def get_db():
    return pymysql.connect(**DB_CONFIG)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def current_user_id():
    uid = session.get("user_id")
    return int(uid) if uid is not None else None


def issue_verification_code(
    conn,
    user_id: int,
    email: str,
    purpose: str = "first_login",
    force: bool = False,
) -> int:
    """Issue a 6-digit code unless an unexpired one already exists. Returns TTL in seconds."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT reset_token_hash, reset_expires_at FROM users WHERE id = %s",
            (user_id,),
        )
        row = cur.fetchone()

    if not force and row and row.get("reset_token_hash"):
        remaining = remaining_code_seconds(row.get("reset_expires_at"))
        if remaining > 0:
            raise VerificationCooldownError(remaining)

    raw_code = f"{secrets.randbelow(900000) + 100000}"
    ttl_minutes = FIRST_LOGIN_CODE_TTL_MINUTES if purpose == "first_login" else RESET_CODE_TTL_MINUTES
    expires_at = datetime.utcnow() + timedelta(minutes=ttl_minutes)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE users
            SET reset_token_hash = %s, reset_expires_at = %s
            WHERE id = %s
            """,
            (hash_token(raw_code), expires_at, user_id),
        )
    conn.commit()

    subject = (
        "Imenyereze first-login verification code"
        if purpose == "first_login"
        else "Imenyereze password reset code"
    )
    body = (
        f"Your Imenyereze verification code is: {raw_code}\n"
        f"It expires in {ttl_minutes} minutes.\n"
        "If you did not request this, ignore this email."
    )
    send_email(email, subject, body)
    return ttl_minutes * 60


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/api/auth/me")
def auth_me():
    uid = current_user_id()
    if not uid:
        return jsonify({"authenticated": False}), 401

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, full_name, email, phone, email_verified FROM users WHERE id = %s",
                (uid,),
            )
            user = cur.fetchone()
            if not user:
                session.clear()
                return jsonify({"authenticated": False}), 401
        return jsonify({"authenticated": True, "user": user})
    finally:
        conn.close()


@app.post("/api/auth/register")
def register():
    payload = request.get_json(force=True)
    full_name = (payload.get("full_name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    phone = (payload.get("phone") or "").strip()
    password = payload.get("password") or ""

    if not full_name or not email or not phone or len(password) < 6:
        return jsonify({
            "error": "Full name, valid email, phone number, and password (6+ chars) are required."
        }), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE email = %s", (email,))
            if cur.fetchone():
                return jsonify({"error": "An account with this email already exists."}), 409

            pw_hash = generate_password_hash(password)
            cur.execute(
                """
                INSERT INTO users (full_name, email, phone, password_hash, email_verified)
                VALUES (%s, %s, %s, %s, 0)
                """,
                (full_name, email, phone, pw_hash),
            )
            user_id = int(cur.lastrowid)
        conn.commit()

        # Do NOT log the user in yet; send 6-digit 2FA code for first login.
        try:
            ttl_seconds = issue_verification_code(conn, user_id, email, purpose="first_login", force=True)
        except Exception:
            app.logger.exception("Unable to send first-login verification email for %s", email)
            return jsonify({
                "requires_verification": True,
                "email": email,
                "warning": "Account created, but verification email could not be sent. Use resend code on login.",
            }), 201

        session.clear()
        return jsonify({
            "requires_verification": True,
            "email": email,
            "retry_after_seconds": ttl_seconds,
            "message": "Account created. Check your email for the 6-digit verification code to complete your first login.",
        }), 201
    except Exception:
        conn.rollback()
        app.logger.exception("Registration failed for email=%s", email)
        raise
    finally:
        conn.close()


@app.post("/api/auth/login")
def login():
    payload = request.get_json(force=True)
    identifier = (payload.get("email") or payload.get("username") or "").strip().lower()
    password = payload.get("password") or ""
    code = (payload.get("code") or payload.get("otp") or "").strip()

    if not identifier or not password:
        return jsonify({"error": "Email/username and password are required."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, full_name, email, phone, password_hash,
                       email_verified, reset_token_hash, reset_expires_at
                FROM users
                WHERE email = %s
                """,
                (identifier,),
            )
            user = cur.fetchone()

        if not user or not check_password_hash(user["password_hash"], password):
            return jsonify({"error": "Invalid credentials."}), 401

        if not int(user.get("email_verified") or 0):
            if not code:
                try:
                    ttl_seconds = issue_verification_code(
                        conn, int(user["id"]), user["email"], purpose="first_login"
                    )
                    return jsonify({
                        "error": "First login requires the 6-digit verification code sent to your email.",
                        "requires_2fa": True,
                        "email": user["email"],
                        "retry_after_seconds": ttl_seconds,
                    }), 403
                except VerificationCooldownError as exc:
                    wait_text = format_wait_time(exc.remaining_seconds)
                    return jsonify({
                        "error": f"First login requires verification. A code was already sent—wait {wait_text} before requesting a new one.",
                        "requires_2fa": True,
                        "email": user["email"],
                        "retry_after_seconds": exc.remaining_seconds,
                    }), 403
                except Exception:
                    app.logger.exception("Unable to send first-login code for %s", user["email"])
                    return jsonify({
                        "error": "First login requires email verification, and sending the code failed.",
                        "requires_2fa": True,
                    }), 503

            if (
                not user["reset_token_hash"]
                or not user["reset_expires_at"]
                or datetime.utcnow() > user["reset_expires_at"]
                or hash_token(code) != user["reset_token_hash"]
            ):
                return jsonify({
                    "error": "Invalid or expired verification code.",
                    "requires_2fa": True,
                    "retry_after_seconds": remaining_code_seconds(user.get("reset_expires_at")),
                }), 401

            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET email_verified = 1, reset_token_hash = NULL, reset_expires_at = NULL
                    WHERE id = %s
                    """,
                    (user["id"],),
                )
            conn.commit()

        session["user_id"] = int(user["id"])
        return jsonify({
            "user": {
                "id": int(user["id"]),
                "full_name": user["full_name"],
                "email": user["email"],
                "phone": user["phone"],
                "email_verified": 1,
            }
        })
    finally:
        conn.close()


@app.post("/api/auth/resend-verification")
def resend_verification():
    payload = request.get_json(force=True)
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, email, email_verified FROM users WHERE email = %s", (email,))
            user = cur.fetchone()
        if not user or int(user.get("email_verified") or 0):
            return jsonify({"message": "If the account needs verification, a code has been sent."})

        try:
            ttl_seconds = issue_verification_code(conn, int(user["id"]), user["email"], purpose="first_login")
        except VerificationCooldownError as exc:
            wait_text = format_wait_time(exc.remaining_seconds)
            return jsonify({
                "error": f"A verification code was already sent. Please wait {wait_text} before resending.",
                "retry_after_seconds": exc.remaining_seconds,
            }), 429
        except Exception:
            app.logger.exception("Resend verification email failed for %s", email)
            return jsonify({"error": "Unable to send verification email."}), 503
        return jsonify({
            "message": "Verification code sent to your email.",
            "retry_after_seconds": ttl_seconds,
        })
    finally:
        conn.close()


@app.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.post("/api/auth/forgot-password")
def forgot_password():
    payload = request.get_json(force=True)
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE email = %s", (email,))
            user = cur.fetchone()
            if not user:
                return jsonify({"message": "If the email exists, a reset code will be emailed."})

        try:
            ttl_seconds = issue_verification_code(conn, int(user["id"]), email, purpose="reset")
        except VerificationCooldownError as exc:
            wait_text = format_wait_time(exc.remaining_seconds)
            return jsonify({
                "error": f"A reset code was already sent. Please wait {wait_text} before requesting another.",
                "retry_after_seconds": exc.remaining_seconds,
            }), 429
        except Exception:
            app.logger.exception("Unable to deliver password reset email")
            return jsonify({"error": "Unable to send reset email. Try again later."}), 503
        return jsonify({
            "message": "If the email exists, a reset code will be emailed.",
            "retry_after_seconds": ttl_seconds,
        })
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.post("/api/auth/reset-password")
def reset_password():
    payload = request.get_json(force=True)
    email = (payload.get("email") or "").strip().lower()
    code = (payload.get("code") or "").strip()
    new_password = payload.get("new_password") or ""

    if not email or not code or len(new_password) < 6:
        return jsonify({"error": "Email, reset code, and new password (6+ chars) are required."}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, reset_token_hash, reset_expires_at
                FROM users
                WHERE email = %s
                """,
                (email,),
            )
            user = cur.fetchone()
            if not user or not user["reset_token_hash"] or not user["reset_expires_at"]:
                return jsonify({"error": "Invalid or expired reset code."}), 400

            if datetime.utcnow() > user["reset_expires_at"]:
                return jsonify({"error": "Reset code has expired."}), 400

            if hash_token(code) != user["reset_token_hash"]:
                return jsonify({"error": "Invalid reset code."}), 400

            cur.execute(
                """
                UPDATE users
                SET password_hash = %s, reset_token_hash = NULL, reset_expires_at = NULL
                WHERE id = %s
                """,
                (generate_password_hash(new_password), user["id"]),
            )
        conn.commit()
        return jsonify({"message": "Password updated. You can now log in."})
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.get("/api/quizzes/<int:quiz_id>")
def get_quiz(quiz_id: int):
    uid = current_user_id()
    if not uid:
        return jsonify({"error": "Please log in first."}), 401

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, title, pass_percentage FROM quizzes WHERE id = %s",
                (quiz_id,),
            )
            quiz = cur.fetchone()
            if not quiz:
                return jsonify({"error": "Quiz not found"}), 404

            cur.execute(
                """
                SELECT id, prompt, image_path, marks
                FROM questions
                WHERE quiz_id = %s
                ORDER BY RAND()
                LIMIT 20
                """,
                (quiz_id,),
            )
            questions = cur.fetchall()

            question_list = []
            for q in questions:
                cur.execute(
                    "SELECT id, label FROM choices WHERE question_id = %s ORDER BY id ASC",
                    (q["id"],),
                )
                question_list.append({
                    "id": q["id"],
                    "prompt": q["prompt"],
                    "image_path": q["image_path"],
                    "marks": q["marks"],
                    "choices": cur.fetchall(),
                })

        question_ids = [int(q["id"]) for q in questions]
        attempt_started_at = int(time.time())
        allowed_seconds = max(
            QUIZ_DURATION_SECONDS,
            len(question_ids) * QUESTION_DURATION_SECONDS,
        )
        attempt_expires_at = attempt_started_at + allowed_seconds

        session[f"quiz_attempt_{quiz_id}"] = {
            "started_at": attempt_started_at,
            "expires_at": attempt_expires_at,
            "question_ids": question_ids,
        }

        return jsonify({
            "id": quiz["id"],
            "title": quiz["title"],
            "pass_percentage": quiz["pass_percentage"],
            "question_duration_seconds": QUESTION_DURATION_SECONDS,
            "duration_seconds": allowed_seconds,
            "expires_at": attempt_expires_at,
            "questions": question_list,
        })
    finally:
        conn.close()


@app.post("/api/quizzes/<int:quiz_id>/check")
def check_answer(quiz_id: int):
    if not current_user_id():
        return jsonify({"error": "Please log in first."}), 401

    payload = request.get_json(force=True)
    question_id = payload.get("question_id")
    choice_id = payload.get("choice_id")

    if not question_id or not choice_id:
        return jsonify({"error": "question_id and choice_id are required"}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.id, c.is_correct
                FROM choices c
                JOIN questions q ON q.id = c.question_id
                WHERE q.quiz_id = %s AND c.question_id = %s AND c.id = %s
                """,
                (quiz_id, question_id, choice_id),
            )
            picked = cur.fetchone()
            if not picked:
                return jsonify({"error": "Invalid question or choice"}), 404

            cur.execute(
                """
                SELECT id
                FROM choices
                WHERE question_id = %s AND is_correct = 1
                LIMIT 1
                """,
                (question_id,),
            )
            correct = cur.fetchone()

        return jsonify({
            "question_id": int(question_id),
            "selected_choice_id": int(choice_id),
            "correct_choice_id": int(correct["id"]) if correct else None,
            "is_correct": bool(picked["is_correct"]),
        })
    finally:
        conn.close()


@app.post("/api/quizzes/<int:quiz_id>/submit")
def submit_quiz(quiz_id: int):
    user_id = current_user_id()
    if not user_id:
        return jsonify({"error": "Please log in first."}), 401

    payload = request.get_json(force=True)
    submitted_answers = payload.get("answers", {})
    auto_submitted = bool(payload.get("auto_submitted", False))

    if not isinstance(submitted_answers, dict):
        return jsonify({"error": "answers are required"}), 400

    attempt_meta = session.get(f"quiz_attempt_{quiz_id}")
    now = int(time.time())

    if not attempt_meta:
        return jsonify({"error": "No active quiz attempt found. Reload the quiz."}), 400

    session_q_ids = [
        int(x) for x in attempt_meta.get("question_ids", []) if str(x).isdigit()
    ]
    payload_q_ids = [
        int(x) for x in payload.get("question_ids", []) if str(x).isdigit()
    ]
    submitted_ids = [
        int(k) for k in submitted_answers.keys() if str(k).isdigit()
    ]

    target_q_ids = session_q_ids or payload_q_ids or submitted_ids
    if not target_q_ids:
        return jsonify({"error": "No questions found for this attempt"}), 400

    if not submitted_ids and not auto_submitted:
        return jsonify({"error": "No valid answers submitted"}), 400

    allowed_seconds = max(
        QUIZ_DURATION_SECONDS,
        len(target_q_ids) * QUESTION_DURATION_SECONDS,
    )
    max_deadline = int(attempt_meta["started_at"]) + allowed_seconds + SUBMIT_GRACE_SECONDS

    if now > max_deadline:
        session.pop(f"quiz_attempt_{quiz_id}", None)
        return jsonify({"error": "Time expired. Attempt was not accepted."}), 400

    elapsed_seconds = min(
        allowed_seconds,
        max(0, now - int(attempt_meta["started_at"])),
    )

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, pass_percentage FROM quizzes WHERE id = %s",
                (quiz_id,),
            )
            quiz = cur.fetchone()
            if not quiz:
                return jsonify({"error": "Quiz not found"}), 404

            placeholders = ",".join(["%s"] * len(target_q_ids))
            cur.execute(
                f"""
                SELECT id, prompt, image_path, marks
                FROM questions
                WHERE quiz_id = %s AND id IN ({placeholders})
                """,
                [quiz_id, *target_q_ids],
            )
            questions = cur.fetchall()
            if not questions:
                return jsonify({"error": "No matching questions found"}), 400

            order_map = {q_id: idx for idx, q_id in enumerate(target_q_ids)}
            questions.sort(key=lambda row: order_map.get(int(row["id"]), 999999))

            total_possible = 0.0
            total_obtained = 0.0
            graded_rows = []
            review_items = []

            for q in questions:
                q_id = int(q["id"])
                q_marks = float(q["marks"])
                total_possible += q_marks

                raw_choice = submitted_answers.get(str(q_id))
                chosen_id = (
                    int(raw_choice)
                    if raw_choice is not None and str(raw_choice).isdigit()
                    else None
                )
                awarded = 0.0
                selected_label = None

                if chosen_id is not None:
                    cur.execute(
                        "SELECT label, is_correct FROM choices WHERE id = %s AND question_id = %s",
                        (chosen_id, q_id),
                    )
                    choice = cur.fetchone()
                    if choice:
                        selected_label = choice["label"]
                        if choice["is_correct"]:
                            awarded = q_marks

                cur.execute(
                    """
                    SELECT id, label
                    FROM choices
                    WHERE question_id = %s AND is_correct = 1
                    LIMIT 1
                    """,
                    (q_id,),
                )
                correct_choice = cur.fetchone()

                total_obtained += awarded
                graded_rows.append((q_id, chosen_id, awarded))
                review_items.append({
                    "question_id": q_id,
                    "prompt": q["prompt"],
                    "image_path": q["image_path"],
                    "marks": q_marks,
                    "marks_awarded": awarded,
                    "selected_choice_id": chosen_id,
                    "selected_label": selected_label,
                    "correct_choice_id": int(correct_choice["id"]) if correct_choice else None,
                    "correct_label": correct_choice["label"] if correct_choice else None,
                    "status": (
                        "unanswered"
                        if chosen_id is None
                        else ("correct" if awarded > 0 else "wrong")
                    ),
                })

            percentage = (total_obtained / total_possible) * 100.0 if total_possible else 0.0
            average_mark = total_obtained / len(questions)
            passed = 1 if percentage >= float(quiz["pass_percentage"]) else 0

            cur.execute(
                """
                INSERT INTO attempts (
                    user_id, quiz_id, total_obtained, total_possible,
                    percentage, average_mark, passed
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    user_id,
                    quiz_id,
                    total_obtained,
                    total_possible,
                    round(percentage, 2),
                    round(average_mark, 2),
                    passed,
                ),
            )
            attempt_id = cur.lastrowid

            for q_id, chosen_id, awarded in graded_rows:
                cur.execute(
                    """
                    INSERT INTO attempt_answers (attempt_id, question_id, choice_id, marks_awarded)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (attempt_id, q_id, chosen_id, awarded),
                )

            cur.execute(
                """
                SELECT ROUND(AVG(percentage), 2) AS avg_pct, COUNT(*) AS attempts_count
                FROM attempts
                WHERE user_id = %s
                """,
                (user_id,),
            )
            user_avg = cur.fetchone()

        conn.commit()
        session.pop(f"quiz_attempt_{quiz_id}", None)

        return jsonify({
            "attempt_id": attempt_id,
            "auto_submitted": auto_submitted,
            "time_taken_seconds": elapsed_seconds,
            "total_questions": len(questions),
            "answered_questions": len(submitted_ids),
            "total_obtained": total_obtained,
            "total_possible": total_possible,
            "average_mark_per_question": round(average_mark, 2),
            "percentage": round(percentage, 2),
            "pass_threshold": quiz["pass_percentage"],
            "status": "PASSED" if passed else "FAILED",
            "user_overall_average_percentage": user_avg["avg_pct"],
            "attempts_count": user_avg["attempts_count"],
            "review": review_items,
        })
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
