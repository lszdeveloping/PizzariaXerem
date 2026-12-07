"""Entrada do sistema: confere a atualização, prepara dependências e abre o navegador."""
import ast
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from urllib.request import urlopen
import venv
import webbrowser

from atualizador import FalhaRestauracao, atualizar


ROOT = Path(__file__).resolve().parent
URL = 'http://127.0.0.1:5001'


def sistema_aberto():
    try:
        with urlopen(URL + '/api/health', timeout=1) as response:
            return json.loads(response.read(4096)).get('sistema') == 'pizzaria_xerem'
    except (OSError, ValueError):
        return False


def porta_ocupada():
    try:
        with socket.create_connection(('127.0.0.1', 5001), timeout=0.5):
            return True
    except OSError:
        return False


@contextmanager
def trava_inicializacao(root):
    runtime = root / '.runtime'
    runtime.mkdir(exist_ok=True)
    with (runtime / 'inicializacao.lock').open('a+b') as arquivo:
        if arquivo.tell() == 0:
            arquivo.write(b'0')
            arquivo.flush()
        arquivo.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(arquivo.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(arquivo, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            arquivo.seek(0)
            if os.name == 'nt':
                msvcrt.locking(arquivo.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(arquivo, fcntl.LOCK_UN)


def preservar_configuracao(root):
    """Na primeira atualização de uma instalação antiga, preserva seus dados do MySQL."""
    destino = root / 'config.local.json'
    if destino.exists():
        return
    try:
        arvore = ast.parse((root / 'config.py').read_text(encoding='utf-8-sig'))
        local = {}
        for node in arvore.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ('DB_CONFIG', 'DB_SYSLOJA', 'DB_PIZZARIA'):
                        try:
                            local[target.id] = ast.literal_eval(node.value)
                        except (ValueError, TypeError):
                            pass
        if isinstance(local.get('DB_CONFIG'), dict) and 'password' in local['DB_CONFIG']:
            local['APP_SECRET_KEY'] = secrets.token_hex(32)
            with destino.open('x', encoding='utf-8') as arquivo:
                json.dump(local, arquivo, ensure_ascii=False, indent=2)
            print('[OK] Configuração antiga preservada em config.local.json.')
    except (OSError, SyntaxError, ValueError):
        raise RuntimeError('Não foi possível preservar a configuração local do banco.') from None


def preparar_ambiente(fonte, instalacao, log=print):
    """Cada conjunto de dependências tem seu ambiente, preservando o anterior se houver falha."""
    requisitos = (fonte / 'requirements.txt').read_bytes()
    identidade = requisitos + f'|{sys.version_info.major}.{sys.version_info.minor}|{sys.platform}'.encode()
    chave = hashlib.sha256(identidade).hexdigest()[:16]
    ambiente = instalacao / '.runtime' / 'ambientes' / chave
    python = ambiente / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    pronto = ambiente / 'pronto'
    if not (pronto.exists() and python.exists()):
        log('[..] Preparando as dependências desta versão (somente na primeira vez)...')
        ambiente.parent.mkdir(parents=True, exist_ok=True)
        venv.EnvBuilder(with_pip=True).create(ambiente)
        subprocess.run([str(python), '-m', 'pip', 'install', '--disable-pip-version-check',
                        '--timeout', '15', '--retries', '1', '-r', str(fonte / 'requirements.txt')],
                       check=True, timeout=240)
        subprocess.run([str(python), '-c', 'import flask, mysql.connector'], check=True, timeout=30)
        pronto.write_text(chave, encoding='ascii')
    validacao = (
        'from pathlib import Path; from jinja2 import Environment; '
        'env = Environment(); '
        '[env.parse(p.read_text(encoding="utf-8-sig")) for p in Path("templates").rglob("*.html")]'
    )
    subprocess.run([str(python), '-c', validacao], cwd=fonte, check=True, timeout=30)
    return python


def main(root=ROOT):
    root = Path(root).resolve()
    if sistema_aberto():
        print('[OK] O sistema já está aberto. Para atualizar, feche a janela do servidor e abra novamente.')
        webbrowser.open(URL)
        return 0
    if porta_ocupada():
        print('[ERRO] A porta 5001 está ocupada. Feche o servidor antigo antes de iniciar esta versão.')
        return 1
    servidor = None
    try:
        with trava_inicializacao(root):
            if sistema_aberto():
                webbrowser.open(URL)
                return 0
            preservar_configuracao(root)
            resultado = atualizar(root, preparar=lambda nova: preparar_ambiente(nova, root))
            python = resultado.python or preparar_ambiente(root, root)
            if not (root / 'config.local.json').exists() and not os.getenv('PIZZARIA_DB_PASSWORD'):
                print('[ERRO] Copie config.exemplo.json para config.local.json e preencha os dados do MySQL.')
                return 1
            log_path = root / '.runtime' / 'servidor.log'
            print('[..] Iniciando servidor...')
            with log_path.open('a', encoding='utf-8') as saida:
                servidor = subprocess.Popen([str(python), '-u', str(root / 'app.py')],
                                            cwd=root, stdout=saida, stderr=subprocess.STDOUT)
            limite = time.monotonic() + 30
            while time.monotonic() < limite:
                if servidor.poll() is not None:
                    print('[ERRO] O servidor não iniciou. Confira .runtime/servidor.log e a conexão com o MySQL.')
                    return 1
                if sistema_aberto():
                    break
                time.sleep(0.25)
            else:
                servidor.terminate()
                servidor.wait(timeout=10)
                print('[ERRO] O servidor não respondeu em 30 segundos. Confira .runtime/servidor.log.')
                return 1
            print('[OK] Sistema disponível em http://localhost:5001')
            print('Mantenha esta janela aberta. Para encerrar, pressione Ctrl+C ou feche a janela.')
            webbrowser.open(URL)
        return 0 if servidor.wait() == 0 else 1
    except FalhaRestauracao as erro:
        print(f'[ERRO] {erro}')
        return 1
    except KeyboardInterrupt:
        if servidor is not None and servidor.poll() is None:
            servidor.terminate()
            servidor.wait(timeout=10)
        print('\nSistema encerrado.')
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError):
        if servidor is not None and servidor.poll() is None:
            servidor.terminate()
        print('[ERRO] Não foi possível iniciar. Confira a conexão, as dependências e se outra janela está iniciando o sistema.')
        return 1


if __name__ == '__main__':
    sys.exit(main())
