import sqlite3

DB_PATH = "quiz.db"

schema_and_seed = """
DROP TABLE IF EXISTS attempt_answers;
DROP TABLE IF EXISTS attempts;
DROP TABLE IF EXISTS choices;
DROP TABLE IF EXISTS questions;
DROP TABLE IF EXISTS quizzes;
DROP TABLE IF EXISTS users;

CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT UNIQUE NOT NULL
);

CREATE TABLE quizzes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    pass_percentage REAL NOT NULL DEFAULT 50.0
);

CREATE TABLE questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL,
    marks REAL NOT NULL DEFAULT 1.0
);

CREATE TABLE choices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    is_correct BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
    total_obtained REAL NOT NULL,
    total_possible REAL NOT NULL,
    percentage REAL NOT NULL,
    average_mark REAL NOT NULL,
    passed BOOLEAN NOT NULL,
    submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE attempt_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id INTEGER NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    choice_id INTEGER REFERENCES choices(id),
    marks_awarded REAL NOT NULL DEFAULT 0.0
);

-- Seed Sample Data
INSERT INTO users (name, email) VALUES ('Alex Student', 'alex@example.com');

INSERT INTO quizzes (title, pass_percentage) VALUES ('Imenyereze Gukorera Uruhusa rw'agateganyo', 60.0);

INSERT INTO questions (quiz_id, prompt, marks) VALUES
(1, 'What does HTML stand for?', 2.0),
(1, 'Which HTTP status code means Not Found?', 2.0),
(1, 'Which SQL keyword is used to retrieve data?', 2.0);

-- Choices for Question 1
INSERT INTO choices (question_id, label, is_correct) VALUES
(1, 'Hyper Text Markup Language', 1),
(1, 'High Transfer Machine Language', 0),
(1, 'Hyperlink Text Management Logic', 0);

-- Choices for Question 2
INSERT INTO choices (question_id, label, is_correct) VALUES
(2, '200', 0),
(2, '404', 1),
(2, '500', 0);

-- Choices for Question 3
INSERT INTO choices (question_id, label, is_correct) VALUES
(3, 'INSERT', 0),
(3, 'UPDATE', 0),
(3, 'SELECT', 1);
"""

if __name__ == "__main__":
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(schema_and_seed)
    conn.commit()
    conn.close()
    print("Database initialized and seeded successfully as quiz.db!")