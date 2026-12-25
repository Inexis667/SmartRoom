import io
import os
import re
import secrets
import sqlite3
import tempfile
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, abort, session, send_file
from werkzeug.security import generate_password_hash, check_password_hash

import database
from database import init_db, get_connection

app = Flask(__name__)
# Ключ сессий: из переменной окружения SECRET_KEY, иначе случайный при каждом запуске
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
init_db()

# --- ПАРОЛЬ АДМИНИСТРАТОРА ---
# Логин: admin
# Пароль задаётся переменной окружения ADMIN_PASSWORD (без неё — admin123)
ADMIN_LOGIN = "admin"
ADMIN_PASSWORD_HASH = generate_password_hash(os.environ.get("ADMIN_PASSWORD") or "admin123")


# Проверка: если в сессии нет ключа admin, значит пользователь — гость
@app.context_processor
def inject_readonly():
    is_admin = session.get('is_admin', False)
    return dict(is_readonly=not is_admin)


# Блокировка POST-запросов, если пользователь не авторизован
@app.before_request
def restrict_access():
    # Пропускаем страницы входа/выхода и статические файлы
    if request.path.startswith('/static/') or request.path in ['/login', '/logout']:
        return

    # Если это не админ и запрос на изменение (POST) — запрещаем
    if not session.get('is_admin') and request.method == "POST":
        abort(403, description="Вы не авторизованы. Войдите как администратор.")


# --- АВТОРИЗАЦИЯ ---
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if username == ADMIN_LOGIN and check_password_hash(ADMIN_PASSWORD_HASH, password):
            session['is_admin'] = True
            return redirect(url_for("index"))
        else:
            return "Неверный логин или пароль", 403

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop('is_admin', None)
    return redirect(url_for("index"))

@app.template_filter('to_date_weekday')
def to_date_weekday(date_str):
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        return dt.weekday()
    except Exception:
        return 0


@app.errorhandler(400)
def handle_bad_request(e):
    return render_template("error.html", message=e.description), 400


@app.route("/")
def index():
    with get_connection() as db:
        rooms_count = db.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        groups_count = db.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
        teachers_count = db.execute("SELECT COUNT(*) FROM teachers").fetchone()[0]
    return render_template(
        "index.html",
        rooms_count=rooms_count,
        groups_count=groups_count,
        teachers_count=teachers_count,
    )


# --- УПРАВЛЕНИЕ АУДИТОРИЯМИ ---

def group_by_floor(rooms):
    """Этаж — первая цифра номера. Названия без цифры ("зал", "НВП") идут в "Другие"."""
    floors = {}
    for room in rooms:
        first = room["name"][:1]
        floors.setdefault(int(first) if first.isdecimal() else 99, []).append(room)
    return [("Другие" if n == 99 else f"{n} этаж", floors[n]) for n in sorted(floors)]


@app.route("/rooms")
def rooms():
    search = request.args.get("search", "").strip()
    floor_filter = request.args.get("floor", "")
    if not floor_filter.isdecimal():
        floor_filter = ""

    with get_connection() as db:
        query = "SELECT * FROM rooms WHERE 1=1"
        params = []

        if search:
            query += " AND name LIKE ?"
            params.append(f"%{search}%")

        if floor_filter:
            query += " AND CAST(SUBSTR(name, 1, 1) AS INTEGER) = ?"
            params.append(int(floor_filter))

        query += " ORDER BY name"

        all_rooms = db.execute(query, params).fetchall()

    return render_template("rooms.html", rooms=all_rooms, floors=group_by_floor(all_rooms),
                           search=search, current_floor=floor_filter)


@app.route("/rooms/add", methods=["POST"])
def add_room():
    name = request.form.get("name", "").strip()
    has_board = 1 if request.form.get("has_board") == "on" else 0
    has_projector = 1 if request.form.get("has_projector") == "on" else 0
    has_computers = 1 if request.form.get("has_computers") == "on" else 0

    try:
        capacity = int(request.form.get("capacity", "0"))
    except ValueError:
        return "Вместимость должна быть числом.", 400

    if not name or capacity <= 0:
        return "Проверьте введённые данные.", 400

    with get_connection() as db:
        try:
            db.execute(
                "INSERT INTO rooms (name, capacity, has_board, has_projector, has_computers) VALUES (?, ?, ?, ?, ?)",
                (name, capacity, has_board, has_projector, has_computers)
            )
        except sqlite3.IntegrityError:
            return "Аудитория с таким номером уже существует.", 400

    return redirect(url_for("rooms"))

@app.route("/rooms/delete/<int:room_id>", methods=["POST"])
def delete_room(room_id):
    with get_connection() as db:
        # Схему аудитории не удаляем вместе с аудиторией, чтобы она не пропала случайно
        seats_count = db.execute("SELECT COUNT(*) FROM seats WHERE room_id = ?", (room_id,)).fetchone()[0]
        if seats_count:
            abort(400, description=f"У аудитории есть схема (объектов: {seats_count}). "
                                   "Чтобы она не пропала, удаление запрещено. Сначала очистите схему в конструкторе.")
        # Занятия не удаляем: переносим их в аудиторию "Не указана"
        if db.execute("SELECT 1 FROM lessons WHERE room_id = ?", (room_id,)).fetchone():
            db.execute("INSERT OR IGNORE INTO rooms (name, capacity) VALUES ('Не указана', 30)")
            spare_id = db.execute("SELECT id FROM rooms WHERE name = 'Не указана'").fetchone()[0]
            if spare_id == room_id:
                abort(400, description='Это служебная аудитория для занятий без кабинета. Пока в ней есть занятия, удалить её нельзя.')
            db.execute("UPDATE lessons SET room_id = ? WHERE room_id = ?", (spare_id, room_id))

        db.execute("DELETE FROM rooms WHERE id = ?", (room_id,))
    return redirect(url_for("rooms"))


@app.route("/rooms/edit/<int:room_id>", methods=["GET"])
def edit_room(room_id):
    with get_connection() as db:
        room = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if not room:
        return "Аудитория не найдена", 404
    return render_template("room_edit.html", room=room)


@app.route("/rooms/edit/<int:room_id>", methods=["POST"])
def update_room(room_id):
    name = request.form.get("name", "").strip()
    has_board = 1 if request.form.get("has_board") == "on" else 0
    has_projector = 1 if request.form.get("has_projector") == "on" else 0
    has_computers = 1 if request.form.get("has_computers") == "on" else 0

    try:
        capacity = int(request.form.get("capacity", "0"))
    except ValueError:
        return "Вместимость должна быть числом.", 400

    if not name or capacity <= 0:
        return "Проверьте введённые данные.", 400

    with get_connection() as db:
        try:
            db.execute("""
                UPDATE rooms 
                SET name = ?, capacity = ?, has_board = ?, has_projector = ?, has_computers = ?
                WHERE id = ?
            """, (name, capacity, has_board, has_projector, has_computers, room_id))
        except sqlite3.IntegrityError:
            return "Аудитория с таким номером уже существует.", 400

    return redirect(url_for("rooms"))


@app.route("/rooms/<int:room_id>/view")
def view_room(room_id):
    with get_connection() as db:
        room = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if not room:
            return "Аудитория не найдена", 404

        seats_rows = db.execute("SELECT * FROM seats WHERE room_id = ? ORDER BY id", (room_id,)).fetchall()

        seats = []
        for row in seats_rows:
            seats.append({
                "id": row["id"],
                "seat_number": row["seat_number"],
                "type": row["type"],
                "pos_x": row["pos_x"],
                "pos_y": row["pos_y"],
                "has_socket": row["has_socket"],
                "is_computer": row["is_computer"],
                "pos_z": row["pos_z"] if "pos_z" in row.keys() else 0,
                "rotation": row["rotation"] if "rotation" in row.keys() else 0
            })

    return render_template("room_view.html", room=room, seats=seats)


@app.route("/rooms/<int:room_id>/seats/save", methods=["POST"])
def save_seats(room_id):
    data = request.get_json(silent=True)
    # Сначала полностью разбираем данные, и только потом трогаем старую схему
    try:
        if not isinstance(data, list):
            raise TypeError
        rows = [(room_id, str(item["number"]), str(item["type"]),
                 float(item["x"]), float(item["y"]), float(item.get("z", 0)),
                 float(item.get("rotation", 0)),
                 int(bool(item.get("has_socket"))), int(bool(item.get("is_computer"))))
                for item in data]
    except (KeyError, TypeError, ValueError, AttributeError):
        return {"status": "error", "message": "Неверные данные схемы"}, 400

    with get_connection() as db:
        if not db.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone():
            return {"status": "error", "message": "Аудитория не найдена"}, 404
        db.execute("DELETE FROM seats WHERE room_id = ?", (room_id,))
        db.executemany("""
            INSERT INTO seats (room_id, seat_number, type, pos_x, pos_y, pos_z, rotation, has_socket, is_computer)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)

    return {"status": "ok"}

@app.route("/rooms/<int:room_id>/seats/edit")
def edit_seats(room_id):
    with get_connection() as db:
        room = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if not room:
            return "Аудитория не найдена", 404
        seats = db.execute("SELECT * FROM seats WHERE room_id = ? ORDER BY id", (room_id,)).fetchall()
    return render_template("room_seats_edit.html", room=room, seats=seats)


@app.route("/rooms/<int:room_id>/seats/add", methods=["POST"])
def add_seat(room_id):
    seat_number = request.form.get("seat_number", "").strip()
    has_socket = 1 if request.form.get("has_socket") == "on" else 0
    is_computer = 1 if request.form.get("is_computer") == "on" else 0

    if not seat_number:
        return "Введите номер места.", 400

    with get_connection() as db:
        db.execute("""
            INSERT INTO seats (room_id, seat_number, has_socket, is_computer)
            VALUES (?, ?, ?, ?)
        """, (room_id, seat_number, has_socket, is_computer))
    return redirect(url_for("edit_seats", room_id=room_id))


@app.route("/rooms/<int:room_id>/seats/delete/<int:seat_id>", methods=["POST"])
def delete_seat(room_id, seat_id):
    with get_connection() as db:
        db.execute("DELETE FROM seats WHERE id = ? AND room_id = ?", (seat_id, room_id))
    return redirect(url_for("edit_seats", room_id=room_id))

# --- УПРАВЛЕНИЕ ГРУППАМИ ---

@app.route("/groups")
def groups():
    course_filter = request.args.get("course", "")
    if not course_filter.isdecimal():
        course_filter = ""
    search = request.args.get("search", "").strip()

    with get_connection() as db:
        query = "SELECT * FROM groups WHERE 1=1"
        params = []

        if course_filter:
            query += " AND course = ?"
            params.append(int(course_filter))

        if search:
            query += " AND name LIKE ?"
            params.append(f"%{search}%")

        query += " ORDER BY course ASC, CAST(REPLACE(SUBSTR(name, INSTR(name, '-') + 1), ' ', '') AS INTEGER) ASC"

        all_groups = db.execute(query, params).fetchall()

    return render_template("groups.html", groups=all_groups, current_course=course_filter, search=search)


@app.route("/groups/add", methods=["POST"])
def add_group():
    name = request.form.get("name", "").strip()
    try:
        students_count = int(request.form.get("students_count", "0"))
    except ValueError:
        return "Количество студентов должно быть числом.", 400

    if not name or students_count <= 0:
        return "Проверьте введённые данные.", 400

    course = 1
    match = re.search(r'\d', name)
    if match:
        course = int(match.group(0))

    with get_connection() as db:
        try:
            db.execute("INSERT INTO groups (name, students_count, course) VALUES (?, ?, ?)",
                       (name, students_count, course))
        except sqlite3.IntegrityError:
            return "Группа с таким названием уже существует.", 400
    return redirect(url_for("groups"))


@app.route("/groups/delete/<int:group_id>", methods=["POST"])
def delete_group(group_id):
    with get_connection() as db:
        try:
            db.execute("DELETE FROM groups WHERE id = ?", (group_id,))
        except sqlite3.IntegrityError:
            return "Нельзя удалить группу, к которой привязаны занятия в расписании.", 400
    return redirect(url_for("groups"))

@app.route("/groups/edit/<int:group_id>", methods=["GET"])
def edit_group(group_id):
    with get_connection() as db:
        group = db.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    if not group:
        return "Группа не найдена", 404
    return render_template("group_edit.html", group=group)


@app.route("/groups/edit/<int:group_id>", methods=["POST"])
def update_group(group_id):
    name = request.form.get("name", "").strip()
    try:
        students_count = int(request.form.get("students_count", "0"))
    except ValueError:
        return "Количество студентов должно быть числом.", 400

    if not name or students_count <= 0:
        return "Проверьте введённые данные.", 400

    # Пересчитываем курс при изменении названия
    course = 1
    match = re.search(r'\d', name)
    if match:
        course = int(match.group(0))

    with get_connection() as db:
        try:
            db.execute("""
                UPDATE groups 
                SET name = ?, students_count = ?, course = ?
                WHERE id = ?
            """, (name, students_count, course, group_id))
        except sqlite3.IntegrityError:
            return "Группа с таким названием уже существует.", 400

    return redirect(url_for("groups"))


# --- УПРАВЛЕНИЕ ПРЕПОДАВАТЕЛЯМИ ---

@app.route("/teachers")
def teachers():
    search = request.args.get("search", "").strip()
    with get_connection() as db:
        if search:
            all_teachers = db.execute("SELECT * FROM teachers WHERE full_name LIKE ? ORDER BY full_name", (f"%{search}%",)).fetchall()
        else:
            all_teachers = db.execute("SELECT * FROM teachers ORDER BY full_name").fetchall()
    return render_template("teachers.html", teachers=all_teachers, search=search)


@app.route("/teachers/add", methods=["POST"])
def add_teacher():
    full_name = request.form.get("full_name", "").strip()
    if not full_name:
        return "Введите имя преподавателя.", 400

    with get_connection() as db:
        db.execute("INSERT INTO teachers (full_name) VALUES (?)", (full_name,))
    return redirect(url_for("teachers"))


@app.route("/teachers/edit/<int:teacher_id>", methods=["POST"])
def update_teacher(teacher_id):
    full_name = request.form.get("full_name", "").strip()
    if not full_name:
        abort(400, description="Введите имя преподавателя.")

    with get_connection() as db:
        db.execute("UPDATE teachers SET full_name = ? WHERE id = ?", (full_name, teacher_id))
    return redirect(url_for("teachers"))


@app.route("/teachers/delete/<int:teacher_id>", methods=["POST"])
def delete_teacher(teacher_id):
    with get_connection() as db:
        try:
            db.execute("DELETE FROM teachers WHERE id = ?", (teacher_id,))
        except sqlite3.IntegrityError:
            return "Нельзя удалить преподавателя, у которого есть занятия в расписании.", 400
    return redirect(url_for("teachers"))


# --- УПРАВЛЕНИЕ ПРЕДМЕТАМИ ---

@app.route("/subjects")
def subjects():
    search = request.args.get("search", "").strip()
    with get_connection() as db:
        # Сложная сортировка: сначала всё, что НЕ начинается с ПМ/КМ/БМ/ООМ, потом остальные
        query = """
            SELECT * FROM subjects 
            WHERE name LIKE ?
            ORDER BY 
                CASE 
                    WHEN name LIKE 'ПМ%' OR name LIKE 'КМ%' OR name LIKE 'БМ%' OR name LIKE 'ООМ%' THEN 1 
                    ELSE 0 
                END,
                name ASC
        """
        all_subjects = db.execute(query, (f"%{search}%",)).fetchall()
    return render_template("subjects.html", subjects=all_subjects, search=search)


@app.route("/subjects/add", methods=["POST"])
def add_subject():
    name = request.form.get("name", "").strip()
    requires_board = 1 if request.form.get("requires_board") == "on" else 0
    requires_projector = 1 if request.form.get("requires_projector") == "on" else 0
    language = request.form.get("language", "ru")

    if not name:
        return "Введите название предмета.", 400

    with get_connection() as db:
        try:
            db.execute(
                "INSERT INTO subjects (name, requires_board, requires_projector, language) VALUES (?, ?, ?, ?)",
                (name, requires_board, requires_projector, language)
            )
        except sqlite3.IntegrityError:
            return "Такой предмет уже существует.", 400
    return redirect(url_for("subjects"))


@app.route("/subjects/delete/<int:subject_id>", methods=["POST"])
def delete_subject(subject_id):
    with get_connection() as db:
        try:
            db.execute("DELETE FROM subjects WHERE id = ?", (subject_id,))
        except sqlite3.IntegrityError:
            return "Нельзя удалить предмет, который привязан к занятиям.", 400
    return redirect(url_for("subjects"))

@app.route("/subjects/edit/<int:subject_id>", methods=["GET"])
def edit_subject(subject_id):
    with get_connection() as db:
        subject = db.execute("SELECT * FROM subjects WHERE id = ?", (subject_id,)).fetchone()
    if not subject:
        return "Предмет не найден", 404
    return render_template("subject_edit.html", subject=subject)


@app.route("/subjects/edit/<int:subject_id>", methods=["POST"])
def update_subject(subject_id):
    name = request.form.get("name", "").strip()
    requires_board = 1 if request.form.get("requires_board") == "on" else 0
    requires_projector = 1 if request.form.get("requires_projector") == "on" else 0
    language = request.form.get("language", "ru")

    if not name:
        return "Введите название предмета.", 400

    with get_connection() as db:
        try:
            db.execute("""
                UPDATE subjects 
                SET name = ?, requires_board = ?, requires_projector = ?, language = ?
                WHERE id = ?
            """, (name, requires_board, requires_projector, language, subject_id))
        except sqlite3.IntegrityError:
            return "Такой предмет уже существует.", 400

    return redirect(url_for("subjects"))

# --- РАСПИСАНИЕ ---

# Расписание недельное: занятие повторяется по своему дню недели.
# "Вакансия" и "Не указана" — заглушки, их занятость не проверяется.
def has_conflict(db, lesson_date, start_time, end_time, field, value, exclude_id=0):
    allowed_fields = {"room_id", "group_id", "teacher_id"}
    if field not in allowed_fields:
        raise ValueError("Недопустимое поле")

    if field == "room_id" and db.execute("SELECT 1 FROM rooms WHERE id = ? AND name = 'Не указана'", (value,)).fetchone():
        return False
    if field == "teacher_id" and db.execute("SELECT 1 FROM teachers WHERE id = ? AND full_name = 'Вакансия'", (value,)).fetchone():
        return False

    query = f"""
        SELECT id FROM lessons
        WHERE strftime('%w', lesson_date) = strftime('%w', ?)
          AND {field} = ?
          AND start_time < ?
          AND end_time > ?
          AND id != ?
    """
    result = db.execute(query, (lesson_date, value, end_time, start_time, exclude_id)).fetchone()
    return result is not None


LESSON_FIELDS = ("group_id", "teacher_id", "subject_id", "room_id", "lesson_date", "start_time", "end_time")


def read_lesson_form():
    return {name: request.form.get(name, "").strip() for name in LESSON_FIELDS}


def lesson_error(db, data, old=None):
    """Возвращает текст ошибки или None. При редактировании (old) проверяется только то, что изменили."""
    if not all(data.values()):
        return "Заполните все поля."
    try:
        datetime.strptime(data["lesson_date"], "%Y-%m-%d")
        datetime.strptime(data["start_time"], "%H:%M")
        datetime.strptime(data["end_time"], "%H:%M")
    except ValueError:
        return "Неверный формат даты или времени."
    if data["start_time"] >= data["end_time"]:
        return "Время начала должно быть раньше времени окончания."

    room = db.execute("SELECT * FROM rooms WHERE id = ?", (data["room_id"],)).fetchone()
    group = db.execute("SELECT * FROM groups WHERE id = ?", (data["group_id"],)).fetchone()
    subject = db.execute("SELECT * FROM subjects WHERE id = ?", (data["subject_id"],)).fetchone()
    teacher = db.execute("SELECT * FROM teachers WHERE id = ?", (data["teacher_id"],)).fetchone()
    if not all([room, group, subject, teacher]):
        return "Выбранная запись не найдена. Обновите страницу."

    def changed(*names):
        return old is None or any(str(old[n]) != data[n] for n in names)

    weekday = lambda d: datetime.strptime(d, "%Y-%m-%d").weekday()
    time_changed = (changed("start_time", "end_time")
                    or weekday(old["lesson_date"]) != weekday(data["lesson_date"]))

    messages = {
        "group_id": "Конфликт: у этой группы уже есть занятие в это время.",
        "teacher_id": "Конфликт: этот преподаватель уже занят в это время.",
        "room_id": "Конфликт: эта аудитория уже занята в это время.",
    }
    for field, message in messages.items():
        if (time_changed or changed(field)) and has_conflict(
                db, data["lesson_date"], data["start_time"], data["end_time"],
                field, data[field], old["id"] if old else 0):
            return message

    if changed("room_id", "group_id") and room["capacity"] < group["students_count"]:
        return f"Вместимость аудитории ({room['capacity']}) меньше, чем студентов в группе ({group['students_count']})."
    if changed("room_id", "subject_id"):
        if subject["requires_board"] and not room["has_board"]:
            return "Для этого предмета требуется доска, а в аудитории её нет."
        if subject["requires_projector"] and not room["has_projector"]:
            return "Для этого предмета требуется проектор, а в аудитории его нет."
    return None


def pair_times(db):
    """Самые частые промежутки из расписания — для кнопок "1 пара", "2 пара"..."""
    rows = db.execute("""
        SELECT start_time, end_time FROM lessons
        GROUP BY start_time, end_time ORDER BY COUNT(*) DESC LIMIT 7
    """).fetchall()
    return sorted((r["start_time"], r["end_time"]) for r in rows)


@app.route("/api/busy")
def busy():
    """Кто занят в этот день недели и время. Только читает."""
    args = (request.args.get("date", ""), request.args.get("end", ""), request.args.get("start", ""))
    with get_connection() as db:
        rows = db.execute("""
            SELECT room_id, teacher_id, group_id FROM lessons
            WHERE strftime('%w', lesson_date) = strftime('%w', ?) AND start_time < ? AND end_time > ?
        """, args).fetchall()
        rooms = {r[0] for r in db.execute("SELECT id FROM rooms WHERE name = 'Не указана'")}
        teachers = {r[0] for r in db.execute("SELECT id FROM teachers WHERE full_name = 'Вакансия'")}
    return {
        "room_id": sorted({r["room_id"] for r in rows} - rooms),
        "teacher_id": sorted({r["teacher_id"] for r in rows} - teachers),
        "group_id": sorted({r["group_id"] for r in rows}),
    }


@app.route("/schedule")
def schedule():
    group_filter = request.args.get("group", "")
    teacher_filter = request.args.get("teacher", "")

    with get_connection() as db:
        groups = db.execute("SELECT * FROM groups ORDER BY name").fetchall()
        teachers = db.execute("SELECT * FROM teachers ORDER BY full_name").fetchall()
        subjects = db.execute("SELECT * FROM subjects ORDER BY name").fetchall()
        rooms = db.execute("SELECT * FROM rooms WHERE is_available = 1 ORDER BY name").fetchall()

        query = """
            SELECT 
                lessons.*, 
                groups.name AS group_name, 
                teachers.full_name AS teacher_name, 
                subjects.name AS subject_name, 
                rooms.name AS room_name,
                CAST(strftime('%w', lesson_date) AS INTEGER) as weekday
            FROM lessons
            JOIN groups ON groups.id = lessons.group_id
            JOIN teachers ON teachers.id = lessons.teacher_id
            JOIN subjects ON subjects.id = lessons.subject_id
            JOIN rooms ON rooms.id = lessons.room_id
            WHERE 1=1
        """

        conditions = []
        params = []

        if group_filter:
            conditions.append("groups.name = ?")
            params.append(group_filter)
        if teacher_filter:
            conditions.append("teachers.full_name = ?")
            params.append(teacher_filter)

        if conditions:
            query += " AND " + " AND ".join(conditions)

        query += " ORDER BY weekday ASC, groups.name ASC, start_time ASC"

        lessons = db.execute(query, params).fetchall()

    with get_connection() as db:
        times = pair_times(db)

    return render_template("schedule.html",
                           times=times,
                           groups=groups,
                           teachers=teachers,
                           subjects=subjects,
                           rooms=rooms,
                           lessons=lessons,
                           current_group=group_filter,
                           current_teacher=teacher_filter)

@app.route("/schedule/add", methods=["POST"])
def add_lesson():
    data = read_lesson_form()
    with get_connection() as db:
        error = lesson_error(db, data)
        if error:
            abort(400, description=error)

        db.execute(f"INSERT INTO lessons ({', '.join(LESSON_FIELDS)}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   [data[name] for name in LESSON_FIELDS])

    return redirect(url_for("schedule"))


@app.route("/schedule/edit/<int:lesson_id>", methods=["GET", "POST"])
def edit_lesson(lesson_id):
    if not session.get("is_admin"):
        return redirect(url_for("login"))

    filters = {"group": request.args.get("group") or None, "teacher": request.args.get("teacher") or None}
    error = None

    with get_connection() as db:
        lesson = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        if not lesson:
            abort(404)
        form = dict(lesson)

        if request.method == "POST":
            data = read_lesson_form()
            form.update(data)
            # "Сохранить несмотря на предупреждение" не отменяет проверку самих данных
            force = request.form.get("force") == "on"
            error = lesson_error(db, data, old=lesson)
            can_force = error and error.startswith(("Конфликт", "Вместимость", "Для этого предмета"))
            if not error or (force and can_force):
                db.execute(f"UPDATE lessons SET {', '.join(n + ' = ?' for n in LESSON_FIELDS)} WHERE id = ?",
                           [data[name] for name in LESSON_FIELDS] + [lesson_id])
                return redirect(url_for("schedule", **filters))

        options = {
            "group_id": db.execute("SELECT id, name FROM groups ORDER BY name").fetchall(),
            "teacher_id": db.execute("SELECT id, full_name AS name FROM teachers ORDER BY full_name").fetchall(),
            "subject_id": db.execute("SELECT id, name FROM subjects ORDER BY name").fetchall(),
            "room_id": db.execute("SELECT id, name FROM rooms WHERE is_available = 1 OR id = ? ORDER BY name",
                                  (lesson["room_id"],)).fetchall(),
        }

    return render_template("lesson_edit.html", lesson_id=lesson_id, form=form, options=options,
                           error=error, filters=filters), 400 if error else 200


@app.route("/schedule/delete/<int:lesson_id>", methods=["POST"])
def delete_lesson(lesson_id):
    with get_connection() as db:
        db.execute("DELETE FROM lessons WHERE id = ?", (lesson_id,))
    return redirect(url_for("schedule"))


# --- СВОБОДНЫЕ АУДИТОРИИ ---

DAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота"]


@app.route("/free-rooms")
def free_rooms():
    with get_connection() as db:
        times = pair_times(db)
    return render_template("free_rooms.html", days=DAYS, times=times, form={"day": str(min(datetime.now().isoweekday(), 6))})


@app.route("/free-rooms/search", methods=["POST"])
def search_free_rooms():
    form = request.form.to_dict()
    day = form.get("day", "")
    start_time, end_time = form.get("start_time", ""), form.get("end_time", "")

    if day not in {"1", "2", "3", "4", "5", "6"} or not start_time or not end_time:
        abort(400, description="Выберите день и время.")
    if start_time >= end_time:
        abort(400, description="Время начала должно быть раньше времени окончания.")

    count = form.get("students_count", "")
    students_count = int(count) if count.isdecimal() else 0

    query = """
        SELECT * FROM rooms
        WHERE is_available = 1 AND capacity >= ? AND name != 'Не указана'
          AND id NOT IN (
              SELECT room_id FROM lessons
              WHERE CAST(strftime('%w', lesson_date) AS INTEGER) = ?
                AND start_time < ? AND end_time > ?
          )
    """
    for column in ("has_board", "has_projector", "has_computers"):
        if form.get(column) == "on":
            query += f" AND {column} = 1"
    query += " ORDER BY name"

    with get_connection() as db:
        free = db.execute(query, (students_count, int(day), end_time, start_time)).fetchall()
        times = pair_times(db)

    return render_template("free_rooms.html", days=DAYS, times=times, form=form,
                           free_count=len(free), floors=group_by_floor(free))


# --- СТАТИСТИКА ---

@app.route("/stats")
def stats():
    with get_connection() as db:
        query = """
            SELECT 
                rooms.name,
                COUNT(lessons.id) AS lesson_count
            FROM rooms
            LEFT JOIN lessons ON lessons.room_id = rooms.id
            GROUP BY rooms.id
            ORDER BY lesson_count DESC
        """
        data = db.execute(query).fetchall()
        room_names = [row["name"] for row in data]
        lesson_counts = [row["lesson_count"] for row in data]

    return render_template("stats.html", room_names=room_names, lesson_counts=lesson_counts)

@app.route("/backup")
def backup():
    """Скачать копию базы (расписание и схемы аудиторий). Саму базу не изменяет."""
    if not session.get("is_admin"):
        return redirect(url_for("login"))

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "backup.db")
        source = sqlite3.connect(database.DB_PATH)
        target = sqlite3.connect(path)
        source.backup(target)
        source.close()
        target.close()
        with open(path, "rb") as f:
            content = io.BytesIO(f.read())

    name = f"smartroom_{datetime.now():%Y-%m-%d_%H-%M}.db"
    return send_file(content, as_attachment=True, download_name=name)


@app.route("/check-db")
def check_db():
    with get_connection() as db:
        groups = db.execute("SELECT COUNT(*) FROM groups").fetchone()[0]
        teachers = db.execute("SELECT COUNT(*) FROM teachers").fetchone()[0]
        subjects = db.execute("SELECT COUNT(*) FROM subjects").fetchone()[0]
        rooms = db.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        lessons = db.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]
    return f"Группы: {groups}, Преподаватели: {teachers}, Предметы: {subjects}, Аудитории: {rooms}, Занятия: {lessons}"

if __name__ == "__main__":
    app.run(debug=True)