from datetime import datetime
from app import db


class Session(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), unique=True, nullable=False)
    report_date = db.Column(db.String(20), nullable=False)
    club_name = db.Column(db.String(100), nullable=False)
    validation_results = db.Column(db.Text, nullable=True)

    # Per-session email template
    email_subject = db.Column(db.String(255), nullable=True)
    email_body_html = db.Column(db.Text, nullable=True)

    skaters = db.relationship('Skater', backref='session', lazy=True, cascade="all, delete-orphan")
    coach_links = db.relationship('CoachLink', backref='session', lazy=True, cascade="all, delete-orphan")


class Skater(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    normalized_name = db.Column(db.String(150), nullable=False, index=True)
    session_id = db.Column(db.Integer, db.ForeignKey('session.id'), nullable=False)

    group_name = db.Column(db.String(100), nullable=True)
    skater_data = db.Column(db.Text, nullable=False)

    # Parent contact info & email delivery tracking
    parent_name = db.Column(db.String(150), nullable=True)
    parent_email = db.Column(db.String(255), nullable=True)
    email_sent_at = db.Column(db.DateTime, nullable=True)

    # Final coordinator-approved values stamped onto the PDF
    coach_name = db.Column(db.String(150), nullable=True)
    coach_comments = db.Column(db.Text, nullable=True)
    comment_status = db.Column(db.String(20), nullable=True)  # None, 'Pending', 'Approved', 'Rejected'

    assignments = db.relationship('CoachAssignment', backref='skater', lazy=True, cascade="all, delete-orphan")


class CoachLink(db.Model):
    """A single magic link sent to a coach for either a group or custom list of skaters."""
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('session.id'), nullable=False)
    token = db.Column(db.String(100), unique=True, nullable=False, index=True)
    label = db.Column(db.String(150), nullable=False)  # e.g., "01 Blue" or "Coach Sarah - Custom"
    coach_name = db.Column(db.String(150), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    assignments = db.relationship('CoachAssignment', backref='coach_link', lazy=True, cascade="all, delete-orphan")


class CoachAssignment(db.Model):
    """Links a specific skater to a CoachLink and stores that coach's individual comment."""
    id = db.Column(db.Integer, primary_key=True)
    coach_link_id = db.Column(db.Integer, db.ForeignKey('coach_link.id'), nullable=False)
    skater_id = db.Column(db.Integer, db.ForeignKey('skater.id'), nullable=False)

    coach_name = db.Column(db.String(150), nullable=True)
    comment = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=True)  # None, 'Submitted', 'Approved', 'Rejected'
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('coach_link_id', 'skater_id', name='uq_coach_link_skater'),
    )
