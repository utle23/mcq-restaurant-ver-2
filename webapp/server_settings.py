"""Where this copy of the app keeps its data, and how people sign in to it.

On a computer or on PythonAnywhere nothing has to be set: the database and the
photos stay next to the code and the shop passwords work as always.

On Render the code folder is wiped at every deploy, so MCQ_RESTAURANT_DATA points
to the disk, and people sign in through the MCQ Master App only.
"""
from __future__ import annotations

import os
import secrets
import time

MIN_SECRET = 32

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('MCQ_RESTAURANT_DATA') or APP_DIR
DB_PATH = os.path.join(DATA_DIR, 'mcq_restaurant.db')
UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads')
FONTS = os.path.join(APP_DIR, 'fonts')

ON_RENDER = 'RENDER' in os.environ

# On Render the shop passwords are off even when the shared secret is missing:
# a forgotten setting must close the door, not open it.
MASTER_SIGN_IN = ON_RENDER or bool(os.environ.get('MCQ_RESTAURANT_SSO_SECRET'))


def session_key() -> str:
    """The key that signs session cookies: made on this server, never in the code."""
    configured = os.environ.get('MCQ_RESTAURANT_SECRET_KEY', '')
    if len(configured) >= MIN_SECRET:
        return configured
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, 'session_key')
    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(handle, 'w') as f:
            f.write(secrets.token_urlsafe(48))
    # Another worker may have created the file a moment ago and still be writing it.
    for _ in range(50):
        with open(path) as f:
            key = f.read().strip()
        if len(key) >= MIN_SECRET:
            return key
        time.sleep(0.02)
    raise RuntimeError(f'{path} is empty or too short. Delete it and restart the app.')
