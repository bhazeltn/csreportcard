import logging
import os

from dotenv import load_dotenv
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

basedir = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

logging.basicConfig(level=logging.INFO)

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or 'dev-secret-key-change-in-production'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(basedir, '..', 'data', 'app.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Google OAuth, Admin Access & Drive Export
app.config['GOOGLE_CLIENT_ID'] = os.environ.get('GOOGLE_CLIENT_ID')
app.config['GOOGLE_CLIENT_SECRET'] = os.environ.get('GOOGLE_CLIENT_SECRET')
app.config['GOOGLE_DRIVE_FOLDER_ID'] = os.environ.get('GOOGLE_DRIVE_FOLDER_ID', '').strip()
app.config['ALLOWED_ADMINS'] = {
    e.strip().lower()
    for e in os.environ.get('ALLOWED_ADMINS', '').split(',')
    if e.strip()
}

db = SQLAlchemy(app)

# Folders for uploads, templates, and generated PDFs
upload_folder = os.path.join(basedir, '..', 'data', 'uploads')
output_folder = os.path.join(basedir, '..', 'data', 'output')
os.makedirs(upload_folder, exist_ok=True)
os.makedirs(output_folder, exist_ok=True)

app.config['UPLOAD_FOLDER'] = upload_folder
app.config['OUTPUT_FOLDER'] = output_folder
app.config['PDF_TEMPLATE_PATH'] = os.path.join(
    basedir, '..', 'data', 'templates', 'CanSkate-progress-report-EN.pdf'
)

from app.auth import init_auth
init_auth(app)

from app import routes, models


@app.cli.command("init-db")
def init_db_command():
    """Creates the database tables."""
    with app.app_context():
        db.create_all()
    print("Initialized the database.")
