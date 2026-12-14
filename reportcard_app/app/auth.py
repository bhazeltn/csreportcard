import base64
from email.message import EmailMessage

from authlib.integrations.flask_client import OAuth
from flask import Blueprint, current_app, redirect, request, session, url_for
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

auth_bp = Blueprint('auth', __name__)
oauth = OAuth()

GOOGLE_SCOPES = [
    'openid',
    'email',
    'profile',
    'https://www.googleapis.com/auth/gmail.send',
    'https://www.googleapis.com/auth/drive',
]


def init_auth(app):
    oauth.init_app(app)
    oauth.register(
        name='google',
        client_id=app.config['GOOGLE_CLIENT_ID'],
        client_secret=app.config['GOOGLE_CLIENT_SECRET'],
        server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
        client_kwargs={
            'scope': ' '.join(GOOGLE_SCOPES),
            'access_type': 'offline',
            'prompt': 'consent',
        },
    )
    app.register_blueprint(auth_bp)

    @app.before_request
    def require_admin_login():
        # Keep magic links, auth endpoints, and static assets public
        public_prefixes = ('/coach/', '/login', '/auth/', '/logout', '/static/')
        if request.path.startswith(public_prefixes):
            return None
        if not session.get('user_email'):
            return redirect(url_for('auth.login', next=request.full_path))


@auth_bp.route('/login')
def login():
    next_url = request.args.get('next')
    if next_url:
        session['next_url'] = next_url
    redirect_uri = url_for('auth.callback', _external=True)
    return oauth.google.authorize_redirect(redirect_uri)


@auth_bp.route('/auth/callback')
def callback():
    token = oauth.google.authorize_access_token()
    userinfo = token.get('userinfo') or oauth.google.userinfo()
    email = (userinfo.get('email') or '').strip().lower()

    allowed = current_app.config.get('ALLOWED_ADMINS', set())
    if allowed and email not in allowed:
        session.clear()
        return f"Access denied for {email}. Contact the administrator.", 403

    session['user_email'] = email
    session['user_name'] = userinfo.get('name', email)
    session['google_token'] = {
        'token': token.get('access_token'),
        'refresh_token': token.get('refresh_token'),
        'token_uri': 'https://oauth2.googleapis.com/token',
        'client_id': current_app.config['GOOGLE_CLIENT_ID'],
        'client_secret': current_app.config['GOOGLE_CLIENT_SECRET'],
        'scopes': [
            'https://www.googleapis.com/auth/gmail.send',
            'https://www.googleapis.com/auth/drive',
        ],
    }

    next_url = session.pop('next_url', None)
    return redirect(next_url or '/')


@auth_bp.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('auth.login'))


@auth_bp.route('/auth/test-email')
def test_email():
    token_data = session.get('google_token')
    user_email = session.get('user_email')
    if not token_data or not user_email:
        return redirect(url_for('auth.login'))

    try:
        creds = Credentials(**token_data)
        service = build('gmail', 'v1', credentials=creds)

        msg = EmailMessage()
        msg['To'] = user_email
        msg['From'] = user_email
        msg['Subject'] = 'CanSkate Report Card - Gmail API Test'
        msg.set_content('Success! Your CanSkate Report Card dev app can send email via the Gmail API.')

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        service.users().messages().send(userId='me', body={'raw': raw}).execute()
        return f"<h3>Success!</h3><p>Test email sent to <strong>{user_email}</strong>.</p><p><a href='/'>Back to Dashboard</a></p>"
    except Exception as e:
        return f"<h3>Gmail API Error</h3><pre>{e}</pre>", 500