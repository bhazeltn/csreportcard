import io
import json
import os
import re
import zipfile
import pymupdf as fitz
import pandas as pd
from app import app


def _load_field_mapping():
    """Returns a dict mapping 'Our Name' -> 'Report Card Name' (PDF AcroForm field ID)."""
    path = os.path.join(app.root_path, '..', 'data', 'mapping', 'report_card_mapping.csv')
    df = pd.read_csv(path, dtype=str)
    mapping = {}
    for _, row in df.iterrows():
        our_name = str(row['Our Name']).strip()
        pdf_field = str(row['Report Card Name']).strip()
        if pdf_field.isdigit() and len(pdf_field) == 1:
            pdf_field = pdf_field.zfill(2)
        mapping[our_name] = pdf_field
    return mapping


def _safe_filename(text):
    """Converts a skater or session name into a clean filesystem-safe string."""
    cleaned = re.sub(r'[^A-Za-z0-9_\-\s]', '', str(text or '')).strip()
    return re.sub(r'\s+', '_', cleaned) or 'Unknown'


def _resolve_coach_and_comments(skater):
    """
    Uses coordinator-approved coach_name/coach_comments when present;
    otherwise falls back to merging submitted CoachAssignment entries for previewing.
    """
    coach_name = (skater.coach_name or '').strip()
    comments = (skater.coach_comments or '').strip()

    if not coach_name or not comments:
        submitted = [a for a in skater.assignments if a.comment and a.comment.strip()]
        if not coach_name and submitted:
            names = []
            for a in submitted:
                n = (a.coach_name or (a.coach_link.coach_name if a.coach_link else '') or '').strip()
                if n and n not in names:
                    names.append(n)
            coach_name = ' & '.join(names)

        if not comments and submitted:
            if len(submitted) == 1:
                comments = submitted[0].comment.strip()
            else:
                parts = []
                for a in submitted:
                    label = (a.coach_name or (a.coach_link.coach_name if a.coach_link else '') or 'Coach').strip()
                    parts.append(f"{label}: {a.comment.strip()}")
                comments = '\n\n'.join(parts)

    return coach_name, comments


def _build_pdf_values(skater):
    """Builds a dict of {pdf_field_name: value} for a single Skater ORM object."""
    mapping = _load_field_mapping()
    skater_data = json.loads(skater.skater_data) if skater.skater_data else {}
    coach_name, comments = _resolve_coach_and_comments(skater)

    # Combine stored skill/achievement data with session metadata and comments
    merged = dict(skater_data)
    merged['Skater Name'] = skater.name or ''
    merged['Club Name'] = skater.session.club_name if skater.session else ''
    merged['Coach'] = coach_name
    merged['Report Card Date'] = skater.session.report_date if skater.session else ''
    merged['Coach Comments'] = comments

    pdf_values = {}
    for our_name, pdf_field in mapping.items():
        if our_name in merged and merged[our_name] is not None:
            pdf_values[pdf_field] = merged[our_name]

    return pdf_values


def generate_skater_pdf_bytes(skater):
    """
    Populates and flattens the Skate Canada fillable PDF for one skater.
    Returns: (pdf_bytes, filename)
    """
    template_path = app.config['PDF_TEMPLATE_PATH']
    if not os.path.exists(template_path):
        raise FileNotFoundError(f"PDF template not found at: {template_path}")

    pdf_values = _build_pdf_values(skater)
    doc = fitz.open(template_path)

    for page in doc:
        for widget in page.widgets():
            field_name = widget.field_name
            if field_name not in pdf_values:
                continue

            raw_val = pdf_values[field_name]

            if widget.field_type == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                is_checked = bool(raw_val) and str(raw_val).strip().lower() not in ('false', '0', '', 'none', 'nan')
                if is_checked:
                    on_val = widget.on_state()
                    widget.field_value = on_val if on_val else True
                else:
                    widget.field_value = False
                widget.update()
            else:
                text_val = str(raw_val).strip()
                if text_val.lower() not in ('none', 'nan'):
                    widget.field_value = text_val
                    widget.update()

    # Flatten all form widgets into static page content so mobile viewers render reliably
    if hasattr(doc, 'bake'):
        doc.bake()
    else:
        for page in doc:
            for widget in list(page.widgets()):
                widget.field_flags |= fitz.PDF_FIELD_IS_READ_ONLY
                widget.update()

    pdf_bytes = doc.tobytes(garbage=4, deflate=True)
    doc.close()

    filename = f"{_safe_filename(skater.name)}_Report_Card.pdf"
    return pdf_bytes, filename


def generate_session_zip_bytes(session_obj, approved_only=False):
    """
    Generates a ZIP archive of flattened PDFs for a session, organized into
    subfolders by on-ice group name.
    Returns: (zip_bytes, zip_filename)
    """
    skaters = sorted(session_obj.skaters, key=lambda s: (s.group_name or '', s.name or ''))
    if approved_only:
        skaters = [s for s in skaters if s.comment_status == 'Approved']

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for skater in skaters:
            pdf_bytes, filename = generate_skater_pdf_bytes(skater)
            group_folder = _safe_filename(skater.group_name or 'Unassigned')
            zf.writestr(f"{group_folder}/{filename}", pdf_bytes)

    buffer.seek(0)
    suffix = '_Approved' if approved_only else '_All'
    zip_filename = f"{_safe_filename(session_obj.name)}{suffix}_Report_Cards.zip"
    return buffer.getvalue(), zip_filename