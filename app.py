
import os
from datetime import datetime, timedelta

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, jsonify, flash
)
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
        full_name = request.form.get("full_name")
        email = request.form.get("email")
        password = request.form.get("password")
        confirm_password = request.form.get("confirm_password")

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("patient_register"))

        if Patient.query.filter_by(email=email).first():
            flash("Email already registered.", "danger")
            return redirect(url_for("patient_register"))

        age_input = request.form.get("age")
        age_val = (
            int(age_input)
            if age_input and age_input.isdigit()
            else None
        )

        phone_val = (
            request.form.get("emergency_contact")
            or request.form.get("phone")
        )

        patient_kwargs = {
            "full_name": full_name,
            "email": email,
            "password": password,
            "age": age_val,
            "gender": request.form.get("gender"),
            "blood_group": request.form.get("blood_group"),
            "address": request.form.get("address"),
            "medical_history": request.form.get("medical_history")
        }

        if hasattr(Patient, "emergency_contact"):
            patient_kwargs["emergency_contact"] = phone_val

        if hasattr(Patient, "phone"):
            patient_kwargs["phone"] = phone_val

        patient = Patient(**patient_kwargs)
        db.session.add(patient)
        db.session.commit()

        flash("Registration successful! Please login.", "success")
        return redirect(url_for("patient_login"))

    return render_template("patient_register.html")


# PATIENT LOGIN
@app.route("/patient-login", methods=["GET", "POST"])
def patient_login():
    if request.method == "POST":
        email = request.form.get("email")
        password = request.form.get("password")
        remember = request.form.get("remember")

        patient = Patient.query.filter_by(
            email=email,
            password=password
        ).first()

        if patient:
            session.permanent = True if remember else False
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

# COMPLETE PROFILE
@app.route("/complete-profile", methods=["GET", "POST"])
def complete_profile():
    if "patient_id" not in session:
        flash("Please log in first.", "danger")
        return redirect(url_for("patient_login"))

    patient = Patient.query.get_or_404(session["patient_id"])

    if request.method == "POST":
        age_val = request.form.get("age")
        patient.age = (
            int(age_val)
            if age_val and age_val.isdigit()
            else patient.age
        )
        patient.gender = request.form.get("gender")
        patient.blood_group = request.form.get("blood_group")
        patient.address = request.form.get("address")
        patient.medical_history = request.form.get("medical_history")

        contact_val = (
            request.form.get("emergency_contact")
            or request.form.get("phone")
        )

        if hasattr(patient, "emergency_contact"):
            patient.emergency_contact = contact_val

        if hasattr(patient, "phone"):
            patient.phone = contact_val

        db.session.commit()
        flash("Profile updated successfully!", "success")
        return redirect(url_for("patient_dashboard"))

    return render_template("complete_profile.html", patient=patient)


# LOGOUT
@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


# PATIENT PRESCRIPTIONS
@app.route("/patient-prescriptions")
def patient_prescriptions():
    patient_id = session.get("patient_id")

    if not patient_id:
        return redirect(url_for("patient_login"))

    patient = db.session.get(Patient, patient_id)

    if not patient:
        session.pop("patient_id", None)
        session.pop("patient_name", None)
        flash("Please login again.", "warning")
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
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    patient = Patient.query.get_or_404(session["patient_id"])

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
        patient_name=session.get("patient_name", "Patient"),
        patient=patient,
        next_steps=next_steps
    )


# PATIENT AMBULANCE BOOKING
@app.route("/book-ambulance", methods=["POST"])
def book_ambulance():
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    patient = Patient.query.get_or_404(session["patient_id"])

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
@app.route("/patient-profile")
def patient_profile():
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    patient = Patient.query.get(session["patient_id"])

    return render_template(
        "patient_profile.html",
        patient=patient
    )


# SYMPTOM ANALYSIS
@app.route("/symptom-analysis")
def symptom_analysis():
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    return render_template("symptom_analysis.html")


@app.route("/patient-results")
def patient_results():
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    return render_template("result.html")


# AI ANALYSIS
@app.route("/analyze", methods=["POST"])
def analyze():
    if "patient_id" not in session:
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


# APPOINTMENTS - PATIENT BOOKING
@app.route("/appointment")
def appointment():
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    appointments = Appointment.query.filter_by(
        patient_id=session["patient_id"]
    ).order_by(Appointment.id.desc()).all()

    doctors = User.query.filter_by(
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).order_by(User.full_name.asc()).all()

    return render_template(
        "appointment.html",
        appointments=appointments,
        doctors=doctors
    )


@app.route("/book-appointment", methods=["GET", "POST"])
def book_appointment():
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    if request.method == "GET":
        return redirect(url_for("appointment"))

    patient = db.session.get(Patient, session["patient_id"])

    if not patient:
        flash(
            "Patient account not found. Please login again.",
            "danger"
        )
        return redirect(url_for("patient_login"))

    if patient.age is None or not patient.gender:
        flash(
            "Please complete your age and gender in your patient profile before booking.",
            "warning"
        )
        return redirect(url_for("appointment"))

    doctor_id = request.form.get("doctor_id", type=int)

    doctor = User.query.filter_by(
        id=doctor_id,
        role="doctor",
        verification_status="Approved",
        status="Active"
    ).first()

    if not doctor:
        flash("Please select a valid approved doctor.", "danger")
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
    if "patient_id" not in session:
        return redirect(url_for("patient_login"))

    patient_reports = Report.query.filter_by(
        patient_id=session["patient_id"]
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
    if "patient_id" not in session:
        flash("Please login first.", "danger")
        return redirect(url_for("patient_login"))

    patient = Patient.query.get_or_404(
        session["patient_id"]
    )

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
    if "patient_id" not in session:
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
    if "patient_id" not in session:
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
        patient_id=session["patient_id"],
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
        total_beds=total_beds,
        occupied_beds=occupied_beds,
        icu_capacity=icu_capacity,
        icu_ward=icu_ward,
        doctors_on_duty=doctors_on_duty,
        opd_queue=opd_queue,
        wards=wards,
        services=services
    )


# ADMIN WARDS
@app.route("/admin-wards")
def admin_wards():
    wards = Ward.query.all()

    return render_template(
        "admin_wards.html",
        wards=wards
    )


# ADD WARD
@app.route("/add-ward", methods=["GET", "POST"])
def add_ward():
    if request.method == "POST":
        ward = Ward(
            hospital_name=request.form.get(
                "hospital_name",
                "CareOrbit General Hospital"
            ),
            name=request.form.get("name", ""),
            type=request.form.get("type", "General"),
            total_beds=int(request.form.get("total_beds") or 0),
            occupied_beds=int(request.form.get("occupied_beds") or 0)
        )

        db.session.add(ward)
        db.session.commit()

        flash("Ward added successfully.", "success")
        return redirect(url_for("hospital_dashboard"))

    return render_template("add_ward.html")


# PHARMACY DASHBOARD
@app.route("/pharmacy-dashboard")
def pharmacy_dashboard():
    medicines = Medicine.query.all()
    prescriptions = Prescription.query.all()

    return render_template(
        "pharmacy_dashboard.html",
        medicines=medicines,
        prescriptions=prescriptions
    )

# ADMIN LOGIN
@app.route("/admin-login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        login = (
            request.form.get("login")
            or request.form.get("email")
        )
        password = request.form.get("password")

        admin_user = User.query.filter(
            ((User.username == login) | (User.email == login))
            & (User.role == "admin")
        ).first()

        if admin_user and admin_user.password == password:
            session["logged_in"] = True
            session["user_id"] = admin_user.id
            session["role"] = "admin"
            session["full_name"] = admin_user.full_name

            flash("Admin login successful.", "success")
            return redirect(url_for("admin_dashboard"))

        flash("Invalid admin credentials.", "danger")
        return redirect(url_for("admin_login"))

    return render_template("admin_login.html")


# ADMIN DASHBOARD
@app.route("/admin-dashboard")
def admin_dashboard():
    users = User.query.all()

    logs = AuditLog.query.order_by(
        AuditLog.timestamp.desc()
    ).limit(20).all()

    return render_template(
        "admin_dashboard.html",
        users=users,
        logs=logs
    )


# ADMIN SETTINGS
@app.route("/admin-settings", methods=["GET", "POST"])
def admin_settings():
    if request.method == "POST":
        flash("Settings saved.", "success")
        return redirect(url_for("admin_settings"))

    return render_template("admin_settings.html")


# SYSTEM NODES
@app.route("/system-nodes")
def system_nodes():
    analyzers = Analyzer.query.all()

    return render_template(
        "system_nodes.html",
        analyzers=analyzers
    )


# AUDIT LOGS
@app.route("/audit-logs")
def audit_logs():
    logs = AuditLog.query.order_by(
        AuditLog.timestamp.desc()
    ).all()

    return render_template(
        "audit_logs.html",
        logs=logs
    )


# ADMIN REGISTER
@app.route("/admin-register", methods=["GET", "POST"])
def admin_register():
    if request.method == "POST":
        flash(
            "Admin registration feature is processed.",
            "success"
        )
        return redirect(url_for("home"))

    return render_template("user_management.html")


# USER MANAGEMENT
@app.route("/user-management")
def user_management():
    users = User.query.all()

    return render_template(
        "user_management.html",
        users=users
    )


# EDIT USER
@app.route("/edit-user/<int:user_id>", methods=["GET", "POST"])
def edit_user(user_id):
    user = User.query.get_or_404(user_id)

    if request.method == "POST":
        user.full_name = request.form.get(
            "full_name", user.full_name
        )
        user.email = request.form.get(
            "email", user.email
        )
        user.role = request.form.get(
            "role", user.role
        )
        user.status = request.form.get(
            "status", user.status
        )

        db.session.commit()

        flash("User updated successfully.", "success")
        return redirect(url_for("user_management"))

    return render_template(
        "edit_user.html",
        user=user
    )


# DOCTOR LOGIN
@app.route("/doctor-login", methods=["GET", "POST"])
def doctor_login():
    if request.method == "POST":
        login = request.form.get("login")
        password = request.form.get("password")
        remember = request.form.get("remember")

        user = User.query.filter(
            ((User.username == login) | (User.email == login))
            & (User.role == "doctor")
        ).first()

        if user and user.password == password:

            if user.verification_status == "Pending":
                flash(
                    "Your account is under admin verification. "
                    "Please wait until it is approved.",
                    "warning"
                )
                return redirect(url_for("doctor_login"))

            if user.verification_status == "Rejected":
                flash(
                    f"Your account has been rejected. "
                    f"{user.admin_remark or ''}",
                    "danger"
                )
                return redirect(url_for("doctor_login"))

            session.permanent = True if remember else False
            session["logged_in"] = True
            session["user_id"] = user.id
            session["username"] = user.username
            session["full_name"] = user.full_name
            session["role"] = user.role.lower()

            flash(
                f"Welcome back, Dr. {user.full_name}!",
                "success"
            )
            return redirect(url_for("doctor_dashboard"))

        flash(
            "Invalid username/email or password.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    return render_template("doctor_login.html")


# DOCTOR DASHBOARD
@app.route("/doctor-dashboard")
def doctor_dashboard():
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    today = datetime.today().date()

    appointments_list = Appointment.query.filter_by(
        doctor_id=doctor.id
    ).order_by(
        Appointment.appointment_date.asc(),
        Appointment.id.desc()
    ).all()

    todays_count = Appointment.query.filter_by(
        doctor_id=doctor.id,
        appointment_date=today
    ).count()

    completed_visits = Appointment.query.filter_by(
        doctor_id=doctor.id,
        status="Completed"
    ).count()

    pending_visits = Appointment.query.filter_by(
        doctor_id=doctor.id,
        status="Pending"
    ).count()

    return render_template(
        "doctor_dashboard.html",
        appointments=appointments_list,
        todays_count=todays_count,
        completed_count=completed_visits,
        pending_count=pending_visits,
        doctor_name=doctor.full_name,
        doctor=doctor
    )


# DOCTOR PROFILE
@app.route("/doctor-profile")
def doctor_profile():
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    return render_template(
        "doctor_profile.html",
        doctor=doctor
    )


# DOCTOR PRESCRIPTIONS
@app.route("/prescriptions")
def prescriptions():
    doctor = get_current_doctor()

    if not doctor:
        flash(
            "Please login with an approved doctor account.",
            "danger"
        )
        return redirect(url_for("doctor_login"))

    rx_list = Prescription.query.filter_by(
        doctor_name=doctor.full_name
    ).all()

    return render_template(
        "prescriptions.html",
        prescriptions=rx_list,
        doctor=doctor
    )


# EMERGENCY CASES
@app.route("/emergency-cases")
def emergency_cases():
    bookings = AmbulanceBooking.query.order_by(
        AmbulanceBooking.id.desc()
    ).all()

    return render_template(
        "emergency_cases.html",
        bookings=bookings
    )


# PATIENT RECORDS
@app.route("/patient-records")
def patient_records():
    search = request.args.get("search", "").strip()

    if search:
        patients = Patient.query.filter(
            Patient.full_name.ilike(f"%{search}%")
        ).all()

        if not patients and search.isdigit():
            patient = Patient.query.get(int(search))

            if patient:
                patients = [patient]

    else:
        patients = Patient.query.all()

    return render_template(
        "patient_records.html",
        patients=patients,
        search=search
    )


# PATIENT RECORD DETAILS
@app.route("/patient-records/<int:patient_id>")
def patient_record(patient_id):
    patient = Patient.query.get_or_404(patient_id)

    appointment = Appointment.query.filter_by(
        patient_id=patient_id
    ).first()

    return render_template(
        "patient_details.html",
        patient=patient,
        appointment=appointment
    )


# PATIENT NOTIFICATIONS
@app.route("/patient-notifications")
def patient_notifications():
    if "patient_name" not in session:
        return redirect(url_for("patient_login"))

    notifications = Notification.query.filter_by(
        target_audience=session["patient_name"],
        is_active=True
    ).order_by(
        Notification.timestamp.desc()
    ).all()

    return render_template(
        "patient_notifications.html",
        notifications=notifications
    )


# DOCTOR REGISTER
@app.route("/doctor-register", methods=["GET", "POST"])
def doctor_register():
    if request.method == "POST":
        full_name = request.form["full_name"]
        username = request.form["username"]
        email = request.form["email"]
        phone = request.form["phone"]
        qualification = request.form["qualification"]
        specialization = request.form["specialization"]
        password = request.form["password"]
        confirm_password = request.form["confirm_password"]
        profile_photo = request.files.get("profile_photo")

        if password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("doctor_register"))

        if User.query.filter_by(username=username).first():
            flash("Username already exists.", "danger")
            return redirect(url_for("doctor_register"))

        if User.query.filter_by(email=email).first():
            flash("Email already registered.", "danger")
            return redirect(url_for("doctor_register"))

        profile_photo_filename = None

        if profile_photo and profile_photo.filename:
            profile_photo_filename = secure_filename(
                profile_photo.filename
            )
            profile_photo.save(
                os.path.join(
                    app.config["UPLOAD_FOLDER"],
                    profile_photo_filename
                )
            )

        doctor = User(
            full_name=full_name,
            username=username,
            email=email,
            phone=phone,
            qualification=qualification,
            specialization=specialization,
            profile_photo=profile_photo_filename,
            password=password,
            role="doctor",
            status="Active",
            verification_status="Pending",
            admin_remark=None
        )

        db.session.add(doctor)
        db.session.commit()

        flash(
            "Registration submitted successfully. "
            "Your account will be activated after admin verification.",
            "success"
        )
        return redirect(url_for("doctor_login"))

    return render_template("doctor_register.html")


# DOCTOR VERIFICATION
@app.route("/doctor-verification")
def doctor_verification():
    if "role" not in session or session["role"] != "admin":
        flash("Access denied.", "danger")
        return redirect(url_for("home"))

    doctors = User.query.filter_by(
        role="doctor",
        verification_status="Pending"
    ).all()

    pending_doctors = User.query.filter_by(
        role="doctor",
        verification_status="Pending"
    ).count()

    approved_doctors = User.query.filter_by(
        role="doctor",
        verification_status="Approved"
    ).count()

    rejected_doctors = User.query.filter_by(
        role="doctor",
        verification_status="Rejected"
    ).count()

    return render_template(
        "doctor_verification.html",
        doctors=doctors,
        pending_doctors=pending_doctors,
        approved_doctors=approved_doctors,
        rejected_doctors=rejected_doctors
    )


# APPROVE DOCTOR
@app.route("/approve-doctor/<int:doctor_id>")
def approve_doctor(doctor_id):
    if "role" not in session or session["role"] != "admin":
        flash("Access denied.", "danger")
        return redirect(url_for("home"))

    doctor = User.query.get_or_404(doctor_id)

    doctor.verification_status = "Approved"
    doctor.status = "Active"
    doctor.admin_remark = None

    notification = Notification(
        target_audience="Doctor",
        severity="Success",
        message=(
            f"Congratulations Dr. {doctor.full_name}! "
            "Your CareOrbit account has been approved by the admin."
        ),
        is_active=True
    )

    db.session.add(notification)
    db.session.commit()

    flash("Doctor approved successfully.", "success")
    return redirect(url_for("doctor_verification"))


# REJECT DOCTOR
@app.route("/reject-doctor/<int:doctor_id>")
def reject_doctor(doctor_id):
    if "role" not in session or session["role"] != "admin":
        flash("Access denied.", "danger")
        return redirect(url_for("home"))

    doctor = User.query.get_or_404(doctor_id)

    doctor.verification_status = "Rejected"
    doctor.status = "Inactive"
    doctor.admin_remark = (
        "Verification rejected by administrator."
    )

    notification = Notification(
        target_audience="doctor",
        severity="danger",
        message=(
            f"Doctor verification rejected for {doctor.full_name}."
        ),
        is_active=True
    )

    db.session.add(notification)
    db.session.commit()

    flash("Doctor rejected.", "warning")
    return redirect(url_for("doctor_verification"))


# DELETE USER
@app.route("/delete-user/<int:user_id>")
def delete_user(user_id):
    user = User.query.get_or_404(user_id)

    db.session.delete(user)
    db.session.commit()

    flash("User deleted successfully.", "success")
    return redirect(url_for("user_management"))


# EDIT DOCTOR PROFILE
@app.route("/edit-doctor-profile", methods=["GET", "POST"])
def edit_doctor_profile():
    if "role" not in session or session["role"] != "doctor":
        flash("Access denied.", "danger")
        return redirect(url_for("home"))

    doctor = User.query.get_or_404(session["user_id"])

    if request.method == "POST":
        doctor.full_name = request.form.get("full_name")
        doctor.email = request.form.get("email")
        doctor.phone = request.form.get("phone")
        doctor.qualification = request.form.get("qualification")
        doctor.specialization = request.form.get("specialization")
        doctor.experience = request.form.get("experience")

        profile_photo = request.files.get("profile_photo")

        if profile_photo and profile_photo.filename != "":
            filename = secure_filename(profile_photo.filename)
            filepath = os.path.join(
                app.config["UPLOAD_FOLDER"],
                filename
            )
            profile_photo.save(filepath)
            doctor.profile_photo = filename

        db.session.commit()

        session["full_name"] = doctor.full_name

        flash("Profile updated successfully.", "success")
        return redirect(url_for("doctor_dashboard"))

    return render_template(
        "edit_doctor_profile.html",
        doctor=doctor
    )


# RUN APPLICATION
if __name__ == "__main__":
    app.run(debug=True)
