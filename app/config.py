import os
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv

_app_dir = Path(__file__).resolve().parent
_env_candidates = [_app_dir / '.env', _app_dir.parent / '.env']
for _candidate in _env_candidates:
    if _candidate.exists():
        load_dotenv(_candidate)
        break
else:
    load_dotenv()


# Placeholder values that must never reach a non-development deployment
# (INV-04, DEBT-50). Compared case-insensitively after stripping.
PLACEHOLDER_SECRETS = frozenset({
    '', 'dev-secret-key', 'dev-api-key', 'change-me', 'changeme',
    'change-me-in-production', 'change-me-on-first-deploy', 'secret',
    'password', 'test-secret-key', 'test-api-key',
})

# The DATABASE_URL a bare checkout falls back to. Allowed only in development.
DEFAULT_DATABASE_URL = (
    'postgresql+psycopg://forms_user:change-me-in-production@localhost:9037/forms_1177'
)


class Config:
    # APP_ENV=development relaxes the fail-closed boot guards (app/__init__.py).
    # FLASK_ENV is deliberately NOT used for this: production sets it too.
    APP_ENV = os.environ.get('APP_ENV', 'production')
    SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret-key')
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        'DATABASE_URL', DEFAULT_DATABASE_URL
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    PERMANENT_SESSION_LIFETIME = timedelta(hours=24)
    API_KEY = os.environ.get('API_KEY', 'dev-api-key')
    ALLOWED_ORIGINS = os.environ.get('ALLOWED_ORIGINS', 'http://localhost:9036').split(',')

    # Bootstrap admin credentials
    BOOTSTRAP_ADMIN_USER = os.environ.get('BOOTSTRAP_ADMIN_USER', 'admin')
    BOOTSTRAP_ADMIN_PASSWORD = os.environ.get('BOOTSTRAP_ADMIN_PASSWORD', 'change-me-on-first-deploy')

    # Outbound: completed QuestionnaireResponses dispatched to gateway.pdhc
    GATEWAY_URL = os.environ.get('GATEWAY_URL', 'https://gateway.pdhc.se')
    GATEWAY_PROVIDER_TOKEN = os.environ.get('GATEWAY_PROVIDER_TOKEN', '')

    # pdhc_keyauth internal service API (/keyauth/api/*). Empty or < 16 chars
    # disables it (fails closed, 503). Read from the environment by keyauth.
    KEYAUTH_INTERNAL_SERVICE_KEY = os.environ.get('KEYAUTH_INTERNAL_SERVICE_KEY', '')


def config_problems(config):
    """Return a list of fail-closed boot problems for a non-dev config.

    Empty, placeholder or default secrets and the default DATABASE_URL are
    refused unless TESTING is set or APP_ENV is 'development'. Values are
    never included in the messages.
    """
    if config.get('TESTING') or str(config.get('APP_ENV', '')).lower() == 'development':
        return []
    problems = []
    for name in ('SECRET_KEY', 'API_KEY', 'BOOTSTRAP_ADMIN_PASSWORD'):
        value = config.get(name)
        if not isinstance(value, str) or value.strip().lower() in PLACEHOLDER_SECRETS:
            problems.append(f'{name} is empty or a known placeholder')
        elif 'change-me' in value.lower():
            problems.append(f'{name} contains a change-me placeholder')
    db_url = config.get('SQLALCHEMY_DATABASE_URI') or ''
    if not db_url or db_url == DEFAULT_DATABASE_URL or 'change-me' in db_url:
        problems.append('DATABASE_URL is unset or still the default/placeholder')
    return problems
