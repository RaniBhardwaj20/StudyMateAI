
import os
import re
import mysql.connector
from dotenv import load_dotenv

load_dotenv()

# Connect to StudyMate AI database
connection = mysql.connector.connect(
    host="127.0.0.1",
    user="root",
    password=os.getenv("MYSQL_PASSWORD"),
    database="studymate_ai",
    use_pure=True
)

cursor = connection.cursor(dictionary=True)

try:
    cursor.execute("""
        SELECT set_id, set_title, questions_text
        FROM important_question_sets
        WHERE legacy_question_id IS NOT NULL
        ORDER BY set_id
    """)

    sets = cursor.fetchall()

    if not sets:
        print("No old question sets found.")
        raise SystemExit

    for question_set in sets:
        print("\n" + "=" * 70)
        print("SET ID:", question_set["set_id"])
        print("TITLE:", question_set["set_title"])
        print("=" * 70)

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
            print("Could not identify both question sections.")
            continue

        def extract_questions(section):
            pattern = re.compile(
                r"(?m)^\s*(\d{1,2})\.\s+"
            )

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

                if question:
                    questions.append(question)

            return questions

        short_questions = extract_questions(short_match.group(1))
        long_questions = extract_questions(long_match.group(1))

        print("\nSHORT QUESTIONS:", len(short_questions))
        for number, question in enumerate(short_questions, 1):
            print(f"\n{number}. {question}")

        print("\n" + "-" * 70)
        print("LONG QUESTIONS:", len(long_questions))

        for number, question in enumerate(long_questions, 1):
            print(f"\n{number}. {question}")

        print("\n" + "=" * 70)

        if len(short_questions) == 10 and len(long_questions) == 10:
            print("RESULT: Both sections contain 10 questions.")
        else:
            print("RESULT: Question count needs checking.")
            print("Expected 10 short and 10 long questions.")

finally:
    cursor.close()
    connection.close()
