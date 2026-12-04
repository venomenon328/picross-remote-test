"""Bounded, redirect-free REST reads for the fixed production repository."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import http.client
import json
import os
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from tools import work_refs
from tools.app_products import PW
from tools.work_refs import REPOSITORY
API = 'https://api.github.com/repos/' + REPOSITORY
TOKEN_NAMES = ('GH_TOKEN', 'GITHUB_TOKEN')
_workspace_token = None
_publisher_token = ContextVar('publisher_token', default=None)


def _windows_user_token():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
            for name in TOKEN_NAMES:
                try:
                    value, kind = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value.strip():
                    return value.strip()
    except OSError:
        pass
    return None


def load_workspace_token():
    """Snapshot the launch environment before Git, ShellExecute or update children."""
    global _workspace_token
    primary, fallback = (os.environ.pop(name, '').strip() for name in TOKEN_NAMES)
    # The clean update helper starts its successor without either environment key.
    _workspace_token = primary or fallback or (_windows_user_token() if os.name == 'nt' else None)


def publisher_token():
    return _publisher_token.get()


@contextmanager
def use_publisher_token(token):
    if not token or not re.fullmatch(r'[A-Za-z0-9._~+/\-]+=*', token):
        raise Failure('auth', 'Missing or invalid publisher credential')
    current = publisher_token()
    if current is not None and current != token:
        raise Failure('auth', 'Publisher credential changed during the operation')
    scope = _publisher_token.set(token)
    try:
        yield
    finally:
        _publisher_token.reset(scope)


def asset_metadata_token(origin):
    if origin != work_refs.external_assets():
        raise ValueError('Unbound asset metadata reader')
    if publisher_token():
        return work_refs.asset_credential(origin)
    # The installed reader snapshots the selected local environment credential
    # at startup. Actions never borrows a work/workspace token for this role.
    return None if os.environ.get('GITHUB_ACTIONS') == 'true' else _workspace_token


def publisher_environment_token():
    candidates = {os.environ.get(name, '').strip() for name in TOKEN_NAMES} - {''}
    if _workspace_token:
        candidates.add(_workspace_token)
    if len(candidates) != 1:
        message = 'Conflicting publisher credentials' if candidates else 'No publisher credential in GH_TOKEN or GITHUB_TOKEN'
        raise Failure('auth', message + '; select the intended credential explicitly')
    return candidates.pop()


class Failure(ValueError):
    def __init__(self, kind, message, status=None):
        super().__init__(message)
        self.kind = kind
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _secondary_limit(error):
    try:
        body = json.loads(error.read(16 * 1024))
    except (ValueError, OSError, http.client.HTTPException):
        return False
    message = body.get('message') if isinstance(body, dict) else None
    return isinstance(message, str) and 'secondary rate limit' in message.lower()


def _rate_limit_message(headers):
    retry = headers.get('Retry-After', '')
    if re.fullmatch(r'[0-9]{1,8}', retry):
        return 'GitHub-Anfragelimit erreicht. Frühestens in ' + retry + ' Sekunden erneut versuchen.'
    reset = headers.get('X-RateLimit-Reset', '')
    if headers.get('X-RateLimit-Remaining') == '0' and re.fullmatch(r'[0-9]{1,10}', reset):
        until = datetime.fromtimestamp(int(reset), timezone.utc).strftime('%H:%M:%S UTC')
        return 'GitHub-Anfragelimit erreicht. Ab ' + until + ' erneut versuchen.'
    return 'GitHub-Anfragelimit erreicht. Warte mindestens eine Minute vor dem nächsten Versuch.'


def _http_failure(error, *, api, authenticated):
    status = error.code
    headers = error.headers or {}
    if status == 429 or status == 403 and (
            headers.get('X-RateLimit-Remaining') == '0' or headers.get('Retry-After')
            or api and _secondary_limit(error)):
        return Failure('rate_limit', _rate_limit_message(headers), status)
    if api and status == 401:
        return Failure('auth', 'GitHub-Anmeldung fehlgeschlagen. GH_TOKEN bzw. GITHUB_TOKEN prüfen und den Assistenten neu starten.', status)
    if status == 403:
        message = 'GitHub hat den Abruf verweigert.'
        if api and authenticated:
            message += ' Gültigkeit und Leserechte des Tokens prüfen.'
        return Failure('access', message, status)
    if api and authenticated and status == 404:
        return Failure('access', 'GitHub meldet die Quelle als nicht verfügbar. Leserechte des Tokens und Verfügbarkeit prüfen.', status)
    if status in (404, 410):
        return Failure('source', 'Die gebundene GitHub-Quelle fehlt. Veröffentlichung prüfen und neu laden.', status)
    if 300 <= status < 400:
        return Failure('network', 'GitHub hat den Abruf unerwartet umgeleitet.', status)
    return Failure('network', f'GitHub-Abruf fehlgeschlagen (HTTP {status}). Später erneut versuchen.', status)


@contextmanager
def transport_errors(*, api=False, authenticated=False):
    try:
        yield
    except HTTPError as error:
        try:
            failure = _http_failure(error, api=api, authenticated=authenticated)
        finally:
            error.close()
        raise failure from None
    except (OSError, http.client.HTTPException):
        raise Failure('network', 'GitHub ist derzeit nicht erreichbar. Verbindung prüfen und erneut versuchen.') from None


@contextmanager
def open_api(url, headers, *, timeout, use_workspace_token=True, token=None,
             method='GET', data=None, upload=False, redirect=None, origin=None, app_update=False):
    parsed = urlsplit(url)
    if origin is not None and origin != work_refs.external_assets():
        raise ValueError('Unbound GitHub asset role')
    repo_path = '/repos/' + (origin.repository if origin else REPOSITORY)
    if app_update:
        repo_path = '/repos/' + PW.distribution.repository
        route = parsed.path.removeprefix(repo_path)
        allowed = (route == '' and not parsed.query or
                   route == '/releases' and re.fullmatch(r'(?:per_page=100&)?page=[1-4]', parsed.query) or
                   re.fullmatch(r'/git/ref/tags/pw-v0\.1\.(?:0|[1-9][0-9]*)', route) and not parsed.query)
        if not (allowed and method == 'GET' and data is None and not upload and redirect is None
                and origin is None and token is None):
            raise ValueError('Unexpected PW update metadata route')
    host = 'uploads.github.com' if upload else 'api.github.com'
    if upload and (method != 'POST' or not re.fullmatch(repo_path + r'/releases/[1-9][0-9]*/assets', parsed.path)):
        raise ValueError('Unexpected GitHub upload URL')
    if (parsed.scheme != 'https' or parsed.netloc != host or parsed.fragment or
            any(part in ('.', '..') for part in parsed.path.split('/')) or '%' in parsed.path and origin is not None or
            (parsed.path != repo_path and not parsed.path.startswith(repo_path + '/')) or
            re.search(r'[\s\x00-\x1f\x7f\\]', url)):
        raise ValueError('Unexpected GitHub API URL')
    if origin is None and token is None and use_workspace_token:
        token = _workspace_token if app_update else publisher_token() or _workspace_token
    request = Request(url, headers=headers, method=method, data=data)
    if token:
        if not re.fullmatch(r'[A-Za-z0-9._~+/\-]+=*', token):
            raise Failure('auth', 'GitHub-Token hat ein ungültiges Format. Windows-Umgebungsvariable prüfen und neu starten.')
        # Defense in depth: urllib never copies this header to a redirect request.
        request.add_unredirected_header('Authorization', 'Bearer ' + token)
    with transport_errors(api=True, authenticated=bool(token)):
        with build_opener(ProxyHandler({}), redirect or NoRedirect()).open(request, timeout=timeout) as response:
            yield response


def require_free_release_tag(repository, identity, tag):
    """Exact authenticated lookup includes drafts with a pending tag and no Git ref."""
    owner, name = repository.split('/')
    reply = _graph("""query($owner:String!, $name:String!, $tag:String!){
        repository(owner:$owner, name:$name){
          databaseId nameWithOwner viewerPermission release(tagName:$tag){tagName isDraft}
        }}""", dict(owner=owner, name=name, tag=tag))
    repo = reply.get('data', {}).get('repository') or {}
    if (reply.get('errors') or repo.get('databaseId') != identity or repo.get('nameWithOwner') != repository
            or repo.get('viewerPermission') not in ('WRITE', 'MAINTAIN', 'ADMIN') or 'release' not in repo):
        raise ValueError('Legacy release visibility not confirmed')
    if repo['release'] is not None:
        raise ValueError('Legacy work release occupies the production name')


def ready_for_review(node_id):
    """The one graph mutation needed by the bound PR writer."""
    if not isinstance(node_id, str) or not re.fullmatch(r'[A-Za-z0-9_=-]{1,200}', node_id):
        raise ValueError('Ungültige Produkt-PR-Kennung.')
    query = 'mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{id isDraft}}}'
    return _graph(query, {'id': node_id})


def pull_gate(node_id):
    return _graph("""query($id:ID!){node(id:$id){... on PullRequest{
        id number baseRefName baseRefOid headRefOid repository{nameWithOwner}
        mergeable mergeStateStatus reviewDecision
        baseRef{branchProtectionRule{id}}
    }}}""", {'id': node_id})


def review_threads(node_id, cursor):
    return _graph("""query($id:ID!, $after:String){node(id:$id){... on PullRequest{
        id baseRefOid headRefOid reviewThreads(first:100,after:$after){
          nodes{isResolved} pageInfo{hasNextPage endCursor}
        }
    }}}""", {'id': node_id, 'after': cursor})


def viewer_login():
    reply = _graph('query{viewer{login}}', {})
    if reply.get('errors') or not reply.get('data', {}).get('viewer', {}).get('login'):
        raise Failure('auth', 'Eigene GitHub-Kommentaridentität fehlt.')
    return reply['data']['viewer']['login']


def _graph(query, variables):
    token = publisher_token()
    if not token:
        raise Failure('auth', 'Publisheranmeldung fehlt.')
    data = json.dumps({'query': query, 'variables': variables}).encode()
    request = Request('https://api.github.com/graphql', data=data, headers={'Content-Type': 'application/json'})
    request.add_unredirected_header('Authorization', 'Bearer ' + token)
    with transport_errors(api=True, authenticated=True):
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=15) as response:
            raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError('Unerwartete Antwort zur PR-Freigabe.')
    return json.loads(raw)
