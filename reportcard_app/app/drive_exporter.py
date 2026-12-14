import io

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

from app.pdf_generator import generate_skater_pdf_bytes


def _escape_drive_query(value):
    """Escapes single quotes for Google Drive API query strings."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def list_drive_subfolders(token_data, parent_folder_id):
    """Returns a sorted list of subfolders ({'id', 'name'}) inside parent_folder_id."""
    creds = Credentials(**token_data)
    service = build('drive', 'v3', credentials=creds)

    query = (
        f"mimeType = 'application/vnd.google-apps.folder' and "
        f"'{parent_folder_id}' in parents and "
        f"trashed = false"
    )
    results = service.files().list(
        q=query,
        fields="files(id, name)",
        orderBy="name",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        pageSize=100,
    ).execute()

    return results.get('files', [])


def _find_or_create_folder(service, folder_name, parent_folder_id):
    """Finds an existing subfolder by name inside parent_folder_id, or creates it."""
    safe_name = _escape_drive_query(folder_name)
    query = (
        f"name = '{safe_name}' and "
        f"mimeType = 'application/vnd.google-apps.folder' and "
        f"'{parent_folder_id}' in parents and "
        f"trashed = false"
    )
    results = service.files().list(
        q=query,
        fields="files(id, name, webViewLink)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        pageSize=1,
    ).execute()

    files = results.get('files', [])
    if files:
        return files[0]['id'], files[0].get('webViewLink')

    metadata = {
        'name': folder_name,
        'mimeType': 'application/vnd.google-apps.folder',
        'parents': [parent_folder_id],
    }
    created = service.files().create(
        body=metadata,
        fields="id, webViewLink",
        supportsAllDrives=True,
    ).execute()
    return created['id'], created.get('webViewLink')


def create_drive_folder(token_data, folder_name, parent_folder_id):
    """Creates (or finds) a folder inside parent_folder_id and returns its id and name."""
    creds = Credentials(**token_data)
    service = build('drive', 'v3', credentials=creds)
    folder_id, _ = _find_or_create_folder(service, folder_name, parent_folder_id)
    return {'id': folder_id, 'name': folder_name}


def _upload_or_update_pdf(service, folder_id, filename, pdf_bytes):
    """Uploads a PDF to folder_id, or replaces it in-place if a file with the same name exists."""
    safe_name = _escape_drive_query(filename)
    query = (
        f"name = '{safe_name}' and "
        f"'{folder_id}' in parents and "
        f"trashed = false"
    )
    existing = service.files().list(
        q=query,
        fields="files(id)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        pageSize=1,
    ).execute().get('files', [])

    media = MediaIoBaseUpload(io.BytesIO(pdf_bytes), mimetype='application/pdf', resumable=False)

    if existing:
        service.files().update(
            fileId=existing[0]['id'],
            media_body=media,
            supportsAllDrives=True,
        ).execute()
        return 'updated'

    metadata = {
        'name': filename,
        'parents': [folder_id],
    }
    service.files().create(
        body=metadata,
        media_body=media,
        fields="id",
        supportsAllDrives=True,
    ).execute()
    return 'created'


def export_session_to_drive(token_data, session_obj, target_folder_id, approved_only=True, create_subfolder=True):
    """
    Exports session report card PDFs into target_folder_id (or a <session_obj.name> subfolder inside it).
    Returns (created_count, updated_count, folder_url).
    """
    creds = Credentials(**token_data)
    service = build('drive', 'v3', credentials=creds)

    skaters = sorted(session_obj.skaters, key=lambda s: s.name or '')
    if approved_only:
        skaters = [s for s in skaters if s.comment_status == 'Approved']

    if not skaters:
        return 0, 0, None

    if create_subfolder:
        folder_id, folder_url = _find_or_create_folder(service, session_obj.name, target_folder_id)
    else:
        folder_id = target_folder_id
        folder_url = f"https://drive.google.com/drive/folders/{folder_id}"

    created_count = 0
    updated_count = 0
    for skater in skaters:
        pdf_bytes, filename = generate_skater_pdf_bytes(skater)
        status = _upload_or_update_pdf(service, folder_id, filename, pdf_bytes)
        if status == 'updated':
            updated_count += 1
        else:
            created_count += 1

    if not folder_url:
        folder_url = f"https://drive.google.com/drive/folders/{folder_id}"

    return created_count, updated_count, folder_url