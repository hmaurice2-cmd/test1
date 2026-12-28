import os
import time
import pymysql
from flask import Flask, jsonify, render_template, request, session
from pymysql.cursors import DictCursor

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "change-me-in-production")

QUIZ_DURATION_SECONDS = 20 * 60  # 20 minutes
SUBMIT_GRACE_SECONDS = 5         # small buffer for network/auto-submit delay

DB_CONFIG = {
    "host": os.environ.get("MYSQLHOST") or os.environ.get("MYSQL_HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSQLPORT") or os.environ.get("MYSQL_PORT", "3306")),
    "user": os.environ.get("MYSQLUSER") or os.environ.get("MYSQL_USER", "root"),
    "password": os.environ.get("MYSQLPASSWORD") or os.environ.get("MYSQL_PASSWORD", "8GfZ8xh29bUdsA_"),
    "database": os.environ.get("MYSQLDATABASE") or os.environ.get("MYSQL_DB", "quiz_app"),
    "cursorclass": DictCursor,
    "autocommit": False,
}


def get_db():
    return pymysql.connect(**DB_CONFIG)


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/api/quizzes/<int:quiz_id>")
def get_quiz(quiz_id: int):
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

            # Serve 20 random questions per attempt, including image_path if present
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

        attempt_started_at = int(time.time())
        attempt_expires_at = attempt_started_at + QUIZ_DURATION_SECONDS
        session[f"quiz_attempt_{quiz_id}"] = {
            "started_at": attempt_started_at,
            "expires_at": attempt_expires_at,
        }

        return jsonify({
            "id": quiz["id"],
            "title": quiz["title"],
            "pass_percentage": quiz["pass_percentage"],
            "duration_seconds": QUIZ_DURATION_SECONDS,
            "expires_at": attempt_expires_at,
            "questions": question_list,
        })
    finally:
        conn.close()


@app.post("/api/quizzes/<int:quiz_id>/check")
def check_answer(quiz_id: int):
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
    payload = request.get_json(force=True)
    user_id = payload.get("user_id")
    submitted_answers = payload.get("answers", {})
    auto_submitted = bool(payload.get("auto_submitted", False))

    if not user_id or not isinstance(submitted_answers, dict):
        return jsonify({"error": "user_id and answers are required"}), 400

    attempt_meta = session.get(f"quiz_attempt_{quiz_id}")
    now = int(time.time())

    if not attempt_meta:
        return jsonify({"error": "No active quiz attempt found. Reload the quiz."}), 400

    if now > attempt_meta["expires_at"] + SUBMIT_GRACE_SECONDS:
        session.pop(f"quiz_attempt_{quiz_id}", None)
        return jsonify({"error": "Time expired (20 minutes). Attempt was not accepted."}), 400

    submitted_ids = [
        int(k) for k in submitted_answers.keys() if str(k).isdigit()
    ]
    if not submitted_ids:
        return jsonify({"error": "No valid answers submitted"}), 400

    elapsed_seconds = min(
        QUIZ_DURATION_SECONDS,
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

            # Grade only the questions actually submitted/attempted
            placeholders = ",".join(["%s"] * len(submitted_ids))
            cur.execute(
                f"""
                SELECT id, marks
                FROM questions
                WHERE quiz_id = %s AND id IN ({placeholders})
                """,
                [quiz_id, *submitted_ids],
            )
            questions = cur.fetchall()
            if not questions:
                return jsonify({"error": "No matching questions found"}), 400

            total_possible = 0.0
            total_obtained = 0.0
            graded_rows = []

            for q in questions:
                q_id = q["id"]
                q_marks = float(q["marks"])
                total_possible += q_marks

                chosen_id = submitted_answers.get(str(q_id))
                awarded = 0.0
                if chosen_id is not None:
                    cur.execute(
                        "SELECT is_correct FROM choices WHERE id = %s AND question_id = %s",
                        (chosen_id, q_id),
                    )
                    choice = cur.fetchone()
                    if choice and choice["is_correct"]:
                        awarded = q_marks

                total_obtained += awarded
                graded_rows.append((q_id, chosen_id, awarded))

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
            "total_obtained": total_obtained,
            "total_possible": total_possible,
            "average_mark_per_question": round(average_mark, 2),
            "percentage": round(percentage, 2),
            "pass_threshold": quiz["pass_percentage"],
            "status": "PASSED" if passed else "FAILED",
            "user_overall_average_percentage": user_avg["avg_pct"],
            "attempts_count": user_avg["attempts_count"],
        })
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    app.run(debug=True)