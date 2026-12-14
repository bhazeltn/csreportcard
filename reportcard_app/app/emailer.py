import base64
import re
from collections import defaultdict
from email.message import EmailMessage

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

DEFAULT_EMAIL_SUBJECT = "{club_name} - CanSkate Report Card ({skater_names})"

DEFAULT_EMAIL_BODY_HTML = """<p>Hi {parent_first_name},</p>

<p>Please find attached the CanSkate Progress Report for <strong>{skater_names}</strong> from our <strong>{session_name}</strong> session.</p>

<p>Thank you for skating with {club_name}!</p>

<p>Best regards,<br>
{club_name} Coaching Team</p>"""


def _smart_cap_word(word):
    """Capitalizes a word (and hyphenated parts) without breaking mixed-case names like McDonald."""
    def cap_part(part):
        if not part:
            return ""
        if part.isupper() or part.islower():
            return part.capitalize()
        return part[0].upper() + part[1:]
    return '-'.join(cap_part(p) for p in word.split('-'))


def format_person_name(full_name, fallback="Skating Family"):
    """Normalizes capitalization of a full name."""
    if not full_name or not str(full_name).strip():
        return fallback
    return ' '.join(_smart_cap_word(w) for w in str(full_name).strip().split())


def format_name_list(names):
    """Formats ['Aikam'] -> 'Aikam', ['Aikam', 'Arza'] -> 'Aikam and Arza'."""
    cleaned = [n.strip() for n in names if n and n.strip()]
    if not cleaned:
        return "your skater"
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} and {cleaned[1]}"
    return f"{', '.join(cleaned[:-1])}, and {cleaned[-1]}"


def get_first_name(full_name, fallback="Skating Family"):
    """Extracts and smart-capitalizes the first word of a full name."""
    if not full_name or not str(full_name).strip():
        return fallback
    first = str(full_name).strip().split()[0]
    return _smart_cap_word(first)


def render_email_template(template_text, session_obj, skaters, parent_name=None):
    """Safely substitutes placeholders without breaking on CSS/HTML braces."""
    if not template_text:
        return ""

    resolved_parent = format_person_name(parent_name, fallback="Skating Family")
    parent_first = get_first_name(parent_name, fallback="Skating Family")

    skater_full_names = format_name_list([s.name for s in skaters])
    skater_first_names = format_name_list([get_first_name(s.name, fallback="") for s in skaters])

    replacements = {
        "{parent_name}": resolved_parent,
        "{parent_first_name}": parent_first,
        "{skater_name}": skater_full_names,
        "{skater_names}": skater_full_names,
        "{skater_first_names}": skater_first_names,
        "{session_name}": session_obj.name or "",
        "{club_name}": session_obj.club_name or "",
        "{report_date}": session_obj.report_date or "",
    }

    rendered = template_text
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    return rendered


def html_to_plain_text(html):
    """Creates a clean plain-text fallback from an HTML email body."""
    text = re.sub(r'<\s*br\s*/?\s*>', '\n', html, flags=re.IGNORECASE)
    text = re.sub(r'</\s*p\s*>', '\n\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</\s*li\s*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def group_skaters_by_parent_email(skaters):
    """
    Groups skaters sharing the same normalized parent_email so siblings receive
    one combined email with all PDFs attached.
    Returns a list of dicts sorted by parent email.
    """
    grouped = defaultdict(list)
    for s in skaters:
        if s.parent_email and s.parent_email.strip():
            key = s.parent_email.strip().lower()
            grouped[key].append(s)

    families = []
    for email_key in sorted(grouped.keys()):
        fam_skaters = sorted(grouped[email_key], key=lambda x: x.name or '')
        parent_name = next((s.parent_name for s in fam_skaters if s.parent_name), None)
        all_approved = all(s.comment_status == 'Approved' for s in fam_skaters)
        approved_skaters = [s for s in fam_skaters if s.comment_status == 'Approved']
        unsent_approved = [s for s in approved_skaters if s.email_sent_at is None]
        all_sent = all(s.email_sent_at is not None for s in fam_skaters)
        latest_sent = max((s.email_sent_at for s in fam_skaters if s.email_sent_at), default=None)

        families.append({
            'email': email_key,
            'parent_name': format_person_name(parent_name, fallback='') if parent_name else '',
            'skaters': fam_skaters,
            'approved_skaters': approved_skaters,
            'unsent_approved': unsent_approved,
            'all_approved': all_approved,
            'all_sent': all_sent,
            'latest_sent': latest_sent,
        })
    return families


def send_gmail_message(token_data, sender_email, to_email, subject, html_body, attachments=None):
    """
    Sends an HTML email (with plain-text fallback and PDF attachments) via Gmail API.
    attachments: list of (pdf_bytes, filename) tuples.
    """
    creds = Credentials(**token_data)
    service = build('gmail', 'v1', credentials=creds)

    msg = EmailMessage()
    msg['To'] = to_email
    msg['From'] = sender_email
    msg['Subject'] = subject

    msg.set_content(html_to_plain_text(html_body))
    msg.add_alternative(html_body, subtype='html')

    for pdf_bytes, filename in (attachments or []):
        msg.add_attachment(
            pdf_bytes,
            maintype='application',
            subtype='pdf',
            filename=filename,
        )

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return service.users().messages().send(userId='me', body={'raw': raw}).execute()
