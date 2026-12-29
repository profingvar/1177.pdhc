"""QC Batch #4 hardening (DEBT-50..53): boot guards, constant-time API key,
CSRF on 1177's own forms, webhook idempotency, safe redirect, one-time key
display, and the committed Docker/compose files."""
import copy
import re
from pathlib import Path

import pytest

from app import create_app
from app.config import Config, DEFAULT_DATABASE_URL, config_problems
from app.models.api_key import ApiKey
from app.models.assignment import Assignment
from tests.test_webhook import SAMPLE_QUESTIONNAIRE, _payload

ROOT = Path(__file__).resolve().parent.parent
CSRF_FIELD = 'keyauth_csrf_token'
CSRF_SESSION_KEY = '_keyauth_csrf'
TOKEN = 'csrf-test-token-0123456789abcdef'

GOOD = {
    'SECRET_KEY': 'a-real-secret-key-0123456789abcdef',
    'API_KEY': 'a-real-api-key-0123456789abcdef',
    'BOOTSTRAP_ADMIN_PASSWORD': 'a-real-bootstrap-0123456789abcdef',
    'SQLALCHEMY_DATABASE_URI': 'postgresql+psycopg://forms_user:realpw0123456789@db:5432/forms_1177',
    'APP_ENV': 'production',
}


# ---------------------------------------------------------------------------
# DEBT-50: fail-closed boot guards
# ---------------------------------------------------------------------------

class TestBootGuards:

    def test_good_production_config_passes(self):
        assert config_problems(dict(GOOD)) == []

    @pytest.mark.parametrize('name,value', [
        ('SECRET_KEY', ''),
        ('SECRET_KEY', 'dev-secret-key'),
        ('SECRET_KEY', 'change-me'),
        ('SECRET_KEY', 'CHANGE-ME-IN-PRODUCTION'),
        ('API_KEY', 'dev-api-key'),
        ('API_KEY', '   '),
        ('BOOTSTRAP_ADMIN_PASSWORD', 'change-me-on-first-deploy'),
        ('BOOTSTRAP_ADMIN_PASSWORD', None),
        ('SQLALCHEMY_DATABASE_URI', DEFAULT_DATABASE_URL),
        ('SQLALCHEMY_DATABASE_URI', ''),
    ])
    def test_placeholder_is_refused(self, name, value):
        cfg = dict(GOOD)
        cfg[name] = value
        problems = config_problems(cfg)
        assert problems, f'{name}={value!r} should be refused'
        # Messages name the setting but never echo the value.
        if value and value.strip():
            assert all(value not in p for p in problems)

    def test_development_and_testing_are_exempt(self):
        bad = {'SECRET_KEY': 'dev-secret-key', 'API_KEY': 'dev-api-key',
               'BOOTSTRAP_ADMIN_PASSWORD': 'change-me-on-first-deploy',
               'SQLALCHEMY_DATABASE_URI': DEFAULT_DATABASE_URL}
        assert config_problems({**bad, 'APP_ENV': 'development'}) == []
        assert config_problems({**bad, 'TESTING': True}) == []
        assert config_problems({**bad, 'APP_ENV': 'production'})

    def test_flask_env_development_does_not_relax_guards(self):
        cfg = {**GOOD, 'SECRET_KEY': 'dev-secret-key', 'FLASK_ENV': 'development'}
        assert config_problems(cfg)

    def test_create_app_refuses_placeholder_config(self):
        class BadConfig(Config):
            TESTING = False
            APP_ENV = 'production'
            SECRET_KEY = 'dev-secret-key'
            API_KEY = 'dev-api-key'
            BOOTSTRAP_ADMIN_PASSWORD = 'change-me-on-first-deploy'
            SQLALCHEMY_DATABASE_URI = DEFAULT_DATABASE_URL

        with pytest.raises(RuntimeError) as exc:
            create_app(BadConfig)
        msg = str(exc.value)
        assert 'SECRET_KEY' in msg and 'API_KEY' in msg and 'DATABASE_URL' in msg
        assert 'dev-secret-key' not in msg

    def test_proxyfix_installed(self, app):
        from werkzeug.middleware.proxy_fix import ProxyFix
        assert isinstance(app.wsgi_app, ProxyFix)
        assert (app.wsgi_app.x_for, app.wsgi_app.x_proto, app.wsgi_app.x_host) == (1, 1, 1)


# ---------------------------------------------------------------------------
# DEBT-50: constant-time X-API-Key
# ---------------------------------------------------------------------------

class TestApiKeyConstantTime:

    def test_uses_hmac_compare_digest(self, client, db, auth_headers, monkeypatch):
        import app.routes.auth as auth_mod
        calls = []
        real = auth_mod.hmac.compare_digest

        def spy(a, b):
            calls.append((type(a), type(b)))
            return real(a, b)

        monkeypatch.setattr(auth_mod.hmac, 'compare_digest', spy)
        resp = client.get('/api/assignments?patient_guid=x', headers=auth_headers)
        assert resp.status_code == 200
        assert calls and calls[0] == (bytes, bytes)

    def test_wrong_key_rejected(self, client, db):
        resp = client.get('/api/assignments?patient_guid=x', headers={'X-API-Key': 'test-api-kez'})
        assert resp.status_code == 401

    def test_non_ascii_key_rejected_not_crash(self, client, db):
        resp = client.get('/api/assignments?patient_guid=x',
                          headers={'X-API-Key': 'tëst-api-key'.encode('utf-8').decode('latin-1')})
        assert resp.status_code == 401

    def test_empty_configured_key_fails_closed(self, app, client, db):
        previous = app.config['API_KEY']
        app.config['API_KEY'] = ''
        try:
            assert client.get('/api/assignments?patient_guid=x',
                              headers={'X-API-Key': ''}).status_code == 401
            assert client.get('/api/assignments?patient_guid=x').status_code == 401
        finally:
            app.config['API_KEY'] = previous

    def test_db_issued_key_still_works(self, client, db):
        key, raw = ApiKey.create(name='t')
        db.session.add(key)
        db.session.commit()
        resp = client.get('/api/assignments?patient_guid=x', headers={'X-API-Key': raw})
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# DEBT-51: CSRF on 1177's own session-authenticated POST forms
# ---------------------------------------------------------------------------

def _make_assignment(db, **kw):
    a = Assignment(
        patient_guid='p-1', form_guid='f-1', form_version=1,
        questionnaire_fhir={'resourceType': 'Questionnaire', 'item': []}, **kw,
    )
    db.session.add(a)
    db.session.commit()
    return a


def _make_key(db):
    k, _raw = ApiKey.create(name='csrf-key')
    db.session.add(k)
    db.session.commit()
    return k


def _set_token(client):
    with client.session_transaction() as sess:
        sess[CSRF_SESSION_KEY] = TOKEN


FORM_CASES = [
    ('submit', lambda db: f'/assignments/{_make_assignment(db).assignment_guid}/submit', {}),
    ('archive', lambda db: f'/assignments/{_make_assignment(db).assignment_guid}/archive', {}),
    ('key-create', lambda db: '/settings/api-keys/create', {'name': 'x', 'scope': 'webhook'}),
    ('key-revoke', lambda db: f'/settings/api-keys/{_make_key(db).id}/revoke', {}),
    ('key-delete', lambda db: f'/settings/api-keys/{_make_key(db).id}/delete', {}),
    ('cleanup-assignments', lambda db: '/settings/cleanup/assignments',
     {'status': 'completed', 'confirm': 'DELETE'}),
    ('cleanup-responses', lambda db: '/settings/cleanup/responses', {'confirm': 'DELETE'}),
]


@pytest.mark.usefixtures('csrf_on')
class TestCsrf:

    @pytest.mark.parametrize('name,url_fn,data', FORM_CASES, ids=[c[0] for c in FORM_CASES])
    def test_missing_token_rejected(self, logged_in_client, db, name, url_fn, data):
        _set_token(logged_in_client)
        resp = logged_in_client.post(url_fn(db), data=data)
        assert resp.status_code == 400

    @pytest.mark.parametrize('name,url_fn,data', FORM_CASES, ids=[c[0] for c in FORM_CASES])
    def test_wrong_token_rejected(self, logged_in_client, db, name, url_fn, data):
        _set_token(logged_in_client)
        resp = logged_in_client.post(url_fn(db), data={**data, CSRF_FIELD: TOKEN + 'x'})
        assert resp.status_code == 400

    @pytest.mark.parametrize('name,url_fn,data', FORM_CASES, ids=[c[0] for c in FORM_CASES])
    def test_valid_token_accepted(self, logged_in_client, db, name, url_fn, data):
        _set_token(logged_in_client)
        resp = logged_in_client.post(url_fn(db), data={**data, CSRF_FIELD: TOKEN})
        assert resp.status_code in (200, 302)

    def test_header_token_accepted(self, logged_in_client, db):
        _set_token(logged_in_client)
        a = _make_assignment(db)
        resp = logged_in_client.post(f'/assignments/{a.assignment_guid}/archive',
                                     headers={'X-CSRF-Token': TOKEN})
        assert resp.status_code == 302

    def test_no_session_token_rejected(self, logged_in_client, db):
        a = _make_assignment(db)
        resp = logged_in_client.post(f'/assignments/{a.assignment_guid}/archive',
                                     data={CSRF_FIELD: TOKEN})
        assert resp.status_code == 400

    @pytest.mark.parametrize('path', ['/settings/api-keys', '/settings/cleanup', '/assignments'])
    def test_forms_render_hidden_token(self, logged_in_client, db, path):
        _make_assignment(db)
        _make_key(db)
        html = logged_in_client.get(path).get_data(as_text=True)
        n_forms = len(re.findall(r'<form[^>]+method="post"', html, re.I))
        n_tokens = html.count(f'name="{CSRF_FIELD}"')
        assert n_forms >= 1 and n_tokens == n_forms

    def test_assignment_form_renders_token_and_confirm(self, logged_in_client, db):
        a = _make_assignment(db)
        html = logged_in_client.get(f'/assignments/{a.assignment_guid}').get_data(as_text=True)
        assert f'name="{CSRF_FIELD}"' in html
        assert 'confirm(' in html

    def test_webhook_api_is_not_csrf_checked(self, client, db, auth_headers):
        resp = client.post('/api/webhook/inbound', json=_payload(), headers=auth_headers)
        assert resp.status_code == 201


# ---------------------------------------------------------------------------
# DEBT-53: webhook idempotency on (request_guid, form_guid)
# ---------------------------------------------------------------------------

class TestWebhookIdempotency:

    def test_redelivery_does_not_duplicate(self, client, db, auth_headers):
        first = client.post('/api/webhook/inbound', json=_payload(), headers=auth_headers)
        second = client.post('/api/webhook/inbound', json=_payload(), headers=auth_headers)
        assert first.status_code == 201
        assert second.status_code == 200
        body = second.get_json()
        assert body['assignments_created'] == 0
        assert body['assignments_existing'] == 1
        assert body['assignments'][0]['assignment_guid'] == \
            first.get_json()['assignments'][0]['assignment_guid']
        assert Assignment.query.count() == 1

    def test_partial_redelivery_adds_only_new_form(self, client, db, auth_headers):
        client.post('/api/webhook/inbound', json=_payload(), headers=auth_headers)
        payload = _payload()
        q2 = copy.deepcopy(SAMPLE_QUESTIONNAIRE)
        q2['id'] = 'bbbb1111-2222-3333-4444-555566667777'
        payload['contained'].append(q2)
        resp = client.post('/api/webhook/inbound', json=payload, headers=auth_headers)
        assert resp.status_code == 201
        assert resp.get_json()['assignments_created'] == 1
        assert resp.get_json()['assignments_existing'] == 1
        assert Assignment.query.count() == 2

    def test_duplicate_form_in_one_payload_created_once(self, client, db, auth_headers):
        payload = _payload()
        payload['contained'].append(copy.deepcopy(SAMPLE_QUESTIONNAIRE))
        resp = client.post('/api/webhook/inbound', json=payload, headers=auth_headers)
        assert resp.get_json()['assignments_created'] == 1
        assert Assignment.query.count() == 1

    def test_different_request_same_form_is_new(self, client, db, auth_headers):
        client.post('/api/webhook/inbound', json=_payload(), headers=auth_headers)
        resp = client.post('/api/webhook/inbound',
                           json=_payload(id='11111111-2222-3333-4444-555555555555'),
                           headers=auth_headers)
        assert resp.status_code == 201
        assert Assignment.query.count() == 2


# ---------------------------------------------------------------------------
# DEBT-53: safe redirect and one-time key display
# ---------------------------------------------------------------------------

class TestArchiveRedirect:

    @pytest.mark.parametrize('referrer', [
        'https://evil.example/phish',
        '//evil.example/phish',
        'javascript:alert(1)',
        'http://evil.example/assignments',
        '/\\evil.example',
    ])
    def test_offsite_referrer_ignored(self, logged_in_client, db, referrer):
        a = _make_assignment(db)
        resp = logged_in_client.post(f'/assignments/{a.assignment_guid}/archive',
                                     headers={'Referer': referrer})
        assert resp.status_code == 302
        assert resp.headers['Location'] == '/assignments'

    @pytest.mark.parametrize('referrer,expected', [
        ('/assignments?status=pending', '/assignments?status=pending'),
        ('http://localhost/assignments?show_all=1', '/assignments?show_all=1'),
    ])
    def test_same_origin_referrer_kept(self, logged_in_client, db, referrer, expected):
        a = _make_assignment(db)
        resp = logged_in_client.post(f'/assignments/{a.assignment_guid}/archive',
                                     headers={'Referer': referrer})
        assert resp.headers['Location'] == expected


class TestApiKeyOneTimeDisplay:

    def test_raw_key_rendered_not_flashed(self, logged_in_client, db):
        resp = logged_in_client.post('/settings/api-keys/create',
                                     data={'name': 'svc', 'scope': 'webhook'})
        assert resp.status_code == 200
        assert resp.headers.get('Cache-Control') == 'no-store'
        html = resp.get_data(as_text=True)
        m = re.search(r'id="new-raw-key"[^>]*value="([0-9a-f-]{36})"', html)
        assert m, 'raw key should be rendered once in the response'
        raw = m.group(1)
        assert ApiKey.validate_key(raw) is not None
        with logged_in_client.session_transaction() as sess:
            assert raw not in repr(dict(sess))
        # Not shown again on the next page load.
        assert raw not in logged_in_client.get('/settings/api-keys').get_data(as_text=True)


# ---------------------------------------------------------------------------
# DEBT-52: committed Docker files
# ---------------------------------------------------------------------------

class TestDockerFiles:

    def test_dockerignore_excludes_secrets_and_tests(self):
        lines = {l.strip() for l in (ROOT / '.dockerignore').read_text().splitlines()}
        for pattern in ('.env', '.env.*', '.env.bak*', '*.bak*', '*.pre*', 'tests/',
                        'tickets_*.txt', '.git/'):
            assert pattern in lines, pattern
        assert 'pdhc_keyauth' not in ' '.join(lines)  # vendored copy must reach the image

    def test_compose_requires_db_password_and_binds_loopback(self):
        text = (ROOT / 'docker-compose.yml').read_text()
        assert text.count('${DB_PASSWORD:?DB_PASSWORD must be set}') == 2
        assert '"127.0.0.1:9036:9036"' in text
        assert '"127.0.0.1:9037:5432"' in text
        assert 'env_file: .env' in text
        # No literal password anywhere (only the ${...} reference).
        assert not re.search(r'POSTGRES_PASSWORD:\s*[^$\s]', text)
        assert not re.search(r'forms_user:[^$]', text)

    def test_gitignore_excludes_env_and_backups(self):
        lines = {l.strip() for l in (ROOT / '.gitignore').read_text().splitlines()}
        for pattern in ('.env', '.env.*', '!.env.example', '*.bak*', '*.pre*', 'tickets_*.txt'):
            assert pattern in lines, pattern

    def test_dockerfile_guards_vendored_keyauth(self):
        text = (ROOT / 'Dockerfile').read_text()
        assert 'pdhc_keyauth/security.py' in text
        assert text.startswith('#') or 'FROM python:3.12-slim' in text

    def test_dead_inbound_module_removed(self):
        assert not (ROOT / 'app' / 'routes' / 'inbound.py').exists()
