import os
from datetime import datetime, timedelta

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, jsonify, flash
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from models import (
    db, Patient, Appointment, Report, User, Prescription, LabTest,
    AmbulanceUnit, AmbulanceBooking, Notification, Ward, Medicine,
    AuditLog, Analyzer
)

app = Flask(__name__)

# CONFIGURATION
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
app.config["SQLALCHEMY_DATABASE_URI"] = (
    "sqlite:///" + os.path.join(BASE_DIR, "careorbit.db")
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = "careorbit_secret_key_123"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)

UPLOAD_FOLDER = os.path.join("static", "uploads")
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

# DATABASE INITIALIZATION & SAFE SQLITE MIGRATIONS
db.init_app(app)

with app.app_context():
    db.create_all()

    with db.engine.begin() as connection:

        # Appointment migrations
        appointment_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(appointment)"
            ).fetchall()
        }

        if "doctor_id" not in appointment_columns:
            connection.exec_driver_sql(
                "ALTER TABLE appointment "
                "ADD COLUMN doctor_id INTEGER REFERENCES user(id)"
            )

        if "prescription" not in appointment_columns:
            connection.exec_driver_sql(
                "ALTER TABLE appointment ADD COLUMN prescription TEXT"
            )

        # Prescription ownership migrations
        prescription_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(prescription)"
            ).fetchall()
        }

        if "patient_id" not in prescription_columns:
            connection.exec_driver_sql(
                "ALTER TABLE prescription "
                "ADD COLUMN patient_id INTEGER REFERENCES patient(id)"
            )

        if "appointment_id" not in prescription_columns:
            connection.exec_driver_sql(
                "ALTER TABLE prescription "
                "ADD COLUMN appointment_id INTEGER REFERENCES appointment(id)"
            )

        # Backfill only when a patient name has exactly one match.
        connection.exec_driver_sql("""
            UPDATE prescription
            SET patient_id = (
                SELECT MIN(p.id)
                FROM patient p
                WHERE p.full_name = prescription.patient_name
            )
            WHERE patient_id IS NULL
              AND (
                  SELECT COUNT(*)
                  FROM patient p
                  WHERE p.full_name = prescription.patient_name
              ) = 1
        """)

        unresolved_count = connection.exec_driver_sql("""
            SELECT COUNT(*)
            FROM prescription
            WHERE patient_id IS NULL
        """).scalar_one()

        if unresolved_count:
            app.logger.warning(
                "%s prescriptions need manual ownership review.",
                unresolved_count
            )


# IMAGE UPLOAD SETTINGS
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def _normalize_email(raw_email):
    return (raw_email or "").strip().lower()


def _is_valid_email(email):
    if not email or "@" not in email:
        return False
    local, _, domain = email.partition("@")
    return (
        bool(local)
        and "." in domain
        and not domain.startswith(".")
        and not domain.endswith(".")
    )


def _get_current_patient():
    patient_id = session.get("patient_id")
    if not patient_id:
        return None

    patient = db.session.get(Patient, patient_id)
    if not patient:
        session.clear()
        return None

    return patient


# HELPER FUNCTION FOR PROFILE CHECK
def is_profile_complete(patient):
    if not patient:
        return False

    contact = (
        getattr(patient, "emergency_contact", None)
        or getattr(patient, "phone", None)
    )

    required_fields = [
        patient.age,
        patient.gender,
        patient.blood_group,
        patient.address,
        contact,
        patient.medical_history
    ]

    return all(
        field is not None and str(field).strip() != ""
        for field in required_fields
    )


# HELPER FUNCTION FOR DOCTOR AUTHENTICATION
def get_current_doctor():
    if session.get("role") != "doctor" or not session.get("user_id"):
        return None

    doctor = db.session.get(User, session["user_id"])

    if not doctor:
        return None

    if (
        doctor.role != "doctor"
        or doctor.verification_status != "Approved"
        or doctor.status != "Active"
    ):
        return None

    return doctor


def get_owned_appointment_or_redirect(appointment_id, doctor):
    appt = db.session.get(Appointment, appointment_id)

    if not appt:
        flash("Appointment not found.", "danger")
        return None, redirect(url_for("doctor_dashboard"))

    if appt.doctor_id != doctor.id:
        flash(
            "You are not authorized to access or modify another doctor's appointment.",
            "danger"
        )
        return None, redirect(url_for("doctor_dashboard"))

    return appt, None


# HOME
@app.route("/")
def home():
    return render_template("index.html")


# PATIENT REGISTER
@app.route("/patient-register", methods=["GET", "POST"])
def patient_register():
    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()
        email = _normalize_email(request.form.get("email"))
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not full_name:
            flash("Full name is required.", "danger")
            return redirect(url_for("patient_register"))

        if not _is_valid_email(email):
            flash("Please enter a valid email address.", "danger")
            return redirect(url_for("patient_register"))

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "danger")
            return redirect(url_for("patient_register"))

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("patient_register"))

        if Patient.query.filter(db.func.lower(Patient.email) == email).first():
            flash("Email already registered.", "danger")
            return redirect(url_for("patient_register"))

        patient = Patient(
            full_name=full_name,
            email=email,
            password=generate_password_hash(password),
        )
        db.session.add(patient)
        db.session.commit()

        flash("Registration successful! Please login.", "success")
        return redirect(url_for("patient_login"))

    return render_template("patient_register.html")


# PATIENT LOGIN
@app.route("/patient-login", methods=["GET", "POST"])
def patient_login():
    if request.method == "POST":
        email = _normalize_email(request.form.get("email"))
        password = request.form.get("password") or ""
        remember = bool(request.form.get("remember"))

        if not email or not password:
            flash("Email and password are required.", "danger")
            return redirect(url_for("patient_login"))

        if not _is_valid_email(email):
            flash("Please enter a valid email address.", "danger")
            return redirect(url_for("patient_login"))

        patient = Patient.query.filter(db.func.lower(Patient.email) == email).first()

        password_ok = False
        if patient and patient.password:
            if patient.password.startswith(("scrypt:", "pbkdf2:")):
                password_ok = check_password_hash(patient.password, password)
            else:
                password_ok = patient.password == password
                if password_ok:
                    patient.password = generate_password_hash(password)
                    db.session.commit()

        if patient and password_ok:
            session.clear()
            session.permanent = remember
            session["role"] = "patient"
            session["patient_id"] = patient.id
            session["patient_name"] = patient.full_name

            flash("Login successful!", "success")

            if not is_profile_complete(patient):
                flash(
                    "Please complete your profile information to continue.",
                    "info"
                )
                return redirect(url_for("complete_profile"))

            return redirect(url_for("patient_dashboard"))

        flash("Invalid Email or Password.", "danger")
        return redirect(url_for("patient_login"))

    return render_template("patient_login.html")


def _handle_patient_profile_update(patient, redirect_target):
    if request.method == "POST":
        # Personal information
        full_name = (request.form.get("full_name") or "").strip()
        if full_name:
            patient.full_name = full_name
            session["patient_name"] = full_name

        age_raw = (request.form.get("age") or "").strip()
        if age_raw != "":
            if not age_raw.isdigit() or not (0 < int(age_raw) <= 130):
                flash("Please enter a valid age between 1 and 130.", "danger")
                return redirect(request.url)
            patient.age = int(age_raw)

        gender = (request.form.get("gender") or "").strip()
        if gender != "":
            patient.gender = gender

        phone = (request.form.get("phone") or "").strip()
        if phone != "" and hasattr(patient, "phone"):
            patient.phone = phone

        address = (request.form.get("address") or "").strip()
        if address != "":
            patient.address = address

        # Health information (blood group, emergency contact, medical history, existing conditions)
        blood_group = (request.form.get("blood_group") or "").strip()
        if blood_group != "":
            patient.blood_group = blood_group

        emergency_contact = (request.form.get("emergency_contact") or "").strip()
        if emergency_contact != "" and hasattr(patient, "emergency_contact"):
            patient.emergency_contact = emergency_contact

        medical_history = (request.form.get("medical_history") or "").strip()
        if medical_history != "":
            patient.medical_history = medical_history

        existing_conditions = (request.form.get("existing_conditions") or "").strip()
        if existing_conditions != "" and hasattr(patient, "existing_conditions"):
            patient.existing_conditions = existing_conditions

        db.session.commit()
        flash("Profile and health information updated successfully!", "success")
        return redirect(url_for(redirect_target))

    return None


# COMPLETE PROFILE
@app.route("/complete-profile", methods=["GET", "POST"])
def complete_profile():
    patient = _get_current_patient()
    if not patient:
        flash("Please log in first.", "danger")
        return redirect(url_for("patient_login"))

    resp = _handle_patient_profile_update(patient, "patient_dashboard")
    if resp:
        return resp

    return render_template("complete_profile.html", patient=patient)


# LOGOUT
@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("home"))


# PATIENT PRESCRIPTIONS
@app.route("/patient-prescriptions")
def patient_prescriptions():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    prescriptions = (
        Prescription.query
        .filter_by(patient_id=patient.id)
        .order_by(Prescription.id.desc())
        .all()
    )

    return render_template(
        "patient_prescriptions.html",
        prescriptions=prescriptions,
        patient_name=patient.full_name
    )


# PATIENT DASHBOARD
@app.route("/patient-dashboard")
def patient_dashboard():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    if not is_profile_complete(patient):
        flash(
            "Please complete your profile details first.",
            "warning"
        )
        return redirect(url_for("complete_profile"))

    next_steps = []

    appointments = Appointment.query.filter_by(
        patient_id=patient.id
    ).all()

    for appt in appointments:
        if (appt.status or "").lower() == "pending":
            next_steps.append({
                "title": "Appointment awaiting confirmation",
                "details": (
                    f"Your appointment with {appt.doctor_name} "
                    "is awaiting confirmation."
                ),
                "link": "/appointment"
            })

    lab_tests = LabTest.query.filter_by(
        patient_name=patient.full_name
    ).all()

    for lab_test in lab_tests:
        if (lab_test.status or "").lower() == "pending":
            next_steps.append({
                "title": "Lab test pending",
                "details": (
                    f"Your {lab_test.test_name} test is still pending."
                ),
                "link": "/patient-lab-reports"
            })

    return render_template(
        "patient_dashboard.html",
        patient_name=patient.full_name,
        patient=patient,
        next_steps=next_steps
    )


# PATIENT AMBULANCE BOOKING
@app.route("/book-ambulance", methods=["POST"])
def book_ambulance():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    pickup_location = request.form.get(
        "pickup_location", ""
    ).strip()

    emergency_category = request.form.get(
        "emergency_category", "Emergency"
    ).strip()

    destination = request.form.get("destination", "").strip()
    description = request.form.get("description", "").strip()

    pickup_latitude = request.form.get("pickup_latitude")
    pickup_longitude = request.form.get("pickup_longitude")

    if not pickup_location:
        flash("Please enter your pickup location.", "warning")
        return redirect(url_for("patient_dashboard"))

    ambulance = AmbulanceUnit.query.filter_by(
        status="Available"
    ).first()

    if not ambulance:
        flash(
            "No ambulance is currently available. Please try again shortly.",
            "warning"
        )
        return redirect(url_for("patient_dashboard"))

    lat = None
    lng = None

    try:
        if pickup_latitude:
            lat = float(pickup_latitude)

        if pickup_longitude:
            lng = float(pickup_longitude)

    except (ValueError, TypeError):
        lat = None
        lng = None

    booking = AmbulanceBooking(
        patient_id=patient.id,
        ambulance_id=ambulance.id,
        emergency_category=emergency_category,
        description=description,
        pickup_location=pickup_location,
        pickup_latitude=lat,
        pickup_longitude=lng,
        destination=destination or None,
        status="Accepted",
        accepted_at=datetime.utcnow()
    )

    ambulance.status = "On Mission"
    ambulance.current_destination = (
        destination if destination else pickup_location
    )

    if lat is not None and lng is not None:
        ambulance.latitude = lat
        ambulance.longitude = lng

    db.session.add(booking)
    db.session.commit()

    flash(
        f"Ambulance {ambulance.vehicle_number} has been assigned successfully.",
        "success"
    )

    return redirect(url_for("patient_dashboard"))


# PATIENT PROFILE
@app.route("/patient-profile", methods=["GET", "POST"])
def patient_profile():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    resp = _handle_patient_profile_update(patient, "patient_profile")
    if resp:
        return resp

    return render_template(
        "patient_profile.html",
        patient=patient
    )


# SYMPTOM ANALYSIS
@app.route("/symptom-analysis")
def symptom_analysis():
    if not _get_current_patient():
        return redirect(url_for("patient_login"))

    return render_template("symptom_analysis.html")


@app.route("/patient-results")
def patient_results():
    if not _get_current_patient():
        return redirect(url_for("patient_login"))

    return render_template("result.html")


# AI ANALYSIS
@app.route("/analyze", methods=["POST"])
def analyze():
    if not _get_current_patient():
        return jsonify({
            "status": "error",
            "message": "Please login first."
        }), 401

    symptoms = request.form.get("symptoms", "").strip()

    if symptoms == "":
        return jsonify({
            "status": "error",
            "message": "Please enter symptoms."
        })

    uploaded_image = None

    if "image" in request.files:
        image = request.files["image"]

        if image.filename != "" and allowed_file(image.filename):
            filename = secure_filename(image.filename)
            image.save(
                os.path.join(app.config["UPLOAD_FOLDER"], filename)
            )
            uploaded_image = filename

    symptoms_lower = symptoms.lower()

    risk = "Low"
    recommendation = "Drink plenty of water and take proper rest."

    if "fever" in symptoms_lower:
        risk = "Moderate"
        recommendation = (
            "Monitor your temperature and consult a doctor "
            "if fever continues."
        )

    if (
        "chest pain" in symptoms_lower
        or "difficulty breathing" in symptoms_lower
    ):
        risk = "High"
        recommendation = "Seek immediate medical attention."

    return jsonify({
        "status": "success",
        "symptoms": symptoms,
        "risk": risk,
        "recommendation": recommendation,
        "uploaded_image": uploaded_image
    })


# APPOINTMENTS - PATIENT BOOKING & HISTORY
@app.route("/appointment")
def appointment():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    appointments = Appointment.query.filter_by(
        patient_id=patient.id
    ).order_by(Appointment.id.desc()).all()

    approved_doctors = User.query.filter_by(
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).order_by(User.full_name.asc()).all()

    doctors_by_id = {doc.id: doc for doc in approved_doctors}

    return render_template(
        "appointment.html",
        appointments=appointments,
        doctors=approved_doctors,
        doctors_by_id=doctors_by_id,
        patient=patient
    )


@app.route("/book-appointment", methods=["GET", "POST"])
def book_appointment():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    if request.method == "GET":
        return redirect(url_for("appointment"))

    if patient.age is None or not (patient.gender or "").strip():
        flash(
            "Please complete your age and gender in your patient profile before booking.",
            "warning"
        )
        return redirect(url_for("patient_profile"))

    doctor_id = request.form.get("doctor_id", type=int)

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).first()

    if not doctor:
        flash("Please select a valid approved and active doctor.", "danger")
        return redirect(url_for("appointment"))

    appt_date_str = request.form.get(
        "appointment_date", ""
    ).strip()

    try:
        appointment_date = datetime.strptime(
            appt_date_str, "%Y-%m-%d"
        ).date()
    except (ValueError, TypeError):
        flash("Please select a valid appointment date.", "danger")
        return redirect(url_for("appointment"))

    time_val = (
        request.form.get("appointment_time", "").strip()
        or request.form.get("time", "").strip()
    )

    symptoms = request.form.get("symptoms", "").strip()

    if not time_val or not symptoms:
        flash(
            "Please complete all appointment details.",
            "danger"
        )
        return redirect(url_for("appointment"))

    appointment_item = Appointment(
        patient_id=patient.id,
        doctor_id=doctor.id,
        patient_name=patient.full_name,
        doctor_name=doctor.full_name,
        age=patient.age,
        gender=patient.gender,
        symptoms=symptoms,
        appointment_date=appointment_date,
        appointment_time=time_val,
        time=time_val,
        status="Pending"
    )

    db.session.add(appointment_item)
    db.session.commit()

    flash("Appointment booked successfully.", "success")
    return redirect(url_for("appointment"))


# DOCTOR APPOINTMENTS LIST
@app.route("/doctor-appointments-list")
def doctor_appointments_list():
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appointments = Appointment.query.filter_by(
        doctor_id=doctor.id
    ).order_by(Appointment.id.desc()).all()

    pending_count = Appointment.query.filter_by(
        doctor_id=doctor.id,
        status="Pending"
    ).count()

    accepted_count = Appointment.query.filter_by(
        doctor_id=doctor.id,
        status="Accepted"
    ).count()

    return render_template(
        "doctor_appointment.html",
        appointments=appointments,
        pending_count=pending_count,
        accepted_count=accepted_count,
        doctor=doctor
    )


@app.route("/appointments/<int:patient_id>")
def doctor_appointments(patient_id):
    doctor = get_current_doctor()

    if not doctor:
        flash("Please login as a doctor.", "danger")
        return redirect(url_for("doctor_login"))

    patient = Patient.query.get_or_404(patient_id)

    appointments = Appointment.query.filter_by(
        patient_id=patient_id,
        doctor_id=doctor.id
    ).order_by(Appointment.id.desc()).all()

    if not appointments:
        flash(
            "No appointments for this patient are assigned to you.",
            "warning"
        )
        return redirect(url_for("doctor_appointments_list"))

    pending_count = sum(
        1 for item in appointments
        if item.status == "Pending"
    )

    accepted_count = sum(
        1 for item in appointments
        if item.status == "Accepted"
    )

    return render_template(
        "doctor_appointment.html",
        patient=patient,
        appointments=appointments,
        pending_count=pending_count,
        accepted_count=accepted_count,
        doctor=doctor
    )


# ACCEPT APPOINTMENT
@app.route(
    "/doctor/appointment/<int:appointment_id>/accept",
    methods=["POST"]
)
def accept_appointment(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    appt.status = "Accepted"
    db.session.commit()

    flash("Appointment accepted.", "success")
    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# DECLINE APPOINTMENT
@app.route(
    "/doctor/appointment/<int:appointment_id>/decline",
    methods=["POST"]
)
def decline_appointment(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    appt.status = "Declined"
    db.session.commit()

    flash("Appointment declined.", "warning")
    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# COMPLETE APPOINTMENT
@app.route(
    "/doctor/appointment/<int:appointment_id>/complete",
    methods=["POST"]
)
def complete_appointment(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    appt.status = "Completed"
    db.session.commit()

    flash("Appointment marked as completed.", "success")
    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# SAVE APPOINTMENT PRESCRIPTION
@app.route(
    "/doctor/appointment/<int:appointment_id>/prescription",
    methods=["POST"]
)
def add_appointment_prescription(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    prescription_text = request.form.get(
        "prescription", ""
    ).strip()

    medicine_name = request.form.get(
        "medicine_name", ""
    ).strip()

    dosage = request.form.get(
        "dosage", ""
    ).strip()

    if not prescription_text and not (medicine_name and dosage):
        flash(
            "Please enter prescription details or medicine name and dosage.",
            "warning"
        )
        return redirect(
            request.referrer or url_for("doctor_dashboard")
        )

    if prescription_text:
        appt.prescription = prescription_text
    else:
        appt.prescription = f"{medicine_name} - {dosage}"

    if medicine_name and dosage:

        if not appt.patient_id:
            flash(
                "Cannot save prescription: appointment is not linked to a patient account.",
                "danger"
            )
            return redirect(
                request.referrer or url_for("doctor_dashboard")
            )

        rx = Prescription(
            patient_id=appt.patient_id,
            appointment_id=appt.id,
            patient_name=appt.patient_name,
            medicine_name=medicine_name,
            dosage=dosage,
            doctor_name=doctor.full_name,
            status="Active"
        )

        db.session.add(rx)

    db.session.commit()

    flash(
        "Prescription saved for the appointment.",
        "success"
    )

    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# REPORTS
@app.route("/reports")
def reports():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    patient_reports = Report.query.filter_by(
        patient_id=patient.id
    ).all()

    return render_template(
        "reports.html",
        reports=patient_reports
    )


# LABORATORY DASHBOARD
@app.route("/laboratory-dashboard")
def laboratory_dashboard():
    tests = LabTest.query.all()
    return render_template(
        "laboratory_dashboard.html",
        tests=tests
    )


# PATIENT LAB REPORTS
@app.route("/patient-lab-reports")
def patient_lab_reports():
    patient = _get_current_patient()
    if not patient:
        flash("Please login first.", "danger")
        return redirect(url_for("patient_login"))

    tests = LabTest.query.filter_by(
        patient_name=patient.full_name
    ).all()

    return render_template(
        "patient_lab_reports.html",
        patient=patient,
        tests=tests
    )


# UPDATE LAB STATUS
@app.route("/update-lab-status/<int:id>/<status>")
def update_lab_status(id, status):
    test = LabTest.query.get_or_404(id)
    test.status = status

    if status == "Completed":
        notification = Notification(
            target_audience=test.patient_name,
            severity="Success",
            message=(
                f'Your "{test.test_name}" test has been completed.'
            ),
            is_active=True
        )
        db.session.add(notification)

    db.session.commit()

    flash(
        "Lab test status updated successfully.",
        "success"
    )
    return redirect(url_for("laboratory_dashboard"))


# HEALTH RECOMMENDATIONS
@app.route("/health-recommendations")
def health_recommendations():
    if not _get_current_patient():
        return redirect(url_for("patient_login"))

    return render_template("health_recommendations.html")


# VIEW LAB REPORT
@app.route("/view-lab-report/<int:id>")
def view_lab_report(id):
    test = LabTest.query.get_or_404(id)

    return render_template(
        "view_lab_report.html",
        test=test
    )


# SAVE REPORT
@app.route("/save-report", methods=["POST"])
def save_report():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    title = (
        request.form.get("report_title")
        or request.form.get("title")
    )

    details = (
        request.form.get("report_details")
        or request.form.get("details")
    )

    report = Report(
        patient_id=patient.id,
        report_title=title,
        report_details=details,
        report_date=datetime.today().date()
    )

    db.session.add(report)
    db.session.commit()

    return redirect(url_for("reports"))


# COMPLETE LAB REPORT
@app.route(
    "/complete-lab-report/<int:id>",
    methods=["GET", "POST"]
)
def complete_lab_report(id):
    test = LabTest.query.get_or_404(id)

    if request.method == "POST":
        test.result = request.form.get("result")
        test.unit = request.form.get("unit")
        test.reference_range = request.form.get("reference_range")
        test.interpretation = request.form.get("interpretation")
        test.remarks = request.form.get("remarks")
        test.verified_by = request.form.get("verified_by")
        test.status = "Completed"
        test.completed_date = datetime.now().strftime("%d-%m-%Y")

        notification = Notification(
            target_audience=test.patient_name,
            severity="Success",
            message=(
                f"Your {test.test_name} test has been completed. "
                "Click 'View Report' to see your laboratory report."
            ),
            is_active=True
        )

        db.session.add(notification)
        db.session.commit()

        flash(
            "Laboratory report saved successfully.",
            "success"
        )
        return redirect(url_for("laboratory_dashboard"))

    return render_template(
        "complete_lab_report.html",
        test=test
    )


import os
from datetime import datetime, timedelta

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, jsonify, flash
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from models import (
    db, Patient, Appointment, Report, User, Prescription, LabTest,
    AmbulanceUnit, AmbulanceBooking, Notification, Ward, Medicine,
    AuditLog, Analyzer, Hospital, HospitalMembership
)

app = Flask(__name__)

# CONFIGURATION
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
app.config["SQLALCHEMY_DATABASE_URI"] = (
    "sqlite:///" + os.path.join(BASE_DIR, "careorbit.db")
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = "careorbit_secret_key_123"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=31)

UPLOAD_FOLDER = os.path.join("static", "uploads")
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

# DATABASE INITIALIZATION & SAFE SQLITE MIGRATIONS
db.init_app(app)

with app.app_context():
    db.create_all()

    with db.engine.begin() as connection:

        # Appointment migrations
        appointment_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(appointment)"
            ).fetchall()
        }

        if "doctor_id" not in appointment_columns:
            connection.exec_driver_sql(
                "ALTER TABLE appointment "
                "ADD COLUMN doctor_id INTEGER REFERENCES user(id)"
            )

        if "prescription" not in appointment_columns:
            connection.exec_driver_sql(
                "ALTER TABLE appointment ADD COLUMN prescription TEXT"
            )

        if "hospital_id" not in appointment_columns:
            connection.exec_driver_sql(
                "ALTER TABLE appointment "
                "ADD COLUMN hospital_id INTEGER REFERENCES hospital(id)"
            )

        # Prescription ownership & hospital migrations
        prescription_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(prescription)"
            ).fetchall()
        }

        if "patient_id" not in prescription_columns:
            connection.exec_driver_sql(
                "ALTER TABLE prescription "
                "ADD COLUMN patient_id INTEGER REFERENCES patient(id)"
            )

        if "appointment_id" not in prescription_columns:
            connection.exec_driver_sql(
                "ALTER TABLE prescription "
                "ADD COLUMN appointment_id INTEGER REFERENCES appointment(id)"
            )

        if "hospital_id" not in prescription_columns:
            connection.exec_driver_sql(
                "ALTER TABLE prescription "
                "ADD COLUMN hospital_id INTEGER REFERENCES hospital(id)"
            )

        # Report hospital migration
        report_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(report)"
            ).fetchall()
        }

        if "hospital_id" not in report_columns:
            connection.exec_driver_sql(
                "ALTER TABLE report "
                "ADD COLUMN hospital_id INTEGER REFERENCES hospital(id)"
            )

        # Backfill only when a patient name has exactly one match.
        connection.exec_driver_sql("""
            UPDATE prescription
            SET patient_id = (
                SELECT MIN(p.id)
                FROM patient p
                WHERE p.full_name = prescription.patient_name
            )
            WHERE patient_id IS NULL
              AND (
                  SELECT COUNT(*)
                  FROM patient p
                  WHERE p.full_name = prescription.patient_name
              ) = 1
        """)

        unresolved_count = connection.exec_driver_sql("""
            SELECT COUNT(*)
            FROM prescription
            WHERE patient_id IS NULL
        """).scalar_one()

        if unresolved_count:
            app.logger.warning(
                "%s prescriptions need manual ownership review.",
                unresolved_count
            )


# IMAGE UPLOAD SETTINGS
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def _normalize_email(raw_email):
    return (raw_email or "").strip().lower()


def _is_valid_email(email):
    if not email or "@" not in email:
        return False
    local, _, domain = email.partition("@")
    return (
        bool(local)
        and "." in domain
        and not domain.startswith(".")
        and not domain.endswith(".")
    )


def _get_current_patient():
    patient_id = session.get("patient_id")
    if not patient_id:
        return None

    patient = db.session.get(Patient, patient_id)
    if not patient:
        session.clear()
        return None

    return patient


# HELPER FUNCTION FOR PROFILE CHECK
def is_profile_complete(patient):
    if not patient:
        return False

    contact = (
        getattr(patient, "emergency_contact", None)
        or getattr(patient, "phone", None)
    )

    required_fields = [
        patient.age,
        patient.gender,
        patient.blood_group,
        patient.address,
        contact,
        patient.medical_history
    ]

    return all(
        field is not None and str(field).strip() != ""
        for field in required_fields
    )


# PHASE 2 HELPERS: APPROVED HOSPITALS, ACTIVE HOSPITAL & RECORD SEPARATION
def get_approved_hospitals_for_patient(patient_id):
    return (
        db.session.query(Hospital)
        .join(
            HospitalMembership,
            (HospitalMembership.hospital_id == Hospital.id)
            & (HospitalMembership.patient_id == patient_id)
            & (HospitalMembership.status == "Approved"),
        )
        .filter(Hospital.is_active.is_(True))
        .order_by(Hospital.name.asc())
        .all()
    )


def get_active_hospital_for_patient(patient_id):
    approved_hospitals = get_approved_hospitals_for_patient(patient_id)
    approved_by_id = {h.id: h for h in approved_hospitals}

    active_id = session.get("active_hospital_id")
    if active_id in approved_by_id:
        return approved_by_id[active_id]

    if approved_hospitals:
        session["active_hospital_id"] = approved_hospitals[0].id
        return approved_hospitals[0]

    session.pop("active_hospital_id", None)
    return None


def _filter_by_active_hospital(query, model_cls, active_hospital):
    if active_hospital:
        return query.filter(
            (model_cls.hospital_id == active_hospital.id)
            | (model_cls.hospital_id.is_(None))
        )
    return query


# HELPER FUNCTION FOR DOCTOR AUTHENTICATION
def get_current_doctor():
    if session.get("role") != "doctor" or not session.get("user_id"):
        return None

    doctor = db.session.get(User, session["user_id"])

    if not doctor:
        return None

    if (
        doctor.role != "doctor"
        or doctor.verification_status != "Approved"
        or doctor.status != "Active"
    ):
        return None

    return doctor


def get_owned_appointment_or_redirect(appointment_id, doctor):
    appt = db.session.get(Appointment, appointment_id)

    if not appt:
        flash("Appointment not found.", "danger")
        return None, redirect(url_for("doctor_dashboard"))

    if appt.doctor_id != doctor.id:
        flash(
            "You are not authorized to access or modify another doctor's appointment.",
            "danger"
        )
        return None, redirect(url_for("doctor_dashboard"))

    return appt, None


# HOME
@app.route("/")
def home():
    return render_template("index.html")


# PATIENT REGISTER
@app.route("/patient-register", methods=["GET", "POST"])
def patient_register():
    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()
        email = _normalize_email(request.form.get("email"))
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not full_name:
            flash("Full name is required.", "danger")
            return redirect(url_for("patient_register"))

        if not _is_valid_email(email):
            flash("Please enter a valid email address.", "danger")
            return redirect(url_for("patient_register"))

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "danger")
            return redirect(url_for("patient_register"))

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("patient_register"))

        if Patient.query.filter(db.func.lower(Patient.email) == email).first():
            flash("Email already registered.", "danger")
            return redirect(url_for("patient_register"))

        patient = Patient(
            full_name=full_name,
            email=email,
            password=generate_password_hash(password),
        )
        db.session.add(patient)
        db.session.commit()

        flash("Registration successful! Please login.", "success")
        return redirect(url_for("patient_login"))

    return render_template("patient_register.html")


# PATIENT LOGIN
@app.route("/patient-login", methods=["GET", "POST"])
def patient_login():
    if request.method == "POST":
        email = _normalize_email(request.form.get("email"))
        password = request.form.get("password") or ""
        remember = bool(request.form.get("remember"))

        if not email or not password:
            flash("Email and password are required.", "danger")
            return redirect(url_for("patient_login"))

        if not _is_valid_email(email):
            flash("Please enter a valid email address.", "danger")
            return redirect(url_for("patient_login"))

        patient = Patient.query.filter(db.func.lower(Patient.email) == email).first()

        password_ok = False
        if patient and patient.password:
            if patient.password.startswith(("scrypt:", "pbkdf2:")):
                password_ok = check_password_hash(patient.password, password)
            else:
                password_ok = patient.password == password
                if password_ok:
                    patient.password = generate_password_hash(password)
                    db.session.commit()

        if patient and password_ok:
            session.clear()
            session.permanent = remember
            session["role"] = "patient"
            session["patient_id"] = patient.id
            session["patient_name"] = patient.full_name
            get_active_hospital_for_patient(patient.id)

            flash("Login successful!", "success")

            if not is_profile_complete(patient):
                flash(
                    "Please complete your profile information to continue.",
                    "info"
                )
                return redirect(url_for("complete_profile"))

            return redirect(url_for("patient_dashboard"))

        flash("Invalid Email or Password.", "danger")
        return redirect(url_for("patient_login"))

    return render_template("patient_login.html")


def _handle_patient_profile_update(patient, redirect_target):
    if request.method == "POST":
        # Personal information
        full_name = (request.form.get("full_name") or "").strip()
        if full_name:
            patient.full_name = full_name
            session["patient_name"] = full_name

        age_raw = (request.form.get("age") or "").strip()
        if age_raw != "":
            if not age_raw.isdigit() or not (0 < int(age_raw) <= 130):
                flash("Please enter a valid age between 1 and 130.", "danger")
                return redirect(request.url)
            patient.age = int(age_raw)

        gender = (request.form.get("gender") or "").strip()
        if gender != "":
            patient.gender = gender

        phone = (request.form.get("phone") or "").strip()
        if phone != "" and hasattr(patient, "phone"):
            patient.phone = phone

        address = (request.form.get("address") or "").strip()
        if address != "":
            patient.address = address

        # Health information (blood group, emergency contact, medical history, existing conditions)
        blood_group = (request.form.get("blood_group") or "").strip()
        if blood_group != "":
            patient.blood_group = blood_group

        emergency_contact = (request.form.get("emergency_contact") or "").strip()
        if emergency_contact != "" and hasattr(patient, "emergency_contact"):
            patient.emergency_contact = emergency_contact

        medical_history = (request.form.get("medical_history") or "").strip()
        if medical_history != "":
            patient.medical_history = medical_history

        existing_conditions = (request.form.get("existing_conditions") or "").strip()
        if existing_conditions != "" and hasattr(patient, "existing_conditions"):
            patient.existing_conditions = existing_conditions

        db.session.commit()
        flash("Profile and health information updated successfully!", "success")
        return redirect(url_for(redirect_target))

    return None


# COMPLETE PROFILE
@app.route("/complete-profile", methods=["GET", "POST"])
def complete_profile():
    patient = _get_current_patient()
    if not patient:
        flash("Please log in first.", "danger")
        return redirect(url_for("patient_login"))

    resp = _handle_patient_profile_update(patient, "patient_dashboard")
    if resp:
        return resp

    return render_template("complete_profile.html", patient=patient)


# LOGOUT
@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("home"))


# PATIENT PRESCRIPTIONS
@app.route("/patient-prescriptions")
def patient_prescriptions():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    active_hospital = get_active_hospital_for_patient(patient.id)
    rx_query = Prescription.query.filter_by(patient_id=patient.id)
    rx_query = _filter_by_active_hospital(rx_query, Prescription, active_hospital)
    prescriptions = rx_query.order_by(Prescription.id.desc()).all()

    return render_template(
        "patient_prescriptions.html",
        prescriptions=prescriptions,
        patient_name=patient.full_name,
        active_hospital=active_hospital
    )


# PATIENT DASHBOARD
@app.route("/patient-dashboard")
def patient_dashboard():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    if not is_profile_complete(patient):
        flash(
            "Please complete your profile details first.",
            "warning"
        )
        return redirect(url_for("complete_profile"))

    active_hospital = get_active_hospital_for_patient(patient.id)
    approved_hospitals = get_approved_hospitals_for_patient(patient.id)

    next_steps = []

    appt_query = Appointment.query.filter_by(patient_id=patient.id)
    appt_query = _filter_by_active_hospital(appt_query, Appointment, active_hospital)
    appointments = appt_query.all()

    for appt in appointments:
        if (appt.status or "").lower() == "pending":
            next_steps.append({
                "title": "Appointment awaiting confirmation",
                "details": (
                    f"Your appointment with {appt.doctor_name} "
                    "is awaiting confirmation."
                ),
                "link": "/appointment"
            })

    lab_tests = LabTest.query.filter_by(
        patient_name=patient.full_name
    ).all()

    for lab_test in lab_tests:
        if (lab_test.status or "").lower() == "pending":
            next_steps.append({
                "title": "Lab test pending",
                "details": (
                    f"Your {lab_test.test_name} test is still pending."
                ),
                "link": "/patient-lab-reports"
            })

    return render_template(
        "patient_dashboard.html",
        patient_name=patient.full_name,
        patient=patient,
        active_hospital=active_hospital,
        approved_hospitals=approved_hospitals,
        next_steps=next_steps
    )


# PHASE 2: PATIENT HOSPITALS, MEMBERSHIP REQUESTS & ACTIVE HOSPITAL SWITCHING
@app.route("/patient/hospitals", methods=["GET"])
def patient_hospitals():
    patient = _get_current_patient()
    if not patient:
        flash("Please log in first.", "danger")
        return redirect(url_for("patient_login"))

    hospitals = Hospital.query.filter_by(is_active=True).order_by(Hospital.name.asc()).all()
    memberships = HospitalMembership.query.filter_by(patient_id=patient.id).all()
    membership_by_hospital = {m.hospital_id: m for m in memberships}
    active_hospital = get_active_hospital_for_patient(patient.id)

    return render_template(
        "patient_hospitals.html",
        patient=patient,
        hospitals=hospitals,
        membership_by_hospital=membership_by_hospital,
        active_hospital=active_hospital,
    )


@app.route("/patient/hospitals/<int:hospital_id>/request", methods=["POST"])
def request_hospital_membership(hospital_id):
    patient = _get_current_patient()
    if not patient:
        flash("Please log in first.", "danger")
        return redirect(url_for("patient_login"))

    hospital = Hospital.query.filter_by(id=hospital_id, is_active=True).first()
    if not hospital:
        flash("Selected hospital is not available.", "danger")
        return redirect(url_for("patient_hospitals"))

    existing = HospitalMembership.query.filter_by(
        patient_id=patient.id,
        hospital_id=hospital.id,
    ).first()

    if existing:
        if existing.status == "Approved":
            flash(f"You are already an approved member of {hospital.name}.", "info")
            return redirect(url_for("patient_hospitals"))
        if existing.status == "Pending":
            flash(f"Your membership request for {hospital.name} is already pending.", "info")
            return redirect(url_for("patient_hospitals"))

        existing.status = "Pending"
        existing.requested_at = datetime.utcnow()
        existing.updated_at = datetime.utcnow()
        db.session.commit()
        flash(f"Membership request re-submitted for {hospital.name}.", "success")
        return redirect(url_for("patient_hospitals"))

    membership = HospitalMembership(
        patient_id=patient.id,
        hospital_id=hospital.id,
        status="Pending",
    )
    db.session.add(membership)
    db.session.commit()
    flash(f"Membership request sent to {hospital.name}.", "success")
    return redirect(url_for("patient_hospitals"))


@app.route("/patient/hospitals/switch/<int:hospital_id>", methods=["POST"])
def switch_active_hospital(hospital_id):
    patient = _get_current_patient()
    if not patient:
        flash("Please log in first.", "danger")
        return redirect(url_for("patient_login"))

    membership = (
        db.session.query(HospitalMembership, Hospital)
        .join(Hospital, Hospital.id == HospitalMembership.hospital_id)
        .filter(
            HospitalMembership.patient_id == patient.id,
            HospitalMembership.hospital_id == hospital_id,
            HospitalMembership.status == "Approved",
            Hospital.is_active.is_(True),
        )
        .first()
    )

    if not membership:
        session.pop("active_hospital_id", None)
        flash("Access denied: you can only switch to an approved active hospital.", "danger")
        return redirect(url_for("patient_hospitals"))

    _, hospital = membership
    session["active_hospital_id"] = hospital.id
    flash(f"Active hospital switched to {hospital.name}.", "success")
    return redirect(url_for("patient_hospitals"))


# PATIENT AMBULANCE BOOKING
@app.route("/book-ambulance", methods=["POST"])
def book_ambulance():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    pickup_location = request.form.get(
        "pickup_location", ""
    ).strip()

    emergency_category = request.form.get(
        "emergency_category", "Emergency"
    ).strip()

    destination = request.form.get("destination", "").strip()
    description = request.form.get("description", "").strip()

    pickup_latitude = request.form.get("pickup_latitude")
    pickup_longitude = request.form.get("pickup_longitude")

    if not pickup_location:
        flash("Please enter your pickup location.", "warning")
        return redirect(url_for("patient_dashboard"))

    ambulance = AmbulanceUnit.query.filter_by(
        status="Available"
    ).first()

    if not ambulance:
        flash(
            "No ambulance is currently available. Please try again shortly.",
            "warning"
        )
        return redirect(url_for("patient_dashboard"))

    lat = None
    lng = None

    try:
        if pickup_latitude:
            lat = float(pickup_latitude)

        if pickup_longitude:
            lng = float(pickup_longitude)

    except (ValueError, TypeError):
        lat = None
        lng = None

    booking = AmbulanceBooking(
        patient_id=patient.id,
        ambulance_id=ambulance.id,
        emergency_category=emergency_category,
        description=description,
        pickup_location=pickup_location,
        pickup_latitude=lat,
        pickup_longitude=lng,
        destination=destination or None,
        status="Accepted",
        accepted_at=datetime.utcnow()
    )

    ambulance.status = "On Mission"
    ambulance.current_destination = (
        destination if destination else pickup_location
    )

    if lat is not None and lng is not None:
        ambulance.latitude = lat
        ambulance.longitude = lng

    db.session.add(booking)
    db.session.commit()

    flash(
        f"Ambulance {ambulance.vehicle_number} has been assigned successfully.",
        "success"
    )

    return redirect(url_for("patient_dashboard"))


# PATIENT PROFILE
@app.route("/patient-profile", methods=["GET", "POST"])
def patient_profile():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    resp = _handle_patient_profile_update(patient, "patient_profile")
    if resp:
        return resp

    return render_template(
        "patient_profile.html",
        patient=patient
    )


# SYMPTOM ANALYSIS
@app.route("/symptom-analysis")
def symptom_analysis():
    if not _get_current_patient():
        return redirect(url_for("patient_login"))

    return render_template("symptom_analysis.html")


@app.route("/patient-results")
def patient_results():
    if not _get_current_patient():
        return redirect(url_for("patient_login"))

    return render_template("result.html")


# AI ANALYSIS
@app.route("/analyze", methods=["POST"])
def analyze():
    if not _get_current_patient():
        return jsonify({
            "status": "error",
            "message": "Please login first."
        }), 401

    symptoms = request.form.get("symptoms", "").strip()

    if symptoms == "":
        return jsonify({
            "status": "error",
            "message": "Please enter symptoms."
        })

    uploaded_image = None

    if "image" in request.files:
        image = request.files["image"]

        if image.filename != "" and allowed_file(image.filename):
            filename = secure_filename(image.filename)
            image.save(
                os.path.join(app.config["UPLOAD_FOLDER"], filename)
            )
            uploaded_image = filename

    symptoms_lower = symptoms.lower()

    risk = "Low"
    recommendation = "Drink plenty of water and take proper rest."

    if "fever" in symptoms_lower:
        risk = "Moderate"
        recommendation = (
            "Monitor your temperature and consult a doctor "
            "if fever continues."
        )

    if (
        "chest pain" in symptoms_lower
        or "difficulty breathing" in symptoms_lower
    ):
        risk = "High"
        recommendation = "Seek immediate medical attention."

    return jsonify({
        "status": "success",
        "symptoms": symptoms,
        "risk": risk,
        "recommendation": recommendation,
        "uploaded_image": uploaded_image
    })


# APPOINTMENTS - PATIENT BOOKING & HISTORY
@app.route("/appointment")
def appointment():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    active_hospital = get_active_hospital_for_patient(patient.id)
    appt_query = Appointment.query.filter_by(patient_id=patient.id)
    appt_query = _filter_by_active_hospital(appt_query, Appointment, active_hospital)
    appointments = appt_query.order_by(Appointment.id.desc()).all()

    approved_doctors = User.query.filter_by(
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).order_by(User.full_name.asc()).all()

    doctors_by_id = {doc.id: doc for doc in approved_doctors}

    return render_template(
        "appointment.html",
        appointments=appointments,
        doctors=approved_doctors,
        doctors_by_id=doctors_by_id,
        patient=patient,
        active_hospital=active_hospital
    )


@app.route("/book-appointment", methods=["GET", "POST"])
def book_appointment():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    if request.method == "GET":
        return redirect(url_for("appointment"))

    if patient.age is None or not (patient.gender or "").strip():
        flash(
            "Please complete your age and gender in your patient profile before booking.",
            "warning"
        )
        return redirect(url_for("patient_profile"))

    doctor_id = request.form.get("doctor_id", type=int)

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).first()

    if not doctor:
        flash("Please select a valid approved and active doctor.", "danger")
        return redirect(url_for("appointment"))

    appt_date_str = request.form.get(
        "appointment_date", ""
    ).strip()

    try:
        appointment_date = datetime.strptime(
            appt_date_str, "%Y-%m-%d"
        ).date()
    except (ValueError, TypeError):
        flash("Please select a valid appointment date.", "danger")
        return redirect(url_for("appointment"))

    time_val = (
        request.form.get("appointment_time", "").strip()
        or request.form.get("time", "").strip()
    )

    symptoms = request.form.get("symptoms", "").strip()

    if not time_val or not symptoms:
        flash(
            "Please complete all appointment details.",
            "danger"
        )
        return redirect(url_for("appointment"))

    active_hospital = get_active_hospital_for_patient(patient.id)
    hospital_id = active_hospital.id if active_hospital else None
    if not hospital_id and doctor.hospital_name:
        matched_hospital = Hospital.query.filter_by(name=doctor.hospital_name).first()
        if matched_hospital:
            hospital_id = matched_hospital.id

    appointment_item = Appointment(
        patient_id=patient.id,
        doctor_id=doctor.id,
        hospital_id=hospital_id,
        patient_name=patient.full_name,
        doctor_name=doctor.full_name,
        age=patient.age,
        gender=patient.gender,
        symptoms=symptoms,
        appointment_date=appointment_date,
        appointment_time=time_val,
        time=time_val,
        status="Pending"
    )

    db.session.add(appointment_item)
    db.session.commit()

    flash("Appointment booked successfully.", "success")
    return redirect(url_for("appointment"))


# DOCTOR APPOINTMENTS LIST
@app.route("/doctor-appointments-list")
def doctor_appointments_list():
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appointments = Appointment.query.filter_by(
        doctor_id=doctor.id
    ).order_by(Appointment.id.desc()).all()

    pending_count = Appointment.query.filter_by(
        doctor_id=doctor.id,
        status="Pending"
    ).count()

    accepted_count = Appointment.query.filter_by(
        doctor_id=doctor.id,
        status="Accepted"
    ).count()

    return render_template(
        "doctor_appointment.html",
        appointments=appointments,
        pending_count=pending_count,
        accepted_count=accepted_count,
        doctor=doctor
    )


@app.route("/appointments/<int:patient_id>")
def doctor_appointments(patient_id):
    doctor = get_current_doctor()

    if not doctor:
        flash("Please login as a doctor.", "danger")
        return redirect(url_for("doctor_login"))

    patient = Patient.query.get_or_404(patient_id)

    appointments = Appointment.query.filter_by(
        patient_id=patient_id,
        doctor_id=doctor.id
    ).order_by(Appointment.id.desc()).all()

    if not appointments:
        flash(
            "No appointments for this patient are assigned to you.",
            "warning"
        )
        return redirect(url_for("doctor_appointments_list"))

    pending_count = sum(
        1 for item in appointments
        if item.status == "Pending"
    )

    accepted_count = sum(
        1 for item in appointments
        if item.status == "Accepted"
    )

    return render_template(
        "doctor_appointment.html",
        patient=patient,
        appointments=appointments,
        pending_count=pending_count,
        accepted_count=accepted_count,
        doctor=doctor
    )


# ACCEPT APPOINTMENT
@app.route(
    "/doctor/appointment/<int:appointment_id>/accept",
    methods=["POST"]
)
def accept_appointment(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    appt.status = "Accepted"
    db.session.commit()

    flash("Appointment accepted.", "success")
    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# DECLINE APPOINTMENT
@app.route(
    "/doctor/appointment/<int:appointment_id>/decline",
    methods=["POST"]
)
def decline_appointment(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    appt.status = "Declined"
    db.session.commit()

    flash("Appointment declined.", "warning")
    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# COMPLETE APPOINTMENT
@app.route(
    "/doctor/appointment/<int:appointment_id>/complete",
    methods=["POST"]
)
def complete_appointment(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    appt.status = "Completed"
    db.session.commit()

    flash("Appointment marked as completed.", "success")
    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# SAVE APPOINTMENT PRESCRIPTION
@app.route(
    "/doctor/appointment/<int:appointment_id>/prescription",
    methods=["POST"]
)
def add_appointment_prescription(appointment_id):
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    appt, redirect_resp = get_owned_appointment_or_redirect(
        appointment_id, doctor
    )

    if redirect_resp:
        return redirect_resp

    prescription_text = request.form.get(
        "prescription", ""
    ).strip()

    medicine_name = request.form.get(
        "medicine_name", ""
    ).strip()

    dosage = request.form.get(
        "dosage", ""
    ).strip()

    if not prescription_text and not (medicine_name and dosage):
        flash(
            "Please enter prescription details or medicine name and dosage.",
            "warning"
        )
        return redirect(
            request.referrer or url_for("doctor_dashboard")
        )

    if prescription_text:
        appt.prescription = prescription_text
    else:
        appt.prescription = f"{medicine_name} - {dosage}"

    if medicine_name and dosage:

        if not appt.patient_id:
            flash(
                "Cannot save prescription: appointment is not linked to a patient account.",
                "danger"
            )
            return redirect(
                request.referrer or url_for("doctor_dashboard")
            )

        rx = Prescription(
            patient_id=appt.patient_id,
            appointment_id=appt.id,
            hospital_id=appt.hospital_id,
            patient_name=appt.patient_name,
            medicine_name=medicine_name,
            dosage=dosage,
            doctor_name=doctor.full_name,
            status="Active"
        )

        db.session.add(rx)

    db.session.commit()

    flash(
        "Prescription saved for the appointment.",
        "success"
    )

    return redirect(
        request.referrer or url_for("doctor_dashboard")
    )


# REPORTS
@app.route("/reports")
def reports():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    active_hospital = get_active_hospital_for_patient(patient.id)
    rep_query = Report.query.filter_by(patient_id=patient.id)
    rep_query = _filter_by_active_hospital(rep_query, Report, active_hospital)
    patient_reports = rep_query.all()

    return render_template(
        "reports.html",
        reports=patient_reports,
        active_hospital=active_hospital
    )


# LABORATORY DASHBOARD
@app.route("/laboratory-dashboard")
def laboratory_dashboard():
    tests = LabTest.query.all()
    return render_template(
        "laboratory_dashboard.html",
        tests=tests
    )


# PATIENT LAB REPORTS
@app.route("/patient-lab-reports")
def patient_lab_reports():
    patient = _get_current_patient()
    if not patient:
        flash("Please login first.", "danger")
        return redirect(url_for("patient_login"))

    tests = LabTest.query.filter_by(
        patient_name=patient.full_name
    ).all()

    return render_template(
        "patient_lab_reports.html",
        patient=patient,
        tests=tests
    )


# UPDATE LAB STATUS
@app.route("/update-lab-status/<int:id>/<status>")
def update_lab_status(id, status):
    test = LabTest.query.get_or_404(id)
    test.status = status

    if status == "Completed":
        notification = Notification(
            target_audience=test.patient_name,
            severity="Success",
            message=(
                f'Your "{test.test_name}" test has been completed.'
            ),
            is_active=True
        )
        db.session.add(notification)

    db.session.commit()

    flash(
        "Lab test status updated successfully.",
        "success"
    )
    return redirect(url_for("laboratory_dashboard"))


# HEALTH RECOMMENDATIONS
@app.route("/health-recommendations")
def health_recommendations():
    if not _get_current_patient():
        return redirect(url_for("patient_login"))

    return render_template("health_recommendations.html")


# VIEW LAB REPORT
@app.route("/view-lab-report/<int:id>")
def view_lab_report(id):
    test = LabTest.query.get_or_404(id)

    return render_template(
        "view_lab_report.html",
        test=test
    )


# SAVE REPORT
@app.route("/save-report", methods=["POST"])
def save_report():
    patient = _get_current_patient()
    if not patient:
        return redirect(url_for("patient_login"))

    title = (
        request.form.get("report_title")
        or request.form.get("title")
    )

    details = (
        request.form.get("report_details")
        or request.form.get("details")
    )

    active_hospital = get_active_hospital_for_patient(patient.id)

    report = Report(
        patient_id=patient.id,
        hospital_id=active_hospital.id if active_hospital else None,
        report_title=title,
        report_details=details,
        report_date=datetime.today().date()
    )

    db.session.add(report)
    db.session.commit()

    return redirect(url_for("reports"))


# COMPLETE LAB REPORT
@app.route(
    "/complete-lab-report/<int:id>",
    methods=["GET", "POST"]
)
def complete_lab_report(id):
    test = LabTest.query.get_or_404(id)

    if request.method == "POST":
        test.result = request.form.get("result")
        test.unit = request.form.get("unit")
        test.reference_range = request.form.get("reference_range")
        test.interpretation = request.form.get("interpretation")
        test.remarks = request.form.get("remarks")
        test.verified_by = request.form.get("verified_by")
        test.status = "Completed"
        test.completed_date = datetime.now().strftime("%d-%m-%Y")

        notification = Notification(
            target_audience=test.patient_name,
            severity="Success",
            message=(
                f"Your {test.test_name} test has been completed. "
                "Click 'View Report' to see your laboratory report."
            ),
            is_active=True
        )

        db.session.add(notification)
        db.session.commit()

        flash(
            "Laboratory report saved successfully.",
            "success"
        )
        return redirect(url_for("laboratory_dashboard"))

    return render_template(
        "complete_lab_report.html",
        test=test
    )


# LAB REQUEST
@app.route("/lab-request/<int:id>", methods=["GET", "POST"])
def lab_request(id):
    appt = Appointment.query.get_or_404(id)

    if request.method == "POST":
        test_name = request.form.get(
            "test_name", "General Blood Panel"
        ).strip()

        category = request.form.get(
            "category", "Pathology"
        ).strip()

        priority = request.form.get(
            "priority", "Normal"
        ).strip()

        notes = request.form.get(
            "notes", appt.symptoms
        ).strip()

        lab_item = LabTest(
            patient_name=appt.patient_name,
            test_name=test_name,
            category=category,
            status="Pending",
            date_requested=datetime.now().strftime("%d-%m-%Y"),
            doctor_name=appt.doctor_name,
            priority=priority,
            notes=notes,
            appointment_id=appt.id
        )

        db.session.add(lab_item)
        db.session.commit()

        flash("Lab test request created.", "success")
        return redirect(url_for("doctor_dashboard"))

    return render_template(
        "lab_request.html",
        appointment=appt
    )


# HOSPITAL DASHBOARD
@app.route("/hospital-dashboard")
def hospital_dashboard():
    wards = Ward.query.all()

    total_beds = sum(w.total_beds for w in wards)
    occupied_beds = sum(w.occupied_beds for w in wards)

    bed_occupancy = (
        round((occupied_beds / total_beds) * 100)
        if total_beds > 0 else 0
    )

    icu_ward = next(
        (
            w for w in wards
            if "icu" in (w.type or "").lower()
            or "icu" in (w.name or "").lower()
        ),
        None
    )

    icu_capacity = (
        round(
            (icu_ward.occupied_beds / icu_ward.total_beds) * 100
        )
        if icu_ward and icu_ward.total_beds > 0
        else 0
    )

    doctors_on_duty = User.query.filter_by(
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).count()

    opd_queue = Appointment.query.filter_by(
        status="Pending"
    ).count()

    services = [
        {
            "name": "Outpatient Department (OPD)",
            "description": "General & specialist consultations",
            "status": "Active"
        },
        {
            "name": "Diagnostic Laboratory",
            "description": "Pathology & sample testing",
            "status": "Active"
        },
        {
            "name": "Emergency & Ambulance",
            "description": "24/7 dispatch & trauma response",
            "status": "Active"
        }
    ]

    return render_template(
        "hospital_dashboard.html",
        hospital_name="CareOrbit General Hospital",
        bed_occupancy=bed_occupancy,
        icu_capacity=icu_capacity,
        doctors_on_duty=doctors_on_duty,
        opd_queue=opd_queue,
        wards=wards,
        services=services
    )