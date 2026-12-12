
import os
from datetime import datetime, date, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from models import (
    db, Patient, Appointment, Report, User, Prescription,
    LabTest, AmbulanceUnit, AmbulanceBooking, Notification,
    Ward, Medicine, AuditLog, Analyzer
)

# =========================================================
# 1. APPLICATION CONFIGURATION
# =========================================================

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "SECRET_KEY", "careorbit-development-secret-change-before-deployment"
)

app.config["SQLALCHEMY_DATABASE_URI"] = (
    "sqlite:///" + os.path.join(BASE_DIR, "careorbit.db")
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

app.config["UPLOAD_FOLDER"] = os.path.join(
    BASE_DIR, "static", "uploads"
)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

ALLOWED_EXTENSIONS = {
    "png", "jpg", "jpeg", "gif", "webp", "pdf"
}

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

db.init_app(app)


# =========================================================
# 2. DATABASE INITIALIZATION
# =========================================================

with app.app_context():
    db.create_all()


# =========================================================
# 3. SHARED HELPERS
# =========================================================

def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def save_upload(file, prefix="upload"):
    if not file or not file.filename:
        return None

    if not allowed_file(file.filename):
        return None

    filename = secure_filename(file.filename)
    unique_name = f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{filename}"

    file_path = os.path.join(
        app.config["UPLOAD_FOLDER"], unique_name
    )

    file.save(file_path)
    return unique_name


def get_model_columns(model):
    return {
        column.name
        for column in model.__table__.columns
    }


def create_model_record(model, values):
    allowed = get_model_columns(model)
    filtered_values = {
        key: value
        for key, value in values.items()
        if key in allowed
    }

    record = model(**filtered_values)
    db.session.add(record)
    return record


def set_model_value(record, field, value):
    if hasattr(record, field):
        setattr(record, field, value)


def get_patient():
    patient_id = session.get("patient_id")

    if not patient_id:
        return None

    return db.session.get(Patient, patient_id)


def get_current_user():
    user_id = session.get("user_id")

    if not user_id:
        return None

    return db.session.get(User, user_id)


def get_current_doctor():
    user = get_current_user()

    if not user:
        return None

    if getattr(user, "role", "").lower() != "doctor":
        return None

    if getattr(user, "verification_status", "").lower() != "approved":
        return None

    if getattr(user, "status", "").lower() != "active":
        return None

    return user


def login_required_patient(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not get_patient():
            flash("Please log in to continue.", "warning")
            return redirect(url_for("patient_login"))

        return function(*args, **kwargs)

    return wrapper


def login_required_doctor(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not get_current_doctor():
            flash("Please log in with an approved doctor account.", "warning")
            return redirect(url_for("doctor_login"))

        return function(*args, **kwargs)

    return wrapper


def login_required_admin(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        user = get_current_user()

        if not user or getattr(user, "role", "").lower() != "admin":
            flash("Administrator access required.", "danger")
            return redirect(url_for("admin_login"))

        return function(*args, **kwargs)

    return wrapper


def get_owned_appointment_or_none(appointment_id):
    patient = get_patient()

    if not patient:
        return None

    appointment = db.session.get(Appointment, appointment_id)

    if not appointment:
        return None

    if getattr(appointment, "patient_id", None) != patient.id:
        return None

    return appointment


def log_activity(action, details=""):
    try:
        values = {
            "action": action,
            "details": details,
            "timestamp": datetime.utcnow()
        }

        create_model_record(AuditLog, values)
        db.session.commit()

    except Exception:
        db.session.rollback()


# =========================================================
# 4. HOME PAGE
# =========================================================

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/contact")
def contact():
    return render_template("contact.html")


# =========================================================
# 5. PATIENT REGISTRATION
# =========================================================

@app.route("/patient/register", methods=["GET", "POST"])
def patient_register():

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not full_name or not email or not password:
            flash("Please complete all required fields.", "danger")
            return redirect(url_for("patient_register"))

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("patient_register"))

        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "danger")
            return redirect(url_for("patient_register"))

        existing = Patient.query.filter_by(email=email).first()

        if existing:
            flash("An account with this email already exists.", "warning")
            return redirect(url_for("patient_register"))

        values = {
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "password": generate_password_hash(password),
            "created_at": datetime.utcnow()
        }

        try:
            patient = create_model_record(Patient, values)
            db.session.commit()

            session.clear()
            session["patient_id"] = patient.id
            session["patient_name"] = full_name
            session["role"] = "patient"

            flash("Registration successful.", "success")
            return redirect(url_for("patient_dashboard"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Patient registration failed")
            flash("Registration failed. Please try again.", "danger")

    return render_template("patient_register.html")


# =========================================================
# 6. PATIENT LOGIN
# =========================================================

@app.route("/patient/login", methods=["GET", "POST"])
def patient_login():

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        patient = Patient.query.filter_by(email=email).first()

        if patient and check_password_hash(patient.password, password):
            session.clear()
            session["patient_id"] = patient.id
            session["patient_name"] = patient.full_name
            session["role"] = "patient"

            flash("Welcome back.", "success")
            return redirect(url_for("patient_dashboard"))

        flash("Invalid email or password.", "danger")

    return render_template("patient_login.html")


# =========================================================
# 7. PATIENT LOGOUT
# =========================================================

@app.route("/patient/logout")
def patient_logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("patient_login"))

# =========================================================
# 8. PATIENT DASHBOARD
# =========================================================

@app.route("/patient/dashboard")
@login_required_patient
def patient_dashboard():

    patient = get_patient()

    appointments = Appointment.query.filter_by(
        patient_id=patient.id
    ).order_by(
        Appointment.id.desc()
    ).all()

    prescriptions = Prescription.query.filter(
        Prescription.patient_name == patient.full_name
    ).all()

    reports = Report.query.filter_by(
        patient_id=patient.id
    ).all() if "patient_id" in get_model_columns(Report) else []

    return render_template(
        "patient_dashboard.html",
        patient=patient,
        appointments=appointments,
        prescriptions=prescriptions,
        reports=reports
    )


# =========================================================
# 9. PATIENT PROFILE
# =========================================================

@app.route("/patient/profile", methods=["GET", "POST"])
@login_required_patient
def patient_profile():

    patient = get_patient()

    if request.method == "POST":

        fields = [
            "full_name",
            "phone",
            "age",
            "gender",
            "blood_group",
            "address",
            "emergency_contact",
            "medical_history"
        ]

        for field in fields:
            value = request.form.get(field)

            if value is not None:
                set_model_value(patient, field, value.strip())

        try:
            db.session.commit()

            session["patient_name"] = patient.full_name

            flash("Profile updated successfully.", "success")
            return redirect(url_for("patient_profile"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Patient profile update failed")
            flash("Unable to update profile.", "danger")

    return render_template(
        "patient_profile.html",
        patient=patient
    )


# =========================================================
# 10. PATIENT APPOINTMENT HISTORY
# =========================================================

@app.route("/patient/appointments")
@login_required_patient
def patient_appointments():

    patient = get_patient()

    appointments = Appointment.query.filter_by(
        patient_id=patient.id
    ).order_by(
        Appointment.id.desc()
    ).all()

    return render_template(
        "patient_appointments.html",
        appointments=appointments,
        patient=patient
    )


# =========================================================
# 11. PATIENT APPOINTMENT DETAILS
# =========================================================

@app.route("/patient/appointment/<int:appointment_id>")
@login_required_patient
def patient_appointment_details(appointment_id):

    appointment = get_owned_appointment_or_none(appointment_id)

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("patient_appointments"))

    return render_template(
        "patient_appointment_details.html",
        appointment=appointment
    )


# =========================================================
# 12. PATIENT CANCEL APPOINTMENT
# =========================================================

@app.route(
    "/patient/appointment/<int:appointment_id>/cancel",
    methods=["POST"]
)
@login_required_patient
def patient_cancel_appointment(appointment_id):

    appointment = get_owned_appointment_or_none(appointment_id)

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("patient_appointments"))

    if appointment.status not in ["Pending", "Approved"]:
        flash("This appointment cannot be cancelled.", "warning")
        return redirect(url_for("patient_appointments"))

    try:
        appointment.status = "Cancelled"
        db.session.commit()

        flash("Appointment cancelled successfully.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Appointment cancellation failed")
        flash("Unable to cancel appointment.", "danger")

    return redirect(url_for("patient_appointments"))


# =========================================================
# 13. PATIENT PRESCRIPTIONS
# =========================================================

@app.route("/patient/prescriptions")
@login_required_patient
def patient_prescriptions():

    patient = get_patient()

    prescriptions = []

    if "patient_id" in get_model_columns(Prescription):
        prescriptions = Prescription.query.filter_by(
            patient_id=patient.id
        ).order_by(
            Prescription.id.desc()
        ).all()

    else:
        prescriptions = Prescription.query.filter_by(
            patient_name=patient.full_name
        ).order_by(
            Prescription.id.desc()
        ).all()

    return render_template(
        "patient_prescriptions.html",
        prescriptions=prescriptions,
        patient=patient
    )


# =========================================================
# 14. PATIENT REPORTS
# =========================================================

@app.route("/patient/reports")
@login_required_patient
def patient_reports():

    patient = get_patient()

    if "patient_id" in get_model_columns(Report):
        reports = Report.query.filter_by(
            patient_id=patient.id
        ).order_by(
            Report.id.desc()
        ).all()
    else:
        reports = []

    return render_template(
        "patient_reports.html",
        reports=reports,
        patient=patient
    )


# =========================================================
# 15. PATIENT NOTIFICATIONS
# =========================================================

@app.route("/patient/notifications")
@login_required_patient
def patient_notifications():

    patient = get_patient()

    notifications = []

    if "patient_id" in get_model_columns(Notification):
        notifications = Notification.query.filter_by(
            patient_id=patient.id
        ).order_by(
            Notification.id.desc()
        ).all()

    return render_template(
        "patient_notifications.html",
        notifications=notifications
    )


# =========================================================
# 16. PATIENT MARK NOTIFICATION AS READ
# =========================================================

@app.route(
    "/patient/notification/<int:notification_id>/read",
    methods=["POST"]
)
@login_required_patient
def patient_mark_notification_read(notification_id):

    patient = get_patient()

    if "patient_id" not in get_model_columns(Notification):
        flash("Notifications are unavailable.", "warning")
        return redirect(url_for("patient_notifications"))

    notification = Notification.query.filter_by(
        id=notification_id,
        patient_id=patient.id
    ).first()

    if not notification:
        flash("Notification not found.", "danger")
        return redirect(url_for("patient_notifications"))

    set_model_value(notification, "is_read", True)
    set_model_value(notification, "status", "Read")

    try:
        db.session.commit()
        flash("Notification marked as read.", "success")
    except Exception:
        db.session.rollback()
        flash("Unable to update notification.", "danger")

    return redirect(url_for("patient_notifications"))


# =========================================================
# 17. PATIENT LOGOUT ALIAS
# =========================================================

@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))

# =========================================================
# 18. GET APPROVED DOCTORS
# =========================================================

def get_approved_doctors():

    query = User.query.filter_by(role="doctor")

    if "verification_status" in get_model_columns(User):
        query = query.filter_by(verification_status="Approved")

    if "status" in get_model_columns(User):
        query = query.filter_by(status="Active")

    return query.order_by(User.id.desc()).all()


# =========================================================
# 19. PATIENT DOCTOR LIST
# =========================================================

@app.route("/patient/doctors")
@login_required_patient
def patient_doctors():

    doctors = get_approved_doctors()

    return render_template(
        "patient_doctors.html",
        doctors=doctors
    )


# =========================================================
# 20. BOOK APPOINTMENT
# =========================================================

@app.route("/patient/book-appointment", methods=["GET", "POST"])
@login_required_patient
def book_appointment():

    patient = get_patient()
    doctors = get_approved_doctors()

    if request.method == "POST":

        doctor_id = request.form.get("doctor_id", type=int)
        appointment_date = request.form.get("appointment_date", "").strip()
        appointment_time = request.form.get("appointment_time", "").strip()
        symptoms = request.form.get("symptoms", "").strip()

        doctor = db.session.get(User, doctor_id) if doctor_id else None

        if not doctor or doctor not in doctors:
            flash("Please select a valid approved doctor.", "danger")
            return redirect(url_for("book_appointment"))

        if not appointment_date or not appointment_time:
            flash("Please select an appointment date and time.", "danger")
            return redirect(url_for("book_appointment"))

        try:
            selected_date = datetime.strptime(
                appointment_date, "%Y-%m-%d"
            ).date()

            if selected_date < date.today():
                flash("Please select a future date.", "warning")
                return redirect(url_for("book_appointment"))

        except ValueError:
            flash("Invalid appointment date.", "danger")
            return redirect(url_for("book_appointment"))

        appointment_values = {
            "patient_id": patient.id,
            "doctor_id": doctor.id,
            "patient_name": patient.full_name,
            "doctor_name": doctor.full_name,
            "age": getattr(patient, "age", None),
            "gender": getattr(patient, "gender", None),
            "symptoms": symptoms,
            "appointment_date": selected_date,
            "appointment_time": appointment_time,
            "time": appointment_time,
            "status": "Pending",
            "created_at": datetime.utcnow()
        }

        try:
            appointment = create_model_record(
                Appointment,
                appointment_values
            )

            db.session.commit()

            flash("Appointment booked successfully.", "success")

            return redirect(
                url_for("patient_appointments")
            )

        except Exception:
            db.session.rollback()
            app.logger.exception("Appointment booking failed")
            flash("Unable to book appointment. Please try again.", "danger")

    return render_template(
        "patient_book_appointment.html",
        doctors=doctors,
        patient=patient
    )


# =========================================================
# 21. APPOINTMENT BOOKING ALIAS
# =========================================================

@app.route("/book-appointment", methods=["GET", "POST"])
@login_required_patient
def patient_book_appointment_alias():

    return redirect(url_for("book_appointment"))


# =========================================================
# 22. PATIENT DOCTOR DETAILS
# =========================================================

@app.route("/patient/doctor/<int:doctor_id>")
@login_required_patient
def patient_doctor_details(doctor_id):

    doctors = get_approved_doctors()
    doctor = next(
        (item for item in doctors if item.id == doctor_id),
        None
    )

    if not doctor:
        flash("Doctor not found or not available.", "warning")
        return redirect(url_for("patient_doctors"))

    return render_template(
        "patient_doctor_details.html",
        doctor=doctor
    )

# =========================================================
# 23. DOCTOR LOGIN
# =========================================================

@app.route("/doctor/login", methods=["GET", "POST"])
def doctor_login():

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        doctor = User.query.filter_by(
            email=email,
            role="doctor"
        ).first()

        if not doctor or not check_password_hash(
            doctor.password, password
        ):
            flash("Invalid email or password.", "danger")
            return redirect(url_for("doctor_login"))

        if getattr(doctor, "verification_status", "").lower() != "approved":
            flash("Your doctor account is awaiting approval.", "warning")
            return redirect(url_for("doctor_login"))

        if getattr(doctor, "status", "").lower() != "active":
            flash("Your account is inactive.", "danger")
            return redirect(url_for("doctor_login"))

        session.clear()
        session["user_id"] = doctor.id
        session["role"] = "doctor"

        flash("Doctor login successful.", "success")
        return redirect(url_for("doctor_dashboard"))

    return render_template("doctor_login.html")


# =========================================================
# 24. DOCTOR REGISTRATION
# =========================================================

@app.route("/doctor/register", methods=["GET", "POST"])
def doctor_register():

    if request.method == "POST":

        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        phone = request.form.get("phone", "").strip()

        if not full_name or not email or not password:
            flash("Complete all required fields.", "danger")
            return redirect(url_for("doctor_register"))

        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "danger")
            return redirect(url_for("doctor_register"))

        if User.query.filter_by(email=email).first():
            flash("An account with this email already exists.", "warning")
            return redirect(url_for("doctor_register"))

        values = {
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "password": generate_password_hash(password),
            "role": "doctor",
            "status": "Active",
            "verification_status": "Pending"
        }

        try:
            create_model_record(User, values)
            db.session.commit()

            flash(
                "Registration submitted. Wait for administrator approval.",
                "success"
            )

            return redirect(url_for("doctor_login"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Doctor registration failed")
            flash("Unable to register doctor.", "danger")

    return render_template("doctor_register.html")


# =========================================================
# 25. DOCTOR DASHBOARD
# =========================================================

@app.route("/doctor/dashboard")
@login_required_doctor
def doctor_dashboard():

    doctor = get_current_doctor()

    appointments = Appointment.query.filter_by(
        doctor_id=doctor.id
    ).order_by(
        Appointment.id.desc()
    ).all()

    pending_count = sum(
        1 for item in appointments
        if item.status == "Pending"
    )

    approved_count = sum(
        1 for item in appointments
        if item.status == "Approved"
    )

    completed_count = sum(
        1 for item in appointments
        if item.status == "Completed"
    )

    return render_template(
        "doctor_dashboard.html",
        doctor=doctor,
        appointments=appointments,
        pending_count=pending_count,
        approved_count=approved_count,
        completed_count=completed_count
    )


# =========================================================
# 26. DOCTOR APPOINTMENT LIST
# =========================================================

@app.route("/doctor/appointments")
@login_required_doctor
def doctor_appointments_list():

    doctor = get_current_doctor()

    appointments = Appointment.query.filter_by(
        doctor_id=doctor.id
    ).order_by(
        Appointment.id.desc()
    ).all()

    return render_template(
        "doctor_appointments.html",
        appointments=appointments,
        doctor=doctor
    )


# =========================================================
# 27. DOCTOR VIEW APPOINTMENT
# =========================================================

@app.route("/doctor/appointment/<int:appointment_id>")
@login_required_doctor
def doctor_view_appointment(appointment_id):

    doctor = get_current_doctor()

    appointment = Appointment.query.filter_by(
        id=appointment_id,
        doctor_id=doctor.id
    ).first()

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("doctor_appointments_list"))

    return render_template(
        "doctor_appointment_details.html",
        appointment=appointment,
        doctor=doctor
    )


# =========================================================
# 28. DOCTOR UPDATE APPOINTMENT STATUS
# =========================================================

@app.route(
    "/doctor/appointment/<int:appointment_id>/status",
    methods=["POST"]
)
@login_required_doctor
def doctor_update_appointment_status(appointment_id):

    doctor = get_current_doctor()

    appointment = Appointment.query.filter_by(
        id=appointment_id,
        doctor_id=doctor.id
    ).first()

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("doctor_appointments_list"))

    new_status = request.form.get("status", "").strip()

    allowed_statuses = {
        "Approved",
        "Rejected",
        "Completed"
    }

    if new_status not in allowed_statuses:
        flash("Invalid appointment status.", "danger")
        return redirect(url_for("doctor_appointments_list"))

    if appointment.status in ["Cancelled", "Completed", "Rejected"]:
        flash("This appointment can no longer be changed.", "warning")
        return redirect(url_for("doctor_appointments_list"))

    try:
        appointment.status = new_status
        db.session.commit()

        flash("Appointment status updated.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Appointment status update failed")
        flash("Unable to update appointment.", "danger")

    return redirect(url_for("doctor_appointments_list"))


# =========================================================
# 29. DOCTOR ACCEPT APPOINTMENT
# =========================================================

@app.route(
    "/doctor/appointment/<int:appointment_id>/accept",
    methods=["POST"]
)
@login_required_doctor
def doctor_accept_appointment(appointment_id):

    request.form = request.form.copy()
    return redirect(
        url_for("doctor_update_appointment_status",
                appointment_id=appointment_id)
    )


# =========================================================
# 30. DOCTOR LOGOUT
# =========================================================

@app.route("/doctor/logout")
def doctor_logout():

    if session.get("role") == "doctor":
        session.clear()

    flash("Doctor logged out.", "info")
    return redirect(url_for("doctor_login"))

# =========================================================
# 31. DOCTOR CREATE PRESCRIPTION
# =========================================================

@app.route(
    "/doctor/appointment/<int:appointment_id>/prescription",
    methods=["GET", "POST"]
)
@login_required_doctor
def doctor_create_prescription(appointment_id):

    doctor = get_current_doctor()

    appointment = Appointment.query.filter_by(
        id=appointment_id,
        doctor_id=doctor.id
    ).first()

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("doctor_appointments_list"))

    if request.method == "POST":

        medicine_name = request.form.get(
            "medicine_name", ""
        ).strip()

        dosage = request.form.get("dosage", "").strip()

        instructions = request.form.get(
            "instructions", ""
        ).strip()

        if not medicine_name or not dosage:
            flash("Medicine name and dosage are required.", "danger")
            return redirect(
                url_for(
                    "doctor_create_prescription",
                    appointment_id=appointment.id
                )
            )

        values = {
            "patient_name": appointment.patient_name,
            "patient_id": appointment.patient_id,
            "appointment_id": appointment.id,
            "medicine_name": medicine_name,
            "dosage": dosage,
            "doctor_name": doctor.full_name,
            "status": "Active",
            "instructions": instructions,
            "created_at": datetime.utcnow()
        }

        try:
            create_model_record(Prescription, values)

            if "prescription" in get_model_columns(Appointment):
                appointment.prescription = medicine_name

            db.session.commit()

            flash("Prescription created successfully.", "success")

            return redirect(
                url_for(
                    "doctor_view_appointment",
                    appointment_id=appointment.id
                )
            )

        except Exception:
            db.session.rollback()
            app.logger.exception("Prescription creation failed")
            flash("Unable to create prescription.", "danger")

    return render_template(
        "doctor_create_prescription.html",
        appointment=appointment,
        doctor=doctor
    )


# =========================================================
# 32. DOCTOR PRESCRIPTION LIST
# =========================================================

@app.route("/doctor/prescriptions")
@login_required_doctor
def doctor_prescriptions():

    doctor = get_current_doctor()

    prescriptions = Prescription.query.filter_by(
        doctor_name=doctor.full_name
    ).order_by(
        Prescription.id.desc()
    ).all()

    return render_template(
        "doctor_prescriptions.html",
        prescriptions=prescriptions,
        doctor=doctor
    )


# =========================================================
# 33. DOCTOR PATIENT LIST
# =========================================================

@app.route("/doctor/patients")
@login_required_doctor
def doctor_patients():

    doctor = get_current_doctor()

    appointments = Appointment.query.filter_by(
        doctor_id=doctor.id
    ).order_by(
        Appointment.id.desc()
    ).all()

    patient_ids = {
        appointment.patient_id
        for appointment in appointments
        if appointment.patient_id
    }

    patients = Patient.query.filter(
        Patient.id.in_(patient_ids)
    ).all() if patient_ids else []

    return render_template(
        "doctor_patients.html",
        patients=patients,
        doctor=doctor
    )


# =========================================================
# 34. DOCTOR PROFILE
# =========================================================

@app.route("/doctor/profile", methods=["GET", "POST"])
@login_required_doctor
def doctor_profile():

    doctor = get_current_doctor()

    if request.method == "POST":

        fields = [
            "full_name",
            "phone",
            "department",
            "qualification",
            "specialization",
            "experience",
            "hospital_name"
        ]

        for field in fields:
            value = request.form.get(field)

            if value is not None:
                set_model_value(doctor, field, value.strip())

        try:
            db.session.commit()
            flash("Doctor profile updated.", "success")

        except Exception:
            db.session.rollback()
            app.logger.exception("Doctor profile update failed")
            flash("Unable to update profile.", "danger")

        return redirect(url_for("doctor_profile"))

    return render_template(
        "doctor_profile.html",
        doctor=doctor
    )


# =========================================================
# 35. DOCTOR CHANGE PASSWORD
# =========================================================

@app.route("/doctor/change-password", methods=["GET", "POST"])
@login_required_doctor
def doctor_change_password():

    doctor = get_current_doctor()

    if request.method == "POST":

        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not check_password_hash(
            doctor.password, current_password
        ):
            flash("Current password is incorrect.", "danger")

        elif len(new_password) < 8:
            flash("New password must contain at least 8 characters.", "warning")

        elif new_password != confirm_password:
            flash("New passwords do not match.", "danger")

        else:
            try:
                doctor.password = generate_password_hash(new_password)
                db.session.commit()
                flash("Password changed successfully.", "success")
                return redirect(url_for("doctor_profile"))

            except Exception:
                db.session.rollback()
                app.logger.exception("Password update failed")
                flash("Unable to change password.", "danger")

    return render_template("doctor_change_password.html")


# =========================================================
# 36. DOCTOR DECLINE APPOINTMENT
# =========================================================

@app.route(
    "/doctor/appointment/<int:appointment_id>/decline",
    methods=["POST"]
)
@login_required_doctor
def doctor_decline_appointment(appointment_id):

    doctor = get_current_doctor()

    appointment = Appointment.query.filter_by(
        id=appointment_id,
        doctor_id=doctor.id
    ).first()

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("doctor_appointments_list"))

    if appointment.status != "Pending":
        flash("Only pending appointments can be declined.", "warning")
        return redirect(url_for("doctor_appointments_list"))

    try:
        appointment.status = "Rejected"
        db.session.commit()
        flash("Appointment declined.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Appointment decline failed")
        flash("Unable to decline appointment.", "danger")

    return redirect(url_for("doctor_appointments_list"))

# =========================================================
# 37. AMBULANCE INFORMATION
# =========================================================

@app.route("/ambulance")
def ambulance():

    units = AmbulanceUnit.query.all()

    return render_template(
        "ambulance.html",
        units=units
    )


# =========================================================
# 38. PATIENT AMBULANCE BOOKING
# =========================================================

@app.route("/patient/ambulance", methods=["GET", "POST"])
@login_required_patient
def patient_ambulance_booking():

    patient = get_patient()

    units = AmbulanceUnit.query.filter_by(
        status="Available"
    ).all()

    if request.method == "POST":

        location = request.form.get("location", "").strip()
        emergency_type = request.form.get(
            "emergency_type", ""
        ).strip()

        contact_number = request.form.get(
            "contact_number", ""
        ).strip()

        if not location or not contact_number:
            flash("Location and contact number are required.", "danger")
            return redirect(url_for("patient_ambulance_booking"))

        available_unit = AmbulanceUnit.query.filter_by(
            status="Available"
        ).first()

        if not available_unit:
            flash("No ambulance units are currently available.", "warning")
            return redirect(url_for("patient_ambulance_booking"))

        values = {
            "patient_id": patient.id,
            "patient_name": patient.full_name,
            "ambulance_id": available_unit.id,
            "location": location,
            "emergency_type": emergency_type,
            "contact_number": contact_number,
            "status": "Pending",
            "booking_time": datetime.utcnow()
        }

        try:
            create_model_record(AmbulanceBooking, values)
            available_unit.status = "Booked"

            db.session.commit()

            flash("Ambulance booking submitted.", "success")
            return redirect(url_for("patient_dashboard"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Ambulance booking failed")
            flash("Unable to book ambulance.", "danger")

    return render_template(
        "patient_ambulance.html",
        patient=patient,
        units=units
    )


# =========================================================
# 39. PATIENT AMBULANCE HISTORY
# =========================================================

@app.route("/patient/ambulance/history")
@login_required_patient
def patient_ambulance_history():

    patient = get_patient()

    if "patient_id" in get_model_columns(AmbulanceBooking):
        bookings = AmbulanceBooking.query.filter_by(
            patient_id=patient.id
        ).order_by(
            AmbulanceBooking.id.desc()
        ).all()
    else:
        bookings = []

    return render_template(
        "patient_ambulance_history.html",
        bookings=bookings
    )


# =========================================================
# 40. EMERGENCY CONTACT PAGE
# =========================================================

@app.route("/emergency")
def emergency():

    return render_template("emergency.html")


# =========================================================
# 41. AMBULANCE UNIT LIST FOR ADMIN
# =========================================================

@app.route("/admin/ambulances")
@login_required_admin
def admin_ambulances():

    units = AmbulanceUnit.query.order_by(
        AmbulanceUnit.id.desc()
    ).all()

    return render_template(
        "admin_ambulances.html",
        units=units
    )


# =========================================================
# 42. ADMIN ADD AMBULANCE UNIT
# =========================================================

@app.route("/admin/ambulance/add", methods=["GET", "POST"])
@login_required_admin
def admin_add_ambulance():

    if request.method == "POST":

        unit_name = request.form.get("unit_name", "").strip()
        vehicle_number = request.form.get(
            "vehicle_number", ""
        ).strip()

        if not unit_name:
            flash("Ambulance unit name is required.", "danger")
            return redirect(url_for("admin_add_ambulance"))

        values = {
            "unit_name": unit_name,
            "vehicle_number": vehicle_number,
            "status": "Available"
        }

        try:
            create_model_record(AmbulanceUnit, values)
            db.session.commit()

            flash("Ambulance unit added.", "success")
            return redirect(url_for("admin_ambulances"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Ambulance unit creation failed")
            flash("Unable to add ambulance unit.", "danger")

    return render_template("admin_add_ambulance.html")


# =========================================================
# 43. ADMIN UPDATE AMBULANCE STATUS
# =========================================================

@app.route(
    "/admin/ambulance/<int:unit_id>/status",
    methods=["POST"]
)
@login_required_admin
def admin_update_ambulance_status(unit_id):

    unit = db.session.get(AmbulanceUnit, unit_id)

    if not unit:
        flash("Ambulance unit not found.", "danger")
        return redirect(url_for("admin_ambulances"))

    status = request.form.get("status", "").strip()

    if status not in ["Available", "Booked", "Maintenance"]:
        flash("Invalid ambulance status.", "danger")
        return redirect(url_for("admin_ambulances"))

    try:
        unit.status = status
        db.session.commit()
        flash("Ambulance status updated.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Ambulance status update failed")
        flash("Unable to update ambulance status.", "danger")

    return redirect(url_for("admin_ambulances"))

# =========================================================
# 44. ADMIN LOGIN
# =========================================================

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        admin = User.query.filter_by(
            email=email,
            role="admin"
        ).first()

        if admin and check_password_hash(admin.password, password):

            session.clear()
            session["user_id"] = admin.id
            session["role"] = "admin"

            flash("Administrator login successful.", "success")
            return redirect(url_for("admin_dashboard"))

        flash("Invalid administrator credentials.", "danger")

    return render_template("admin_login.html")


# =========================================================
# 45. ADMIN LOGOUT
# =========================================================

@app.route("/admin/logout")
def admin_logout():

    if session.get("role") == "admin":
        session.clear()

    flash("Administrator logged out.", "info")
    return redirect(url_for("admin_login"))


# =========================================================
# 46. ADMIN DASHBOARD
# =========================================================

@app.route("/admin/dashboard")
@login_required_admin
def admin_dashboard():

    patients = Patient.query.count()
    doctors = User.query.filter_by(role="doctor").count()
    appointments = Appointment.query.count()
    pending_doctors = User.query.filter_by(
        role="doctor",
        verification_status="Pending"
    ).count()

    return render_template(
        "admin_dashboard.html",
        patients=patients,
        doctors=doctors,
        appointments=appointments,
        pending_doctors=pending_doctors
    )


# =========================================================
# 47. ADMIN VIEW DOCTORS
# =========================================================

@app.route("/admin/doctors")
@login_required_admin
def admin_doctors():

    doctors = User.query.filter_by(
        role="doctor"
    ).order_by(
        User.id.desc()
    ).all()

    return render_template(
        "admin_doctors.html",
        doctors=doctors
    )


# =========================================================
# 48. ADMIN APPROVE DOCTOR
# =========================================================

@app.route(
    "/admin/doctor/<int:doctor_id>/approve",
    methods=["POST"]
)
@login_required_admin
def admin_approve_doctor(doctor_id):

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor"
    ).first()

    if not doctor:
        flash("Doctor not found.", "danger")
        return redirect(url_for("admin_doctors"))

    try:
        doctor.verification_status = "Approved"
        doctor.status = "Active"

        db.session.commit()

        flash("Doctor approved successfully.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Doctor approval failed")
        flash("Unable to approve doctor.", "danger")

    return redirect(url_for("admin_doctors"))


# =========================================================
# 49. ADMIN REJECT DOCTOR
# =========================================================

@app.route(
    "/admin/doctor/<int:doctor_id>/reject",
    methods=["POST"]
)
@login_required_admin
def admin_reject_doctor(doctor_id):

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor"
    ).first()

    if not doctor:
        flash("Doctor not found.", "danger")
        return redirect(url_for("admin_doctors"))

    try:
        doctor.verification_status = "Rejected"
        doctor.status = "Inactive"

        db.session.commit()

        flash("Doctor application rejected.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Doctor rejection failed")
        flash("Unable to reject doctor.", "danger")

    return redirect(url_for("admin_doctors"))


# =========================================================
# 50. ADMIN VIEW PATIENTS
# =========================================================

@app.route("/admin/patients")
@login_required_admin
def admin_patients():

    patients = Patient.query.order_by(
        Patient.id.desc()
    ).all()

    return render_template(
        "admin_patients.html",
        patients=patients
    )


# =========================================================
# 51. ADMIN VIEW APPOINTMENTS
# =========================================================

@app.route("/admin/appointments")
@login_required_admin
def admin_appointments():

    appointments = Appointment.query.order_by(
        Appointment.id.desc()
    ).all()

    return render_template(
        "admin_appointments.html",
        appointments=appointments
    )


# =========================================================
# 52. ADMIN UPDATE APPOINTMENT STATUS
# =========================================================

@app.route(
    "/admin/appointment/<int:appointment_id>/status",
    methods=["POST"]
)
@login_required_admin
def admin_update_appointment_status(appointment_id):

    appointment = db.session.get(
        Appointment, appointment_id
    )

    if not appointment:
        flash("Appointment not found.", "danger")
        return redirect(url_for("admin_appointments"))

    status = request.form.get("status", "").strip()

    allowed_statuses = {
        "Pending", "Approved", "Rejected",
        "Completed", "Cancelled"
    }

    if status not in allowed_statuses:
        flash("Invalid status.", "danger")
        return redirect(url_for("admin_appointments"))

    try:
        appointment.status = status
        db.session.commit()

        flash("Appointment status updated.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Admin appointment update failed")
        flash("Unable to update appointment.", "danger")

    return redirect(url_for("admin_appointments"))

# =========================================================
# 53. MEDICINE LIST
# =========================================================

@app.route("/medicines")
def medicines():

    medicine_list = Medicine.query.order_by(
        Medicine.id.desc()
    ).all()

    return render_template(
        "medicines.html",
        medicines=medicine_list
    )


# =========================================================
# 54. LABORATORY TEST LIST
# =========================================================

@app.route("/lab-tests")
def lab_tests():

    tests = LabTest.query.order_by(
        LabTest.id.desc()
    ).all()

    return render_template(
        "lab_tests.html",
        tests=tests
    )


# =========================================================
# 55. ADMIN ADD MEDICINE
# =========================================================

@app.route("/admin/medicine/add", methods=["GET", "POST"])
@login_required_admin
def admin_add_medicine():

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        description = request.form.get(
            "description", ""
        ).strip()

        if not name:
            flash("Medicine name is required.", "danger")
            return redirect(url_for("admin_add_medicine"))

        try:
            create_model_record(
                Medicine,
                {
                    "name": name,
                    "description": description,
                    "status": "Available"
                }
            )

            db.session.commit()

            flash("Medicine added successfully.", "success")
            return redirect(url_for("admin_medicines"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Medicine creation failed")
            flash("Unable to add medicine.", "danger")

    return render_template("admin_add_medicine.html")


# =========================================================
# 56. ADMIN MEDICINE MANAGEMENT
# =========================================================

@app.route("/admin/medicines")
@login_required_admin
def admin_medicines():

    medicine_list = Medicine.query.order_by(
        Medicine.id.desc()
    ).all()

    return render_template(
        "admin_medicines.html",
        medicines=medicine_list
    )


# =========================================================
# 57. ADMIN DELETE MEDICINE
# =========================================================

@app.route(
    "/admin/medicine/<int:medicine_id>/delete",
    methods=["POST"]
)
@login_required_admin
def admin_delete_medicine(medicine_id):

    medicine = db.session.get(Medicine, medicine_id)

    if not medicine:
        flash("Medicine not found.", "danger")
        return redirect(url_for("admin_medicines"))

    try:
        db.session.delete(medicine)
        db.session.commit()

        flash("Medicine deleted.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Medicine deletion failed")
        flash("Unable to delete medicine.", "danger")

    return redirect(url_for("admin_medicines"))


# =========================================================
# 58. ADMIN ADD LAB TEST
# =========================================================

@app.route("/admin/lab-test/add", methods=["GET", "POST"])
@login_required_admin
def admin_add_lab_test():

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        description = request.form.get(
            "description", ""
        ).strip()

        if not name:
            flash("Test name is required.", "danger")
            return redirect(url_for("admin_add_lab_test"))

        try:
            create_model_record(
                LabTest,
                {
                    "name": name,
                    "description": description,
                    "status": "Available"
                }
            )

            db.session.commit()

            flash("Laboratory test added.", "success")
            return redirect(url_for("admin_lab_tests"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Lab test creation failed")
            flash("Unable to add laboratory test.", "danger")

    return render_template("admin_add_lab_test.html")


# =========================================================
# 59. ADMIN LAB TEST MANAGEMENT
# =========================================================

@app.route("/admin/lab-tests")
@login_required_admin
def admin_lab_tests():

    tests = LabTest.query.order_by(
        LabTest.id.desc()
    ).all()

    return render_template(
        "admin_lab_tests.html",
        tests=tests
    )


# =========================================================
# 60. ADMIN DELETE LAB TEST
# =========================================================

@app.route(
    "/admin/lab-test/<int:test_id>/delete",
    methods=["POST"]
)
@login_required_admin
def admin_delete_lab_test(test_id):

    test = db.session.get(LabTest, test_id)

    if not test:
        flash("Laboratory test not found.", "danger")
        return redirect(url_for("admin_lab_tests"))

    try:
        db.session.delete(test)
        db.session.commit()

        flash("Laboratory test deleted.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Lab test deletion failed")
        flash("Unable to delete laboratory test.", "danger")

    return redirect(url_for("admin_lab_tests"))


# =========================================================
# 61. WARD LIST
# =========================================================

@app.route("/wards")
def wards():

    ward_list = Ward.query.order_by(
        Ward.id.desc()
    ).all()

    return render_template(
        "wards.html",
        wards=ward_list
    )


# =========================================================
# 62. ADMIN WARD MANAGEMENT
# =========================================================

@app.route("/admin/wards")
@login_required_admin
def admin_wards():

    ward_list = Ward.query.order_by(
        Ward.id.desc()
    ).all()

    return render_template(
        "admin_wards.html",
        wards=ward_list
    )


# =========================================================
# 63. ADMIN ADD WARD
# =========================================================

@app.route("/admin/ward/add", methods=["GET", "POST"])
@login_required_admin
def admin_add_ward():

    if request.method == "POST":

        name = request.form.get("name", "").strip()
        capacity = request.form.get("capacity", type=int)

        if not name:
            flash("Ward name is required.", "danger")
            return redirect(url_for("admin_add_ward"))

        try:
            create_model_record(
                Ward,
                {
                    "name": name,
                    "capacity": capacity,
                    "status": "Available"
                }
            )

            db.session.commit()

            flash("Ward added successfully.", "success")
            return redirect(url_for("admin_wards"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Ward creation failed")
            flash("Unable to add ward.", "danger")

    return render_template("admin_add_ward.html")


# =========================================================
# 64. ADMIN DELETE WARD
# =========================================================

@app.route(
    "/admin/ward/<int:ward_id>/delete",
    methods=["POST"]
)
@login_required_admin
def admin_delete_ward(ward_id):

    ward = db.session.get(Ward, ward_id)

    if not ward:
        flash("Ward not found.", "danger")
        return redirect(url_for("admin_wards"))

    try:
        db.session.delete(ward)
        db.session.commit()

        flash("Ward deleted.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Ward deletion failed")
        flash("Unable to delete ward.", "danger")

    return redirect(url_for("admin_wards"))

# =========================================================
# 65. UPLOAD PATIENT REPORT
# =========================================================

@app.route("/patient/report/upload", methods=["GET", "POST"])
@login_required_patient
def patient_upload_report():

    patient = get_patient()

    if request.method == "POST":

        uploaded_file = request.files.get("report_file")
        description = request.form.get(
            "description", ""
        ).strip()

        if not uploaded_file or not uploaded_file.filename:
            flash("Please select a report file.", "warning")
            return redirect(url_for("patient_upload_report"))

        filename = save_upload(
            uploaded_file,
            prefix=f"patient_{patient.id}"
        )

        if not filename:
            flash("Unsupported file type.", "danger")
            return redirect(url_for("patient_upload_report"))

        try:
            create_model_record(
                Report,
                {
                    "patient_id": patient.id,
                    "patient_name": patient.full_name,
                    "filename": filename,
                    "file_path": filename,
                    "description": description,
                    "upload_date": datetime.utcnow(),
                    "status": "Uploaded"
                }
            )

            db.session.commit()

            flash("Report uploaded successfully.", "success")
            return redirect(url_for("patient_reports"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Report upload failed")
            flash("Unable to save report details.", "danger")

    return render_template(
        "patient_upload_report.html",
        patient=patient
    )


# =========================================================
# 66. REPORT DOWNLOAD
# =========================================================

@app.route("/patient/report/<int:report_id>/download")
@login_required_patient
def patient_download_report(report_id):

    from flask import send_from_directory

    patient = get_patient()

    if "patient_id" not in get_model_columns(Report):
        flash("Report access is unavailable.", "warning")
        return redirect(url_for("patient_reports"))

    report = Report.query.filter_by(
        id=report_id,
        patient_id=patient.id
    ).first()

    if not report:
        flash("Report not found.", "danger")
        return redirect(url_for("patient_reports"))

    filename = (
        getattr(report, "filename", None)
        or getattr(report, "file_path", None)
    )

    if not filename:
        flash("Report file is unavailable.", "danger")
        return redirect(url_for("patient_reports"))

    return send_from_directory(
        app.config["UPLOAD_FOLDER"],
        os.path.basename(filename),
        as_attachment=True
    )


# =========================================================
# 67. ANALYZER PAGE
# =========================================================

@app.route("/analyzer", methods=["GET", "POST"])
def analyzer():

    result = None

    if request.method == "POST":

        symptoms = request.form.get(
            "symptoms", ""
        ).strip().lower()

        if not symptoms:
            flash("Enter your symptoms.", "warning")
        else:

            high_risk = [
                "chest pain",
                "difficulty breathing",
                "shortness of breath",
                "unconscious",
                "severe bleeding"
            ]

            moderate_risk = [
                "fever",
                "vomiting",
                "headache",
                "dizziness",
                "cough"
            ]

            if any(term in symptoms for term in high_risk):
                result = {
                    "level": "High",
                    "message": (
                        "Seek urgent medical attention. "
                        "If this is an emergency, contact local emergency services."
                    )
                }

            elif any(term in symptoms for term in moderate_risk):
                result = {
                    "level": "Moderate",
                    "message": (
                        "Consider consulting a healthcare professional."
                    )
                }

            else:
                result = {
                    "level": "Low",
                    "message": (
                        "Monitor your symptoms and seek medical advice "
                        "if they persist or worsen."
                    )
                }

            try:
                create_model_record(
                    Analyzer,
                    {
                        "symptoms": symptoms,
                        "result": result["level"],
                        "analysis": result["message"],
                        "created_at": datetime.utcnow()
                    }
                )
                db.session.commit()

            except Exception:
                db.session.rollback()
                app.logger.exception("Analyzer record save failed")

    return render_template(
        "analyzer.html",
        result=result
    )


# =========================================================
# 68. ANALYZER HISTORY FOR PATIENT
# =========================================================

@app.route("/patient/analyzer-history")
@login_required_patient
def patient_analyzer_history():

    history = []

    columns = get_model_columns(Analyzer)

    if "patient_id" in columns:
        history = Analyzer.query.filter_by(
            patient_id=get_patient().id
        ).order_by(
            Analyzer.id.desc()
        ).all()

    return render_template(
        "patient_analyzer_history.html",
        history=history
    )

# =========================================================
# 69. ADMIN NOTIFICATIONS
# =========================================================

@app.route("/admin/notifications")
@login_required_admin
def admin_notifications():

    notifications = Notification.query.order_by(
        Notification.id.desc()
    ).all()

    return render_template(
        "admin_notifications.html",
        notifications=notifications
    )


# =========================================================
# 70. ADMIN CREATE NOTIFICATION
# =========================================================

@app.route(
    "/admin/notification/add",
    methods=["GET", "POST"]
)
@login_required_admin
def admin_add_notification():

    if request.method == "POST":

        title = request.form.get("title", "").strip()
        message = request.form.get("message", "").strip()

        if not title or not message:
            flash("Title and message are required.", "danger")
            return redirect(url_for("admin_add_notification"))

        try:
            create_model_record(
                Notification,
                {
                    "title": title,
                    "message": message,
                    "status": "Unread",
                    "created_at": datetime.utcnow()
                }
            )

            db.session.commit()

            flash("Notification created.", "success")
            return redirect(url_for("admin_notifications"))

        except Exception:
            db.session.rollback()
            app.logger.exception("Notification creation failed")
            flash("Unable to create notification.", "danger")

    return render_template("admin_add_notification.html")


# =========================================================
# 71. ADMIN VIEW AUDIT LOGS
# =========================================================

@app.route("/admin/audit-logs")
@login_required_admin
def admin_audit_logs():

    logs = AuditLog.query.order_by(
        AuditLog.id.desc()
    ).limit(500).all()

    return render_template(
        "admin_audit_logs.html",
        logs=logs
    )


# =========================================================
# 72. ADMIN DELETE PATIENT
# =========================================================

@app.route(
    "/admin/patient/<int:patient_id>/delete",
    methods=["POST"]
)
@login_required_admin
def admin_delete_patient(patient_id):

    patient = db.session.get(Patient, patient_id)

    if not patient:
        flash("Patient not found.", "danger")
        return redirect(url_for("admin_patients"))

    try:
        db.session.delete(patient)
        db.session.commit()

        flash("Patient record deleted.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Patient deletion failed")
        flash("Unable to delete patient. Related records may exist.", "danger")

    return redirect(url_for("admin_patients"))


# =========================================================
# 73. ADMIN DOCTOR DETAILS
# =========================================================

@app.route("/admin/doctor/<int:doctor_id>")
@login_required_admin
def admin_doctor_details(doctor_id):

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor"
    ).first()

    if not doctor:
        flash("Doctor not found.", "danger")
        return redirect(url_for("admin_doctors"))

    return render_template(
        "admin_doctor_details.html",
        doctor=doctor
    )


# =========================================================
# 74. ADMIN DEACTIVATE DOCTOR
# =========================================================

@app.route(
    "/admin/doctor/<int:doctor_id>/deactivate",
    methods=["POST"]
)
@login_required_admin
def admin_deactivate_doctor(doctor_id):

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor"
    ).first()

    if not doctor:
        flash("Doctor not found.", "danger")
        return redirect(url_for("admin_doctors"))

    try:
        doctor.status = "Inactive"
        db.session.commit()

        flash("Doctor account deactivated.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Doctor deactivation failed")
        flash("Unable to deactivate doctor.", "danger")

    return redirect(url_for("admin_doctors"))


# =========================================================
# 75. ADMIN REACTIVATE DOCTOR
# =========================================================

@app.route(
    "/admin/doctor/<int:doctor_id>/activate",
    methods=["POST"]
)
@login_required_admin
def admin_activate_doctor(doctor_id):

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor"
    ).first()

    if not doctor:
        flash("Doctor not found.", "danger")
        return redirect(url_for("admin_doctors"))

    try:
        doctor.status = "Active"
        db.session.commit()

        flash("Doctor account activated.", "success")

    except Exception:
        db.session.rollback()
        app.logger.exception("Doctor activation failed")
        flash("Unable to activate doctor.", "danger")

    return redirect(url_for("admin_doctors"))


# =========================================================
# 76. HEALTH CHECK
# =========================================================

@app.route("/health")
def health_check():

    try:
        db.session.execute(db.text("SELECT 1"))

        return jsonify({
            "status": "ok",
            "application": "CareOrbit",
            "database": "connected"
        }), 200

    except Exception:
        db.session.rollback()

        return jsonify({
            "status": "error",
            "application": "CareOrbit",
            "database": "unavailable"
        }), 500


# =========================================================
# 77. CUSTOM 404 PAGE
# =========================================================

@app.errorhandler(404)
def page_not_found(error):

    return render_template(
        "404.html"
    ), 404


# =========================================================
# 78. CUSTOM 500 PAGE
# =========================================================

@app.errorhandler(500)
def internal_server_error(error):

    db.session.rollback()

    return render_template(
        "500.html"
    ), 500

# =========================================================
# 79. APPLICATION STARTUP
# =========================================================

@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.context_processor
def inject_global_values():

    return {
        "current_year": datetime.now().year,
        "logged_in_patient": get_patient(),
        "logged_in_user": get_current_user()
    }


if __name__ == "__main__":

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=True
    )
