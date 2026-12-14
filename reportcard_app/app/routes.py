import io
import json
import os
import secrets
from collections import defaultdict
from datetime import date, datetime

from flask import (
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

from app import app, db
from app.drive_exporter import (
    create_drive_folder,
    export_session_to_drive,
    list_drive_subfolders,
)
from app.emailer import (
    DEFAULT_EMAIL_BODY_HTML,
    DEFAULT_EMAIL_SUBJECT,
    group_skaters_by_parent_email,
    render_email_template,
    send_gmail_message,
)
from app.models import CoachAssignment, CoachLink, Session, Skater
from app.pdf_generator import (
    _resolve_coach_and_comments,
    generate_session_zip_bytes,
    generate_skater_pdf_bytes,
)
from app.processing import (
    import_contacts_for_session,
    process_and_save_to_db,
    rerun_validation,
    validate_and_load_data,
)


@app.route('/')
def dashboard():
    """Displays the main dashboard with a list of all sessions."""
    sessions = Session.query.order_by(Session.report_date.desc()).all()
    return render_template('dashboard.html', sessions=sessions)


@app.route('/upload', methods=['GET', 'POST'])
def upload_files():
    """Handles the file upload form (with optional contacts file)."""
    if request.method == 'POST':
        session_name = request.form.get('session_name', '').strip()
        club_name = request.form.get('club_name', '').strip()
        report_date = request.form.get('report_date', '').strip()
        achievements_file = request.files.get('achievements_file')
        evaluations_file = request.files.get('evaluations_file')
        contacts_file = request.files.get('contacts_file')

        if not all([session_name, club_name, report_date, achievements_file, evaluations_file]):
            flash('Session details, Achievements, and Evaluations files are required.', 'error')
            return redirect(request.url)

        secure_session_name = secure_filename(f"{report_date}_{session_name}")
        session_path = os.path.join(app.config['UPLOAD_FOLDER'], secure_session_name)
        os.makedirs(session_path, exist_ok=True)

        achievements_file.save(os.path.join(session_path, "upload1.xlsx"))
        evaluations_file.save(os.path.join(session_path, "upload2.xlsx"))

        for stale in ('contacts.xlsx', 'contacts.csv'):
            stale_path = os.path.join(session_path, stale)
            if os.path.exists(stale_path):
                os.remove(stale_path)

        if contacts_file and contacts_file.filename:
            ext = '.csv' if contacts_file.filename.lower().endswith('.csv') else '.xlsx'
            contacts_file.save(os.path.join(session_path, f"contacts{ext}"))

        validation_results = validate_and_load_data(session_path, session_name)

        if validation_results['success']:
            existing_session = Session.query.filter_by(name=session_name).first()
            validation_results['session_exists'] = bool(existing_session)

            session['confirmation_data'] = validation_results
            session['form_data'] = {'club_name': club_name, 'report_date': report_date}
            return redirect(url_for('confirm_session'))
        else:
            flash(f"Validation Error: {validation_results['message']}", 'error')
            return redirect(url_for('upload_files'))

    today_date = date.today().strftime('%Y-%m-%d')
    return render_template('upload.html', today_date=today_date)


@app.route('/confirm', methods=['GET', 'POST'])
def confirm_session():
    """Confirms validated upload details and imports data into SQLite."""
    confirmation_data = session.get('confirmation_data')
    form_data = session.get('form_data')
    if not confirmation_data or not form_data:
        flash('Session data not found. Please start over.', 'error')
        return redirect(url_for('upload_files'))

    if request.method == 'POST':
        replace_existing = request.form.get('replace') == 'true'
        session_name = confirmation_data['form_session_name']

        success, new_session_id = process_and_save_to_db(
            session_path=confirmation_data['session_path'],
            session_name=session_name,
            club_name=form_data['club_name'],
            report_date=form_data['report_date'],
            replace=replace_existing
        )

        session.pop('confirmation_data', None)
        session.pop('form_data', None)

        if success:
            flash('Session data has been successfully saved and processed.', 'success')
            return redirect(url_for('validation_results', session_id=new_session_id))
        else:
            flash('An error occurred while saving the data.', 'error')
            return redirect(url_for('upload_files'))

    return render_template('confirm.html', data=confirmation_data)


@app.route('/session/<int:session_id>/validation')
def validation_results(session_id):
    """Displays missing-ribbon validation results for a session."""
    session_obj = Session.query.get_or_404(session_id)
    results = json.loads(session_obj.validation_results) if session_obj.validation_results else []
    return render_template('validation_results.html', session=session_obj, results=results)


@app.route('/autofix_achievement', methods=['POST'])
def autofix_achievement():
    """Applies a suggested achievement date to a skater's stored JSON and re-validates."""
    session_id = request.form.get('session_id', type=int)
    skater_name = request.form.get('skater_name', '').strip()
    ribbon_name = request.form.get('ribbon_name', '').strip()
    suggested_date = request.form.get('suggested_date', '').strip()

    skater = Skater.query.filter_by(session_id=session_id, name=skater_name).first()
    if skater and ribbon_name and suggested_date:
        skater_data = json.loads(skater.skater_data)
        skater_data[ribbon_name] = suggested_date
        skater.skater_data = json.dumps(skater_data)
        db.session.commit()

        rerun_validation(session_id)
        flash(f"Achievement '{ribbon_name}' for {skater_name} has been auto-fixed.", 'success')
    else:
        flash("Could not find the specified skater to apply the fix.", 'error')

    return redirect(url_for('validation_results', session_id=session_id))


@app.route('/session/<int:session_id>')
def session_detail(session_id):
    """Displays session groups, individual skaters, and all active coach magic links."""
    session_obj = Session.query.get_or_404(session_id)
    skaters = sorted(session_obj.skaters, key=lambda s: s.name or '')

    skaters_by_group = defaultdict(list)
    for skater in skaters:
        skaters_by_group[skater.group_name or 'Unassigned'].append(skater)

    coach_links = CoachLink.query.filter_by(session_id=session_id).order_by(CoachLink.created_at.desc()).all()
    validation_count = len(json.loads(session_obj.validation_results)) if session_obj.validation_results else 0
    contacts_count = sum(1 for s in skaters if s.parent_email)
    sent_count = sum(1 for s in skaters if s.email_sent_at)

    root_folder_id = app.config.get('GOOGLE_DRIVE_FOLDER_ID', '')

    return render_template(
        'session_detail.html',
        session=session_obj,
        skaters_by_group=skaters_by_group,
        coach_links=coach_links,
        validation_count=validation_count,
        contacts_count=contacts_count,
        total_skaters=len(skaters),
        sent_count=sent_count,
        current_user_email=session.get('user_email', ''),
        drive_configured=bool(root_folder_id),
        drive_root_id=root_folder_id,
        last_drive_url=session.pop('last_drive_url', None),
    )


@app.route('/api/drive/folders', methods=['GET'])
def api_list_drive_folders():
    """Lists subfolders inside a Google Drive folder for the in-app folder browser."""
    token_data = session.get('google_token')
    if not token_data:
        return jsonify({'error': 'Not authenticated. Please log out and back in.'}), 401

    parent_id = request.args.get('parent_id', '').strip() or app.config.get('GOOGLE_DRIVE_FOLDER_ID', '')
    if not parent_id:
        return jsonify({'error': 'GOOGLE_DRIVE_FOLDER_ID is not configured.'}), 400

    try:
        folders = list_drive_subfolders(token_data, parent_id)
        return jsonify({'folders': folders})
    except Exception as e:
        app.logger.error(f"Drive folder list failed: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/drive/folders', methods=['POST'])
def api_create_drive_folder():
    """Creates a new subfolder inside the currently browsed Google Drive folder."""
    token_data = session.get('google_token')
    if not token_data:
        return jsonify({'error': 'Not authenticated. Please log out and back in.'}), 401

    payload = request.get_json(silent=True) or {}
    folder_name = (payload.get('name') or '').strip()
    parent_id = (payload.get('parent_id') or '').strip() or app.config.get('GOOGLE_DRIVE_FOLDER_ID', '')

    if not folder_name:
        return jsonify({'error': 'Folder name cannot be empty.'}), 400
    if not parent_id:
        return jsonify({'error': 'Parent folder ID is missing.'}), 400

    try:
        created = create_drive_folder(token_data, folder_name, parent_id)
        return jsonify(created), 201
    except Exception as e:
        app.logger.error(f"Drive folder creation failed: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/session/<int:session_id>/export_drive', methods=['POST'])
def export_session_drive(session_id):
    """Exports approved (or all) report card PDFs to the selected Google Shared Drive folder."""
    session_obj = Session.query.get_or_404(session_id)
    token_data = session.get('google_token')
    default_folder_id = app.config.get('GOOGLE_DRIVE_FOLDER_ID')

    if not token_data:
        return redirect(url_for('auth.login'))

    target_folder_id = request.form.get('target_folder_id', '').strip() or default_folder_id
    if not target_folder_id:
        flash("GOOGLE_DRIVE_FOLDER_ID is not set in .env.", "error")
        return redirect(url_for('session_detail', session_id=session_id))

    approved_only = request.form.get('approved_only', '1') == '1'
    create_subfolder = request.form.get('create_subfolder') == '1'

    try:
        created, updated, folder_url = export_session_to_drive(
            token_data=token_data,
            session_obj=session_obj,
            target_folder_id=target_folder_id,
            approved_only=approved_only,
            create_subfolder=create_subfolder,
        )
        if created == 0 and updated == 0:
            flash("No approved report cards are ready to export to Google Drive yet.", "info")
        else:
            session['last_drive_url'] = folder_url
            flash(
                f"Exported to Google Drive ({created} uploaded, {updated} updated).",
                "success",
            )
    except Exception as e:
        app.logger.error(f"Google Drive export failed: {e}", exc_info=True)
        flash(f"Google Drive export failed: {e}", "error")

    return redirect(url_for('session_detail', session_id=session_id))


@app.route('/session/<int:session_id>/upload_contacts', methods=['POST'])
def upload_session_contacts(session_id):
    """Uploads a Registered Skaters Excel/CSV file to populate parent emails on an existing session."""
    session_obj = Session.query.get_or_404(session_id)
    contacts_file = request.files.get('contacts_file')
    next_page = request.form.get('next') or url_for('session_detail', session_id=session_id)

    if not contacts_file or not contacts_file.filename:
        flash('Please select a Registered Skaters (.xlsx or .csv) file to upload.', 'error')
        return redirect(next_page)

    ext = '.csv' if contacts_file.filename.lower().endswith('.csv') else '.xlsx'
    temp_path = os.path.join(app.config['UPLOAD_FOLDER'], f"session_{session_id}_contacts{ext}")
    contacts_file.save(temp_path)

    ok, err, matched, total = import_contacts_for_session(session_id, temp_path)
    if ok:
        flash(f"Contacts imported: matched {matched} of {total} skaters in '{session_obj.name}'.", 'success')
    else:
        flash(f"Contacts import failed: {err}", 'error')

    return redirect(next_page)


@app.route('/session/<int:session_id>/email', methods=['GET', 'POST'])
def session_email(session_id):
    """Manages per-session HTML email template, recipient preview, and sending."""
    session_obj = Session.query.get_or_404(session_id)

    if request.method == 'POST':
        session_obj.email_subject = request.form.get('email_subject', '').strip()
        session_obj.email_body_html = request.form.get('email_body_html', '').strip()
        db.session.commit()
        flash("Email template saved for this session.", "success")
        return redirect(url_for('session_email', session_id=session_id))

    subject_template = session_obj.email_subject or DEFAULT_EMAIL_SUBJECT
    body_template = session_obj.email_body_html or DEFAULT_EMAIL_BODY_HTML

    skaters = sorted(session_obj.skaters, key=lambda s: s.name or '')
    families = group_skaters_by_parent_email(skaters)
    missing_email_skaters = [s for s in skaters if not s.parent_email]

    ready_families = [f for f in families if f['unsent_approved']]

    if families:
        sample_family = families[0]
        preview_subject = render_email_template(
            subject_template, session_obj, sample_family['skaters'], sample_family['parent_name']
        )
        preview_html = render_email_template(
            body_template, session_obj, sample_family['skaters'], sample_family['parent_name']
        )
    elif skaters:
        preview_subject = render_email_template(subject_template, session_obj, [skaters[0]], "Sample Parent")
        preview_html = render_email_template(body_template, session_obj, [skaters[0]], "Sample Parent")
    else:
        preview_subject = subject_template
        preview_html = body_template

    return render_template(
        'session_email.html',
        session=session_obj,
        subject_template=subject_template,
        body_template=body_template,
        preview_subject=preview_subject,
        preview_html=preview_html,
        families=families,
        ready_families=ready_families,
        missing_email_skaters=missing_email_skaters,
        sender_email=session.get('user_email', ''),
    )


@app.route('/session/<int:session_id>/email/test', methods=['POST'])
def send_session_test_email(session_id):
    """Sends a test email (with a sample PDF attached) to the logged-in admin."""
    session_obj = Session.query.get_or_404(session_id)
    token_data = session.get('google_token')
    sender_email = session.get('user_email')
    if not token_data or not sender_email:
        return redirect(url_for('auth.login'))

    subject_template = request.form.get('email_subject', '').strip() or session_obj.email_subject or DEFAULT_EMAIL_SUBJECT
    body_template = request.form.get('email_body_html', '').strip() or session_obj.email_body_html or DEFAULT_EMAIL_BODY_HTML

    session_obj.email_subject = subject_template
    session_obj.email_body_html = body_template
    db.session.commit()

    skaters = sorted(session_obj.skaters, key=lambda s: s.name or '')
    sample_skater = next((s for s in skaters if s.comment_status == 'Approved'), None) or (skaters[0] if skaters else None)
    sample_list = [sample_skater] if sample_skater else []

    subject = "[TEST] " + render_email_template(
        subject_template, session_obj, sample_list, getattr(sample_skater, 'parent_name', 'Test Parent')
    )
    html_body = render_email_template(
        body_template, session_obj, sample_list, getattr(sample_skater, 'parent_name', 'Test Parent')
    )

    attachments = []
    if sample_skater:
        pdf_bytes, filename = generate_skater_pdf_bytes(sample_skater)
        attachments.append((pdf_bytes, filename))

    try:
        send_gmail_message(token_data, sender_email, sender_email, subject, html_body, attachments)
        flash(f"Test email sent to {sender_email} (attached sample PDF for {sample_skater.name if sample_skater else 'none'}).", "success")
    except Exception as e:
        app.logger.error(f"Test email failed: {e}", exc_info=True)
        flash(f"Test email failed: {e}", "error")

    return redirect(url_for('session_email', session_id=session_id))


@app.route('/session/<int:session_id>/email/send_one', methods=['POST'])
def send_single_session_email(session_id):
    """JSON endpoint to send report card PDF(s) to a single family for live batch progress."""
    session_obj = Session.query.get_or_404(session_id)
    token_data = session.get('google_token')
    sender_email = session.get('user_email')
    if not token_data or not sender_email:
        return jsonify({'ok': False, 'error': 'Session expired. Please log in again.'}), 401

    payload = request.get_json(silent=True) or {}
    target_email = (payload.get('target_email') or '').strip().lower()
    resend = bool(payload.get('resend', False))

    if not target_email:
        return jsonify({'ok': False, 'error': 'Missing target_email.'}), 400

    families = group_skaters_by_parent_email(session_obj.skaters)
    fam = next((f for f in families if f['email'] == target_email), None)
    if not fam:
        return jsonify({'ok': False, 'error': f'No family found for {target_email}.'}), 404

    fam_skaters = fam['approved_skaters'] if resend else fam['unsent_approved']
    if not fam_skaters:
        return jsonify({'ok': True, 'skipped': True, 'email': target_email, 'skaters': 0})

    subject_template = session_obj.email_subject or DEFAULT_EMAIL_SUBJECT
    body_template = session_obj.email_body_html or DEFAULT_EMAIL_BODY_HTML
    subject = render_email_template(subject_template, session_obj, fam_skaters, fam['parent_name'])
    html_body = render_email_template(body_template, session_obj, fam_skaters, fam['parent_name'])

    try:
        attachments = [generate_skater_pdf_bytes(s) for s in fam_skaters]
        send_gmail_message(token_data, sender_email, fam['email'], subject, html_body, attachments)

        now = datetime.utcnow()
        for s in fam_skaters:
            s.email_sent_at = now
        db.session.commit()

        return jsonify({
            'ok': True,
            'email': fam['email'],
            'parent_name': fam['parent_name'],
            'skaters': len(fam_skaters),
        })
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Failed sending to {fam['email']}: {e}", exc_info=True)
        return jsonify({'ok': False, 'email': fam['email'], 'error': str(e)}), 500


@app.route('/session/<int:session_id>/email/send', methods=['POST'])
def send_session_emails(session_id):
    """Sends report card PDFs via Gmail API grouped by parent_email."""
    session_obj = Session.query.get_or_404(session_id)
    token_data = session.get('google_token')
    sender_email = session.get('user_email')
    if not token_data or not sender_email:
        return redirect(url_for('auth.login'))

    subject_template = session_obj.email_subject or DEFAULT_EMAIL_SUBJECT
    body_template = session_obj.email_body_html or DEFAULT_EMAIL_BODY_HTML
    target_email = request.form.get('target_email', '').strip().lower()

    families = group_skaters_by_parent_email(session_obj.skaters)

    if target_email:
        to_send = [f for f in families if f['email'] == target_email and f['approved_skaters']]
        skaters_key = 'approved_skaters'
    else:
        to_send = [f for f in families if f['unsent_approved']]
        skaters_key = 'unsent_approved'

    if not to_send:
        flash("No eligible approved report cards to send.", "info")
        return redirect(url_for('session_email', session_id=session_id))

    sent_emails = 0
    sent_skaters = 0
    errors = []

    for fam in to_send:
        fam_skaters = fam[skaters_key]
        subject = render_email_template(subject_template, session_obj, fam_skaters, fam['parent_name'])
        html_body = render_email_template(body_template, session_obj, fam_skaters, fam['parent_name'])

        try:
            attachments = [generate_skater_pdf_bytes(s) for s in fam_skaters]
            send_gmail_message(token_data, sender_email, fam['email'], subject, html_body, attachments)

            now = datetime.utcnow()
            for s in fam_skaters:
                s.email_sent_at = now
            db.session.commit()

            sent_emails += 1
            sent_skaters += len(fam_skaters)
        except Exception as e:
            db.session.rollback()
            app.logger.error(f"Failed sending to {fam['email']}: {e}", exc_info=True)
            errors.append(f"{fam['email']}: {e}")

    if sent_emails:
        flash(
            f"Sent {sent_emails} email{'s' if sent_emails != 1 else ''} "
            f"covering {sent_skaters} skater{'s' if sent_skaters != 1 else ''}.",
            "success",
        )
    if errors:
        flash(f"Failed to send {len(errors)} email(s): " + "; ".join(errors[:3]), "error")

    return redirect(url_for('session_email', session_id=session_id))


@app.route('/session/<int:session_id>/delete', methods=['POST'])
def delete_session(session_id):
    """Deletes a session and all associated skaters and coach links."""
    session_to_delete = Session.query.get_or_404(session_id)
    try:
        db.session.delete(session_to_delete)
        db.session.commit()
        flash(f"Session '{session_to_delete.name}' has been successfully deleted.", 'success')
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error deleting session {session_id}: {e}")
        flash('An error occurred while trying to delete the session.', 'error')
    return redirect(url_for('dashboard'))


@app.route('/generate_magic_link', methods=['POST'])
def generate_magic_link():
    """Creates a CoachLink and CoachAssignment rows for a group or custom skater selection."""
    session_id = request.form.get('session_id', type=int)
    group_name = request.form.get('group_name', '').strip()
    custom_label = request.form.get('label', '').strip()
    coach_name = request.form.get('coach_name', '').strip() or None
    skater_ids = request.form.getlist('skater_ids', type=int)

    if skater_ids:
        skaters = Skater.query.filter(
            Skater.session_id == session_id,
            Skater.id.in_(skater_ids)
        ).order_by(Skater.name).all()
        label = custom_label or (f"{coach_name} ({len(skaters)} skaters)" if coach_name else f"Custom ({len(skaters)} skaters)")
    elif group_name:
        skaters = Skater.query.filter_by(
            session_id=session_id,
            group_name=group_name
        ).order_by(Skater.name).all()
        label = custom_label or (f"{group_name} - {coach_name}" if coach_name else group_name)
    else:
        flash("Please select a group or at least one skater.", "error")
        return redirect(url_for('session_detail', session_id=session_id))

    if not skaters:
        flash("No matching skaters found for that assignment.", "error")
        return redirect(url_for('session_detail', session_id=session_id))

    new_link = CoachLink(
        session_id=session_id,
        token=secrets.token_urlsafe(16),
        label=label,
        coach_name=coach_name,
    )
    db.session.add(new_link)
    db.session.flush()

    for skater in skaters:
        assignment = CoachAssignment(
            coach_link_id=new_link.id,
            skater_id=skater.id,
            coach_name=coach_name,
        )
        db.session.add(assignment)

    db.session.commit()
    flash(f"Magic link created for '{label}' ({len(skaters)} skater{'s' if len(skaters) != 1 else ''}).", "success")
    return redirect(url_for('session_detail', session_id=session_id))


@app.route('/coach_link/<int:link_id>/delete', methods=['POST'])
def delete_coach_link(link_id):
    """Deletes a magic link and its associated coach assignments."""
    link = CoachLink.query.get_or_404(link_id)
    session_id = link.session_id
    label = link.label
    db.session.delete(link)
    db.session.commit()
    flash(f"Removed magic link '{label}'.", "info")
    return redirect(url_for('session_detail', session_id=session_id))


@app.route('/coach/<token>', methods=['GET', 'POST'])
def coach_view(token):
    """Displays the coach's mobile-friendly portal for entering comments."""
    coach_link = CoachLink.query.filter_by(token=token).first()
    if not coach_link:
        return "Invalid or expired link.", 404

    assignments = sorted(coach_link.assignments, key=lambda a: a.skater.name or '')
    if not assignments:
        return "No skaters are assigned to this link.", 404

    if request.method == 'POST':
        coach_name = request.form.get('coach_name', '').strip()
        if coach_name:
            coach_link.coach_name = coach_name

        for assignment in assignments:
            skater = assignment.skater
            if assignment.status == 'Approved' or skater.comment_status == 'Approved':
                continue

            if coach_name:
                assignment.coach_name = coach_name

            comment_text = request.form.get(f'comments_{assignment.id}', '').strip()
            assignment.comment = comment_text

            if comment_text:
                assignment.status = 'Submitted'
                if skater.comment_status != 'Approved':
                    skater.comment_status = 'Pending'
            else:
                assignment.status = None

        db.session.commit()
        flash("Comments have been saved and are pending coordinator review.", "success")
        return redirect(url_for('coach_view', token=token))

    skaters_with_data = []
    for a in assignments:
        s = a.skater
        skaters_with_data.append({
            'assignment_id': a.id,
            'skater_id': s.id,
            'name': s.name,
            'group_name': s.group_name,
            'coach_name': a.coach_name or coach_link.coach_name or '',
            'comment': a.comment or '',
            'status': a.status,
            'skater_status': s.comment_status,
            'multi_coach': len(s.assignments) > 1,
            'data': json.loads(s.skater_data),
        })

    return render_template(
        'coach_view.html',
        coach_link=coach_link,
        skaters=skaters_with_data,
        session_name=coach_link.session.name,
        club_name=coach_link.session.club_name,
    )


@app.route('/skater/<int:skater_id>/review', methods=['GET', 'POST'])
def review_comment(skater_id):
    """Coordinator review page: merges multi-coach comments, edits, and approves/rejects."""
    skater = Skater.query.get_or_404(skater_id)

    if request.method == 'POST':
        action = request.form.get('action')
        revised_coach_name = request.form.get('coach_name', '').strip()
        revised_comment = request.form.get('revised_comment', '').strip()

        skater.coach_name = revised_coach_name
        skater.coach_comments = revised_comment

        if action == 'Approve':
            skater.comment_status = 'Approved'
            for a in skater.assignments:
                if a.comment and a.comment.strip():
                    a.status = 'Approved'
            flash(f"Comment for {skater.name} has been approved.", "success")
        elif action == 'Reject':
            skater.comment_status = 'Rejected'
            for a in skater.assignments:
                if a.comment and a.comment.strip():
                    a.status = 'Rejected'
            flash(f"Comment for {skater.name} has been rejected. Assigned coach(es) can revise it.", "info")
        else:
            flash(f"Draft saved for {skater.name}.", "info")

        db.session.commit()
        return redirect(url_for('session_detail', session_id=skater.session_id))

    default_coach_name, default_comment = _resolve_coach_and_comments(skater)
    skater_data = json.loads(skater.skater_data)

    return render_template(
        'review_comment.html',
        skater=skater,
        data=skater_data,
        assignments=skater.assignments,
        default_coach_name=default_coach_name,
        default_comment=default_comment,
    )


@app.route('/skater/<int:skater_id>/report')
def skater_report_card(skater_id):
    """Displays a quick HTML summary of a skater's progress."""
    skater = Skater.query.get_or_404(skater_id)
    skater_data = json.loads(skater.skater_data)
    return render_template('skater_report_card.html', skater=skater, data=skater_data)


@app.route('/skater/<int:skater_id>/pdf')
def download_skater_pdf(skater_id):
    """Generates and returns a flattened Skate Canada PDF for one skater."""
    skater = Skater.query.get_or_404(skater_id)
    as_attachment = request.args.get('download', '0') == '1'

    pdf_bytes, filename = generate_skater_pdf_bytes(skater)
    return send_file(
        io.BytesIO(pdf_bytes),
        mimetype='application/pdf',
        as_attachment=as_attachment,
        download_name=filename,
    )


@app.route('/session/<int:session_id>/download_pdfs')
def download_session_pdfs(session_id):
    """Generates and downloads a ZIP archive of flattened PDFs for the session."""
    session_obj = Session.query.get_or_404(session_id)
    approved_only = request.args.get('approved_only', '0') == '1'

    if approved_only and not any(s.comment_status == 'Approved' for s in session_obj.skaters):
        flash("No approved report cards are ready to download yet.", "error")
        return redirect(url_for('session_detail', session_id=session_id))

    zip_bytes, zip_filename = generate_session_zip_bytes(session_obj, approved_only=approved_only)
    return send_file(
        io.BytesIO(zip_bytes),
        mimetype='application/zip',
        as_attachment=True,
        download_name=zip_filename,
    )