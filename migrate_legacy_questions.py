
import os
import re
import mysql.connector
from dotenv import load_dotenv

load_dotenv()

connection = None
cursor = None

try:
    connection = mysql.connector.connect(
        host="127.0.0.1",
        user="root",
        password=os.getenv("MYSQL_PASSWORD"),
        database="studymate_ai",
        use_pure=True
    )

    cursor = connection.cursor(dictionary=True)

    cursor.execute("""
        SELECT set_id, questions_text
        FROM important_question_sets
        WHERE legacy_question_id IS NOT NULL
        ORDER BY set_id
    """)

    sets = cursor.fetchall()

    if not sets:
        raise Exception("No legacy question sets found.")

    all_questions = []

    for question_set in sets:
        set_id = question_set["set_id"]
        content = question_set["questions_text"] or ""

        short_match = re.search(
            r"Short Answer Questions(.*?)(?=Long Answer Questions)",
            content,
            re.IGNORECASE | re.DOTALL
        )

        long_match = re.search(
            r"Long Answer Questions(.*)",
            content,
            re.IGNORECASE | re.DOTALL
        )

        if not short_match or not long_match:
            raise Exception(
                f"Could not identify question sections in set {set_id}."
            )

        def extract_questions(section):
            pattern = re.compile(r"(?m)^\s*(\d{1,2})\.\s+")
            matches = list(pattern.finditer(section))
            questions = []

            for index, match in enumerate(matches):
                number = int(match.group(1))

                if number != len(questions) + 1:
                    continue

                start = match.end()

                if index + 1 < len(matches):
                    end = matches[index + 1].start()
                else:
                    end = len(section)

                question = section[start:end].strip()
                question = re.sub(r"\s*#+\s*$", "", question).strip()

                if question:
                    questions.append(question)

            return questions

        short_questions = extract_questions(short_match.group(1))
        long_questions = extract_questions(long_match.group(1))

        if len(short_questions) != 10 or len(long_questions) != 10:
            raise Exception(
                f"Set {set_id}: expected 10 short and 10 long questions, "
                f"but found {len(short_questions)} short and "
                f"{len(long_questions)} long."
            )

        cursor.execute("""
            SELECT COUNT(*) AS total
            FROM important_question_items
            WHERE set_id = %s
        """, (set_id,))

        existing_count = cursor.fetchone()["total"]

        if existing_count > 0:
            raise Exception(
                f"Set {set_id} already contains question items. "
                "No records were inserted."
            )

        for number, question in enumerate(short_questions, 1):
            all_questions.append((
                set_id,
                question,
                "Short Answer",
                number
            ))

        for number, question in enumerate(long_questions, 1):
            all_questions.append((
                set_id,
                question,
                "Long Answer",
                number
            ))

    cursor.executemany("""
        INSERT INTO important_question_items (
            set_id,
            question_text,
            question_type,
            question_order
        )
        VALUES (%s, %s, %s, %s)
    """, all_questions)

    connection.commit()

    print("\nMigration completed successfully!")

    for question_set in sets:
        cursor.execute("""
            SELECT
                question_type,
                COUNT(*) AS total
            FROM important_question_items
            WHERE set_id = %s
            GROUP BY question_type
        """, (question_set["set_id"],))

        print(f"\nQuestion Set ID: {question_set['set_id']}")

        for row in cursor.fetchall():
            print(f"{row['question_type']}: {row['total']}")

    print("\nTotal questions inserted:", len(all_questions))

except Exception as e:
    if connection and connection.is_connected():
        connection.rollback()

    print("\nMigration failed:", e)
    print("Database changes have been rolled back.")

finally:
    if cursor:
        cursor.close()

    if connection and connection.is_connected():
        connection.close()
