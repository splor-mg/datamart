#!/usr/bin/env python3
"""Renova o JWT Giftless do GitHub Actions e atualiza o secret no GitHub.

Executado mensalmente pelo timer systemd lab-giftless-rotate. Usa apenas a
biblioteca padrão, `openssl` (assinatura do JWT do GitHub App) e `gh`
(criptografia e gravação do secret). Não imprime tokens nem chaves.

Configuração: ~/.config/datamart/giftless-rotation.json (modo 600); veja
scripts/lab/giftless-rotation.example.json.
"""

import argparse
import base64
import fnmatch
import json
import os
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONFIG = Path.home() / '.config/datamart/giftless-rotation.json'
TOKEN_FILE = Path.home() / '.config/datamart/giftless-actions.jwt'
GIFTLESS_URL = 'https://datamart-giftless.h0ydxp.easypanel.host'
GITHUB_API = 'https://api.github.com'
GIFTLESS_SERVICE = 'datamart_giftless'
HTTP_OK = 200
HTTP_CREATED = 201


def log(message):
    print(f'[lab-giftless-rotate] {message}', flush=True)


def fail(message):
    print(f'[lab-giftless-rotate] ERRO: {message}', file=sys.stderr)
    sys.exit(1)


def private_file(path):
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        fail(f'{path} deve ter modo 600 (atual: {oct(mode)})')


def load_config():
    if not CONFIG.exists():
        fail(f'configuração ausente: {CONFIG}')
    private_file(CONFIG)
    config = json.loads(CONFIG.read_text(encoding='utf-8'))
    required = (
        'github_app_id',
        'github_app_private_key',
        'org',
        'secret_name',
        'secret_level',
        'repositories',
        'giftless_scope',
        'subject',
        'hours',
    )
    missing = [key for key in required if key not in config]
    if missing:
        fail(f'campos ausentes na configuração: {", ".join(missing)}')
    if config['secret_level'] not in {'org', 'repo'}:
        fail('secret_level deve ser "org" ou "repo"')
    if not config['repositories']:
        fail('informe ao menos um repositório em "repositories"')
    key = Path(config['github_app_private_key']).expanduser()
    private_file(key)
    config['github_app_private_key'] = key
    return config


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def request(method, url, token=None, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    if data is not None and 'Content-Type' not in (headers or {}):
        req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read() or b'{}')
        except ValueError:
            detail = {}
        return error.code, detail


# --- GitHub App -----------------------------------------------------------


def app_jwt(config):
    now = int(time.time())
    header = b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())
    payload = b64url(
        json.dumps({
            'iat': now - 60,
            'exp': now + 540,
            'iss': str(config['github_app_id']),
        }).encode()
    )
    signing_input = f'{header}.{payload}'.encode()
    signature = subprocess.run(
        [
            'openssl',
            'dgst',
            '-sha256',
            '-sign',
            str(config['github_app_private_key']),
        ],
        input=signing_input,
        capture_output=True,
        check=True,
    ).stdout
    return f'{header}.{payload}.{b64url(signature)}'


def installation_token(config):
    github = {
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    jwt_app = app_jwt(config)
    url = f'{GITHUB_API}/orgs/{config["org"]}/installation'
    status, body = request('GET', url, jwt_app, headers=github)
    if status != HTTP_OK:
        fail(
            f'App não encontrado na organização {config["org"]} '
            f'(HTTP {status}: {body.get("message", "")})'
        )
    permissions = body.get('permissions', {})
    needed = (
        'organization_secrets'
        if config['secret_level'] == 'org'
        else 'secrets'
    )
    if permissions.get(needed) != 'write':
        fail(
            f'a instalação do App não tem permissão {needed}=write; '
            'aprove as novas permissões na organização '
            f'(atuais: {sorted(permissions)})'
        )
    status, body = request(
        'POST',
        f'{GITHUB_API}/app/installations/{body["id"]}/access_tokens',
        jwt_app,
        body={},
        headers=github,
    )
    if status != HTTP_CREATED:
        fail(f'falha ao obter token da instalação (HTTP {status})')
    return body['token']


def resolve_repositories(config, github_token):
    """Expande padrões como `dados-siafi-*` nos repositórios do App.

    Considera os repositórios a que a instalação do App tem acesso; um
    repositório novo entra na próxima execução, desde que o App o alcance.
    """
    github = {
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    available, page = [], 1
    while True:
        status, body = request(
            'GET',
            f'{GITHUB_API}/installation/repositories?per_page=100&page={page}',
            github_token,
            headers=github,
        )
        if status != HTTP_OK:
            fail(f'falha ao listar repositórios do App (HTTP {status})')
        names = [repo['name'] for repo in body.get('repositories', [])]
        available += names
        if len(names) < 100:  # noqa: PLR2004 - tamanho da página
            break
        page += 1
    resolved = []
    for pattern in config['repositories']:
        matches = sorted(fnmatch.filter(available, pattern))
        if not matches:
            fail(
                f'nenhum repositório acessível ao App corresponde a '
                f'"{pattern}"; confira o nome e a instalação do App'
            )
        resolved += [name for name in matches if name not in resolved]
    return resolved


def publish_secret(config, value, github_token):
    env = dict(os.environ, GH_TOKEN=github_token)
    name, org = config['secret_name'], config['org']
    if config['secret_level'] == 'org':
        commands = [
            [
                'gh',
                'secret',
                'set',
                name,
                '--org',
                org,
                '--visibility',
                'selected',
                '--repos',
                ','.join(config['repositories']),
            ]
        ]
    else:
        commands = [
            ['gh', 'secret', 'set', name, '--repo', f'{org}/{repo}']
            for repo in config['repositories']
        ]
    for command in commands:
        result = subprocess.run(
            command,
            input=value.encode(),
            env=env,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            fail(f'gh secret set falhou: {result.stderr.decode().strip()}')


# --- Giftless -------------------------------------------------------------


def issue_giftless_token(config):
    container = subprocess.run(
        [
            'sudo',
            '-n',
            'docker',
            'ps',
            '-q',
            '--filter',
            f'label=com.docker.swarm.service.name={GIFTLESS_SERVICE}',
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    if not container:
        fail('Giftless não está em execução')
    result = subprocess.run(
        [
            'sudo',
            '-n',
            'docker',
            'exec',
            container[0],
            'python',
            '/app/create-token.py',
            '--subject',
            config['subject'],
            '--hours',
            str(config['hours']),
            '--scope',
            config['giftless_scope'],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        fail(f'create-token.py falhou: {result.stderr.strip()}')
    return result.stdout.strip()


def verify_giftless_token(config, token):
    """Pede autorização de upload fictício; nada é gravado no armazenamento.

    200 indica que o token foi aceito com permissão de escrita. Um download
    de objeto inexistente responderia 404 mesmo com token válido.
    """
    repo = config['repositories'][0]
    url = f'{GIFTLESS_URL}/{config["org"]}/{repo}.git/info/lfs/objects/batch'
    status, _ = request(
        'POST',
        url,
        token,
        body={
            'operation': 'upload',
            'transfers': ['basic'],
            'objects': [{'oid': '0' * 64, 'size': 1}],
        },
        headers={
            'Content-Type': 'application/vnd.git-lfs+json',
            'Accept': 'application/vnd.git-lfs+json',
        },
    )
    if status != HTTP_OK:
        fail(
            f'Giftless recusou o novo token em {config["org"]}/{repo} '
            f'(HTTP {status}); o secret não foi alterado'
        )


def expiry(token):
    payload = token.split('.')[1]
    payload += '=' * (-len(payload) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload))
    return datetime.fromtimestamp(claims['exp'], timezone.utc)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        '--check',
        action='store_true',
        help='confere configuração e permissões, sem gerar nem publicar',
    )
    args = parser.parse_args()
    config = load_config()

    github_token = installation_token(config)
    log(f'GitHub App autenticado na organização {config["org"]}')
    config['repositories'] = resolve_repositories(config, github_token)
    log(
        f'{len(config["repositories"])} repositório(s): '
        f'{", ".join(config["repositories"])}'
    )
    if args.check:
        if TOKEN_FILE.exists():
            current = expiry(TOKEN_FILE.read_text().strip())
            log(f'token atual vence em {current:%Y-%m-%d}')
        log('conferência concluída; nada foi alterado')
        return

    token = issue_giftless_token(config)
    verify_giftless_token(config, token)
    publish_secret(config, token, github_token)

    old_umask = os.umask(0o077)
    try:
        TOKEN_FILE.write_text(token + '\n', encoding='utf-8')
    finally:
        os.umask(old_umask)
    expires = expiry(token)
    log(
        f'secret {config["secret_name"]} atualizado '
        f'({config["secret_level"]}, '
        f'{len(config["repositories"])} repositórios); '
        f'novo token vence em {expires:%Y-%m-%d}'
    )
    if expires - datetime.now(timezone.utc) < timedelta(days=45):
        log('AVISO: validade menor que 45 dias; aumente "hours"')


if __name__ == '__main__':
    main()
