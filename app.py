from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
import os
from dotenv import load_dotenv
import uuid
import time
import smtplib
from email.message import EmailMessage
from pypdf import PdfReader
from google import genai
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import json
import mysql.connector
import hashlib
import secrets
from datetime import datetime, timedelta


# ============================================================
# FLASK SETUP
# ============================================================

load_dotenv()

# ============================================================
# EMAIL CONFIGURATION
# ============================================================

MAIL_USERNAME = os.getenv("MAIL_USERNAME")
MAIL_PASSWORD = os.getenv("MAIL_PASSWORD")
MAIL_DEFAULT_SENDER = os.getenv("MAIL_DEFAULT_SENDER")

app = Flask(__name__)

app.secret_key = os.getenv(
    "FLASK_SECRET_KEY",
    "dev-secret-key-change-later"
)


# ============================================================
# SEND PASSWORD RESET EMAIL
# ============================================================

def send_reset_email(recipient, reset_link):

    message = EmailMessage()

    message["Subject"] = "StudyMate AI - Password Reset"
    message["From"] = MAIL_DEFAULT_SENDER
    message["To"] = recipient

    message.set_content(f"""
Hello,

We received a request to reset your StudyMate AI password.

Click the link below to reset your password:

{reset_link}

If you did not request this, you can ignore this email.

Regards,
StudyMate AI
""")

    try:

        with smtplib.SMTP("smtp.gmail.com", 587) as server:

            server.starttls()

            server.login(
                MAIL_USERNAME,
                MAIL_PASSWORD
            )

            server.send_message(message)

        print("Password reset email sent successfully.")

        return True

    except Exception as e:

        print("Email sending error:", e)

        return False


# ============================================================
# MYSQL DATABASE SETUP
# ============================================================

# IMPORTANT:
# Your MySQL password is NOT stored in this file.
# It will be provided through the MYSQL_PASSWORD
# environment variable.

DB_CONFIG = {
    "host": "127.0.0.1",
    "user": "root",
    "password": os.getenv("MYSQL_PASSWORD"),
    "database": "studymate_ai",
    "use_pure": True
}


def get_db_connection():
    """
    Creates and returns a connection to the StudyMate AI
    MySQL database.
    """

    if not DB_CONFIG["password"]:
        print("MySQL password is not configured.")
        return None

    try:

        connection = mysql.connector.connect(
            host=DB_CONFIG["host"],
            user=DB_CONFIG["user"],
            password=DB_CONFIG["password"],
            database=DB_CONFIG["database"],
            use_pure=True
        )

        return connection

    except Exception as e:

        print("MySQL connection error:", e)

        return None


# ============================================================
# GET ACTIVE STUDY MATERIAL
# ============================================================

def get_active_material():

    if "user_id" not in session:
        return None

    material_id = session.get("active_material_id")

    if not material_id:
        return None

    connection = get_db_connection()

    if connection is None:
        return None

    try:

        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                material_id,
                filename,
                original_filename
            FROM study_materials
            WHERE material_id = %s
            AND user_id = %s
            """,
            (material_id, session["user_id"])
        )

        material = cursor.fetchone()

        cursor.close()
        connection.close()

        return material

    except Exception as e:

        print("Active material error:", e)

        connection.close()

        return None


# ============================================================
# UPLOAD FOLDER
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

UPLOAD_FOLDER = os.path.join(BASE_DIR, "uploads")

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER


# ============================================================
# GEMINI SETUP
# ============================================================

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)
else:
    client = None

GEMINI_MODEL = "gemini-3.1-flash-lite"

# ============================================================
# CURRENT STUDY SESSION
# ============================================================

current_pdf = None

# ------------------------------------------------------------
# IMPORTANT:
#
# The uploaded PDF is extracted only ONCE after the first
# feature button is clicked.
#
# Summary, Questions, Quiz and AI Tutor can reuse
# the same extracted text.
# ------------------------------------------------------------

current_pdf_text = None

# Store extracted PDF text separately for each user and material
pdf_text_cache = {}

# Store extracted PDF pages separately for each user and material
pdf_pages_cache = {}

current_summary = None
current_questions = None

# Store AI-generated content separately for each user and PDF
summary_cache = {}
questions_cache = {}

# ============================================================
# AI TUTOR CHAT HISTORY
# ============================================================

current_chat_history = []

quiz_cache = {}

# ============================================================
# PDF READING
# ============================================================

def read_pdf(file_path):
    """
    Reads all pages of a PDF and returns the extracted text.
    """

    reader = PdfReader(file_path)

    text_parts = []

    for page in reader.pages:

        page_text = page.extract_text()

        if page_text:
            text_parts.append(page_text)

    return "\n".join(text_parts)


# ============================================================
# READ PDF PAGE BY PAGE
# ============================================================

def read_pdf_pages(file_path):
    """
    Reads a PDF and returns its text page by page.
    """

    reader = PdfReader(file_path)

    pages = []

    for page_number, page in enumerate(reader.pages, start=1):

        page_text = page.extract_text()

        page_text = clean_text(page_text)

        if page_text:

            pages.append({
                "page_number": page_number,
                "text": page_text
            })

    return pages



# ============================================================
# FIND RELEVANT PDF PAGES
# ============================================================

def find_relevant_pages(question, pages, max_pages=6):

    import re

    question_words = re.findall(
        r"\b[a-zA-Z]{3,}\b",
        question.lower()
    )

    stop_words = {
        "what", "when", "where", "which", "who",
        "why", "how", "does", "did", "the", "and",
        "for", "from", "with", "that", "this",
        "are", "was", "were", "can", "could",
        "would", "should", "explain", "define",
        "describe", "difference", "between",
        "tell", "about", "give", "write"
    }

    # Remove common words and duplicate keywords
    keywords = list(dict.fromkeys(
        word for word in question_words
        if word not in stop_words
    ))

    # Do not select random pages if no useful keywords exist
    if not keywords:
        return []

    scored_pages = []

    for page in pages:

        page_text = page.get("text", "").lower()

        # Count how many different keywords match
        matched_keywords = 0
        total_score = 0

        for keyword in keywords:

            matches = len(re.findall(
                r"\b" + re.escape(keyword) + r"\b",
                page_text
            ))

            if matches > 0:
                matched_keywords += 1

                # Limit the score from repeated words
                total_score += min(matches, 3)

        # Require stronger matching for longer questions
        minimum_matches = max(
            1,
            (len(keywords) + 3) // 4
        )

        if matched_keywords >= minimum_matches:

            scored_pages.append((
                matched_keywords,
                total_score,
                page
            ))

    # Sort pages by matching keywords and their frequency
    scored_pages.sort(
        key=lambda item: (item[0], item[1]),
        reverse=True
    )

    return [
        page
        for matched, score, page in scored_pages[:max_pages]
    ]


# ============================================================
# CLEAN PDF TEXT
# ============================================================

def clean_text(text):
    """
    Cleans unnecessary spaces and blank lines
    from extracted PDF text.
    """

    if not text:
        return ""

    lines = []

    for line in text.splitlines():

        line = line.strip()

        if line:
            lines.append(line)

    return "\n".join(lines)



# ============================================================
# GET CURRENT PDF TEXT
# ============================================================

def get_current_pdf_text():

    # Get the PDF selected by the logged-in user
    material = get_active_material()

    if not material:
        return None

    # Create a unique cache key for this user and PDF
    cache_key = (
        session["user_id"],
        material["material_id"]
    )

    # Reuse extracted text if already available
    if cache_key in pdf_text_cache:
        return pdf_text_cache[cache_key]

    # Get the stored PDF file path
    file_path = os.path.join(
        app.config["UPLOAD_FOLDER"],
        material["filename"]
    )

    if not os.path.exists(file_path):
        return None

    try:

        # Extract PDF pages only once
        pages = read_pdf_pages(file_path)

        if not pages:
            return None

        # Store individual pages in cache
        pdf_pages_cache[cache_key] = pages

        # Combine all page text into one complete string
        full_text = "\n".join(
            page["text"] for page in pages
        )

        if not full_text.strip():
            pdf_pages_cache.pop(cache_key, None)
            return None

        # Store complete extracted text in cache
        pdf_text_cache[cache_key] = full_text

        return full_text

    except Exception as e:

        print("PDF reading error:", e)

        pdf_pages_cache.pop(cache_key, None)

        return None


def ask_gemini(prompt):
    """
    Sends a prompt to Gemini and returns response text.
    Retries temporary server errors and logs actual API errors.
    """

    if not client:
        return None, (
            "Gemini API is not configured. "
            "Please check your API key."
        )

    for attempt in range(3):

        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt
            )

            if not response or not response.text:
                print("Gemini returned an empty response.")
                return None, "Gemini returned an empty response."

            return response.text.strip(), None

        except Exception as e:

            error_message = str(e)

            # Extract the actual HTTP status code when available.
            error_code = getattr(e, "code", None)
            error_status = str(getattr(e, "status", "")).upper()

            try:
                status_code = int(error_code)
            except (TypeError, ValueError):
                status_code = None

            print(
                f"Gemini API error | "
                f"Type: {type(e).__name__} | "
                f"Code: {error_code} | "
                f"Status: {error_status} | "
                f"Details: {error_message}"
            )

            # Authentication errors
            if status_code in (401, 403):
                return None, (
                    "Gemini API authorization failed. "
                    "Please check your API key."
                )

            # Quota and rate-limit errors
            if (
                status_code == 429
                or "RESOURCE_EXHAUSTED" in error_message.upper()
            ):
                return None, (
                    "Gemini API request limit reached. "
                    "Please wait before trying again."
                )

            # Temporary server errors
            temporary_codes = (500, 502, 503, 504)

            if (
                status_code in temporary_codes
                or any(
                    code in error_status
                    for code in ("INTERNAL", "UNAVAILABLE")
                )
            ):

                print(
                    f"Gemini temporary server error. "
                    f"Attempt {attempt + 1}/3."
                )

                if attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue

                return None, (
                    "Gemini is temporarily unavailable. "
                    "Please try again after some time."
                )

            # Other errors
            return None, (
                "Unable to generate the AI response right now. "
                "Please try again."
            )

    return None, "Unable to generate the AI response."

# ============================================================
# HOME
# ============================================================

@app.route("/")
def home():

    return render_template("index.html")


# ============================================================
# ACCOUNT CHOICE
# ============================================================

@app.route("/account-choice")
def account_choice():

    return render_template("account_choice.html")


# ============================================================
# FORGOT PASSWORD
# ============================================================

@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":

        email = request.form.get("email", "").strip()

        if not email:
            flash("Please enter your email address.")
            return redirect(url_for("forgot_password"))

        connection = get_db_connection()

        if connection is None:
            flash("Unable to process your request right now.")
            return redirect(url_for("forgot_password"))

        try:

            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                "SELECT user_id FROM users WHERE email = %s",
                (email,)
            )

            user = cursor.fetchone()

            if user:

                # Generate a secure reset token
                token = secrets.token_urlsafe(32)

                # Store only the token hash
                token_hash = hashlib.sha256(
                    token.encode()
                ).hexdigest()

                expires_at = datetime.now() + timedelta(minutes=30)

                cursor.execute(
                    """
                    INSERT INTO password_reset_tokens
                    (user_id, token_hash, expires_at)
                    VALUES (%s, %s, %s)
                    """,
                    (
                        user["user_id"],
                        token_hash,
                        expires_at
                    )
                )

                connection.commit()

                reset_link = url_for(
                    "reset_password",
                    token=token,
                    _external=True
                )

                email_sent = send_reset_email(
                    email,
                    reset_link
                )

                # Remove the unused token if email sending fails
                if not email_sent:

                    cursor.execute(
                        """
                        DELETE FROM password_reset_tokens
                        WHERE token_hash = %s
                        """,
                        (token_hash,)
                    )

                    connection.commit()

            cursor.close()
            connection.close()

            flash(
                "If an account exists with that email, "
                "a password reset link will be sent.",
                "info"
            )

            return redirect(url_for("forgot_password"))

        except Exception as e:

            print("Forgot password error:", e)

            if connection:
                connection.close()

            flash("Unable to process your request right now.")

            return redirect(url_for("forgot_password"))

    return render_template("forgot_password.html")



# ============================================================
# RESET PASSWORD
# ============================================================

@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):

    if request.method == "POST":

        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not password or not confirm_password:
            flash("Please fill in both password fields.")
            return redirect(url_for("reset_password", token=token))

        if password != confirm_password:
            flash("Passwords do not match.")
            return redirect(url_for("reset_password", token=token))

        if len(password) < 8:
            flash("Password must be at least 8 characters long.")
            return redirect(url_for("reset_password", token=token))

        token_hash = hashlib.sha256(
            token.encode()
        ).hexdigest()

        connection = get_db_connection()

        if connection is None:
            flash("Unable to connect to the database.")
            return redirect(url_for("reset_password", token=token))

        try:

            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                """
                SELECT user_id
                FROM password_reset_tokens
                WHERE token_hash = %s
                AND used = FALSE
                AND expires_at > NOW()
                """,
                (token_hash,)
            )

            reset_record = cursor.fetchone()

            if reset_record is None:
                cursor.close()
                connection.close()

                flash("This reset link is invalid or has expired.")
                return redirect(url_for("login"))

            new_password_hash = generate_password_hash(password)

            cursor.execute(
                """
                UPDATE users
                SET password_hash = %s
                WHERE user_id = %s
                """,
                (
                    new_password_hash,
                    reset_record["user_id"]
                )
            )

            cursor.execute(
                """
                UPDATE password_reset_tokens
                SET used = TRUE
                WHERE token_hash = %s
                """,
                (token_hash,)
            )

            connection.commit()

            cursor.close()
            connection.close()

            flash("Your password has been reset successfully.", "success")
            return redirect(url_for("login"))

        except Exception as e:

            connection.rollback()
            print("Reset password error:", e)

            if connection:
                connection.close()

            flash("Unable to reset your password.")
            return redirect(url_for("login"))

    return render_template("reset_password.html", token=token)


# ============================================================
# LOGIN
# ============================================================

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        # Check that both fields are filled
        if not email or not password:
            flash("Please enter your email and password.")
            return redirect(url_for("login"))

        connection = get_db_connection()

        if connection is None:
            flash("Unable to connect to the database.")
            return redirect(url_for("login"))

        try:

            cursor = connection.cursor(dictionary=True)

            query = """
                SELECT user_id, name, email, password_hash
                FROM users
                WHERE email = %s
            """

            cursor.execute(query, (email,))

            user = cursor.fetchone()

            cursor.close()
            connection.close()

            # Check if account exists
            if user is None:
                flash("Invalid email or password.")
                return redirect(url_for("login"))

            # Check password
            if not check_password_hash(
                user["password_hash"],
                password
            ):
                flash("Invalid email or password.")
                return redirect(url_for("login"))

            # Login successful
            session["user_id"] = user["user_id"]
            session["user_name"] = user["name"]
            session["user_email"] = user["email"]

            return redirect(url_for("dashboard"))

        except Exception as e:

            print("Login error:", e)

            if connection:
                connection.close()

            flash("Unable to login.")

            return redirect(url_for("login"))

    return render_template("login.html")


# ============================================================
# LOGOUT
# ============================================================

@app.route("/logout")
def logout():

    # Clear the user's login session
    session.clear()

    # Return to the Get Started page
    return redirect(url_for("home"))

# ============================================================
# ACCOUNT
# ============================================================

@app.route("/account")
def account():

    # Check if the user is logged in
    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("login"))

    try:

        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                name,
                email,
                created_at
            FROM users
            WHERE user_id = %s
            """,
            (session["user_id"],)
        )

        user = cursor.fetchone()

        cursor.close()
        connection.close()

        if user is None:
            session.clear()
            flash("Account not found.")
            return redirect(url_for("login"))

        return render_template(
            "account.html",
            user=user
        )

    except Exception as e:

        print("Account database error:", e)

        if connection:
            connection.close()

        flash("Unable to load your account.")
        return redirect(url_for("dashboard"))


# ============================================================
# DELETE ACCOUNT
# ============================================================

@app.route("/delete-account", methods=["GET", "POST"])
def delete_account():

    # Make sure the user is logged in
    if "user_id" not in session:
        return redirect(url_for("login"))

    # Show the confirmation page
    if request.method == "GET":
        return render_template("delete_account.html")

    # --------------------------------------------------------
    # Delete the account
    # --------------------------------------------------------

    user_id = session["user_id"]

    connection = get_db_connection()

    if connection is None:

        flash("Unable to connect to the database.")

        return redirect(url_for("account"))

    try:

        cursor = connection.cursor(dictionary=True)

        # ----------------------------------------------------
        # Get all PDFs belonging to this user
        # ----------------------------------------------------

        cursor.execute(
            """
            SELECT filename
            FROM study_materials
            WHERE user_id = %s
            """,
            (user_id,)
        )

        materials = cursor.fetchall()

        # ----------------------------------------------------
        # Delete the user's database account
        #
        # The related records are automatically removed
        # because the tables use ON DELETE CASCADE.
        # ----------------------------------------------------

        cursor.execute(
            """
            DELETE FROM users
            WHERE user_id = %s
            """,
            (user_id,)
        )

        connection.commit()

        cursor.close()
        connection.close()

        # ----------------------------------------------------
        # Delete the user's uploaded PDF files
        # ----------------------------------------------------

        for material in materials:

            filename = material["filename"]

            file_path = os.path.join(
                app.config["UPLOAD_FOLDER"],
                filename
            )

            if os.path.exists(file_path):

                try:

                    os.remove(file_path)

                except Exception as e:

                    print(
                        "Could not delete PDF:",
                        filename,
                        e
                    )

        # ----------------------------------------------------
        # Clear the current application data
        # ----------------------------------------------------

        global current_pdf
        global current_pdf_text
        global current_summary
        global current_questions
        global current_chat_history

        current_pdf = None
        current_pdf_text = None
        current_summary = None
        current_questions = None
        current_chat_history = []

        # ----------------------------------------------------
        # Clear the login session
        # ----------------------------------------------------

        session.clear()

        flash("Your StudyMate AI account has been deleted.")

        return redirect(url_for("home"))

    except Exception as e:

        print("Account deletion error:", e)

        if connection:
            connection.close()

        flash("Unable to delete your account.")

        return redirect(url_for("account"))


# ============================================================
# REGISTER
# ============================================================

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        # Check that all fields are filled
        if not name or not email or not password or not confirm_password:

            flash("Please fill in all fields.")

            return redirect(url_for("register"))

        # Check that passwords match
        if password != confirm_password:

            flash("Passwords do not match.")

            return redirect(url_for("register"))

        # Create a secure password hash
        password_hash = generate_password_hash(password)

        connection = get_db_connection()

        if connection is None:

            flash("Unable to connect to the database.")

            return redirect(url_for("register"))

        try:

            cursor = connection.cursor()

            query = """
                INSERT INTO users
                (name, email, password_hash)
                VALUES (%s, %s, %s)
            """

            cursor.execute(
                query,
                (name, email, password_hash)
            )

            connection.commit()

            cursor.close()
            connection.close()

            flash("Account created successfully!")

            return redirect(url_for("dashboard"))

        except mysql.connector.IntegrityError:

            if connection:
                connection.close()

            flash("An account with this email already exists.")

            return redirect(url_for("register"))

        except Exception as e:

            print("Registration error:", e)

            if connection:
                connection.close()

            flash("Unable to create the account.")

            return redirect(url_for("register"))

    return render_template("register.html")

# ============================================================
# DASHBOARD
# ============================================================

@app.route("/dashboard")
def dashboard():

    # Check if the user is logged in
    if "user_id" not in session:
        return redirect(url_for("login"))

    # =========================================
    # RESTORE ORIGINAL DASHBOARD PDF SELECTION
    # =========================================

    if "progress_original_material_id" in session:

        original_material_id = session.pop(
            "progress_original_material_id"
        )

        if original_material_id is None:
            session.pop("active_material_id", None)

        else:
            session["active_material_id"] = original_material_id

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("login"))

    try:

        cursor = connection.cursor(dictionary=True)

        user_id = session["user_id"]

        # =========================================
        # 1. NUMBER OF STUDY MATERIALS
        # =========================================

        cursor.execute(
            """
            SELECT COUNT(*) AS material_count
            FROM study_materials
            WHERE user_id = %s
            """,
            (user_id,)
        )

        material_result = cursor.fetchone()
        material_count = material_result["material_count"]

        # =========================================
        # 2. GET ALL SAVED STUDY MATERIALS
        # =========================================

        cursor.execute(
            """
            SELECT
                material_id,
                filename,
                COALESCE(
                    NULLIF(original_filename, ''),
                    filename
                ) AS original_filename,
                uploaded_at
            FROM study_materials
            WHERE user_id = %s
            ORDER BY uploaded_at DESC
            """,
            (user_id,)
        )

        study_materials = cursor.fetchall()

        # =========================================
        # 3. GET CURRENTLY SELECTED PDF
        # =========================================

        active_material = get_active_material()

        current_pdf = (
            active_material.get("original_filename")
            or active_material["filename"]
            if active_material else None
        )

        # Default values
        summary_count = 0
        questions_count = 0

        # =========================================
        # 4. SELECTED PDF PROGRESS
        # =========================================

        if active_material:

            material_id = active_material["material_id"]

            # Count actually saved summary modes
            cursor.execute(
                """
                SELECT COUNT(DISTINCT summary_mode) AS summary_count

                FROM study_summaries

                WHERE material_id = %s
                  AND summary_mode IN ('short', 'medium', 'long')
                """,
                (material_id,)
            )

            summary_result = cursor.fetchone()
            summary_count = summary_result["summary_count"]

            # Count generated question sets
            cursor.execute(
                """
                SELECT COUNT(*) AS questions_count

                FROM important_question_sets

                WHERE material_id = %s
                """,
                (material_id,)
            )

            questions_result = cursor.fetchone()
            questions_count = questions_result["questions_count"]

            # Quiz statistics for selected PDF
            cursor.execute(
                """
                SELECT
                    COUNT(*) AS quiz_count,
                    COALESCE(SUM(score), 0)
                        AS correct_answers,
                    COALESCE(
                        SUM(total_questions - score),
                        0
                    ) AS wrong_answers

                FROM quiz_attempts

                WHERE material_id = %s
                """,
                (material_id,)
            )

            quiz_result = cursor.fetchone()

            quiz_count = quiz_result["quiz_count"]
            correct_answers = quiz_result["correct_answers"]
            wrong_answers = quiz_result["wrong_answers"]

            # AI Tutor questions for selected PDF
            cursor.execute(
                """
                SELECT COUNT(*) AS tutor_count

                FROM tutor_history

                WHERE material_id = %s
                """,
                (material_id,)
            )

            tutor_result = cursor.fetchone()
            tutor_count = tutor_result["tutor_count"]

            # Calculate PDF activity progress
            completed_activities = (
                int(summary_count > 0)
                + int(questions_count > 0)
                + int(quiz_count > 0)
                + int(tutor_count > 0)
            )

            overall_progress = round(
                (completed_activities / 4) * 100
            )

            progress_scope = "selected"

            detailed_progress_url = url_for(
                "progress_report",
                material_id=material_id,
                source="dashboard"
            )

        # =========================================
        # 5. OVERALL PROGRESS
        # =========================================

        else:

            cursor.execute(
                """
                SELECT
                    COUNT(*) AS quiz_count,
                    COALESCE(SUM(score), 0)
                        AS correct_answers,
                    COALESCE(
                        SUM(total_questions - score),
                        0
                    ) AS wrong_answers

                FROM quiz_attempts qa

                INNER JOIN study_materials sm
                    ON qa.material_id = sm.material_id

                WHERE sm.user_id = %s
                """,
                (user_id,)
            )

            quiz_result = cursor.fetchone()

            quiz_count = quiz_result["quiz_count"]
            correct_answers = quiz_result["correct_answers"]
            wrong_answers = quiz_result["wrong_answers"]

            cursor.execute(
                """
                SELECT COUNT(*) AS tutor_count

                FROM tutor_history th

                INNER JOIN study_materials sm
                    ON th.material_id = sm.material_id

                WHERE sm.user_id = %s
                """,
                (user_id,)
            )

            tutor_result = cursor.fetchone()
            tutor_count = tutor_result["tutor_count"]

            total_quiz_questions = (
                correct_answers + wrong_answers
            )

            if total_quiz_questions > 0:

                overall_progress = round(
                    (
                        correct_answers /
                        total_quiz_questions
                    ) * 100
                )

            else:
                overall_progress = 0

            progress_scope = "overall"

            detailed_progress_url = url_for("my_progress")

        # =========================================
        # 6. ACCOUNT-WIDE SUMMARY AND QUESTION COUNTS
        # =========================================

        cursor.execute(
            """
            SELECT

                (
                    SELECT COUNT(*)
                    FROM study_summaries ss
                    INNER JOIN study_materials sm
                        ON ss.material_id = sm.material_id
                    WHERE sm.user_id = %s
                      AND ss.summary_mode IN ('short', 'medium', 'long')
                ) AS summaries_count,

                (
                    SELECT COUNT(*)
                    FROM important_question_sets iqs
                    INNER JOIN study_materials sm
                        ON iqs.material_id = sm.material_id
                    WHERE sm.user_id = %s
                ) AS questions_count
            """,
            (user_id, user_id)
        )

        study_progress_result = cursor.fetchone()

        summaries_count = study_progress_result[
            "summaries_count"
        ]

        account_questions_count = study_progress_result[
            "questions_count"
        ]

        if not active_material:
            questions_count = account_questions_count

        # =========================================
        # 7. ACCOUNT-WIDE QUIZ STATISTICS
        # =========================================

        cursor.execute(
            """
            SELECT
                COUNT(*) AS overall_quiz_count,

                COALESCE(SUM(qa.score), 0)
                    AS overall_correct_answers,

                COALESCE(
                    SUM(qa.total_questions - qa.score),
                    0
                ) AS overall_wrong_answers

            FROM quiz_attempts qa

            INNER JOIN study_materials sm
                ON qa.material_id = sm.material_id

            WHERE sm.user_id = %s
            """,
            (user_id,)
        )

        overall_quiz_result = cursor.fetchone()

        overall_quiz_count = overall_quiz_result[
            "overall_quiz_count"
        ]

        overall_correct_answers = overall_quiz_result[
            "overall_correct_answers"
        ]

        overall_wrong_answers = overall_quiz_result[
            "overall_wrong_answers"
        ]

        total_overall_quiz_questions = (
            overall_correct_answers + overall_wrong_answers
        )

        if total_overall_quiz_questions > 0:

            quiz_accuracy = round(
                (
                    overall_correct_answers /
                    total_overall_quiz_questions
                ) * 100
            )

        else:
            quiz_accuracy = 0

        # =========================================
        # 8. ACCOUNT-WIDE AI TUTOR QUESTIONS
        # =========================================

        cursor.execute(
            """
            SELECT COUNT(*) AS overall_tutor_count

            FROM tutor_history th

            INNER JOIN study_materials sm
                ON th.material_id = sm.material_id

            WHERE sm.user_id = %s
            """,
            (user_id,)
        )

        overall_tutor_result = cursor.fetchone()

        overall_tutor_count = overall_tutor_result[
            "overall_tutor_count"
        ]

        # =========================================
        # 9. CLOSE DATABASE CONNECTION
        # =========================================

        cursor.close()
        connection.close()

        # =========================================
        # 10. SET BACK DESTINATION
        # =========================================

        session["feature_return_url"] = url_for("dashboard")

        # =========================================
        # 11. SHOW DASHBOARD
        # =========================================

        return render_template(
            "dashboard.html",

            user_name=session.get("user_name"),
            current_pdf=current_pdf,

            study_materials=study_materials,

            progress_scope=progress_scope,
            overall_progress=overall_progress,

            quiz_count=quiz_count,
            correct_answers=correct_answers,
            wrong_answers=wrong_answers,

            material_count=material_count,
            tutor_count=tutor_count,

            summary_count=summary_count,
            questions_count=questions_count,

            # Account-wide statistics
            summaries_count=summaries_count,
            overall_quiz_count=overall_quiz_count,
            overall_tutor_count=overall_tutor_count,
            quiz_accuracy=quiz_accuracy,

            detailed_progress_url=detailed_progress_url
        )

    except Exception as e:

        print("Dashboard database error:", e)

        if connection:
            connection.close()

        flash("Unable to load your dashboard.")

        return redirect(url_for("login"))


# ============================================================
# MY STUDY MATERIALS
# ============================================================

@app.route("/my-study-materials")
def my_study_materials():

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("dashboard"))

    try:

        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                material_id,
                filename,
                COALESCE(
                    NULLIF(original_filename, ''),
                    filename
                ) AS original_filename,
                uploaded_at
            FROM study_materials
            WHERE user_id = %s
            ORDER BY uploaded_at DESC
            """,
            (session["user_id"],)
        )

        study_materials = cursor.fetchall()

        cursor.close()
        connection.close()

        return render_template(
            "my_study_materials.html",
            study_materials=study_materials
        )

    except Exception as e:

        print("Study materials error:", e)

        connection.close()

        flash("Unable to load your study materials.")
        return redirect(url_for("dashboard"))


# ============================================================
# SELECT STUDY MATERIAL
# ============================================================

@app.route("/select-material/<int:material_id>", methods=["POST"])
def select_material(material_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("dashboard"))

    try:

        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT material_id
            FROM study_materials
            WHERE material_id = %s
            AND user_id = %s
            """,
            (material_id, session["user_id"])
        )

        material = cursor.fetchone()

        cursor.close()
        connection.close()

        if not material:
            flash("Study material not found.")
            return redirect(url_for("my_study_materials"))

        # Remember the selected PDF for this user
        session["active_material_id"] = material_id

        flash("Study material selected successfully!")

        return redirect(url_for("dashboard"))

    except Exception as e:

        print("Select material error:", e)

        connection.close()

        flash("Unable to select this study material.")

        return redirect(url_for("my_study_materials"))


# ============================================================
# RENAME STUDY MATERIAL
# ============================================================

@app.route("/rename-material/<int:material_id>", methods=["POST"])
def rename_material(material_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    new_name = request.form.get("new_name", "").strip()

    if not new_name:
        flash("Please enter a new PDF name.")
        return redirect(url_for("my_study_materials"))

    # Do not allow folder paths or non-PDF filenames
    if "/" in new_name or "\\" in new_name:
        flash("Invalid PDF name.")
        return redirect(url_for("my_study_materials"))

    if not new_name.lower().endswith(".pdf"):
        flash("The filename must end with .pdf")
        return redirect(url_for("my_study_materials"))

    safe_name = secure_filename(new_name)

    if not safe_name or safe_name.lower() == ".pdf":
        flash("Please enter a valid PDF name.")
        return redirect(url_for("my_study_materials"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("my_study_materials"))

    try:
        cursor = connection.cursor()

        cursor.execute(
            """
            UPDATE study_materials
            SET original_filename = %s
            WHERE material_id = %s
            AND user_id = %s
            """,
            (safe_name, material_id, session["user_id"])
        )

        if cursor.rowcount == 0:
            flash("Study material not found.")
        else:
            connection.commit()
            flash("PDF renamed successfully!")

        cursor.close()
        connection.close()

    except Exception as e:
        print("Rename material error:", e)
        connection.rollback()
        connection.close()
        flash("Unable to rename this PDF.")

    return redirect(url_for("my_study_materials"))



# ============================================================
# DELETE STUDY MATERIAL
# ============================================================

@app.route("/delete-material/<int:material_id>", methods=["POST"])
def delete_material(material_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("my_study_materials"))

    try:
        cursor = connection.cursor(dictionary=True)

        # Find the PDF and verify ownership
        cursor.execute(
            """
            SELECT filename
            FROM study_materials
            WHERE material_id = %s
            AND user_id = %s
            """,
            (material_id, session["user_id"])
        )

        material = cursor.fetchone()

        if not material:
            cursor.close()
            connection.close()
            flash("Study material not found.")
            return redirect(url_for("my_study_materials"))

        # Delete the database record.
        # Related conversations and messages are deleted
        # automatically through ON DELETE CASCADE.
        cursor.execute(
            """
            DELETE FROM study_materials
            WHERE material_id = %s
            AND user_id = %s
            """,
            (material_id, session["user_id"])
        )

        connection.commit()

        cursor.close()
        connection.close()

        # Delete the physical PDF file
        file_path = os.path.join(
            app.config["UPLOAD_FOLDER"],
            material["filename"]
        )

        if os.path.isfile(file_path):
            try:
                os.remove(file_path)
            except OSError as e:
                print("PDF file deletion error:", e)

        # Clear cached data for this PDF
        cache_key = (session["user_id"], material_id)

        pdf_text_cache.pop(cache_key, None)
        pdf_pages_cache.pop(cache_key, None)
        summary_cache.pop(cache_key, None)
        questions_cache.pop(cache_key, None)

        # Clear active selection if this PDF was selected
        if session.get("active_material_id") == material_id:
            session.pop("active_material_id", None)

        flash("Study material deleted successfully!")

    except Exception as e:
        print("Delete material error:", e)

        connection.rollback()
        connection.close()

        flash("Unable to delete this study material.")

    return redirect(url_for("my_study_materials"))



# ============================================================
# UPLOAD PDF
# ============================================================

@app.route("/upload", methods=["POST"])
def upload():

    global current_pdf
    global current_pdf_text
    global current_summary
    global current_questions
    global current_chat_history

    # Make sure the user is logged in
    if "user_id" not in session:
        return redirect(url_for("login"))

    file = request.files.get("pdf_file")

    if not file or file.filename == "":
        flash("Please select a PDF file.")
        return redirect(url_for("dashboard"))

    # Keep the original filename
    original_filename = secure_filename(file.filename)

    if not original_filename or not original_filename.lower().endswith(".pdf"):
        flash("Please upload a PDF file.")
        return redirect(url_for("dashboard"))

    # Generate a unique storage filename
    storage_filename = f"{uuid.uuid4().hex}_{original_filename}"

    file_path = os.path.join(
        app.config["UPLOAD_FOLDER"],
        storage_filename
    )

    # Save the PDF
    try:
        file.save(file_path)

        # Generate SHA-256 hash of the PDF
        file_hash = hashlib.sha256()

        with open(file_path, "rb") as pdf_file:
            for chunk in iter(lambda: pdf_file.read(8192), b""):
                file_hash.update(chunk)

        file_hash = file_hash.hexdigest()

    except Exception as e:
        print("Upload error:", e)

        if os.path.exists(file_path):
            os.remove(file_path)

        flash("Unable to upload the PDF.")
        return redirect(url_for("dashboard"))

    # Connect to database
    connection = get_db_connection()

    if connection is None:
        if os.path.exists(file_path):
            os.remove(file_path)

        flash("Unable to connect to the database.")
        return redirect(url_for("dashboard"))

    duplicate_found = False

    try:
        cursor = connection.cursor()

        # Check whether this PDF already exists for this user
        cursor.execute(
            """
            SELECT material_id, filename
            FROM study_materials
            WHERE user_id = %s AND file_hash = %s
            LIMIT 1
            """,
            (session["user_id"], file_hash)
        )

        existing_material = cursor.fetchone()

        if existing_material:

            # Use the existing PDF instead of creating another record
            new_material_id = existing_material[0]
            storage_filename = existing_material[1]

            duplicate_found = True

            connection.close()

            # Delete the newly uploaded duplicate file
            if os.path.exists(file_path):
                os.remove(file_path)

        else:

            # Save new PDF information
            cursor.execute(
                """
                INSERT INTO study_materials
                (user_id, filename, original_filename, file_hash)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    session["user_id"],
                    storage_filename,
                    original_filename,
                    file_hash
                )
            )

            new_material_id = cursor.lastrowid

            connection.commit()

            cursor.close()
            connection.close()

    except Exception as e:
        print("Study material database error:", e)

        connection.rollback()
        connection.close()

        if os.path.exists(file_path):
            os.remove(file_path)

        flash("Unable to save the PDF information.")
        return redirect(url_for("dashboard"))

    # Set the selected PDF as active
    session["active_material_id"] = new_material_id

    current_pdf = storage_filename

    # Clear only the previous active material's cache
    previous_material_id = session.get("previous_material_id")

    if previous_material_id:

        old_cache_key = (
            session["user_id"],
            previous_material_id
        )

        pdf_text_cache.pop(old_cache_key, None)
        pdf_pages_cache.pop(old_cache_key, None)
        summary_cache.pop(old_cache_key, None)
        questions_cache.pop(old_cache_key, None)

    # Reset previous PDF-related temporary data
    current_pdf_text = None
    current_summary = None
    current_questions = None
    current_chat_history = []

    # Remember the newly selected material
    session["previous_material_id"] = new_material_id

    if duplicate_found:
        flash("This PDF already exists. Your existing PDF has been opened.")
    else:
        flash("PDF uploaded successfully!")

    return redirect(url_for("dashboard"))


# ============================================================
# REPLACE PDF
# ============================================================

@app.route("/replace", methods=["POST"])
def replace():

    global current_pdf
    global current_pdf_text
    global current_summary
    global current_questions
    global current_chat_history

    # Make sure the user is logged in
    if "user_id" not in session:
        return redirect(url_for("login"))

    # Get the currently selected PDF
    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    # Get the replacement option
    replace_option = request.form.get("replace_option")

    if replace_option not in ("keep", "remove"):
        flash("Invalid replacement option.")
        return redirect(url_for("dashboard"))

    # Get the uploaded PDF
    file = request.files.get("pdf_file")

    if not file or file.filename == "":
        flash("Please select a PDF file.")
        return redirect(url_for("dashboard"))

    # Keep the original filename
    original_filename = secure_filename(file.filename)

    if not original_filename or not original_filename.lower().endswith(".pdf"):
        flash("Please upload a PDF file.")
        return redirect(url_for("dashboard"))

    # Generate a unique storage filename
    storage_filename = f"{uuid.uuid4().hex}_{original_filename}"

    file_path = os.path.join(
        app.config["UPLOAD_FOLDER"],
        storage_filename
    )

    # Save the replacement PDF and calculate its hash
    try:
        file.save(file_path)

        file_hash = hashlib.sha256()

        with open(file_path, "rb") as pdf_file:
            for chunk in iter(lambda: pdf_file.read(8192), b""):
                file_hash.update(chunk)

        file_hash = file_hash.hexdigest()

    except Exception as e:
        print("Replacement upload error:", e)

        if os.path.exists(file_path):
            os.remove(file_path)

        flash("Unable to replace the PDF.")
        return redirect(url_for("dashboard"))

    # Connect to database
    connection = get_db_connection()

    if connection is None:

        if os.path.exists(file_path):
            os.remove(file_path)

        flash("Unable to connect to the database.")
        return redirect(url_for("dashboard"))

    old_material_id = material["material_id"]
    old_filename = material["filename"]

    try:

        cursor = connection.cursor()

        # Check whether this PDF already exists for this user
        cursor.execute(
            """
            SELECT material_id, filename
            FROM study_materials
            WHERE user_id = %s AND file_hash = %s
            LIMIT 1
            """,
            (session["user_id"], file_hash)
        )

        existing_material = cursor.fetchone()

        # ====================================================
        # DUPLICATE PDF FOUND
        # ====================================================

        if existing_material:

            existing_material_id = existing_material[0]
            existing_filename = existing_material[1]

            # Remove the old PDF only if the user selected Remove
            # and the selected duplicate is a different material
            if (
                replace_option == "remove"
                and existing_material_id != old_material_id
            ):

                # Delete all related records of the old PDF
                cursor.execute(
                    "DELETE FROM material_progress WHERE material_id = %s",
                    (old_material_id,)
                )

                cursor.execute(
                    "DELETE FROM tutor_history WHERE material_id = %s",
                    (old_material_id,)
                )

                cursor.execute(
                    "DELETE FROM tutor_conversations WHERE material_id = %s",
                    (old_material_id,)
                )

                cursor.execute(
                    "DELETE FROM quiz_attempts WHERE material_id = %s",
                    (old_material_id,)
                )

                cursor.execute(
                    "DELETE FROM study_summaries WHERE material_id = %s",
                    (old_material_id,)
                )

                cursor.execute(
                    "DELETE FROM important_questions WHERE material_id = %s",
                    (old_material_id,)
                )

                # Delete the old material record
                cursor.execute(
                    """
                    DELETE FROM study_materials
                    WHERE material_id = %s
                    AND user_id = %s
                    """,
                    (old_material_id, session["user_id"])
                )

                connection.commit()

                # Delete the old physical PDF
                old_file_path = os.path.join(
                    app.config["UPLOAD_FOLDER"],
                    old_filename
                )

                if os.path.exists(old_file_path):
                    try:
                        os.remove(old_file_path)
                    except Exception as e:
                        print("Old PDF deletion error:", e)

                # Clear only the old PDF's cached data
                cache_key = (
                    session["user_id"],
                    old_material_id
                )

                pdf_text_cache.pop(cache_key, None)
                pdf_pages_cache.pop(cache_key, None)
                summary_cache.pop(cache_key, None)
                questions_cache.pop(cache_key, None)

                flash(
                    "Existing PDF opened successfully. "
                    "Previous PDF and its related data removed!"
                )

            elif existing_material_id == old_material_id:

                # Same PDF is already active. Never delete it.
                connection.rollback()

                flash(
                    "This PDF is already selected. "
                    "Your existing PDF and its data are safe."
                )

            else:

                # Keep the previous PDF
                connection.rollback()

                flash(
                    "This PDF already exists in My Study Materials. "
                    "Your existing PDF has been opened. "
                    "Your previous PDF has been kept safely."
                )

            cursor.close()
            connection.close()

            # Delete the newly uploaded temporary file
            if os.path.exists(file_path):
                os.remove(file_path)

            # Open the already-existing PDF
            session["active_material_id"] = existing_material_id
            session["previous_material_id"] = existing_material_id

            current_pdf = existing_filename

            # Reset temporary PDF-related data
            current_pdf_text = None
            current_summary = None
            current_questions = None
            current_chat_history = []

            return redirect(url_for("dashboard"))

        # ====================================================
        # NO DUPLICATE FOUND
        # ====================================================

        if replace_option == "keep":

            # Keep the old PDF and add the new PDF separately
            cursor.execute(
                """
                INSERT INTO study_materials
                (user_id, filename, original_filename, file_hash)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    session["user_id"],
                    storage_filename,
                    original_filename,
                    file_hash
                )
            )

            new_material_id = cursor.lastrowid

        else:

            # Delete old PDF-related database records
            cursor.execute(
                "DELETE FROM material_progress WHERE material_id = %s",
                (old_material_id,)
            )

            cursor.execute(
                "DELETE FROM tutor_history WHERE material_id = %s",
                (old_material_id,)
            )

            cursor.execute(
                "DELETE FROM tutor_conversations WHERE material_id = %s",
                (old_material_id,)
            )

            cursor.execute(
                "DELETE FROM quiz_attempts WHERE material_id = %s",
                (old_material_id,)
            )

            cursor.execute(
                "DELETE FROM study_summaries WHERE material_id = %s",
                (old_material_id,)
            )

            cursor.execute(
                "DELETE FROM important_questions WHERE material_id = %s",
                (old_material_id,)
            )

            # Replace the existing PDF in the same material record
            cursor.execute(
                """
                UPDATE study_materials
                SET filename = %s,
                    original_filename = %s,
                    file_hash = %s
                WHERE material_id = %s
                AND user_id = %s
                """,
                (
                    storage_filename,
                    original_filename,
                    file_hash,
                    old_material_id,
                    session["user_id"]
                )
            )

            # Keep the same material ID
            new_material_id = old_material_id

        connection.commit()

        cursor.close()
        connection.close()

    except Exception as e:

        print("Replacement database error:", e)

        connection.rollback()
        connection.close()

        if os.path.exists(file_path):
            os.remove(file_path)

        flash("Unable to save the replacement PDF information.")
        return redirect(url_for("dashboard"))

    # ========================================================
    # DELETE OLD PHYSICAL PDF AND CLEAR ITS CACHE
    # ========================================================

    if replace_option == "remove":

        old_file_path = os.path.join(
            app.config["UPLOAD_FOLDER"],
            old_filename
        )

        if os.path.exists(old_file_path):
            try:
                os.remove(old_file_path)
            except Exception as e:
                print("Old PDF deletion error:", e)

        cache_key = (
            session["user_id"],
            old_material_id
        )

        pdf_text_cache.pop(cache_key, None)
        pdf_pages_cache.pop(cache_key, None)
        summary_cache.pop(cache_key, None)
        questions_cache.pop(cache_key, None)

    # ========================================================
    # SET NEW PDF AS ACTIVE
    # ========================================================

    session["active_material_id"] = new_material_id
    session["previous_material_id"] = new_material_id

    current_pdf = storage_filename

    # Reset temporary PDF-related variables
    current_pdf_text = None
    current_summary = None
    current_questions = None
    current_chat_history = []

    if replace_option == "keep":
        flash(
            "New PDF added successfully. "
            "Old PDF is saved in My Study Materials!"
        )
    else:
        flash("PDF replaced successfully. Old PDF removed!")

    return redirect(url_for("dashboard"))


# ============================================================
# CLEAR PDF
# ============================================================

@app.route("/clear-pdf", methods=["POST"])
def clear_pdf():

    # Make sure the user is logged in
    if "user_id" not in session:
        return redirect(url_for("login"))

    # Get the currently selected material
    material = get_active_material()

    if not material:
        flash("No PDF is currently selected.")
        return redirect(url_for("dashboard"))

    # Clear only this user's active PDF selection
    session.pop("active_material_id", None)

    flash("PDF removed from current view successfully!")

    return redirect(url_for("dashboard"))



# ============================================================
# SUMMARY
# ============================================================

@app.route("/summary")
def summary():

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    material_id = material["material_id"]

    cache_key = (
        session["user_id"],
        material_id
    )

    pdf_name = (
        material.get("original_filename")
        or material["filename"]
    )

    # ========================================================
    # SUMMARY MODE SELECTION
    # ========================================================

    summary_mode = request.args.get(
        "mode", ""
    ).strip().lower()

    if summary_mode not in ["short", "medium", "long"]:
        summary_mode = None

    auto_download = request.args.get("download") == "1"

    # ========================================================
    # GET PREVIOUSLY GENERATED SUMMARIES
    # ========================================================

    def get_saved_summaries():

        saved_summaries = []

        connection = get_db_connection()

        if connection is None:
            return saved_summaries

        cursor = None

        try:

            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                """
                SELECT summary_mode, summary_text, generated_at
                FROM study_summaries
                WHERE material_id = %s
                  AND summary_mode IN ('short', 'medium', 'long')
                ORDER BY FIELD(
                    summary_mode,
                    'short',
                    'medium',
                    'long'
                )
                """,
                (material_id,)
            )

            saved_summaries = cursor.fetchall()

        except Exception as e:

            print("Saved summaries loading error:", e)

        finally:

            if cursor:
                cursor.close()

            connection.close()

        return saved_summaries

    # ========================================================
    # COMMON PAGE RENDERING
    # ========================================================

    def render_summary_page(
        summary_text=None,
        error_message=None,
        saved_summaries=None
    ):

        return render_template(
            "study_summary.html",
            summary=summary_text,
            questions=None,
            pdf_name=pdf_name,
            page_type="summary",
            selected_mode=summary_mode,
            error_message=error_message,
            saved_summaries=saved_summaries or [],
            auto_download=auto_download
        )

    # ========================================================
    # MARK SUMMARY COMPLETED
    # ========================================================

    def mark_summary_completed():

        connection = get_db_connection()

        if connection is None:
            return False

        cursor = None

        try:

            cursor = connection.cursor()

            cursor.execute(
                """
                INSERT INTO material_progress
                    (material_id, summary_completed)
                VALUES (%s, 1)
                ON DUPLICATE KEY UPDATE
                    summary_completed = 1
                """,
                (material_id,)
            )

            connection.commit()

            return True

        except Exception as e:

            print("Summary progress error:", e)
            connection.rollback()

            return False

        finally:

            if cursor:
                cursor.close()

            connection.close()

    # ========================================================
    # MARK SUMMARY PENDING
    # Keep completed if another summary mode exists.
    # ========================================================

    def mark_summary_pending():

        connection = get_db_connection()

        if connection is None:
            return False

        cursor = None

        try:

            cursor = connection.cursor()

            cursor.execute(
                """
                SELECT COUNT(*)
                FROM study_summaries
                WHERE material_id = %s
                """,
                (material_id,)
            )

            saved_count = cursor.fetchone()[0]

            progress_status = 1 if saved_count > 0 else 0

            cursor.execute(
                """
                INSERT INTO material_progress
                    (material_id, summary_completed)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE
                    summary_completed = %s
                """,
                (
                    material_id,
                    progress_status,
                    progress_status
                )
            )

            connection.commit()

            return True

        except Exception as e:

            print("Summary pending status error:", e)
            connection.rollback()

            return False

        finally:

            if cursor:
                cursor.close()

            connection.close()

    # ========================================================
    # SHOW SUMMARY LIBRARY / SELECTION PAGE
    # ========================================================

    if not summary_mode:

        saved_summaries = get_saved_summaries()

        return render_summary_page(
            saved_summaries=saved_summaries
        )

    # ========================================================
    # CHECK TEMPORARY CACHE
    # ========================================================

    cached_summaries = summary_cache.get(cache_key)

    # Support previous cache format.
    if isinstance(cached_summaries, str):

        old_medium_summary = cached_summaries

        summary_cache[cache_key] = {
            "medium": old_medium_summary
        }

        cached_summaries = summary_cache[cache_key]

    if isinstance(cached_summaries, dict):

        if cached_summaries.get(summary_mode):

            mark_summary_completed()

            return render_summary_page(
                cached_summaries[summary_mode]
            )

    # ========================================================
    # CHECK DATABASE FOR THIS SUMMARY MODE
    # ========================================================

    connection = get_db_connection()

    if connection is not None:

        cursor = None

        try:

            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                """
                SELECT summary_text
                FROM study_summaries
                WHERE material_id = %s
                  AND summary_mode = %s
                """,
                (material_id, summary_mode)
            )

            saved_summary = cursor.fetchone()

            if saved_summary and saved_summary["summary_text"]:

                summary_text = saved_summary["summary_text"]

                if not isinstance(
                    summary_cache.get(cache_key), dict
                ):

                    summary_cache[cache_key] = {}

                summary_cache[cache_key][summary_mode] = summary_text

                mark_summary_completed()

                return render_summary_page(summary_text)

        except Exception as e:

            print("Summary database error:", e)

        finally:

            if cursor:
                cursor.close()

            connection.close()

    # ========================================================
    # EXTRACT PDF TEXT
    # ========================================================

    text = get_current_pdf_text()

    if not text:

        mark_summary_pending()

        return render_summary_page(
            error_message=(
                "The PDF could not be read. "
                "Please upload a readable PDF."
            )
        )

    # ========================================================
    # SUMMARY LENGTH INSTRUCTIONS
    # ========================================================

    if summary_mode == "short":

        length_instruction = """
Create a SHORT summary.

- Focus on the most important concepts.
- Include essential definitions, formulas and key points.
- Use concise bullet points and short explanations.
- Avoid unnecessary examples and repeated information.
- Make it suitable for quick examination revision.
- Keep it substantially shorter than a medium summary.
"""

    elif summary_mode == "medium":

        length_instruction = """
Create a MEDIUM-length summary.

- Cover all major topics and important subtopics.
- Explain concepts clearly in simple language.
- Include important definitions, formulas and comparisons.
- Include useful examples wherever the material provides them.
- Use enough detail for BCA examination preparation.
- Maintain a balance between concise and detailed notes.
"""

    else:

        length_instruction = """
Create a LONG and DETAILED summary.

- Cover all important topics and subtopics thoroughly.
- Explain concepts step by step in simple language.
- Include definitions, technical terms and formulas.
- Explain algorithms, procedures, types and comparisons.
- Include relevant examples from the study material.
- Preserve important details useful for examinations.
- Organize the notes into clear sections and subsections.
- Avoid unnecessary repetition or unrelated information.
"""

    # ========================================================
    # GENERATE SUMMARY
    # ========================================================

    prompt = f"""
You are StudyMate AI, an AI-powered smart study
assistant for college students.

Read the study material below and create a clear,
well-organized and exam-friendly study summary.

SELECTED SUMMARY MODE: {summary_mode.upper()}

SUMMARY LENGTH INSTRUCTIONS:

{length_instruction}

IMPORTANT FORMATTING RULES:

1. Return the entire summary in clean Markdown.
2. Use Markdown headings properly:
   # for the main title
   ## for major sections
   ### for subsections
3. Do NOT use LaTeX.
4. Do NOT use dollar signs for mathematical expressions.
5. Write formulas in simple plain text.
6. Use bullet points for important information.
7. Use numbered lists for steps, procedures, types,
   rules and algorithms.
8. Use Markdown tables for comparisons.
9. Preserve important diagrams and structures using
   text or code blocks whenever appropriate.
10. Keep important definitions, technical terms,
    formulas, examples and comparisons.
11. Explain difficult concepts in simple language
    suitable for a BCA college student.
12. Do not add facts that are not present in the
    study material.
13. Organize the summary logically for examination
    preparation.
14. Use short paragraphs.
15. Return ONLY the final study summary in Markdown.

Study Material:

{text}
"""

    summary_text, error_message = ask_gemini(prompt)

    if error_message or not summary_text:

        mark_summary_pending()

        return render_summary_page(
            error_message=(
                error_message
                or "Unable to generate AI summary. Please try again."
            )
        )

    # ========================================================
    # SAVE SUMMARY IN MYSQL
    # ========================================================

    connection = get_db_connection()

    summary_saved = False

    if connection is not None:

        cursor = None

        try:

            cursor = connection.cursor()

            cursor.execute(
                """
                INSERT INTO study_summaries
                    (material_id, summary_mode, summary_text)
                VALUES
                    (%s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    summary_text = VALUES(summary_text),
                    generated_at = CURRENT_TIMESTAMP
                """,
                (
                    material_id,
                    summary_mode,
                    summary_text
                )
            )

            connection.commit()

            summary_saved = True

            print(
                f"{summary_mode.capitalize()} summary "
                "saved successfully in database."
            )

        except Exception as e:

            print("Summary saving error:", e)
            connection.rollback()

        finally:

            if cursor:
                cursor.close()

            connection.close()

    # ========================================================
    # UPDATE CACHE AND PROGRESS AFTER SAVING
    # ========================================================

    if summary_saved:

        if not isinstance(
            summary_cache.get(cache_key), dict
        ):

            summary_cache[cache_key] = {}

        summary_cache[cache_key][summary_mode] = summary_text

        mark_summary_completed()

    else:

        mark_summary_pending()

    # ========================================================
    # DISPLAY SUMMARY
    # ========================================================

    save_error = None

    if not summary_saved:

        save_error = (
            "The summary was generated, but could not be "
            "saved permanently. Please try again later."
        )

    return render_summary_page(
        summary_text=summary_text,
        error_message=save_error
    )


# ============================================================
# DELETE ONE SAVED SUMMARY
# ============================================================

@app.route("/delete-summary/<summary_mode>", methods=["POST"])
def delete_summary(summary_mode):

    if "user_id" not in session:
        return redirect(url_for("login"))

    if summary_mode not in ["short", "medium", "long"]:
        flash("Invalid summary selection.", "error")
        return redirect(url_for("summary"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.", "error")
        return redirect(url_for("dashboard"))

    material_id = material["material_id"]
    user_id = session["user_id"]

    connection = get_db_connection()

    if connection is None:
        flash("Could not connect to the database.", "error")
        return redirect(url_for("summary"))

    cursor = None

    try:
        cursor = connection.cursor()

        cursor.execute(
            """
            DELETE ss
            FROM study_summaries ss
            INNER JOIN study_materials sm
                ON sm.material_id = ss.material_id
            WHERE ss.material_id = %s
              AND ss.summary_mode = %s
              AND sm.user_id = %s
            """,
            (material_id, summary_mode, user_id)
        )

        if cursor.rowcount == 0:
            connection.rollback()
            flash("Saved summary not found.", "error")
            return redirect(url_for("summary"))

        cursor.execute(
            """
            SELECT COUNT(*)
            FROM study_summaries
            WHERE material_id = %s
            """,
            (material_id,)
        )

        remaining_count = cursor.fetchone()[0]

        cursor.execute(
            """
            INSERT INTO material_progress
                (material_id, summary_completed)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE
                summary_completed = %s
            """,
            (
                material_id,
                1 if remaining_count > 0 else 0,
                1 if remaining_count > 0 else 0
            )
        )

        connection.commit()

        cache_key = (user_id, material_id)

        if isinstance(summary_cache.get(cache_key), dict):
            summary_cache[cache_key].pop(summary_mode, None)

        flash(
            f"{summary_mode.capitalize()} summary deleted successfully.",
            "success"
        )

    except Exception as e:
        connection.rollback()
        print("Summary deletion error:", e)
        flash("Unable to delete the summary.", "error")

    finally:
        if cursor:
            cursor.close()
        connection.close()

    return redirect(url_for("summary"))


# ============================================================
# TOGGLE BOOKMARK FOR AN IMPORTANT QUESTION
# ============================================================

@app.route("/toggle-question-bookmark/<int:item_id>", methods=["POST"])
def toggle_question_bookmark(item_id):

    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if "user_id" not in session:
        if is_ajax:
            return jsonify(success=False, message="Your session has expired. Please log in again."), 401
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        message = "Please select a PDF first."
        if is_ajax:
            return jsonify(success=False, message=message), 400
        flash(message, "error")
        return redirect(url_for("dashboard"))

    material_id = material["material_id"]
    user_id = session["user_id"]
    return_to = request.form.get("return_to", "detail")

    connection = get_db_connection()

    if connection is None:
        message = "Could not connect to the database."
        if is_ajax:
            return jsonify(success=False, message=message), 500
        flash(message, "error")
        return redirect(url_for("questions"))

    cursor = None

    try:
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT qi.item_id, qi.set_id
            FROM important_question_items qi
            INNER JOIN important_question_sets qs
                ON qs.set_id = qi.set_id
            INNER JOIN study_materials sm
                ON sm.material_id = qs.material_id
            WHERE qi.item_id = %s
              AND qs.material_id = %s
              AND sm.user_id = %s
            """,
            (item_id, material_id, user_id)
        )

        question = cursor.fetchone()

        if not question:
            message = "Question not found for the selected PDF."
            if is_ajax:
                return jsonify(success=False, message=message), 404
            flash(message, "error")
            return redirect(url_for("questions"))

        cursor.execute(
            """
            SELECT bookmark_id
            FROM important_question_bookmarks
            WHERE user_id = %s AND item_id = %s
            """,
            (user_id, item_id)
        )

        existing_bookmark = cursor.fetchone()

        if existing_bookmark:
            cursor.execute(
                """
                DELETE FROM important_question_bookmarks
                WHERE user_id = %s AND item_id = %s
                """,
                (user_id, item_id)
            )
            bookmarked = False
            message = "Bookmark removed."
        else:
            cursor.execute(
                """
                INSERT INTO important_question_bookmarks (user_id, item_id)
                VALUES (%s, %s)
                """,
                (user_id, item_id)
            )
            bookmarked = True
            message = "Question bookmarked successfully."

        connection.commit()

        if is_ajax:
            return jsonify(
                success=True,
                bookmarked=bookmarked,
                message=message
            )

        flash(message, "success")

        if return_to == "library":
            return redirect(url_for("questions"))

        return redirect(url_for(
            "question_set_detail",
            set_id=question["set_id"]
        ))

    except Exception as e:
        if connection:
            connection.rollback()
        print("Question bookmark error:", e)
        message = "Unable to update the bookmark. Please try again."
        if is_ajax:
            return jsonify(success=False, message=message), 500
        flash(message, "error")
        return redirect(url_for("questions"))

    finally:
        if cursor:
            cursor.close()
        connection.close()


#=============================================================
# IMPORTANT QUESTIONS
# ============================================================

@app.route("/question-set/<int:set_id>", methods=["GET"], endpoint="question_set_detail")
@app.route("/questions", methods=["GET", "POST"])
def questions(set_id=None):

    import json
    import re

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    # Recover the PDF selection when opening a question-set detail page.
    if not material and set_id:

        connection = get_db_connection()

        if connection:

            cursor = connection.cursor(dictionary=True)

            try:
                cursor.execute(
                    """
                    SELECT
                        sm.material_id,
                        sm.filename,
                        sm.original_filename
                    FROM important_question_sets qs
                    INNER JOIN study_materials sm
                        ON sm.material_id = qs.material_id
                    WHERE qs.set_id = %s
                    AND sm.user_id = %s
                    """,
                    (set_id, session["user_id"])
                )

                material = cursor.fetchone()

                if material:
                    session["active_material_id"] = material["material_id"]

            finally:
                cursor.close()
                connection.close()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))


    material_id = material["material_id"]
    user_id = session["user_id"]

    pdf_name = (
        material.get("original_filename")
        or material["filename"]
    )
    active_set_id = set_id or request.args.get("open_set", type=int)

    error_message = None

    # --------------------------------------------------------
    # GENERATE A NEW QUESTION SET
    # --------------------------------------------------------

    if request.method == "POST":

        try:
            very_short_count = int(
                request.form.get("very_short_count", 0)
            )
            short_count = int(
                request.form.get("short_count", 0)
            )
            long_count = int(
                request.form.get("long_count", 0)
            )

        except (ValueError, TypeError):
            very_short_count = -1
            short_count = -1
            long_count = -1

        total_questions = (
            very_short_count
            + short_count
            + long_count
        )

        if (
            min(
                very_short_count,
                short_count,
                long_count
            ) < 0
            or max(
                very_short_count,
                short_count,
                long_count
            ) > 50
            or total_questions < 1
            or total_questions > 50
        ):

            error_message = (
                "Please select valid question counts. "
                "The total must be between 1 and 50."
            )

        else:

            generate_answers = (
                request.form.get("generate_answers") == "yes"
            )

            # Match answer length automatically to the selected
            # question category. No separate answer-length choice
            # is needed when generating a complete question set.
            question_types = [
                {
                    "key": "very_short_questions",
                    "name": "Very Short Answer",
                    "count": very_short_count,
                    "answer_length": "very_short",
                    "answer_instruction": "Answer in 1-2 clear sentences."
                },
                {
                    "key": "short_questions",
                    "name": "Short Answer",
                    "count": short_count,
                    "answer_length": "short",
                    "answer_instruction": "Answer in approximately 3-5 clear sentences."
                },
                {
                    "key": "long_questions",
                    "name": "Long Answer",
                    "count": long_count,
                    "answer_length": "detailed",
                    "answer_instruction": (
                        "Give a detailed, well-organized exam answer "
                        "with relevant points and explanations."
                    )
                }
            ]

            text = get_current_pdf_text()

            if not text:

                error_message = (
                    "The PDF could not be read. "
                    "Please upload a readable PDF."
                )

            else:

                requested_sections = []

                for question_type in question_types:

                    if question_type["count"] > 0:

                        if generate_answers:
                            answer_details = f"""
For every question in this category, also generate its answer.
Answer length: {question_type["answer_length"].replace("_", " ").title()}.
Answer style: {question_type["answer_instruction"]}
Do not leave any answer empty.
"""
                        else:
                            answer_details = """
Do not generate answers for this category.
Use an empty string as the answer for every question.
"""

                        requested_sections.append(
                            f"""
{question_type["key"]}:
Generate exactly {question_type["count"]} questions.
Every question must have the type:
"{question_type["name"]}".
{answer_details}
"""
                        )

                prompt = f"""
You are StudyMate AI, an exam preparation assistant.

Read the supplied study material and generate exam questions.

QUESTION REQUIREMENTS:

{''.join(requested_sections)}

GENERAL REQUIREMENTS:

1. Generate exactly the requested number of questions
   for each question type.
2. Questions must be based strictly on the supplied material.
3. Cover important definitions, concepts, differences,
   characteristics, applications, algorithms and topics.
4. Use simple, student-friendly wording.
5. Avoid duplicate or nearly identical questions.
6. Do not generate questions outside the requested types.
7. Follow the answer instructions included under each question category.
8. Return valid JSON only.
9. Do not include Markdown fences or extra text.

Use exactly this JSON structure:

{{
    "very_short_questions": [
        {{
            "question": "Question text",
            "answer": "Answer text or empty string"
        }}
    ],
    "short_questions": [
        {{
            "question": "Question text",
            "answer": "Answer text or empty string"
        }}
    ],
    "long_questions": [
        {{
            "question": "Question text",
            "answer": "Answer text or empty string"
        }}
    ]
}}

Include only the requested number of questions in each array.
Use an empty array for question types with a requested count of zero.

STUDY MATERIAL:

{text}
"""

                questions_response, gemini_error = ask_gemini(
                    prompt
                )

                if gemini_error:

                    error_message = gemini_error

                else:

                    connection = None
                    cursor = None

                    try:

                        cleaned_response = questions_response.strip()

                        cleaned_response = re.sub(
                            r"^```(?:json)?\s*",
                            "",
                            cleaned_response,
                            flags=re.IGNORECASE
                        )

                        cleaned_response = re.sub(
                            r"\s*```$",
                            "",
                            cleaned_response
                        )

                        question_data = json.loads(cleaned_response)

                        if not isinstance(question_data, dict):
                            raise ValueError(
                                "Invalid question response format."
                            )

                        generated_questions = []

                        for question_type in question_types:

                            key = question_type["key"]
                            expected_count = question_type["count"]
                            items = question_data.get(key, [])

                            if (
                                not isinstance(items, list)
                                or len(items) != expected_count
                            ):
                                raise ValueError(
                                    f"Invalid number of "
                                    f"{question_type['name']} questions."
                                )

                            for number, item in enumerate(items, 1):

                                if (
                                    not isinstance(item, dict)
                                    or not isinstance(item.get("question"), str)
                                    or not item["question"].strip()
                                ):
                                    raise ValueError(
                                        "The AI generated an invalid question."
                                    )

                                question_text = item["question"].strip()
                                answer_text = item.get("answer", "")

                                if not isinstance(answer_text, str):
                                    raise ValueError(
                                        "The AI generated an invalid answer."
                                    )

                                answer_text = answer_text.strip()

                                if generate_answers and not answer_text:
                                    raise ValueError(
                                        "The AI did not generate all answers."
                                    )

                                generated_questions.append({
                                    "question": question_text,
                                    "answer": answer_text,
                                    "type": question_type["name"],
                                    "answer_length": question_type["answer_length"],
                                    "order": number
                                })

                        if len(generated_questions) != total_questions:
                            raise ValueError(
                                "The generated question count is incorrect."
                            )

                        connection = get_db_connection()

                        if connection is None:
                            raise Exception(
                                "Could not connect to the database."
                            )

                        cursor = connection.cursor()

                        cursor.execute(
                            """
                            SELECT COUNT(*)
                            FROM important_question_sets
                            WHERE material_id = %s
                            """,
                            (material_id,)
                        )

                        set_number = cursor.fetchone()[0] + 1

                        cursor.execute(
                            """
                            INSERT INTO important_question_sets
                                (
                                    material_id,
                                    set_title,
                                    questions_text
                                )
                            VALUES (%s, %s, %s)
                            """,
                            (
                                material_id,
                                f"Question Set {set_number}",
                                questions_response
                            )
                        )

                        set_id = cursor.lastrowid

                        for item in generated_questions:

                            cursor.execute(
                                """
                                INSERT INTO important_question_items
                                    (
                                        set_id,
                                        question_text,
                                        question_type,
                                        question_order
                                    )
                                VALUES (%s, %s, %s, %s)
                                """,
                                (
                                    set_id,
                                    item["question"],
                                    item["type"],
                                    item["order"]
                                )
                            )

                            item_id = cursor.lastrowid

                            if generate_answers:

                                cursor.execute(
                                    """
                                    INSERT INTO important_question_answers
                                        (
                                            item_id,
                                            answer_length,
                                            answer_text
                                        )
                                    VALUES (%s, %s, %s)
                                    ON DUPLICATE KEY UPDATE
                                        answer_text = VALUES(answer_text),
                                        updated_at = CURRENT_TIMESTAMP
                                    """,
                                    (
                                        item_id,
                                        item["answer_length"],
                                        item["answer"]
                                    )
                                )

                        cursor.execute(
                            """
                            INSERT INTO material_progress
                                (
                                    material_id,
                                    questions_completed
                                )
                            VALUES (%s, 1)
                            ON DUPLICATE KEY UPDATE
                                questions_completed = 1
                            """,
                            (material_id,)
                        )

                        connection.commit()

                        print(
                            "New Important Questions set saved:",
                            set_id
                        )

                    except Exception as e:

                        if connection:
                            connection.rollback()

                        print("Question generation error:", e)

                        error_message = (
                            "Questions could not be generated or saved. "
                            "Please try again."
                        )

                    finally:

                        if cursor:
                            cursor.close()

                        if connection:
                            connection.close()

                    if error_message is None:
                        return redirect(
                            url_for("question_set_detail", set_id=set_id)
                        )

    # --------------------------------------------------------
    # LOAD ALL SAVED QUESTION SETS AND THEIR ANSWERS
    # --------------------------------------------------------

    question_sets = []
    question_items_by_set = {}
    saved_bookmarks = []
    active_set_id = (
        request.view_args.get("set_id")
        if request.view_args and "set_id" in request.view_args
        else request.args.get("open_set", type=int)
    )

    connection = get_db_connection()

    if connection is None:

        error_message = (
            error_message
            or "Could not connect to the database."
        )

    else:

        cursor = connection.cursor(dictionary=True)

        try:

            cursor.execute(
                """
                SELECT
                    set_id,
                    set_title,
                    generated_at
                FROM important_question_sets
                WHERE material_id = %s
                ORDER BY generated_at DESC, set_id DESC
                """,
                (material_id,)
            )

            question_sets = cursor.fetchall()

            active_set_id = (
                request.view_args.get("set_id")
                if request.view_args and "set_id" in request.view_args
                else request.args.get("open_set", type=int)
            )

            if active_set_id and not any(
                item["set_id"] == active_set_id
                for item in question_sets
            ):
                active_set_id = None

            cursor.execute(
                """
                SELECT
                    qi.item_id,
                    qi.set_id,
                    qi.question_text,
                    qi.question_type,
                    qi.question_order,
                    qi.generated_at,
                    qa.answer_id,
                    qa.answer_length,
                    qa.answer_text,
                    qb.bookmark_id
                FROM important_question_items qi
                INNER JOIN important_question_sets qs
                    ON qs.set_id = qi.set_id
                LEFT JOIN important_question_answers qa
                    ON qa.item_id = qi.item_id
                LEFT JOIN important_question_bookmarks qb
                    ON qb.item_id = qi.item_id
                   AND qb.user_id = %s
                WHERE qs.material_id = %s
                ORDER BY
                    qi.set_id DESC,
                    CASE
                        WHEN qi.question_type = 'Very Short Answer'
                            THEN 1
                        WHEN qi.question_type = 'Short Answer'
                            THEN 2
                        WHEN qi.question_type = 'Long Answer'
                            THEN 3
                        ELSE 4
                    END,
                    qi.question_order,
                    qa.answer_length
                """,
                (user_id, material_id)
            )

            all_question_items = cursor.fetchall()
            question_lookup = {}

            for row in all_question_items:

                item_id = row["item_id"]

                if item_id not in question_lookup:

                    question = {
                        "item_id": item_id,
                        "set_id": row["set_id"],
                        "question_text": row["question_text"],
                        "question_type": row["question_type"],
                        "question_order": row["question_order"],
                        "generated_at": row["generated_at"],
                        "answers": [],
                        "answer_count": 0,
                        "is_bookmarked": row["bookmark_id"] is not None
                    }

                    question_lookup[item_id] = question

                    question_items_by_set.setdefault(
                        row["set_id"], []
                    ).append(question)

                if row["answer_id"] is not None:

                    question_lookup[item_id]["answers"].append({
                        "answer_id": row["answer_id"],
                        "answer_length": row["answer_length"],
                        "answer_text": row["answer_text"]
                    })

                    question_lookup[item_id]["answer_count"] += 1

            saved_bookmarks = [
                question
                for question in question_lookup.values()
                if question["is_bookmarked"]
            ]

        except Exception as e:

            print("Loading question sets error:", e)

            error_message = (
                error_message
                or "Could not load your saved questions."
            )

        finally:

            cursor.close()
            connection.close()

    return render_template(
        "important_questions.html",
        pdf_name=pdf_name,
        question_sets=question_sets,
        question_items_by_set=question_items_by_set,
        saved_bookmarks=saved_bookmarks,
        error_message=error_message,
        active_set_id=active_set_id
    )

# ============================================================
# RENAME ONE IMPORTANT QUESTION SET
# ============================================================

@app.route("/rename-question-set/<int:set_id>", methods=["POST"])
def rename_question_set(set_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.", "error")
        return redirect(url_for("dashboard"))

    new_title = request.form.get("title", "").strip()

    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if not new_title:
        message = "Question set name cannot be empty."
        if is_ajax:
            return jsonify(success=False, message=message), 400
        flash(message, "error")
        return redirect(url_for("questions"))

    if len(new_title) > 255:
        message = "Question set name must be 255 characters or fewer."
        if is_ajax:
            return jsonify(success=False, message=message), 400
        flash(message, "error")
        return redirect(url_for("questions"))

    connection = get_db_connection()

    if connection is None:
        message = "Could not connect to the database."
        if is_ajax:
            return jsonify(success=False, message=message), 500
        flash(message, "error")
        return redirect(url_for("questions"))

    cursor = None
    response_message = ""
    response_success = False

    try:
        cursor = connection.cursor()

        cursor.execute(
            """
            UPDATE important_question_sets qs
            INNER JOIN study_materials sm
                ON sm.material_id = qs.material_id
            SET qs.set_title = %s
            WHERE qs.set_id = %s
              AND qs.material_id = %s
              AND sm.user_id = %s
            """,
            (
                new_title,
                set_id,
                material["material_id"],
                session["user_id"]
            )
        )

        if cursor.rowcount == 0:
            cursor.execute(
                """
                SELECT qs.set_id
                FROM important_question_sets qs
                INNER JOIN study_materials sm
                    ON sm.material_id = qs.material_id
                WHERE qs.set_id = %s
                  AND qs.material_id = %s
                  AND sm.user_id = %s
                """,
                (set_id, material["material_id"], session["user_id"])
            )
            existing_set = cursor.fetchone()
            if existing_set:
                connection.commit()
                response_success = True
                response_message = "Question set name is unchanged."
            else:
                connection.rollback()
                response_message = "Question set not found."
        else:
            connection.commit()
            response_success = True
            response_message = "Question set renamed successfully."

    except Exception as e:
        connection.rollback()
        print("Question set rename error:", e)
        response_message = "Unable to rename the question set."

    finally:
        if cursor:
            cursor.close()
        connection.close()

    if is_ajax:
        return jsonify(success=response_success, message=response_message), (200 if response_success else 404)
    flash(response_message, "success" if response_success else "error")
    return redirect(url_for("questions"))


# ============================================================
# DELETE ONE IMPORTANT QUESTION SET
# ============================================================

@app.route("/delete-question-set/<int:set_id>", methods=["POST"])
def delete_question_set(set_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.", "error")
        return redirect(url_for("dashboard"))

    material_id = material["material_id"]
    user_id = session["user_id"]
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    connection = get_db_connection()

    if connection is None:
        message = "Could not connect to the database."
        if is_ajax:
            return jsonify(success=False, message=message), 500
        flash(message, "error")
        return redirect(url_for("questions"))

    cursor = None

    try:
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT qs.set_id
            FROM important_question_sets qs
            INNER JOIN study_materials sm
                ON sm.material_id = qs.material_id
            WHERE qs.set_id = %s
              AND qs.material_id = %s
              AND sm.user_id = %s
            """,
            (set_id, material_id, user_id)
        )

        question_set = cursor.fetchone()

        if not question_set:
            if is_ajax:
                return jsonify(success=False, message="Question set not found."), 404
            flash("Question set not found.", "error")
            return redirect(url_for("questions"))

        cursor.execute(
            """
            DELETE FROM important_question_sets
            WHERE set_id = %s
            """,
            (set_id,)
        )

        cursor.execute(
            """
            SELECT COUNT(*) AS remaining_count
            FROM important_question_sets
            WHERE material_id = %s
            """,
            (material_id,)
        )

        remaining_count = cursor.fetchone()["remaining_count"]

        cursor.execute(
            """
            INSERT INTO material_progress
                (material_id, questions_completed)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE
                questions_completed = %s
            """,
            (
                material_id,
                1 if remaining_count > 0 else 0,
                1 if remaining_count > 0 else 0
            )
        )

        connection.commit()

        if not is_ajax:
            flash("Question set deleted successfully.", "success")

    except Exception as e:
        connection.rollback()
        print("Question set deletion error:", e)
        if is_ajax:
            return jsonify(success=False, message="Unable to delete the question set."), 500
        flash("Unable to delete the question set.", "error")

    finally:
        if cursor:
            cursor.close()
        connection.close()

    if is_ajax:
        return jsonify(success=True, message="Question set deleted successfully.")
    return redirect(url_for("questions"))



# ============================================================
# GENERATE ANSWER FOR AN INDIVIDUAL QUESTION
# ============================================================

@app.route(
    "/generate-question-answer/<int:item_id>",
    methods=["POST"]
)
def generate_question_answer(item_id):

    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def respond_error(message, status=400, set_id=None):
        if is_ajax:
            return jsonify(success=False, message=message), status
        flash(message, "error")
        if set_id:
            return redirect(url_for("questions", open_set=set_id))
        return redirect(url_for("questions"))

    if "user_id" not in session:
        if is_ajax:
            return jsonify(success=False, message="Your session has expired. Please log in again."), 401
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        return respond_error("Please select a PDF first.", 400)

    material_id = material["material_id"]
    user_id = session["user_id"]

    answer_length = request.form.get("answer_length", "short")
    allowed_lengths = {
        "very_short": "Very Short",
        "short": "Short",
        "detailed": "Detailed"
    }

    if answer_length not in allowed_lengths:
        answer_length = "short"

    connection = get_db_connection()

    if connection is None:
        return respond_error("Could not connect to the database.", 500)

    cursor = None
    question = None

    try:
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                qi.item_id,
                qi.question_text,
                qi.set_id,
                qs.set_title
            FROM important_question_items qi
            INNER JOIN important_question_sets qs
                ON qs.set_id = qi.set_id
            INNER JOIN study_materials sm
                ON sm.material_id = qs.material_id
            WHERE qi.item_id = %s
              AND qs.material_id = %s
              AND sm.user_id = %s
            """,
            (item_id, material_id, user_id)
        )

        question = cursor.fetchone()

        if not question:
            return respond_error("Question not found for the selected PDF.", 404)

        cursor.execute(
            """
            SELECT answer_id
            FROM important_question_answers
            WHERE item_id = %s
              AND answer_length = %s
            """,
            (item_id, answer_length)
        )
        existing_answer = cursor.fetchone()

        if existing_answer:
            return respond_error(
                f"A {allowed_lengths[answer_length].lower()} answer is already saved for this question.",
                409,
                question["set_id"]
            )

    except Exception as e:
        print("Individual question answer lookup error:", e)
        return respond_error("Unable to check the saved answers. Please try again.", 500)

    finally:
        if cursor:
            cursor.close()
        connection.close()

    try:
        study_text = get_current_pdf_text()

        if not study_text:
            return respond_error("The PDF could not be read. Please try again.", 400, question["set_id"])

        cache_key = (user_id, material_id)
        pages = pdf_pages_cache.get(cache_key, [])
        relevant_pages = find_relevant_pages(
            question["question_text"],
            pages,
            max_pages=6
        ) if pages else []

        if relevant_pages:
            source_text = "\n\n".join(
                f"PDF PAGE {page['page_number']}:\n{page['text']}"
                for page in relevant_pages
            )
        else:
            source_text = study_text

        length_instructions = {
            "very_short": "Answer in 1-2 clear sentences.",
            "short": "Answer in approximately 3-5 clear sentences.",
            "detailed": (
                "Give a detailed, well-organized exam answer with "
                "relevant points and explanations."
            )
        }

        prompt = f"""
You are StudyMate AI, an exam preparation assistant.

Answer the question using ONLY the supplied study material.

SOURCE ACCURACY RULES:
1. Do not use outside knowledge to fill missing information.
2. Do not invent definitions, examples, properties or facts.
3. Preserve the meaning and terminology of the study material.
4. If the material does not contain enough information, clearly say so.
5. Do not silently correct or replace information from the material.

ANSWER STYLE:
- Use simple, student-friendly language.
- Keep the answer focused on the exact question.
- Use bullets or headings only when useful.
- {length_instructions[answer_length]}
- Return the answer only, without repeating the question.

STUDY MATERIAL:
{source_text}

QUESTION:
{question['question_text']}
"""

        answer_text, gemini_error = ask_gemini(prompt)

        if gemini_error:
            return respond_error(gemini_error, 502, question["set_id"])

        if not answer_text or not answer_text.strip():
            return respond_error("The AI returned an empty answer. Please try again.", 502, question["set_id"])

        save_connection = get_db_connection()

        if save_connection is None:
            return respond_error("The answer was generated but could not be saved.", 500, question["set_id"])

        save_cursor = None
        try:
            save_cursor = save_connection.cursor()
            save_cursor.execute(
                """
                INSERT IGNORE INTO important_question_answers
                    (item_id, answer_length, answer_text)
                VALUES (%s, %s, %s)
                """,
                (item_id, answer_length, answer_text.strip())
            )
            save_connection.commit()

            if save_cursor.rowcount == 1:
                message = "Answer generated and saved successfully."
            else:
                message = "An answer at this length is already saved."
                if is_ajax:
                    return jsonify(success=False, message=message), 409
                flash(message, "info")
                return redirect(url_for("questions", open_set=question["set_id"]))

        except Exception as e:
            save_connection.rollback()
            print("Individual question answer save error:", e)
            return respond_error("The answer was generated but could not be saved.", 500, question["set_id"])
        finally:
            if save_cursor:
                save_cursor.close()
            save_connection.close()

        if is_ajax:
            return jsonify(
                success=True,
                message=message,
                answer_text=answer_text.strip(),
                answer_length=answer_length
            )

        flash(message, "success")
        return redirect(url_for("questions", open_set=question["set_id"]))

    except Exception as e:
        print("Individual question answer error:", e)
        return respond_error("Unable to generate an answer right now. Please try again.", 500, question["set_id"])


# ============================================================
# AI TUTOR ROUTE
# ============================================================

@app.route("/ask-question", methods=["GET", "POST"])
def ask_question():

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    user_id = session["user_id"]
    material_id = material["material_id"]

    cache_key = (user_id, material_id)

    pdf_name = (
        material.get("original_filename")
        or material["filename"]
    )

    # --------------------------------------------------------
    # LOAD CONVERSATIONS AND SELECTED CHAT
    # --------------------------------------------------------

    def load_chat_data(requested_id=None):

        connection = get_db_connection()

        if connection is None:
            return None, None, None

        try:

            cursor = connection.cursor(dictionary=True)

            # Get all conversations belonging to this user
            # and the currently selected PDF.
            cursor.execute(
                """
                SELECT tc.conversation_id,
                       tc.title,
                       tc.created_at,
                       tc.updated_at
                FROM tutor_conversations tc
                INNER JOIN study_materials sm
                    ON tc.material_id = sm.material_id
                WHERE tc.material_id = %s
                AND sm.user_id = %s
                ORDER BY tc.updated_at DESC,
                         tc.conversation_id DESC
                """,
                (material_id, user_id)
            )

            conversations = cursor.fetchall()

            # Select the requested conversation
            active_id = None

            if requested_id is not None:

                for chat in conversations:

                    if chat["conversation_id"] == requested_id:
                        active_id = requested_id
                        break

                if active_id is None:

                    cursor.close()
                    connection.close()

                    return None, None, None

            elif conversations:

                active_id = conversations[0]["conversation_id"]

            # Create a new conversation if none exists
            if active_id is None:

                cursor.execute(
                    """
                    INSERT INTO tutor_conversations
                    (material_id, title)
                    VALUES (%s, %s)
                    """,
                    (material_id, "New Chat")
                )

                active_id = cursor.lastrowid

                connection.commit()

                # Reload conversation list
                cursor.execute(
                    """
                    SELECT tc.conversation_id,
                           tc.title,
                           tc.created_at,
                           tc.updated_at
                    FROM tutor_conversations tc
                    INNER JOIN study_materials sm
                        ON tc.material_id = sm.material_id
                    WHERE tc.material_id = %s
                    AND sm.user_id = %s
                    ORDER BY tc.updated_at DESC,
                             tc.conversation_id DESC
                    """,
                    (material_id, user_id)
                )

                conversations = cursor.fetchall()

            # Load messages from the selected conversation
            cursor.execute(
                """
                SELECT tutor_id,
                       question,
                       answer,
                       asked_at
                FROM tutor_history
                WHERE material_id = %s
                AND conversation_id = %s
                ORDER BY tutor_id ASC
                """,
                (material_id, active_id)
            )

            history = cursor.fetchall()

            cursor.close()
            connection.close()

            return conversations, active_id, history

        except Exception as e:

            print("AI Tutor conversation loading error:", e)

            connection.rollback()
            connection.close()

            return None, None, None

    # --------------------------------------------------------
    # LOAD CURRENT CONVERSATION
    # --------------------------------------------------------

    if request.method == "POST":

        requested_id = request.form.get("conversation_id")

    else:

        requested_id = request.args.get("conversation_id")

    if requested_id:

        try:
            requested_id = int(requested_id)

        except (ValueError, TypeError):

            flash("Invalid conversation.")
            return redirect(url_for("ask_question"))

    conversations, active_id, history = load_chat_data(
        requested_id
    )

    if conversations is None:

        flash("Unable to load this conversation.", "tutor")
        return redirect(url_for("ask_question"))

    # Helper to render the AI Tutor page
    def render_tutor_page():

        return render_template(
            "ask_question.html",
            current_pdf=pdf_name,
            history=history,
            conversations=conversations,
            active_conversation_id=active_id
        )

    # Display chat without generating an answer
    if request.method == "GET":
        return render_tutor_page()

    # --------------------------------------------------------
    # GET STUDENT QUESTION
    # --------------------------------------------------------

    question = request.form.get(
        "question", ""
    ).strip()

    if not question:

        flash("Please enter a question.", "tutor")
        return render_tutor_page()

    # --------------------------------------------------------
    # GET EXTRACTED PDF TEXT
    # --------------------------------------------------------

    text = get_current_pdf_text()

    if not text:

        flash(
            "The PDF could not be read. "
            "Please upload a readable PDF.",
            "tutor"
        )

        return render_tutor_page()

    pages = pdf_pages_cache.get(cache_key)

    if not pages:

        flash(
            "The extracted PDF pages could not be found. "
            "Please try again.",
            "tutor"
        )

        return render_tutor_page()

    # --------------------------------------------------------
    # PREPARE PREVIOUS CONVERSATION
    # --------------------------------------------------------

    previous_conversation = ""

    for chat in history[-6:]:

        previous_conversation += f"""
Student: {chat["question"]}

AI Tutor: {chat["answer"]}

"""

    if not previous_conversation:
        previous_conversation = "No previous conversation."

    # Include previous topic for follow-up questions
    search_question = question

    if history:

        last_question = history[-1]["question"]

        search_question = (
            last_question + " " + question
        )

    # --------------------------------------------------------
    # FIND RELEVANT PDF PAGES
    # --------------------------------------------------------

    relevant_pages = find_relevant_pages(
        search_question,
        pages,
        max_pages=6
    )

    if not relevant_pages:

        flash(
            "No relevant information was found "
            "in the uploaded study material.",
            "tutor"
        )

        return render_tutor_page()

    # Prepare selected PDF content with page numbers
    relevant_text = ""

    for page in relevant_pages:

        relevant_text += f"""

--- PDF PAGE {page["page_number"]} ---

{page["text"]}

"""

    # --------------------------------------------------------
    # AI TUTOR PROMPT
    # --------------------------------------------------------

    prompt = f"""
You are a careful and helpful college study tutor.

Answer the student's question using ONLY the supplied
relevant pages from the uploaded PDF.

SOURCE ACCURACY RULES:

1. Treat the supplied PDF pages as the only source
   of factual information.

2. Do not use outside knowledge to fill missing information.

3. Do not invent definitions, examples, properties or facts.

4. Preserve the original meaning of the PDF.

5. Carefully check the relevant information before answering.

6. If two definitions overlap or appear inconsistent,
   clearly explain the issue.

7. Do not silently correct errors in the PDF.

8. Do not present information that is not found in the
   supplied pages as if it came from the PDF.

9. If the PDF does not provide enough information,
   clearly say:
   "This information is not available in the uploaded
   study material."

10. Previous AI answers are conversation context only.
    They are not factual sources.

11. Use previous conversation to understand follow-up
    questions, but verify factual information using
    the supplied PDF pages.

12. If the relevant information may be on another page
    that has not been supplied, say that the available
    material is insufficient rather than guessing.

ANSWER STYLE:

13. Use simple, student-friendly language.

14. Keep answers focused and exam-friendly.

15. Explain difficult concepts step by step when necessary.

16. Use tables for comparison questions when appropriate.

17. Explain different types separately using bullet points.

18. Avoid unnecessary introductions and repetition.

19. Keep answers reasonably short.

FORMATTING:

20. Use clean Markdown.

21. Use headings only when useful.

22. Do not use HTML.

PREVIOUS CONVERSATION:

{previous_conversation}

RELEVANT PDF PAGES:

{relevant_text}

CURRENT STUDENT QUESTION:

{question}

Answer the current question carefully.
Use only the supplied PDF pages for factual claims.
Clearly identify unclear or incomplete information.
"""

    # --------------------------------------------------------
    # GENERATE AI ANSWER
    # --------------------------------------------------------

    answer, error_message = ask_gemini(prompt)

    print("AI TUTOR ANSWER:", repr(answer))
    print("AI TUTOR ERROR:", repr(error_message))


    if error_message:

        flash(error_message, "tutor")
        return redirect(
            url_for(
                "ask_question",
                conversation_id=active_id
            )
        )

    # --------------------------------------------------------
    # SAVE QUESTION AND ANSWER PERMANENTLY
    # --------------------------------------------------------

    print("TUTOR SAVE CHECK")
    print("Active conversation ID:", active_id)
    print("Material ID:", material_id)
    print("Question:", question)

    connection = get_db_connection()

    if connection is None:

        flash(
            "Your answer was generated, but could not be saved.",
            "tutor"
        )

        return render_tutor_page()

    try:

        cursor = connection.cursor()

        cursor.execute(
            """
            INSERT INTO tutor_history
            (material_id, conversation_id, question, answer)
            VALUES (%s, %s, %s, %s)
            """,
            (
                material_id,
                active_id,
                question,
                answer
            )
        )

        cursor.execute(
            """
            UPDATE tutor_conversations
            SET title = CASE
                WHEN title = 'New Chat'
                THEN %s
                ELSE title
            END,
            updated_at = CURRENT_TIMESTAMP
            WHERE conversation_id = %s
            AND material_id = %s
            """,
            (
                question[:60],
                active_id,
                material_id
            )
        )

        connection.commit()

        cursor.close()
        connection.close()

    except Exception as e:

        print("Tutor history database error:", e)

        connection.rollback()
        connection.close()

        flash(
            "Your answer was generated, but could not be saved.",
            "tutor"
        )

        return render_tutor_page()

    # --------------------------------------------------------
    # UPDATE AI TUTOR PROGRESS
    # --------------------------------------------------------

    progress_connection = get_db_connection()

    if progress_connection:

        progress_cursor = progress_connection.cursor()

        try:

            progress_cursor.execute(
                """
                INSERT INTO material_progress
                    (material_id, tutor_activity)
                VALUES (%s, 1)
                ON DUPLICATE KEY UPDATE
                    tutor_activity = tutor_activity + 1
                """,
                (material_id,)
            )

            progress_connection.commit()

        except Exception as e:

            print("Tutor progress error:", e)
            progress_connection.rollback()

        finally:

            progress_cursor.close()
            progress_connection.close()

    # --------------------------------------------------------
    # REDIRECT TO THE SAME CONVERSATION
    # --------------------------------------------------------

    return redirect(
        url_for(
            "ask_question",
            conversation_id=active_id
        )
    )


# ============================================================
# CREATE NEW AI TUTOR CHAT
# ============================================================

@app.route("/new-tutor-chat", methods=["POST"])
def new_tutor_chat():

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    material_id = material["material_id"]
    user_id = session["user_id"]

    action = request.form.get("action")
    current_id = request.form.get("conversation_id")

    if action not in ("keep", "discard"):
        flash("Invalid new chat option.", "tutor")
        return redirect(url_for("ask_question"))

    try:
        current_id = int(current_id)
    except (ValueError, TypeError):
        flash("Invalid conversation.", "tutor")
        return redirect(url_for("ask_question"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.", "tutor")
        return redirect(url_for("ask_question"))

    try:

        cursor = connection.cursor()

        # Verify that the current conversation belongs
        # to this user and the selected PDF.
        cursor.execute(
            """
            SELECT tc.conversation_id
            FROM tutor_conversations tc
            INNER JOIN study_materials sm
                ON tc.material_id = sm.material_id
            WHERE tc.conversation_id = %s
            AND tc.material_id = %s
            AND sm.user_id = %s
            """,
            (current_id, material_id, user_id)
        )

        if not cursor.fetchone():
            connection.rollback()
            cursor.close()
            connection.close()

            flash("Conversation not found.", "tutor")
            return redirect(url_for("ask_question"))

        # Discard the current conversation only when requested.
        if action == "discard":

            cursor.execute(
                """
                DELETE FROM tutor_conversations
                WHERE conversation_id = %s
                AND material_id = %s
                """,
                (current_id, material_id)
            )

        # Create the new conversation.
        cursor.execute(
            """
            INSERT INTO tutor_conversations
            (material_id, title)
            VALUES (%s, %s)
            """,
            (material_id, "New Chat")
        )

        new_conversation_id = cursor.lastrowid

        connection.commit()

        cursor.close()
        connection.close()

        return redirect(
            url_for(
                "ask_question",
                conversation_id=new_conversation_id
            )
        )

    except Exception as e:

        print("New tutor chat error:", e)

        connection.rollback()
        connection.close()

        flash("Unable to create a new conversation.", "tutor")
        return redirect(url_for("ask_question"))


# ============================================================
# RENAME AI TUTOR CHAT
# ============================================================

@app.route(
    "/rename-tutor-chat/<int:conversation_id>",
    methods=["POST"]
)
def rename_tutor_chat(conversation_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    new_title = request.form.get("title", "").strip()

    if not new_title:
        flash("Chat title cannot be empty.", "tutor")
        return redirect(url_for("ask_question"))

    if len(new_title) > 255:
        flash("Chat title must be 255 characters or fewer.", "tutor")
        return redirect(url_for("ask_question"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.", "tutor")
        return redirect(url_for("ask_question"))

    try:

        cursor = connection.cursor()

        cursor.execute(
            """
            UPDATE tutor_conversations tc
            INNER JOIN study_materials sm
                ON tc.material_id = sm.material_id
            SET tc.title = %s
            WHERE tc.conversation_id = %s
            AND tc.material_id = %s
            AND sm.user_id = %s
            """,
            (
                new_title,
                conversation_id,
                material["material_id"],
                session["user_id"]
            )
        )

        if cursor.rowcount == 0:

            connection.rollback()
            cursor.close()
            connection.close()

            flash("Conversation not found.", "tutor")
            return redirect(url_for("ask_question"))

        connection.commit()

        cursor.close()
        connection.close()

        flash("Chat renamed successfully.", "tutor")

    except Exception as e:

        print("Rename tutor chat error:", e)

        connection.rollback()
        connection.close()

        flash("Unable to rename this conversation.", "tutor")

    return redirect(
        url_for(
            "ask_question",
            conversation_id=conversation_id
        )
    )


# ============================================================
# DELETE AI TUTOR CHAT
# ============================================================

@app.route(
    "/delete-tutor-chat/<int:conversation_id>",
    methods=["POST"]
)
def delete_tutor_chat(conversation_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.", "tutor")
        return redirect(url_for("ask_question"))

    try:

        cursor = connection.cursor()

        cursor.execute(
            """
            DELETE tc
            FROM tutor_conversations tc
            INNER JOIN study_materials sm
                ON tc.material_id = sm.material_id
            WHERE tc.conversation_id = %s
            AND tc.material_id = %s
            AND sm.user_id = %s
            """,
            (
                conversation_id,
                material["material_id"],
                session["user_id"]
            )
        )

        if cursor.rowcount == 0:

            connection.rollback()
            cursor.close()
            connection.close()

            flash("Conversation not found.", "tutor")
            return redirect(url_for("ask_question"))

        connection.commit()

        cursor.close()
        connection.close()

        flash("Conversation deleted successfully.", "tutor")

    except Exception as e:

        print("Delete tutor chat error:", e)

        connection.rollback()
        connection.close()

        flash("Unable to delete this conversation.", "tutor")

    return redirect(url_for("ask_question"))


# ============================================================
# GENERATE QUIZ
# ============================================================

@app.route("/quiz", methods=["GET", "POST"])
def quiz():

    if "user_id" not in session:
        return redirect(url_for("login"))

    material = get_active_material()

    if not material:
        flash("Please select a PDF first.")
        return redirect(url_for("dashboard"))

    user_id = session["user_id"]
    material_id = material["material_id"]

    pdf_name = (
        material.get("original_filename")
        or material["filename"]
    )

    # --------------------------------------------------------
    # GET QUIZ SETTINGS + QUIZ HISTORY
    # --------------------------------------------------------

    if request.method == "GET":

        source = request.args.get("source")

        if source == "dashboard":
            session["feature_return_url"] = url_for("dashboard")

        elif not session.get("feature_return_url"):
            session["feature_return_url"] = url_for("dashboard")

        return_url = session.get(
            "feature_return_url",
            url_for("dashboard")
        )

        quiz_history = []

        connection = get_db_connection()

        if connection:

            cursor = None

            try:
                cursor = connection.cursor()

                cursor.execute(
                    """
                    SELECT
                        qa.attempt_id,
                        qa.score,
                        qa.total_questions,
                        qa.attempted_at,
                        qa.difficulty
                    FROM quiz_attempts qa
                    INNER JOIN study_materials sm
                        ON qa.material_id = sm.material_id
                    WHERE qa.material_id = %s
                      AND sm.user_id = %s
                    ORDER BY qa.attempted_at DESC,
                             qa.attempt_id DESC
                    LIMIT 10
                    """,
                    (material_id, user_id)
                )

                quiz_history = cursor.fetchall()

            except Exception as e:
                print("Quiz history error:", e)

            finally:
                if cursor:
                    cursor.close()

                connection.close()

        return render_template(
            "quiz.html",
            current_pdf=pdf_name,
            return_url=return_url,
            quiz_history=quiz_history
        )

    # --------------------------------------------------------
    # RETAKE THE SAME QUIZ
    # --------------------------------------------------------

    if request.form.get("action") == "retake":

        cache_key = (user_id, material_id)

        questions = quiz_cache.get(cache_key)

        if not questions:
            flash(
                "Quiz session expired. Please generate a new quiz."
            )
            return redirect(url_for("quiz"))

        difficulty = request.form.get(
            "difficulty",
            "medium"
        )

        if difficulty not in ["easy", "medium", "hard"]:
            difficulty = "medium"

        return render_template(
            "quiz.html",
            current_pdf=pdf_name,
            questions=questions,
            difficulty=difficulty,
            num_questions=len(questions),
            return_url=session.get(
                "feature_return_url",
                url_for("dashboard")
            )
        )

    # --------------------------------------------------------
    # CHECK QUIZ ANSWERS
    # --------------------------------------------------------

    if request.form.get("action") == "submit":

        cache_key = (user_id, material_id)

        questions = quiz_cache.get(cache_key)

        if not questions:
            flash(
                "Quiz session expired. Please generate a new quiz."
            )
            return redirect(url_for("quiz"))

        score = 0
        selected_answers = []

        for index, question in enumerate(questions):

            selected_answer = request.form.get(
                f"answer_{index}"
            )

            if (
                selected_answer is not None
                and selected_answer.isdigit()
            ):
                selected_answer = int(selected_answer)

                if selected_answer not in range(
                    len(question["options"])
                ):
                    selected_answer = None

            else:
                selected_answer = None

            selected_answers.append(selected_answer)

            if selected_answer == question["answer"]:
                score += 1

        # ----------------------------------------------------
        # VALIDATE DIFFICULTY
        # ----------------------------------------------------

        difficulty = request.form.get(
            "difficulty",
            "medium"
        )

        if difficulty not in ["easy", "medium", "hard"]:
            difficulty = "medium"

        # ----------------------------------------------------
        # SAVE QUIZ ATTEMPT
        # ----------------------------------------------------

        connection = get_db_connection()

        if connection is None:
            flash("Unable to save your quiz result.")
            return redirect(url_for("quiz"))

        cursor = None

        try:
            cursor = connection.cursor()

            cursor.execute(
                """
                INSERT INTO quiz_attempts
                (
                    material_id,
                    score,
                    total_questions,
                    difficulty
                )
                VALUES (%s, %s, %s, %s)
                """,
                (
                    material_id,
                    score,
                    len(questions),
                    difficulty
                )
            )

            connection.commit()

        except Exception as e:

            print("Quiz result save error:", e)

            connection.rollback()

            flash("Unable to save your quiz result.")
            return redirect(url_for("quiz"))

        finally:

            if cursor:
                cursor.close()

            connection.close()

        # IMPORTANT:
        # Keep quiz_cache so the user can retake the same quiz.

        return render_template(
            "quiz.html",
            current_pdf=pdf_name,
            questions=questions,
            score=score,
            selected_answers=selected_answers,
            result=True,
            difficulty=difficulty,
            return_url=session.get(
                "feature_return_url",
                url_for("dashboard")
            )
        )

    # --------------------------------------------------------
    # GET QUIZ SETTINGS VALUES
    # --------------------------------------------------------

    num_questions = request.form.get(
        "num_questions",
        "10"
    )

    difficulty = request.form.get(
        "difficulty",
        "medium"
    )

    if num_questions not in ["5", "10", "15", "20"]:
        num_questions = "10"

    if difficulty not in ["easy", "medium", "hard"]:
        difficulty = "medium"

    # --------------------------------------------------------
    # READ PDF TEXT
    # --------------------------------------------------------

    text = get_current_pdf_text()

    if not text:
        flash(
            "The PDF could not be read. Please upload a readable PDF."
        )
        return redirect(url_for("quiz"))

    # --------------------------------------------------------
    # GENERATE MCQ QUESTIONS
    # --------------------------------------------------------

    prompt = f"""
You are StudyMate AI, an exam quiz generator.

Create exactly {num_questions} multiple-choice questions
from the study material below.

Difficulty level: {difficulty}

Rules:
1. Use only information from the study material.
2. Each question must have exactly four options.
3. Only one option must be correct.
4. Keep questions clear and student-friendly.
5. Do not include information outside the PDF.
6. Return ONLY valid JSON in this exact format:

{{
    "questions": [
        {{
            "question": "Question text",
            "options": [
                "Option A",
                "Option B",
                "Option C",
                "Option D"
            ],
            "answer": 0,
            "explanation": "Short explanation"
        }}
    ]
}}

The answer must be the option number: 0, 1, 2, or 3.

Study Material:
{text}
"""

    quiz_text, error_message = ask_gemini(prompt)

    if error_message:
        flash(error_message)
        return redirect(url_for("quiz"))

    # --------------------------------------------------------
    # CONVERT GEMINI RESPONSE TO JSON
    # --------------------------------------------------------

    try:

        quiz_data = json.loads(quiz_text)

        questions = quiz_data["questions"]

        if len(questions) != int(num_questions):
            raise ValueError(
                "Incorrect number of questions."
            )

        for question in questions:

            if (
                not isinstance(question.get("question"), str)
                or not isinstance(question.get("options"), list)
                or len(question["options"]) != 4
                or not isinstance(question.get("answer"), int)
                or isinstance(question.get("answer"), bool)
                or question.get("answer") not in [0, 1, 2, 3]
                or not isinstance(question.get("explanation"), str)
            ):
                raise ValueError("Invalid quiz format.")

    except (
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError
    ):

        flash("Quiz generation failed. Please try again.")
        return redirect(url_for("quiz"))

    # --------------------------------------------------------
    # STORE QUESTIONS IN CACHE
    # --------------------------------------------------------

    quiz_cache[(user_id, material_id)] = questions

    # --------------------------------------------------------
    # DISPLAY QUIZ QUESTIONS
    # --------------------------------------------------------

    return render_template(
        "quiz.html",
        current_pdf=pdf_name,
        questions=questions,
        difficulty=difficulty,
        num_questions=num_questions,
        return_url=session.get(
            "feature_return_url",
            url_for("dashboard")
        )
    )


# ============================================================
# MY PROGRESS
# ============================================================

@app.route("/my-progress")
def my_progress():

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]

    # Preserve the original dashboard PDF selection.
    if "progress_original_material_id" not in session:
        session["progress_original_material_id"] = (
            session.get("active_material_id")
        )

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("dashboard"))

    try:

        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                sm.material_id,

                COALESCE(sm.original_filename, sm.filename)
                    AS material_name,

                sm.uploaded_at,

                (
                    SELECT COUNT(DISTINCT ss.summary_mode)
                    FROM study_summaries ss
                    WHERE ss.material_id = sm.material_id
                      AND ss.summary_mode IN ('short', 'medium', 'long')
                ) AS summary_count,

                (
                    SELECT COUNT(*)
                    FROM important_question_sets iqs
                    WHERE iqs.material_id = sm.material_id
                ) AS questions_count,

                (
                    SELECT COUNT(*)
                    FROM tutor_history th
                    WHERE th.material_id = sm.material_id
                ) AS tutor_activity,

                (
                    SELECT COUNT(*)
                    FROM quiz_attempts qa
                    WHERE qa.material_id = sm.material_id
                ) AS quiz_attempts,

                COALESCE(
                    (
                        SELECT ROUND(
                            AVG(
                                (qa.score / NULLIF(qa.total_questions, 0)) * 100
                            ),
                            1
                        )
                        FROM quiz_attempts qa
                        WHERE qa.material_id = sm.material_id
                    ),
                    0
                ) AS average_quiz_score

            FROM study_materials sm

            WHERE sm.user_id = %s

            ORDER BY sm.uploaded_at DESC
            """,
            (user_id,)
        )

        materials = cursor.fetchall()

        cursor.close()
        connection.close()

        return render_template(
            "my_progress.html",
            materials=materials
        )

    except Exception as e:

        print("My Progress error:", e)

        connection.close()

        flash("Unable to load your progress.")
        return redirect(url_for("dashboard"))

# ============================================================
# DETAILED PROGRESS REPORT
# ============================================================

@app.route("/progress-report/<int:material_id>")
def progress_report(material_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    user_id = session["user_id"]

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("my_progress"))

    try:

        cursor = connection.cursor(dictionary=True)

        # GET THE SELECTED PDF AND ITS PROGRESS
        cursor.execute(
            """
            SELECT
                sm.material_id,

                COALESCE(sm.original_filename, sm.filename)
                    AS material_name,

                sm.uploaded_at,

                (
                    SELECT COUNT(DISTINCT ss.summary_mode)
                    FROM study_summaries ss
                    WHERE ss.material_id = sm.material_id
                      AND ss.summary_mode IN ('short', 'medium', 'long')
                ) AS summary_count,

                (
                    SELECT COUNT(*)
                    FROM important_question_sets iqs
                    WHERE iqs.material_id = sm.material_id
                ) AS questions_count,

                (
                    SELECT COUNT(*)
                    FROM tutor_history th
                    WHERE th.material_id = sm.material_id
                ) AS tutor_activity,

                (
                    SELECT COUNT(*)
                    FROM quiz_attempts qa
                    WHERE qa.material_id = sm.material_id
                ) AS quiz_attempts,

                COALESCE(
                    (
                        SELECT ROUND(
                            AVG(
                                (qa.score / NULLIF(qa.total_questions, 0)) * 100
                            ),
                            1
                        )
                        FROM quiz_attempts qa
                        WHERE qa.material_id = sm.material_id
                    ),
                    0
                ) AS average_quiz_score

            FROM study_materials sm

            WHERE sm.material_id = %s
              AND sm.user_id = %s
            """,
            (material_id, user_id)
        )

        material = cursor.fetchone()

        if not material:

            cursor.close()
            connection.close()

            flash("Study material not found.")
            return redirect(url_for("my_progress"))

        # GET QUIZ ATTEMPT HISTORY FOR THIS PDF
        cursor.execute(
            """
            SELECT
                attempt_id,
                score,
                total_questions,
                attempted_at

            FROM quiz_attempts

            WHERE material_id = %s

            ORDER BY attempted_at DESC
            """,
            (material_id,)
        )

        quiz_history = cursor.fetchall()

        cursor.close()
        connection.close()

        # SET BACK DESTINATION
        back_url = (
            url_for("dashboard")
            if request.args.get("source") == "dashboard"
            else url_for("my_progress")
        )

        return render_template(
            "progress_report.html",
            material=material,
            quiz_history=quiz_history,
            back_url=back_url
        )

    except Exception as e:

        print("Detailed Progress Report error:", e)

        connection.close()

        flash("Unable to load the detailed progress report.")
        return redirect(url_for("my_progress"))


# ============================================================
# OPEN STUDY FEATURE FROM DETAILED PROGRESS REPORT
# ============================================================

@app.route(
    "/open-progress-material/<int:material_id>/<feature>",
    methods=["POST"]
)
def open_progress_material(material_id, feature):

    if "user_id" not in session:
        return redirect(url_for("login"))

    feature_routes = {
        "summary": "summary",
        "questions": "questions",
        "tutor": "ask_question",
        "quiz": "quiz"
    }

    if feature not in feature_routes:
        flash("Invalid study feature.")
        return redirect(url_for("my_progress"))

    connection = get_db_connection()

    if connection is None:
        flash("Unable to connect to the database.")
        return redirect(url_for("my_progress"))

    try:

        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT material_id
            FROM study_materials
            WHERE material_id = %s
            AND user_id = %s
            """,
            (material_id, session["user_id"])
        )

        material = cursor.fetchone()

        cursor.close()
        connection.close()

        if not material:
            flash("Study material not found.")
            return redirect(url_for("my_progress"))

        session["active_material_id"] = material_id

        # Return to this PDF's Detailed Progress Report.
        session["feature_return_url"] = url_for(
            "progress_report",
            material_id=material_id
        )

        return redirect(url_for(feature_routes[feature]))

    except Exception as e:

        print("Open progress material error:", e)

        if connection.is_connected():
            connection.close()

        flash("Unable to open this study material.")
        return redirect(url_for("my_progress"))



# ============================================================
# RUN APPLICATION
# ============================================================

if __name__ == "__main__":

    app.run(
        debug=True
    )
    